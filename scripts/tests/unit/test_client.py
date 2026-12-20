#!/usr/bin/env python3
"""Unit tests for client.py (pure logic, no real Nanos binaries)."""

import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import support  # noqa: F401  (adds scripts/ to sys.path)
import client
from support import SandboxTestCase


def process(pid=5, marker="-NanosMiddlewareLaunch=test", created="2026-10-07"):
    return {"pid": pid, "created": created, "executable": r"C:\Games\NanosWorld-Win64-Shipping.exe", "command": marker}


def tracked(pid=5):
    return {"pid": pid, "identity": process(pid), "launch_marker": "-NanosMiddlewareLaunch=test"}


class SplitWindowsArgsTests(unittest.TestCase):
    def test_empty_and_none(self):
        self.assertEqual(client.split_windows_args(""), [])
        self.assertEqual(client.split_windows_args(None), [])

    def test_list_passthrough(self):
        self.assertEqual(client.split_windows_args(["-a", "-b"]), ["-a", "-b"])

    def test_standard_flags(self):
        self.assertEqual(
            client.split_windows_args("-windowed -ResX=1280 -ResY=720 -nosound"),
            ["-windowed", "-ResX=1280", "-ResY=720", "-nosound"],
        )

    def test_preserves_windows_backslashes_in_paths(self):
        self.assertEqual(
            client.split_windows_args(r'-logfile="C:\Program Files\nanos\log.txt" -windowed'),
            [r"-logfile=C:\Program Files\nanos\log.txt", "-windowed"],
        )

    def test_quoted_values_with_spaces(self):
        self.assertEqual(
            client.split_windows_args('-custom_flag="value with spaces" -d3d11'),
            ["-custom_flag=value with spaces", "-d3d11"],
        )


class ResolveClientPathTests(unittest.TestCase):
    def test_explicit_existing_path(self):
        with patch("client.os.path.exists", return_value=True):
            self.assertEqual(client.resolve_client_path("/tmp/NanosWorld.exe"), "/tmp/NanosWorld.exe")

    def test_explicit_missing_path_returned_as_is(self):
        with patch("client.os.path.exists", return_value=False):
            self.assertEqual(
                client.resolve_client_path("C:\\Missing\\NanosWorld.exe"),
                "C:\\Missing\\NanosWorld.exe",
            )

    def test_default_linux_path_used(self):
        with patch("client.sys.platform", "linux"):
            with patch("client.os.path.exists", return_value=True):
                self.assertEqual(client.resolve_client_path(), client.DEFAULT_CLIENT_PATH_WSL)

    def test_default_drive_fallback(self):
        expected = "/mnt/d/Program Files (x86)/Steam/steamapps/common/nanos-world/NanosWorld.exe"
        with patch("client.sys.platform", "linux"):
            with patch("client.os.path.exists", side_effect=lambda p: p == expected):
                self.assertEqual(client.resolve_client_path(), expected)

    def test_regular_install_is_preferred_over_playtest_install(self):
        regular = "/mnt/d/Program Files (x86)/Steam/steamapps/common/nanos-world/NanosWorld.exe"
        playtest = client.PLAYTEST_CLIENT_PATH_WSL
        with patch("client.sys.platform", "linux"):
            with patch("client.os.path.exists", side_effect=lambda p: p in {regular, playtest}):
                self.assertEqual(client.resolve_client_path(), regular)

    def test_playtest_install_used_when_regular_install_is_missing(self):
        expected = client.PLAYTEST_CLIENT_PATH_WSL
        with patch("client.sys.platform", "linux"):
            with patch("client.os.path.exists", side_effect=lambda p: p == expected):
                self.assertEqual(client.resolve_client_path(), expected)

    def test_default_windows_path(self):
        with patch("client.sys.platform", "win32"):
            self.assertEqual(client.resolve_client_path(), client.DEFAULT_CLIENT_PATH_WIN)


