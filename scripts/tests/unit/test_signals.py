#!/usr/bin/env python3
"""Unit tests for signals.py (log parsing, conditions, waiting)."""

import io
import json
import os
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import support  # noqa: F401  (adds scripts/ to sys.path)
import signals
from support import (
    SandboxTestCase,
    sample_log_lines,
    write_server_log,
    write_state_file,
)


class ParseSignalsTests(SandboxTestCase):
    def test_full_session_parse(self):
        log_path = write_server_log(self._sandbox_dir, sample_log_lines())
        parsed = signals.parse_signals(log_path)
        self.assertTrue(parsed["server_started"])
        self.assertTrue(parsed["steam_connected"])
        self.assertTrue(parsed["server_ready"])
        self.assertEqual(parsed["clients_connected"], 1)  # Bob still connected
        self.assertEqual(parsed["connections_total"], 2)
        self.assertEqual(parsed["connected_players"], ["Bob"])
        self.assertEqual(parsed["last_connected_player"], "Bob")
        self.assertEqual(parsed["server_started_at"], "2026-08-13 10:00:01")
        self.assertEqual(parsed["steam_connected_at"], "2026-08-13 10:00:02")
        self.assertFalse(parsed["offline_mode"])

    def test_offline_mode_makes_ready_without_steam(self):
        write_state_file(self._sandbox_dir, {"offline": True})
        log_path = write_server_log(self._sandbox_dir, ["SUCCESS  Server started!"])
        parsed = signals.parse_signals(log_path)
        self.assertTrue(parsed["server_started"])
        self.assertFalse(parsed["steam_connected"])
        self.assertTrue(parsed["server_ready"])
        self.assertTrue(parsed["offline_mode"])

    def test_reconnect_roster_math(self):
        lines = [
            "Player 'Alice' has connected!",
            "Player 'Alice' has disconnected.",
            "Player 'Alice' has connected!",
            "Player 'Bob' has connected!",
        ]
        parsed = signals.parse_signals(write_server_log(self._sandbox_dir, lines))
        self.assertEqual(parsed["connections_total"], 3)
        self.assertEqual(parsed["clients_connected"], 2)
        self.assertCountEqual(parsed["connected_players"], ["Alice", "Bob"])

    def test_unreadable_log_returns_error(self):
        parsed = signals.parse_signals(os.path.join(self._sandbox_dir, "missing.log"))
        self.assertIn("error", parsed)
        self.assertIn("Failed to read server log", parsed["error"])

    def test_client_ready_roster(self):
        lines = [
            "[middleware] Player ready: Alice (ID: 1)",
            "[middleware] Player ready: Bob (ID: 2)",
            "Player 'Alice' has disconnected.",
        ]
        parsed = signals.parse_signals(write_server_log(self._sandbox_dir, lines))
        self.assertEqual(parsed["clients_ready"], 1)  # Bob still ready
        self.assertEqual(parsed["clients_ready_total"], 2)
        self.assertEqual(parsed["ready_players"], ["Bob"])

    def test_client_ready_idempotent_per_player(self):
        lines = [
            "[middleware] Player ready: Alice (ID: 1)",
            "[middleware] Player ready: Alice (ID: 1)",
        ]
        parsed = signals.parse_signals(write_server_log(self._sandbox_dir, lines))
        self.assertEqual(parsed["clients_ready"], 1)
        self.assertEqual(parsed["clients_ready_total"], 2)

    def test_same_name_clients_both_count_ready(self):
        lines = [
            "[middleware] Player ready: Voltaism (ID: 1)",
            "[middleware] Player ready: Voltaism (ID: 2)",
        ]
        parsed = signals.parse_signals(write_server_log(self._sandbox_dir, lines))
        self.assertEqual(parsed["clients_ready"], 2)
        self.assertEqual(parsed["ready_players"], ["Voltaism", "Voltaism"])

    def test_same_name_clients_ready_survives_partial_disconnect(self):
        lines = [
            "[middleware] Player ready: Voltaism (ID: 1)",
            "[middleware] Player ready: Voltaism (ID: 2)",
            "Player 'Voltaism' has disconnected.",
        ]
        parsed = signals.parse_signals(write_server_log(self._sandbox_dir, lines))
        self.assertEqual(parsed["clients_ready"], 1)
        self.assertEqual(parsed["ready_players"], ["Voltaism"])

    def test_same_name_clients_ready_zeroed_on_full_disconnect(self):
        lines = [
            "[middleware] Player ready: Voltaism (ID: 1)",
            "[middleware] Player ready: Voltaism (ID: 2)",
            "Player 'Voltaism' has disconnected.",
            "Player 'Voltaism' has disconnected.",
        ]
        parsed = signals.parse_signals(write_server_log(self._sandbox_dir, lines))
        self.assertEqual(parsed["clients_ready"], 0)
        self.assertEqual(parsed["ready_players"], [])

    def test_same_name_ready_idempotent_across_reload(self):
        lines = [
            "[middleware] Player ready: Voltaism (ID: 1)",
            "[middleware] Player ready: Voltaism (ID: 2)",
            "[middleware] Player ready: Voltaism (ID: 1)",
            "[middleware] Player ready: Voltaism (ID: 2)",
        ]
        parsed = signals.parse_signals(write_server_log(self._sandbox_dir, lines))
        self.assertEqual(parsed["clients_ready"], 2)
        self.assertEqual(parsed["clients_ready_total"], 4)

    def test_same_name_connected_clients_count_and_list(self):
        lines = [
            "Player 'Voltaism' has connected!",
            "Player 'Voltaism' has connected!",
        ]
        parsed = signals.parse_signals(write_server_log(self._sandbox_dir, lines))
        self.assertEqual(parsed["clients_connected"], 2)
        self.assertEqual(parsed["connected_players"], ["Voltaism", "Voltaism"])


