#!/usr/bin/env python3
"""Unit tests for server.py (pure logic, no real Nanos binaries)."""

import io
import os
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import support  # noqa: F401  (adds scripts/ to sys.path)
import server
from support import (
    IS_WINDOWS,
    SandboxTestCase,
    spawn_stub_process,
    without_env,
    write_state_file,
)


class IsWslTests(unittest.TestCase):
    def test_false_on_windows(self):
        with patch("server.sys.platform", "win32"):
            self.assertFalse(server.is_wsl())

    def test_true_when_wsl_distro_env_set(self):
        with patch("server.sys.platform", "linux"):
            with patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}, clear=False):
                self.assertTrue(server.is_wsl())

    def test_true_when_proc_version_mentions_microsoft(self):
        class FakeFile:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return "Linux version 6.18.33.2-microsoft-standard-WSL2"

        with patch("server.sys.platform", "linux"):
            with without_env("WSL_DISTRO_NAME"):
                with patch("server.open", return_value=FakeFile()), patch("server.os.path.exists", return_value=True):
                    self.assertTrue(server.is_wsl())

    def test_false_on_plain_linux(self):
        with patch("server.sys.platform", "linux"):
            with without_env("WSL_DISTRO_NAME"):
                with patch("server.open", side_effect=FileNotFoundError):
                    self.assertFalse(server.is_wsl())


class ToWslPathTests(unittest.TestCase):
    def test_none_passthrough(self):
        self.assertIsNone(server.to_wsl_path(None))

    def test_windows_path_untouched_on_win32(self):
        with patch("server.sys.platform", "win32"):
            self.assertEqual(server.to_wsl_path("C:\\foo\\bar.exe"), "C:\\foo\\bar.exe")

    def test_unix_path_untouched(self):
        self.assertEqual(server.to_wsl_path("/home/x/a.sh"), "/home/x/a.sh")

    def test_wslpath_used_when_available(self):
        res = SimpleNamespace(stdout=b"/mnt/c/foo/bar.exe", returncode=0)
        with patch("server.sys.platform", "linux"):
            with patch("server.subprocess.run", return_value=res) as run:
                self.assertEqual(server.to_wsl_path("C:\\foo\\bar.exe"), "/mnt/c/foo/bar.exe")
                run.assert_called_once()

    def test_fallback_to_mnt_candidate(self):
        res = SimpleNamespace(stdout=b"", returncode=1)
        with patch("server.sys.platform", "linux"):
            with patch("server.subprocess.run", return_value=res):
                with patch("server.os.path.exists", return_value=True):
                    self.assertEqual(server.to_wsl_path("C:\\x\\y"), "/mnt/c/x/y")

    def test_fallback_to_proc_mounts(self):
        class FakeMounts:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                return iter(["c: /mnt/game vfat rw 0 0"])

        res = SimpleNamespace(stdout=b"", returncode=1)
        with patch("server.sys.platform", "linux"):
            with patch("server.subprocess.run", return_value=res):
                with patch("server.os.path.exists", side_effect=lambda p: p == "/proc/mounts"):
                    with patch("server.open", return_value=FakeMounts()):
                        self.assertEqual(server.to_wsl_path("C:\\x\\y"), "/mnt/game/x/y")


class IsServerCmdlineTests(unittest.TestCase):
    def test_matches_linux_binary(self):
        self.assertTrue(server.is_server_cmdline("/opt/NanosWorldServer --offline"))

    def test_matches_linux_script(self):
        self.assertTrue(server.is_server_cmdline("bash ./NanosWorldServer.sh"))

    def test_matches_bare_token(self):
        self.assertTrue(server.is_server_cmdline("NanosWorldServer"))

    def test_rejects_tracy_binary(self):
        self.assertFalse(server.is_server_cmdline("/opt/NanosWorldServerTracy"))

    def test_rejects_python_processes(self):
        self.assertFalse(server.is_server_cmdline("python3 server.py --daemon"))

    def test_rejects_windows_exe_cmdline(self):
        # Windows detection goes through tasklist (IMAGENAME), not /proc.
        self.assertFalse(server.is_server_cmdline("C:\\Server\\NanosWorldServer.exe"))

    def test_rejects_unrelated_process(self):
        self.assertFalse(server.is_server_cmdline("/usr/bin/sleep 300"))


