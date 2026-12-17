"""Administrative eviction preserves evidence and fails closed for live owners."""

import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nanos_middleware import Runtime, RuntimeContext, RuntimeError
from nanos_middleware.runtime import _write


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = Runtime(RuntimeContext(self.root, self.root / ".runtime"))
        self.record = {
            "context": str(self.runtime.context.state_dir),
            "root": str(self.root),
            "identity": "recorded",
            "pid": 123,
            "owner": {"pid_namespace": "inaccessible"},
        }
        _write(self.runtime.state_path, self.record)
        (self.root / "dirty-source").write_text("keep")
        (self.runtime.context.state_dir / "output.log").write_text("diagnostic")

    def test_dead_state_archived_and_logs_source_preserved(self):
        with patch.object(self.runtime, "process_status", return_value="dead"):
            result = self.runtime.clean_stale_state()
        archive = Path(result["archive"])
        self.assertEqual(
            json.loads((archive / "runtime_server.json").read_text()), self.record
        )
        self.assertFalse(self.runtime.state_path.exists())
        self.assertEqual((self.root / "dirty-source").read_text(), "keep")
        self.assertEqual(
            (self.runtime.context.state_dir / "output.log").read_text(), "diagnostic"
        )
        self.assertEqual(
            self.runtime.clean_stale_state(), {"archive": None, "evicted": []}
        )

    def test_verified_stop_retires_active_record_before_namespace_changes(self):
        with patch.object(self.runtime, "_stop_server", return_value=True):
            self.runtime.stop_server()
        self.assertIsNone(self.runtime.owned_server())
        archived = list(
            self.runtime.context.state_dir.glob("stopped/*/runtime_server.json")
        )
        self.assertEqual(len(archived), 1)
        self.assertEqual(json.loads(archived[0].read_text()), self.record)

    def test_verified_stop_retires_record_after_helper_telemetry_update(self):
        def stop_with_telemetry(record=None, *, kill=False):
            updated = dict(self.record, process_exit_code=0)
            self.runtime.state_path.write_text(json.dumps(updated), encoding="utf-8")
            return True

        with patch.object(
            self.runtime, "_stop_server", side_effect=stop_with_telemetry
        ):
            self.runtime.stop_server()
        self.assertIsNone(self.runtime.owned_server())
        last = json.loads(
            (self.runtime.context.state_dir / "runtime_last_server.json").read_text()
        )
        self.assertEqual(last["process_exit_code"], 0)
        self.assertEqual(last.get("pid"), self.record.get("pid"))

    def test_verified_stop_does_not_retire_different_run_id(self):
        def stop_and_replace(record=None, *, kill=False):
            other = dict(self.record, run_id="newer-run-id")
            self.runtime.state_path.write_text(json.dumps(other), encoding="utf-8")
            return True

        with patch.object(self.runtime, "_stop_server", side_effect=stop_and_replace):
            self.runtime.stop_server()
        self.assertIsNotNone(self.runtime.owned_server())
        self.assertEqual(self.runtime.owned_server()["run_id"], "newer-run-id")

    def test_failed_stop_preserves_active_record(self):
        with patch.object(
            self.runtime, "_stop_server", side_effect=RuntimeError("uncertain")
        ):
            with self.assertRaises(RuntimeError):
                self.runtime.stop_server()
        self.assertTrue(self.runtime.state_path.exists())

    def test_inaccessible_requires_acknowledgement_and_reason(self):
        with patch.object(self.runtime, "process_status", return_value="unknown"):
            with self.assertRaises(RuntimeError):
                self.runtime.clean_stale_state()
            with self.assertRaises(ValueError):
                self.runtime.clean_stale_state(force=True)
            result = self.runtime.clean_stale_state(
                force=True, reason="Container removed; host checked"
            )
        self.assertTrue(Path(result["archive"]).is_dir())

    def test_live_owner_refused_even_with_force(self):
        with patch.object(self.runtime, "process_status", return_value="alive"):
            with self.assertRaises(RuntimeError):
                self.runtime.clean_stale_state(force=True, reason="checked")
        self.assertTrue(self.runtime.state_path.exists())

    def test_current_context_uncertainty_cannot_be_forced(self):
        with (
            patch.object(self.runtime, "process_status", return_value="unknown"),
            patch("nanos_middleware.runtime.context_matches", return_value=True),
        ):
            with self.assertRaises(RuntimeError):
                self.runtime.clean_stale_state(force=True, reason="checked")
        self.assertTrue(self.runtime.state_path.exists())

    def test_cleanup_lock_refuses_concurrent_launch_or_eviction(self):
        other = Runtime(self.runtime.context)

        def status(record):
            with self.assertRaisesRegex(RuntimeError, "in progress"):
                other.clean_stale_state(force=True, reason="checked")
            with self.assertRaisesRegex(RuntimeError, "in progress"):
                other.start_server()
            return "dead"

        with patch.object(self.runtime, "process_status", side_effect=status):
            self.runtime.clean_stale_state()

    def test_foreign_record_refused(self):
        self.record["root"] = "another-root"
        _write(self.runtime.state_path, self.record)
        with self.assertRaises(RuntimeError):
            self.runtime.clean_stale_state(force=True, reason="checked")

    @unittest.skipIf(os.name == "nt", "Unix socket fixture")
    def test_orphaned_socket_removed_but_live_socket_refused(self):
        channel = self.root / "console.sock"
        self.record["channel"] = str(channel)
        _write(self.runtime.state_path, self.record)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(channel))
            listener.listen()
            with patch.object(self.runtime, "process_status", return_value="dead"):
                with self.assertRaises(RuntimeError):
                    self.runtime.clean_stale_state()
        with patch.object(self.runtime, "process_status", return_value="dead"):
            self.runtime.clean_stale_state()
        self.assertFalse(channel.exists())
