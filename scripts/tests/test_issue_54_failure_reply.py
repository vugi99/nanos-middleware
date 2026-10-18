"""Issue 54: CLI failure summaries and complete saved replies."""

import importlib
import io
import json
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import support  # noqa: F401  (adds scripts/ to sys.path before imports)
import client
import read_logs
import runner
import server
import signals
import webui
from support import SandboxTestCase
from nanos_middleware import Runtime

standalone = importlib.import_module("standalone")

INSTALLED_ATTRIBUTES = (
    (client, "start_client"),
    (client, "stop_clients"),
    (client, "client_status"),
    (client, "load_clients_state"),
    (client, "client_launch_status"),
    (client, "reset_launch_failure"),
    (client, "client_output"),
    (server, "find_running_server_pids"),
    (server, "start_server"),
    (server, "stop_server"),
    (server, "execute_command"),
    (server, "server_status"),
    (signals, "collect_signals"),
    (signals, "wait_for"),
    (signals, "is_server_running"),
    (signals, "get_session_log_path"),
    (webui, "current_log"),
    (read_logs, "get_server_log_path"),
)


@contextmanager
def installed_standalone(runtime):
    saved = [
        (target, name, getattr(target, name)) for target, name in INSTALLED_ATTRIBUTES
    ]
    try:
        with patch.object(standalone, "Runtime", return_value=runtime):
            standalone.install()
            yield
    finally:
        for target, name, value in saved:
            setattr(target, name, value)


def failure(command_context=None, message="Timed out waiting for pattern"):
    error = TimeoutError(message)
    if command_context is not None:
        Runtime._set_command_context(error, command_context)
    return error


def reply_context(output="first line\nclosest USER_MARKER side=Server\n"):
    return {
        "code": "COMMAND_TIMEOUT",
        "checkpoint": {"run_id": "run-a", "inode": 12, "offset": 345},
        "run_id": "run-a",
        "log_path": "/tmp/server.log",
        "request_id": "request-7",
        "command": "middleware_command abc",
        "transport": "diagnostic_console",
        "pattern": "USER_MARKER side=Client",
        "wait_semantics": "case-insensitive literal substring, not a regular expression",
        "hint": "check field names",
        "closest_lines": ["closest USER_MARKER side=Server"],
        "output": output,
        "truncated_before": True,
        "diagnosis": "marker_missing",
        "echo_match_lines": 0,
        "excluded_echo_lines": 2,
    }


class CommandFailureReplyTests(SandboxTestCase):
    def install(self, error):
        fake = Mock()
        fake.execute.side_effect = error
        self.enterContext(installed_standalone(fake))
        return fake

    def run_exec(self, argv):
        with patch.object(standalone.sys, "argv", ["runner.py", *argv]):
            with redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(SystemExit) as raised:
                    runner.main()
        return raised.exception.code, output.getvalue()

    def test_human_summary_is_bounded_and_names_the_evidence(self):
        output_path = Path(self._sandbox_dir) / "failure.json"
        self.install(failure(reply_context()))
        code, output = self.run_exec(
            [
                "exec",
                "middleware_command abc",
                "--wait-for",
                "USER_MARKER side=Client",
                "--timeout",
                "1",
                "--out",
                str(output_path),
            ]
        )
        self.assertEqual(code, 1)
        self.assertIn("Error: COMMAND_TIMEOUT", output)
        self.assertIn("pattern: 'USER_MARKER side=Client'", output)
        self.assertIn("transport: diagnostic_console", output)
        self.assertIn("run_id: run-a", output)
        self.assertIn("request_id: request-7", output)
        self.assertIn("log: /tmp/server.log", output)
        self.assertIn("checkpoint: run_id=run-a offset=345", output)
        self.assertIn("truncated_before: True", output)
        self.assertIn("closest lines", output)
        self.assertIn("output tail (bounded)", output)
        self.assertIn(f"complete failure reply: {output_path}", output)
        # The complete context is saved, not embedded in the human message.
        self.assertNotIn('"command_context"', output)
        self.assertNotIn("; command context: {", output)

        saved = json.loads(output_path.read_text(encoding="utf-8"))
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["error"]["code"], "COMMAND_TIMEOUT")
        self.assertEqual(saved["error"]["output"], reply_context()["output"])
        self.assertEqual(saved["error"]["checkpoint"]["offset"], 345)
        self.assertEqual(saved["error"]["request_id"], "request-7")
        self.assertEqual(
            saved["error"]["command_context"]["closest_lines"],
            ["closest USER_MARKER side=Server"],
        )
        self.assertEqual(saved["saved_to"], str(output_path))

    def test_json_mode_prints_the_complete_reply_only(self):
        self.install(failure(reply_context()))
        code, output = self.run_exec(
            [
                "exec",
                "middleware_command abc",
                "--wait-for",
                "USER_MARKER side=Client",
                "--timeout",
                "1",
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        saved = json.loads(output)
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["kind"], "command_failure")
        self.assertEqual(saved["error"]["output"], reply_context()["output"])
        self.assertEqual(saved["error"]["log_path"], "/tmp/server.log")
        self.assertEqual(saved["error"]["truncated_before"], True)

    def test_failure_without_context_keeps_the_plain_error_line(self):
        self.install(failure(None, "plain failure"))
        code, output = self.run_exec(["exec", "players"])
        self.assertEqual(code, 1)
        self.assertIn("Error: TimeoutError: plain failure", output)

    def test_completed_command_without_marker_is_called_out(self):
        context = reply_context()
        context.update(
            completion_observed=True,
            completion_status="completed",
            command_completed_without_marker=True,
            diagnosis="command_completed_without_marker",
        )
        self.install(failure(context))
        code, output = self.run_exec(["exec", "middleware_command abc"])
        self.assertEqual(code, 1)
        self.assertIn(
            "command completed: yes; the requested semantic marker was not emitted",
            output,
        )


if __name__ == "__main__":
    unittest.main()
