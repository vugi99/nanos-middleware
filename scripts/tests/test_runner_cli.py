#!/usr/bin/env python3
"""Unit tests for runner.py CLI dispatch wiring (no subprocess side effects)."""

import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import support  # noqa: F401  (adds scripts/ to sys.path before imports)
import runner
from support import SCRIPTS_DIR

standalone = importlib.import_module("standalone")


def run_cli(argv):
    with patch.object(sys, "argv", ["runner.py"] + argv):
        with redirect_stdout(io.StringIO()):
            runner.main()


class RunnerCliTests(unittest.TestCase):
    def test_host_status_includes_authenticated_steam_receipt(self):
        host = {"token": "private", "heartbeat": 123}
        receipt = {
            "ok": True,
            "host_state": {"status": "healthy", "degraded": False},
        }
        output = io.StringIO()
        previous_cwd = os.getcwd()
        try:
            with (
                patch("runner.windows_host.endpoint", return_value=host),
                patch("runner.windows_host.request", return_value=receipt) as request,
                patch("runner.windows_host.available", return_value=True),
                redirect_stdout(output),
            ):
                runner.main(["host", "status"])
        finally:
            os.chdir(previous_cwd)
        document = json.loads(output.getvalue())
        self.assertTrue(document["available"])
        self.assertNotIn("token", document["host"])
        self.assertEqual(document["steam"], receipt)
        request.assert_called_once_with("steam_status", host=host)

    def test_host_start_stale_repair_flag(self):
        with patch('runner.windows_host.start') as start:
            run_cli(['host', 'start', '--repair-stale'])
        start.assert_called_once_with(None, None, repair=True)

    def test_host_repair_requires_start(self):
        with patch('runner.windows_host.request') as request:
            with self.assertRaises(SystemExit) as raised:
                run_cli(['host', 'stop', '--repair-stale'])
        self.assertEqual(raised.exception.code, 2)
        request.assert_not_called()

    def test_server_start_failure_exits_nonzero(self):
        with patch("runner.server.start_server", return_value=False):
            with self.assertRaises(SystemExit) as raised:
                run_cli(["server", "start"])
        self.assertEqual(raised.exception.code, 1)

    def test_server_start(self):
        with patch("runner.server.start_server") as m:
            run_cli(["server", "start", "--timeout", "10", "--offline"])
        m.assert_called_once_with(timeout=10, offline=True, exe_path=None, port=None, custom_settings=None, extra_args="", max_memory_mb=1024, memory_cgroup_root=None, require_cgroup=False)

    def test_server_default_timeout_and_help(self):
        with patch("runner.server.start_server") as start:
            run_cli(["server", "start"])
        self.assertEqual(start.call_args.kwargs["timeout"], 1200)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            runner.main(["server", "start", "--help"])
        self.assertIn("default: 1200", output.getvalue())

    def test_server_cleanup_dispatch(self):
        with patch("standalone.install") as install:
            install.return_value.clean_stale_state.return_value = {"archive": None}
            run_cli(["server", "cleanup", "--force", "--reason", "owning host checked"])
        install.return_value.clean_stale_state.assert_called_once_with(
            force=True, reason="owning host checked")

    def test_server_start_exe(self):
        with patch("runner.server.start_server") as m:
            run_cli(["server", "start", "--exe", "/tmp/srv.sh"])
        m.assert_called_once_with(timeout=1200, offline=False, exe_path=os.path.abspath("/tmp/srv.sh"), port=None, custom_settings=None, extra_args="", max_memory_mb=1024, memory_cgroup_root=None, require_cgroup=False)

    def test_server_start_with_port(self):
        with patch("runner.server.start_server") as m:
            run_cli(["server", "start", "--port", "7020"])
        m.assert_called_once_with(timeout=1200, offline=False, exe_path=None, port=7020, custom_settings=None, extra_args="", max_memory_mb=1024, memory_cgroup_root=None, require_cgroup=False)

    def test_server_start_with_custom_settings(self):
        with patch("runner.server.start_server") as m:
            run_cli(["server", "start", "--custom-settings", "dev_mode=true, benchmark=true"])
        m.assert_called_once_with(timeout=1200, offline=False, exe_path=None, port=None, custom_settings="dev_mode=true, benchmark=true", extra_args="", max_memory_mb=1024, memory_cgroup_root=None, require_cgroup=False)

    def test_server_start_with_custom_settings_underscore_alias(self):
        with patch("runner.server.start_server") as m:
            run_cli(["server", "start", "--custom_settings", "dev_mode=true"])
        m.assert_called_once_with(timeout=1200, offline=False, exe_path=None, port=None, custom_settings="dev_mode=true", extra_args="", max_memory_mb=1024, memory_cgroup_root=None, require_cgroup=False)

    def test_server_start_extra_args(self):
        with patch("runner.server.start_server") as m:
            run_cli(["server", "start", "--extra-args", "--enable_unsafe_libs"])
        m.assert_called_once_with(timeout=1200, offline=False, exe_path=None, port=None, custom_settings=None, extra_args="--enable_unsafe_libs", max_memory_mb=1024, memory_cgroup_root=None, require_cgroup=False)

    def test_server_start_combined_options(self):
        with patch("runner.server.start_server") as m:
            run_cli(["server", "start", "--port", "7020", "--custom-settings", "mode='test'", "--extra-args", "--enable_unsafe_libs", "--offline"])
        m.assert_called_once_with(timeout=1200, offline=True, exe_path=None, port=7020, custom_settings="mode='test'", extra_args="--enable_unsafe_libs", max_memory_mb=1024, memory_cgroup_root=None, require_cgroup=False)

    def test_server_exec(self):
        with patch("runner.server.execute_command") as m:
            run_cli(["server", "exec", "package", "reload", "all"])
        m.assert_called_once_with("package reload all", wait_for=None, wait_timeout=120)

    def test_server_exec_wait_for(self):
        with patch("runner.server.execute_command") as m:
            run_cli(["server", "exec", "--wait-for", "Summary:", "--timeout", "30", "collider", "ptest", "x"])
        m.assert_called_once_with("collider ptest x", wait_for="Summary:", wait_timeout=30)

    def test_exec_shortcut(self):
        with patch("runner.server.execute_command") as m:
            run_cli(["exec", "lua_run", "print(1)"])
        m.assert_called_once_with("lua_run print(1)", wait_for=None, wait_timeout=120)

    def test_exec_shortcut_wait_for(self):
        with patch("runner.server.execute_command") as m:
            run_cli(["exec", "--wait-for", "ready", "client_lua_run", "print(2)"])
        m.assert_called_once_with("client_lua_run print(2)", wait_for="ready", wait_timeout=120)

    def test_exec_multiline_arg(self):
        with patch("runner.server.execute_command") as m:
            run_cli(["exec", "lua_run\nlocal x = 1\nprint(x)"])
        m.assert_called_once_with("lua_run\nlocal x = 1\nprint(x)", wait_for=None, wait_timeout=120)

    def test_exec_file_flag(self):
        with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False, newline="") as f:
            f.write("local a = 1\nlocal b = 2\nprint(a + b)")
            f_path = f.name
        try:
            with patch("runner.server.execute_command") as m:
                run_cli(["exec", "--file", f_path])
            m.assert_called_once_with("lua_run local a = 1\nlocal b = 2\nprint(a + b)", wait_for=None, wait_timeout=120)
        finally:
            os.remove(f_path)

    def test_exec_stdin_dash(self):
        with patch("sys.stdin", io.StringIO("local a = 10\nprint(a)")):
            with patch("runner.server.execute_command") as m:
                run_cli(["exec", "--lua", "-"])
        m.assert_called_once_with("lua_run local a = 10\nprint(a)", wait_for=None, wait_timeout=120)

    def test_explicit_lua_stdin_preserves_command_like_source(self):
        source = "lua_run = function() return 42 end\nlua_run()"
        with patch("sys.stdin", io.StringIO(source)):
            with patch("runner.server.execute_command") as execute:
                run_cli(["exec", "--lua", "-"])
        execute.assert_called_once_with("lua_run " + source, wait_for=None, wait_timeout=120)

    def test_inline_lua_preserves_command_like_source(self):
        source = "lua_run = function() return 42 end\nreturn lua_run()"
        with patch("runner.server.execute_command") as execute:
            run_cli(["exec", "--lua", source])
        execute.assert_called_once_with("lua_run " + source, wait_for=None, wait_timeout=120)

    def test_file_client_routing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "script.lua")
            with open(path, "w", encoding="utf-8", newline="") as script:
                script.write("return 1\n")
            with patch("runner.server.execute_command") as execute:
                run_cli(["server", "exec", "--file", path, "client_lua_run", "2"])
        execute.assert_called_once_with("client_lua_run 2\nreturn 1\n", wait_for=None, wait_timeout=120)

    def test_invalid_input_reports_cli_error(self):
        for component in (["exec"], ["server", "exec"]):
            for flags in (["--file", "/missing/middleware-script.lua"], ["--file", "unused", "-"], ["-"]):
                with self.subTest(component=component, flags=flags):
                    with patch("sys.stdin", io.StringIO("")):
                        with patch("runner.server.execute_command") as execute:
                            with redirect_stdout(io.StringIO()):
                                with patch("sys.stderr", io.StringIO()):
                                    with self.assertRaises(SystemExit) as error:
                                        run_cli(component + flags)
                    self.assertEqual(error.exception.code, 2)
                    execute.assert_not_called()

    def test_server_stop(self):
        with patch("runner.server.stop_server"):
            with patch("runner.signals.collect_signals"):
                run_cli(["server", "stop"])

    def test_server_status(self):
        with patch("runner.server.server_status"):
            run_cli(["server", "status"])

    def test_client_start(self):
        with patch("runner.client.start_client") as m:
            run_cli(["client", "start", "--count", "2", "--full"])
        m.assert_called_once_with(connect=None, light=False, count=2, client_path=None, timeout=None, extra_args="", skip_steam_check=False)

    def test_client_start_extra_args(self):
        with patch("runner.client.start_client") as m:
            run_cli(["client", "start", "--extra-args", "-windowed -ResX=1280 -nosound"])
        m.assert_called_once_with(
            connect=None, light=True, count=1, client_path=None, timeout=None, extra_args="-windowed -ResX=1280 -nosound", skip_steam_check=False
        )

    def test_client_start_explicit_connect_and_timeout_are_preserved(self):
        with patch("runner.client.start_client") as m:
            run_cli(["client", "start", "--connect", "192.0.2.1:7824", "--timeout", "42"])
        m.assert_called_once_with(
            connect="192.0.2.1:7824", light=True, count=1, client_path=None,
            timeout=42, extra_args="", skip_steam_check=False,
        )

    def test_client_start_bypass(self):
        with patch("runner.client.start_client", return_value=True) as launch:
            run_cli(["client", "start", "--skip-steam-check"])
        self.assertTrue(launch.call_args.kwargs["skip_steam_check"])

    def test_client_start_failure_exits_nonzero(self):
        with patch("runner.client.start_client", return_value=False), self.assertRaises(SystemExit) as raised:
            run_cli(["client", "start"])
        self.assertEqual(raised.exception.code, 1)

    def test_standalone_client_start_failure_exits_nonzero(self):
        with patch("runner.client.start_client", return_value=False), self.assertRaises(SystemExit) as raised:
            runner.client.main(["start"])
        self.assertEqual(raised.exception.code, 1)

    def test_standalone_client_start_uses_dynamic_defaults(self):
        with patch("runner.client.start_client", return_value=True) as launch:
            runner.client.main(["start"])
        launch.assert_called_once_with(
            connect=None,
            light=True,
            count=1,
            client_path=None,
            timeout=None,
            extra_args="",
            skip_steam_check=False,
        )

    def test_standalone_client_start_bypass(self):
        with patch("runner.client.start_client", return_value=True) as launch:
            runner.client.main(["start", "--skip-steam-check"])
        self.assertTrue(launch.call_args.kwargs["skip_steam_check"])

    def test_client_stop(self):
        with patch("runner.client.stop_clients") as m:
            with patch("runner.signals.collect_signals"):
                run_cli(["client", "stop", "--pid", "42"])
        m.assert_called_once_with(
            target_pid=42, wait_disconnected=False, wait_timeout=30
        )

    def test_client_stop_waits_for_server_disconnect_events(self):
        with patch("runner.client.stop_clients") as m:
            with patch("runner.signals.collect_signals"):
                run_cli(
                    [
                        "client",
                        "stop",
                        "--pid",
                        "42",
                        "--wait-disconnected",
                        "--wait-timeout",
                        "7.5",
                    ]
                )
        m.assert_called_once_with(
            target_pid=42, wait_disconnected=True, wait_timeout=7.5
        )

    def test_client_status(self):
        with patch("runner.client.client_status"):
            run_cli(["client", "status"])

    def test_unified_status_outputs_runtime_snapshot(self):
        output = io.StringIO()
        runtime = type(
            "StatusRuntime",
            (),
            {"status_snapshot": lambda self: {"server": {"state": "STOPPED"}}},
        )()
        with patch("standalone.install", return_value=runtime):
            with redirect_stdout(output):
                runner.main(["status"])
        self.assertEqual(json.loads(output.getvalue()), {"server": {"state": "STOPPED"}})

    def test_status_snapshot_includes_server_clients_session_and_host(self):
        class RuntimeFixture:
            def owned_server(self):
                return {
                    "pid": 41,
                    "port": 7124,
                    "run_id": "session-a",
                    "timeout": 80,
                    "spawn_time": 50,
                    "memory": {
                        "limit_mb": 512,
                        "rss_bytes": 1024,
                        "backend": "rss-watchdog",
                        "cgroup_bytes": None,
                        "cgroup_peak_bytes": None,
                        "diagnostic": None,
                    },
                }

            def process_status(self, record):
                return "alive" if record["pid"] in (41, 52) else "dead"

            def owned_clients(self):
                return [{"pid": 52, "connect": "127.0.0.1:7124"}]

            def client_health(self):
                return [{"code": "CLIENT_HEALTH_UNAVAILABLE", "pid": 52, "process_status": "alive"}]

            def signals(self, include_client_health=True):
                return {"clients_connected": 1, "clients_ready": 1}

        with tempfile.TemporaryDirectory() as root:
            with patch("standalone.time.time", return_value=100):
                with patch(
                    "windows_host.endpoint",
                    return_value={"token": "private", "port": 43210},
                ):
                    snapshot = standalone.runtime_status_snapshot(
                        RuntimeFixture(), root, "worker-a"
                    )
            self.assertEqual(snapshot["clients"]["health_errors"][0]["code"], "CLIENT_HEALTH_UNAVAILABLE")
            self.assertEqual(snapshot["clients"]["health_errors"][0]["process_status"], "alive")
            self.assertEqual(
                snapshot["server"],
                {
                    "state": "RUNNING",
                    "port_conflicts": [],
                    "context": None,
                    "owner": None,
                    "pid": 41,
                    "udp_port": 7124,
                    "auto_stop_in_seconds": 30,
                    "memory": {
                        "limit_mb": 512,
                        "rss_bytes": 1024,
                        "backend": "rss-watchdog",
                        "cgroup_bytes": None,
                        "cgroup_peak_bytes": None,
                        "diagnostic": None,
                    },
                    "memory_failure": None,
                },
            )
            self.assertEqual(snapshot["clients"]["processes"][0]["pid"], 52)
            self.assertEqual(snapshot["clients"]["state"], "RUNNING")
            self.assertEqual(snapshot["clients"]["connected_count"], 1)
            self.assertTrue(snapshot["clients"]["ready"])
            self.assertEqual(
                {key: snapshot["session"][key] for key in ("active", "id", "client_context")},
                {"active": True, "id": "session-a", "client_context": "worker-a"},
            )
            self.assertTrue(snapshot["host"]["windows_bridge"]["available"])
            self.assertNotIn("token", snapshot["host"]["windows_bridge"])

    def test_logs_lines_and_tail_are_aliases(self):
        for flag in ("--lines", "--tail"):
            with self.subTest(flag=flag):
                with patch("runner.server.find_running_server_pids", return_value=[]):
                    with patch(
                        "runner.read_logs.get_server_log_path",
                        return_value=("/tmp/server.log", "active output"),
                    ):
                        with patch("runner.read_logs.read_log_file") as read_log:
                            runner.main(["logs", flag, "30"])
                read_log.assert_called_once_with(
                    "/tmp/server.log", lines=30, grep_pattern=None, since=None
                )

    def test_client_cache_clear_package(self):
        with patch("runner.client.clear_client_cache") as m:
            run_cli(["client", "cache-clear", "--package", "collider"])
        m.assert_called_once_with(package_name="collider", all_packages=False)

    def test_client_cache_clear_all(self):
        with patch("runner.client.clear_client_cache") as m:
            run_cli(["client", "cache-clear", "--all"])
        m.assert_called_once_with(package_name=None, all_packages=True)

    def test_signals_wait_exit_code_and_flags(self):
        with patch("runner.signals.wait_for", return_value=0) as m:
            with patch.object(
                sys,
                "argv",
                ["runner.py", "signals", "wait", "--server-ready", "--client-connected", "--count", "2", "--timeout", "9"],
            ):
                with self.assertRaises(SystemExit) as cm:
                    runner.main()
        self.assertEqual(cm.exception.code, 0)
        args = m.call_args[0]
        self.assertEqual(
            args[0],
            {
                "server_started": False,
                "steam_connected": False,
                "server_ready": True,
                "client_connected": True,
                "client_ready": False,
                "client_disconnected": False,
            },
        )
        self.assertEqual(args[1], 2)
        self.assertEqual(args[2], 9)

    def test_signals_wait_failure_exit_code(self):
        with patch("runner.signals.wait_for", return_value=1):
            with patch.object(sys, "argv", ["runner.py", "signals", "wait", "--server-ready"]):
                with self.assertRaises(SystemExit) as cm:
                    runner.main()
        self.assertEqual(cm.exception.code, 1)

    def test_signals_wait_aliases(self):
        with patch("runner.signals.wait_for", return_value=0) as m:
            with patch.object(
                sys,
                "argv",
                ["runner.py", "signals", "wait", "--player-join", "--player-ready", "--player-leave"],
            ):
                with self.assertRaises(SystemExit) as cm:
                    runner.main()
        self.assertEqual(cm.exception.code, 0)
        args = m.call_args[0]
        self.assertEqual(
            args[0],
            {
                "server_started": False,
                "steam_connected": False,
                "server_ready": False,
                "client_connected": True,
                "client_ready": True,
                "client_disconnected": True,
            },
        )

    def test_signals_status(self):
        with patch("runner.signals.print_status"):
            run_cli(["signals", "status"])

    def test_logs_grep(self):
        with patch("runner.read_logs.get_server_log_path", return_value=("/tmp/s.log", "active output")):
            with patch("runner.read_logs.read_log_file") as m:
                run_cli(["logs", "--target", "server", "--lines", "5", "--grep", "ERROR"])
        m.assert_called_once_with("/tmp/s.log", lines=5, grep_pattern="ERROR", since=None)

    def test_logs_since(self):
        with patch("runner.read_logs.get_server_log_path", return_value=("/tmp/s.log", "active output")):
            with patch("runner.read_logs.read_log_file") as m:
                run_cli(["logs", "--target", "server", "--since", "2026-08-13 10:00:05"])
        m.assert_called_once_with("/tmp/s.log", lines=50, grep_pattern=None, since="2026-08-13 10:00:05")

    def test_logs_clean(self):
        with patch("runner.read_logs.clean_logs") as m:
            run_cli(["logs", "--clean"])
        m.assert_called_once()

    def test_logs_list(self):
        with patch("runner.read_logs.get_server_log_path", return_value=(None, "nothing")):
            with patch("runner.read_logs.list_client_logs"):
                run_cli(["logs", "--list"])


