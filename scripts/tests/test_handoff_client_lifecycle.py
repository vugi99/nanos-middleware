"""Owner validation remains cheap and client records survive server shutdown."""

import json
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import standalone

import support  # noqa: F401
import runner
import session_handoff
import session_route
from support import SandboxTestCase
from nanos_middleware import Runtime, RuntimeContext
from nanos_middleware.runtime import _write


class ClientHandoffTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self._sandbox_dir).resolve()
        self.state = self.root / ".logs/standalone"
        self.runtime = Runtime(RuntimeContext(self.root, self.state))
        self.owner = session_route.execution_context()
        self.client = dict(
            kind="client",
            root=str(self.root),
            context=str(self.state),
            run_id="client-a",
            owner=self.owner,
            pid=42,
            identity="birth-a",
            platform="windows",
        )
        _write(self.runtime.clients_path, [self.client])
        self.metadata = dict(
            route_session_id="session-a",
            route_owner=self.owner,
            clients=session_handoff.client_bindings(self.state, self.root, self.owner),
        )

    def test_client_handoff_does_not_require_server_or_windows_inspection(self):
        with (
            patch.object(
                Runtime,
                "_windows_snapshot",
                side_effect=AssertionError("slow inspection"),
            ),
            patch("runner.subprocess.run") as worker,
        ):
            for argv in (["client", "status"], ["client", "stop", "--pid", "42"]):
                runner._verify_handoff_target(self.metadata, argv, str(self.root), None)
            worker.assert_not_called()
        self.runtime.clients_path.unlink()
        with self.assertRaisesRegex(ValueError, "changed"):
            runner._verify_handoff_target(
                self.metadata, ["client", "stop"], str(self.root), None
            )
        self.metadata["clients"] = []
        runner._verify_handoff_target(
            self.metadata, ["client", "status"], str(self.root), None
        )

    def test_client_scope_owner_and_run_changes_are_refused(self):
        for changes in (
            dict(context="other"),
            dict(root="other"),
            dict(owner={"boot_id": "other"}),
            dict(run_id="other"),
            dict(owner=None),
        ):
            _write(self.runtime.clients_path, [self.client | changes])
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                runner._verify_handoff_target(
                    self.metadata, ["client", "stop"], str(self.root), None
                )
        _write(self.runtime.clients_path, [self.client])
        with self.assertRaisesRegex(ValueError, "invalid client"):
            runner._verify_handoff_target(
                self.metadata, ["server", "stop"], str(self.root), None
            )

    def test_request_submits_client_binding_after_server_record_is_removed(self):
        request_path, response_path = self.root / "requests", self.root / "responses"
        request_path.touch()
        response_path.touch()
        route = session_route.OwnerRoute(
            self.state / "session_route.json",
            self.root,
            "standalone",
            request_path,
            response_path,
        )
        real_dump = session_handoff.json.dumps

        def encode(value, **kwargs):
            if isinstance(value, dict) and "handoff" in value:
                self.assertEqual(value["handoff"]["clients"], self.metadata["clients"])
                # Preload the response, which request() skips if already written.
                self.reply = dict(event="result", id=value["id"], exit_code=0)
            return real_dump(value, **kwargs)

        def after_submit(delay):
            with response_path.open("a") as stream:
                stream.write(real_dump(self.reply) + "\n")

        try:
            with (
                patch("session_handoff.json.dumps", side_effect=encode),
                patch("session_handoff.time.sleep", side_effect=after_submit),
            ):
                reply = session_handoff.request(
                    self.root, "standalone", ["client", "status"], timeout=2
                )
            self.assertEqual(reply["exit_code"], 0)
        finally:
            route.close()

    def test_light_status_never_inspects_windows_and_labels_saved_clients(self):
        started = time.monotonic()
        with (
            patch.object(
                self.runtime,
                "owned_clients",
                side_effect=AssertionError("slow client tree"),
            ),
            patch.object(
                self.runtime,
                "client_health",
                side_effect=AssertionError("slow client health"),
            ),
            patch.object(
                self.runtime,
                "process_status",
                side_effect=AssertionError("client liveness"),
            ),
            patch("windows_host.endpoint", return_value=None),
        ):
            snapshot = standalone.runtime_status_snapshot(
                self.runtime, self.root, "standalone", inspect_clients=False
            )
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(snapshot["clients"]["inspection"], "skipped")
        self.assertEqual(snapshot["clients"]["processes"][0]["state"], "UNVERIFIED")
        self.assertEqual(snapshot["clients"]["state"], "UNKNOWN")

    def test_server_validation_uses_bounded_light_status_and_refuses_owner_mismatch(
        self,
    ):
        metadata = dict(
            route_session_id="session-a",
            route_owner=self.owner,
            run_id="server-a",
            owner=self.owner,
        )
        snapshot = dict(
            server=dict(state="RUNNING", owner=self.owner),
            session=dict(id="server-a", recorded_id="server-a"),
        )
        completed = subprocess.CompletedProcess([], 0, json.dumps(snapshot))
        with patch("runner.subprocess.run", return_value=completed) as worker:
            runner._verify_handoff_target(
                metadata, ["exec", "players"], str(self.root), None
            )
            self.assertEqual(
                worker.call_args.args[0][-2:], ["status", "--no-client-inspection"]
            )
            self.assertEqual(worker.call_args.kwargs["timeout"], 15)
        snapshot["server"]["owner"] = {"boot_id": "other"}
        with (
            patch(
                "runner.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps(snapshot)),
            ),
            self.assertRaisesRegex(ValueError, "owner identity"),
        ):
            runner._verify_handoff_target(
                metadata, ["exec", "players"], str(self.root), None
            )
