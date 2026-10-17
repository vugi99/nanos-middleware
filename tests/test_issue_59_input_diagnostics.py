"""Issue #59: actionable size-limit, truncation and callable-probe diagnostics.

The observation behind the issue: a long JSON-embedded snippet failed with a
bare ``unfinished string near <eof>`` and the operator had to decode the command
payload to discover that the *input* was truncated. These tests pin the
diagnosis contract of the local size limits, of a parse rejection, and of a
probe whose evaluated value is a callable that was never called.
"""

import json
import re
import unittest

from nanos_middleware import InputValidationError
from nanos_middleware.commands import (
    DIAGNOSTIC_ARGUMENT_LIMIT,
    DIAGNOSTIC_HEX_LIMIT,
    DIAGNOSTIC_REQUEST_LIMIT,
    argument_limit_error,
    compile_diagnostic,
    diagnostic_request,
    echoed_source,
    encoded_limit_error,
    probe_diagnostic,
    redacted_excerpt,
    returned_callable,
    source_location,
    staged_artifact,
)


class RequestShapeTests(unittest.TestCase):
    """Multiline and quoted snippets reach the bridge without rewriting."""

    def test_multiline_and_quoted_sources_are_preserved_verbatim(self):
        source = 'local s = [[a "b" ]] .. "\\n"\nlocal t = \'c\'\nreturn s, t'
        request = diagnostic_request("lua_run " + source)
        self.assertEqual(request["args"], [source])
        self.assertIn("\n", request["args"][0])
        self.assertEqual(json.loads(json.dumps(request))["args"], [source])
        client = diagnostic_request("client_lua_run all " + source)
        self.assertEqual(client["args"], ["all", source])

    def test_staged_probe_keeps_its_package_selector(self):
        request = diagnostic_request(
            'lua_run return Package.Require("Server/Probe.lua")', package="vconfig"
        )
        self.assertEqual(request["package"], "vconfig")
        self.assertEqual(staged_artifact(request["args"][0]), "Server/Probe.lua")
        self.assertIsNone(staged_artifact("return 1"))


class LimitDiagnosticTests(unittest.TestCase):
    """A local limit rejection names the received size, the limit and a cut."""

    def test_argument_limit_reports_received_bytes_limit_and_cut_position(self):
        source = "return 1\n" + "x" * DIAGNOSTIC_ARGUMENT_LIMIT
        with self.assertRaises(InputValidationError) as failure:
            diagnostic_request("lua_run " + source)
        message = str(failure.exception)
        self.assertTrue(
            message.startswith(
                "Middleware diagnostic arguments exceed 8192 bytes: received"
            )
        )
        self.assertIn(f"received {len(source)} bytes across 1 argument(s)", message)
        self.assertIn(f"limit {DIAGNOSTIC_ARGUMENT_LIMIT} UTF-8 bytes", message)
        # The limit falls inside the second line, after the 9-byte first line.
        self.assertIn("Cut point: line 2 column 8184", message)
        self.assertIn("was cut mid-construct", message)
        self.assertIn("never dispatched", message)
        self.assertIn('Package.Require("Server/Probe.lua")', message)

    def test_encoded_limit_reports_transport_sizes_and_never_invents_a_cut(self):
        # JSON escaping doubles every backslash, so 4800 of them overflow the
        # 9000-byte encoded bound while the evaluated source stays under 8192.
        source = 'return Package.LoadFile("Server/Probe.lua")' + "\\" * 4800
        encoded = (
            json.dumps(
                {"id": "a" * 32, "command": "lua_run", "args": [source]},
                separators=(",", ":"),
                ensure_ascii=False,
            )
            .encode("utf-8")
            .hex()
        )
        self.assertGreater(len(encoded), DIAGNOSTIC_HEX_LIMIT)
        with self.assertRaises(InputValidationError) as failure:
            raise encoded_limit_error(
                [source], len(encoded) // 2, len(encoded), package="vconfig"
            )
        message = str(failure.exception)
        self.assertTrue(
            message.startswith("Encoded middleware diagnostic exceeds 9000 bytes:")
        )
        self.assertIn(f"{len(encoded)} hex characters", message)
        self.assertIn(f"limit {DIAGNOSTIC_HEX_LIMIT} hex characters", message)
        self.assertIn(f"/ {DIAGNOSTIC_REQUEST_LIMIT} bytes", message)
        self.assertIn(f"{len(source)} bytes across 1 argument(s)", message)
        self.assertIn("never dispatched", message)
        self.assertNotIn("Cut point", message)
        self.assertIn("Packages/vconfig/Server/Probe.lua", message)

    def test_unknown_arguments_fall_back_to_the_bare_contract(self):
        with self.assertRaisesRegex(
            InputValidationError, "Middleware diagnostic arguments exceed 8192 bytes"
        ):
            raise argument_limit_error([""])