class TokenTests(SandboxTestCase):
    def test_roundtrip(self):
        self.assertIsNone(server.get_session_token())
        server.save_session_token("abc123")
        self.assertEqual(server.get_session_token(), "abc123")
        self.assertTrue(os.path.exists(".logs/.server_token"))

    def test_blank_token_file_returns_none(self):
        os.makedirs(".logs", exist_ok=True)
        with open(".logs/.server_token", "w") as f:
            f.write("   ")
        self.assertIsNone(server.get_session_token())


class StopServerTests(SandboxTestCase):
    def test_no_tracked_state_and_no_processes(self):
        out = io.StringIO()
        with patch("server.find_running_server_pids", return_value=[]):
            with redirect_stdout(out):
                self.assertTrue(server.stop_server())
        self.assertIn("No running server instance found", out.getvalue())

    def test_tracked_pid_terminated_gracefully(self):
        os.makedirs(".logs", exist_ok=True)
        with open(server.PID_FILE, "w") as f:
            f.write("424242")
        with patch("server.sys.platform", "linux"), patch("server.find_running_server_pids", side_effect=[[424242], []]):
            with patch("server.os.kill") as kill:
                with patch("server.time.sleep", lambda s: None):
                    with patch("server.time.monotonic", side_effect=[100.0, 100.5, 104.0]):
                        out = io.StringIO()
                        with redirect_stdout(out):
                            self.assertTrue(server.stop_server())
        kill.assert_called_once()
        self.assertIn("Stopping NanosWorldServer", out.getvalue())
        self.assertNotIn("Forcing termination", out.getvalue())
        for f in (server.PID_FILE, server.STATE_FILE, server.TOKEN_FILE):
            self.assertFalse(os.path.exists(f))

    def test_force_terminates_remaining(self):
        os.makedirs(".logs", exist_ok=True)
        with open(server.PID_FILE, "w") as f:
            f.write("424242")
        with patch("server.sys.platform", "linux"), patch("server.signal.SIGKILL", 9, create=True), patch("server.find_running_server_pids", side_effect=[[424242], [424242], [424242], []]):
            with patch("server.os.kill") as kill:
                with patch("server.time.sleep", lambda s: None):
                    with patch("server.time.monotonic", side_effect=[100.0, 100.5, 104.0, 104.1]):
                        out = io.StringIO()
                        with redirect_stdout(out):
                            self.assertTrue(server.stop_server())
        self.assertEqual(kill.call_count, 2)
        self.assertIn("Forcing termination", out.getvalue())

    def test_windows_graceful_failure_escalates_only_owned_pid(self):
        os.makedirs('.logs', exist_ok=True)
        with open(server.PID_FILE, 'w') as stream:
            stream.write('424242')
        with patch('server.sys.platform', 'win32'), \
                patch('server.find_running_server_pids', side_effect=[[424242, 99], [424242, 99], [99]]), \
                patch('server.time.monotonic', side_effect=[100, 104, 104.1]), \
                patch('server.subprocess.run', side_effect=[subprocess.CalledProcessError(1, 'taskkill'), None]) as run:
            self.assertTrue(server.stop_server())
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [['taskkill', '/PID', '424242'], ['taskkill', '/F', '/T', '/PID', '424242']])

    def test_kill_skips_graceful_shutdown(self):
        os.makedirs('.logs', exist_ok=True)
        with open(server.PID_FILE, 'w') as stream:
            stream.write('424242')
        with patch('server.sys.platform', 'linux'), \
                patch('server.signal.SIGKILL', 9, create=True), \
                patch('server.find_running_server_pids', side_effect=[[424242], [424242], []]), \
                patch('server.os.kill') as kill:
            self.assertTrue(server.stop_server(kill=True))
        kill.assert_called_once_with(424242, server.SIGKILL)
        self.assertFalse(os.path.exists(server.PID_FILE))

    def test_kill_rejects_unverified_pid(self):
        with patch('server.find_running_server_pids', return_value=[]), patch('server.os.kill') as kill:
            self.assertFalse(server.stop_server(force=True, target_pid=42, kill=True))
        kill.assert_not_called()

    def test_kill_preserves_state_when_process_remains(self):
        os.makedirs('.logs', exist_ok=True)
        with open(server.PID_FILE, 'w') as stream:
            stream.write('424242')
        with patch('server.sys.platform', 'linux'), \
                patch('server.signal.SIGKILL', 9, create=True), \
                patch('server.find_running_server_pids', return_value=[424242]), \
                patch('server.time.monotonic', side_effect=[100, 100, 101, 105]), \
                patch('server.os.kill') as kill:
            self.assertFalse(server.stop_server(kill=True))
        kill.assert_called_once_with(424242, server.SIGKILL)
        self.assertTrue(os.path.exists(server.PID_FILE))

    def test_windows_inspection_or_launch_error_preserves_state(self):
        os.makedirs('.logs', exist_ok=True)
        with open(server.PID_FILE, 'w') as stream:
            stream.write('424242')
        with patch('server.sys.platform', 'win32'), \
                patch('server.find_running_server_pids', return_value=[424242]), \
                patch('server.subprocess.run', side_effect=OSError('unavailable')):
            self.assertFalse(server.stop_server())
        self.assertTrue(os.path.exists(server.PID_FILE))