class RunnerCliSmokeTests(unittest.TestCase):
    """Real CLI invocations that only print help text (no side effects)."""

    def _run(self, *args):
        result = subprocess.run(
            [sys.executable, os.path.join(SCRIPTS_DIR, "runner.py"), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result

    def test_main_help(self):
        res = self._run("--help")
        self.assertEqual(res.returncode, 0)
        self.assertIn("usage", res.stdout.lower())

    def test_server_help(self):
        res = self._run("server", "--help")
        self.assertEqual(res.returncode, 0)
        self.assertIn("start", res.stdout)
        self.assertIn("stop", res.stdout)

    def test_signals_wait_help(self):
        res = self._run("signals", "wait", "--help")
        self.assertEqual(res.returncode, 0)
        self.assertIn("--server-ready", res.stdout)


if __name__ == "__main__":
    unittest.main()

class NewLifecycleCliTests(unittest.TestCase):
    def test_file_wait_is_dispatched_and_failure_exits_nonzero(self):
        with patch('runner.server.execute_command', return_value=False) as execute:
            with self.assertRaises(SystemExit) as exit_status:
                run_cli(['exec', 'benchmark', '--wait-for-file', 'report.json', '--wait-for-file-max-age', '5'])
        self.assertEqual(exit_status.exception.code, 1)
        execute.assert_called_once_with('benchmark', wait_for=None, wait_timeout=120,
                                       wait_for_file='report.json', wait_for_file_max_age=5.0)

    def test_safe_force_stop_selector(self):
        with patch('runner.server.stop_server', return_value=True) as stop, patch('runner.signals.collect_signals'):
            run_cli(['server', 'stop', '--force', '--pid', '42'])
        stop.assert_called_once_with(force=True, target_pid=42, kill=False, stale_session=False)

    def test_immediate_kill_stop_selector(self):
        with patch('runner.server.stop_server', return_value=True) as stop, patch('runner.signals.collect_signals'):
            run_cli(['server', 'stop', '--force', '--kill', '--pid', '42'])
        stop.assert_called_once_with(force=True, target_pid=42, kill=True, stale_session=False)

    def test_stale_session_recovery_selector(self):
        with patch('runner.server.stop_server', return_value=True) as stop, patch('runner.signals.collect_signals'):
            run_cli(['server', 'stop', '--force', '--stale-session'])
        stop.assert_called_once_with(force=True, target_pid=None, kill=False, stale_session=True)

    def test_incompatible_wait_modes_are_usage_error(self):
        with patch('runner.server.execute_command') as execute, self.assertRaises(SystemExit):
            run_cli(['exec', 'benchmark', '--wait-for', 'Summary', '--wait-for-file', 'report.json'])
        execute.assert_not_called()


class ClientOutputCliTests(unittest.TestCase):
    def test_client_output_dispatch_uses_explicit_page_options(self):
        with patch("runner.client.client_output", return_value=True) as m:
            run_cli(
                [
                    "client",
                    "output",
                    "--player",
                    "7",
                    "--max-bytes",
                    "256",
                    "--json",
                ]
            )
        m.assert_called_once_with(
            player=7,
            request_id=None,
            channel=False,
            cursor=None,
            max_bytes=256,
            as_json=True,
        )

    def test_client_output_channel_and_cursor_are_dispatched(self):
        cursor = '{"run_id": "r", "artifact": "a.log", "inode": 1, "offset": 0}'
        with patch("runner.client.client_output", return_value=True) as m:
            run_cli(["client", "output", "--channel", "--cursor", cursor])
        m.assert_called_once_with(
            player=None,
            request_id=None,
            channel=True,
            cursor=cursor,
            max_bytes=16384,
            as_json=False,
        )

    def test_client_output_failure_exits_nonzero(self):
        with patch("runner.client.client_output", return_value=False):
            with self.assertRaises(SystemExit) as raised:
                run_cli(["client", "output"])
        self.assertEqual(raised.exception.code, 1)


class SteamCliTests(unittest.TestCase):
    def test_status_dispatches_to_steam_control(self):
        with patch("runner.steam_control.cli", return_value=0) as cli:
            run_cli(["steam", "status"])
        cli.assert_called_once_with("status", config_path=None)

    def test_action_accepts_config_after_the_positional_action(self):
        with patch("runner.steam_control.cli", return_value=0) as cli:
            run_cli(["steam", "restart", "--config", "custom.json"])
        cli.assert_called_once_with("restart", config_path="custom.json")

    def test_refusal_exits_with_the_reported_code(self):
        with patch("runner.steam_control.cli", return_value=2):
            with self.assertRaises(SystemExit) as raised:
                run_cli(["steam", "start"])
        self.assertEqual(raised.exception.code, 2)
