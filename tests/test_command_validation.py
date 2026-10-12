"""The public local-validation exception must never describe dispatched failures."""

import unittest
from unittest.mock import patch

from nanos_middleware import InputValidationError, Runtime
from nanos_middleware.commands import diagnostic_request, parse_report


class CommandValidationTests(unittest.TestCase):
    def test_invalid_requests_are_typed_before_dispatch(self):
        runtime = object.__new__(Runtime)
        with patch.object(runtime, "execute") as execute:
            for command, options in (
                ("", {}),
                ("lua_run " + "x" * 8193, {}),
                ("lua_run " + "\\" * 5000, {}),
                ("lua_run return true", {"package": " "}),
                ("lua_run return true", {"package": "é" * 129}),
                ("players", {"package": "base"}),
                ("players", {"required_outcome": "complete"}),
            ):
                with self.subTest(command=command[:30], options=options):
                    with self.assertRaises(InputValidationError):
                        runtime.execute_report(command, **options)
                    execute.assert_not_called()

    def test_bad_post_dispatch_report_is_not_a_local_input_error(self):
        request = diagnostic_request("lua_run return true")
        with self.assertRaises(ValueError) as failure:
            parse_report("invalid completion", request)
        self.assertNotIsInstance(failure.exception, InputValidationError)

    def test_selector_and_defaults_preserve_diagnostic_correlation(self):
        for command in ("lua_run return true", "client_lua_run all return true"):
            request = diagnostic_request(command, package="base")
            self.assertEqual(request["package"], "base")
            self.assertEqual(len(request["id"]), 32)
            self.assertNotIn("package", diagnostic_request(command))

    def test_diagnostic_size_limits_and_staged_probe_command(self):
        req = diagnostic_request("lua_run " + "a" * 8192)
        self.assertIsNotNone(req)
        self.assertEqual(len(req["args"][0].encode("utf-8")), 8192)

        with self.assertRaisesRegex(
            InputValidationError, "Middleware diagnostic arguments exceed 8192 bytes"
        ):
            diagnostic_request("lua_run " + "a" * 8193)

        staged_cmd = 'lua_run Package.Require("Server/Probe.lua")'
        staged_req = diagnostic_request(staged_cmd, package="my-package")
        self.assertIsNotNone(staged_req)
        self.assertEqual(staged_req["package"], "my-package")
        self.assertEqual(staged_req["args"], ['Package.Require("Server/Probe.lua")'])
