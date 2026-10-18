"""Shared Steam host degradation blocks bridged client launch preflight."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nanos_middleware import Runtime, RuntimeContext
from nanos_middleware.runtime import ClientPreflightError


class SteamHostStateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.runtime = Runtime(
            RuntimeContext(
                root,
                root / ".runtime",
                client_executable=Path("/mnt/c/Game/NanosWorld.exe"),
                windows_host_dir=root / ".logs/windows-host",
            )
        )

    def test_explicit_host_degradation_refuses_before_client_spawn(self):
        calls = []
        receipt = {
            "ok": True,
            "process": {"state": "running"},
            "host_state": {
                "status": "degraded",
                "degraded": True,
                "reason": "Host-wide auth-ticket exhaustion was observed.",
                "steam_process": {"state": "running"},
                "recovery": {"steam_command": "steam restart"},
            },
        }

        def request(action, payload=None, timeout=20):
            calls.append(action)
            if action == "runtime_executable":
                return r"C:\Game\NanosWorld.exe"
            if action == "steam_status":
                return receipt
            raise AssertionError(f"unexpected host action: {action}")

        with (
            patch.object(self.runtime.bridge, "request", side_effect=request),
            patch.object(
                self.runtime,
                "_checked_client_preflight",
                return_value={"allowed": True},
            ),
            patch.object(
                self.runtime,
                "_client_path",
                return_value=Path("/mnt/c/Game/NanosWorld.exe"),
            ),
            patch("nanos_middleware.runtime.subprocess.Popen") as spawn,
        ):
            with self.assertRaises(ClientPreflightError) as raised:
                self.runtime.start_clients(1, 7777)

        self.assertIn("CLIENT_HOST_DEGRADED", str(raised.exception))
        self.assertEqual(calls, ["runtime_executable", "steam_status"])
        spawn.assert_not_called()
        self.assertEqual(self.runtime.owned_clients(), [])

    def test_host_wide_unattributed_exhaustion_is_reported_to_bridge(self):
        error = RuntimeError("client launch failed")
        evidence = {
            "attributed": False,
            "scope": "host_wide_unattributed",
            "host_wide": {
                "code": "CLIENT_STEAM_AUTH_EXHAUSTED",
                "matched": ["Too many Steam auth tickets may be pending."],
            },
        }
        with (
            patch.object(
                self.runtime,
                "_client_launch_log_evidence",
                return_value=evidence,
            ),
            patch.object(
                self.runtime.bridge, "request", return_value={"recorded": True}
            ) as request,
        ):
            result = self.runtime._annotate_client_launch_error(error, [])

        self.assertIs(result, error)
        request.assert_called_once_with(
            "steam_degradation_report", {"code": "CLIENT_STEAM_AUTH_EXHAUSTED"}
        )
        self.assertIn("host_wide", error.launch_evidence)
        self.assertNotIn("host_state_report_error", error.launch_evidence)

    def test_attributed_auth_exhaustion_is_reported_but_stale_peer_evidence_is_not(
        self,
    ):
        evidence = {
            "attributed": True,
            "scope": "current_launch",
            "run_id": "0123456789abcdef01234567",
            "spawn_time": 1_800_000_000.0,
            "path": "NanosWorldCore.log",
            "size": 120,
            "modified": 1_800_000_001.0,
            "section_start": 0,
            "section_end": 120,
            "_max_lines": 12,
            "_sections": [
                {
                    "start": 0,
                    "end": 120,
                    "text": "FATAL Failed to get Steam Auth Ticket for Web API! "
                    "Too many Steam auth tickets may be pending.",
                }
            ],
        }
        with patch.object(
            self.runtime.bridge, "request", return_value={"recorded": True}
        ) as request:
            failure = self.runtime._record_launch_failure(evidence)

        self.assertEqual(failure["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
        request.assert_called_once_with(
            "steam_degradation_report", {"code": "CLIENT_STEAM_AUTH_EXHAUSTED"}
        )

        stale = {
            "attributed": False,
            "scope": "stale_or_peer",
            "host_wide": {
                "code": "CLIENT_STEAM_AUTH_EXHAUSTED",
                "matched": ["stale peer fatal"],
            },
        }
        with patch.object(self.runtime.bridge, "request") as request:
            self.assertIsNone(self.runtime._record_launch_failure(stale))
        request.assert_not_called()

    def test_failed_degradation_receipt_remains_actionable(self):
        evidence = {
            "attributed": False,
            "scope": "host_wide_unattributed",
            "host_wide": {
                "code": "CLIENT_STEAM_AUTH_EXHAUSTED",
                "matched": ["Steam auth-ticket exhaustion"],
            },
        }
        with patch.object(
            self.runtime.bridge,
            "request",
            return_value={
                "ok": False,
                "code": "steam_identity_unavailable",
                "recorded": False,
                "message": "No degradation marker was written.",
            },
        ):
            self.runtime._record_launch_failure(evidence)

        self.assertIn("steam_identity_unavailable", evidence["host_state_report_error"])
        self.assertIn(
            "No degradation marker was written", evidence["host_state_report_error"]
        )


if __name__ == "__main__":
    unittest.main()
