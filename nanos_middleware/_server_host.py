"""Detached stdin owner. Its per-run private socket survives manager restarts."""

import json
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

# Executable as a file without relying on installed package or caller's cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nanos_middleware.runtime import _linux_identity, _read, _windows_identity, _write


def main(path):
    launch = json.loads(Path(path).read_text())
    process = None

    def terminate(signum, frame):
        raise KeyboardInterrupt("Host termination requested")

    signal.signal(signal.SIGTERM, terminate)
    gate = Path(path).with_name("go")
    deadline = time.monotonic() + 10
    while not gate.exists():
        if time.monotonic() >= deadline:
            return
        time.sleep(0.02)
    channel = Path(launch["channel"])
    try:
        windows = launch.get("platform") == "windows"
        with socket.socket(
            socket.AF_INET if windows else socket.AF_UNIX, socket.SOCK_STREAM
        ) as server:
            server.bind(("127.0.0.1", 0) if windows else str(channel))
            if not windows:
                os.chmod(channel, 0o600)
            server.listen(8)
            server.settimeout(0.1)
            environment = os.environ.copy()
            library_paths = [
                str(Path(launch["root"]) / "linux64"),
                launch["root"],
                str(Path(launch["library_dir"]) / "linux64"),
                launch["library_dir"],
            ]
            environment["LD_LIBRARY_PATH"] = os.pathsep.join(
                library_paths + [environment.get("LD_LIBRARY_PATH", "")]
            )
            with open(launch["log"], "ab", buffering=0) as log:
                process = subprocess.Popen(
                    launch["args"],
                    cwd=launch["root"],
                    env=environment,
                    stdin=subprocess.PIPE,
                    stdout=log,
                    stderr=log,
                    start_new_session=windows,
                )
                identity = (
                    _windows_identity(process.pid)["identity"]
                    if windows
                    else _linux_identity(process.pid)
                )
                if not identity:
                    raise RuntimeError(
                        "Server exited before process identity was recorded"
                    )
                replies = {}
                record = dict(
                    request_ids=True,
                    installation=launch.get("installation"),
                    kind="server",
                    platform=launch["platform"],
                    pid=process.pid,
                    identity=identity,
                    context=launch["context"],
                    root=launch["root"],
                    run_id=launch["run_id"],
                    channel=list(server.getsockname()) if windows else str(channel),
                    transport="tcp" if windows else "unix",
                    token=launch["token"],
                    log=launch["log"],
                    offline=launch["offline"],
                    timeout=launch["timeout"],
                    spawn_time=time.time(),
                )
                if not windows:
                    record["host"] = dict(
                        kind="server_host",
                        platform="linux",
                        pid=os.getpid(),
                        identity=_linux_identity(os.getpid()),
                        context=launch["context"],
                        root=launch["root"],
                        run_id=launch["run_id"],
                        process_group=os.getpgrp(),
                    )
                _write(launch["state"], record)
                deadline = (
                    time.monotonic() + launch["timeout"] if launch["timeout"] else None
                )
                while process.poll() is None:
                    if deadline and time.monotonic() >= deadline:
                        log.write(b"[Auto-Stop] Context server timeout expired\n")
                        process.terminate()
                        try:
                            process.wait(timeout=4)
                        except subprocess.TimeoutExpired:
                            process.kill()
                        break
                    try:
                        conn, _ = server.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        try:
                            conn.settimeout(2)
                            data = b""
                            while not data.endswith(b"\n"):
                                chunk = conn.recv(4096)
                                if not chunk:
                                    break
                                data += chunk
                                if len(data) > 65536:
                                    raise ValueError("Request too large")
                            request = json.loads(data)
                            if not secrets.compare_digest(
                                str(request.get("token", "")), launch["token"]
                            ):
                                raise ValueError("IPC authentication failed")
                            command = request["command"]
                            if (
                                not isinstance(command, str)
                                or not command
                                or "\n" in command
                                or "\r" in command
                            ):
                                raise ValueError("Expected a single console command")
                            request_id = request.get("request_id")
                            if request_id is not None and (
                                not isinstance(request_id, str)
                                or len(request_id) != 32
                                or any(
                                    char not in "0123456789abcdef"
                                    for char in request_id
                                )
                            ):
                                raise ValueError("Invalid request ID")
                            now = time.monotonic()
                            replies = {
                                key: value
                                for key, value in replies.items()
                                if now - value[0] < 60
                            }
                            cached = replies.get(request_id) if request_id else None
                            if cached:
                                if cached[1] != command:
                                    raise ValueError(
                                        "Request ID belongs to a different command"
                                    )
                                reply = cached[2]
                            else:
                                expires = request.get("expires")
                                if expires is not None and (
                                    isinstance(expires, bool)
                                    or not isinstance(expires, (int, float))
                                    or not math.isfinite(expires)
                                    or expires < time.time()
                                ):
                                    raise ValueError(
                                        "Request expired or invalid; console command was not dispatched"
                                    )
                                if request_id and len(replies) >= 256:
                                    raise ValueError(
                                        "Too many recent commands; request was not dispatched"
                                    )
                                stat = os.stat(launch["log"])
                                cursor = dict(
                                    run_id=launch["run_id"],
                                    inode=stat.st_ino,
                                    offset=stat.st_size,
                                )
                                # Retain unknown delivery too: a write failure must never replay a partial command.
                                reply = dict(
                                    ok=False,
                                    error="Console delivery unknown; inspect runtime logs",
                                )
                                if request_id:
                                    replies[request_id] = (now, command, reply)
                                process.stdin.write((command + "\n").encode())
                                process.stdin.flush()
                                reply = dict(ok=True, cursor=cursor)
                                if request_id:
                                    replies[request_id] = (
                                        time.monotonic(),
                                        command,
                                        reply,
                                    )
                        except Exception as exc:
                            reply = dict(ok=False, error=str(exc))
                        try:
                            conn.sendall(json.dumps(reply).encode() + b"\n")
                        except OSError:
                            # The caller may retry the same request ID after a lost reply.
                            pass
                process.wait()
    except Exception as exc:
        record = _read(launch["state"], {})
        record["error"] = str(exc)
        _write(launch["state"], record)
        raise
    finally:
        if launch.get("platform") == "linux":
            # This host is the still-live anchor of a private session/group.
            # All ordinary engine descendants inherit it. Only this host
            # signals its own group, eliminating caller-side PGID reuse races.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            os.killpg(os.getpgrp(), signal.SIGTERM)
            if process:
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    pass
            try:
                channel.unlink(missing_ok=True)
                channel.parent.rmdir()
            finally:
                os.killpg(os.getpgrp(), signal.SIGKILL)
        else:
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            channel.unlink(missing_ok=True)
            channel.parent.rmdir()


if __name__ == "__main__":
    main(sys.argv[1])