class ResolveConnectAddressTests(unittest.TestCase):
    def test_win32_returns_unchanged(self):
        with patch("client.sys.platform", "win32"):
            self.assertEqual(client.resolve_connect_address("127.0.0.1:7777"), "127.0.0.1:7777")

    def test_non_loopback_unchanged(self):
        with patch("client.sys.platform", "linux"):
            self.assertEqual(client.resolve_connect_address("192.168.1.5:7777"), "192.168.1.5:7777")

    def test_loopback_rewritten_to_wsl_ip(self):
        with patch("client.sys.platform", "linux"):
            with patch("client.get_wsl_ip", return_value="172.20.1.2"):
                self.assertEqual(client.resolve_connect_address("127.0.0.1:7777"), "172.20.1.2:7777")
                self.assertEqual(client.resolve_connect_address("localhost:7777"), "172.20.1.2:7777")
                self.assertEqual(client.resolve_connect_address("::1:7777"), "172.20.1.2:7777")

    def test_loopback_without_wsl_ip_unchanged(self):
        with patch("client.sys.platform", "linux"):
            with patch("client.get_wsl_ip", return_value=None):
                self.assertEqual(client.resolve_connect_address("127.0.0.1:7777"), "127.0.0.1:7777")

    def test_empty_connect_unchanged(self):
        with patch("client.sys.platform", "linux"):
            self.assertEqual(client.resolve_connect_address(""), "")


class ResolveClientTimeoutTests(unittest.TestCase):
    def test_mode_specific_defaults(self):
        self.assertEqual(client.resolve_client_timeout(None, light=True), 1200)
        self.assertEqual(client.resolve_client_timeout(None, light=False), 600)

    def test_explicit_timeout_is_preserved_for_each_mode(self):
        self.assertEqual(client.resolve_client_timeout(42, light=True), 42)
        self.assertEqual(client.resolve_client_timeout(42, light=False), 42)


class GetWslIpTests(unittest.TestCase):
    def test_hostname_i_first_non_loopback(self):
        res = SimpleNamespace(returncode=0, stdout="127.0.0.1 172.20.1.2 172.20.1.3\n")
        with patch("client.sys.platform", "linux"):
            with patch("client.subprocess.run", return_value=res):
                self.assertEqual(client.get_wsl_ip(), "172.20.1.2")

    def test_ip_addr_fallback(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == "hostname":
                return SimpleNamespace(returncode=1, stdout="")
            return SimpleNamespace(
                returncode=0,
                stdout="2: eth0: <BROADCAST,MULTICAST,UP>\n    inet 127.0.0.1/8 scope host lo\n    inet 172.20.1.2/16 brd 172.20.255.255\n",
            )

        with patch("client.sys.platform", "linux"):
            with patch("client.subprocess.run", side_effect=fake_run):
                self.assertEqual(client.get_wsl_ip(), "172.20.1.2")

    def test_windows_returns_none(self):
        with patch("client.sys.platform", "win32"):
            self.assertIsNone(client.get_wsl_ip())


class ClientsStateTests(SandboxTestCase):
    def test_roundtrip(self):
        self.assertEqual(client.load_clients_state(), [])
        client.save_clients_state([{"pid": 1, "light": True}])
        self.assertEqual(client.load_clients_state(), [{"pid": 1, "light": True}])

    def test_corrupt_file_returns_empty_list(self):
        os.makedirs(".logs", exist_ok=True)
        with open(client.CLIENTS_STATE_FILE, "w") as f:
            f.write("{not json")
        self.assertEqual(client.load_clients_state(), [])


class StopClientsTests(SandboxTestCase):
    def test_no_records_never_stops_unrelated_clients(self):
        with patch("client.client_processes.snapshot", return_value={5: process()}), \
                patch("client.subprocess.run") as run:
            self.assertTrue(client.stop_clients())
            self.assertFalse(client.stop_clients(5))
        run.assert_not_called()

    def test_unavailable_query_preserves_state(self):
        client.save_clients_state([tracked()])
        with patch("client.client_processes.snapshot", return_value=None), \
                patch("client.subprocess.run") as run:
            self.assertFalse(client.stop_clients())
        run.assert_not_called()
        self.assertEqual(client.load_clients_state(), [tracked()])

    def test_legacy_record_is_never_killed(self):
        client.save_clients_state([{"pid": 5}])
        with patch("client.client_processes.snapshot", return_value={5: process()}), \
                patch("client.subprocess.run") as run:
            self.assertFalse(client.stop_clients())
        run.assert_not_called()
        self.assertEqual(client.load_clients_state(), [{"pid": 5}])

    def test_graceful_shutdown_targets_only_owned_pid(self):
        client.save_clients_state([tracked()])
        with patch("client.client_processes.snapshot", side_effect=[{5: process(), 9: process(9)}, {}, {}]), \
                patch("client.subprocess.run") as run, patch("client.sys.platform", "linux"):
            self.assertTrue(client.stop_clients())
        self.assertEqual(run.call_args.args[0], ["taskkill.exe", "/PID", "5"])
        self.assertEqual(client.load_clients_state(), [])

    def test_reused_pid_is_not_force_killed(self):
        client.save_clients_state([tracked()])
        reused = {5: process(created="different")}
        with patch("client.client_processes.snapshot", side_effect=[{5: process()}, reused, reused]), \
                patch("client.subprocess.run") as run, patch("client.sys.platform", "linux"):
            self.assertTrue(client.stop_clients())
        self.assertEqual(run.call_count, 1)

    def test_force_failure_preserves_state(self):
        client.save_clients_state([tracked()])
        with patch("client.client_processes.snapshot", return_value={5: process()}), \
                patch("client.subprocess.run") as run, \
                patch("client.time.monotonic", side_effect=[0, 5]), patch("client.sys.platform", "linux"):
            self.assertFalse(client.stop_clients())
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ["taskkill.exe", "/F", "/T", "/PID", "5"])
        self.assertEqual(client.load_clients_state(), [tracked()])


