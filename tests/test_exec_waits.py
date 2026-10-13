"""Command waits distinguish expected fixture errors and terminal outcomes."""

import contextlib
import importlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from nanos_middleware.runtime import Runtime, RuntimeError

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
runner = importlib.import_module("runner")
standalone = importlib.import_module("standalone")
server = importlib.import_module("server")


class ExecWaitTests(unittest.TestCase):
    def setUp(self):
        self.runtime = object.__new__(Runtime)
        self.cursor = {"offset": 1}
        self.output = "S_ERR [collider] Syntax Error: unexpected symbol near )\n"
        self.logs = patch.object(
            Runtime, "logs", side_effect=lambda *a, **k: self.output
        )
        self.logs.start()
        self.addCleanup(self.logs.stop)
        snapshot = {"process_status": "alive", "server_memory_failure": None}
        self.signals = patch.object(Runtime, "signals", return_value=snapshot)
        self.signals.start()
        self.addCleanup(self.signals.stop)

    def test_compile_errors_are_optional_and_outcomes_are_required_only_on_request(
        self,
    ):
        self.output += "PTEST_SESSION_FINISH id=test outcome=complete\n"
        with self.assertRaisesRegex(RuntimeError, "LUA_COMPILE_ERROR"):
            self.runtime.wait(
                "pattern",
                pattern="PTEST_SESSION_FINISH id=test",
                cursor=self.cursor,
                timeout=0,
                fail_fast=True,
            )
        self.runtime.wait(
            "pattern",
            pattern="PTEST_SESSION_FINISH id=test",
            cursor=self.cursor,
            timeout=0,
            fail_fast=False,
            required_outcome="complete",
        )
        for outcome in ("failed", "timed_out", None, "unknown"):
            with self.subTest(outcome=outcome):
                self.output = "PTEST_SESSION_FINISH id=test" + (
                    f" outcome={outcome}" if outcome else ""
                )
                self.runtime.wait(
                    "pattern", pattern="PTEST_SESSION_FINISH id=test", timeout=0
                )
                with self.assertRaisesRegex(RuntimeError, "TERMINAL_OUTCOME"):
                    self.runtime.wait(
                        "pattern",
                        pattern="PTEST_SESSION_FINISH id=test",
                        timeout=0,
                        required_outcome="complete",
                    )

    def test_missing_marker_times_out_and_echo_does_not_satisfy_outcome(self):
        for output in (
            "test output",
            "CONSOLE: 'collider PTEST_SESSION_FINISH id=test outcome=complete'",
        ):
            self.output = output
            with self.assertRaises(TimeoutError):
                self.runtime.wait(
                    "pattern",
                    pattern="PTEST_SESSION_FINISH id=test",
                    timeout=0,
                    required_outcome="complete",
                )

    def test_plain_wait_rejects_command_echo_but_accepts_emitted_output(self):
        for echo in ("CONSOLE:", "Executing:", "[echo]"):
            self.output = (
                echo
                + ' lua_run Timer.SetTimeout(function() print("LIFE|done") end, 50)'
            )
            with self.assertRaises(TimeoutError):
                self.runtime.wait("pattern", pattern="LIFE|done", timeout=0)
            self.output += "\nLOG LIFE|done\n"
            self.runtime.wait("pattern", pattern="LIFE|done", timeout=0)

    def test_completion_report_may_contain_echo_text_in_its_payload(self):
        self.output = (
            'SCRIPT COMMAND_END nonce {"output": "[lua_run] Executing: LIFE|done"}'
        )
        self.runtime.wait("pattern", pattern="COMMAND_END nonce", timeout=0)
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern="LIFE|done", timeout=0)

    def test_standalone_preserves_output_and_cli_exit_status(self):
        for component in (["exec"], ["server", "exec"]):
            for outcome, expected in (
                ("complete", 0),
                ("failed", 1),
                ("timed_out", 1),
                (None, 1),
                ("missing_marker", 1),
            ):
                with self.subTest(component=component, outcome=outcome):
                    self.output = (
                        "test detail"
                        if outcome == "missing_marker"
                        else "test detail\nPTEST_SESSION_FINISH id=test"
                        + (f" outcome={outcome}" if outcome else "")
                    )
                    captured = io.StringIO()
                    with (
                        patch("standalone.Runtime", return_value=self.runtime),
                        patch.object(Runtime, "execute", return_value=self.cursor),
                        patch.object(
                            sys,
                            "argv",
                            [
                                "runner.py",
                                *component,
                                "collider ptest collider",
                                "--wait-for",
                                "PTEST_SESSION_FINISH id=test",
                                "--no-fail-fast",
                                "--require-outcome",
                                "complete",
                                "--timeout",
                                "0",
                            ],
                        ),
                        contextlib.redirect_stdout(captured),
                    ):
                        standalone.install()
                        try:
                            runner.main()
                            code = 0
                        except SystemExit as exc:
                            code = exc.code
                    self.assertEqual(code, expected, captured.getvalue())
                    self.assertIn("test detail", captured.getvalue())
                    if outcome != "missing_marker":
                        self.assertIn(
                            "PTEST_SESSION_FINISH id=test", captured.getvalue()
                        )

    def test_native_execute_report_forwards_wait_options_and_keeps_output(self):
        self.output = "detail\nPTEST_SESSION_FINISH id=test outcome=complete"
        with patch.object(Runtime, "execute", return_value=self.cursor):
            result = self.runtime.execute_report(
                "collider ptest collider",
                wait_for="PTEST_SESSION_FINISH id=test",
                fail_fast=False,
                required_outcome="complete",
            )
        self.assertEqual(result["output"], self.output)
        self.assertEqual(result["status"], "observed")

    def test_opt_out_preserves_server_health_failures(self):
        self.output = "PTEST_SESSION_FINISH id=test outcome=complete"
        for snapshot in (
            {"process_status": "dead", "server_memory_failure": None},
            {"process_status": "alive", "server_memory_failure": {"limit": 1}},
        ):
            with (
                self.subTest(snapshot=snapshot),
                patch.object(Runtime, "signals", return_value=snapshot),
            ):
                with self.assertRaises(RuntimeError):
                    self.runtime.wait(
                        "pattern",
                        pattern="PTEST_SESSION_FINISH id=test",
                        timeout=0,
                        fail_fast=False,
                        required_outcome="complete",
                    )

    def test_cli_rejects_outcome_without_pattern_before_dispatch(self):
        with (
            patch.object(
                sys,
                "argv",
                ["runner.py", "exec", "players", "--require-outcome", "complete"],
            ),
            patch.object(server, "execute_command") as execute,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as error:
                runner.main()
        self.assertEqual(error.exception.code, 2)
        execute.assert_not_called()

    def test_unstructured_summary_marker_with_required_outcome_fails_with_hint(self):
        self.output = "Summary: Passed: 5, Failed: 0, Total: 5"
        with self.assertRaises(RuntimeError) as context:
            self.runtime.wait(
                "pattern",
                pattern="Summary:",
                timeout=0,
                required_outcome="complete",
            )
        message = str(context.exception)
        self.assertIn("TERMINAL_OUTCOME: matched marker has no outcome field", message)
        self.assertIn("required_outcome is for structured markers", message)
        self.assertIn("PTEST_SESSION_FINISH", message)
        self.assertIn(
            "focused testfile/testdir callers should inspect their normal summary",
            message,
        )

    def test_unstructured_summary_marker_without_required_outcome_succeeds(self):
        self.output = "Summary: Passed: 5, Failed: 0, Total: 5"
        snapshot = self.runtime.wait(
            "pattern",
            pattern="Summary:",
            timeout=0,
        )
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["process_status"], "alive")
