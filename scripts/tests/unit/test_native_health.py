"""Fresh native monitor data and process liveness are independent facts."""

import json
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import signals
from support import SandboxTestCase
from native_health import read_health


class NativeHealthTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.entry = {"pid": 42, "spawn_time": 123.0}
        self.path = Path(".logs/client_health_42.json")
        self.path.parent.mkdir(exist_ok=True)

    def publish(self, **changes):
        self.path.write_text(json.dumps({**self.entry, "checked_at": 100, **changes}))

    def test_fresh_and_fresh_monitor_failures(self):
        for code in ("", "CLIENT_EXITED", "CLIENT_HUNG", "CLIENT_CRASHED"):
            with self.subTest(code=code):
                self.publish(code=code)
                result = read_health(self.entry, now=101)
                self.assertEqual(result["code"], code)
                self.assertNotIn("health_status", result)

    def test_missing_malformed_wrong_spawn_and_stale(self):
        cases = [
            (None, "missing"),
            ("not json", "malformed"),
            ("[]", "malformed"),
            (json.dumps({**self.entry, "checked_at": "bad"}), "malformed"),
            (json.dumps({**self.entry, "checked_at": True}), "malformed"),
            (json.dumps({**self.entry, "checked_at": float("nan")}), "malformed"),
            (json.dumps({**self.entry, "spawn_time": 122, "checked_at": 100}), "wrong_spawn"),
            (json.dumps({**self.entry, "pid": 43, "checked_at": 100}), "wrong_spawn"),
            (json.dumps({**self.entry, "checked_at": 95, "code": "CLIENT_CRASHED", "publication_error": "UNC denied"}), "stale"),
        ]
        for content, reason in cases:
            with self.subTest(reason=reason, content=content):
                if content is not None:
                    self.path.write_text(content)
                result = read_health(self.entry, now=101)
                self.assertEqual(result["code"], "CLIENT_HEALTH_UNAVAILABLE")
                self.assertEqual(result["reason"], reason)
                if reason == "stale":
                    self.assertEqual(result["snapshot_age_seconds"], 6)
                    self.assertEqual(result["publication_error"], "UNC denied")

    def test_process_inspection_distinguishes_alive_dead_and_unknown(self):
        self.publish(checked_at=95)
        for running, status, extra in (([42], "alive", None), ([], "dead", "CLIENT_EXITED"), (None, "unknown", "CLIENT_HOST_UNAVAILABLE")):
            with (
                self.subTest(status=status),
                patch("client.load_clients_state", return_value=[self.entry]),
                patch("client.find_running_client_pids", return_value=running),
                patch("nanos_middleware.client_health.time.time", return_value=101),
            ):
                failures = signals.client_failures({})
                self.assertEqual(failures[0]["code"], "CLIENT_HEALTH_UNAVAILABLE")
                self.assertEqual(failures[0]["process_status"], status)
                self.assertEqual([item["code"] for item in failures[1:]], [extra] if extra else [])

    def test_windows_host_health_keeps_availability_separate_from_identity(self):
        import windows_host

        executable = str(Path.cwd() / "client" / "NanosWorld.exe")
        entry = {**self.entry, "identity": "creation-token"}
        snapshot = {42: {"identity": "creation-token", "executable": executable}}
        self.publish(checked_at=95)
        with (
            patch("nanos_middleware.runtime._windows_snapshot", return_value=snapshot),
            patch("nanos_middleware.client_health.time.time", return_value=101),
        ):
            result = windows_host.dispatch("runtime_health", {"entry": entry}, executable)
            self.assertEqual(result["code"], "CLIENT_HEALTH_UNAVAILABLE")
            self.assertEqual(result["process_status"], "alive")
            self.publish()
            result = windows_host.dispatch("runtime_health", {"entry": entry}, executable)
            self.assertFalse(result.get("code"))
            self.assertEqual(result["process_status"], "alive")
        with patch("nanos_middleware.runtime._windows_snapshot", return_value={}):
            result = windows_host.dispatch("runtime_health", {"entry": entry}, executable)
            self.assertEqual(result["code"], "CLIENT_EXITED")
