"""Explicit client connection to an operator-started Windows host bridge."""

import json
import secrets
import time
from pathlib import Path

from .runtime import RuntimeError, _write


class WindowsBridge:
    def __init__(self, directory):
        self.directory = Path(directory)

    def request(self, action, payload=None, timeout=20):
        try:
            host = json.loads((self.directory / "host.json").read_text())
            if not host.get("token") or not 0 <= time.time() - host["heartbeat"] < 5:
                raise ValueError("Host heartbeat is stale")
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RuntimeError(
                "CLIENT_HOST_UNAVAILABLE: configured Windows bridge is unavailable"
            ) from error
        request_id = secrets.token_hex(16)
        incoming = self.directory / (request_id + ".request")
        outgoing = self.directory / (request_id + ".reply")
        deadline = time.monotonic() + timeout
        _write(
            incoming,
            dict(
                id=request_id,
                token=host["token"],
                action=action,
                payload=payload or {},
                expires=time.time() + timeout,
            ),
        )
        try:
            while time.monotonic() < deadline:
                try:
                    reply = json.loads(outgoing.read_text())
                except FileNotFoundError:
                    time.sleep(0.05)
                    continue
                if reply.get("id") != request_id or not secrets.compare_digest(
                    str(reply.get("token", "")), host["token"]
                ):
                    raise RuntimeError("Invalid Windows host reply")
                if not reply.get("ok"):
                    raise RuntimeError(
                        reply.get("error", "Windows host operation failed")
                    )
                return reply["result"]
            raise RuntimeError(
                "Windows host delivery unknown; retain ownership and inspect before retrying"
            )
        finally:
            incoming.unlink(missing_ok=True)
            outgoing.unlink(missing_ok=True)