class CompileDiagnosticTests(unittest.TestCase):
    """Truncation is diagnosed as truncation; syntax keeps its location."""

    def test_end_of_input_is_truncation_with_received_bytes_and_limit(self):
        source = 'return "abc'
        diagnostic = compile_diagnostic(
            'Syntax Error: [string "lua_run"]:1: unfinished string near <eof>',
            source=source,
        )
        self.assertEqual(diagnostic["code"], "LUA_INPUT_TRUNCATED")
        self.assertIs(diagnostic["truncated"], True)
        self.assertEqual(diagnostic["received_bytes"], len(source))
        self.assertEqual(diagnostic["submitted_bytes"], len(source))
        self.assertEqual(diagnostic["limit"], DIAGNOSTIC_ARGUMENT_LIMIT)
        self.assertIn(f"Received {len(source)} bytes", diagnostic["message"])
        self.assertIn(f"limit {DIAGNOSTIC_ARGUMENT_LIMIT}", diagnostic["message"])
        self.assertIn(
            "truncation diagnosis, not a bare syntax error", diagnostic["message"]
        )
        # The bare parser message stays evidence, never the operator-facing text.
        self.assertNotIn("near <eof>", diagnostic["message"])
        self.assertIn("unfinished string", diagnostic["engine_error"])

    def test_a_short_engine_echo_proves_transport_truncation(self):
        submitted = 'return 1\nlocal marker = "' + "y" * 200 + '"'
        echoed = submitted[:60]
        diagnostic = compile_diagnostic(
            'Syntax Error: [string "lua_run"]:2: unfinished string near <eof>',
            source=submitted,
            received=len(echoed),
        )
        self.assertIs(diagnostic["truncated"], True)
        self.assertEqual(diagnostic["received_bytes"], len(echoed))
        self.assertEqual(diagnostic["submitted_bytes"], len(submitted))
        self.assertIn("truncated in transport", diagnostic["message"])
        self.assertIn(
            f"Received {len(echoed)} bytes of {len(submitted)} submitted",
            diagnostic["message"],
        )

    def test_invalid_syntax_keeps_its_line_and_redacts_the_source(self):
        source = 'local ok = 1\nlocal password = "hunter2"\nlocal = 3\n'
        diagnostic = compile_diagnostic(
            "Syntax Error: [string \"lua_run\"]:3: unexpected symbol near '='",
            source=source,
        )
        self.assertEqual(diagnostic["code"], "LUA_SYNTAX_ERROR")
        self.assertIs(diagnostic["truncated"], False)
        self.assertEqual(diagnostic["location"], {"chunk": "lua_run", "line": 3})
        self.assertEqual(diagnostic["source_line"], "local = 3")
        self.assertIn("Source location: line 3", diagnostic["message"])
        self.assertIn("password=[redacted]", diagnostic["message"])
        self.assertNotIn("hunter2", diagnostic["message"])

    def test_a_rejection_without_a_source_still_names_the_limit(self):
        diagnostic = compile_diagnostic(
            "SCRIPT ERROR: [lua_run] Failed: Required Lua file could not compile: "
            "Server/Probe.lua"
        )
        self.assertIsNone(diagnostic["received_bytes"])
        self.assertIn(f"limit {DIAGNOSTIC_ARGUMENT_LIMIT}", diagnostic["message"])
        self.assertNotIn("Cut point", diagnostic["message"])

    def test_source_location_is_one_based_and_multibyte_safe(self):
        self.assertEqual(
            source_location("a\nbb\nccc", 0), {"byte": 0, "line": 1, "column": 1}
        )
        self.assertEqual(
            source_location("a\nbb\nccc", 3), {"byte": 3, "line": 2, "column": 2}
        )
        self.assertEqual(
            source_location("é\nx", len("é\n".encode("utf-8"))),
            {"byte": 3, "line": 2, "column": 1},
        )


class ExcerptTests(unittest.TestCase):
    """Excerpts stay bounded and never quote a credential."""

    def test_excerpt_is_bounded_and_redacts_secret_values(self):
        excerpt = redacted_excerpt("token=abc123 " + "z" * 400, 60)
        self.assertLessEqual(len(excerpt), 60)
        self.assertIn("token=[redacted]", excerpt)
        self.assertNotIn("abc123", excerpt)
        self.assertIn(" ... ", excerpt)

    def test_excerpt_escapes_line_breaks_into_one_message(self):
        self.assertEqual(redacted_excerpt("a\nb\tc"), "a\\nb\\tc")
        self.assertNotIn("\n", redacted_excerpt("x\n" * 200))