class StaleSessionTests(SandboxTestCase):
    def test_requires_explicit_force(self):
        with patch('server.stop_stale_session') as recover:
            self.assertFalse(server.stop_server(stale_session=True))
            self.assertFalse(server.stop_server(force=True, stale_session=True, target_pid=42))
        recover.assert_not_called()

    @unittest.skipIf(IS_WINDOWS, 'Linux namespace recovery')
    def test_discovers_and_kills_real_idle_session(self):
        runner = str(Path(server.__file__).with_name('runner.py'))
        proc = subprocess.Popen([sys.executable, runner, '--workspace', os.getcwd(), 'session'],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        try:
            self.assertIn('"event": "ready"', proc.stdout.readline())
            write_state_file(os.getcwd(), {
                'instance_id': 'stale-session-test',
                'process_identity': server.runtime.identity(proc.pid),
                'owner': server.runtime.owner_context(),
            })
            with patch('server.runtime.port_conflicts', return_value=[]):
                self.assertTrue(server.stop_server(force=True, stale_session=True))
            self.assertEqual(proc.wait(timeout=5), -server.SIGKILL)
            self.assertFalse(Path(server.STATE_FILE).exists())
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)

    def test_occupied_ports_preserve_state(self):
        write_state_file(os.getcwd(), {
            'instance_id': 'test', 'process_identity': '123',
            'owner': server.runtime.owner_context(),
        })
        with patch('server.runtime.port_conflicts', return_value=[{'port': 7777}]), \
                patch('server.os.kill') as kill:
            self.assertFalse(server.stop_server(force=True, stale_session=True))
        kill.assert_not_called()
        self.assertTrue(Path(server.STATE_FILE).exists())

    def test_invisible_namespace_preserves_state(self):
        write_state_file(os.getcwd(), {
            'instance_id': 'test', 'process_identity': '123',
            'owner': dict(server.runtime.owner_context(), pid_namespace='pid:[invisible]'),
        })
        with patch('server.runtime.port_conflicts', return_value=[]), patch('server.os.kill') as kill:
            self.assertFalse(server.stop_server(force=True, stale_session=True))
        kill.assert_not_called()
        self.assertTrue(Path(server.STATE_FILE).exists())


