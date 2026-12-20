"""Accepted events are observable while session workers are still blocked."""

import io
import json
import os
import queue
import subprocess
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import runner
import session_transport
from support import SandboxTestCase


class FlushedEvents(io.StringIO):
    def __init__(self):
        super().__init__()
        self.events = queue.Queue()
        self.offset = 0

    def flush(self):
        for line in self.getvalue()[self.offset:].splitlines():
            self.events.put(json.loads(line))
        self.offset = self.tell()


class SessionAcknowledgementTests(SandboxTestCase):
    def test_blocked_worker_is_acknowledged_in_both_transports(self):
        for transport in ("stdin", "file"):
            with self.subTest(transport=transport):
                self.check_blocked_worker(transport)

    def check_blocked_worker(self, transport):
        release = threading.Event()
        entered = threading.Event()
        failures = queue.Queue()
        output = FlushedEvents()
        requests = '\n'.join(json.dumps(item) for item in (
            {"id": "blocked", "argv": ["--help"], "stdin": "input", "timeout": 7},
            {"id": "bad", "argv": []},
            {"id": "next", "argv": ["status"]},
            {"id": "close", "argv": ["session-close"]},
        )) + '\n'
        request_path = Path(transport + '-requests.jsonl').resolve()
        response_path = Path(transport + '-responses.jsonl').resolve()
        request_path.write_text(requests, encoding="utf-8")

        def worker(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Worker was not released")
            return subprocess.CompletedProcess(args[0], 0, "captured output\n")

        def run():
            try:
                if transport == "stdin":
                    runner.run_session(os.getcwd(), io.StringIO(requests))
                else:
                    session_transport.run_file_session(
                        os.getcwd(), request_path, response_path, runner.dispatch_session_request)
            except BaseException as exc:
                failures.put(exc)

        with patch("runner.subprocess.run", side_effect=worker) as execute, redirect_stdout(output):
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                if transport == "stdin":
                    self.assertEqual(output.events.get(timeout=2)["event"], "ready")
                    self.assertEqual(output.events.get(timeout=2), {"event": "accepted", "id": "blocked"})
                    self.assertTrue(output.events.empty())
                else:
                    events = [json.loads(line) for line in response_path.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(events[-1], {"event": "accepted", "id": "blocked"})
                    self.assertEqual(len(events), 2)
                    checkpoint = json.loads(Path(str(response_path) + '.cursor').read_text())
                    self.assertEqual(checkpoint["pending"], "blocked")
                self.assertTrue(thread.is_alive())
            finally:
                release.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            if not failures.empty():
                raise failures.get()
            self.assertEqual(execute.call_args_list[0].kwargs["input"], "input")
            self.assertEqual(execute.call_args_list[0].kwargs["timeout"], 7)
        text = output.getvalue() if transport == "stdin" else response_path.read_text(encoding="utf-8")
        events = [json.loads(line) for line in text.splitlines()][1:]
        self.assertEqual([(event["event"], event["id"]) for event in events], [
            ("accepted", "blocked"), ("result", "blocked"), ("result", "bad"),
            ("accepted", "next"), ("result", "next"), ("accepted", "close"), ("result", "close"),
        ])
        self.assertEqual(events[1]["output"], "captured output\n")
        self.assertEqual(events[1]["exit_code"], 0)
        self.assertEqual(events[2]["exit_code"], 2)

    def test_timeout_retains_partial_output_and_one_final_result(self):
        events = []
        with patch("runner.subprocess.run", side_effect=subprocess.TimeoutExpired("worker", 1, output=b"partial")):
            result, close = runner.dispatch_session_request(
                json.dumps({"id": "timeout", "argv": ["status"], "timeout": 1}),
                os.getcwd(), emit=events.append)
        self.assertEqual(events, [{"event": "accepted", "id": "timeout"}])
        self.assertEqual(result["event"], "result")
        self.assertEqual(result["id"], "timeout")
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(result["output"].startswith("partial\nSESSION_WATCHDOG"))
        self.assertFalse(close)

    def test_refused_handoff_and_invalid_envelopes_are_not_acknowledged(self):
        events = []
        with patch("runner.subprocess.run") as execute, patch(
            "runner._verify_handoff_target", side_effect=ValueError("HANDOFF_REFUSED")):
            for request in (
                {"argv": ["status"], "handoff": {}},
                {"argv": ["session-close"], "handoff": {}},
                {"argv": ["status"], "stdin": 2},
                {"argv": ["status"], "timeout": False},
                {"argv": ["session"]},
            ):
                result, close = runner.dispatch_session_request(json.dumps(request), os.getcwd(), emit=events.append)
                self.assertEqual(result["exit_code"], 2)
                self.assertFalse(close)
        execute.assert_not_called()
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
