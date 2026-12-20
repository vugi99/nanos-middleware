#!/usr/bin/env python3
"""Issue #59: replayed-transport coverage for probe and compile diagnostics.

Every fixture replays the real daemon/engine framing (hex console echo,
`COMMAND_BEGIN`, the `[lua_run] Executing:` source echo including unstamped
continuation lines, and the correlated `COMMAND_END` frame), so the diagnostics
are exercised at the boundary where the reported defect was observed: the input
was truncated in transport and the engine answered with a bare
``unfinished string near <eof>``.
"""

import importlib
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (bootstraps sys.path for the middleware modules)
from nanos_middleware import InputValidationError, Runtime, RuntimeContext
from nanos_middleware import RuntimeError as MiddlewareRuntimeError

ECHO_HEADER = "2026-10-16 16:34:10  SCRIPT  [middleware]"
CONSOLE_PREFIX = "2026-10-16 16:34:10    INFO  CONSOLE: 'middleware_command "


class ReplayFixture(object):
    """Temporary-workspace runtime with an owned, replayed server log."""

    def setUp(self):
        super().setUp()
        self.root = Path(self._sandbox_dir)
        self.log = self.root / "server-59.log"
        self.log.write_text(
            "2026-10-16 16:00:00    INFO  Server started!\n", encoding="utf-8"
        )
        self.runtime = Runtime(RuntimeContext(self.root, self.root / "state"))
        self.record = dict(run_id="run-59", log=str(self.log), offline=True)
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
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(text)

    def replay(self, *, source, ok=True, error=None, code=None, echo=None, result=None):
        """Replay one correlated diagnostic round trip; returns the patcher."""
        cursor = self.runtime.checkpoint()
        echoed = source if echo is None else echo

        def execute(command, **kwargs):
            encoded = command.split()[1]
            request = json.loads(bytes.fromhex(encoded))
            self.append(CONSOLE_PREFIX + encoded + "'.\n")
            self.append(
                ECHO_HEADER + f" COMMAND_BEGIN {request['id']} {request['command']}\n"
            )
            head, *rest = echoed.split("\n")
            self.append(
                ECHO_HEADER + f" [{request['command']}] Executing: " + head + "\n"
            )
            for line in rest:
                self.append(line + "\n")
            if result is not None:
                self.append(ECHO_HEADER + " " + result + "\n")
            # `Middleware.Diagnostics.FinishCommand` concatenates the frames the
            # command itself emitted, so the report carries its own source echo.
            report_output = [f"[{request['command']}] Executing: " + echoed]
            report_output.append(result or "")
            report = {
                "id": request["id"],
                "command": request["command"],
                "ok": ok,
                "status": "completed" if ok else "failed",
                "output": "\n".join(part for part in report_output if part),
                "truncated": False,
            }
            if not ok:
                report["error"] = error
                report["code"] = code
            self.append(
                ECHO_HEADER
                + f" COMMAND_END {request['id']} "
                + json.dumps(report, sort_keys=True)
                + "\n"
            )
            return cursor

        return patch.object(self.runtime, "execute", side_effect=execute)


