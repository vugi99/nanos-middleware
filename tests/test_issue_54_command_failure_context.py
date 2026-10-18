"""Issue 54: command failures expose their bounded context as structured fields."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nanos_middleware import Runtime, RuntimeContext
from nanos_middleware import RuntimeError as MiddlewareRuntimeError


class CommandContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="nm54-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = Runtime(RuntimeContext(self.root, self.root / "state"))
        self.log = self.root / "server.log"
        self.log.write_bytes(b"SUCCESS  Server started!\n")
        self.record = {"run_id": "run-a", "log": str(self.log), "offline": True}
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

    def test_rejection_exposes_matched_line_and_attributes(self):
        cursor = self.runtime.checkpoint()
        self.append("S_ERR [collider] Usage: collider testfile <path>\n")
        with self.assertRaises(MiddlewareRuntimeError) as raised:
            self.runtime.wait("pattern", pattern="Summary:", cursor=cursor, timeout=30)
        error = raised.exception
        self.assertEqual(error.code, "CONSOLE_COMMAND_REJECTED")
        self.assertEqual(error.run_id, "run-a")
        self.assertEqual(error.log_path, str(self.log))
        self.assertEqual(error.checkpoint, cursor)
        self.assertFalse(error.truncated_before)
        self.assertIn("Usage: collider testfile", error.matched_line)
        self.assertEqual(error.command_context["matched_line"], error.matched_line)
        # The legacy JSON suffix remains available for existing callers.
        suffix = str(error).split("; command context: ", 1)[1]
        self.assertEqual(json.loads(suffix)["matched_line"], error.matched_line)

    def test_timeout_exposes_the_complete_bounded_context(self):
        cursor = self.runtime.checkpoint()
        self.append("line before the large tail\n")
        self.append("x" * 100000 + "\nlast-current-command-line\n")
        with self.assertRaises(TimeoutError) as raised:
            self.runtime.wait(
                "pattern",
                pattern="current-command-line-expected",
                cursor=cursor,
                timeout=0,
                request_id="request-7",
                command="middleware_command abc",
                transport="diagnostic_console",
            )
        error = raised.exception
        self.assertEqual(error.code, "COMMAND_TIMEOUT")
        self.assertEqual(error.run_id, "run-a")
        self.assertEqual(error.log_path, str(self.log))
        self.assertEqual(error.checkpoint, cursor)
        self.assertEqual(error.request_id, "request-7")
        self.assertEqual(error.command, "middleware_command abc")
        self.assertEqual(error.transport, "diagnostic_console")
        self.assertTrue(error.truncated_before)
        self.assertTrue(error.output.endswith("last-current-command-line\n"))
        self.assertTrue(error.closest_lines)
        self.assertEqual(error.diagnosis, "marker_missing")
        self.assertEqual(error.pattern, "current-command-line-expected")
        self.assertEqual(
            error.command_context["output"],
            error.output,
        )

    def test_source_echo_only_timeout_is_distinguished(self):
        cursor = self.runtime.checkpoint()
        self.append(
            "2026-10-17 00:44:04 SCRIPT [middleware] Executing: "
            'Console.Log("SUBMITTED_ONLY")\n'
        )
        with self.assertRaises(TimeoutError) as raised:
            self.runtime.wait(
                "pattern",
                pattern="SUBMITTED_ONLY",
                cursor=cursor,
                timeout=0,
            )
        error = raised.exception
        self.assertEqual(error.diagnosis, "source_echo_only")
        self.assertEqual(error.echo_match_lines, 1)
        self.assertGreaterEqual(error.excluded_echo_lines, 1)


if __name__ == "__main__":
    unittest.main()
