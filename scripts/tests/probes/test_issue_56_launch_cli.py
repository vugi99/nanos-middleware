#!/usr/bin/env python3
"""CLI and adapter wiring for client launch-failure reporting and recovery."""

import importlib
import io
import json
import os
import unittest
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import support  # noqa: F401  (adds scripts/ to sys.path before imports)
import client
import read_logs
import runner
import server
import signals
import webui
from support import SandboxTestCase
from nanos_middleware import ClientLaunchError

standalone = importlib.import_module("standalone")

RUN_A = "a1b2c3d4e5f60718293a4b5c"
BLOCK = {
    "code": "CLIENT_STEAM_AUTH_EXHAUSTED",
    "reason": "client_steam_auth_exhausted",
    "detail": "Client launch failed to obtain a Steam auth ticket.",
    "run_id": RUN_A,
    "spawn_time": 1.0,
    "blocked": True,
    "recovery": "Restart Steam on the Windows host.",
    "reset_command": "runner.py client reset-launch-failure --reason '<what changed>'",
    "matched": [
        "FATAL Failed to get Steam Auth Ticket for Web API! "
        "Too many Steam auth tickets may be pending."
    ],
    "excerpt": ["FATAL Failed to get Steam Auth Ticket for Web API!"],
}


def run_runner_cli(argv):
    with patch.object(runner.sys, "argv", ["runner.py"] + argv):
        with redirect_stdout(io.StringIO()):
            runner.main()


