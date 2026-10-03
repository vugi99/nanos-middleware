"""Simulated two-context ownership, routing, checkpoints and client isolation."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nanos_middleware import Runtime, RuntimeContext, RuntimeError
from nanos_middleware.runtime import _powershell, _write


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nm-", dir="/tmp")
        self.base = Path(self.temp.name)
        self.runtimes = []
        for name in ("a", "b"):
            root = self.base / name
            root.mkdir()
            (root / "Config.toml").write_text("original")
            (root / "Packages").mkdir()
            (root / "Packages" / "shared").mkdir()
            (root / "Packages" / "shared" / "build").write_text(name)
            (root / "Packages" / "dependency").mkdir()
            (root / "Packages" / "dependency" / "build").write_text("frozen")
            exe = root / "NanosWorldServer"
            exe.write_text("#!" + sys.executable + "\n" + '''import sys
import os
from pathlib import Path
print("SUCCESS  Server started!", flush=True)
for line in sys.stdin:
    print("[echo] " + Path("Packages/shared/build").read_text() + ":" + line.strip(), flush=True)
    if "library-path" in line:
        print(os.environ["LD_LIBRARY_PATH"], flush=True)
    if "reload" in line:
        print("[middleware] Readiness reset", flush=True)
        print("[middleware] Player ready: fixture (ID: 1)", flush=True)
''')
            exe.chmod(0o755)
            self.runtimes.append(Runtime(RuntimeContext(root, self.base / (name + "s"))))

    def tearDown(self):
        for runtime in self.runtimes:
            record = runtime.owned_server()
            if record and record.get("identity"):
                runtime.stop_server(record)
        self.temp.cleanup()

    def test_two_roots_channels_and_staged_same_package_builds(self):
        cwd = os.getcwd()
        a, b = self.runtimes
        ra, rb = a.start_server(), b.start_server()
        self.assertNotEqual(ra["channel"], rb["channel"])
        self.assertNotEqual(ra["token"], rb["token"])
        a.wait("server_ready", timeout=3)
        b.wait("server_ready", timeout=3)
        lib_cursor = a.execute("library-path")
        a.wait("pattern", cursor=lib_cursor, pattern=str(a.context.root / "linux64"), timeout=3)
        ca, cb = a.execute("marker-a"), b.execute("marker-b")
        a.wait("pattern", cursor=ca, pattern="a:marker-a", timeout=3)
        b.wait("pattern", cursor=cb, pattern="b:marker-b", timeout=3)
        self.assertNotIn("marker-b", a.logs())
        self.assertNotIn("marker-a", b.logs())
        (a.context.root / "Packages/shared/build").write_text("new-a")
        before_b = b.checkpoint()
        c = a.execute("package reload shared")
        a.wait("client_ready", cursor=c, timeout=3)
        self.assertEqual(b.logs(before_b), "")
        self.assertEqual((b.context.root / "Packages/shared/build").read_text(), "b")
        self.assertEqual((a.context.root / "Packages/dependency/build").read_text(), "frozen")
        self.assertEqual((a.context.root / "Config.toml").read_text(), "original")
        a.stop_server(ra)
        self.assertEqual(b.process_status(rb), "alive")
        self.assertEqual(os.getcwd(), cwd)

    def test_restart_recovery_and_checkpoint_freshness(self):
        a = self.runtimes[0]
        first = a.start_server()
        a.wait("server_ready", timeout=3)
        c = a.execute("package reload shared")
        a.wait("client_ready", cursor=c, timeout=3)
        after = a.checkpoint()
        with self.assertRaises(TimeoutError):
            a.wait("client_ready", cursor=after, timeout=.1)
        recovered = Runtime(a.context)
        c = recovered.execute("recovered")
        recovered.wait("pattern", cursor=c, pattern="recovered", timeout=3)
        a.stop_server(first)
        second = a.start_server()
        self.assertNotEqual(first["token"], second["token"])
        with self.assertRaises(RuntimeError):
            a.logs(after)

    def test_wrong_token_and_foreign_record(self):
        a, b = self.runtimes
        ra = a.start_server()
        forged = dict(ra, token="invalid")
        with self.assertRaises(RuntimeError):
            a._request(forged, "injected")
        self.assertNotIn("injected", a.logs())
        with self.assertRaises(RuntimeError):
            b.stop_server(ra)
        self.assertEqual(a.process_status(ra), "alive")

    def test_stale_pid_identity_never_kills_and_unknown_fails(self):
        a = self.runtimes[0]
        ra = a.start_server()
        stale = dict(ra, identity="stale")
        a.stop_server(stale)
        self.assertEqual(a.process_status(ra), "alive")
        with self.assertRaises(RuntimeError):
            a.stop_server(dict(ra, identity=None))

    def test_rotation_or_truncation_rejects_cursor(self):
        a = self.runtimes[0]
        record = a.start_server()
        a.wait("server_ready", timeout=3)
        c = a.checkpoint()
        path = Path(record["log"])
        path.write_text("")
        with self.assertRaises(RuntimeError):
            a.logs(c)
        path.rename(path.with_suffix(".old"))
        path.write_text("new")
        with self.assertRaises(RuntimeError):
            a.logs(c)

    def test_wait_stops_on_process_exit_and_timeout_is_owned(self):
        a, b = self.runtimes
        ra, rb = a.start_server(timeout=.3), b.start_server()
        deadline = time.monotonic() + 3
        while a.process_status(ra) == "alive" and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(a.process_status(ra), "dead")
        with self.assertRaises(RuntimeError):
            a.wait("client_ready", timeout=3)
        self.assertEqual(b.process_status(rb), "alive")

    def test_windows_exact_identity_stop_does_not_touch_other_context(self):
        a, b = self.runtimes
        record = {"kind": "client", "platform": "windows", "pid": 123, "identity": "created",
                  "context": str(a.context.state_dir), "root": str(a.context.root), "run_id": "client-a"}
        _write(a.clients_path, [record])
        with patch("nanos_middleware.runtime._windows_identity", side_effect=[{"identity": "created"}, None, None]), patch("nanos_middleware.runtime._powershell") as ps:
            a.stop_clients([record])
            self.assertIn("ProcessId=123", ps.call_args.args[0])
            self.assertNotIn("NanosWorld.exe", ps.call_args.args[0])
        with self.assertRaises(RuntimeError):
            b.stop_clients([record])

    def test_windows_attribution_failure_is_retained(self):
        a = self.runtimes[0]
        exe = self.base / "NanosWorld.exe"
        exe.touch()
        a = Runtime(RuntimeContext(a.context.root, a.context.state_dir, client_executable=exe))
        with patch("nanos_middleware.runtime.sys.platform", "win32"), patch("nanos_middleware.runtime._powershell", return_value="234"), patch("nanos_middleware.runtime._windows_identity", return_value=None):
            with self.assertRaises(RuntimeError):
                a.start_clients(1, 7001)
        record = a.owned_clients()[0]
        self.assertEqual(record["pid"], 234)
        self.assertEqual(a.process_status(record), "unknown")

    def test_same_name_disconnect_keeps_one_ready_client(self):
        a = self.runtimes[0]
        record = a.start_server()
        a.wait("server_ready", timeout=3)
        with Path(record["log"]).open("a") as log:
            log.write("Player 'same' has connected!\nPlayer 'same' has connected!\n")
            log.write("[middleware] Player ready: same (ID: 1)\n[middleware] Player ready: same (ID: 2)\n")
            log.write("Player 'same' has disconnected.\n")
        snapshot = a.signals()
        self.assertEqual(snapshot["clients_connected"], 1)
        self.assertEqual(snapshot["clients_ready"], 1)

    def test_pattern_count_and_long_state_paths(self):
        a = self.runtimes[0]
        long_state = self.base / ("long" * 30) / ("state" * 20)
        a = Runtime(RuntimeContext(a.context.root, long_state))
        self.runtimes.append(a)
        record = a.start_server()
        self.assertLess(len(record["channel"]), 104)
        a.wait("server_ready", timeout=3)
        c = a.execute("build-marker")
        a.wait("pattern", cursor=c, pattern="build-marker", timeout=3)
        with self.assertRaises(TimeoutError):
            a.wait("pattern", cursor=c, pattern="build-marker", count=2, timeout=.1)
        a.execute("build-marker")
        a.wait("pattern", cursor=c, pattern="build-marker", count=2, timeout=3)
        self.assertTrue(a.logs(c))
        self.assertLessEqual(len(a.logs(c, max_bytes=5).encode()), 5)
        a.stop_server()
        state = a.signals()
        self.assertFalse(state["server_ready"])
        self.assertFalse(state["server_started"])

    def test_windows_launch_error_retains_unknown_capacity(self):
        a = self.runtimes[0]
        exe = self.base / "NanosWorld.exe"
        exe.touch()
        a = Runtime(RuntimeContext(a.context.root, a.context.state_dir, client_executable=exe))
        with patch("nanos_middleware.runtime.sys.platform", "win32"), patch("nanos_middleware.runtime._powershell", side_effect=RuntimeError("interop failure")):
            with self.assertRaises(RuntimeError):
                a.start_clients(1, 7001)
        record = a.owned_clients()[0]
        self.assertEqual(a.process_status(record), "unknown")
        self.assertTrue(record["ownership_uncertain"])

    def test_paginated_logs_tail_continuation_and_validation(self):
        a = self.runtimes[0]
        record = a.start_server()
        a.wait("server_ready", timeout=3)
        checkpoint = a.checkpoint()
        with Path(record["log"]).open("ab") as log:
            log.write(b"0123456789ABCDEFGHIJ")
        initial = a.read_log_page(max_bytes=5)
        self.assertEqual(initial["output"], "FGHIJ")
        self.assertTrue(initial["truncated_before"])
        self.assertFalse(initial["has_more"])
        first = a.read_log_page(checkpoint, max_bytes=7)
        self.assertEqual(first["output"], "0123456")
        self.assertFalse(first["truncated_before"])
        self.assertTrue(first["has_more"])
        second = a.read_log_page(first["cursor"], max_bytes=7)
        self.assertEqual(second["output"], "789ABCD")
        third = a.read_log_page(second["cursor"], max_bytes=7)
        self.assertEqual(third["output"], "EFGHIJ")
        self.assertFalse(third["has_more"])
        for bad in (-1, True, "1"):
            with self.assertRaises(ValueError):
                a.read_log_page(dict(checkpoint, offset=bad))
        with self.assertRaises(ValueError):
            a.read_log_page(dict(checkpoint, unknown="field"))
        with self.assertRaises(ValueError):
            a.read_log_page(checkpoint, max_bytes=0)
        with self.assertRaises(RuntimeError):
            a.read_log_page(dict(checkpoint, run_id="other"))
        with self.assertRaises(RuntimeError):
            a.read_log_page(dict(checkpoint, inode=0))
        with self.assertRaises(RuntimeError):
            a.read_log_page(dict(checkpoint, offset=100000000))

    def test_powershell_localized_diagnostics_do_not_break_attribution(self):
        result = SimpleNamespace(returncode=0, stdout=b"456", stderr=b"localized \x82")
        with patch("nanos_middleware.runtime.subprocess.run", return_value=result) as run:
            self.assertEqual(_powershell("$p.Id"), "456")
            self.assertNotIn("text", run.call_args.kwargs)
        result.returncode = 1
        with patch("nanos_middleware.runtime.subprocess.run", return_value=result):
            with self.assertRaises(RuntimeError):
                _powershell("$p.Id")

    def test_client_recovery_requires_unique_exact_marker_endpoint(self):
        a = self.runtimes[0]
        record = {"kind": "client", "platform": "windows", "run_id": "abcd", "ownership_uncertain": True,
                  "context": str(a.context.state_dir), "root": str(a.context.root),
                  "executable": "C:\\NanosWorld.exe", "connect": "127.0.0.1:7001"}
        _write(a.clients_path, [record])
        candidate = {"pid": 456, "identity": "created", "executable": record["executable"],
                     "command": "NanosWorld.exe +connect 127.0.0.1:70010 -nanos-session-abcd"}
        with patch("nanos_middleware.runtime._powershell", return_value=json.dumps([candidate])):
            self.assertTrue(a.recover_clients()[0]["ownership_uncertain"])
        candidate["command"] = "NanosWorld.exe +connect 127.0.0.1:7001 -nanos-session-abcd"
        with patch("nanos_middleware.runtime._powershell", return_value=json.dumps([candidate, candidate])):
            self.assertTrue(a.recover_clients()[0]["ownership_uncertain"])
        with patch("nanos_middleware.runtime._powershell", return_value=json.dumps([candidate])):
            recovered = a.recover_clients()[0]
            self.assertFalse(recovered["ownership_uncertain"])
            self.assertEqual(recovered["pid"], 456)

    def test_standalone_cli_does_not_stop_manager_context(self):
        a = self.runtimes[0]
        owned = a.start_server()
        runner = Path(__file__).resolve().parents[1] / "scripts/runner.py"
        cli_root = self.base / "standalone"
        cli_root.mkdir()
        exe = cli_root / "NanosWorldServer"
        exe.write_text((a.context.root / "NanosWorldServer").read_text())
        exe.chmod(0o755)
        (cli_root / "Packages/shared").mkdir(parents=True)
        (cli_root / "Packages/shared/build").write_text("standalone")
        def run(*args):
            return subprocess.run([sys.executable, str(runner), *args], cwd=cli_root, capture_output=True, text=True, timeout=5)
        try:
            self.assertIn("Started owned server", run("server", "start", "--offline", "--timeout", "0").stdout)
            self.assertEqual(run("signals", "wait", "--server-ready", "--timeout", "3").returncode, 0)
            self.assertIn("standalone:marker", run("exec", "marker", "--wait-for", "marker", "--timeout", "3").stdout)
            self.assertIn("RUNNING", run("server", "status").stdout)
            self.assertIn("stopped", run("server", "stop").stdout)
            self.assertEqual(a.process_status(owned), "alive")
        finally:
            run("server", "stop")


if __name__ == "__main__":
    unittest.main()
