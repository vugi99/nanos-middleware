#!/usr/bin/env python3
"""Manager-path wait semantics: post-dispatch checkpoints and echo exclusion.

The fixtures replay the exact log framing retained from the fourth parallel run
(see `nanos-agents-output/parallel-fourth-run/`): the daemon captures the
checkpoint before writing the console command, the engine echoes the console
input (hex-encoded for diagnostic transports), the `middleware` package echoes
`[lua_run] Executing: <source>` including unstamped continuation lines for
multiline chunks, and completion arrives as `COMMAND_END <id> <json>`.
"""

import json
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (bootstraps sys.path for the middleware modules)
from nanos_middleware import Runtime, RuntimeContext

ECHO_HEADER = "2026-10-16 16:34:10  SCRIPT  [middleware]"


class WaitSandboxFixture(object):
    """Temporary-workspace runtime with an owned, replayed server log."""

    def setUp(self):
        super().setUp()
        self.root = Path(self._sandbox_dir)
        self.log = self.root / "server-1234.log"
        self.log.write_text(
            "2026-10-16 16:00:00    INFO  Server started!\n", encoding="utf-8"
        )
        self.runtime = Runtime(RuntimeContext(self.root, self.root / "state"))
        self.record = dict(run_id="run-1", log=str(self.log), offline=True)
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
        # newline="" keeps the fixture's bytes exactly as written. Without it a
        # Windows host would translate "\n" to "\r\n" and the assertions below
        # would describe the platform's newline instead of the captured output.
        with self.log.open("a", encoding="utf-8", newline="") as stream:
            stream.write(text)


class WaitSandboxTests(WaitSandboxFixture, support.SandboxTestCase):
    def test_queue_delay_returns_promptly_with_the_real_output_line(self):
        cursor = self.runtime.checkpoint()
        self.append(
            ECHO_HEADER
            + " COMMAND_BEGIN aaaa lua_run\n"
            + ECHO_HEADER
            + " [lua_run] Executing: -- queued probe\n"
            + "Timer.SetTimeout(function()\n"
            + '    Console.Log("QUEUED_MARKER")\n'
            + "end, 500)\n"
        )
        writer = threading.Timer(
            0.15,
            self.append,
            args=(ECHO_HEADER + " QUEUED_MARKER value=42\n",),
        )
        writer.start()
        started = time.monotonic()
        try:
            receipt = self.runtime.wait(
                "pattern", pattern="QUEUED_MARKER", cursor=cursor, timeout=5
            )
        finally:
            writer.join()
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(
            receipt["matched_line"], ECHO_HEADER + " QUEUED_MARKER value=42"
        )
        self.assertEqual(receipt["wait_window"], "post-dispatch")
        self.assertEqual(receipt["checkpoint"], cursor)
        self.assertEqual(receipt["run_id"], "run-1")
        self.assertGreaterEqual(receipt["excluded_echo_lines"], 3)

    def test_stale_pre_checkpoint_marker_is_never_reused(self):
        self.append(ECHO_HEADER + " OLD_MARKER from a previous command\n")
        cursor = self.runtime.checkpoint()
        self.append(ECHO_HEADER + " unrelated fresh output\n")
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.runtime.wait("pattern", pattern="OLD_MARKER", cursor=cursor, timeout=0)
        self.assertLess(time.monotonic() - started, 1)

    def test_timeout_evidence_explains_literal_semantics_and_near_misses(self):
        cursor = self.runtime.checkpoint()
        self.append(
            ECHO_HEADER
            + " EVENTS_CALIBRATION side=Server end engine_version=1.160.1\n"
            + ECHO_HEADER
            + " EVENTS_CALIBRATION side=Client end engine_version=1.160.1\n"
        )
        with self.assertRaises(TimeoutError) as context:
            self.runtime.wait(
                "pattern",
                pattern="EVENTS_CALIBRATION Server end",
                cursor=cursor,
                timeout=0,
            )
        evidence = context.exception.command_context
        self.assertEqual(evidence["checkpoint"], cursor)
        self.assertEqual(evidence["pattern"], "EVENTS_CALIBRATION Server end")
        self.assertIn("literal substring", evidence["wait_semantics"])
        self.assertIn("side=", evidence["hint"])
        closest = evidence["closest_lines"]
        self.assertTrue(closest)
        self.assertTrue(any("side=Server end" in line for line in closest))
        self.assertLessEqual(len(evidence["output"].encode()), 65536)

    def test_timeout_evidence_stays_bounded_for_a_large_command_era(self):
        cursor = self.runtime.checkpoint()
        self.append("x" * 200000 + "\n" + ECHO_HEADER + " tail-marker\n")
        with self.assertRaises(TimeoutError) as context:
            self.runtime.wait(
                "pattern", pattern="never-emitted", cursor=cursor, timeout=0
            )
        evidence = context.exception.command_context
        self.assertLessEqual(len(evidence["output"].encode()), 65536)
        self.assertTrue(evidence["truncated_before"])
        self.assertTrue(evidence["output"].endswith("tail-marker\n"))

    def test_protocol_prefix_pattern_reports_the_completion_frame(self):
        cursor = self.runtime.checkpoint()
        request_id = "b" * 32
        self.append(
            ECHO_HEADER
            + " COMMAND_END "
            + request_id
            + ' {"command":"lua_run","id":"'
            + request_id
            + '","ok":true,"output":"[lua_run] Executing: PHASE_1_DONE",'
            '"status":"completed","truncated":false}\n'
        )
        # A pattern that is only a fragment of the protocol marker can never be
        # satisfied by completion JSON, but the near-miss hint shows the frame.
        with self.assertRaises(TimeoutError) as context:
            self.runtime.wait("pattern", pattern="COMMAND_EN", cursor=cursor, timeout=0)
        evidence = context.exception.command_context
        self.assertEqual(evidence["pattern"], "COMMAND_EN")
        self.assertTrue(
            any(
                "COMMAND_END " + request_id in line
                for line in evidence["closest_lines"]
            )
        )
        # The pinned protocol pattern is still satisfied by its own frame.
        receipt = self.runtime.wait(
            "pattern",
            pattern="COMMAND_END " + request_id + " ",
            cursor=cursor,
            timeout=0,
        )
        self.assertIn("COMMAND_END " + request_id, receipt["matched_line"])
        self.assertEqual(receipt["excluded_echo_lines"], 0)