class ResolveRealClientPidTests(unittest.TestCase):
    def test_shipping_child_selected_instead_of_tagged_launcher(self):
        launcher = {**process(9), 'executable': r'C:\Games\NanosWorld.exe'}
        with patch('client.client_processes.snapshot', return_value={9: launcher, 5: process()}), \
                patch('client.time.monotonic', return_value=100):
            self.assertEqual(client.resolve_real_client_pid([], '-NanosMiddlewareLaunch=test'), 5)

    def test_launcher_only_is_not_a_verified_game(self):
        launcher = {**process(9), 'executable': r'C:\Games\NanosWorld.exe'}
        with patch('client.client_processes.snapshot', return_value={9: launcher}), \
                patch('client.time.monotonic', side_effect=[100, 101, 111]), patch('client.time.sleep'):
            self.assertIsNone(client.resolve_real_client_pid([], '-NanosMiddlewareLaunch=test'))

    def test_returns_marked_pid_among_unrelated_new_processes(self):
        with patch("client.client_processes.snapshot", return_value={5: process(), 9: process(9, "other")}), \
                patch("client.time.monotonic", return_value=100):
            self.assertEqual(client.resolve_real_client_pid([], "-NanosMiddlewareLaunch=test"), 5)

    def test_ambiguity_returns_none(self):
        with patch("client.client_processes.snapshot", return_value={5: process(), 9: process(9)}), \
                patch("client.time.monotonic", return_value=100):
            self.assertIsNone(client.resolve_real_client_pid([], "-NanosMiddlewareLaunch=test"))

    def test_unavailable_returns_none(self):
        with patch("client.client_processes.snapshot", return_value=None), \
                patch("client.time.monotonic", return_value=100):
            self.assertIsNone(client.resolve_real_client_pid([], "-NanosMiddlewareLaunch=test"))

    def test_timeout_returns_none(self):
        with patch("client.time.monotonic", side_effect=[100, 111]):
            self.assertIsNone(client.resolve_real_client_pid([], "marker"))


class RecentAutoStopsTests(SandboxTestCase):
    def test_empty_when_no_logs_dir(self):
        self.assertEqual(client.recent_auto_stops(), [])

    def test_ignores_non_watcher_logs(self):
        os.makedirs(".logs", exist_ok=True)
        with open(".logs/other.log", "w") as f:
            f.write("[Auto-Stop] bogus\n")
        self.assertEqual(client.recent_auto_stops(), [])

    def test_collects_auto_stop_lines(self):
        os.makedirs(".logs", exist_ok=True)
        with open(".logs/watcher_1.log", "w") as f:
            f.write("[Auto-Stop] Client PID 1 exceeded timeout of 600s.\n")
        with open(".logs/watcher_2.log", "w") as f:
            f.write("some other line\n[Auto-Stop] Client PID 2 exceeded timeout of 600s.\n")
        events = client.recent_auto_stops()
        self.assertEqual(len(events), 2)
        self.assertIn("PID 1", events[0])
        self.assertIn("PID 2", events[1])


