"""Standalone recovery and independent Windows bridge regression coverage."""

import importlib
import io
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import client
import read_logs
import runner
import server
import signals
import webui
from support import SandboxTestCase
from nanos_middleware import Runtime, RuntimeContext, RuntimeError
from nanos_middleware.runtime import _shipping_path, _write

standalone = importlib.import_module("standalone")


class StandaloneSandboxTestCase(SandboxTestCase):
    def setUp(self):
        super().setUp()
        # Windows temp paths may use an 8.3 alias. CLI workspace resolution
        # expands it; create fixtures in that same canonical owner context.
        os.chdir(Path.cwd().resolve())


class RecoveryTests(StandaloneSandboxTestCase):
    def test_foreign_owner_cli_paths_preserve_state_and_explain_recovery(self):
        root = Path.cwd()
        runtime = Runtime(RuntimeContext(root, root / ".logs/standalone"))
        record = dict(
            kind="server",
            platform="linux",
            pid=123,
            identity="foreign",
            context=str(runtime.context.state_dir),
            root=str(root),
            run_id="owner-run",
            owner={"pid_namespace": "pid:[foreign]", "boot_id": "foreign"},
            token="PRIVATE_TOKEN",
        )
        _write(runtime.state_path, record)
        original = runtime.state_path.read_bytes()
        for arguments, expected in [
            (["server", "status"], "INACCESSIBLE"),
            (["server", "stop"], "refusing termination"),
            (
                ["server", "stop", "--force", "--stale-session"],
                "--stale-session is not applicable",
            ),
        ]:
            result = subprocess.run(
                [sys.executable, runner.__file__, "--workspace", str(root), *arguments],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertIn(expected, result.stdout)
            self.assertIn("owning host/PID namespace", result.stdout)
            self.assertIn("server stop", result.stdout)
            self.assertIn("pid:[foreign]", result.stdout)
            self.assertNotIn("PRIVATE_TOKEN", result.stdout)
            self.assertEqual(runtime.state_path.read_bytes(), original)

        with (
            patch("nanos_middleware.runtime._linux_identity") as identity,
            patch.object(runtime, "_request") as request,
            patch(
                "nanos_middleware.runtime.signal.pidfd_send_signal", create=True
            ) as signal_process,
        ):
            with self.assertRaisesRegex(RuntimeError, "refusing termination"):
                runtime.stop_server(kill=True)
        identity.assert_not_called()
        request.assert_not_called()
        signal_process.assert_not_called()
        self.assertEqual(runtime.state_path.read_bytes(), original)


class BridgeSelectionTests(StandaloneSandboxTestCase):
    def install(self, host_dir=None):
        # The adapter replaces legacy module functions; restore them for other tests.
        stack = self.enterContext(ExitStack())
        for module in (client, read_logs, server, signals, webui):
            for name, value in list(vars(module).items()):
                if callable(value):
                    stack.enter_context(patch.object(module, name, value))
        return standalone.install(host_dir=host_dir)

    def test_explicit_missing_bridge_refuses_launch_and_preserves_records(self):
        root = Path.cwd()
        bridge = root / "operator/windows-host"
        runtime = self.install(bridge)
        runtime.clients_path.write_text('[{"run_id":"existing"}]')
        original = runtime.clients_path.read_bytes()
        with (
            patch("nanos_middleware.runtime._powershell") as direct,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertFalse(client.start_client())
        self.assertIn("CLIENT_HOST_UNAVAILABLE", output.getvalue())
        self.assertIn("host start", output.getvalue())
        self.assertIn(str(bridge), output.getvalue())
        self.assertEqual(runtime.clients_path.read_bytes(), original)
        direct.assert_not_called()

    def test_cli_passes_absolute_host_directory_before_changing_workspace(self):
        root = Path.cwd()
        with patch("standalone.install") as install, redirect_stdout(io.StringIO()):
            install.return_value.status_snapshot.return_value = {}
            runner.main(
                [
                    "--workspace",
                    str(root),
                    "--host-dir",
                    "operator/windows-host",
                    "status",
                ]
            )
        install.assert_called_once_with(host_dir=str(root / "operator/windows-host"))

    def test_recorded_bridge_is_used_by_later_inspection_and_health(self):
        root = Path.cwd()
        runtime = Runtime(RuntimeContext(root, root / ".logs/standalone"))
        bridge = root / "operator/windows-host"
        record = dict(
            kind="client",
            platform="windows",
            context=str(runtime.context.state_dir),
            root=str(root),
            run_id="client-run",
            pid=42,
            identity="creation",
            windows_host_dir=str(bridge),
            verified_tree=True,
            processes=[dict(pid=42, identity="creation", executable="game.exe")],
        )
        _write(runtime.clients_path, [record])
        with (
            patch(
                "nanos_middleware.windows_bridge.WindowsBridge.request",
                return_value=[record["processes"][0]],
            ) as request,
            patch("nanos_middleware.runtime._powershell") as direct,
        ):
            self.assertEqual(runtime.process_status(record), "alive")
            request.assert_called_with("runtime_snapshot", {"pids": [42]})
            direct.assert_not_called()
        with (
            patch.object(Runtime, "owned_clients", return_value=[record]),
            patch.object(Runtime, "process_status", return_value="alive"),
            patch(
                "nanos_middleware.windows_bridge.WindowsBridge.request", return_value={}
            ) as request,
        ):
            self.assertEqual(runtime.client_health(), [])
            request.assert_called_once_with("runtime_health", {"entry": record})

    def test_launch_inspection_monitor_and_later_stop_share_bridge(self):
        root = Path.cwd()
        bridge = root / "operator/.logs/windows-host"
        runtime = self.install(bridge)
        calls, row = [], {}

        def request(channel, action, payload=None, timeout=20):
            self.assertEqual(channel.directory, bridge)
            calls.append(action)
            if action == "runtime_executable":
                return "C:\\game\\NanosWorld.exe"
            if action == "launch":
                row.update(
                    pid=42,
                    identity="creation",
                    executable=_shipping_path(payload["argv"][0]),
                    command=subprocess.list2cmdline(payload["argv"]),
                )
                return {"pid": 42}
            if action == "runtime_snapshot":
                return [row] if row else []
            if action == "runtime_health":
                return {}
            return True

        with (
            patch(
                "nanos_middleware.windows_bridge.WindowsBridge.request",
                autospec=True,
                side_effect=request,
            ),
            patch.object(
                Runtime, "_checked_client_preflight", return_value={"allowed": True}
            ),
            patch(
                "nanos_middleware.runtime._powershell",
                side_effect=AssertionError("direct interop forbidden"),
            ),
            patch("nanos_middleware.runtime.subprocess.Popen") as watcher,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertTrue(
                client.start_client(
                    connect="192.0.2.1:7777", timeout=30, skip_steam_check=True
                ),
                output.getvalue(),
            )
            record = json.loads(runtime.clients_path.read_text())[0]
            self.assertEqual(record["windows_host_dir"], str(bridge))
            self.assertEqual(
                json.loads(watcher.call_args.args[0][-1])["windows_host_dir"],
                str(bridge),
            )
            later = Runtime(RuntimeContext(root, runtime.context.state_dir))
            self.assertEqual(later.process_status(record), "alive")
            self.assertEqual(later.client_health(), [])
            row.clear()  # Owner bridge confirms the client has exited.
            later.stop_clients()
            self.assertEqual(json.loads(runtime.clients_path.read_text()), [])
        for action in (
            "launch",
            "runtime_snapshot",
            "runtime_monitor",
            "runtime_health",
        ):
            self.assertIn(action, calls)

    def test_retained_session_forwards_host_directory_to_workers(self):
        bridge = str(Path.cwd() / "operator/.logs/windows-host")
        with patch(
            "runner.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, "ok"),
        ) as worker:
            reply, close = runner.dispatch_session_request(
                json.dumps({"argv": ["client", "start"]}),
                str(Path.cwd()),
                host_dir=bridge,
            )
        self.assertEqual(reply["exit_code"], 0)
        self.assertFalse(close)
        self.assertEqual(
            worker.call_args.args[0][-4:], ["--host-dir", bridge, "client", "start"]
        )

    def test_stale_explicit_bridge_fails_before_launch(self):
        bridge = Path.cwd() / "operator/.logs/windows-host"
        bridge.mkdir(parents=True)
        _write(
            bridge / "host.json", {"token": "private", "heartbeat": time.time() - 30}
        )
        runtime = self.install(bridge)
        with (
            patch("nanos_middleware.runtime._powershell") as direct,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertFalse(client.start_client())
        self.assertIn("CLIENT_HOST_UNAVAILABLE", output.getvalue())
        self.assertNotIn("private", output.getvalue())
        self.assertFalse(runtime.clients_path.exists())
        self.assertEqual(list(bridge.glob("*.request")), [])
        direct.assert_not_called()
