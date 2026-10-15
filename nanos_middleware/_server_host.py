"""Detached stdin owner. Its per-run private socket survives manager restarts."""

import json
import math
import os
import secrets
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

# Executable as a file without relying on installed package or caller's cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nanos_middleware.memory import (
    cgroup_oom,
    linux_group_rss,
    memory_snapshot,
    prepare_cgroup,
)
from nanos_middleware.runtime import _linux_identity, _read, _windows_identity, _write


def bounded_console_write(process, command, timeout=2):
    """A wedged engine stdin must not stop the helper's resource guard/queue."""
    data = (command + "\n").encode()
    if os.name == "nt":

        def write():
            process.stdin.write(data)
            process.stdin.flush()

        previous = getattr(process, "console_writer", None)
        if previous and previous.is_alive():
            raise TimeoutError("Console write still pending; delivery unknown")
        errors = []

        def guarded_write():
            try:
                write()
            except Exception as error:
                errors.append(error)

        worker = threading.Thread(target=guarded_write, daemon=True)
        process.console_writer = worker
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            raise TimeoutError("Console write watchdog expired; delivery unknown")
        if errors:
            raise errors[0]
    else:
        fd = process.stdin.fileno()
        os.set_blocking(fd, False)
        deadline = time.monotonic() + timeout
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                raise TimeoutError(
                    "Console write watchdog expired; partial delivery unknown"
                )
            try:
                count = os.write(fd, data)
                data = data[count:]
            except BlockingIOError:
                continue