class ExecuteCommandTests(SandboxTestCase):
    def test_fails_when_server_not_running(self):
        out = io.StringIO()
        with patch("server.find_running_server_pids", return_value=[]):
            with redirect_stdout(out):
                self.assertFalse(server.execute_command("lua_run print(1)"))
        self.assertIn("No visible server", out.getvalue())

    def test_fails_without_token(self):
        out = io.StringIO()
        with patch("server.find_running_server_pids", return_value=[123]):
            with redirect_stdout(out):
                self.assertFalse(server.execute_command("lua_run print(1)"))
        self.assertIn("IPC token not found", out.getvalue())

    def test_wait_for_anchors_to_post_command_offset(self):
        # A pattern that already exists in the log must NOT satisfy --wait-for;
        # the wait must only consider lines appended after the command is issued.
        os.makedirs(".logs", exist_ok=True)
        log_path = os.path.abspath(".logs/server_stdout.log")
        with open(log_path, "w", encoding="utf-8") as f:
            f.write("2026-08-15 10:00:00 Summary: 5 passes, 0 errors.\n")
        pre_size = os.path.getsize(log_path)

        fake_sock = MagicMock()
        fake_sock.recv.side_effect = [b"some command output\n", b""]

        with patch("server.find_running_server_pids", return_value=[123]):
            with patch("server.get_session_token", return_value="tok"):
                with patch("server.socket.socket", return_value=fake_sock):
                    with patch("read_logs.get_server_log_path", return_value=(log_path, "active output")):
                        with patch("read_logs.wait_for_pattern", return_value=(True, "Summary: done")) as wfp:
                            out = io.StringIO()
                            with redirect_stdout(out):
                                self.assertTrue(
                                    server.execute_command("collider ptest x", wait_for="Summary:", wait_timeout=30)
                                )
        wfp.assert_called_once()
        _, kwargs = wfp.call_args
        self.assertEqual(kwargs["log_path"], log_path)
        self.assertEqual(kwargs["start_offset"], pre_size)

    def test_wait_for_without_pattern_skips_anchor(self):
        fake_sock = MagicMock()
        fake_sock.recv.side_effect = [b"ok\n", b""]
        with patch("server.find_running_server_pids", return_value=[123]):
            with patch("server.get_session_token", return_value="tok"):
                with patch("server.socket.socket", return_value=fake_sock):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        self.assertTrue(server.execute_command("list_players"))
        self.assertIn("ok", out.getvalue())

    def test_execute_command_formats_multiline_lua(self):
        fake_sock = MagicMock()
        fake_sock.recv.side_effect = [b"result: 42\n", b""]
        with patch("server.find_running_server_pids", return_value=[123]):
            with patch("server.get_session_token", return_value="tok"):
                with patch("server.socket.socket", return_value=fake_sock):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        self.assertTrue(server.execute_command("lua_run\nlocal x = 42\nprint(x)"))
        sent = fake_sock.sendall.call_args[0][0].decode("utf-8")
        self.assertEqual(sent, "tok\n" + server.format_console_command("lua_run\nlocal x = 42\nprint(x)"))
        self.assertEqual(sent.count("\n"), 1)