class ClearClientCacheTests(SandboxTestCase):
    def _make_cache(self, pkg="collider"):
        saved = os.path.join(self._sandbox_dir, "Saved")
        pkg_dir = os.path.join(saved, "Packages", pkg)
        alt_dir = os.path.join(saved, "Packages", "_1", pkg)
        os.makedirs(pkg_dir)
        os.makedirs(alt_dir)
        with open(os.path.join(pkg_dir, "Index.lua"), "w") as f:
            f.write("-- cache")
        with open(os.path.join(alt_dir, "Index.lua"), "w") as f:
            f.write("-- cache")
        return saved

    def test_requires_target(self):
        out = io.StringIO()
        with patch("client.find_running_client_pids", return_value=[]):
            with patch("read_logs.resolve_client_saved_dir", return_value=os.path.join(self._sandbox_dir, "Saved")):
                with redirect_stdout(out):
                    self.assertFalse(client.clear_client_cache())
        self.assertIn("specify --package", out.getvalue())

    def test_clears_both_roots_for_package(self):
        saved = self._make_cache("collider")
        with patch("client.find_running_client_pids", return_value=[]):
            with patch("read_logs.resolve_client_saved_dir", return_value=saved):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(client.clear_client_cache(package_name="collider"))
        self.assertFalse(os.path.exists(os.path.join(saved, "Packages", "collider")))
        self.assertFalse(os.path.exists(os.path.join(saved, "Packages", "_1", "collider")))
        self.assertIn("Removed client cache", out.getvalue())

    def test_clear_all_removes_whole_packages_dir(self):
        saved = self._make_cache("collider")
        with patch("client.find_running_client_pids", return_value=[]):
            with patch("read_logs.resolve_client_saved_dir", return_value=saved):
                with redirect_stdout(io.StringIO()):
                    self.assertTrue(client.clear_client_cache(all_packages=True))
        self.assertFalse(os.path.exists(os.path.join(saved, "Packages")))

    def test_missing_cache_dir_reports(self):
        out = io.StringIO()
        with patch("read_logs.resolve_client_saved_dir", return_value=os.path.join(self._sandbox_dir, "Saved")):
            with redirect_stdout(out):
                self.assertFalse(client.clear_client_cache(package_name="nope"))
        self.assertIn("not found", out.getvalue())


class ClientStatusTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("client.client_processes.snapshot", return_value={}))

    def test_stopped(self):
        with patch("client.find_running_client_pids", return_value=[]):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertFalse(client.client_status())
        self.assertIn("STOPPED", out.getvalue())

    def test_stopped_surfaces_auto_stop(self):
        os.makedirs(".logs", exist_ok=True)
        with open(".logs/watcher_42.log", "w", encoding="utf-8") as f:
            f.write("[Auto-Stop] Client PID 42 exceeded timeout of 600s. Shutting down...\n")
        with patch("client.find_running_client_pids", return_value=[]):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertFalse(client.client_status())
        self.assertIn("Note: [Auto-Stop] Client PID 42", out.getvalue())

    def test_running(self):
        client.save_clients_state(
            [{**tracked(7), "spawn_time": 1000, "timeout": 300, "light": True, "connect": "127.0.0.1:7777"}]
        )
        with patch("client.client_processes.snapshot", return_value={7: process(7)}):
            with patch("client.time.time", return_value=1060):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(client.client_status())
        text = out.getvalue()
        self.assertIn("RUNNING", text)
        self.assertIn("light (-nullrhi -log)", text)
        self.assertIn("uptime: 60s", text)
        self.assertIn("auto-stop in 240s", text)

    def test_running_reports_extra_args(self):
        client.save_clients_state(
            [
                {
                    **tracked(7),
                    "spawn_time": 1000,
                    "timeout": 300,
                    "light": True,
                    "connect": "127.0.0.1:7777",
                    "extra_args": "-windowed -ResX=1280 -nosound",
                }
            ]
        )
        with patch("client.client_processes.snapshot", return_value={7: process(7)}):
            with patch("client.time.time", return_value=1060):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(client.client_status())
        text = out.getvalue()
        self.assertIn("extra_args: '-windowed -ResX=1280 -nosound'", text)

    def test_running_auto_stop_clamped_at_zero(self):
        client.save_clients_state(
            [{**tracked(7), "spawn_time": 1000, "timeout": 30, "light": True, "connect": "127.0.0.1:7777"}]
        )
        with patch("client.client_processes.snapshot", return_value={7: process(7)}):
            with patch("client.time.time", return_value=2000):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(client.client_status())
        self.assertIn("auto-stop in 0s", out.getvalue())