def main(path):
    launch = json.loads(Path(path).read_text())
    process = None
    record = None
    memory_group = None
    owned_windows_nodes = {}
    guard_stop = threading.Event()
    state_lock = threading.Lock()

    def persist_record():
        with state_lock:
            _write(launch["state"], dict(record))

    def persist_exit_status():
        if process is None or not isinstance(record, dict):
            return
        exit_code = process.poll()
        if exit_code is None:
            return
        with state_lock:
            record["process_exit_code"] = exit_code
            record["process_exited_at"] = time.time()
            _write(launch["state"], dict(record))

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
                limit_mb = launch.get("max_memory_mb", 1024)
                memory_group = prepare_cgroup(
                    launch["run_id"],
                    limit_mb,
                    launch.get("memory_cgroup_root"),
                    required=launch.get("require_cgroup", False),
                )
                engine_args = launch["args"]
                if memory_group:
                    engine_args = [
                        sys.executable,
                        str(Path(__file__).with_name("_limited_exec.py")),
                        path,
                        str(memory_group),
                    ]
                process = subprocess.Popen(
                    engine_args,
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
                    port=launch.get("port"),
                    ports=launch.get("ports"),
                    owner=launch.get("owner", {}),
                    spawn_time=time.time(),
                    max_memory_mb=limit_mb,
                    memory_cgroup_root=launch.get("memory_cgroup_root"),
                    require_cgroup=launch.get("require_cgroup", False),
                    memory_diagnostic=(
                        "CGROUP_UNAVAILABLE: configured root "
                        + str(launch["memory_cgroup_root"])
                        + " could not establish containment; using sampled RSS watchdog"
                        if launch.get("memory_cgroup_root")
                        and limit_mb
                        and not memory_group
                        else None
                    ),
                    memory=memory_snapshot(
                        limit_mb,
                        0,
                        "cgroup-v2"
                        if memory_group
                        else "rss-watchdog"
                        if limit_mb
                        else "unlimited",
                        launch["run_id"],
                        memory_group,
                    ),
                )
                if not windows:
                    record["host"] = dict(
                        kind="server_host",
                        platform="linux",
                        pid=os.getpid(),
                        identity=_linux_identity(os.getpid()),
                        context=launch["context"],
                        root=launch["root"],
                        owner=launch.get("owner", {}),
                        run_id=launch["run_id"],
                        process_group=os.getpgrp(),
                    )
                persist_record()
                if not windows and limit_mb:

                    def memory_guard():
                        while not guard_stop.wait(0.05):
                            usage = linux_group_rss(os.getpgrp(), os.getpid())
                            if usage <= limit_mb * 1024 * 1024 and not cgroup_oom(
                                memory_group
                            ):
                                continue
                            observed = memory_snapshot(
                                limit_mb,
                                usage,
                                record["memory"]["backend"],
                                launch["run_id"],
                                memory_group,
                            )
                            record["memory_failure"] = dict(
                                code="SERVER_MEMORY_LIMIT_EXCEEDED",
                                **observed,
                                log=launch["log"],
                            )
                            record["error"] = (
                                "SERVER_MEMORY_LIMIT_EXCEEDED: "
                                + json.dumps(record["memory_failure"])
                            )
                            persist_record()
                            log.write((record["error"] + "\n").encode())
                            # The helper is the still-live anchor of this private group.
                            # Terminate it too so its finally block kills/reaps the tree.
                            os.killpg(os.getpgrp(), signal.SIGTERM)
                            return

                    threading.Thread(target=memory_guard, daemon=True).start()
                deadline = (
                    time.monotonic() + launch["timeout"] if launch["timeout"] else None
                )
                last_memory_write = 0
                while True:
                    if not windows:
                        rss = linux_group_rss(os.getpgrp(), os.getpid())
                    else:
                        from nanos_middleware.runtime import _windows_snapshot

                        snapshot = _windows_snapshot()
                        owned = {process.pid}
                        for _ in range(len(snapshot)):
                            children = {
                                pid
                                for pid, node in snapshot.items()
                                if node.get("parent") in owned
                            }
                            if children <= owned:
                                break
                            owned |= children
                        actual = snapshot.get(process.pid)
                        if actual and actual.get("identity") != identity:
                            raise RuntimeError("Memory guard server identity changed")
                        if actual:
                            for pid in owned:
                                if pid in snapshot:
                                    prior = owned_windows_nodes.get(pid)
                                    if (
                                        prior
                                        and prior["identity"]
                                        != snapshot[pid]["identity"]
                                    ):
                                        raise RuntimeError(
                                            "Memory guard descendant identity changed"
                                        )
                                    owned_windows_nodes[pid] = snapshot[pid]
                        rss = sum(
                            int(snapshot[pid].get("rss_bytes", 0))
                            for pid, node in owned_windows_nodes.items()
                            if pid in snapshot
                            and snapshot[pid]["identity"] == node["identity"]
                        )
                    record["memory"] = memory_snapshot(
                        limit_mb,
                        rss,
                        record["memory"]["backend"],
                        launch["run_id"],
                        memory_group,
                    )
                    if limit_mb and (
                        rss > limit_mb * 1024 * 1024 or cgroup_oom(memory_group)
                    ):
                        record["memory_failure"] = dict(
                            code="SERVER_MEMORY_LIMIT_EXCEEDED",
                            **record["memory"],
                            log=launch["log"],
                        )
                        record["error"] = "SERVER_MEMORY_LIMIT_EXCEEDED: " + json.dumps(
                            record["memory_failure"]
                        )
                        persist_record()
                        log.write((record["error"] + "\n").encode())
                        if windows:
                            from nanos_middleware.runtime import _windows_actions

                            _windows_actions(
                                list(reversed(list(owned_windows_nodes.values()))),
                                "terminate",
                            )
                        elif process.poll() is None:
                            process.kill()
                        break
                    if time.monotonic() - last_memory_write >= 0.5:
                        persist_record()
                        last_memory_write = time.monotonic()
                    if process.poll() is not None:
                        persist_exit_status()
                        break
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
                            request_deadline = time.monotonic() + 2
                            while not data.endswith(b"\n"):
                                conn.settimeout(
                                    max(0.001, request_deadline - time.monotonic())
                                )
                                if time.monotonic() >= request_deadline:
                                    raise TimeoutError(
                                        "IPC request read watchdog expired"
                                    )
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
                                bounded_console_write(process, command)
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
                persist_exit_status()
    except Exception as exc:
        record = _read(launch["state"], {})
        record["error"] = str(exc)
        persist_record()
        raise
    finally:
        guard_stop.set()
        if memory_group:
            record = _read(launch["state"], {})
            if record.get("memory"):
                record["memory"].update(
                    memory_snapshot(
                        launch.get("max_memory_mb", 1024),
                        record["memory"].get("rss_bytes", 0),
                        "cgroup-v2",
                        launch["run_id"],
                        memory_group,
                    )
                )
                persist_record()
            try:
                (memory_group / "cgroup.kill").write_text("1")
            except OSError:
                pass
            cleanup_deadline = time.monotonic() + 2
            while True:
                try:
                    memory_group.rmdir()
                    break
                except OSError as error:
                    if time.monotonic() >= cleanup_deadline:
                        record = _read(launch["state"], {})
                        record["cgroup_cleanup_error"] = str(error)
                        record["cgroup_cleanup_path"] = str(memory_group)
                        persist_record()
                        break
                    time.sleep(0.05)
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
