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
            "127.0.0.1:7824",
            [],
            skip_steam_check=False,
        )


if __name__ == "__main__":
    unittest.main()