class SteamRunningTests(SandboxTestCase):
    def test_windows_and_wsl_query_windows_steam(self):
        for platform, command in (("win32", "tasklist"), ("linux", "tasklist.exe")):
            with self.subTest(platform=platform), patch("client.sys.platform", platform), \
                    patch("client.subprocess.run", return_value=SimpleNamespace(
                        returncode=0, stdout='"STEAM.EXE","123","Console","1","10 K"\n')) as run:
                self.assertTrue(client.steam_running("/mnt/c/game/NanosWorld.exe"))
                self.assertEqual(run.call_args.args[0], [command, "/FI", "IMAGENAME eq steam.exe", "/FO", "CSV", "/NH"])
                self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_absent_windows_steam_and_helpers_do_not_match(self):
        for stdout in ('INFO: No tasks are running which match the specified criteria.',
                       '"steamwebhelper.exe","123","Console","1","10 K"\n'):
            with self.subTest(stdout=stdout), patch("client.sys.platform", "linux"), \
                    patch("client.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=stdout)):
                self.assertFalse(client.steam_running("NanosWorld.exe"))

    def test_native_linux_uses_exact_process_name(self):
        for code, expected in ((0, True), (1, False), (2, None)):
            with self.subTest(code=code), patch("client.sys.platform", "linux"), \
                    patch("client.subprocess.run", return_value=SimpleNamespace(returncode=code, stdout="")) as run:
                self.assertIs(client.steam_running("/opt/custom-client"), expected)
                self.assertEqual(run.call_args.args[0], ["pgrep", "-x", "steam"])

    def test_failed_windows_query_is_unknown(self):
        with patch("client.subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="")):
            self.assertIsNone(client.steam_running("NanosWorld.exe"))

    def test_missing_or_timed_out_process_query_is_unknown(self):
        for error in (FileNotFoundError(), client.subprocess.TimeoutExpired("tasklist", 5)):
            with self.subTest(error=error), patch("client.subprocess.run", side_effect=error):
                self.assertIsNone(client.steam_running("NanosWorld.exe"))


class StartClientTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.steam_check = self.enterContext(patch("client.steam_running", return_value=True))
        self.enterContext(patch("client.uuid.uuid4", return_value=SimpleNamespace(hex="test")))
        self.enterContext(patch("client.client_processes.snapshot", return_value={pid: process(pid) for pid in (123, 11111, 22222)}))
        self.enterContext(patch("client.start_health_monitor", return_value=True))


    def test_missing_steam_blocks_launch_without_changing_state(self):
        client.save_clients_state([{"pid": 42}])
        self.steam_check.return_value = False
        output = io.StringIO()
        with patch("client.resolve_client_path", return_value="/tmp/NanosWorld.exe"), \
                patch("client.os.path.exists", return_value=True), \
                patch("client.subprocess.Popen") as spawn, redirect_stdout(output):
            self.assertFalse(client.start_client())
        spawn.assert_not_called()
        self.assertEqual(client.load_clients_state(), [{"pid": 42}])
        for message in ("STEAM_NOT_RUNNING", "Ask the user to start Steam", "continue", "stop"):
            self.assertIn(message, output.getvalue())

    def test_unavailable_steam_check_launches_with_window_monitoring(self):
        self.steam_check.return_value = None
        with patch("client.os.path.exists", return_value=True), \
                patch("client.find_running_client_pids", return_value=[]), \
                patch("client.resolve_real_client_pid", return_value=123), \
                patch("client.resolve_connect_address", return_value="127.0.0.1:7777"), \
                patch("client.start_health_monitor", return_value=True) as monitor, \
                patch("client.subprocess.Popen") as spawn, redirect_stdout(io.StringIO()) as output:
            self.assertTrue(client.start_client(timeout=0))
        spawn.assert_called_once()
        monitor.assert_called_once()
        self.assertIn("STEAM_CHECK_UNAVAILABLE", output.getvalue())
        self.assertNotIn("Ask the user to start Steam", output.getvalue())

    def test_bypass_does_not_query_steam(self):
        with patch("client.os.path.exists", return_value=True), \
                patch("client.find_running_client_pids", return_value=[]), \
                patch("client.resolve_real_client_pid", return_value=123), \
                patch("client.resolve_connect_address", return_value="127.0.0.1:7777"), \
                patch("client.start_health_monitor", return_value=False), \
                patch("client.subprocess.Popen"), redirect_stdout(io.StringIO()):
            self.assertTrue(client.start_client(timeout=0, skip_steam_check=True))
        self.steam_check.assert_not_called()

    def test_start_client_appends_extra_args(self):
        with patch("client.resolve_client_path", return_value="/tmp/NanosWorld.exe"):
            with patch("client.get_wsl_ip", return_value=None):
                with patch("client.find_running_client_pids", return_value=[]):
                    with patch("os.path.exists", return_value=True):
                        with patch("client.resolve_real_client_pid", return_value=11111):
                            with patch("client.subprocess.Popen") as mock_popen:
                                mock_proc = unittest.mock.MagicMock(pid=11111)
                                mock_popen.return_value = mock_proc
                                res = client.start_client(
                                    connect="127.0.0.1:7777",
                                    light=True,
                                    count=1,
                                    timeout=0,
                                    extra_args="-windowed -ResX=1280 -nosound",
                                )
                                self.assertTrue(res)

                                cmd = mock_popen.call_args_list[0][0][0]
                                self.assertIn("-windowed", cmd)
                                self.assertIn("-ResX=1280", cmd)
                                self.assertIn("-nosound", cmd)

                                state = client.load_clients_state()
                                self.assertEqual(len(state), 1)
                                self.assertEqual(state[0]["extra_args"], "-windowed -ResX=1280 -nosound")

    def test_start_client_without_extra_args(self):
        with patch("client.resolve_client_path", return_value="/tmp/NanosWorld.exe"):
            with patch("client.get_wsl_ip", return_value=None):
                with patch("client.find_running_client_pids", return_value=[]):
                    with patch("os.path.exists", return_value=True):
                        with patch("client.resolve_real_client_pid", return_value=22222):
                            with patch("client.subprocess.Popen") as mock_popen:
                                mock_proc = unittest.mock.MagicMock(pid=22222)
                                mock_popen.return_value = mock_proc
                                res = client.start_client(
                                    connect="127.0.0.1:7777",
                                    light=True,
                                    count=1,
                                    timeout=0,
                                )
                                self.assertTrue(res)

                                cmd = mock_popen.call_args_list[0][0][0]
                                self.assertEqual(
                                    cmd,
                                    ["/tmp/NanosWorld.exe", "-NanosMiddlewareLaunch=test", "-steam_app=playtest", "+connect", "127.0.0.1:7777", "-nullrhi", "-log"],
                                )


if __name__ == "__main__":
    unittest.main()

class HealthMonitorTests(SandboxTestCase):
    def test_monitor_failure_is_visible_and_console_warning_has_recovery(self):
        with patch('window_capture._python_command', side_effect=RuntimeError('no Python')):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertFalse(client.start_health_monitor(42, 123.0))
            self.assertIn('QuickEdit', output.getvalue())
            self.assertIn('Enter/Escape', output.getvalue())


class ClientOutputFallbackTests(SandboxTestCase):
    """Attributed client output belongs to the owning runtime, not the host log."""

    def test_default_action_requires_the_owning_runtime_context(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertFalse(client.client_output(player=7))
        self.assertIn("owning runtime context", output.getvalue())

    def test_default_action_never_reads_the_global_client_log_as_evidence(self):
        output = io.StringIO()
        with redirect_stdout(output):
            client.client_output(channel=True, cursor='{"run_id":"r"}')
        self.assertNotIn("NanosWorldCore", output.getvalue())
