"""Live gate regressions use fake runtimes, never the operator workspace."""

import argparse
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import live_e2e
import runtime_e2e

import support  # noqa: F401
from support import SandboxTestCase


class LiveGateTests(SandboxTestCase):
    def args(self):
        return argparse.Namespace(
            server_root=Path.cwd(),
            host_dir=Path.cwd() / "bridge",
            output=Path.cwd() / "evidence",
        )

    def run_gate(self, args):
        with redirect_stdout(io.StringIO()):
            code = runtime_e2e.run(args)
        return code, json.loads((args.output / "report.json").read_text())

    def test_missing_bridge_fails_before_staging_or_server_launch(self):
        preflight = Mock()
        preflight._windows_snapshot.side_effect = RuntimeError(
            "CLIENT_HOST_UNAVAILABLE: UtilBindVsockAnyPort socket failed"
        )
        with (
            patch.object(runtime_e2e, "Runtime", return_value=preflight),
            patch.object(runtime_e2e, "stage") as stage,
        ):
            code, report = self.run_gate(self.args())
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "failed")
        self.assertIn("CLIENT_HOST_UNAVAILABLE", report["failure"]["message"])
        stage.assert_not_called()
        preflight.start_server.assert_not_called()
        preflight.stop_server.assert_not_called()

    def test_legacy_harness_reports_bridge_failure_before_starting_server(self):
        preflight = Mock()
        preflight._windows_snapshot.side_effect = RuntimeError(
            "CLIENT_HOST_UNAVAILABLE: socket failed"
        )
        with (
            patch.object(live_e2e.sys, "argv", ["live_e2e.py"]),
            patch("standalone.Runtime", return_value=preflight),
            patch.object(live_e2e.server, "find_running_server_pids") as inspect,
            patch.object(live_e2e.server, "start_server") as start,
            redirect_stdout(io.StringIO()) as output,
        ):
            code = live_e2e.main()
        self.assertEqual(code, 1)
        self.assertIn("CLIENT_HOST_UNAVAILABLE: socket failed", output.getvalue())
        inspect.assert_not_called()
        start.assert_not_called()

    def test_wsl_requires_explicit_bridge_even_if_direct_interop_works(self):
        args = self.args()
        args.host_dir = None
        with (
            patch.dict(runtime_e2e.os.environ, {"WSL_DISTRO_NAME": "test"}),
            patch.object(runtime_e2e, "Runtime") as runtime,
        ):
            code, report = self.run_gate(args)
        self.assertEqual(code, 1)
        self.assertIn("require --host-dir", report["failure"]["message"])
        runtime.return_value._windows_snapshot.assert_not_called()

    def fixture(self):
        preflight = Mock()
        preflight._windows_snapshot.return_value = {}
        preflight.preflight_clients.return_value = {"allowed": True, "server": {"status": "known", "version": "1.160.0"}}
        runtime = Mock()
        runtime.signals.return_value = {"clients_ready": 1}
        runtime.wait.return_value = {"client_command_readiness": {"command_ready": True}}
        def execute_report(command, **kwargs):
            if command == "client_lua_run 2147483647 return 1":
                return {"status": "failed", "output": "Connected players: 1: fixture",
                        "report": {"code": "PLAYER_NOT_CONNECTED"}}
            return {"status": "completed",
                    "output": kwargs.get("wait_for", "marker") + "\nSummary: 2 passes, 0 errors, 0 skips (Server: 1/0/0 - Client 1: 1/0/0)"}

        runtime.execute_report.side_effect = execute_report
        runtime.owned_clients.return_value = []
        runtime.owned_server.return_value = {"pid": 123, "installation": {"status": "known", "version": "1.160.0"}}
        runtime.logs.return_value = "Starting Server at Port: 7777. Server Version: 1.160.0. Unreal Version: 5.7.4."
        runtime.process_status.return_value = "dead"
        return preflight, runtime

    def test_client_failure_cannot_be_masked_by_successful_server_or_cleanup(self):
        preflight, runtime = self.fixture()
        runtime.start_clients.side_effect = RuntimeError(
            "CLIENT_HOST_UNAVAILABLE: heartbeat died"
        )
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ),
        ):
            code, report = self.run_gate(self.args())
        self.assertEqual(code, 1)
        self.assertIn(
            "real server ready", [check["name"] for check in report["checks"]]
        )
        runtime.stop_clients.assert_called_once()
        runtime.stop_server.assert_called_once()
        self.assertEqual(report["status"], "failed")

    def test_uncertain_client_cleanup_fails_gate_and_still_stops_owned_server(self):
        preflight, runtime = self.fixture()
        runtime.stop_clients.side_effect = RuntimeError("identity uncertain")
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ),
        ):
            code, report = self.run_gate(self.args())
        self.assertEqual(code, 1)
        self.assertFalse(report["cleanup"][0]["confirmed_dead"])
        runtime.stop_server.assert_called_once()

    def test_success_requires_fresh_reload_checkpoint_and_both_cleanups(self):
        preflight, runtime = self.fixture()
        runtime.execute.side_effect = ["players-cursor", "reload-cursor"]
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ),
        ):
            code, report = self.run_gate(self.args())
        self.assertEqual(code, 0)
        runtime.wait.assert_any_call(
            "client_ready", cursor="reload-cursor", timeout=120
        )
        runtime.stop_clients.assert_called_once_with(
            wait_disconnected=True, wait_timeout=30
        )
        self.assertTrue(all(entry["confirmed_dead"] for entry in report["cleanup"]))

    def test_live_version_gate_refuses_unknown_ambiguous_and_mismatched_versions(self):
        _, runtime = self.fixture()
        self.assertTrue(runtime_e2e.server_version_evidence(runtime)['matches'])
        for text in ('', 'Starting Server at Port: 7777. Server Version: 1.159.0.',
                     'Starting Server at Port: 7777. Server Version: 1.160.0.\nStarting Server at Port: 7777. Server Version: 1.159.0.'):
            runtime.logs.return_value = text
            self.assertFalse(runtime_e2e.server_version_evidence(runtime)['matches'])
        runtime.logs.return_value = 'Starting Server at Port: 7777. Server Version: 1.160.0.'
        runtime.owned_server.return_value = {'installation': {'status': 'unknown', 'version': None}}
        self.assertFalse(runtime_e2e.server_version_evidence(runtime)['matches'])

    def test_suite_requires_actual_server_and_client_passes_without_errors_or_skips(
        self,
    ):
        self.assertTrue(
            runtime_e2e.suites_passed(
                "Summary: 2 passes, 0 errors, 0 skips (Server: 1/0/0 - Client 1: 1/0/0)"
            )
        )
        for output in (
            "Summary: 1 passes, 0 errors, 0 skips (Server: 1/0/0)",
            "Summary: 0 passes, 0 errors, 0 skips (Server: 0/0/0 - Client 1: 0/0/0)",
            "Summary: 2 passes, 10 errors, 0 skips (Server: 1/0/0 - Client 1: 1/10/0)",
            "Summary: 2 passes, 0 errors, 1 skips (Server: 1/0/0 - Client 1: 1/0/1)",
        ):
            with self.subTest(output=output):
                self.assertFalse(runtime_e2e.suites_passed(output))
