"""Submit one identity-bound command to a retained owner session."""

import json
import math
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from session_route import context_directory, load_route


@contextmanager
def _exclusive_lock(path, deadline):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a+b") as stream:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    stream.seek(0, os.SEEK_END)
                    if stream.tell() == 0:
                        stream.write(b"0")
                        stream.flush()
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Owner route is busy; request was not submitted")
                time.sleep(0.05)
        try:
            yield stream
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def _runtime_record(state_dir):
    path = Path(state_dir) / "runtime_server.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            "Recorded runtime state is unreadable; state was preserved"
        ) from exc
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("run_id"), str)
        or not isinstance(record.get("owner"), dict)
    ):
        raise RuntimeError(
            "Recorded runtime state has no verifiable run and owner identity"
        )
    if record.get("context") != str(Path(state_dir).resolve()):
        raise RuntimeError(
            "Recorded runtime belongs to another context; state was preserved"
        )
    return record


def client_bindings(state_dir, workspace, route_owner):
    """Bind saved client runs to this context without inspecting process trees."""
    path = Path(state_dir) / "runtime_clients.json"
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        records = []
    except (OSError, ValueError) as exc:
        raise ValueError("HANDOFF_REFUSED: client records are unreadable; state was preserved") from exc
    if not isinstance(records, list):
        raise ValueError("HANDOFF_REFUSED: invalid client records")
    bindings = []
    for record in records:
        if (
            not isinstance(record, dict)
            or record.get("kind") != "client"
            or record.get("root") != str(Path(workspace).resolve())
            or record.get("context") != str(Path(state_dir).resolve())
            or not isinstance(record.get("run_id"), str)
            or not record.get("run_id")
            or not isinstance(record.get("owner"), dict)
            or not (record.get("identity") or record.get("processes"))
        ):
            raise ValueError("HANDOFF_REFUSED: client record lacks verifiable context ownership")
        owner = record["owner"]
        if any(
            owner.get(key) != route_owner.get(key)
            for key in ("pid_namespace", "network_namespace", "boot_id")
        ):
            raise ValueError("HANDOFF_REFUSED: client route belongs to a different owner context")
        bindings.append({"run_id": record["run_id"], "owner": owner})
    return bindings


def request(workspace, context, argv, *, timeout=190, worker_timeout=180):
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(arg, str) for arg in argv)
    ):
        raise ValueError("Supply a runner command after --")
    if argv[0] in ("session", "handoff") or any(
        arg == "--workspace" or arg.startswith("--workspace=") for arg in argv
    ):
        raise ValueError("Handoff cannot nest sessions or change workspace")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Handoff timeout must be positive and finite")
    if not math.isfinite(worker_timeout) or not 0 < worker_timeout <= 86400:
        raise ValueError("Worker timeout must be positive and at most 86400 seconds")

    state_dir = context_directory(workspace, context).resolve()
    route = load_route(state_dir / "session_route.json", workspace, context)
    record = _runtime_record(state_dir)
    allow_clients = record is None and argv[:2] in (["client", "status"], ["client", "stop"])
    clients = client_bindings(state_dir, workspace, route["owner"]) if allow_clients else None
    allow_start = record is None and argv[:2] == ["server", "start"]
    allow_close = argv == ["session-close"]
    allow_idle = record is None and argv in (["status"], ["server", "status"])
    if record is None and not (allow_start or allow_close or allow_idle or allow_clients):
        raise RuntimeError(
            "No recorded runtime and no supported owner handoff is available"
        )
    if record is not None and not allow_clients:
        if record.get("owner", {}).get("pid_namespace") != route["owner"].get(
            "pid_namespace"
        ):
            raise RuntimeError(
                "Owner route does not match the recorded PID namespace; state was preserved"
            )
        if record.get("owner", {}).get("network_namespace") != route["owner"].get(
            "network_namespace"
        ):
            raise RuntimeError(
                "Owner route does not match the recorded network namespace; state was preserved"
            )
        if record.get("owner", {}).get("boot_id") != route["owner"].get("boot_id"):
            raise RuntimeError(
                "Owner route does not match the recorded host boot; state was preserved"
            )

    request_id = uuid.uuid4().hex
    metadata = {
        "token": route["token"],
        "session_id": route["session_id"],
        "run_id": record.get("run_id") if record else None,
        "owner": record.get("owner") if record else None,
        "allow_start": allow_start,
        "allow_close": allow_close,
        "allow_idle": allow_idle,
        "clients": clients,
    }
    payload = (
        json.dumps(
            {
                "id": request_id,
                "argv": argv,
                "timeout": worker_timeout,
                "handoff": metadata,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        + b"\n"
    )
    if len(payload) > 1024 * 1024:
        raise ValueError("Handoff request exceeds 1 MiB")

    request_path = Path(route["request_file"])
    response_path = Path(route["response_file"])
    deadline = time.monotonic() + timeout
    lock_path = state_dir / "session_handoff.lock"
    with _exclusive_lock(lock_path, deadline):
        if (
            load_route(state_dir / "session_route.json", workspace, context).get(
                "session_id"
            )
            != route["session_id"]
        ):
            raise RuntimeError(
                "Owner route changed before submission; request was not sent"
            )
        with response_path.open("rb") as responses:
            responses.seek(0, os.SEEK_END)
            offset = responses.tell()
        with request_path.open("ab") as output:
            with request_path.open("rb") as previous:
                previous.seek(0, os.SEEK_END)
                if previous.tell():
                    previous.seek(-1, os.SEEK_END)
                    if previous.read(1) != b"\n":
                        output.write(b"\n")
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())

        pending = b""
        while time.monotonic() < deadline:
            with response_path.open("rb") as responses:
                responses.seek(offset)
                chunk = responses.readline()
                if chunk:
                    offset += len(chunk)
                    pending += chunk
                    if pending.endswith(b"\n"):
                        try:
                            reply = json.loads(pending)
                        except ValueError:
                            pending = b""
                            continue
                        pending = b""
                        if (
                            isinstance(reply, dict)
                            and reply.get("id") == request_id
                            and reply.get("event") == "result"
                        ):
                            return reply
            if chunk:
                continue
            try:
                active_route = load_route(
                    state_dir / "session_route.json", workspace, context
                )
            except RuntimeError as exc:
                # Closing the route follows flushing the final result. Drain it
                # even if the owner exited between the read and route check.
                if response_path.stat().st_size > offset:
                    continue
                raise RuntimeError(
                    f"HANDOFF_UNKNOWN: owner route ended while waiting for request {request_id}"
                ) from exc
            if active_route.get("session_id") != route["session_id"]:
                raise RuntimeError(
                    f"HANDOFF_UNKNOWN: owner route changed while waiting for request {request_id}"
                )
            time.sleep(0.05)
        raise RuntimeError(
            f"HANDOFF_UNKNOWN: delivery/completion unknown for {request_id}; inspect {response_path} before retrying"
        )
