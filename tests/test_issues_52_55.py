"""Command-era evidence, version neighborhoods and independent readiness signals."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from nanos_middleware import Runtime, RuntimeContext, RuntimeError
from nanos_middleware.commands import console_rejection
from nanos_middleware.versions import compare, installation
from nanos_middleware.windows_bridge import WindowsBridge


class IssueRegressions(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = Runtime(RuntimeContext(self.root, self.root / "state"))
        self.log = self.root / "server.log"
        self.log.write_bytes(b"SUCCESS  Server started!\nSummary: old\nfalse\n")
        self.record = dict(run_id="current-run", log=str(self.log), offline=True)
        for name, value in (
            ("_record", self.record),
            ("_owned", True),
            ("process_status", "alive"),
            ("owned_clients", []),
        ):
            mocked = patch.object(self.runtime, name, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def append(self, text):
        with self.log.open("ab") as stream:
            stream.write(text.encode("utf-8"))

    def test_server_neighborhoods_and_ambiguity(self):
        exe = self.root / "server"
        for anchor in (b"Failed to erase Entity #", b"Re-Spawning Entity ID #"):
            exe.write_bytes(b"UE 5.7.4\x001.160.0\x00" + anchor)
            self.assertEqual(installation(exe, "server")["version"], "1.160.0")
        exe.write_bytes(
            b"\x001.160.0\x00Re-Spawning Entity ID #\x001.158.2\x00Failed to erase Entity #"
        )
        self.assertEqual(installation(exe, "server")["status"], "unknown")
        known = dict(status="known", version="1.160.0")
        unknown = dict(status="unknown", version=None)
        result = compare(unknown, known)
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["allowed"])
        self.assertIn("version_policy=allow_unknown", result["detail"])
        self.assertEqual(
            compare(dict(known, version="1.158.2"), known)["status"], "mismatch"
        )

    def test_wait_cannot_reuse_previous_summary_or_submitted_source(self):
        for marker in ("Summary:", "false"):
            cursor = self.runtime.checkpoint()
            self.append("CONSOLE: 'print(\"" + marker + "\")'\n")
            with self.assertRaises(TimeoutError):
                self.runtime.wait("pattern", pattern=marker, cursor=cursor, timeout=0)
            self.append("SCRIPT " + marker + "\n")
            receipt = self.runtime.wait(
                "pattern", pattern=marker, cursor=cursor, timeout=0
            )
            self.assertEqual(receipt["matched_line"], "SCRIPT " + marker)
            self.assertEqual(receipt["checkpoint"], cursor)
            self.assertEqual(receipt["run_id"], "current-run")
            next_cursor = self.runtime.checkpoint()
            with self.assertRaises(TimeoutError):
                self.runtime.wait(
                    "pattern", pattern=marker, cursor=next_cursor, timeout=0
                )

    def test_execute_uses_helper_dispatch_checkpoint_instead_of_earlier_caller_offset(
        self,
    ):
        from unittest.mock import MagicMock

        actual = self.runtime.checkpoint()
        self.record.update(
            transport="tcp", channel=["127.0.0.1", 12345], token="private"
        )
        channel = MagicMock()
        channel.__enter__.return_value = channel
        channel.recv.return_value = (
            json.dumps({"ok": True, "cursor": actual}) + "\n"
        ).encode()
        with (
            patch.object(
                self.runtime, "checkpoint", return_value=dict(actual, offset=0)
            ),
            patch("nanos_middleware.runtime.socket.socket", return_value=channel),
        ):
            cursor = self.runtime.execute("native command")
        self.assertEqual(cursor, actual)
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern="false", cursor=cursor, timeout=0)
        self.append("SCRIPT false\n")
        receipt = self.runtime.wait(
            "pattern", pattern="false", cursor=cursor, timeout=0
        )
        self.assertEqual(receipt["matched_line"], "SCRIPT false")

    def test_runtime_marker_after_dispatch_satisfies_wait(self):
        cursor = self.runtime.checkpoint()
        writer = threading.Timer(0.02, self.append, args=("SCRIPT marker-fresh\n",))
        writer.start()
        try:
            receipt = self.runtime.wait(
                "pattern", pattern="marker-fresh", cursor=cursor, timeout=2
            )
            self.assertEqual(receipt["matched_line"], "SCRIPT marker-fresh")
        finally:
            writer.join()

    def test_rejection_is_prompt_and_timeout_preserves_bounded_command_tail(self):
        cursor = self.runtime.checkpoint()
        self.append("S_ERR [collider] Usage: collider testfile <path>\n")
        started = time.monotonic()
        with self.assertRaisesRegex(
            RuntimeError, "CONSOLE_COMMAND_REJECTED"
        ) as rejected:
            self.runtime.wait("pattern", pattern="Summary:", cursor=cursor, timeout=30)
        self.assertLess(time.monotonic() - started, 1)
        self.assertIn(
            "Usage: collider testfile", rejected.exception.command_context["output"]
        )
        cursor = self.runtime.checkpoint()
        self.append("x" * 100000 + "\nlast-current-command-line\n")
        with self.assertRaises(TimeoutError) as timed_out:
            self.runtime.wait("pattern", pattern="never", cursor=cursor, timeout=0)
        context = timed_out.exception.command_context
        self.assertEqual(context["log_path"], str(self.log))
        self.assertEqual(context["run_id"], "current-run")
        self.assertEqual(context["checkpoint"], cursor)
        self.assertLessEqual(len(context["output"].encode()), 65536)
        self.assertTrue(context["truncated_before"])
        self.assertTrue(context["output"].endswith("last-current-command-line\n"))
        self.assertNotIn("Summary: old", context["output"])
        self.assertIsNone(console_rejection("CONSOLE: 'lua_run print(\"Usage: hi\")'"))

    def test_long_log_paging_reconstructs_all_bytes(self):
        cursor = self.runtime.checkpoint()
        expected = "".join(f"line {i:05d}\n" for i in range(10000))
        self.append(expected)
        chunks = []
        while True:
            page = self.runtime.read_log_page(cursor, max_bytes=4096)
            self.assertGreater(page["cursor"]["offset"], cursor["offset"])
            chunks.append(page["output"])
            cursor = page["cursor"]
            if not page["has_more"]:
                break
        self.assertEqual("".join(chunks), expected)
        tail = self.runtime.read_log_page(max_bytes=4096)
        self.assertTrue(tail["truncated_before"])
        self.assertFalse(tail["has_more"])
        self.assertEqual(tail["output"], expected[-4096:])

    def test_live_client_with_unavailable_monitor_retains_liveness_and_heartbeat(self):
        directory = self.root / "bridge"
        directory.mkdir()
        bridge = WindowsBridge(directory)
        entry = dict(pid=42, platform="windows", spawn_time=123)
        for age in (1, 9):
            (directory / "host.json").write_text(
                json.dumps(dict(token="private", heartbeat=100 - age))
            )
            with (
                patch.object(self.runtime, "owned_clients", return_value=[entry]),
                patch.object(
                    self.runtime,
                    "_client_runtime",
                    return_value=type("Host", (), {"bridge": bridge})(),
                ),
                patch.object(
                    bridge,
                    "request",
                    side_effect=RuntimeError("health publication permission denied"),
                ),
                patch("nanos_middleware.windows_bridge.time.time", return_value=100),
            ):
                health = self.runtime.client_health()[0]
            self.assertEqual(health["code"], "CLIENT_HEALTH_UNAVAILABLE")
            self.assertEqual(health["process_status"], "alive")
            self.assertEqual(health["host"]["heartbeat_age_seconds"], age)
            self.assertEqual(health["host"]["available"], age == 1)
        with (
            patch.object(self.runtime, "owned_clients", return_value=[entry]),
            patch.object(self.runtime, "process_status", return_value="dead"),
        ):
            self.assertEqual(self.runtime.client_health()[0]["code"], "CLIENT_EXITED")

    def test_monitor_start_failure_preserves_only_a_verified_live_launch(self):
        from unittest.mock import Mock

        bridge = Mock()
        bridge.health_status.return_value = {
            "available": True,
            "heartbeat_age_seconds": 1,
        }

        def request(action, payload=None):
            if action == "runtime_executable":
                return "C:\\Game\\NanosWorld.exe"
            if action == "launch":
                return {"pid": 42}
            if action == "runtime_monitor":
                raise RuntimeError("monitor publication denied")
            raise AssertionError(action)

        bridge.request.side_effect = request
        self.runtime.bridge = bridge

        def verify(record, recover=False):
            record.update(verified_tree=True, tree_uncertain=False)

        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch.object(
                self.runtime,
                "_checked_client_preflight",
                return_value={"allowed": True},
            ),
            patch.object(self.runtime, "_windows_identity", return_value=None),
            patch.object(self.runtime, "_refresh_client_tree", side_effect=verify),
        ):
            launched = self.runtime.start_clients(1, 7777, skip_steam_check=True)
        self.assertEqual(launched[0]["pid"], 42)
        self.assertEqual(launched[0]["health_monitor"]["health_status"], "unavailable")
        self.assertEqual(
            launched[0]["health_monitor"]["host"]["heartbeat_age_seconds"], 1
        )
        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch.object(
                self.runtime,
                "_checked_client_preflight",
                return_value={"allowed": True},
            ),
            patch.object(self.runtime, "_windows_identity", return_value=None),
            patch.object(self.runtime, "_refresh_client_tree", side_effect=verify),
            patch.object(self.runtime, "process_status", return_value="dead"),
            patch.object(self.runtime, "stop_clients"),
        ):
            with self.assertRaisesRegex(RuntimeError, "monitor publication denied"):
                self.runtime.start_clients(1, 7777, skip_steam_check=True)

    def test_light_client_requires_actual_successful_correlated_reply(self):
        def reply(command, **kwargs):
            marker = command.split('return "', 1)[1].rstrip('"')
            return dict(
                cursor=self.runtime.checkpoint(),
                report=dict(
                    ok=True,
                    id="request-id",
                    clients=[dict(player=7, ok=True, output=marker)],
                ),
            )

        with patch.object(self.runtime, "execute_report", side_effect=reply):
            result = self.runtime.wait("client_command_ready", timeout=0)
        self.assertEqual(result["clients_ready"], 0)
        receipt = result["client_command_readiness"]
        self.assertTrue(receipt["command_ready"])
        self.assertEqual(receipt["ready_player_ids"], [7])
        self.assertEqual(receipt["process_attribution"], "unavailable")
        for report in (
            dict(ok=False),
            dict(ok=True, clients=[]),
            dict(ok=True, clients=[dict(player=7, ok=False, output="wrong")]),
        ):
            with patch.object(
                self.runtime, "execute_report", return_value=dict(report=report)
            ):
                with self.assertRaises(TimeoutError):
                    self.runtime.wait("client_command_ready", timeout=0)
