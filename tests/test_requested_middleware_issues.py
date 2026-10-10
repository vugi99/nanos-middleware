"""Isolated containment, timeout diagnosis and captured-child cleanup regressions."""

import os
import socket
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import test_runtime_contexts

from nanos_middleware import Runtime, RuntimeError
from nanos_middleware._server_host import bounded_console_write
from nanos_middleware.commands import compilation_failure
from nanos_middleware.memory import validate_limit


@unittest.skipIf(os.name == "nt", "POSIX private-runtime fixtures")
class ContainmentTests(unittest.TestCase):
    setUp = test_runtime_contexts.RuntimeTests.setUp
    tearDown = test_runtime_contexts.RuntimeTests.tearDown

    def test_default_limit_and_runaway_leave_peer_and_recovery_intact(self):
        a, b = self.runtimes
        peer = b.start_server()
        self.assertEqual(peer["max_memory_mb"], 1024)
        exe = a.context.root / "NanosWorldServer"
        exe.write_text(
            exe.read_text().replace(
                "for line in sys.stdin:",
                "for line in sys.stdin:\n    if line.strip() == 'allocate':\n        runaway = bytearray(96 * 1024 * 1024)",
            )
        )
        a.start_server(max_memory_mb=32)
        a.wait("server_ready", timeout=5)
        a.execute("allocate")
        with self.assertRaisesRegex(RuntimeError, "SERVER_MEMORY_LIMIT_EXCEEDED"):
            a.wait("pattern", pattern="never-completes", timeout=5)
        failure = a.owned_server()["memory_failure"]
        self.assertEqual(failure["limit_mb"], 32)
        self.assertIn("rss_bytes", failure)
        self.assertEqual(b.process_status(peer), "alive")
        a.stop_server(kill=True)
        restarted = a.start_server(max_memory_mb=64)
        self.assertEqual(restarted["max_memory_mb"], 64)
        a.wait("server_ready", timeout=5)

    def test_command_wait_does_not_query_windows_client_health(self):
        runtime = self.runtimes[0]
        runtime.start_server()
        runtime.wait("server_ready", timeout=5)
        cursor = runtime.execute("marker")
        with patch.object(
            runtime,
            "client_health",
            side_effect=AssertionError("unrelated Windows inspection"),
        ):
            runtime.wait("pattern", pattern="marker", cursor=cursor, timeout=3)

    def test_invalid_and_explicit_unlimited_limits(self):
        for value in (-1, True, 1.5, "1024"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_limit(value)
        runtime = self.runtimes[0]
        record = runtime.start_server(max_memory_mb=0)
        self.assertEqual(record["memory"]["backend"], "unlimited")

    def test_pipe_write_watchdog_returns_and_recovers_after_drain(self):
        reader, writer = os.pipe()
        stream = os.fdopen(writer, "wb", buffering=0)
        try:
            os.set_blocking(writer, False)
            while True:
                try:
                    os.write(writer, b"x" * 4096)
                except BlockingIOError:
                    break
            process = SimpleNamespace(stdin=stream)
            with self.assertRaisesRegex(TimeoutError, "watchdog"):
                bounded_console_write(process, "command", timeout=0.01)
            os.set_blocking(reader, False)
            while True:
                try:
                    os.read(reader, 65536)
                except BlockingIOError:
                    break
            bounded_console_write(process, "next", timeout=0.1)
            self.assertEqual(os.read(reader, 65536), b"next\n")
        finally:
            stream.close()
            os.close(reader)


class DiagnosticTests(unittest.TestCase):
    def test_ipc_retry_has_same_id_and_reports_only_fresh_delivery(self):
        runtime = object.__new__(Runtime)
        channel = MagicMock()
        channel.__enter__.return_value = channel
        channel.recv.side_effect = socket.timeout("lost")
        for output, expected in [
            ("CONSOLE: 'players'", "delivered (response lost)"),
            ("", "delivery unknown"),
        ]:
            with (
                self.subTest(output=output),
                patch.object(runtime, "checkpoint", return_value={"offset": 40}),
                patch.object(runtime, "logs", return_value=output),
                patch.object(runtime, "process_status", return_value="alive"),
                patch("nanos_middleware.runtime.socket.socket", return_value=channel),
                patch("nanos_middleware.runtime.time.sleep"),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, expected.replace("(", r"\(").replace(")", r"\)")
                ):
                    runtime._request(
                        {
                            "request_ids": True,
                            "transport": "tcp",
                            "channel": ["127.0.0.1", 12345],
                            "token": "secret",
                        },
                        "players",
                    )
                self.assertEqual(channel.sendall.call_count, 2)
                self.assertEqual(
                    channel.sendall.call_args_list[0], channel.sendall.call_args_list[1]
                )
            channel.reset_mock()

    def test_compile_errors_exclude_command_echoes_and_expected_runtime_errors(self):
        self.assertIsNone(
            compilation_failure("CONSOLE: 'lua_run error(\"syntax error\")'")
        )
        self.assertIsNone(
            compilation_failure("SCRIPT Error: expected conformance error")
        )
        self.assertIsNone(
            compilation_failure(
                "SCRIPT [collider] \x1b[32mPASS\x1b[0m reports a syntax error line for invalid code"
            )
        )
        self.assertIn(
            "unexpected symbol",
            compilation_failure("SCRIPT ERROR: file.lua:2: unexpected symbol near ')'"),
        )

    def test_external_child_eventual_exit_reuse_and_pending_never_force_kill(self):
        runtime = object.__new__(Runtime)
        node = dict(
            pid=42, identity="created", executable="C:/Windows/System32/conhost.exe"
        )
        record = dict(executable="C:/Game/NanosWorld.exe", processes=[node])
        with (
            patch.object(runtime, "_windows_snapshot", side_effect=[{42: node}, {}]),
            patch("nanos_middleware.runtime.time.sleep"),
        ):
            runtime._await_external_children(record)
        with patch.object(runtime, "_windows_snapshot", return_value={42: node}):
            with self.assertRaisesRegex(
                RuntimeError, "CLIENT_CHILD_EXIT_PENDING.*verified_alive"
            ):
                runtime._await_external_children(record, timeout=0)
        with patch.object(
            runtime,
            "_windows_snapshot",
            return_value={42: dict(node, identity="reused")},
        ):
            with self.assertRaisesRegex(RuntimeError, "CLIENT_CHILD_OWNERSHIP_CHANGED"):
                runtime._await_external_children(record)
        with patch.object(
            runtime, "_windows_snapshot", side_effect=RuntimeError("inspection failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "inspection failed"):
                runtime._await_external_children(record)