class ExecuteReportSandboxTests(WaitSandboxFixture, support.SandboxTestCase):
    """Manager-path integration: `execute_report` against a replayed engine log."""

    def install_transport(self, marker_lines=(), ok=True, echo_source=True):
        """Replay the daemon/engine log protocol around `Runtime.execute`."""
        cursor = self.runtime.checkpoint()

        def execute(command, **kwargs):
            encoded = command.split()[1]
            request = json.loads(bytes.fromhex(encoded))
            source = request["args"][-1] if request["args"] else ""
            self.append(
                "2026-10-16 16:34:10    INFO  CONSOLE: 'middleware_command "
                + encoded
                + "'.\n"
            )
            self.append(
                ECHO_HEADER + f" COMMAND_BEGIN {request['id']} {request['command']}\n"
            )
            if echo_source and "\n" in source:
                head, *rest = source.split("\n")
                self.append(ECHO_HEADER + " [lua_run] Executing: " + head + "\n")
                for line in rest:
                    self.append(line + "\n")
            for line in marker_lines:
                self.append(ECHO_HEADER + " " + line + "\n")
            report = {
                "id": request["id"],
                "command": request["command"],
                "ok": ok,
                "status": "completed" if ok else "failed",
                "output": "" if ok else "Runtime Error: unexpected symbol near ')'",
                "truncated": False,
            }
            # Payload key order is deliberately not the documented order.
            payload = json.dumps(report, sort_keys=True)
            self.append(ECHO_HEADER + f" COMMAND_END {request['id']} {payload}\n")
            return cursor

        return patch.object(self.runtime, "execute", side_effect=execute)

    def test_multiline_source_echo_never_satisfies_the_success_marker(self):
        source = (
            "-- delayed marker probe\n"
            'local MARKER = "DEFERRED_MARKER"\n'
            "Timer.SetTimeout(function() Console.Log(MARKER) end, 100)\n"
        )
        with self.install_transport(marker_lines=["DEFERRED_MARKER emitted"]):
            result = self.runtime.execute_report(
                "lua_run " + source, wait_for="DEFERRED_MARKER", timeout=5
            )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["completion"]["id"], result["report"]["id"])
        self.assertEqual(result["completion"]["checkpoint"], result["cursor"])
        self.assertEqual(result["completion"]["run_id"], "run-1")
        self.assertIn("COMMAND_END", result["completion"]["matched_line"])
        self.assertEqual(
            result["wait"]["matched_line"], ECHO_HEADER + " DEFERRED_MARKER emitted"
        )
        # Window: console echo, COMMAND_BEGIN, Executing head, two source lines,
        # the real marker line, then COMMAND_END.
        self.assertEqual(result["wait"]["matched_line_index"], 5)
        self.assertGreaterEqual(result["wait"]["excluded_echo_lines"], 4)
        provenance = result["wait"]["wait_provenance"]
        self.assertEqual(provenance["request_id"], result["report"]["id"])
        self.assertEqual(result["request_id"], result["report"]["id"])
        self.assertEqual(provenance["command"], "lua_run")
        self.assertEqual(provenance["transport"], "diagnostic_console")
        self.assertEqual(provenance["matched_line"], result["wait"]["matched_line"])
        self.assertTrue(result["completion_observed"])

    def test_marker_that_only_exists_in_the_submitted_source_times_out(self):
        source = '-- probe\nConsole.Log("SUBMITTED_ONLY_MARKER")\n'
        with self.install_transport(marker_lines=[]):
            with self.assertRaises(TimeoutError) as context:
                self.runtime.execute_report(
                    "lua_run " + source, wait_for="SUBMITTED_ONLY_MARKER", timeout=0
                )
        evidence = context.exception.command_context
        self.assertEqual(evidence["pattern"], "SUBMITTED_ONLY_MARKER")
        # The echo is retained in the command era but was never matched; the
        # near-miss hint names it so the caller can see it is only source echo.
        self.assertIn("SUBMITTED_ONLY_MARKER", evidence["output"])
        self.assertTrue(
            any("SUBMITTED_ONLY_MARKER" in line for line in evidence["closest_lines"])
        )

    def test_completed_command_without_the_requested_marker_stays_a_timeout(self):
        source = (
            "-- completed probe without the requested semantic marker\n"
            'Console.Log("REQUESTED_TERMINAL_MARKER")\n'
        )
        with self.install_transport(marker_lines=[]):
            with self.assertRaises(TimeoutError) as context:
                self.runtime.execute_report(
                    "lua_run " + source,
                    wait_for="REQUESTED_TERMINAL_MARKER",
                    timeout=0,
                )
        error = context.exception
        self.assertEqual(error.code, "COMMAND_TIMEOUT")
        self.assertEqual(len(error.request_id), 32)
        self.assertEqual(error.command, "lua_run")
        self.assertEqual(error.transport, "diagnostic_console")
        self.assertTrue(error.completion_observed)
        self.assertEqual(error.completion_status, "completed")
        self.assertTrue(error.command_completed_without_marker)
        self.assertEqual(error.diagnosis, "command_completed_without_marker")
        self.assertEqual(error.pattern, "REQUESTED_TERMINAL_MARKER")
        self.assertEqual(error.completion_id, error.request_id)
        self.assertIn("COMMAND_END", error.output)
        legacy = json.loads(str(error).split("; command context: ", 1)[1])
        self.assertTrue(legacy["command_completed_without_marker"])
        self.assertEqual(legacy["completion_id"], error.request_id)

    def test_repeated_identical_markers_count_only_real_output(self):
        source = '-- probe\nlocal M = "REPEATED_MARKER"\n'
        with self.install_transport(
            marker_lines=["REPEATED_MARKER one", "REPEATED_MARKER two"]
        ):
            result = self.runtime.execute_report(
                "lua_run " + source, wait_for="REPEATED_MARKER", timeout=5
            )
        # One requested match: the first real output line, while the count
        # exposes that a second identical marker also arrived.
        self.assertEqual(result["wait"]["matched_line_count"], 2)
        self.assertIn("one", result["wait"]["matched_line"])
        self.assertNotIn("Console.Log", result["wait"]["matched_line"])

    def test_correlated_failure_returns_before_the_success_marker(self):
        source = (
            "-- intentional runtime failure\n"
            'Console.Log("NEVER_REACHED_MARKER")\n'
            "error('bad')\n"
        )
        with self.install_transport(marker_lines=[], ok=False):
            result = self.runtime.execute_report(
                "lua_run " + source, wait_for="NEVER_REACHED_MARKER", timeout=0
            )
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["report"]["ok"])
        self.assertIsNone(result["wait"])
        self.assertIn("COMMAND_END", result["completion"]["matched_line"])

    def test_client_reply_output_satisfies_the_wait_not_the_hex_echo(self):
        marker = "READY_W4VCONFIG"
        reply = "ClientLuaResult aaaa player=1 ok=true " + json.dumps(
            {"output": marker}
        )
        with self.install_transport(marker_lines=[reply], echo_source=False):
            result = self.runtime.execute_report(
                f'client_lua_run return "{marker}"', wait_for=marker, timeout=5
            )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["wait"]["matched_line"], ECHO_HEADER + " " + reply)
        self.assertIn("COMMAND_END", result["completion"]["matched_line"])

    def test_structured_outcome_validates_a_permuted_json_payload(self):
        for payload in (
            '{"version":1,"session_id":"abc","outcome":"complete"}',
            '{"outcome":"complete","version":1,"session_id":"abc"}',
        ):
            with self.subTest(payload=payload):
                self.log.write_text(
                    "2026-10-16 16:00:00    INFO  Server started!\n",
                    encoding="utf-8",
                )
                with self.install_transport(
                    marker_lines=["COLLIDER_FOCUSED_RESULT " + payload],
                    echo_source=False,
                ):
                    result = self.runtime.execute_report(
                        "lua_run return 1",
                        wait_for="COLLIDER_FOCUSED_RESULT",
                        required_outcome="complete",
                        timeout=5,
                    )
                self.assertIn("complete", result["wait"]["matched_line"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
