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


@unittest.skipIf(
    os.name == "nt",
    "POSIX runtime fixtures; native Windows scripts are tested separately",
)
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
            exe.write_text(
                "#!"
                + sys.executable
                + "\n"
                + """import sys
import os
from pathlib import Path
print("SUCCESS  Server started!", flush=True)
for line in sys.stdin:
    print("[result] " + Path("Packages/shared/build").read_text() + ":" + line.strip(), flush=True)
    if "library-path" in line:
        print(os.environ["LD_LIBRARY_PATH"], flush=True)
    if "reload" in line:
        print("[middleware] Readiness reset", flush=True)
        print("[middleware] Player ready: fixture (ID: 1)", flush=True)
"""
            )
            exe.chmod(0o755)
            self.runtimes.append(
                Runtime(RuntimeContext(root, self.base / (name + "s")))
            )

    def tearDown(self):
        for runtime in self.runtimes:
            record = runtime.owned_server()
            if record and record.get("identity"):
                runtime.stop_server(record)
        self.temp.cleanup()

    def test_multiline_lua_preserves_source_and_refuses_console_batches(self):
        runtime = self.runtimes[0]
        runtime.start_server()
        runtime.wait("server_ready", timeout=3)
        cursor = runtime.execute('lua_run local value = "hello"\nreturn value')
        runtime.wait("pattern", cursor=cursor, pattern="assert(load(", timeout=3)
        self.assertNotIn("return value", runtime.logs(cursor))
        with self.assertRaises(ValueError):
            runtime.execute("players\nquit")

    def test_server_record_keeps_effective_udp_port(self):
        runtime = self.runtimes[0]
        (runtime.context.root / "Config.toml").write_text("[network]\nport = 7130\n")
        configured = runtime.start_server()
        self.assertEqual(configured["port"], 7130)
        runtime.stop_server(configured)
        overridden = runtime.start_server(port=7124)
        self.assertEqual(overridden["port"], 7124)

    def test_heartbeat_errors_are_context_scoped_and_reset_on_reload(self):
        a, b = self.runtimes
        ra = a.start_server()
        b.start_server()
        a.wait("server_ready", timeout=3)
        b.wait("server_ready", timeout=3)
        with Path(ra["log"]).open("a") as stream:
            stream.write("[middleware] Heartbeat: fixture (ID: 1) age=10.0\n")
        self.assertEqual(a.signals()["client_errors"][0]["code"], "CLIENT_HUNG")
        self.assertEqual(b.signals()["client_errors"], [])
        with self.assertRaisesRegex(RuntimeError, "CLIENT_HUNG"):
            a.wait("client_ready", timeout=0)
        with Path(ra["log"]).open("a") as stream:
            stream.write("[middleware] Readiness reset\n")
        self.assertEqual(a.signals()["client_errors"], [])

    def test_fresh_version_rejection_fails_readiness_without_poisoning_next_launch(
        self,
    ):
        a, b = self.runtimes
        record = a.start_server()
        b.start_server()
        a.wait("server_ready", timeout=3)
        b.wait("server_ready", timeout=3)
        cursor = a.checkpoint()
        with Path(record["log"]).open("a") as stream:
            stream.write(
                "Player 'fixture' has disconnected (before completely connected). "
                "Reason: 1003 (Closed by Peer - Version mismatch! "
                "Server Version: 1.157.1. Your Version: 1.158.2.)\n"
            )
        with self.assertRaisesRegex(
            RuntimeError, "CLIENT_VERSION_MISMATCH.*1.157.1.*1.158.2"
        ):
            a.wait("client_ready", cursor=cursor, timeout=0)
        self.assertEqual(b.signals()["client_connection_errors"], [])
        next_cursor = a.checkpoint()
        with Path(record["log"]).open("a") as stream:
            stream.write("[middleware] Player ready: fixture (ID: 1)\n")
        self.assertEqual(
            a.wait("client_ready", cursor=next_cursor, timeout=0)["clients_ready"], 1
        )

    def test_two_roots_channels_and_staged_same_package_builds(self):
        cwd = os.getcwd()
        a, b = self.runtimes
        ra, rb = a.start_server(), b.start_server()
        self.assertNotEqual(ra["channel"], rb["channel"])
        self.assertNotEqual(ra["token"], rb["token"])
        a.wait("server_ready", timeout=3)
        b.wait("server_ready", timeout=3)
        lib_cursor = a.execute("library-path")
        a.wait(
            "pattern",
            cursor=lib_cursor,
            pattern=str(a.context.root / "linux64"),
            timeout=3,
        )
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
        self.assertEqual(
            (a.context.root / "Packages/dependency/build").read_text(), "frozen"
        )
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
            a.wait("client_ready", cursor=after, timeout=0.1)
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
        ra, rb = a.start_server(timeout=0.3), b.start_server()
        deadline = time.monotonic() + 3
        while a.process_status(ra) == "alive" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(a.process_status(ra), "dead")
        with self.assertRaises(RuntimeError):
            a.wait("client_ready", timeout=3)
        self.assertEqual(b.process_status(rb), "alive")

    def test_windows_exact_identity_stop_after_server_shutdown_preserves_other_context(
        self,
    ):
        a, b = self.runtimes
        launcher = "C:\\game\\NanosWorld.exe"
        from nanos_middleware.runtime import _shipping_path

        node = {
            "pid": 123,
            "identity": "2026-10-03T10:00:00+00:00",
            "executable": _shipping_path(launcher),
        }
        record = {
            "kind": "client",
            "platform": "windows",
            "pid": 123,
            "identity": node["identity"],
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
            "run_id": "client-a",
            "executable": launcher,
            "connect": "127.0.0.1:7001",
            "verified_tree": True,
            "processes": [node],
        }
        a.start_server()
        _write(a.clients_path, [record])
        a.stop_server()
        self.assertIsNone(a.owned_server())
        alive = {123: node}
        calls = []

        def ps(script):
            calls.append(script)
            if "$action='close'" in script or "$action='terminate'" in script:
                alive.clear()
            return ""

        with (
            patch(
                "nanos_middleware.runtime._windows_identity",
                side_effect=lambda pid: alive.get(pid),
            ),
            patch(
                "nanos_middleware.runtime._windows_snapshot",
                side_effect=lambda pids=None: dict(alive),
            ),
            patch("nanos_middleware.runtime._powershell", side_effect=ps),
        ):
            self.assertEqual(a.process_status(a.owned_clients()[0]), "alive")
            a.stop_clients([record])
            self.assertEqual(a.recorded_clients(), [])
            self.assertEqual(b.recorded_clients(), [])
            self.assertIn("OpenProcess", calls[0])
            self.assertIn("CreationDate", calls[0])
            self.assertLess(
                calls[0].index("::OpenProcess("), calls[0].index("$p=Get-CimInstance")
            )
            self.assertNotIn("/IM", "".join(calls))
        with self.assertRaises(RuntimeError):
            b.stop_clients([record])

    def test_dead_client_tree_is_archived_without_sending_process_actions(self):
        runtime = self.runtimes[0]
        record = {
            "kind": "client",
            "platform": "windows",
            "context": str(runtime.context.state_dir),
            "root": str(runtime.context.root),
            "pid": 42,
            "identity": "old",
            "run_id": "dead-client",
            "executable": "/game/NanosWorld.exe",
            "verified_tree": True,
            "processes": [
                {"pid": 42, "identity": "old", "executable": "/windows/conhost.exe"}
            ],
        }
        _write(runtime.clients_path, [record])
        with (
            patch.object(
                runtime,
                "_windows_snapshot",
                return_value={42: {"pid": 42, "identity": "reused"}},
            ),
            patch.object(
                runtime,
                "_windows_actions",
                side_effect=RuntimeError("Refusing reused PID"),
            ) as actions,
        ):
            self.assertTrue(runtime.stop_clients([record]))
        actions.assert_not_called()
        self.assertEqual(json.loads(runtime.clients_path.read_text()), [])
        self.assertEqual(
            json.loads(runtime.client_history_path.read_text())[0]["stop_status"],
            "dead",
        )

    def test_bridge_actions_omit_dead_and_reused_process_identities(self):
        runtime = self.runtimes[0]
        live = {"pid": 42, "identity": "current", "executable": "/game/NanosWorld.exe"}
        reused = {"pid": 43, "identity": "old", "executable": "/game/helper.exe"}
        dead = {"pid": 44, "identity": "old", "executable": "/windows/conhost.exe"}
        bridge = unittest.mock.MagicMock()
        runtime.bridge = bridge
        with patch.object(
            runtime,
            "_windows_snapshot",
            return_value={42: live, 43: dict(reused, identity="new")},
        ):
            runtime._windows_actions([live, reused, dead], "terminate")
        bridge.request.assert_called_once_with(
            "runtime_actions", {"nodes": [live], "action": "terminate"}
        )

    def test_stale_refresh_cannot_reinsert_an_archived_client(self):
        runtime = self.runtimes[0]
        archived = {"run_id": "retired", "stop_status": "dead"}
        _write(runtime.client_history_path, [archived])
        _write(runtime.clients_path, [{"run_id": "live"}])
        runtime._persist_client({"run_id": "retired", "pid": 42})
        self.assertEqual(
            json.loads(runtime.clients_path.read_text()), [{"run_id": "live"}]
        )

    def test_windows_attribution_failure_is_retained(self):
        a = self.runtimes[0]
        exe = self.base / "NanosWorld.exe"
        exe.touch()
        a = Runtime(
            RuntimeContext(a.context.root, a.context.state_dir, client_executable=exe)
        )
        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch("nanos_middleware.runtime._powershell", return_value="234"),
            patch("nanos_middleware.runtime._windows_identity", return_value=None),
            patch("nanos_middleware.runtime.time.monotonic", side_effect=[0, 11]),
        ):
            with self.assertRaises(RuntimeError):
                a.start_clients(1, 7001, skip_steam_check=True)
        record = a.owned_clients()[0]
        self.assertEqual(record["pid"], 234)
        self.assertEqual(a.process_status(record), "unknown")

    def test_same_name_disconnect_keeps_one_ready_client(self):
        a = self.runtimes[0]
        record = a.start_server()
        a.wait("server_ready", timeout=3)
        with Path(record["log"]).open("a") as log:
            log.write("Player 'same' has connected!\nPlayer 'same' has connected!\n")
            log.write(
                "[middleware] Player ready: same (ID: 1)\n[middleware] Player ready: same (ID: 2)\n"
            )
            log.write("Player 'same' has disconnected.\n")
        snapshot = a.signals()
        self.assertEqual(snapshot["clients_connected"], 1)
        self.assertEqual(snapshot["clients_ready"], 1)

    def test_disconnect_event_wait_uses_server_log_checkpoint(self):
        a, b = self.runtimes
        with self.assertRaisesRegex(ValueError, "requires a checkpoint"):
            a.wait("client_disconnect_event", timeout=0)
        record_a = a.start_server()
        b.start_server()
        a.wait("server_ready", timeout=3)
        b.wait("server_ready", timeout=3)
        cursor_a = a.checkpoint()
        cursor_b = b.checkpoint()
        with Path(record_a["log"]).open("a") as log:
            log.write(
                "Player 'OfflineUser' has disconnected.\n"
                "Player 'OfflineUser' has disconnected.\n"
            )

        snapshot = a.wait(
            "client_disconnect_event", count=2, cursor=cursor_a, timeout=1
        )
        self.assertEqual(snapshot["disconnections_total"], 2)
        with self.assertRaises(TimeoutError):
            b.wait("client_disconnect_event", cursor=cursor_b, timeout=0)

    def test_wait_disconnected_groups_by_owned_server_run_not_user_identity(self):
        a, b = self.runtimes
        server_a = {"run_id": "server-a", "identity": "server-a"}
        server_b = {"run_id": "server-b", "identity": "server-b"}
        cursor_a = {"run_id": "server-a", "inode": 1, "offset": 10}
        cursor_b = {"run_id": "server-b", "inode": 2, "offset": 20}
        records = [
            {
                "kind": "client",
                "run_id": "client-a1",
                "pid": 101,
                "root": str(a.context.root),
                "context": str(a.context.state_dir),
                "server_run_id": "server-a",
                "steam_id": "same-offline-identity",
            },
            {
                "kind": "client",
                "run_id": "client-a2",
                "pid": 102,
                "root": str(a.context.root),
                "context": str(a.context.state_dir),
                "server_run_id": "server-a",
                "steam_id": "same-offline-identity",
            },
            {
                "kind": "client",
                "run_id": "client-b1",
                "pid": 201,
                "root": str(b.context.root),
                "context": str(b.context.state_dir),
                "server_run_id": "server-b",
                "steam_id": "same-offline-identity",
            },
        ]
        stopped = {a: [], b: []}

        def stop_a(selected, *, wait_disconnected=False, wait_timeout=30):
            if wait_disconnected:
                return Runtime.stop_clients(
                    a,
                    selected,
                    wait_disconnected=True,
                    wait_timeout=wait_timeout,
                )
            stopped[a].extend(selected)
            return True

        def stop_b(selected, *, wait_disconnected=False, wait_timeout=30):
            if wait_disconnected:
                return Runtime.stop_clients(
                    b,
                    selected,
                    wait_disconnected=True,
                    wait_timeout=wait_timeout,
                )
            stopped[b].extend(selected)
            return True

        with (
            patch.object(
                a,
                "_client_runtime",
                side_effect=lambda record: (
                    a if record["server_run_id"] == "server-a" else b
                ),
            ),
            patch.object(a, "_record", return_value=server_a),
            patch.object(b, "_record", return_value=server_b),
            patch.object(a, "process_status", return_value="alive"),
            patch.object(b, "process_status", return_value="alive"),
            patch.object(a, "checkpoint", return_value=cursor_a),
            patch.object(b, "checkpoint", return_value=cursor_b),
            patch.object(a, "stop_clients", side_effect=stop_a),
            patch.object(b, "stop_clients", side_effect=stop_b),
            patch.object(a, "wait", return_value={}) as wait_a,
            patch.object(b, "wait", return_value={}) as wait_b,
            patch(
                "nanos_middleware.runtime.time.monotonic", side_effect=[100, 100, 100]
            ),
        ):
            self.assertTrue(
                a.stop_clients(records, wait_disconnected=True, wait_timeout=9)
            )

        self.assertEqual(len(stopped[a]), 2)
        self.assertEqual(len(stopped[b]), 1)
        wait_a.assert_called_once_with(
            "client_disconnect_event", count=2, cursor=cursor_a, timeout=9
        )
        wait_b.assert_called_once_with(
            "client_disconnect_event", count=1, cursor=cursor_b, timeout=9
        )

    def test_wait_disconnected_starts_timeout_after_stopping_clients(self):
        a = self.runtimes[0]
        server_a = {"run_id": "server-a", "identity": "server-a"}
        cursor_a = {"run_id": "server-a", "inode": 1, "offset": 10}
        record = {
            "kind": "client",
            "run_id": "client-a1",
            "pid": 101,
            "root": str(a.context.root),
            "context": str(a.context.state_dir),
            "server_run_id": "server-a",
        }
        now = [100.0]

        def stop_a(selected, *, wait_disconnected=False, wait_timeout=30):
            if wait_disconnected:
                return Runtime.stop_clients(
                    a,
                    selected,
                    wait_disconnected=True,
                    wait_timeout=wait_timeout,
                )
            now[0] += 28.0
            return True

        with (
            patch.object(a, "_client_runtime", return_value=a),
            patch.object(a, "_record", return_value=server_a),
            patch.object(a, "process_status", return_value="alive"),
            patch.object(a, "checkpoint", return_value=cursor_a),
            patch.object(a, "stop_clients", side_effect=stop_a),
            patch.object(a, "wait", return_value={}) as wait_a,
            patch(
                "nanos_middleware.runtime.time.monotonic", side_effect=lambda: now[0]
            ),
        ):
            self.assertTrue(
                a.stop_clients([record], wait_disconnected=True, wait_timeout=30)
            )

        wait_a.assert_called_once_with(
            "client_disconnect_event", count=1, cursor=cursor_a, timeout=30.0
        )

    def test_wait_disconnected_refuses_a_different_owned_server_generation(self):
        a = self.runtimes[0]
        server = {"run_id": "current-run", "identity": "server"}
        record = {
            "kind": "client",
            "run_id": "client-old",
            "pid": 101,
            "root": str(a.context.root),
            "context": str(a.context.state_dir),
            "server_run_id": "previous-run",
        }
        with (
            patch.object(a, "_client_runtime", return_value=a),
            patch.object(a, "_record", return_value=server),
            patch.object(a, "process_status", return_value="alive"),
            patch.object(a, "stop_clients") as stop,
        ):
            with self.assertRaisesRegex(
                RuntimeError, "not associated with the current owned server run"
            ):
                Runtime.stop_clients(a, [record], wait_disconnected=True)
        stop.assert_not_called()

    def test_client_records_only_bind_to_the_server_they_target(self):
        a = self.runtimes[0]
        server = a.start_server(port=7001)
        exe = self.base / "NanosWorld.exe"
        exe.touch()

        def verified(record, recover=False):
            record["verified_tree"] = True
            record["tree_uncertain"] = False

        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch.object(a, "_client_path", return_value=exe),
            patch.object(
                a,
                "_checked_client_preflight",
                return_value={"allowed": True, "status": "unknown"},
            ),
            patch("nanos_middleware.runtime._powershell", side_effect=["123", "124"]),
            patch.object(a, "_windows_identity", return_value=None),
            patch.object(a, "_refresh_client_tree", side_effect=verified),
        ):
            local = a.start_clients(1, 7001, skip_steam_check=True)
            remote = a.start_clients(
                1,
                7001,
                connect="192.0.2.40:7001",
                skip_steam_check=True,
            )

        self.assertEqual(local[0]["server_run_id"], server["run_id"])
        self.assertIsNone(remote[0]["server_run_id"])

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
            a.wait("pattern", cursor=c, pattern="build-marker", count=2, timeout=0.1)
        a.execute("build-marker")
        a.wait("pattern", cursor=c, pattern="build-marker", count=2, timeout=3)
        self.assertTrue(a.logs(c))
        self.assertLessEqual(len(a.logs(c, max_bytes=5).encode()), 5)
        a.stop_server()
        state = a.signals()
        self.assertFalse(state["server_ready"])
        self.assertFalse(state["server_started"])

    def test_readiness_failure_reports_process_exit_and_recent_server_log(self):
        runtime = self.runtimes[0]
        executable = runtime.context.root / "NanosWorldServer"
        executable.write_text(
            "#!"
            + sys.executable
            + "\nimport sys, time\nfrom pathlib import Path\n"
            + "for index in range(20): print(f'startup line {index}', flush=True)\n"
            + "print('startup failure: native dependency unavailable', flush=True)\n"
            + "while not Path('finish-startup').exists(): time.sleep(0.01)\n"
            + "raise SystemExit(23)\n"
        )
        record = runtime.start_server()
        (runtime.context.root / "finish-startup").write_text("exit\n")

        deadline = time.monotonic() + 3
        while runtime._record().get("process_exit_code") is None:
            if time.monotonic() >= deadline:
                self.fail("Server helper did not persist the child exit code")
            time.sleep(0.01)

        with self.assertRaises(RuntimeError) as raised:
            runtime.wait("server_ready", timeout=1)
        message = str(raised.exception)
        self.assertIn("Target server is dead while waiting for server_ready", message)
        self.assertIn("Process exit code: 23", message)
        self.assertIn("startup failure: native dependency unavailable", message)
        self.assertIn("startup line 19", message)
        self.assertNotIn("startup line 0", message)
        self.assertEqual(runtime._record()["run_id"], record["run_id"])

    def test_immediate_server_exit_reports_process_exit_and_recent_server_log(self):
        runtime = self.runtimes[0]
        executable = runtime.context.root / "NanosWorldServer"
        executable.write_text(
            "#!"
            + sys.executable
            + "\nprint('immediate startup failure: missing native library', flush=True)\n"
            + "raise SystemExit(41)\n"
        )
        record = runtime.start_server()

        deadline = time.monotonic() + 3
        while runtime._record().get("process_exit_code") is None:
            if time.monotonic() >= deadline:
                self.fail("Server helper did not persist the child exit code")
            time.sleep(0.01)

        with self.assertRaises(RuntimeError) as raised:
            runtime.wait("server_ready", timeout=1)
        message = str(raised.exception)
        self.assertIn("Target server is dead while waiting for server_ready", message)
        self.assertIn("Process exit code: 41", message)
        self.assertIn("immediate startup failure: missing native library", message)
        self.assertEqual(runtime._record()["run_id"], record["run_id"])

    def test_linux_private_host_group_stops_term_ignoring_descendant(self):
        from nanos_middleware.runtime import _linux_identity

        a, b = self.runtimes
        exe = a.context.root / "NanosWorldServer"
        source = exe.read_text()
        child_source = "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('[descendant-ready]',flush=True); time.sleep(3600)"
        injection = (
            "import subprocess\nchild=subprocess.Popen([sys.executable, '-c', "
            + repr(child_source)
            + "])\n"
            "Path('child.pid').write_text(str(child.pid))\n"
        )
        source = source.replace(
            'print("SUCCESS  Server started!", flush=True)',
            injection + 'print("SUCCESS  Server started!", flush=True)',
        )
        exe.write_text(source)
        ra, rb = a.start_server(), b.start_server()
        a.wait("pattern", pattern="[descendant-ready]", timeout=3)
        child_pid = int((a.context.root / "child.pid").read_text())
        identity = _linux_identity(child_pid)
        child_record = {
            "pid": child_pid,
            "identity": identity,
            "platform": "linux",
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
        }
        self.assertEqual(os.getpgid(child_pid), ra["host"]["process_group"])
        self.assertEqual(a.process_status(child_record), "alive")
        a.stop_server(ra)
        self.assertEqual(a.process_status(child_record), "dead")
        self.assertEqual(a.process_status(ra["host"]), "dead")
        self.assertEqual(b.process_status(rb), "alive")
        self.assertEqual(b.process_status(rb["host"]), "alive")

    def test_windows_launcher_exit_preserves_descendants_and_exact_leaf_stop(self):
        from nanos_middleware.runtime import _shipping_path

        a, b = self.runtimes
        executable = "C:\\game\\NanosWorld.exe"
        launcher = {
            "pid": 100,
            "identity": "2026-10-03T10:00:00+00:00",
            "executable": executable,
        }
        shipping = {
            "pid": 101,
            "parent": 100,
            "parent_identity": launcher["identity"],
            "identity": "2026-10-03T10:00:01+00:00",
            "executable": _shipping_path(executable),
        }
        cef = {
            "pid": 102,
            "parent": 101,
            "identity": "2026-10-03T10:00:02+00:00",
            "executable": "C:\\game\\NanosWorldWebUIHelper.exe",
        }
        unrelated = {
            "pid": 900,
            "parent": 999,
            "identity": "2026-10-03T10:00:03+00:00",
            "executable": cef["executable"],
        }
        # A stale child with the same parent PID predates its verified birth.
        old = {
            "pid": 103,
            "parent": 101,
            "identity": "2026-10-03T09:00:00+00:00",
            "executable": cef["executable"],
        }
        record = {
            "kind": "client",
            "platform": "windows",
            "run_id": "tree-a",
            "pid": 101,
            "identity": shipping["identity"],
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
            "connect": "127.0.0.1:7001",
            "executable": executable,
            "verified_tree": True,
            "processes": [launcher, shipping],
        }
        _write(a.clients_path, [record])
        alive = {101: shipping, 102: cef, 103: old, 900: unrelated}
        killed = []

        def ps(script):
            if "$action='terminate'" in script:
                import re

                if "ConvertFrom-Json" in script:
                    values = json.loads(
                        re.search(r"ConvertFrom-Json '(.+?)';", script)[1]
                    )
                else:
                    values = [{"pid": int(re.search(r"ProcessId=(\d+)", script)[1])}]
                proof = []
                for value in values:
                    if value["pid"] in alive:
                        killed.append(value["pid"])
                        alive.pop(value["pid"], None)
                        proof.append({"pid": value["pid"], "verified_at": time.time()})
                return json.dumps(proof)
            return ""

        with (
            patch(
                "nanos_middleware.runtime._windows_identity",
                side_effect=lambda pid: alive.get(pid),
            ),
            patch(
                "nanos_middleware.runtime._windows_snapshot",
                side_effect=lambda pids=None: {
                    pid: dict(node) for pid, node in alive.items()
                },
            ),
            patch("nanos_middleware.runtime._powershell", side_effect=ps),
        ):
            refreshed = a.owned_clients()[0]
            self.assertEqual(a.process_status(refreshed), "alive")
            self.assertEqual(
                {node["pid"] for node in refreshed["processes"]}, {100, 101, 102}
            )
            with self.assertRaises(RuntimeError):
                b.stop_clients([refreshed])
            a.stop_clients([refreshed])
            self.assertEqual(killed, [102, 101])
            self.assertIn(900, alive)
            self.assertIn(103, alive)
            history = json.loads(a.client_history_path.read_text())
            self.assertEqual(history[0]["stop_status"], "dead")
            self.assertEqual(
                {node["pid"] for node in history[0]["processes"]}, {100, 101, 102}
            )

    def test_windows_batch_refresh_parent_exit_keeps_known_descendant(self):
        from nanos_middleware.runtime import _shipping_path

        a = self.runtimes[0]
        launcher = "C:\\game\\NanosWorld.exe"
        shipping = {
            "pid": 301,
            "identity": "2026-10-03T10:00:00+00:00",
            "executable": _shipping_path(launcher),
        }
        cef = {
            "pid": 302,
            "parent": 301,
            "parent_identity": shipping["identity"],
            "identity": "2026-10-03T10:00:01+00:00",
            "executable": "C:\\game\\NanosWorldWebUIHelper.exe",
        }
        record = {
            "kind": "client",
            "platform": "windows",
            "run_id": "exit-race",
            "pid": 301,
            "identity": shipping["identity"],
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
            "connect": "127.0.0.1:7001",
            "executable": launcher,
            "verified_tree": True,
            "processes": [shipping, cef],
        }
        _write(a.clients_path, [record])
        with patch(
            "nanos_middleware.runtime._windows_snapshot",
            side_effect=[{301: shipping, 302: cef}, {302: cef}],
        ) as snapshots:
            refreshed = a.owned_clients()[0]
            self.assertFalse(refreshed["tree_uncertain"])
            self.assertEqual(snapshots.call_count, 2)
        with patch(
            "nanos_middleware.runtime._windows_snapshot", return_value={302: cef}
        ) as statuses:
            self.assertEqual(a.process_status(refreshed), "alive")
            self.assertEqual(statuses.call_count, 1)

    def test_windows_shipping_recovery_after_launcher_exit(self):
        from nanos_middleware.runtime import _shipping_path

        a = self.runtimes[0]
        record = {
            "kind": "client",
            "platform": "windows",
            "run_id": "late-game",
            "pid": 200,
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
            "ownership_uncertain": True,
            "executable": "C:\\game\\NanosWorld.exe",
            "connect": "127.0.0.1:7001",
        }
        shipping = {
            "pid": 201,
            "parent": 200,
            "identity": "2026-10-03T10:00:01+00:00",
            "executable": _shipping_path(record["executable"]),
            "command": "Shipping.exe +connect 127.0.0.1:7001 -nanos-session-late-game",
        }
        _write(a.clients_path, [record])
        with (
            patch(
                "nanos_middleware.runtime._powershell",
                return_value=json.dumps([shipping]),
            ),
            patch(
                "nanos_middleware.runtime._windows_identity",
                side_effect=lambda pid: shipping if pid == 201 else None,
            ),
            patch("nanos_middleware.runtime._windows_children", return_value=[]),
        ):
            recovered = a.recover_clients()[0]
            self.assertEqual(recovered["pid"], 201)
            self.assertTrue(recovered["verified_tree"])
            self.assertEqual(a.process_status(recovered), "alive")

    def test_windows_launch_error_retains_unknown_capacity(self):
        a = self.runtimes[0]
        exe = self.base / "NanosWorld.exe"
        exe.touch()
        a = Runtime(
            RuntimeContext(a.context.root, a.context.state_dir, client_executable=exe)
        )
        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch(
                "nanos_middleware.runtime._powershell",
                side_effect=RuntimeError("interop failure"),
            ),
        ):
            with self.assertRaises(RuntimeError):
                a.start_clients(1, 7001, skip_steam_check=True)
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
        with patch(
            "nanos_middleware.runtime.subprocess.run", return_value=result
        ) as run:
            self.assertEqual(_powershell("$p.Id"), "456")
            self.assertNotIn("text", run.call_args.kwargs)
        result.returncode = 1
        with patch("nanos_middleware.runtime.subprocess.run", return_value=result):
            with self.assertRaises(RuntimeError):
                _powershell("$p.Id")

    def test_blocked_wsl_interop_explains_explicit_bridge_recovery(self):
        result = SimpleNamespace(
            returncode=1,
            stdout=b"",
            stderr=b"<3>WSL (212 - ) ERROR: UtilBindVsockAnyPort:317: socket failed 1",
        )
        with (
            patch("nanos_middleware.runtime.sys.platform", "linux"),
            patch(
                "nanos_middleware.runtime.subprocess.run", return_value=result
            ) as run,
        ):
            with self.assertRaises(RuntimeError) as raised:
                _powershell("Write-Output interop-ok")
        message = str(raised.exception)
        self.assertIn("WSL_INTEROP_UNAVAILABLE", message)
        self.assertIn("--host-dir", message)
        self.assertIn("host start --repair-stale", message)
        self.assertIn("outside the sandbox", message)
        self.assertIn("UtilBindVsockAnyPort", message)
        self.assertEqual(run.call_count, 1)

    def test_regular_powershell_failure_preserves_its_diagnostic(self):
        result = SimpleNamespace(returncode=1, stdout=b"", stderr=b"Permission denied")
        with patch("nanos_middleware.runtime.subprocess.run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "^Permission denied$"):
                _powershell("Get-Process")

    def test_client_recovery_requires_unique_exact_marker_endpoint(self):
        a = self.runtimes[0]
        record = {
            "kind": "client",
            "platform": "windows",
            "run_id": "abcd",
            "ownership_uncertain": True,
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
            "executable": "C:\\NanosWorld.exe",
            "connect": "127.0.0.1:7001",
        }
        _write(a.clients_path, [record])
        from nanos_middleware.runtime import _shipping_path

        candidate = {
            "pid": 456,
            "identity": "2026-10-03T10:00:00+00:00",
            "executable": _shipping_path(record["executable"]),
            "command": "NanosWorld.exe +connect 127.0.0.1:70010 -nanos-session-abcd",
        }
        with patch(
            "nanos_middleware.runtime._powershell", return_value=json.dumps([candidate])
        ):
            self.assertTrue(a.recover_clients()[0]["ownership_uncertain"])
        candidate["command"] = (
            "NanosWorld.exe +connect 127.0.0.1:7001 -nanos-session-abcd"
        )
        with patch(
            "nanos_middleware.runtime._powershell",
            return_value=json.dumps([candidate, candidate]),
        ):
            self.assertTrue(a.recover_clients()[0]["ownership_uncertain"])
        unreadable = {
            "pid": 4,
            "identity": "2026-10-03T09:00:00+00:00",
            "executable": None,
            "command": None,
        }
        with (
            patch(
                "nanos_middleware.runtime._powershell",
                return_value=json.dumps([unreadable, candidate]),
            ),
            patch(
                "nanos_middleware.runtime._windows_snapshot",
                return_value={4: unreadable, candidate["pid"]: candidate},
            ),
        ):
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
            return subprocess.run(
                [sys.executable, str(runner), *args],
                cwd=cli_root,
                capture_output=True,
                text=True,
                timeout=5,
            )

        try:
            self.assertIn(
                "Started owned server",
                run("server", "start", "--offline", "--timeout", "0").stdout,
            )
            self.assertEqual(
                run("signals", "wait", "--server-ready", "--timeout", "3").returncode, 0
            )
            self.assertIn(
                "standalone:marker",
                run("exec", "marker", "--wait-for", "marker", "--timeout", "3").stdout,
            )
            self.assertIn("RUNNING", run("server", "status").stdout)
            self.assertIn("stopped", run("server", "stop").stdout)
            self.assertEqual(a.process_status(owned), "alive")
        finally:
            run("server", "stop")

    def test_stop_clients_settles_transient_late_dying_cef_child(self):
        from nanos_middleware.runtime import _shipping_path

        a = self.runtimes[0]
        launcher = "C:\\game\\NanosWorld.exe"
        shipping_exe = _shipping_path(launcher)
        cef_exe = "C:\\game\\NanosWorldWebUIHelper.exe"
        shipping = {
            "pid": 401,
            "identity": "2026-10-03T10:00:00+00:00",
            "executable": shipping_exe,
            "verified_at": 1791021602.0,
        }
        late_cef = {
            "pid": 402,
            "parent": 401,
            "identity": "2026-10-03T10:00:05+00:00",
            "executable": cef_exe,
        }
        record = {
            "kind": "client",
            "platform": "windows",
            "run_id": "late-cef-settle",
            "pid": 401,
            "identity": shipping["identity"],
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
            "connect": "127.0.0.1:7001",
            "executable": launcher,
            "verified_tree": True,
            "processes": [shipping],
        }
        _write(a.clients_path, [record])
        # Initial refresh sees shipping alive; after close+terminate shipping is dead
        # while late_cef briefly lingers (tree_uncertain=True) before exiting on its own.
        snapshots = [
            {401: shipping},
            {401: shipping},  # initial _refresh_client_tree
            {401: shipping},  # process_status alive
            {401: shipping},  # _single_process_status alive -> close
            {401: shipping},  # close wait loop -> still alive
            {401: shipping},
            {401: shipping},  # pre-terminate _settle_client_tree
            {401: shipping},  # process_status alive
            {401: shipping},  # _single_process_status alive -> skip await_external
            {402: late_cef},
            {402: late_cef},  # post-terminate _settle_client_tree attempt 1 (uncertain)
            {},
            {},  # post-terminate _settle_client_tree attempt 2 (late_cef exited!)
            {},  # remaining process_status -> dead
            {},  # deadline loop process_status -> dead
            {},  # final process_status -> dead
        ]
        mono = [0.0, 3.0, 0.0, 0.25, 0.5, 0.0, 0.1]
        with (
            patch("nanos_middleware.runtime._windows_snapshot", side_effect=snapshots),
            patch("nanos_middleware.runtime._windows_actions", return_value=[]),
            patch("nanos_middleware.runtime.time.monotonic", side_effect=mono),
            patch("nanos_middleware.runtime.time.sleep"),
        ):
            self.assertTrue(a.stop_clients([record]))
        self.assertEqual(a.recorded_clients(), [])

    def test_windows_actions_bridge_updates_verified_at_with_clock_skew_margin(self):
        a = self.runtimes[0]
        bridge = unittest.mock.Mock()
        a.bridge = bridge
        node = {
            "pid": 501,
            "identity": "2026-10-03T10:00:00+00:00",
            "executable": "C:\\game\\NanosWorld-Win64-Shipping.exe",
            "verified_at": 1000.0,
        }
        bridge.request.side_effect = [
            [{"pid": 501, "identity": "2026-10-03T10:00:00+00:00"}],
            [{"pid": 501, "verified_at": 1010.0}],
        ]
        with patch("nanos_middleware.runtime.time.time", return_value=1010.0):
            a._windows_actions([node], "terminate")
        # 2 s WSL/Windows clock skew margin must be subtracted from checked_at.
        self.assertEqual(node["verified_at"], 1008.0)
        action_call = bridge.request.call_args_list[1]
        self.assertEqual(action_call.args[0], "runtime_actions")
        self.assertEqual(action_call.args[1]["nodes"][0]["verified_at"], 1008.0)

        # Existing higher verified_at is never moved backward.
        node["verified_at"] = 1020.0
        bridge.request.side_effect = [
            [{"pid": 501, "identity": "2026-10-03T10:00:00+00:00"}],
            [{"pid": 501, "verified_at": 1015.0}],
        ]
        with patch("nanos_middleware.runtime.time.time", return_value=1015.0):
            a._windows_actions([node], "terminate")
        self.assertEqual(node["verified_at"], 1020.0)

    def test_settle_client_tree_does_not_loop_on_snapshot_failure(self):
        a = self.runtimes[0]
        record = {
            "kind": "client",
            "platform": "windows",
            "run_id": "snapshot-error-no-settle",
            "pid": 601,
            "identity": "2026-10-03T10:00:00+00:00",
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
            "connect": "127.0.0.1:7001",
            "executable": "C:\\game\\NanosWorld.exe",
            "verified_tree": True,
            "processes": [],
        }
        with (
            patch(
                "nanos_middleware.runtime._windows_snapshot",
                side_effect=RuntimeError("bridge unavailable"),
            ) as mock_snap,
            patch("nanos_middleware.runtime.time.sleep") as mock_sleep,
        ):
            a._settle_client_tree(record, timeout=2.0)
        self.assertTrue(record["tree_uncertain"])
        self.assertEqual(mock_snap.call_count, 1)
        mock_sleep.assert_not_called()


class RuntimeFileRetryTests(unittest.TestCase):
    def test_read_retries_transient_win32_permission_error(self):
        from nanos_middleware.runtime import _read

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "runtime_server.json"
            target.write_text('{"run_id": "ok"}', encoding="utf-8")
            real_read_text = Path.read_text
            attempts = {"n": 0}

            def flaky_read(path_self, *args, **kwargs):
                attempts["n"] += 1
                if attempts["n"] <= 2:
                    raise PermissionError(13, "Permission denied", str(path_self))
                return real_read_text(path_self, *args, **kwargs)

            with (
                patch("nanos_middleware.runtime.sys.platform", "win32"),
                patch.object(Path, "read_text", flaky_read),
                patch("nanos_middleware.runtime.time.sleep"),
            ):
                self.assertEqual(_read(target), {"run_id": "ok"})
            self.assertEqual(attempts["n"], 3)

    def test_read_does_not_retry_permission_error_on_posix(self):
        from nanos_middleware.runtime import _read

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "runtime_server.json"
            target.write_text('{"run_id": "ok"}', encoding="utf-8")
            with (
                patch("nanos_middleware.runtime.sys.platform", "linux"),
                patch.object(
                    Path, "read_text", side_effect=PermissionError("denied")
                ) as mock_read,
            ):
                with self.assertRaises(PermissionError):
                    _read(target)
            self.assertEqual(mock_read.call_count, 1)


if __name__ == "__main__":
    unittest.main()
