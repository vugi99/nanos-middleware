"""Steam auth-ticket exhaustion is a launch failure, not an ordinary timeout.

Covers launch-scoped client log attribution (run marker, rotation, NUL padding,
stale and peer sections), the distinct ``client_steam_auth_exhausted`` reason,
the retry block with its supported reset, and safe manager error propagation.
"""

import json
import os
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from nanos_middleware import (
    ClientLaunchError,
    ClientPreflightError,
    Runtime,
    RuntimeContext,
)
from nanos_middleware import client_launch as launch
from nanos_middleware.runtime import _read, _write

FATAL = (
    "FATAL Failed to get Steam Auth Ticket for Web API! "
    "Too many Steam auth tickets may be pending.\n"
)
RUN_A = "a1b2c3d4e5f60718293a4b5c"
RUN_B = "b1b2c3d4e5f60718293a4b5c"


def header(run_id):
    """A log line carrying one launch's session marker, as Unreal writes it."""
    return (
        "LogInit: Command Line: NanosWorld.exe -playtest +connect 1.2.3.4:7777 "
        "-nullrhi -log -nanos-session-" + run_id + "\n"
    )


class LaunchLogAttributionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="nm56-")
        self.addCleanup(temporary.cleanup)
        self.logs = Path(temporary.name)
        self.now = time.time()

    def log(self, name="NanosWorldCore.log"):
        return self.logs / name

    def write(self, text, name="NanosWorldCore.log"):
        path = self.log(name)
        path.write_bytes(text.encode("utf-8"))
        return path

    def evidence(self, run_id, spawn_time=None):
        return launch.launch_failure_evidence(
            self.logs, run_id, self.now if spawn_time is None else spawn_time
        )

    def test_terminal_exhaustion_is_classified_with_the_actual_fatal(self):
        self.write(header(RUN_A) + FATAL)
        evidence = self.evidence(RUN_A)
        self.assertEqual(evidence["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
        self.assertEqual(evidence["reason"], "client_steam_auth_exhausted")
        self.assertEqual(evidence["run_id"], RUN_A)
        self.assertEqual(evidence["attribution"], "run_id_section")
        self.assertTrue(evidence["log"]["path"].endswith("NanosWorldCore.log"))
        self.assertIn("Too many Steam auth tickets", evidence["matched"][0])
        self.assertTrue(
            any("Too many Steam auth tickets" in line for line in evidence["excerpt"])
        )
        self.assertIn("Restart Steam", evidence["recovery"])
        json.dumps(evidence)

    def test_stale_fatal_from_a_previous_launch_is_not_attributed(self):
        self.write(header(RUN_A) + FATAL + header(RUN_B))
        self.assertIsNone(self.evidence(RUN_B))

    def test_peer_section_fatal_is_not_attributed_to_this_launch(self):
        self.write(header(RUN_A) + header(RUN_B) + FATAL)
        self.assertIsNone(self.evidence(RUN_A))
        self.assertIsNotNone(self.evidence(RUN_B))

    def test_repeated_marker_prefers_the_section_with_the_failure(self):
        self.write(header(RUN_A) + FATAL + header(RUN_A))
        evidence = self.evidence(RUN_A)
        self.assertEqual(evidence["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
        self.assertTrue(
            any("Too many Steam auth tickets" in line for line in evidence["excerpt"])
        )
        self.assertLessEqual(
            evidence["log"]["section_end"], Path(evidence["log"]["path"]).stat().st_size
        )

    def test_rotated_utf16_nul_padded_log_is_decoded(self):
        rotated = self.log("NanosWorldCore_2026.10.16_10.00.00.log")
        rotated.write_bytes((header(RUN_A) + FATAL).encode("utf-16-le") + b"\x00" * 32)
        self.write("unrelated newer active output\n")
        evidence = self.evidence(RUN_A)
        self.assertEqual(evidence["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
        self.assertEqual(evidence["attribution"], "run_id_section")

    def test_nul_interleaved_records_are_decoded(self):
        self.write(
            "\x00".join((header(RUN_A) + FATAL).splitlines(keepends=True)) + "\x00"
        )
        self.assertEqual(self.evidence(RUN_A)["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")

    def test_stale_file_and_missing_directory_are_reported_not_classified(self):
        path = self.write(header(RUN_A) + FATAL)
        old = self.now - 3600
        os.utime(path, (old, old))
        self.assertIsNone(self.evidence(RUN_A))
        self.assertEqual(
            launch.attribute_launch_log(self.logs, RUN_A, self.now)["reason"],
            "no_attributed_log",
        )
        missing = launch.attribute_launch_log(self.logs / "absent", RUN_A, self.now)
        self.assertFalse(missing["attributed"])
        self.assertEqual(missing["reason"], "client_log_unavailable")

    def test_other_fatal_lines_are_kept_as_evidence_without_a_reason(self):
        self.write(header(RUN_A) + "FATAL Something else broke\n")
        attributed = launch.attribute_launch_log(self.logs, RUN_A, self.now)
        self.assertTrue(attributed["attributed"])
        self.assertIsNone(launch.classify_attributed(attributed))
        self.assertIn("Something else broke", attributed["fatal_lines"][0])

    def test_secrets_are_redacted_but_the_diagnostic_stays_readable(self):
        self.write(header(RUN_A) + "token=private-value\n" + FATAL)
        evidence = self.evidence(RUN_A)
        excerpt = "\n".join(evidence["excerpt"])
        self.assertIn("[redacted]", excerpt)
        self.assertNotIn("private-value", excerpt)
        self.assertIn("Failed to get Steam Auth Ticket", evidence["matched"][0])

    def test_host_wide_fatal_without_a_run_marker_is_not_a_launch_failure(self):
        self.write(FATAL)
        evidence = launch.attribute_launch_log(self.logs, RUN_A, self.now)
        self.assertFalse(evidence["attributed"])
        self.assertEqual(evidence["scope"], launch.SCOPE_HOST_WIDE_UNATTRIBUTED)
        self.assertEqual(evidence["host_wide"]["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
        self.assertIn(
            "Too many Steam auth tickets", evidence["host_wide"]["matched"][0]
        )
        self.assertIsNone(launch.launch_failure_evidence(self.logs, RUN_A, self.now))

    def test_stale_fatal_before_the_current_marker_is_excluded(self):
        self.write(FATAL + header(RUN_B))
        attributed = launch.attribute_launch_log(self.logs, RUN_B, self.now)
        self.assertTrue(attributed["attributed"])
        self.assertEqual(attributed["scope"], launch.SCOPE_STALE_OR_PEER)
        self.assertEqual(
            attributed["stale_or_peer"]["status"], "outside_current_section"
        )
        self.assertIsNone(launch.compose_launch_failure(attributed))

    def test_peer_fatal_after_another_marker_is_excluded(self):
        self.write(header(RUN_A) + header(RUN_B) + FATAL)
        attributed = launch.attribute_launch_log(self.logs, RUN_A, self.now)
        self.assertTrue(attributed["attributed"])
        self.assertEqual(attributed["scope"], launch.SCOPE_STALE_OR_PEER)
        self.assertIn(
            "Too many Steam auth tickets",
            attributed["stale_or_peer"]["matched"][0],
        )
        self.assertIsNone(launch.compose_launch_failure(attributed))

    def test_host_wide_fatal_is_detected_in_nul_padded_records(self):
        self.write("\x00".join(FATAL.splitlines(keepends=True)) + "\x00")
        evidence = launch.attribute_launch_log(self.logs, RUN_A, self.now)
        self.assertEqual(evidence["scope"], launch.SCOPE_HOST_WIDE_UNATTRIBUTED)
        self.assertEqual(evidence["host_wide"]["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")

    def test_peer_marker_without_the_current_marker_is_peer_data(self):
        self.write(header(RUN_B) + FATAL)
        evidence = launch.attribute_launch_log(self.logs, RUN_A, self.now)
        self.assertFalse(evidence["attributed"])
        self.assertEqual(evidence["scope"], launch.SCOPE_STALE_OR_PEER)
        self.assertEqual(evidence["stale_or_peer"]["status"], "peer_marker_only")
        self.assertIsNone(launch.launch_failure_evidence(self.logs, RUN_A, self.now))

    def test_truncated_window_without_a_marker_is_not_host_wide(self):
        self.write("x" * 4096 + "\n" + FATAL)
        evidence = launch.attribute_launch_log(
            self.logs, RUN_A, self.now, max_scan_bytes=1024
        )
        self.assertFalse(evidence["attributed"])
        self.assertNotEqual(evidence["scope"], launch.SCOPE_HOST_WIDE_UNATTRIBUTED)
        self.assertEqual(evidence["scope"], launch.SCOPE_UNATTRIBUTED)
        self.assertTrue(evidence["candidates"][0]["truncated_before"])

    def test_log_directory_override_and_candidate_bound(self):
        directory = launch.client_log_directory({"NANOS_CLIENT_LOG_DIR": "C:\\Logs"})
        self.assertEqual(str(directory).replace("\\", "/"), "/mnt/c/Logs")
        for index in range(12):
            self.write(
                header(RUN_A), f"NanosWorldCore_2026.10.16_10.00.{index:02d}.log"
            )
        names = [path.name for path in launch.client_log_files(self.logs, limit=3)]
        self.assertEqual(
            names,
            [
                "NanosWorldCore_2026.10.16_10.00.11.log",
                "NanosWorldCore_2026.10.16_10.00.10.log",
                "NanosWorldCore_2026.10.16_10.00.09.log",
            ],
        )


class RuntimeLaunchFailureTests(unittest.TestCase):
    """Runtime integration: detection, blocking, reset and error propagation."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="nm56-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "server"
        self.root.mkdir()
        self.logs = Path(temporary.name) / "client-logs"
        self.logs.mkdir()
        self.runtime = Runtime(RuntimeContext(self.root, self.root / ".logs/state"))
        self.addCleanup(self.stop)

    def stop(self):
        record = self.runtime.owned_server()
        if record and record.get("identity"):
            self.runtime.stop_server(record)

    def write_log(self, run_id, extra="", name="NanosWorldCore.log"):
        path = self.logs / name
        path.write_bytes((header(run_id) + extra).encode("utf-8"))
        return path

    def fake_bridge(self):
        bridge = Mock()
        bridge.health_status.return_value = {"available": True}
        bridge.request.side_effect = lambda action, payload=None: {
            "runtime_executable": "C:\\Game\\NanosWorld.exe",
            "launch": {"pid": 4242},
            "runtime_monitor": True,
            "steam_degradation_report": {"ok": True},
        }[action]
        return bridge

    def launch(self, run_id, probe=0.2):
        """Run start_clients against a faked Windows bridge and launch marker."""
        self.runtime.bridge = self.fake_bridge()

        original_token_hex = secrets.token_hex

        def token_hex(size=32):
            return run_id if size == 12 else original_token_hex(size)

        def verify(record, **kwargs):
            record.update(verified_tree=True, tree_uncertain=False)

        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch("nanos_middleware.runtime.secrets.token_hex", side_effect=token_hex),
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
            patch.object(
                self.runtime,
                "_checked_client_preflight",
                return_value={"allowed": True},
            ),
            patch.object(self.runtime, "_windows_identity", return_value=None),
            patch.object(self.runtime, "_refresh_client_tree", side_effect=verify),
            patch.object(self.runtime, "stop_clients") as stop,
        ):
            self.stop_mock = stop
            result = self.runtime.start_clients(
                1,
                7777,
                skip_steam_check=True,
                launch_failure_probe=probe,
            )
        return result, stop

    def test_launch_probe_raises_the_classified_failure_and_blocks_retry(self):
        self.write_log(RUN_A, FATAL)
        with self.assertRaises(ClientLaunchError) as raised:
            self.launch(RUN_A)
        evidence = raised.exception.evidence
        self.assertEqual(evidence["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
        self.assertEqual(evidence["reason"], "client_steam_auth_exhausted")
        self.assertIn("Too many Steam auth tickets", evidence["matched"][0])
        self.assertEqual(evidence["run_id"], RUN_A)
        # The failed launch is stopped instead of being left alive with tickets.
        self.stop_mock.assert_called_once()
        self.assertEqual(self.stop_mock.call_args.args[0][0]["run_id"], RUN_A)
        # The classified failure is recorded for the context and the record.
        block = self.runtime.client_launch_failure()
        self.assertTrue(block["blocked"])
        self.assertEqual(block["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
        self.assertIn("reset-launch-failure", block["reset_command"])
        records = _read(self.runtime.clients_path)
        self.assertEqual(records[0]["launch_failure"]["run_id"], RUN_A)
        json.dumps(block)

    def test_probe_waits_for_a_fatal_written_after_spawn(self):
        path = self.write_log(RUN_A)

        def append():
            with path.open("ab") as stream:
                stream.write(FATAL.encode("utf-8"))

        timer = threading.Timer(0.3, append)
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(ClientLaunchError) as raised:
            self.launch(RUN_A, probe=2.0)
        self.assertEqual(
            raised.exception.evidence["code"], "CLIENT_STEAM_AUTH_EXHAUSTED"
        )

    def test_probe_returns_immediately_without_an_attributed_log(self):
        self.write_log(RUN_B, FATAL)
        started = time.monotonic()
        records, _ = self.launch(RUN_A, probe=5.0)
        self.assertEqual(records[0]["run_id"], RUN_A)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIsNone(self.runtime.client_launch_failure())

    def test_blocked_context_refuses_a_new_launch_without_spawning(self):
        self.write_log(RUN_A, FATAL)
        with self.assertRaises(ClientLaunchError):
            self.launch(RUN_A)
        bridge = self.fake_bridge()
        self.runtime.bridge = bridge
        with (
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
        ):
            with self.assertRaises(ClientLaunchError) as raised:
                self.runtime.start_clients(1, 7777, skip_steam_check=True)
        self.assertIn("client_steam_auth_exhausted", str(raised.exception))
        bridge.request.assert_not_called()

    def test_reset_allows_a_fresh_launch_and_keeps_the_stale_fatal_out(self):
        self.write_log(RUN_A, FATAL)
        with self.assertRaises(ClientLaunchError):
            self.launch(RUN_A)
        result = self.runtime.reset_client_launch_failure(reason="restarted Steam")
        self.assertTrue(result["cleared"])
        self.assertEqual(result["reason"], "restarted Steam")
        self.assertIsNone(self.runtime.client_launch_failure())
        self.assertFalse(_read(self.runtime.clients_path)[0].get("launch_failure"))
        # Same log file, new launch: the old FATAL lies before the new marker.
        records, _ = self.launch(RUN_B)
        self.assertEqual(records[0]["run_id"], RUN_B)
        self.assertIsNone(self.runtime.client_launch_failure())

    def test_reprobe_reports_the_recorded_section(self):
        self.write_log(RUN_A, FATAL)
        with self.assertRaises(ClientLaunchError):
            self.launch(RUN_A)
        with patch(
            "nanos_middleware.runtime.client_log_directory", return_value=self.logs
        ):
            block = self.runtime.client_launch_failure(reprobe=True)
        self.assertTrue(block["log_reprobe"]["available"])
        self.assertTrue(block["log_reprobe"]["still_present"])
        self.assertTrue(
            any(
                "Too many Steam auth tickets" in line
                for line in block["log_reprobe"]["excerpt"]
            )
        )

    def refusing_bridge(self):
        """A bridge that resolves the host executable but refuses the launch."""

        def request(action, payload=None):
            if action == "runtime_executable":
                return "C:\\Game\\NanosWorld.exe"
            if action == "launch":
                raise RuntimeError("launch refused")
            return True

        bridge = Mock()
        bridge.health_status.return_value = {"available": True}
        bridge.request.side_effect = request
        return bridge

    def test_ordinary_launch_failure_keeps_its_error_and_notes_the_log(self):
        self.runtime.bridge = self.refusing_bridge()
        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
            patch.object(
                self.runtime,
                "_checked_client_preflight",
                return_value={"allowed": True},
            ),
            patch.object(self.runtime, "stop_clients"),
        ):
            with self.assertRaises(RuntimeError) as raised:
                self.runtime.start_clients(
                    1, 7777, skip_steam_check=True, launch_failure_probe=0
                )
        self.assertEqual(str(raised.exception), "launch refused")
        self.assertTrue(
            any(
                "No client log could be attributed" in note
                for note in raised.exception.__notes__
            )
        )
        self.assertIsNone(self.runtime.client_launch_failure())

    def test_unattributed_log_adds_a_bounded_excerpt_note(self):
        self.write_log(RUN_A, "FATAL Something else broke\n")
        self.runtime.bridge = self.refusing_bridge()

        original_token_hex = secrets.token_hex

        def token_hex(size=32):
            return RUN_A if size == 12 else original_token_hex(size)

        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch("nanos_middleware.runtime.secrets.token_hex", side_effect=token_hex),
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
            patch.object(
                self.runtime,
                "_checked_client_preflight",
                return_value={"allowed": True},
            ),
            patch.object(self.runtime, "stop_clients"),
        ):
            with self.assertRaises(RuntimeError) as raised:
                self.runtime.start_clients(
                    1, 7777, skip_steam_check=True, launch_failure_probe=0
                )
        self.assertEqual(str(raised.exception), "launch refused")
        self.assertTrue(
            any("Something else broke" in note for note in raised.exception.__notes__)
        )
        self.assertIsNone(self.runtime.client_launch_failure())

    def test_host_wide_exhaustion_is_reported_without_a_launch_block(self):
        (self.logs / "NanosWorldCore.log").write_bytes(FATAL.encode("utf-8"))
        self.runtime.bridge = self.refusing_bridge()

        original_token_hex = secrets.token_hex

        def token_hex(size=32):
            return RUN_A if size == 12 else original_token_hex(size)

        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch("nanos_middleware.runtime.secrets.token_hex", side_effect=token_hex),
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
            patch.object(
                self.runtime,
                "_checked_client_preflight",
                return_value={"allowed": True},
            ),
            patch.object(self.runtime, "stop_clients") as stop,
        ):
            with self.assertRaises(RuntimeError) as raised:
                self.runtime.start_clients(
                    1, 7777, skip_steam_check=True, launch_failure_probe=0
                )
        error = raised.exception
        self.assertEqual(str(error), "launch refused")
        notes = "\n".join(error.__notes__)
        self.assertIn("CLIENT_STEAM_AUTH_EXHAUSTED_UNATTRIBUTED", notes)
        self.assertIn("Too many Steam auth tickets", notes)
        self.assertEqual(
            error.launch_evidence["scope"], launch.SCOPE_HOST_WIDE_UNATTRIBUTED
        )
        self.assertEqual(
            error.host_wide_launch_failure["code"], "CLIENT_STEAM_AUTH_EXHAUSTED"
        )
        json.dumps(error.launch_evidence)
        stop.assert_called_once()
        self.assertIsNone(self.runtime.client_launch_failure())
        self.assertFalse(self.runtime.client_launch_failure(reprobe=True))
        records = _read(self.runtime.clients_path)
        self.assertNotIn("launch_failure", records[0])

    def test_stale_peer_exhaustion_is_reported_as_excluded(self):
        (self.logs / "NanosWorldCore.log").write_bytes(
            (FATAL + header(RUN_A)).encode("utf-8")
        )
        self.runtime.bridge = self.refusing_bridge()

        original_token_hex = secrets.token_hex

        def token_hex(size=32):
            return RUN_A if size == 12 else original_token_hex(size)

        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch("nanos_middleware.runtime.secrets.token_hex", side_effect=token_hex),
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
            patch.object(
                self.runtime,
                "_checked_client_preflight",
                return_value={"allowed": True},
            ),
            patch.object(self.runtime, "stop_clients"),
        ):
            with self.assertRaises(RuntimeError) as raised:
                self.runtime.start_clients(
                    1, 7777, skip_steam_check=True, launch_failure_probe=0
                )
        error = raised.exception
        self.assertIn("excluded as stale or peer", "\n".join(error.__notes__))
        self.assertEqual(
            error.stale_or_peer_launch_evidence["status"],
            "outside_current_section",
        )
        self.assertIsNone(self.runtime.client_launch_failure())

    def test_preflight_refusal_keeps_its_own_error_contract(self):
        self.write_log(RUN_A, FATAL)
        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
            patch.object(
                self.runtime,
                "preflight_clients",
                return_value={
                    "allowed": False,
                    "status": "mismatch",
                    "server": {},
                    "client": {},
                },
            ),
            patch.object(self.runtime, "stop_clients") as stop,
        ):
            with self.assertRaises(ClientPreflightError) as raised:
                self.runtime.start_clients(1, 7777, skip_steam_check=True)
        self.assertIn("CLIENT_VERSION_MISMATCH", str(raised.exception))
        stop.assert_not_called()
        self.assertIsNone(self.runtime.client_launch_failure())

    def test_readiness_wait_surfaces_the_classified_failure(self):
        record = {
            "kind": "client",
            "run_id": RUN_A,
            "spawn_time": time.time(),
            "pid": 4242,
            "context": str(self.runtime.context.state_dir),
            "root": str(self.runtime.context.root),
            "ownership_uncertain": True,
        }
        _write(self.runtime.clients_path, [record])
        self.write_log(RUN_A, FATAL)
        with (
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
            patch.object(
                self.runtime,
                "signals",
                return_value={"process_status": "alive", "client_errors": []},
            ),
            patch.object(
                self.runtime,
                "probe_client_readiness",
                return_value={"command_ready": False},
            ),
        ):
            with self.assertRaises(ClientLaunchError) as raised:
                self.runtime.wait("client_command_ready", timeout=0)
        self.assertEqual(
            raised.exception.evidence["code"], "CLIENT_STEAM_AUTH_EXHAUSTED"
        )

    def test_readiness_health_failure_surfaces_the_classified_failure(self):
        record = {
            "kind": "client",
            "run_id": RUN_A,
            "spawn_time": time.time(),
            "pid": 4242,
            "context": str(self.runtime.context.state_dir),
            "root": str(self.runtime.context.root),
            "ownership_uncertain": True,
        }
        _write(self.runtime.clients_path, [record])
        self.write_log(RUN_A, FATAL)
        with (
            patch(
                "nanos_middleware.runtime.client_log_directory",
                return_value=self.logs,
            ),
            patch.object(
                self.runtime,
                "signals",
                return_value={"process_status": "dead", "client_errors": []},
            ),
        ):
            with self.assertRaises(ClientLaunchError) as raised:
                self.runtime.wait("client_command_ready", timeout=0)
        self.assertIn("client_steam_auth_exhausted", str(raised.exception))

    def test_client_health_reports_the_recorded_launch_failure(self):
        record = {
            "kind": "client",
            "run_id": RUN_A,
            "spawn_time": time.time(),
            "pid": 4242,
            "launch_failure": {
                "code": "CLIENT_STEAM_AUTH_EXHAUSTED",
                "reason": "client_steam_auth_exhausted",
                "detail": "auth tickets pending",
            },
        }
        with (
            patch.object(self.runtime, "owned_clients", return_value=[record]),
            patch.object(self.runtime, "process_status", return_value="alive"),
        ):
            failures = self.runtime.client_health()
        self.assertEqual(failures[0]["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
        self.assertEqual(failures[0]["pid"], 4242)
        self.assertEqual(failures[0]["process_status"], "alive")

    def test_launch_failure_probe_validation(self):
        for bad in (-1, True, float("nan"), 61, "1"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.runtime.start_clients(
                        1, 7777, skip_steam_check=True, launch_failure_probe=bad
                    )
