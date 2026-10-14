"""Recovery state matrix, with disposable native bridges and no game launches."""

import builtins
import io
import json
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import support  # noqa: F401
import session_route
import windows_host
from support import SandboxTestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from nanos_middleware import Runtime, RuntimeContext, RuntimeError
from nanos_middleware.runtime import _write
from nanos_middleware.windows_bridge import WindowsBridge


class BridgeRecoveryMatrix(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.host_dir = windows_host.directory()
        self.host_dir.mkdir(parents=True)
        self.endpoint_path = self.host_dir / "host.json"
        self.ownership = Path(".logs/client-ownership.json")
        self.ownership.write_text('{"pid":123,"identity":"preserve"}')

    def test_unusable_endpoint_matrix_preserves_ownership_and_never_dispatches(self):
        cases = {
            "missing": None,
            "truncated": '{"token":',
            "null": "null",
            "array": "[]",
            "scalar": "42",
            "string": '"old-host"',
            "empty": "{}",
            "missing-token": json.dumps({"heartbeat": time.time()}),
            "missing-heartbeat": '{"token":"old"}',
            "expired": json.dumps({"token": "old", "heartbeat": time.time() - 60}),
            "future": json.dumps({"token": "old", "heartbeat": time.time() + 60}),
            "invalid-time": '{"token":"old","heartbeat":"yesterday"}',
        }
        for name, content in cases.items():
            with self.subTest(state=name):
                self.endpoint_path.unlink(missing_ok=True)
                if content is not None:
                    self.endpoint_path.write_text(content)
                with patch("windows_host.sys.platform", "linux"):
                    self.assertIsNone(windows_host.endpoint())
                    with self.assertRaises(windows_host.HostError):
                        windows_host.request("launch", timeout=0)
                with self.assertRaisesRegex(RuntimeError, "CLIENT_HOST_UNAVAILABLE"):
                    WindowsBridge(self.host_dir).request("launch", timeout=0)
                self.assertFalse(list(self.host_dir.glob("*.request")))
                self.assertEqual(
                    self.ownership.read_text(), '{"pid":123,"identity":"preserve"}'
                )

    def test_stale_endpoint_bootstrap_requires_authenticated_response(self):
        for content in (None, "{}", "{", json.dumps({"token": "old", "heartbeat": 0})):
            with self.subTest(endpoint=content):
                self.endpoint_path.unlink(missing_ok=True)
                if content is not None:
                    self.endpoint_path.write_text(content)

                def bootstrap(*args, **kwargs):
                    windows_host.publish({"token": "new", "heartbeat": time.time()})
                    return Mock(returncode=0)

                with (
                    patch("windows_host.sys.platform", "linux"),
                    patch("client.resolve_client_path", return_value=__file__),
                    patch("window_capture._windows_path", side_effect=str),
                    patch(
                        "window_capture._python_command", return_value=["python.exe"]
                    ),
                    patch(
                        "windows_host.subprocess.run", side_effect=bootstrap
                    ) as launch,
                    patch("windows_host.request", return_value=[]) as authenticate,
                    redirect_stdout(io.StringIO()),
                ):
                    windows_host.start(repair=True)
                launch.assert_called_once()
                authenticate.assert_called_once_with("snapshot")
                self.assertIn("--repair-stale", launch.call_args.args[0])
                self.assertTrue(self.ownership.exists())

    def test_fresh_but_unresponsive_host_is_not_replaced(self):
        windows_host.publish({"token": "new", "heartbeat": time.time()})
        with (
            patch("windows_host.sys.platform", "linux"),
            patch(
                "windows_host.request",
                side_effect=windows_host.HostError("snapshot timed out"),
            ),
            patch("windows_host.subprocess.run") as launch,
        ):
            with self.assertRaisesRegex(windows_host.HostError, "snapshot timed out"):
                windows_host.start(repair=True)
        launch.assert_not_called()
        self.assertTrue(self.ownership.exists())

    def test_repair_process_state_matrix(self):
        workspace = str(Path.cwd())
        executable = str(Path("game.exe").resolve())
        argv = [sys.executable, windows_host.__file__, "--serve", workspace, executable]
        old = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        row = {
            "pid": 42,
            "identity": old,
            "executable": sys.executable,
            "command": "python windows_host.py --serve workspace game.exe",
        }
        cases = {
            "no-process": ({}, argv, False, None),
            "exact-stale": ({42: row}, argv, True, None),
            "missing-identity": (
                {42: {**row, "identity": None}},
                argv,
                False,
                "uncertain",
            ),
            "reused-interpreter": (
                {42: {**row, "executable": "other.exe"}},
                argv,
                False,
                "uncertain",
            ),
            "foreign-workspace": (
                {42: row},
                [*argv[:3], workspace + "-peer", executable],
                False,
                None,
            ),
            "foreign-script": (
                {42: row},
                [argv[0], argv[1] + ".other", *argv[2:]],
                False,
                None,
            ),
            "wrong-installation": (
                {42: row},
                [*argv[:4], executable + ".other"],
                False,
                "uncertain",
            ),
            "startup-window": (
                {42: {**row, "identity": datetime.now(timezone.utc).isoformat()}},
                argv,
                False,
                "startup window",
            ),
            "ambiguous": (
                {42: row, 43: {**row, "pid": 43}},
                argv,
                False,
                "Multiple matching",
            ),
        }
        for name, (rows, arguments, terminate, error) in cases.items():
            with (
                self.subTest(state=name),
                patch("windows_host.sys.platform", "win32"),
                patch("windows_host._read_endpoint", return_value=None),
                patch("windows_host._command_argv", return_value=arguments),
                patch("nanos_middleware.runtime._windows_snapshot", return_value=rows),
                patch(
                    "nanos_middleware.runtime._windows_actions",
                    return_value=[{"pid": 42, "status": "terminated"}],
                ) as action,
                redirect_stdout(io.StringIO()),
            ):
                if error:
                    with self.assertRaisesRegex(windows_host.HostError, error):
                        windows_host.repair_stale(workspace, executable)
                else:
                    windows_host.repair_stale(workspace, executable)
                if terminate:
                    action.assert_called_once_with([row], "terminate")
                else:
                    action.assert_not_called()
                self.assertTrue(self.ownership.exists())


class RetainedRouteRecoveryMatrix(SandboxTestCase):
    def test_stale_routes_refuse_handoff_without_erasing_runtime_or_transport(self):
        root = Path.cwd()
        requests, responses = root / "requests.jsonl", root / "responses.jsonl"
        requests.write_text("queued command\n")
        responses.write_text("prior reply\n")
        path = (
            session_route.context_directory(root, "standalone") / "session_route.json"
        )
        route = session_route.OwnerRoute(path, root, "standalone", requests, responses)
        value = dict(route.value)
        route.close()
        ownership = path.parent / "runtime_server.json"
        ownership.write_text('{"identity":"retain"}')
        cases = {
            "expired": {**value, "heartbeat": time.time() - 60},
            "future": {**value, "heartbeat": time.time() + 60},
            "previous-workspace": {**value, "workspace": str(root / "peer")},
            "previous-context": {**value, "context": "peer"},
            "missing-token": {**value, "token": ""},
            "corrupt": [],
        }
        for name, data in cases.items():
            with self.subTest(state=name):
                session_route._atomic_json(path, data)
                original = path.read_bytes()
                with self.assertRaises(builtins.RuntimeError):
                    session_route.load_route(path, root, "standalone")
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(requests.read_text(), "queued command\n")
                self.assertEqual(responses.read_text(), "prior reply\n")
                self.assertEqual(ownership.read_text(), '{"identity":"retain"}')


class RuntimeRecoveryMatrix(SandboxTestCase):
    def test_mixed_stale_records_archive_together_or_preserve_everything(self):
        for statuses, forced, allowed in (
            (("dead", "dead"), False, True),
            (("dead", "unknown"), False, False),
            (("dead", "unknown"), True, True),
            (("dead", "alive"), False, False),
            (("dead", "alive"), True, False),
        ):
            with self.subTest(statuses=statuses, forced=forced):
                root = Path.cwd() / ("case-" + str(time.time_ns()))
                root.mkdir()
                runtime = Runtime(RuntimeContext(root, root / ".runtime"))
                base = {
                    "context": str(runtime.context.state_dir),
                    "root": str(root),
                    "identity": "old",
                    "owner": {"boot_id": "previous-boot"},
                }
                server = {**base, "pid": 42, "kind": "server"}
                client = {**base, "pid": 43, "kind": "client"}
                _write(runtime.state_path, server)
                _write(runtime.clients_path, [client])
                evidence = runtime.context.state_dir / "output.log"
                evidence.write_text("keep diagnostic")
                originals = {
                    p: p.read_bytes()
                    for p in (runtime.state_path, runtime.clients_path)
                }
                with (
                    patch.object(runtime, "process_status", side_effect=statuses),
                    patch(
                        "nanos_middleware.runtime.context_matches", return_value=False
                    ),
                    patch.object(runtime, "_windows_actions") as signal,
                ):
                    if allowed:
                        result = runtime.clean_stale_state(
                            force=forced, reason="Operator checked the previous host"
                        )
                        archive = Path(result["archive"])
                        for path, content in originals.items():
                            self.assertFalse(path.exists())
                            self.assertEqual(
                                (archive / path.name).read_bytes(), content
                            )
                        self.assertEqual(
                            runtime.clean_stale_state(),
                            {"archive": None, "evicted": []},
                        )
                    else:
                        with self.assertRaises(RuntimeError):
                            runtime.clean_stale_state(
                                force=forced,
                                reason="Operator checked the previous host",
                            )
                        for path, content in originals.items():
                            self.assertEqual(path.read_bytes(), content)
                        self.assertFalse(
                            (runtime.context.state_dir / "evicted").exists()
                        )
                    signal.assert_not_called()
                self.assertEqual(evidence.read_text(), "keep diagnostic")

    def test_invalid_channel_and_corrupt_record_are_preserved(self):
        root = Path.cwd()
        runtime = Runtime(RuntimeContext(root, root / ".runtime"))
        channel = root / "source.lua"
        channel.write_text("keep source")
        record = {
            "context": str(runtime.context.state_dir),
            "root": str(root),
            "channel": str(channel),
        }
        for data, error in (
            (json.dumps(record), "not a socket"),
            ("{", None),
            ("[42]", "does not belong"),
        ):
            with self.subTest(record=data):
                runtime.state_path.write_text(data)
                with patch.object(runtime, "process_status", return_value="dead"):
                    with self.assertRaises((RuntimeError, ValueError)) as raised:
                        runtime.clean_stale_state()
                if error:
                    self.assertIn(error, str(raised.exception))
                self.assertEqual(runtime.state_path.read_text(), data)
                self.assertEqual(channel.read_text(), "keep source")


@unittest.skipUnless(
    sys.platform == "win32", "Disposable native Windows bridge lifecycle"
)
class NativeBridgeRecovery(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.root = Path.cwd()
        self.host_dir = windows_host.directory()
        self.host_dir.mkdir(parents=True)
        self.executable = str(self.root / "unused-game.exe")
        self.log = (self.root / "bridge-test.log").open("a", encoding="utf-8")
        self.addCleanup(self.log.close)

    def launch_host(self):
        process = subprocess.Popen(
            [
                sys.executable,
                windows_host.__file__,
                "--serve",
                str(self.root),
                self.executable,
            ],
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=self.log,
        )

        def cleanup():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)

        self.addCleanup(cleanup)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            host = windows_host._read_endpoint()
            if host and host["pid"] == process.pid:
                return process, host
            if process.poll() is not None:
                break
            time.sleep(0.02)
        self.fail(
            "Disposable bridge failed to publish a fresh endpoint: "
            + (self.root / "bridge-test.log").read_text()
        )

    def test_restart_ignores_stale_requests_and_keeps_client_ownership(self):
        process, previous = self.launch_host()
        process.terminate()
        process.wait(timeout=10)
        owner = self.root / "client-state.json"
        owner.write_text('{"pid":99,"identity":"preserve"}')
        for suffix in ("request", "working", "reply"):
            (self.host_dir / ("old-" + suffix + "." + suffix)).write_text(
                json.dumps(
                    {
                        "id": "old-" + suffix,
                        "token": previous["token"],
                        "action": "launch",
                        "expires": time.time() + 60,
                        "payload": {"argv": [self.executable]},
                    }
                )
            )
        (self.host_dir / "expired.request").write_text(
            json.dumps(
                {
                    "id": "expired",
                    "token": previous["token"],
                    "action": "shutdown",
                    "expires": 0,
                }
            )
        )
        (self.host_dir / "corrupt.request").write_text("{")
        (self.host_dir / "scalar.request").write_text("42")
        retained = {
            path: path.read_bytes()
            for path in (
                self.host_dir / "old-working.working",
                self.host_dir / "old-reply.reply",
            )
        }
        restarted, host = self.launch_host()
        self.assertNotEqual(host["token"], previous["token"])
        for name, message in (
            ("expired-current", {"id": "expired-current", "expires": 0}),
            ("wrong-id", {"id": "another-request", "expires": time.time() + 60}),
        ):
            windows_host.atomic(
                self.host_dir / (name + ".request"),
                {**message, "token": host["token"], "action": "shutdown"},
            )
        deadline = time.monotonic() + 10
        while list(self.host_dir.glob("*.request")) and time.monotonic() < deadline:
            self.assertIsNone(
                restarted.poll(), "Bridge died while discarding stale requests"
            )
            time.sleep(0.02)
        self.assertFalse(list(self.host_dir.glob("*.request")))
        self.assertEqual(
            windows_host.request("runtime_executable", host=host), self.executable
        )
        self.assertIsNone(restarted.poll())
        for path, content in retained.items():
            self.assertEqual(path.read_bytes(), content)
        for name in (
            "old-request",
            "expired",
            "expired-current",
            "wrong-id",
            "corrupt",
            "scalar",
        ):
            self.assertFalse((self.host_dir / (name + ".reply")).exists())
        self.assertEqual(owner.read_text(), '{"pid":99,"identity":"preserve"}')
        windows_host.request("shutdown", host=host)
        restarted.wait(timeout=10)
        self.assertEqual(restarted.returncode, 0)
        self.assertFalse((self.host_dir / "host.json").exists())

    def test_held_mutex_and_healthy_repair_preserve_the_existing_host(self):
        process, host = self.launch_host()
        duplicate = subprocess.run(
            [
                sys.executable,
                windows_host.__file__,
                "--serve",
                str(self.root),
                self.executable,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(duplicate.returncode, 0, duplicate.stderr)
        self.assertIn("mutex is held", duplicate.stdout)
        windows_host.repair_stale(str(self.root), self.executable)
        self.assertIsNone(process.poll())
        self.assertEqual(windows_host._read_endpoint()["token"], host["token"])
        self.assertEqual(
            windows_host.request("runtime_executable", host=host), self.executable
        )

    def test_live_stale_host_is_repaired_and_replacement_authenticates(self):
        process, host = self.launch_host()
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime.now(timezone.utc) + timedelta(seconds=30)
        # The process is real; only endpoint health and the startup age guard
        # are injected. CIM inspection and pinned termination remain native.
        with (
            patch("windows_host._read_endpoint", return_value=None),
            patch("windows_host.datetime", clock),
            redirect_stdout(io.StringIO()),
        ):
            windows_host.repair_stale(str(self.root), self.executable)
        process.wait(timeout=10)
        _, replacement = self.launch_host()
        self.assertNotEqual(replacement["token"], host["token"])
        self.assertEqual(
            windows_host.request("runtime_executable", host=replacement),
            self.executable,
        )
