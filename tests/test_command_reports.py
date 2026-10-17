import json
import unittest
from unittest.mock import patch

from nanos_middleware.commands import diagnostic_request, parse_report
from nanos_middleware.runtime import Runtime


class CommandReportTests(unittest.TestCase):
    def test_lua_source_and_target_are_preserved(self):
        source = 'local x = "a b"\nreturn x'
        self.assertEqual(diagnostic_request("lua_run " + source)["args"], [source])
        self.assertEqual(
            diagnostic_request("client_lua_run all " + source)["args"], ["all", source]
        )
        self.assertEqual(
            diagnostic_request("client_lua_run 7 return 4")["args"], ["7", "return 4"]
        )
        self.assertIsNone(diagnostic_request("package reload all"))
        with self.assertRaises(ValueError):
            diagnostic_request("lua_run " + "é" * 4097)

    def test_completion_requires_matching_nonce_and_consistent_status(self):
        request = diagnostic_request("lua_run return 4")
        result = dict(
            id=request["id"],
            command="lua_run",
            ok=False,
            status="failed",
            code="LUA_COMPILE_ERROR",
            error="Lua error",
        )
        output = (
            "\x1b[31mCOMMAND_END "
            + request["id"]
            + " "
            + json.dumps(result)
            + "\x1b[0m"
        )
        self.assertEqual(parse_report(output, request), result)
        with self.assertRaises(ValueError):
            parse_report(output, dict(request, id="f" * 32))
        result["status"] = "completed"
        with self.assertRaises(ValueError):
            parse_report(
                "COMMAND_END " + request["id"] + " " + json.dumps(result), request
            )

    def test_runtime_awaits_exact_completion_and_preserves_failure(self):
        for code, source in (
            ("LUA_COMPILE_ERROR", "local ="),
            ("LUA_RUNTIME_ERROR", "error('bad')"),
        ):
            with self.subTest(code=code):
                self.assert_failed_report(code, source)

    def assert_failed_report(self, code, source):
        runtime = object.__new__(Runtime)
        request = dict(id="a" * 32, command="lua_run", args=[source])
        report = dict(
            id=request["id"], command="lua_run", ok=False, status="failed", code=code
        )
        cursor = {"offset": 100}
        output = "COMMAND_END " + request["id"] + " " + json.dumps(report)
        self.assertEqual(parse_report(output, request), report)
        with (
            patch("nanos_middleware.commands.diagnostic_request", return_value=request),
            patch.object(runtime, "execute", return_value=cursor) as execute,
            patch.object(
                runtime, "wait", side_effect=[{}, AssertionError("success wait")]
            ) as wait,
            patch.object(
                runtime,
                "logs",
                return_value=output,
            ),
        ):
            result = runtime.execute_report(
                "lua_run " + source, wait_for="success", required_outcome="complete"
            )
        self.assertEqual(result["status"], "failed")
        # Every field of the correlated reply is preserved verbatim; the
        # middleware only adds its own `input_diagnostic` beside them.
        for key, value in report.items():
            self.assertEqual(result["report"][key], value)
        self.assertEqual(result["report"]["code"], code)
        self.assertEqual(result["report"]["id"], request["id"])
        self.assertEqual(wait.call_count, 1)
        self.assertEqual(
            wait.call_args.kwargs["pattern"], "COMMAND_END " + request["id"] + " "
        )
        self.assertEqual(wait.call_args.kwargs["cursor"], cursor)
        encoded = execute.call_args.args[0].split()[1]
        self.assertEqual(json.loads(bytes.fromhex(encoded)), request)

    def test_native_dispatch_and_wait_timeout_are_honest(self):
        runtime = object.__new__(Runtime)
        with (
            patch.object(runtime, "execute", return_value={"offset": 8}),
            patch.object(runtime, "logs", return_value=""),
            patch.object(runtime, "wait", side_effect=TimeoutError("no result")),
        ):
            self.assertEqual(
                runtime.execute_report("package reload all")["status"], "sent"
            )
            with self.assertRaises(TimeoutError):
                runtime.execute_report("lua_run return 1")