class MultilineCommandTests(unittest.TestCase):
    def assert_source_preserved(self, header, code):
        formatted = server.format_console_command(header + "\n" + code)
        self.assertTrue(formatted.startswith(header + " return assert(load("))
        self.assertNotIn("\n", formatted)
        self.assertNotIn("\r", formatted)
        literal = re.search(r'load\("([^"\n]*)"', formatted).group(1)
        encoded_bytes = re.findall(r"\\([0-9]{3})", literal)
        self.assertEqual(literal, "".join("\\" + value for value in encoded_bytes))
        self.assertEqual(bytes(int(value) for value in encoded_bytes), code.encode("utf-8"))
        self.assertIn(', "=middleware", "t", _ENV))()', formatted)
        self.assertEqual(server.format_console_command(formatted), formatted)

    def test_source_round_trip(self):
        samples = [
            "local players = {}\nplayers[1] = 42\nreturn players[1]",
            "local s = [[\nstop\nplayers\n]]\nreturn s",
            r"local s = [[C:\temp\new]]" + "\nreturn s",
            "return (\n(1 + 2)\n)",
            "local f = function(x) return x end\nreturn f\n(42)",
            'return "first\\\nsecond"',
            "-- comment\r\nreturn [==[héllo 😀\r\nworld]==]",
            "--[=[ block\nstop\n]=]\nreturn 1, nil, 3",
            "return '\x00'\n",
        ]
        for code in samples:
            with self.subTest(code=code):
                self.assert_source_preserved("lua_run", code)

    def test_routing_headers(self):
        for header in ("lua_run", "client_lua_run", "client_lua_run 2", "package run mypkg"):
            with self.subTest(header=header):
                self.assert_source_preserved(header, "local x = 42\nreturn x")

    def test_single_line_unchanged(self):
        command = 'lua_run return [[C:\\temp]]'
        self.assertEqual(server.format_console_command(command), command)

    def test_custom_console_batch_unchanged(self):
        command = "package reload all\ncustom_command argument\nplayers"
        self.assertEqual(server.format_console_command(command), command)

    def test_command_name_requires_boundary(self):
        command = "lua_runner argument\ncustom_command"
        self.assertEqual(server.format_console_command(command), command)


class ServerStatusTests(SandboxTestCase):
    def test_status_preserves_unreadable_state_files(self):
        os.makedirs(".logs", exist_ok=True)
        for f in (server.PID_FILE, server.STATE_FILE, server.TOKEN_FILE):
            open(f, "w").close()
        with patch("server.find_running_server_pids", return_value=[]):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertFalse(server.server_status())
        self.assertIn("STOPPED", out.getvalue())
        for f in (server.PID_FILE, server.STATE_FILE, server.TOKEN_FILE):
            self.assertTrue(os.path.exists(f))

    def test_running_reports_uptime_timeout_offline(self):
        write_state_file(self._sandbox_dir, {"pid": 1, "start_time": 1000, "timeout": 300, "offline": True})
        with patch("server.find_running_server_pids", return_value=[1]):
            with patch("server.time.time", return_value=1060):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(server.server_status())
        text = out.getvalue()
        self.assertIn("RUNNING", text)
        self.assertIn("Uptime: 60s", text)
        self.assertIn("Timeout: 300s", text)
        self.assertIn("Auto-Stop in: 240s", text)
        self.assertIn("Offline Mode: ON", text)

    def test_auto_stop_remaining_clamped_at_zero(self):
        write_state_file(self._sandbox_dir, {"pid": 1, "start_time": 1000, "timeout": 30, "offline": False})
        with patch("server.find_running_server_pids", return_value=[1]):
            with patch("server.time.time", return_value=2000):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(server.server_status())
        self.assertIn("Auto-Stop in: 0s", out.getvalue())

    def test_no_auto_stop_when_timeout_zero(self):
        write_state_file(self._sandbox_dir, {"pid": 1, "start_time": 1000, "timeout": 0, "offline": False})
        with patch("server.find_running_server_pids", return_value=[1]):
            with patch("server.time.time", return_value=1060):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(server.server_status())
        text = out.getvalue()
        self.assertIn("Timeout: 0s", text)
        self.assertNotIn("Auto-Stop in", text)

    def test_running_reports_port_custom_settings_extra_args(self):
        write_state_file(
            self._sandbox_dir,
            {
                "pid": 1,
                "start_time": 1000,
                "timeout": 300,
                "offline": True,
                "port": 7020,
                "custom_settings": "dev_mode=true",
                "extra_args": "--enable_unsafe_libs",
            },
        )
        with patch("server.find_running_server_pids", return_value=[1]):
            with patch("server.time.time", return_value=1060):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(server.server_status())
        text = out.getvalue()
        self.assertIn("Port: 7020", text)
        self.assertIn("Custom Settings: 'dev_mode=true'", text)
        self.assertIn("Extra Args: '--enable_unsafe_libs'", text)