class SessionLogPathTests(SandboxTestCase):
    def test_stdout_log_preferred(self):
        write_server_log(self._sandbox_dir, ["x"])
        path, status = signals.get_session_log_path()
        self.assertEqual(status, "active output")
        self.assertTrue(path.endswith("server_stdout.log"))

    def test_core_log_fallback(self):
        os.makedirs(".logs", exist_ok=True)
        with open(".logs/NanosWorldCore.log", "w") as f:
            f.write("x")
        path, status = signals.get_session_log_path()
        self.assertEqual(status, "active core log")

    def test_missing_log(self):
        path, status = signals.get_session_log_path()
        self.assertIsNone(path)
        self.assertIn("No current-session server log", status)


class IsOfflineModeTests(SandboxTestCase):
    def test_true(self):
        write_state_file(self._sandbox_dir, {"offline": True})
        self.assertTrue(signals.is_offline_mode())

    def test_false(self):
        write_state_file(self._sandbox_dir, {"offline": False})
        self.assertFalse(signals.is_offline_mode())

    def test_missing_state_file(self):
        self.assertFalse(signals.is_offline_mode())


class CollectSignalsTests(SandboxTestCase):
    def test_server_not_running_writes_state(self):
        with patch("signals.is_server_running", return_value=False):
            state = signals.collect_signals()
        self.assertFalse(state["server_running"])
        with open(signals.SIGNALS_FILE) as f:
            saved = json.load(f)
        self.assertFalse(saved["server_running"])

    def test_server_running_with_log(self):
        write_server_log(self._sandbox_dir, sample_log_lines())
        with patch("signals.is_server_running", return_value=True):
            state = signals.collect_signals()
        self.assertTrue(state["server_running"])
        self.assertTrue(state["server_started"])
        self.assertTrue(state["server_ready"])
        self.assertTrue(os.path.exists(signals.SIGNALS_FILE))


