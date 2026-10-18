"""Command waits distinguish expected fixture errors and terminal outcomes."""

import contextlib
import importlib
import io
import json
import re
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


class WaitFixture(object):
    """Shared mocked-log fixture for pattern wait tests."""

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


class ExecWaitTests(WaitFixture, unittest.TestCase):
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
            self.output += "\n2026-10-17 00:44:05 LOG LIFE|done\n"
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


class EchoExclusionTests(WaitFixture, unittest.TestCase):
    """Echo frames and their captured source never satisfy a marker wait."""

    # Framing retained from the fourth run (events gate probe): a multiline
    # `lua_run` chunk is echoed as one prefixed frame followed by unstamped
    # source continuation lines. See events-evidence/gate-server.json.
    MULTILINE_ECHO = (
        "2026-10-16 16:34:10    INFO  CONSOLE: 'middleware_command 7b22696422'.\n"
        "2026-10-16 16:34:10  SCRIPT  [middleware] COMMAND_BEGIN aaaa lua_run\n"
        "2026-10-16 16:34:10  SCRIPT  [middleware] [lua_run] Executing: -- gate probe\n"
        'local MARKER = table.concat({ "EVENTS", "_GATE_" })\n'
        'Console.Log(MARKER .. " side=Server")\n'
        "2026-10-16 16:34:10  SCRIPT  [middleware] EVENTS_GATE_PROBE side=Server ok=true\n"
    )

    def test_multiline_source_echo_is_excluded_and_real_output_matches(self):
        self.output = self.MULTILINE_ECHO
        # The literal appears only inside the captured source, never as output.
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern="local MARKER", timeout=0)
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern='side=Server"', timeout=0)
        receipt = self.runtime.wait(
            "pattern", pattern="EVENTS_GATE_PROBE side=Server", timeout=0
        )
        self.assertEqual(
            receipt["matched_line"],
            "2026-10-16 16:34:10  SCRIPT  [middleware] EVENTS_GATE_PROBE side=Server ok=true",
        )
        self.assertEqual(receipt["matched_line_index"], 5)
        self.assertEqual(receipt["matched_line_count"], 1)
        self.assertGreaterEqual(receipt["excluded_echo_lines"], 3)
        self.assertEqual(receipt["wait_window"], "retained-history")

    def test_lua_table_key_cannot_satisfy_a_marker_wait(self):
        self.output = (
            "2026-10-17 00:44:04 SCRIPT [middleware] Executing: local t = {\n"
            '["READY"] = true\n}\nLOG "READY"\n'
        )
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern="READY", timeout=0)
        self.output += "2026-10-17 00:44:05 SCRIPT [middleware] READY\n"
        receipt = self.runtime.wait("pattern", pattern="READY", timeout=0)
        self.assertEqual(
            receipt["matched_line"], "2026-10-17 00:44:05 SCRIPT [middleware] READY"
        )

    def test_captured_source_ends_at_the_next_stamped_record(self):
        self.output = self.MULTILINE_ECHO + (
            "2026-10-16 16:34:10  SCRIPT  [middleware] [lua_run] Result:\n"
            "table: 0x1 { PHASE_1_DONE = true }\n"
        )
        receipt = self.runtime.wait("pattern", pattern="PHASE_1_DONE", timeout=0)
        self.assertIn("table: 0x1", receipt["matched_line"])

    def test_relayed_client_source_echo_is_excluded(self):
        self.output = (
            "2026-10-16 16:34:11  SCRIPT  [clogs-bridge] 2026-10-16 16:34:11  Scripting  "
            "[Voltaism 1 76561197972837186] 2026-10-16 16:34:11  SCRIPT  [middleware] "
            '[client_lua_run] Executing local client code: return "READY_W4VN"\n'
        )
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern="READY_W4VN", timeout=0)

    def test_encoded_request_echo_is_excluded(self):
        marker = "READY_W4VCONFIG"
        encoded = json.dumps({"args": [marker]}).encode().hex()
        self.output = (
            "2026-10-16 15:23:53    INFO  CONSOLE: 'middleware_command "
            + encoded
            + "'.\n"
        )
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern=marker, timeout=0)
        self.output += (
            "2026-10-16 15:23:53  SCRIPT  [middleware] "
            'ClientLuaResult b85e player=1 ok=true {"output":"' + marker + '"}\n'
        )
        receipt = self.runtime.wait("pattern", pattern=marker, timeout=0)
        self.assertIn("ClientLuaResult", receipt["matched_line"])

    def test_repeated_identical_markers_require_the_requested_count(self):
        self.output = self.MULTILINE_ECHO + (
            "2026-10-16 16:34:11  SCRIPT  [middleware] EVENTS_GATE_PROBE side=Server round=2\n"
        )
        with self.assertRaises(TimeoutError):
            self.runtime.wait(
                "pattern", pattern="EVENTS_GATE_PROBE side=Server", count=3, timeout=0
            )
        receipt = self.runtime.wait(
            "pattern", pattern="EVENTS_GATE_PROBE side=Server", count=2, timeout=0
        )
        self.assertIn("round=2", receipt["matched_line"])
        self.assertEqual(receipt["matched_line_count"], 2)

    def test_completion_frames_are_scoped_to_the_requested_protocol_pattern(self):
        request_id = "b" * 32
        foreign_id = "c" * 32
        self.output = (
            "2026-10-16 16:34:10  SCRIPT  [middleware] COMMAND_END "
            + request_id
            + ' {"ok":true,"output":"[lua_run] Executing: PHASE_1_DONE"}\n'
        )
        # A pattern that is only a prefix of the protocol marker can never match
        # completion JSON, and an echoed source fragment is not output.
        for pattern in ("COMMAND_EN", "PHASE_1_DONE"):
            with self.subTest(pattern=pattern), self.assertRaises(TimeoutError):
                self.runtime.wait("pattern", pattern=pattern, timeout=0)
        # A pinned id never matches another request's payload.
        with self.assertRaises(TimeoutError):
            self.runtime.wait(
                "pattern", pattern="COMMAND_END " + foreign_id + " ", timeout=0
            )
        receipt = self.runtime.wait(
            "pattern", pattern="COMMAND_END " + request_id + " ", timeout=0
        )
        self.assertIn("COMMAND_END " + request_id, receipt["matched_line"])
        self.assertEqual(receipt["excluded_echo_lines"], 0)