class ClientDiagnosticTests(unittest.TestCase):
    def run_client(self, roster, *, truncated=False, timeout=False):
        runtime = object.__new__(Runtime)
        dispatched = []
        active = {}

        def execute(command):
            request = json.loads(bytes.fromhex(command.split()[1]))
            active.clear()
            active.update(request)
            dispatched.append(request)
            return {"offset": len(dispatched)}

        def logs(*args, **kwargs):
            result = dict(
                id=active["id"],
                command=active["command"],
                ok=True,
                status="completed",
                output=roster,
                truncated=truncated,
            )
            return "COMMAND_END " + active["id"] + " " + json.dumps(result)

        def wait(*args, **kwargs):
            if timeout and active["command"] == "client_lua_run":
                raise TimeoutError("missing correlated reply")
            return {}

        with (
            patch.object(runtime, "execute", side_effect=execute),
            patch.object(runtime, "logs", side_effect=logs),
            patch.object(runtime, "wait", side_effect=wait),
            patch.object(
                runtime,
                "signals",
                return_value={"clients_ready": 1, "client_errors": []},
            ),
        ):
            if timeout:
                with self.assertRaises(TimeoutError) as error:
                    runtime.execute_report("client_lua_run 7 return 1")
                self.assertIn('"clients_ready": 1', str(error.exception))
                self.assertIn("missing correlated reply", str(error.exception))
                return None, dispatched
            return runtime.execute_report("client_lua_run 7 return 1"), dispatched

    def test_missing_target_fails_before_client_dispatch_with_current_names(self):
        result, requests = self.run_client(
            "=== Connected Players (1) ===\n  - ID: 8 | Name: current | Ping: 0 ms | Char Loc: None"
        )
        self.assertEqual(result["report"]["code"], "PLAYER_NOT_CONNECTED")
        self.assertIn("8: current", result["output"])
        self.assertEqual([r["command"] for r in requests], ["list_players"])

    def test_complete_roster_permits_target_and_truncated_roster_is_not_absence(self):
        for roster, truncated in (
            (
                "=== Connected Players (1) ===\n  - ID: 7 | Name: current | Ping: 0 ms | Char Loc: None",
                False,
            ),
            ("=== Connected Players (2) ===", True),
        ):
            result, requests = self.run_client(roster, truncated=truncated)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(
                [r["command"] for r in requests], ["list_players", "client_lua_run"]
            )

    def test_timeout_keeps_failure_and_attaches_health_without_retry(self):
        _, requests = self.run_client(
            "=== Connected Players (1) ===\n  - ID: 7 | Name: current | Ping: 0 ms | Char Loc: None",
            timeout=True,
        )
        self.assertEqual(
            [r["command"] for r in requests], ["list_players", "client_lua_run"]
        )

    def test_fresh_heartbeats_do_not_hide_the_last_client_error(self):
        runtime = object.__new__(Runtime)
        output = "S_ERR client error\n" + "Heartbeat age=1\n" * 20
        with (
            patch.object(runtime, "signals", return_value={"clients_ready": 1}),
            patch.object(runtime, "logs", return_value=output),
        ):
            snapshot = runtime._client_diagnostic_snapshot(None)
        self.assertEqual(snapshot["recent_diagnostics"], ["S_ERR client error"])
        self.assertEqual(len(snapshot["recent_heartbeats"]), 16)


class ClientOutputRetentionFallbackTests(unittest.TestCase):
    """Retention is diagnostic: it never replaces the correlated reply."""

    def test_unavailable_retention_keeps_the_correlated_reply_intact(self):
        runtime = object.__new__(Runtime)
        request = {
            "id": "a" * 32,
            "command": "client_lua_run",
            "args": ["all", "return 1"],
        }
        report = {
            "id": request["id"],
            "command": "client_lua_run",
            "ok": True,
            "status": "completed",
            "output": "command output",
            "truncated": False,
            "clients": [{"player": 7, "ok": True, "output": "value"}],
        }
        with (
            patch("nanos_middleware.commands.diagnostic_request", return_value=request),
            patch.object(runtime, "execute", return_value={"offset": 4}),
            patch.object(
                runtime,
                "logs",
                return_value="COMMAND_END " + request["id"] + " " + json.dumps(report),
            ),
            patch.object(runtime, "wait", return_value={}),
        ):
            result = runtime.execute_report("client_lua_run all return 1")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            result["report"]["clients"],
            [{"player": 7, "ok": True, "output": "value"}],
        )
        self.assertNotIn("client_output", result)