class CallableProbeTests(unittest.TestCase):
    """A callable result is an unexecuted probe, not a completed one."""

    def test_lua_run_callable_is_reported_with_the_second_call_contract(self):
        output = (
            '[lua_run] Executing: return Package.LoadFile("Server/Probe.lua")\n'
            "[lua_run] Result: function: 0x63f838e8eb20"
        )
        self.assertEqual(returned_callable(output), "function: 0x63f838e8eb20")
        diagnostic = probe_diagnostic(
            output,
            source='return Package.LoadFile("Server/Probe.lua")',
            package="vconfig",
        )
        self.assertEqual(diagnostic["code"], "PROBE_RETURNED_CALLABLE")
        self.assertIs(diagnostic["executed"], False)
        self.assertEqual(diagnostic["artifact"], "Packages/vconfig/Server/Probe.lua")
        self.assertIn("compiles the file and returns its chunk", diagnostic["message"])
        self.assertIn(
            'Package.LoadFile("Packages/vconfig/Server/Probe.lua")()',
            diagnostic["message"],
        )
        self.assertIn("returns a function, call that too", diagnostic["message"])
        self.assertIn("incomplete", diagnostic["message"])

    def test_client_reply_callable_is_recognized_from_the_bare_value(self):
        self.assertEqual(returned_callable("function: 0xabc"), "function: 0xabc")
        diagnostic = probe_diagnostic(
            "function: 0xabc", source='return Package.Require("Client/Probe.lua")'
        )
        self.assertIsNotNone(diagnostic)
        self.assertEqual(diagnostic["artifact"], "Packages/Client/Probe.lua")

    def test_ordinary_results_and_echoed_source_are_never_flagged(self):
        for text in (
            "[lua_run] Result: OK (No return value)",
            "[lua_run] Result: 42",
            '[lua_run] Result: { ["f"] = function: 0x1 }',
            '[lua_run] Executing: print("Result: function: 0xdead")',
            "[lua_run] Result: table: 0x1234",
            '{"ok":true}',
        ):
            with self.subTest(text=text):
                self.assertIsNone(returned_callable(text))
                self.assertIsNone(probe_diagnostic(text, source="return 1"))

    def test_dump_table_callable_result_is_recognized(self):
        self.assertEqual(
            returned_callable("[dump_table] Result: function: 0x1 (type: function)"),
            "function: 0x1 (type: function)",
        )


class EchoedSourceTests(unittest.TestCase):
    """The engine echo is the evidence for what the engine actually received."""

    def test_table_keys_are_part_of_the_received_source(self):
        source = 'local t = {\n["READY"] = true\n}\nreturn t'
        output = (
            "2026-10-17 00:44:04 SCRIPT [middleware] [lua_run] Executing: "
            + source
            + "\n2026-10-17 00:44:05 SCRIPT [middleware] [lua_run] Result: table: 0x1\n"
        )
        self.assertEqual(echoed_source(output), source)

    def test_multiline_echo_is_reassembled_until_the_next_log_record(self):
        output = (
            "2026-10-16 16:34:10  SCRIPT  [middleware] COMMAND_BEGIN aaaa lua_run\n"
            "2026-10-16 16:34:10  SCRIPT  [middleware] [lua_run] Executing: local a = 1\n"
            "local b = 2\n"
            "2026-10-16 16:34:11  SCRIPT  [middleware] [lua_run] Result: 3\n"
        )
        self.assertEqual(echoed_source(output), "local a = 1\nlocal b = 2")

    def test_console_hex_echo_and_empty_output_are_not_source_echoes(self):
        self.assertIsNone(
            echoed_source(
                "2026-10-16 16:34:10    INFO  CONSOLE: 'middleware_command 7b22'.\n"
            )
        )
        self.assertIsNone(echoed_source(""))
        self.assertIsNone(echoed_source(None))

    def test_incomplete_line_is_regex_escaped_in_the_limit_message(self):
        with self.assertRaises(InputValidationError) as failure:
            raise argument_limit_error(["lua_run " + "]" * DIAGNOSTIC_ARGUMENT_LIMIT])
        self.assertTrue(
            re.search(r"received \d+ bytes", str(failure.exception)),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