class CompileDiagnosticTransportTests(ReplayFixture, support.SandboxTestCase):
    def test_payload_cut_in_transport_is_reported_as_truncation(self):
        source = 'local marker = "OBS"\nreturn "' + "z" * 300 + '"'
        echoed = source[:40]
        with self.replay(
            source=source,
            ok=False,
            code="LUA_COMPILE_ERROR",
            error='[lua_run] Failed: Syntax Error: [string "lua_run"]:2: '
            "unfinished string near <eof>",
            echo=echoed,
        ):
            result = self.runtime.execute_report("lua_run " + source)
        diagnostic = result["input_diagnostic"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(diagnostic["code"], "LUA_INPUT_TRUNCATED")
        self.assertIs(diagnostic["truncated"], True)
        self.assertEqual(diagnostic["received_bytes"], len(echoed))
        self.assertEqual(diagnostic["submitted_bytes"], len(source))
        self.assertIn("truncated in transport", diagnostic["message"])
        self.assertIn(
            f"Received {len(echoed)} bytes of {len(source)} submitted",
            diagnostic["message"],
        )
        # The report still carries the engine verdict next to the diagnosis.
        self.assertEqual(result["report"]["code"], "LUA_COMPILE_ERROR")
        self.assertEqual(result["report"]["input_diagnostic"], diagnostic)

    def test_end_of_input_without_a_short_echo_is_still_truncation(self):
        source = 'return "abc'
        with self.replay(
            source=source,
            ok=False,
            code="LUA_COMPILE_ERROR",
            error='[lua_run] Failed: Syntax Error: [string "lua_run"]:1: '
            "unfinished string near <eof>",
        ):
            result = self.runtime.execute_report("lua_run " + source)
        diagnostic = result["input_diagnostic"]
        self.assertIs(diagnostic["truncated"], True)
        self.assertEqual(diagnostic["received_bytes"], len(source))
        self.assertEqual(diagnostic["submitted_bytes"], len(source))
        self.assertIn(
            "truncation diagnosis, not a bare syntax error", diagnostic["message"]
        )
        self.assertNotIn("near <eof>", diagnostic["message"])

    def test_invalid_syntax_reports_the_engine_line_and_redacts_it(self):
        source = 'local ok = 1\nlocal password = "hunter2"\nlocal = 3\n'
        with self.replay(
            source=source,
            ok=False,
            code="LUA_COMPILE_ERROR",
            error='[lua_run] Failed: Syntax Error: [string "lua_run"]:3: '
            "unexpected symbol near '='",
        ):
            result = self.runtime.execute_report("lua_run " + source)
        diagnostic = result["input_diagnostic"]
        self.assertIs(diagnostic["truncated"], False)
        self.assertEqual(diagnostic["location"], {"chunk": "lua_run", "line": 3})
        self.assertEqual(diagnostic["source_line"], "local = 3")
        self.assertIn("password=[redacted]", diagnostic["message"])
        self.assertNotIn("hunter2", diagnostic["message"])
        self.assertNotIn("input_diagnostic", result["report"].get("diagnostics", {}))

    def test_rejected_staged_file_points_at_its_source_artifact(self):
        source = 'return Package.Require("Server/Probe.lua")'
        with self.replay(
            source=source,
            ok=False,
            code="LUA_COMPILE_ERROR",
            error="[lua_run] Failed: Required Lua file could not compile: "
            "Server/Probe.lua",
        ):
            result = self.runtime.execute_report("lua_run " + source, package="vconfig")
        diagnostic = result["input_diagnostic"]
        self.assertIs(diagnostic["truncated"], False)
        self.assertEqual(diagnostic["artifact"], "Packages/vconfig/Server/Probe.lua")
        self.assertIn(
            "Staged source: Packages/vconfig/Server/Probe.lua", diagnostic["message"]
        )
        self.assertIn("Package.Require", diagnostic["message"])

    def test_runtime_failure_is_never_diagnosed_as_a_compile_rejection(self):
        source = "-- deliberate runtime failure\nerror('bad')\n"
        with self.replay(
            source=source,
            ok=False,
            code="LUA_RUNTIME_ERROR",
            error="[lua_run] Failed: Runtime Error: bad",
        ):
            result = self.runtime.execute_report("lua_run " + source)
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("input_diagnostic", result)

    def test_oversized_request_is_rejected_before_dispatch_with_transport_sizes(self):
        source = "\\" * 5000
        with patch.object(self.runtime, "execute") as execute:
            with self.assertRaises(InputValidationError) as failure:
                self.runtime.execute_report("lua_run " + source, package="vconfig")
        execute.assert_not_called()
        message = str(failure.exception)
        self.assertTrue(
            message.startswith("Encoded middleware diagnostic exceeds 9000 bytes:")
        )
        self.assertIn("18000 hex characters", message)
        self.assertIn("never dispatched", message)

    def test_fail_fast_wait_carries_the_truncation_diagnosis(self):
        cursor = self.runtime.checkpoint()
        self.append(
            ECHO_HEADER
            + ' [lua_run] Executing: return "abc\n'
            + ECHO_HEADER
            + ' [lua_run] Failed: Syntax Error: [string "lua_run"]:1: '
            "unfinished string near <eof>\n"
        )
        with self.assertRaises(MiddlewareRuntimeError) as failure:
            self.runtime.wait(
                "pattern",
                pattern="NEVER_EMITTED",
                cursor=cursor,
                timeout=0,
                fail_fast=True,
            )
        message = str(failure.exception)
        self.assertIn("LUA_COMPILE_ERROR (observed after command)", message)
        self.assertIn("diagnosis:", message)
        self.assertIn("truncated", message)
        self.assertIn("Received 11 bytes", message)


class CallableProbeTransportTests(ReplayFixture, support.SandboxTestCase):
    def test_callable_result_is_incomplete_not_a_passing_probe(self):
        source = 'return Package.LoadFile("Server/Probe.lua")'
        with self.replay(
            source=source,
            result="[lua_run] Result: function: 0x63f838e8eb20",
        ):
            result = self.runtime.execute_report("lua_run " + source, package="vconfig")
        # The correlated engine verdict is preserved verbatim ...
        self.assertEqual(result["status"], "completed")
        self.assertIs(result["report"]["ok"], True)
        # ... while the middleware verdict states the probe body never ran.
        self.assertIs(result["incomplete"], True)
        self.assertEqual(result["report"]["incomplete"], True)
        probe = result["probe"]
        self.assertEqual(probe["code"], "PROBE_RETURNED_CALLABLE")
        self.assertIs(probe["executed"], False)
        self.assertEqual(probe["artifact"], "Packages/vconfig/Server/Probe.lua")
        self.assertEqual(result["report"]["probe"], probe)
        self.assertIn("did not execute", probe["message"])

    def test_client_callable_reply_is_incomplete(self):
        source = 'return Package.Require("Client/Probe.lua")'

        def execute(command, **kwargs):
            cursor = self.runtime.checkpoint()
            encoded = command.split()[1]
            request = json.loads(bytes.fromhex(encoded))
            report = {
                "id": request["id"],
                "command": request["command"],
                "ok": True,
                "status": "completed",
                "output": "",
                "truncated": False,
                "clients": [{"player": 7, "ok": True, "output": "function: 0xabc"}],
            }
            self.append(
                ECHO_HEADER
                + f" COMMAND_END {request['id']} "
                + json.dumps(report, sort_keys=True)
                + "\n"
            )
            return cursor

        with patch.object(self.runtime, "execute", side_effect=execute):
            result = self.runtime.execute_report("client_lua_run 7 " + source)
        self.assertIs(result["incomplete"], True)
        self.assertEqual(result["probe"]["callable"], "function: 0xabc")

    def test_data_result_is_not_flagged_as_incomplete(self):
        source = "return 42"
        with self.replay(source=source, result="[lua_run] Result: 42"):
            result = self.runtime.execute_report("lua_run " + source)
        self.assertNotIn("incomplete", result)
        self.assertNotIn("probe", result)


class StandaloneDiagnosticOutputTests(unittest.TestCase):
    """The CLI surfaces both verdicts on stderr, never in command output."""

    def setUp(self):
        self.standalone = importlib.import_module("standalone")

    def report(self, result):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.standalone.report_result_diagnostics(result)
        return stdout.getvalue(), stderr.getvalue()

    def test_input_diagnostic_is_printed_for_a_rejected_source(self):
        message = "Lua rejected the submitted source: truncated; received 11 bytes"
        stdout, stderr = self.report({"input_diagnostic": {"message": message}})
        self.assertEqual(stdout, "")
        self.assertIn("[input diagnostic] " + message, stderr)

    def test_probe_warning_is_printed_for_an_unexecuted_probe(self):
        message = "The probe evaluated to a callable (function: 0x1) ..."
        stdout, stderr = self.report(
            {"probe": {"message": message}, "incomplete": True}
        )
        self.assertEqual(stdout, "")
        self.assertIn("[probe] " + message, stderr)

    def test_ordinary_results_are_silent(self):
        stdout, stderr = self.report({"status": "completed", "report": {"ok": True}})
        self.assertEqual((stdout, stderr), ("", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