class FindServerBinaryTests(SandboxTestCase):
    def test_finds_binary_in_cwd(self):
        with open(os.path.join(self._sandbox_dir, "NanosWorldServer.sh"), "w") as f:
            f.write("#!/bin/sh\n")
        path = server.find_server_binary()
        self.assertIsNotNone(path)
        self.assertTrue(path.endswith("NanosWorldServer.sh"))

    def test_finds_binary_in_parent_dir(self):
        with open(os.path.join(self._sandbox_dir, "NanosWorldServer.sh"), "w") as f:
            f.write("#!/bin/sh\n")
        sub = os.path.join(self._sandbox_dir, "sub")
        os.makedirs(sub, exist_ok=True)
        os.chdir(sub)
        path = server.find_server_binary()
        self.assertIsNotNone(path)
        self.assertTrue(path.endswith("NanosWorldServer.sh"))

    def test_returns_none_when_missing(self):
        with patch("server._server_root_candidates", return_value=[self._sandbox_dir]):
            self.assertIsNone(server.find_server_binary())


class StartServerTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        visible = patch("server.find_running_server_pids", return_value=[])
        visible.start()
        self.addCleanup(visible.stop)
        ipc = patch("server.wait_ipc_ready", return_value=True)
        ipc.start()
        self.addCleanup(ipc.stop)

    def test_immediate_exit_reports_log_and_removes_session(self):
        executable = os.path.join(self._sandbox_dir, "server.sh")
        with open(executable, "w") as stream:
            stream.write("#!/bin/sh\n")
        proc = MagicMock(pid=12345)
        proc.wait.return_value = 42
        def spawn(*args, **kwargs):
            kwargs["stdout"].write("startup permission denied\n")
            kwargs["stdout"].flush()
            return proc
        out = io.StringIO()
        with patch("server.stop_server"), patch("server.subprocess.Popen", side_effect=spawn) as popen:
            with redirect_stdout(out):
                self.assertFalse(server.start_server(timeout=0, exe_path=executable))
        self.assertEqual(popen.call_count, 1)
        self.assertIn("42", out.getvalue())
        self.assertIn("startup permission denied", out.getvalue())
        for path in (server.PID_FILE, server.STATE_FILE, server.TOKEN_FILE):
            self.assertFalse(os.path.exists(path))

    @unittest.skipIf(IS_WINDOWS, "POSIX shell fixture")
    def test_real_process_immediate_exit_returns_false(self):
        executable = os.path.join(self._sandbox_dir, "server.sh")
        with open(executable, "w") as stream:
            stream.write("#!/bin/sh\necho 'real startup failure'\nexit 23\n")
        out = io.StringIO()
        with patch("server.stop_server"), redirect_stdout(out):
            self.assertFalse(server.start_server(timeout=0, exe_path=executable))
        self.assertIn("exit code 23", out.getvalue())
        self.assertIn("real startup failure", out.getvalue())
        self.assertFalse(os.path.exists(server.STATE_FILE))

    def test_spawn_permission_failure_returns_false(self):
        executable = os.path.join(self._sandbox_dir, "server.sh")
        with open(executable, "w") as stream:
            stream.write("#!/bin/sh\n")
        out = io.StringIO()
        with patch("server.stop_server"), patch("server.subprocess.Popen", side_effect=PermissionError("denied")):
            with redirect_stdout(out):
                self.assertFalse(server.start_server(timeout=0, exe_path=executable))
        self.assertIn("denied", out.getvalue())
        self.assertFalse(os.path.exists(server.TOKEN_FILE))

    def test_missing_executable_returns_false(self):
        out = io.StringIO()
        with patch("server.find_server_binary", return_value=None):
            with patch("server.find_running_server_pids", return_value=[]):
                with redirect_stdout(out):
                    self.assertFalse(server.start_server(timeout=0))
        self.assertIn("Server executable not found", out.getvalue())

    def test_start_server_appends_port_and_custom_settings_and_extra_args(self):
        srv_file = os.path.join(self._sandbox_dir, "NanosWorldServer.sh")
        with open(srv_file, "w") as f:
            f.write("#!/bin/sh\n")
        with patch("server.find_server_binary", return_value=srv_file):
            with patch("server.find_running_server_pids", return_value=[]):
                with patch("server.subprocess.Popen") as mock_popen:
                    mock_proc = MagicMock(pid=12345, stdin=MagicMock())
                    mock_proc.wait.side_effect = subprocess.TimeoutExpired("server", 1)
                    mock_popen.return_value = mock_proc
                    res = server.start_server(
                        timeout=0,
                        port=7020,
                        custom_settings="dev_mode=true",
                        extra_args="--enable_unsafe_libs --map 'my map'",
                    )
                    self.assertTrue(res)

                    call_args = mock_popen.call_args_list[0][0][0]
                    self.assertIn("--port", call_args)
                    self.assertIn("7020", call_args)
                    self.assertIn("--custom_settings", call_args)
                    self.assertIn("dev_mode=true", call_args)
                    self.assertIn("--enable_unsafe_libs", call_args)
                    self.assertIn("--map", call_args)
                    self.assertIn("my map", call_args)

    def test_start_server_empty_extra_args_not_appended(self):
        srv_file = os.path.join(self._sandbox_dir, "NanosWorldServer.sh")
        with open(srv_file, "w") as f:
            f.write("#!/bin/sh\n")
        with patch("server.find_server_binary", return_value=srv_file):
            with patch("server.find_running_server_pids", return_value=[]):
                with patch("server.subprocess.Popen") as mock_popen:
                    mock_proc = MagicMock(pid=12345, stdin=MagicMock())
                    mock_proc.wait.side_effect = subprocess.TimeoutExpired("server", 1)
                    mock_popen.return_value = mock_proc
                    out = io.StringIO()
                    with redirect_stdout(out):
                        res = server.start_server(timeout=0, extra_args="")
                    self.assertTrue(res)
                    self.assertIn("Server launched", out.getvalue())
                    self.assertIn("readiness has not been checked", out.getvalue())
                    self.assertNotIn("started successfully", out.getvalue())
                    self.assertTrue(os.path.exists(server.STATE_FILE))

                    call_args = mock_popen.call_args_list[0][0][0]
                    self.assertNotIn("", call_args[1:])
                    self.assertNotIn("--port", call_args)
                    self.assertNotIn("--custom_settings", call_args)


@unittest.skipIf(IS_WINDOWS, "POSIX-only: /proc process scanning")
class FindRunningPidsTests(SandboxTestCase):
    def test_detects_stub_server_process(self):
        pid = spawn_stub_process(self._sandbox_dir)
        try:
            pids = server.find_running_server_pids()
            self.assertIn(pid, pids)
        finally:
            os.kill(pid, 9)


if __name__ == "__main__":
    unittest.main()

class IPCStartupRaceTests(SandboxTestCase):
    def test_connection_refused_retried_before_sending_once(self):
        from unittest.mock import MagicMock
        failed, ready = MagicMock(), MagicMock()
        failed.connect.side_effect = ConnectionRefusedError('daemon booting')
        ready.recv.side_effect = [b'players output', b'']
        with patch('server.find_running_server_pids', return_value=[42]), \
                patch('server.get_session_token', return_value='token'), \
                patch('server.socket.socket', side_effect=[failed, ready]), \
                patch('server.time.sleep'), redirect_stdout(io.StringIO()):
            self.assertTrue(server.execute_command('players'))
        failed.close.assert_called_once()
        failed.sendall.assert_not_called()
        ready.sendall.assert_called_once_with(b'token\nplayers')
