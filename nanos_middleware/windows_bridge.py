"""Explicit client connection to an operator-started Windows host bridge."""

import json
import secrets
import time
from pathlib import Path

from .runtime import RuntimeError, _write

HEARTBEAT_MAX_AGE_SECONDS = 5
HEARTBEAT_FUTURE_SKEW_SECONDS = 2.0
HOST_READ_ATTEMPTS = 3
HOST_READ_RETRY_DELAY_SECONDS = 0.05


class WindowsBridge:
    def __init__(self, directory):
        self.directory = Path(directory)

    def _read_last_error(self):
        try:
            data = json.loads((self.directory / "host.error.json").read_text())
            if isinstance(data, dict) and data.get("error"):
                return data
        except (OSError, ValueError, TypeError):
            pass
        return None

    def _read_host(self):
        best = None
        best_source = None
        best_ts = None
        last_err = None
        candidates = [(self.directory / "host.json", "host.json")]
        try:
            for path in sorted(self.directory.glob("host.heartbeat.*.json")):
                candidates.append((path, "fallback_heartbeat"))
        except OSError:
            pass
        for path, source in candidates:
            try:
                host = json.loads(path.read_text())
                if (
                    isinstance(host, dict)
                    and host.get("token")
                    and isinstance(host.get("heartbeat"), (int, float))
                ):
                    ts = float(host["heartbeat"])
                    if best_ts is None or ts >= best_ts:
                        best = host
                        best_source = source
                        best_ts = ts
            except (OSError, ValueError, KeyError, TypeError) as error:
                if source == "host.json":
                    last_err = error
        if best is None:
            raise (
                last_err
                if last_err is not None
                else FileNotFoundError(self.directory / "host.json")
            )
        return best, best_source

    def health_status(self):
        """Heartbeat availability is not client process or command readiness."""
        last_error = self._read_last_error()
        try:
            host, source = self._read_host()
            age = time.time() - host["heartbeat"]
            status = {
                "available": bool(host.get("token"))
                and -HEARTBEAT_FUTURE_SKEW_SECONDS <= age < HEARTBEAT_MAX_AGE_SECONDS,
                "heartbeat_age_seconds": age,
                "source": source,
            }
            if last_error is not None:
                status["last_error"] = last_error
            return status
        except (OSError, ValueError, KeyError, TypeError) as error:
            status = {"available": False, "detail": str(error)}
            if last_error is not None:
                status["last_error"] = last_error
            return status

    def _read_fresh_host(self):
        last_error = None
        for attempt in range(HOST_READ_ATTEMPTS):
            try:
                host, _ = self._read_host()
                age = time.time() - host["heartbeat"]
                if (
                    not isinstance(host, dict)
                    or not host.get("token")
                    or not -HEARTBEAT_FUTURE_SKEW_SECONDS
                    <= age
                    < HEARTBEAT_MAX_AGE_SECONDS
                ):
                    raise ValueError("Host heartbeat is stale")
                return host
            except (OSError, ValueError, KeyError, TypeError) as error:
                last_error = error
                if attempt + 1 < HOST_READ_ATTEMPTS:
                    time.sleep(HOST_READ_RETRY_DELAY_SECONDS)
        raise last_error

    def request(self, action, payload=None, timeout=20):
        try:
            host = self._read_fresh_host()
        except (OSError, ValueError, KeyError, TypeError) as error:
            last_error = self._read_last_error()
            error_suffix = (
                f"; last host error: {last_error.get('error')}"
                if last_error and last_error.get("error")
                else ""
            )
            raise RuntimeError(
                f"CLIENT_HOST_UNAVAILABLE: Windows bridge at {self.directory} is missing or unhealthy"
                f"{error_suffix}; "
                "from an allowed Windows host context run "
                f"runner.py --workspace {str(self.directory.parent.parent)!r} host start --repair-stale "
                "for a workspace .logs/windows-host bridge (otherwise restart its original operator launcher), "
                "then retry. Ownership is preserved; direct interop is disabled"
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
