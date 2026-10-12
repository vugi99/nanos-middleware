"""Persistent CLI sessions preserve one namespace and isolate request input."""

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import support  # noqa: F401
import runner
from support import IS_WINDOWS, SandboxTestCase, make_stub_server


class SessionTests(SandboxTestCase):
    def setUp(self):
        super().setUp()

    def request(self, requests):
        stream = io.StringIO("\n".join(json.dumps(item) for item in requests) + "\n")
        output = io.StringIO()
        with redirect_stdout(output):
            runner.run_session(os.getcwd(), stream)
        return [reply for line in output.getvalue().splitlines() if (reply := json.loads(line))["event"] != "accepted"]

    def test_dispatches_workers_and_continues_after_failure(self):
        with patch("runner.subprocess.run", side_effect=[
            subprocess.CompletedProcess([], 1, "failed"),
            subprocess.CompletedProcess([], 0, "players output")
        ]) as execute:
            replies = self.request([
                {"id": "start", "argv": ["server", "start"]},
                {"id": "exec", "argv": ["exec", "players"]},
            ])
        self.assertEqual(replies[0]["event"], "ready")
        self.assertEqual(replies[1]["exit_code"], 1)
        self.assertEqual(replies[2]["id"], "exec")
        self.assertEqual(replies[2]["exit_code"], 0)
        self.assertEqual(execute.call_args_list[-1].args[0][-2:], ["exec", "players"])
        self.assertEqual(execute.call_args.kwargs["cwd"], os.getcwd())

    def test_multiline_stdin_is_scoped_to_request(self):
        with patch("runner.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "")) as execute:
            replies = self.request([
                {"argv": ["exec", "--lua", "-"], "stdin": "local x = 1\nprint(x)"},
                {"argv": ["exec", "players"]},
            ])
        self.assertEqual(replies[-1]["exit_code"], 0)
        self.assertEqual(execute.call_args_list[0].kwargs["input"], "local x = 1\nprint(x)")
        self.assertEqual(execute.call_args_list[1].kwargs["input"], "")

    def test_invalid_requests_do_not_dispatch(self):
        with patch("runner.server.start_server") as start:
            replies = self.request([
                {"argv": ["session"]},
                {"argv": ["--workspace=/tmp", "server", "start"]},
                {"argv": ["server", 7]},
                {"argv": ["server", "start"], "stdin": 7},
                ["server", "start"],
            ])
        start.assert_not_called()
        self.assertTrue(all(reply["exit_code"] == 2 for reply in replies[1:]))

    def test_eof_does_not_stop_existing_processes(self):
        with patch("runner.server.stop_server") as stop, patch("runner.client.stop_clients") as clients:
            self.request([])
        stop.assert_not_called()
        clients.assert_not_called()

    def test_captures_usage_errors_and_bad_json_then_continues(self):
        stream = io.StringIO('invalid json\n{"argv":["unknown"]}\n{"argv":["--help"]}\n')
        output = io.StringIO()
        with redirect_stdout(output):
            runner.run_session(os.getcwd(), stream)
        replies = [reply for line in output.getvalue().splitlines() if (reply := json.loads(line))["event"] != "accepted"]
        self.assertEqual([r["exit_code"] for r in replies[1:]], [2, 2, 0])
        self.assertIn("usage:", replies[2]["output"])

    @unittest.skipIf(IS_WINDOWS, "Stub server requires a POSIX shell")
    def test_real_stub_lifecycle_in_one_session(self):
        make_stub_server(self._sandbox_dir)
        try:
            replies = self.request([
                {"id": "start", "argv": ["server", "start", "--offline", "--timeout", "60"]},
                {"id": "ready", "argv": ["signals", "wait", "--server-ready", "--timeout", "15"]},
                {"id": "exec", "argv": ["exec", "players", "--wait-for", "[stub-echo] players", "--timeout", "15"]},
                {"id": "stop", "argv": ["server", "stop"]},
            ])
            self.assertTrue(all(reply["exit_code"] == 0 for reply in replies[1:]), replies)
            self.assertIn("[stub-echo] players", replies[3]["output"])
        finally:
            runner.server.stop_server()

    @unittest.skipIf(IS_WINDOWS, "Stub server requires a POSIX shell")
    def test_surviving_server_is_accessible_after_control_session_exit(self):
        """Issue #23's ordinary host case; no sandbox supervisor is simulated."""
        make_stub_server(self._sandbox_dir)
        controller = subprocess.Popen(
            [sys.executable, runner.__file__, '--workspace', self._sandbox_dir, 'session'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(json.loads(controller.stdout.readline())['event'], 'ready')
            controller.stdin.write(json.dumps({'id': 'start', 'argv': [
                'server', 'start', '--offline', '--timeout', '60']}) + '\n')
            controller.stdin.flush()
            self.assertEqual(json.loads(controller.stdout.readline()), {'event': 'accepted', 'id': 'start'})
            self.assertEqual(json.loads(controller.stdout.readline())['exit_code'], 0)
            controller.terminate()
            controller.communicate(timeout=5)
            replies = self.request([
                {'id': 'status', 'argv': ['server', 'status']},
                {'id': 'ready', 'argv': ['signals', 'wait', '--server-ready', '--timeout', '15']},
                {'id': 'exec', 'argv': ['exec', 'players', '--wait-for', '[stub-echo] players', '--timeout', '15']},
                {'id': 'stop', 'argv': ['server', 'stop']},
            ])
            self.assertTrue(all(reply['exit_code'] == 0 for reply in replies[1:]), replies)
            self.assertIn('RUNNING', replies[1]['output'])
            self.assertIn('[stub-echo] players', replies[3]['output'])
        finally:
            if controller.poll() is None:
                controller.kill()
            controller.communicate(timeout=5)
            runner.server.stop_server()


if __name__ == "__main__":
    unittest.main()