INSTALLED_ATTRIBUTES = (
    (client, "start_client"),
    (client, "stop_clients"),
    (client, "client_status"),
    (client, "load_clients_state"),
    (client, "client_launch_status"),
    (client, "reset_launch_failure"),
    (client, "client_output"),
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


@contextmanager
def installed_standalone(runtime=None, keep_client_launch_commands=False):
    """Install the standalone adapter and restore every module rebinding.

    ``keep_client_launch_commands`` leaves the two launch-failure commands
    unpatched so a test can call the real closures, and restores them afterwards.
    """
    with ExitStack() as stack:
        for target, name in INSTALLED_ATTRIBUTES:
            if keep_client_launch_commands and name in (
                "client_launch_status",
                "reset_launch_failure",
            ):
                stack.callback(setattr, target, name, getattr(target, name))
                continue
            stack.enter_context(patch.object(target, name))
        if runtime is not None:
            stack.enter_context(
                patch.object(standalone, "Runtime", return_value=runtime)
            )
        yield standalone.install()


class RunnerLaunchFailureCliTests(SandboxTestCase):
    def test_launch_status_exits_nonzero_while_blocked(self):
        with patch("runner.client.client_launch_status", return_value=False) as status:
            with self.assertRaises(SystemExit) as raised:
                run_runner_cli(["client", "launch-status"])
        self.assertEqual(raised.exception.code, 1)
        status.assert_called_once_with()

    def test_launch_status_succeeds_without_a_block(self):
        with patch("runner.client.client_launch_status", return_value=True) as status:
            run_runner_cli(["client", "launch-status"])
        status.assert_called_once_with()

    def test_reset_launch_failure_passes_the_reason(self):
        with patch("runner.client.reset_launch_failure", return_value=True) as reset:
            run_runner_cli(
                ["client", "reset-launch-failure", "--reason", "restarted Steam"]
            )
        reset.assert_called_once_with(reason="restarted Steam")

    def test_handoff_route_allows_the_recovery_verbs_only_for_client_lifecycle(self):
        handoff = {
            "run_id": "run-a",
            "owner": {"boot_id": "boot-a"},
            "route_session_id": "session-a",
            "route_owner": {"boot_id": "boot-a"},
            "clients": [],
        }
        workspace = os.getcwd()
        for argv in (
            ["client", "launch-status"],
            ["client", "reset-launch-failure", "--reason", "restarted Steam"],
        ):
            with self.subTest(argv=argv):
                runner._verify_handoff_target(handoff, argv, workspace, None)
        with self.assertRaisesRegex(ValueError, "HANDOFF_REFUSED"):
            runner._verify_handoff_target(handoff, ["client", "start"], workspace, None)
        with self.assertRaisesRegex(ValueError, "HANDOFF_REFUSED"):
            runner._verify_handoff_target(
                handoff, ["client", "cache-clear", "--all"], workspace, None
            )


class ClientLaunchFailureCliTests(SandboxTestCase):
    def test_print_launch_failure_reports_recovery_and_reprobe(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(client.print_launch_failure(None))
        self.assertIn("not blocked", output.getvalue())

        output = io.StringIO()
        block = dict(BLOCK, log_reprobe={"available": True, "still_present": True})
        with redirect_stdout(output):
            self.assertFalse(client.print_launch_failure(block))
        text = output.getvalue()
        self.assertIn("CLIENT_STEAM_AUTH_EXHAUSTED", text)
        self.assertIn("client_steam_auth_exhausted", text)
        self.assertIn("Restart Steam", text)
        self.assertIn("runner.py client reset-launch-failure", text)
        self.assertIn("still_present", text)

    def test_print_exception_surfaces_launch_evidence_and_notes(self):
        output = io.StringIO()
        with redirect_stdout(output):
            standalone.print_exception(
                ClientLaunchError(dict(BLOCK), json.dumps(BLOCK))
            )
        text = output.getvalue()
        self.assertIn("CLIENT_STEAM_AUTH_EXHAUSTED (client_steam_auth_exhausted)", text)
        self.assertIn("matched:", text)
        self.assertIn("Restart Steam", text)
        self.assertIn("runner.py client reset-launch-failure", text)
        self.assertNotIn('"reason": "client_steam_auth_exhausted"', text)

        error = RuntimeError("launch refused")
        error.add_note("CLIENT_STEAM_AUTH_EXHAUSTED_UNATTRIBUTED: no run marker")
        rendered = io.StringIO()
        with redirect_stdout(rendered):
            standalone.print_exception(error)
        self.assertIn("Error: launch refused", rendered.getvalue())
        self.assertIn("CLIENT_STEAM_AUTH_EXHAUSTED_UNATTRIBUTED", rendered.getvalue())

    def test_client_launch_status_uses_the_supplied_runtime(self):
        runtime = Mock()
        runtime.client_launch_failure.return_value = None
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(client.client_launch_status(runtime))
        runtime.client_launch_failure.assert_called_once_with(reprobe=True)

    def test_reset_launch_failure_passes_reason_to_the_runtime(self):
        runtime = Mock()
        runtime.reset_client_launch_failure.return_value = {
            "cleared": True,
            "recorded": BLOCK,
            "reason": "restarted Steam",
        }
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(client.reset_launch_failure("restarted Steam", runtime))
        runtime.reset_client_launch_failure.assert_called_once_with(
            reason="restarted Steam"
        )
        self.assertIn("fresh launch probe", output.getvalue())

    def test_client_module_verbs_are_dispatchable(self):
        with patch.object(client, "client_launch_status", return_value=False):
            with self.assertRaises(SystemExit) as raised:
                with redirect_stdout(io.StringIO()):
                    client.main(["launch-status"])
        self.assertEqual(raised.exception.code, 1)
        with patch.object(client, "reset_launch_failure") as reset:
            with redirect_stdout(io.StringIO()):
                client.main(["reset-launch-failure", "--reason", "restarted Steam"])
        reset.assert_called_once_with("restarted Steam")

    def test_standalone_install_routes_recovery_through_its_runtime(self):
        runtime = Mock()
        runtime.client_launch_failure.return_value = BLOCK
        runtime.reset_client_launch_failure.return_value = {"cleared": True}
        runtime.context = SimpleNamespace(state_dir=Path(".logs/standalone"))
        with installed_standalone(runtime):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertFalse(client.client_launch_status())
                self.assertTrue(client.reset_launch_failure("restarted Steam"))
        runtime.client_launch_failure.assert_called_once_with(reprobe=True)
        runtime.reset_client_launch_failure.assert_called_once_with(
            reason="restarted Steam"
        )
        self.assertIn("CLIENT_STEAM_AUTH_EXHAUSTED", output.getvalue())


class StandaloneLaunchFailureStateTests(SandboxTestCase):
    """The real standalone runtime reads and clears the on-disk block."""

    def block_path(self):
        return Path(".logs/standalone/client_launch_failure.json")

    def test_recorded_block_is_reported_then_cleared(self):
        self.block_path().parent.mkdir(parents=True, exist_ok=True)
        self.block_path().write_text(json.dumps(BLOCK), encoding="utf-8")
        logs = Path("client-logs")
        logs.mkdir()
        with (
            patch("nanos_middleware.runtime.client_log_directory", return_value=logs),
            installed_standalone(keep_client_launch_commands=True),
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertFalse(client.client_launch_status())
            self.assertIn("CLIENT_STEAM_AUTH_EXHAUSTED", output.getvalue())
            with redirect_stdout(io.StringIO()):
                client.reset_launch_failure("restarted Steam")
            cleared = json.loads(self.block_path().read_text())
            self.assertFalse(cleared["blocked"])
            self.assertEqual(cleared["recorded"]["code"], "CLIENT_STEAM_AUTH_EXHAUSTED")
            self.assertEqual(cleared["reason"], "restarted Steam")
            with redirect_stdout(io.StringIO()):
                self.assertTrue(client.client_launch_status())


if __name__ == "__main__":
    unittest.main()