class CheckConditionsTests(unittest.TestCase):
    def _base(self, **overrides):
        state = {
            "server_started": False,
            "steam_connected": False,
            "server_ready": False,
            "clients_connected": 0,
            "connections_total": 0,
        }
        state.update(overrides)
        return state

    def test_all_satisfied(self):
        state = self._base(
            server_started=True,
            steam_connected=True,
            server_ready=True,
            clients_connected=2,
            connections_total=2,
        )
        flags = {
            "server_started": True,
            "steam_connected": True,
            "server_ready": True,
            "client_connected": True,
            "client_disconnected": False,
        }
        ok, pending = signals.check_conditions(state, flags, 1)
        self.assertTrue(ok)
        self.assertEqual(pending, [])

    def test_client_count_not_met(self):
        ok, pending = signals.check_conditions(self._base(clients_connected=1), {"client_connected": True}, 2)
        self.assertFalse(ok)
        self.assertIn("client_connected (need 2", pending[0])

    def test_client_ready_count_not_met(self):
        ok, pending = signals.check_conditions(self._base(clients_ready=1), {"client_ready": True}, 2)
        self.assertFalse(ok)
        self.assertIn("client_ready (need 2", pending[0])

    def test_client_disconnected_pending_when_connected(self):
        ok, pending = signals.check_conditions(self._base(clients_connected=1), {"client_disconnected": True}, 1)
        self.assertFalse(ok)
        self.assertIn("client_disconnected", pending[0])

    def test_client_disconnected_pending_without_any_connection(self):
        ok, pending = signals.check_conditions(self._base(), {"client_disconnected": True}, 1)
        self.assertFalse(ok)
        self.assertIn("no client has connected", pending[0])