class WaitProvenanceTests(WaitFixture, unittest.TestCase):
    """Successful matches name their exact raw line, request and transport."""

    def test_success_reports_matched_raw_line_and_request_identity(self):
        self.output = (
            "2026-10-16 16:00:00  SCRIPT  [middleware] "
            "\x1b[32mREADY_W4VN value=ok\x1b[0m\n"
        )
        receipt = self.runtime.wait(
            "pattern",
            pattern="READY_W4VN",
            cursor=self.cursor,
            timeout=0,
            request_id="request-7",
            command="middleware_command abc",
            transport="diagnostic_console",
        )
        provenance = receipt["wait_provenance"]
        self.assertEqual(receipt["request_id"], "request-7")
        self.assertEqual(receipt["command"], "middleware_command abc")
        self.assertEqual(receipt["transport"], "diagnostic_console")
        self.assertEqual(receipt["pattern"], "READY_W4VN")
        self.assertEqual(provenance["request_id"], "request-7")
        self.assertEqual(provenance["run_id"], None)
        self.assertEqual(provenance["checkpoint"], {"offset": 1})
        self.assertIn("READY_W4VN value=ok", provenance["matched_line"])
        self.assertIn("\x1b[32m", provenance["matched_raw_line"])
        self.assertIn("READY_W4VN", receipt["matched_raw_line"])
        self.assertEqual(provenance["matched_line_index"], 0)

    def test_report_path_matching_a_bare_run_id_is_a_literal_match(self):
        run_id = "w6-assets-review-focus"
        self.output = (
            "2026-10-18 01:54:53  INFO  wrote receipts/"
            + run_id
            + "-LifecycleTests.json\n"
        )
        receipt = self.runtime.wait("pattern", pattern=run_id, timeout=0)
        self.assertIn(run_id + "-LifecycleTests.json", receipt["matched_line"])
        self.assertEqual(receipt["excluded_echo_lines"], 0)
        self.assertIn(
            "receipts/" + run_id,
            receipt["wait_provenance"]["matched_raw_line"],
        )
        self.assertEqual(receipt["wait_provenance"]["wait_window"], "retained-history")

    def test_nested_invocation_echo_is_excluded_but_the_report_path_matches(self):
        self.output = (
            "2026-10-18 01:54:52  SCRIPT  [middleware] Executing: "
            "collider testfile Packages/p/Tests/Unit/Test_LifecycleTests.lua\n"
        )
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern="LifecycleTests", timeout=0)
        self.output += (
            "2026-10-18 01:54:53  INFO  report receipts/"
            "w6-assets-review-focus-LifecycleTests.json\n"
        )
        receipt = self.runtime.wait("pattern", pattern="LifecycleTests", timeout=0)
        self.assertIn("receipts/", receipt["matched_line"])
        self.assertGreaterEqual(receipt["excluded_echo_lines"], 1)
        self.assertIn("Executing:", self.output.splitlines()[0])

    def test_timeout_records_request_transport_and_source_echo_diagnosis(self):
        self.output = (
            "2026-10-18 01:54:52  SCRIPT  [middleware] Executing: "
            "Console.Log('REQUESTED_MARKER')\n"
        )
        with self.assertRaises(TimeoutError) as context:
            self.runtime.wait(
                "pattern",
                pattern="REQUESTED_MARKER",
                cursor=self.cursor,
                timeout=0,
                request_id="request-9",
                command="middleware_command 7b22696422",
                transport="diagnostic_console",
            )
        error = context.exception
        self.assertEqual(error.code, "COMMAND_TIMEOUT")
        self.assertEqual(error.request_id, "request-9")
        self.assertEqual(error.command, "middleware_command 7b22696422")
        self.assertEqual(error.transport, "diagnostic_console")
        self.assertEqual(error.diagnosis, "source_echo_only")
        self.assertEqual(error.echo_match_lines, 1)
        self.assertGreaterEqual(error.excluded_echo_lines, 1)


