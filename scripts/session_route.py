"""Authenticated route metadata for retained JSONL owner sessions."""

import json
import os
import secrets
import stat
import threading
import time
from pathlib import Path

ROUTE_TTL = 10


def execution_context():
    context = {"launcher_pid": os.getpid()}
    for name, path in (
        ("pid_namespace", "/proc/self/ns/pid"),
        ("network_namespace", "/proc/self/ns/net"),
        ("boot_id", "/proc/sys/kernel/random/boot_id"),
    ):
        try:
            context[name] = (
                Path(path).read_text().strip()
                if name == "boot_id"
                else os.readlink(path)
            )
        except OSError:
            pass
    return context


def context_directory(workspace, context):
    return (
        Path(workspace)
        / ".logs"
        / (
            Path("standalone")
            if context == "standalone"
            else Path("contexts") / context
        )
    )


def _atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class OwnerRoute:
    """Publish a heartbeat while one retained file session owns the route."""

    def __init__(self, route_path, workspace, context, request_path, response_path):
        self.path = Path(route_path).resolve()
        self.root = Path(workspace).resolve()
        self.request_path = Path(request_path).resolve()
        self.response_path = Path(response_path).resolve()
        self.context = context
        state_dir = context_directory(self.root, context).resolve()
        if self.path != state_dir / "session_route.json":
            raise ValueError("Owner route must use the selected runtime context")
        if any(
            not path.is_relative_to(self.root)
            for path in (self.request_path, self.response_path)
        ):
            raise ValueError("Session files must be inside the workspace")
        if self.request_path == self.response_path:
            raise ValueError("Request and response files must differ")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._secure_transport_files()
        self.session_id = secrets.token_hex(16)
        self.route_owner = execution_context()
        self.value = {
            "schema": 1,
            "session_id": self.session_id,
            "workspace": str(self.root),
            "context": self.context,
            "state_dir": str(state_dir),
            "request_file": str(self.request_path),
            "response_file": str(self.response_path),
            "request_identity": self._identity(self.request_path),
            "response_identity": self._identity(self.response_path),
            "token": secrets.token_hex(32),
            "owner": self.route_owner,
            "heartbeat": time.time(),
        }
        if self.path.exists():
            try:
                old = json.loads(self.path.read_text(encoding="utf-8"))
                if (
                    isinstance(old, dict)
                    and old.get("workspace") == str(self.root)
                    and 0 <= time.time() - old.get("heartbeat", 0) < ROUTE_TTL
                ):
                    raise RuntimeError(
                        "An active owner route already exists for this runtime context"
                    )
            except (OSError, ValueError, TypeError):
                pass
        self._write()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)
        self.thread.start()

    @staticmethod
    def _identity(path):
        info = Path(path).stat()
        return [info.st_dev, info.st_ino]

    def _secure_transport_files(self):
        if os.name == "nt":
            return
        for path in (self.request_path, self.response_path):
            if path.is_symlink():
                raise ValueError("Handoff transport files cannot be symbolic links")
            info = path.stat()
            if info.st_uid != os.getuid():
                raise ValueError("Handoff transport files must be owned by this user")
            os.chmod(path, 0o600)

    def _write(self):
        self.value["heartbeat"] = time.time()
        _atomic_json(self.path, self.value)

    def _heartbeat(self):
        while not self.stopped.wait(1):
            try:
                self._write()
            except OSError:
                return

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=2)
        try:
            current = json.loads(self.path.read_text(encoding="utf-8"))
            if current.get("session_id") == self.session_id:
                self.path.unlink()
        except (OSError, ValueError, AttributeError):
            pass


def load_route(route_path, workspace, context):
    """Read and validate a fresh route without trusting its PID across namespaces."""
    path = Path(route_path)
    try:
        route = json.loads(path.read_text(encoding="utf-8"))
        info = path.lstat()
    except (OSError, ValueError) as exc:
        raise RuntimeError("No retained owner route is available") from exc
    if not stat.S_ISREG(info.st_mode) or (
        os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
    ):
        raise RuntimeError("Owner route permissions or ownership are invalid")
    expected_root = str(Path(workspace).resolve())
    expected_state = str(context_directory(workspace, context).resolve())
    if (
        not isinstance(route, dict)
        or route.get("schema") != 1
        or route.get("workspace") != expected_root
        or route.get("context") != context
        or route.get("state_dir") != expected_state
        or not isinstance(route.get("session_id"), str)
        or len(route["session_id"]) != 32
        or not isinstance(route.get("token"), str)
        or len(route["token"]) != 64
        or not isinstance(route.get("owner"), dict)
        or not isinstance(route.get("request_file"), str)
        or not isinstance(route.get("response_file"), str)
    ):
        raise RuntimeError(
            "Owner route does not match this workspace and runtime context"
        )
    if (
        not isinstance(route.get("heartbeat"), (int, float))
        or not 0 <= time.time() - route["heartbeat"] < ROUTE_TTL
    ):
        raise RuntimeError("Owner route is expired; runtime state was preserved")
    for key in ("request_file", "response_file"):
        target = Path(route.get(key, "")).resolve()
        if not target.is_relative_to(Path(workspace).resolve()):
            raise RuntimeError("Owner route points outside this workspace")
        route[key] = str(target)
    if route["request_file"] == route["response_file"]:
        raise RuntimeError("Owner route transport files are invalid")
    for key in ("request_file", "response_file"):
        try:
            identity = OwnerRoute._identity(route[key])
        except OSError as exc:
            raise RuntimeError("Owner route transport files are unavailable") from exc
        if identity != route.get(key.replace("_file", "_identity")):
            raise RuntimeError(
                "Owner route transport file identity changed; runtime state was preserved"
            )
    return route
