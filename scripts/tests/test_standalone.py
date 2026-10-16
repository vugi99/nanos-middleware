"""Regression coverage for standalone client defaults and owned-server routing."""

import importlib
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import support  # noqa: F401  (adds scripts/ to sys.path before imports)
import client
import read_logs
import server
import signals
import webui
from support import SandboxTestCase
from nanos_middleware import RuntimeError as MiddlewareRuntimeError


class ResolveClientConnectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.standalone = importlib.import_module("standalone")

    def test_uses_live_owned_server_when_endpoint_is_omitted(self):
        record = {"port": 7824}
        runtime = Mock()
        runtime.owned_server.return_value = record
        runtime.process_status.return_value = "alive"

        self.assertEqual(
            self.standalone.resolve_client_connect(None, runtime), "127.0.0.1:7824"
        )
        runtime.process_status.assert_called_once_with(record)

    def test_explicit_endpoint_takes_precedence(self):
        runtime = Mock()

        self.assertEqual(
            self.standalone.resolve_client_connect("192.0.2.1:9000", runtime),
            "192.0.2.1:9000",
        )
        runtime.owned_server.assert_not_called()

    def test_falls_back_when_no_live_owned_server_has_a_valid_port(self):
        cases = (
            (None, "dead"),
            ({"port": 7824}, "dead"),
            ({"port": "bad"}, "alive"),
            ({"port": 70000}, "alive"),
        )
        for record, status in cases:
            with self.subTest(record=record, status=status):
                runtime = Mock()
                runtime.owned_server.return_value = record
                runtime.process_status.return_value = status
                self.assertEqual(
                    self.standalone.resolve_client_connect(None, runtime),
                    "127.0.0.1:7777",
                )


class StandaloneClientStartTests(SandboxTestCase):
    def test_default_start_routes_to_owned_server_and_uses_light_timeout(self):
        standalone = importlib.import_module("standalone")
        runtime = Mock()
        runtime.context = SimpleNamespace(state_dir=Path(".logs/standalone"))
        runtime.owned_server.return_value = {"port": 7824}
        runtime.process_status.return_value = "alive"
        runtime.start_clients.return_value = [{"pid": 123}]

        patched_attributes = (
            (client, "start_client"),
            (client, "stop_clients"),
            (client, "client_status"),
            (client, "load_clients_state"),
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
        with ExitStack() as stack:
            for target, name in patched_attributes:
                stack.enter_context(patch.object(target, name))
            stack.enter_context(
                patch.object(standalone, "Runtime", return_value=runtime)
            )
            standalone.install()

            self.assertTrue(client.start_client())

        runtime.start_clients.assert_called_once_with(
            1,
            7824,
            True,
            1200,
            None,
            [],
            skip_steam_check=False,
        )


class StandaloneClientOutputTests(SandboxTestCase):
    """The read surface pages attributed output and never hides truncation."""

    def install(self, runtime):
        standalone = importlib.import_module("standalone")
        stack = self.enterContext(ExitStack())
        for module in (client, read_logs, server, signals, webui):
            for name, value in list(vars(module).items()):
                if callable(value):
                    stack.enter_context(patch.object(module, name, value))
        stack.enter_context(patch.object(standalone, "Runtime", return_value=runtime))
        standalone.install()
        return standalone

    def test_probe_page_reports_not_captured_text_and_a_continuation(self):
        import io as _io
        from contextlib import redirect_stderr, redirect_stdout

        runtime = Mock()
        runtime.context = SimpleNamespace(state_dir=Path(".logs/standalone"))
        runtime.client_probe_output.return_value = {
            "output": "player 7 value",
            "cursor": {
                "run_id": "run-a",
                "artifact": "probe-a.log",
                "inode": 1,
                "offset": 15,
            },
            "has_more": True,
            "truncation": {
                "any": True,
                "detail": "Truncated client entries were retained up to the transmitted bound.",
            },
            "not_captured": [
                "Client entry text beyond the bridge bound is not captured."
            ],
            "attribution": {"clients": [7], "per_client_evidence": True},
        }
        self.install(runtime)
        output, errors = _io.StringIO(), _io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertTrue(client.client_output(player=7, max_bytes=128))
        runtime.client_probe_output.assert_called_once_with(
            max_bytes=128, player=7, request_id=None
        )
        self.assertIn("player 7 value", output.getvalue())
        self.assertIn("transmitted bound", errors.getvalue())
        self.assertIn("not captured", errors.getvalue())
        self.assertIn("--cursor", errors.getvalue())

    def test_cursor_page_is_refused_for_a_different_client(self):
        import io as _io
        from contextlib import redirect_stdout

        runtime = Mock()
        runtime.context = SimpleNamespace(state_dir=Path(".logs/standalone"))
        runtime.read_client_output_page.return_value = {
            "output": "player 8 value",
            "attribution": {"clients": [8]},
        }
        self.install(runtime)
        cursor = (
            '{"run_id": "run-a", "artifact": "probe-a.log", "inode": 1, "offset": 0}'
        )
        output = _io.StringIO()
        with redirect_stdout(output):
            self.assertFalse(client.client_output(player=7, cursor=cursor))
        self.assertIn("does not describe client output for player 7", output.getvalue())
        self.assertNotIn("player 8 value", output.getvalue())

    def test_runtime_refusal_is_an_operator_error_not_a_traceback(self):
        import io as _io
        from contextlib import redirect_stdout

        runtime = Mock()
        runtime.context = SimpleNamespace(state_dir=Path(".logs/standalone"))
        runtime.client_probe_output.side_effect = MiddlewareRuntimeError(
            "No retained client output for that exact client identity in this session"
        )
        self.install(runtime)
        output = _io.StringIO()
        with redirect_stdout(output):
            self.assertFalse(client.client_output(player=7))
        self.assertIn("No retained client output", output.getvalue())

    def test_unreachable_runtime_is_reported_through_the_default_action(self):
        """The unbound binding and an idle real runtime both report an operator error.

        Without a patched runtime the standalone binding builds a real `Runtime`
        whose owned server may be absent (`No owned server run`) or may still be
        recorded by a preceding test. Either way the action must refuse with an
        operator-facing message instead of raising, so both wordings are accepted.
        """
        import io as _io
        from contextlib import redirect_stdout

        output = _io.StringIO()
        with redirect_stdout(output):
            self.assertFalse(client.client_output(player=7))
        reported = output.getvalue()
        self.assertTrue(
            "owning runtime context" in reported or "No owned server run" in reported,
            reported,
        )

    def test_json_page_is_machine_readable(self):
        import io as _io
        import json as _json
        from contextlib import redirect_stdout

        runtime = Mock()
        runtime.context = SimpleNamespace(state_dir=Path(".logs/standalone"))
        runtime.client_output_channel.return_value = {
            "output": "channel text",
            "entries": [],
            "cursor": None,
            "has_more": False,
        }
        self.install(runtime)
        output = _io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(client.client_output(channel=True, as_json=True))
        self.assertEqual(_json.loads(output.getvalue())["output"], "channel text")


if __name__ == "__main__":
    unittest.main()