class OutcomeAndEvidenceTests(WaitFixture, unittest.TestCase):
    def test_structured_json_outcome_is_order_independent(self):
        marker = "COLLIDER_FOCUSED_RESULT"
        for payload in (
            '{"version":1,"session_id":"abc","outcome":"complete"}',
            '{"outcome":"complete","session_id":"abc","version":1}',
        ):
            with self.subTest(payload=payload):
                self.output = (
                    "2026-10-16 16:00:00  SCRIPT  [collider] " + marker + " " + payload
                )
                receipt = self.runtime.wait(
                    "pattern",
                    pattern=marker,
                    timeout=0,
                    required_outcome="complete",
                )
                self.assertIn(marker, receipt["matched_line"])
        self.output = (
            "2026-10-16 16:00:00  SCRIPT  [collider] "
            + marker
            + ' {"outcome":"failed","version":1}'
        )
        with self.assertRaisesRegex(RuntimeError, "TERMINAL_OUTCOME"):
            self.runtime.wait(
                "pattern", pattern=marker, timeout=0, required_outcome="complete"
            )

    def test_attribute_outcome_markers_still_require_exactly_one_token(self):
        for line, outcome in (
            ("PTEST_SESSION_FINISH id=t outcome=complete", "complete"),
            ("PTEST_SESSION_FINISH id=t outcome=complete outcome=complete", "complete"),
            ("PTEST_SESSION_FINISH id=t outcome=complete outcome=failed", "complete"),
        ):
            with self.subTest(line=line):
                self.output = "2026-10-16 16:00:00  SCRIPT  [collider] " + line
                if line.count("outcome=") == 1:
                    self.runtime.wait(
                        "pattern",
                        pattern="PTEST_SESSION_FINISH id=t",
                        timeout=0,
                        required_outcome=outcome,
                    )
                else:
                    with self.assertRaisesRegex(RuntimeError, "TERMINAL_OUTCOME"):
                        self.runtime.wait(
                            "pattern",
                            pattern="PTEST_SESSION_FINISH id=t",
                            timeout=0,
                            required_outcome=outcome,
                        )

    def test_timeout_names_the_pattern_semantics(self):
        self.output = (
            "2026-10-16 17:33:09  SCRIPT  [middleware] "
            "EVENTS_CALIBRATION side=Server end engine_version=1.160.1\n"
        )
        with self.assertRaises(TimeoutError) as context:
            self.runtime.wait(
                "pattern", pattern="EVENTS_CALIBRATION Server end", timeout=0
            )
        message = str(context.exception)
        self.assertIn("not found", message)
        self.assertIn("case-insensitive literal substring", message)
        self.assertIn("EVENTS_CALIBRATION Server end", message)
        # Without a command cursor there is no command-era evidence to attach.
        self.assertIsNone(getattr(context.exception, "command_context", None))

    def test_evidence_is_bounded_when_attached(self):
        runtime = object.__new__(Runtime)
        output = "x" * 200000 + "\nEVENTS_CALIBRATION side=Server end\n"
        with (
            patch.object(Runtime, "logs", return_value=output),
            patch.object(
                Runtime,
                "_wait_evidence",
                return_value={"output": "bounded", "closest_lines": []},
            ),
        ):
            with self.assertRaises(TimeoutError) as context:
                runtime.wait(
                    "pattern",
                    pattern="EVENTS_CALIBRATION Server end",
                    cursor={"offset": 1},
                    timeout=0,
                )
        self.assertEqual(context.exception.command_context["output"], "bounded")


class CliEchoTests(unittest.TestCase):
    def test_cli_wait_for_reports_literal_semantics_on_timeout(self):
        runtime = object.__new__(Runtime)
        with (
            patch.object(Runtime, "logs", return_value="unrelated output\n"),
            patch.object(
                Runtime,
                "signals",
                return_value={"process_status": "alive", "server_memory_failure": None},
            ),
            patch.object(Runtime, "execute", return_value={"offset": 1}),
        ):
            with self.assertRaises(TimeoutError) as context:
                runtime.execute_report(
                    "package reload all", wait_for="NEVER_EMITTED", timeout=0
                )
        self.assertRegex(
            str(context.exception), re.escape("case-insensitive literal substring")
        )
