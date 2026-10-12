"""Managed native clients must not appear healthy when monitor data is absent."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nanos_middleware import Runtime, RuntimeContext


class ClientHealthTests(unittest.TestCase):
    def test_native_monitor_uses_explicit_root_and_keeps_liveness_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = Runtime(RuntimeContext(root=root, state_dir=root / ".runtime"))
            record = {"pid": 42, "platform": "windows", "spawn_time": 123}
            with (
                patch.object(runtime, "owned_clients", return_value=[record]),
                patch.object(runtime, "process_status", return_value="alive"),
                patch.object(runtime, "_record", return_value={}),
                patch("nanos_middleware.client_health.time.time", return_value=101),
            ):
                missing = runtime.client_health()[0]
                self.assertEqual(missing["code"], "CLIENT_HEALTH_UNAVAILABLE")
                self.assertEqual(missing["process_status"], "alive")
                path = root / ".logs/client_health_42.json"
                path.parent.mkdir()
                path.write_text(json.dumps({**record, "checked_at": 100}))
                self.assertEqual(runtime.client_health(), [])
                path.write_text(json.dumps({**record, "checked_at": 95}))
                stale = runtime.client_health()[0]
                self.assertEqual(stale["code"], "CLIENT_HEALTH_UNAVAILABLE")
                self.assertEqual(stale["snapshot_age_seconds"], 6)
