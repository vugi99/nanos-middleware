"""Master features retain explicit ownership and isolated transport state."""

import json
import os
import socket
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import test_runtime_contexts

from nanos_middleware import Runtime, RuntimeContext, RuntimeError
from nanos_middleware.runtime import _write


@unittest.skipIf(
    os.name == "nt",
    "POSIX runtime fixtures; native Windows scripts are tested separately",
)
class MasterIntegrationTests(unittest.TestCase):
    setUp = test_runtime_contexts.RuntimeTests.setUp
    tearDown = test_runtime_contexts.RuntimeTests.tearDown

    def test_immediate_stop_does_not_touch_peer_runtime(self):
        a, b = self.runtimes
        ra, rb = a.start_server(), b.start_server()
        a.stop_server(kill=True)
        self.assertEqual(a.process_status(ra), "dead")
        self.assertEqual(b.process_status(rb), "alive")

    def test_duplicate_request_reuses_cursor_without_console_redelivery(self):
        runtime = self.runtimes[0]
        record = runtime.start_server()
        runtime.wait("server_ready", timeout=3)
        payload = (
            json.dumps(
                {
                    "token": record["token"],
                    "request_id": "1" * 32,
                    "command": "once-only",
                }
            ).encode()
            + b"\n"
        )
        replies = []
        for _ in range(2):
            with socket.socket(socket.AF_UNIX) as channel:
                channel.connect(record["channel"])
                channel.sendall(payload)
                replies.append(json.loads(channel.recv(65536)))
        self.assertEqual(replies[0], replies[1])
        runtime.wait(
            "pattern", cursor=replies[0]["cursor"], pattern="once-only", timeout=3
        )
        self.assertEqual(runtime.logs(replies[0]["cursor"]).count("once-only"), 1)
        collision = (
            json.dumps(
                {
                    "token": record["token"],
                    "request_id": "1" * 32,
                    "command": "different-side-effect",
                }
            ).encode()
            + b"\n"
        )
        with socket.socket(socket.AF_UNIX) as channel:
            channel.connect(record["channel"])
            channel.sendall(collision)
            self.assertFalse(json.loads(channel.recv(65536))["ok"])
        self.assertNotIn("different-side-effect", runtime.logs())
        expired = (
            json.dumps(
                {
                    "token": record["token"],
                    "request_id": "2" * 32,
                    "command": "expired-side-effect",
                    "expires": time.time() - 1,
                }
            ).encode()
            + b"\n"
        )
        with socket.socket(socket.AF_UNIX) as channel:
            channel.connect(record["channel"])
            channel.sendall(expired)
            self.assertFalse(json.loads(channel.recv(65536))["ok"])
        self.assertNotIn("expired-side-effect", runtime.logs())

    def test_retry_uses_same_authenticated_request_id(self):
        runtime = self.runtimes[0]
        first, second = MagicMock(), MagicMock()
        first.__enter__.return_value = first
        second.__enter__.return_value = second
        first.recv.side_effect = TimeoutError("lost reply")
        second.recv.return_value = b'{"ok":true,"cursor":{"offset":1}}\n'
        record = {"request_ids": True, "token": "secret", "channel": "/private/socket"}
        with (
            patch.object(runtime, "checkpoint", return_value={"offset": 0}),
            patch.object(runtime, "logs", return_value=""),
            patch.object(runtime, "process_status", return_value="alive"),
            patch(
                "nanos_middleware.runtime.socket.socket", side_effect=[first, second]
            ),
        ):
            self.assertEqual(
                runtime._request(record, "one-side-effect")["cursor"]["offset"], 1
            )
        self.assertEqual(first.sendall.call_args, second.sendall.call_args)
        self.assertEqual(
            len(json.loads(first.sendall.call_args.args[0])["request_id"]), 32
        )

    def test_old_helper_lost_response_never_replays_command(self):
        runtime = self.runtimes[0]
        channel = MagicMock()
        channel.__enter__.return_value = channel
        channel.recv.side_effect = TimeoutError("lost reply")
        with (
            patch.object(runtime, "checkpoint", return_value={"offset": 0}),
            patch.object(runtime, "logs", return_value=""),
            patch.object(runtime, "process_status", return_value="alive"),
            patch(
                "nanos_middleware.runtime.socket.socket", return_value=channel
            ) as sockets,
        ):
            with self.assertRaisesRegex(RuntimeError, "delivery unknown"):
                runtime._request(
                    {"token": "secret", "channel": "/private/socket"}, "one-side-effect"
                )
        sockets.assert_called_once()
        channel.sendall.assert_called_once()

    def test_explicit_bridge_round_trip_never_invokes_local_powershell(self):
        base = self.runtimes[0].context
        directory = self.base / "windows-host"
        directory.mkdir()
        _write(directory / "host.json", {"token": "secret", "heartbeat": time.time()})
        runtime = Runtime(
            RuntimeContext(base.root, base.state_dir, windows_host_dir=directory)
        )
        errors = []

        def host():
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    for incoming in directory.glob("*.request"):
                        request = json.loads(incoming.read_text())
                        self.assertEqual(request["action"], "runtime_snapshot")
                        self.assertEqual(request["payload"], {"pids": [42]})
                        _write(
                            incoming.with_suffix(".reply"),
                            {
                                "id": request["id"],
                                "token": request["token"],
                                "ok": True,
                                "result": [
                                    {
                                        "pid": 42,
                                        "identity": "creation",
                                        "executable": "game.exe",
                                    }
                                ],
                            },
                        )
                        return
                    time.sleep(0.01)
                raise AssertionError("Host did not receive the request")
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=host)
        thread.start()
        try:
            with patch(
                "nanos_middleware.runtime._powershell",
                side_effect=AssertionError("direct interop forbidden"),
            ):
                self.assertEqual(runtime._windows_identity(42)["identity"], "creation")
        finally:
            thread.join(timeout=4)
        self.assertEqual(errors, [])
        self.assertEqual(list(directory.glob("*.request")), [])
        self.assertEqual(list(directory.glob("*.reply")), [])

    def test_unavailable_explicit_bridge_does_not_fall_back_to_interop(self):
        base = self.runtimes[0].context
        runtime = Runtime(
            RuntimeContext(
                base.root, base.state_dir, windows_host_dir=self.base / "absent"
            )
        )
        with patch("nanos_middleware.runtime._powershell") as powershell:
            with self.assertRaisesRegex(RuntimeError, "CLIENT_HOST_UNAVAILABLE"):
                runtime._windows_snapshot()
        powershell.assert_not_called()

    def test_clients_from_prior_run_fail_readiness_without_inferred_player_mapping(
        self,
    ):
        runtime = self.runtimes[0]
        record = {"server_run_id": "old", "pid": 42}
        with (
            patch.object(runtime, "owned_clients", return_value=[record]),
            patch.object(runtime, "process_status", return_value="alive"),
            patch.object(runtime, "_record", return_value={"run_id": "new"}),
        ):
            self.assertEqual(runtime.client_health()[0]["code"], "CLIENT_DISCONNECTED")