class WaitForTests(unittest.TestCase):
    @staticmethod
    def _full_state(**overrides):
        """A complete collect_signals()-shaped state dict (format_state-safe)."""
        state = {
            "server_running": True,
            "log_path": "/tmp/x",
            "offline_mode": False,
            "server_started": False,
            "server_started_at": None,
            "steam_connected": False,
            "steam_connected_at": None,
            "server_ready": False,
            "clients_connected": 0,
            "connections_total": 0,
            "clients_connected_at": None,
            "last_connected_player": None,
            "connected_players": [],
        }
        state.update(overrides)
        return state

    def test_usage_error_without_flags(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(signals.wait_for({}, 1, 5), 2)

    def test_error_when_server_not_running(self):
        with patch("signals.is_server_running", return_value=False):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(signals.wait_for({"server_ready": True}, 1, 5), 1)

    def test_satisfied_immediately(self):
        satisfied = self._full_state(
            server_started=True, steam_connected=True, server_ready=True
        )
        with patch("signals.is_server_running", return_value=True):
            with patch("signals.collect_signals", return_value=satisfied):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(signals.wait_for({"server_ready": True}, 1, 5), 0)

    def test_timeout_returns_one(self):
        unsatisfied = self._full_state()
        with patch("signals.is_server_running", return_value=True):
            with patch("signals.collect_signals", return_value=unsatisfied):
                with patch("signals.time.sleep", lambda s: None):
                    with patch("signals.time.time", side_effect=[100.0, 100.0, 101.0]):
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(signals.wait_for({"server_ready": True}, 1, 1), 1)


class FormatStateTests(unittest.TestCase):
    def test_key_lines(self):
        state = {
            "server_running": True,
            "log_path": "/tmp/x",
            "offline_mode": False,
            "server_started": True,
            "server_started_at": "2026-08-13 10:00:01",
            "steam_connected": False,
            "steam_connected_at": None,
            "server_ready": False,
            "clients_connected": 2,
            "clients_connected_at": None,
            "connected_players": ["A", "B"],
            "last_connected_player": "B",
            "connections_total": 3,
        }
        text = signals.format_state(state)
        self.assertIn("Server process: RUNNING", text)
        self.assertIn("server_ready:        NO", text)
        self.assertIn("clients_connected:   2", text)
        self.assertIn("(A, B)", text)
        self.assertIn("connections_total:    3", text)

    def test_error_state(self):
        text = signals.format_state({"error": "boom"})
        self.assertIn("Error: boom", text)


if __name__ == "__main__":
    unittest.main()

class ReadinessMigrationTests(SandboxTestCase):
    def test_reload_reset_requires_new_handshake(self):
        path = write_server_log(self._sandbox_dir, [
            "Player 'Alice' has connected!",
            "[middleware] Player ready: Alice (ID: 1)",
            "[middleware] Readiness reset",
        ])
        self.assertEqual(signals.parse_signals(path)['clients_ready'], 0)
        with open(path, 'a') as log:
            log.write('[middleware] Player ready: Alice (ID: 1)\n')
        self.assertEqual(signals.parse_signals(path)['clients_ready'], 1)

    def test_agent_tools_does_not_provide_readiness(self):
        path = write_server_log(self._sandbox_dir, ["[agent-tools] Player ready: Alice (ID: 1)"])
        self.assertEqual(signals.parse_signals(path)['clients_ready'], 0)

class ClientFailureTests(SandboxTestCase):
    def test_failures_precede_stale_ready_success(self):
        for code in ('CLIENT_CRASHED', 'CLIENT_EXITED', 'CLIENT_HUNG'):
            with self.subTest(code=code), patch('signals.is_server_running', return_value=True), \
                    patch('signals.collect_signals', return_value=WaitForTests._full_state(clients_ready=1)), \
                    patch('signals.client_failures', return_value=[{'code': code, 'pid': 42, 'detail': '0xC0000005'}]), \
                    patch('signals.time.sleep') as sleep:
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(signals.wait_for({'client_ready': True}, 1, 90), 1)
                self.assertIn(code, output.getvalue())
                self.assertIn('0xC0000005', output.getvalue())
                sleep.assert_not_called()

    def test_heartbeat_timeout_and_recovery(self):
        path = write_server_log(self._sandbox_dir, [
            "Player 'Alice' has connected!",
            '[middleware] Player ready: Alice (ID: 1)',
            '[middleware] Heartbeat: Alice (ID: 1) age=9.0',
        ])
        state = signals.parse_signals(path)
        self.assertEqual(state['client_errors'][0]['code'], 'CLIENT_HUNG')
        with open(path, 'a') as log:
            log.write('[middleware] Heartbeat: Alice (ID: 1) age=0.0\n')
        self.assertEqual(signals.parse_signals(path)['client_errors'], [])

    def test_reload_clears_old_heartbeat_failure(self):
        path = write_server_log(self._sandbox_dir, [
            '[middleware] Heartbeat: Alice (ID: 1) age=9.0',
            '[middleware] Readiness reset',
        ])
        self.assertEqual(signals.parse_signals(path)['client_errors'], [])

    def test_dead_pid_without_monitor_is_reported(self):
        with patch('client.load_clients_state', return_value=[{'pid': 42}]), \
                patch('client.find_running_client_pids', return_value=[]):
            self.assertEqual(signals.client_failures({})[-1]['code'], 'CLIENT_EXITED')

    def test_native_health_record_is_scoped_to_launch(self):
        entry = {'pid': 42, 'spawn_time': 123.0}
        os.makedirs('.logs', exist_ok=True)
        path = '.logs/client_health_42.json'
        with open(path, 'w') as stream:
            json.dump({'pid': 42, 'spawn_time': 122.0, 'code': 'CLIENT_CRASHED'}, stream)
        with patch('client.load_clients_state', return_value=[entry]), \
                patch('client.find_running_client_pids', return_value=[42]):
            self.assertEqual(signals.client_failures({})[0]['code'], 'CLIENT_HEALTH_UNAVAILABLE')
            with open(path, 'w') as stream:
                json.dump({'pid': 42, 'spawn_time': 123.0, 'checked_at': time.time(), 'code': 'CLIENT_CRASHED'}, stream)
            self.assertEqual(signals.client_failures({})[0]['code'], 'CLIENT_CRASHED')

    def test_disconnect_clears_hung_player(self):
        path = write_server_log(self._sandbox_dir, [
            '[middleware] Heartbeat: Alice (ID: 1) age=9.0',
            '[middleware] Heartbeat removed: 1',
        ])
        self.assertEqual(signals.parse_signals(path)['client_errors'], [])

    def test_disconnect_wait_allows_expected_client_exit(self):
        with patch('signals.is_server_running', return_value=True), \
                patch('signals.collect_signals', return_value=WaitForTests._full_state(connections_total=1)), \
                patch('signals.client_failures') as failures, redirect_stdout(io.StringIO()):
            self.assertEqual(signals.wait_for({'client_disconnected': True}, 1, 90), 0)
        failures.assert_not_called()
