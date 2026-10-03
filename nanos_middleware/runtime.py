"""Ownership-checked runtime API. No cwd changes or global process discovery."""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path


class RuntimeError(Exception):
    """A runtime operation could not establish safe ownership or completion."""


@dataclass(frozen=True)
class RuntimeContext:
    root: Path
    state_dir: Path
    server_executable: Path | None = None
    client_executable: Path | None = None

    def __post_init__(self):
        for name in ("root", "state_dir", "server_executable", "client_executable"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, Path(value).absolute())
        if not self.root.is_dir():
            raise ValueError(f"Server root does not exist: {self.root}")


def _write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(data, file)
    os.replace(tmp, path)


def _read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def _powershell(script):
    script = "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); $OutputEncoding = [Console]::OutputEncoding; $ErrorActionPreference = 'Stop'; " + script
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    exe = "powershell.exe" if sys.platform != "win32" else "powershell"
    result = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                            capture_output=True, timeout=20)
    stderr = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else result.stderr
    stdout = result.stdout.decode("utf-8", errors="replace") if isinstance(result.stdout, bytes) else result.stdout
    if result.returncode:
        raise RuntimeError(stderr.strip() or "PowerShell operation failed")
    return stdout.strip().lstrip("\ufeff")


def _psquote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _windows_identity(pid):
    raw = _powershell(
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
        "if($p){@{identity=$p.CreationDate.ToUniversalTime().ToString('o'); "
        "executable=$p.ExecutablePath; command=$p.CommandLine}|ConvertTo-Json -Compress}")
    return json.loads(raw) if raw else None


def _linux_identity(pid):
    # /proc stat comm can contain spaces and parentheses; split after its final ')'.
    stat = Path(f"/proc/{int(pid)}/stat").read_text()
    fields = stat[stat.rfind(")") + 2:].split()
    if fields[0] == "Z":
        return None
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return f"{boot}:{fields[19]}"


class Runtime:
    def __init__(self, context: RuntimeContext):
        self.context = context
        context.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_path = context.state_dir / "runtime_server.json"
        self.clients_path = context.state_dir / "runtime_clients.json"

    def _owned(self, record):
        return bool(isinstance(record, dict) and record.get("context") == str(self.context.state_dir)
                    and record.get("root") == str(self.context.root) and record.get("identity"))

    def process_status(self, record):
        if not self._owned(record):
            return "unknown"
        try:
            identity = (_windows_identity(record["pid"]) if record.get("platform") == "windows"
                        else _linux_identity(record["pid"]))
            actual = identity.get("identity") if isinstance(identity, dict) else identity
            return "alive" if actual == record["identity"] else "dead"
        except (FileNotFoundError, ProcessLookupError):
            return "dead"
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
            return "unknown"

    def _record(self):
        return _read(self.state_path)

    def owned_server(self):
        return self._record()

    def owned_clients(self):
        return _read(self.clients_path, [])

    def start_server(self, offline=True, timeout=0, port=None, extra_args="", custom_settings=None):
        if timeout < 0:
            raise ValueError("timeout must be non-negative")
        previous = self._record()
        if previous:
            status = self.process_status(previous)
            if status == "alive":
                raise RuntimeError("Context already owns a live server; stop it before starting")
            if status == "unknown":
                raise RuntimeError("Cannot verify prior server ownership")
        exe = self.context.server_executable
        if exe is None:
            names = ("NanosWorldServer.exe",) if sys.platform == "win32" else ("NanosWorldServer", "NanosWorldServer.sh")
            exe = next((self.context.root / name for name in names if (self.context.root / name).is_file()), None)
        if exe is None or not exe.is_file():
            raise FileNotFoundError(f"Server executable missing in {self.context.root}")
        # Engine's shell launcher cd's to the resolved binary directory. Invoke
        # its adjacent binary directly so an isolated root remains the cwd.
        if exe.suffix == ".sh" and exe.with_suffix("").is_file():
            exe = exe.with_suffix("")
        if sys.platform != "win32" and exe.suffix == ".exe":
            raise RuntimeError("Use the native Linux server under WSL; Windows server interop identity is unsupported")
        args = [str(exe)]
        if offline:
            args.append("--offline")
        if port is not None:
            args.extend(["--port", str(int(port))])
        if custom_settings is not None:
            args.extend(["--custom_settings", str(custom_settings)])
        args.extend(shlex.split(extra_args) if isinstance(extra_args, str) else extra_args)
        run_id = secrets.token_hex(12)
        run_dir = self.context.state_dir / ("ipc-" + run_id)
        run_dir.mkdir(mode=0o700)
        channel_dir = Path(tempfile.mkdtemp(prefix="nanos-ipc-"))
        channel = channel_dir / "console.sock"
        # Unix sockets have a small path limit. Refuse before launching.
        if len(os.fsencode(channel)) >= 104:
            channel_dir.rmdir()
            raise RuntimeError("State path is too long for a Unix command socket")
        launch = dict(args=args, root=str(self.context.root), state=str(self.state_path),
                      context=str(self.context.state_dir), run_id=run_id, token=secrets.token_hex(32),
                      channel=str(channel), log=str(self.context.state_dir / ("server-" + run_id + ".log")),
                      offline=bool(offline), timeout=timeout, library_dir=str(exe.resolve().parent), platform="windows" if sys.platform == "win32" else "linux")
        launch_path = run_dir / "launch.json"
        _write(launch_path, launch)
        helper_log = open(run_dir / "helper.log", "ab", buffering=0)
        try:
            helper = subprocess.Popen([sys.executable, str(Path(__file__).with_name("_server_host.py")), str(launch_path)],
                                      stdin=subprocess.DEVNULL, stdout=helper_log, stderr=helper_log,
                                      start_new_session=True, close_fds=True)
        finally:
            helper_log.close()
        # The helper waits for a gate before spawning: persist its identity
        # first, so a crash never leaves an unrecorded runtime child.
        host_identity = _windows_identity(helper.pid)["identity"] if sys.platform == "win32" else _linux_identity(helper.pid)
        pending = dict(kind="server_host", platform=launch["platform"], pid=helper.pid,
                       identity=host_identity, context=str(self.context.state_dir),
                       root=str(self.context.root), run_id=run_id, channel=str(channel),
                       log=launch["log"], pending_launch=True)
        _write(self.state_path, pending)
        (run_dir / "go").touch(mode=0o600)
        # Retain/reap only this helper handle; manager reconstruction uses JSON.
        threading.Thread(target=helper.wait, daemon=True).start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            record = self._record()
            if record and record.get("run_id") == run_id:
                if record.get("error"):
                    raise RuntimeError(record["error"])
                if record.get("pending_launch"):
                    time.sleep(0.02)
                    continue
                if self.process_status(record) == "alive":
                    return record
                raise RuntimeError(f"Server exited at launch; inspect {launch['log']}")
            if helper.poll() is not None:
                raise RuntimeError(f"Server helper exited; inspect {run_dir / 'helper.log'}")
            time.sleep(0.02)
        raise RuntimeError(f"Server helper startup timed out; inspect {run_dir / 'helper.log'}")

    def _request(self, record, command):
        if self.process_status(record) != "alive":
            raise RuntimeError("Target server identity is not alive")
        transport = socket.AF_INET if record.get("transport") == "tcp" else socket.AF_UNIX
        with socket.socket(transport, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(tuple(record["channel"]) if transport == socket.AF_INET else record["channel"])
            sock.sendall(json.dumps({"token": record["token"], "command": command}).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
                if len(data) > 65536:
                    raise RuntimeError("Oversized command response")
        reply = json.loads(data)
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error", "Command failed"))
        return reply

    def stop_server(self, record=None):
        record = record or self._record()
        if record is None:
            return True
        if not self._owned(record) or record.get("kind") not in ("server", "server_host"):
            raise RuntimeError("Server record belongs to another context or lacks identity")
        status = self.process_status(record)
        if status == "unknown":
            raise RuntimeError("Cannot verify server identity; refusing termination")
        if status == "dead":
            return True
        # Kill only the verified leader. The helper launched it in a private
        # process session; helper reaps its owned child and closes the channel.
        if record.get("platform") == "windows":
            script = (f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={record['pid']}'; "
                      f"if($p -and $p.CreationDate.ToUniversalTime().ToString('o') -eq {_psquote(record['identity'])})"
                      f"{{Stop-Process -Id {record['pid']} -ErrorAction Stop}}")
            _powershell(script)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and self.process_status(record) == "alive":
                time.sleep(0.1)
            if self.process_status(record) != "dead":
                raise RuntimeError("Server termination could not be verified")
            return True
        pidfd = os.pidfd_open(record["pid"])
        try:
            if self.process_status(record) != "alive":
                raise RuntimeError("Server identity changed before termination")
            signal.pidfd_send_signal(pidfd, signal.SIGTERM)
        finally:
            os.close(pidfd)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.process_status(record) == "alive":
            time.sleep(0.05)
        if self.process_status(record) == "alive":
            pidfd = os.pidfd_open(record["pid"])
            try:
                if self.process_status(record) == "alive":
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            finally:
                os.close(pidfd)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and self.process_status(record) == "alive":
            time.sleep(0.05)
        if self.process_status(record) != "dead":
            raise RuntimeError("Server termination could not be verified")
        return True

    def checkpoint(self):
        record = self._record()
        if not record or not self._owned(record):
            raise RuntimeError("No owned server run")
        path = Path(record["log"])
        stat = path.stat()
        return {"run_id": record["run_id"], "inode": stat.st_ino, "offset": stat.st_size}

    def read_log_page(self, cursor=None, max_bytes=65536):
        """Read a bounded byte page and return an opaque continuation cursor."""
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= 1024 * 1024:
            raise ValueError("max_bytes must be an integer between 1 and 1048576")
        if cursor is not None:
            if not isinstance(cursor, dict) or set(cursor) != {"run_id", "inode", "offset"}:
                raise ValueError("Expected a checkpoint with run_id, inode and offset")
            if not isinstance(cursor["run_id"], str):
                raise ValueError("Checkpoint run_id must be a string")
            for key in ("inode", "offset"):
                if isinstance(cursor[key], bool) or not isinstance(cursor[key], int) or cursor[key] < 0:
                    raise ValueError(f"Checkpoint {key} must be a non-negative integer")
        record = self._record()
        if record is None:
            if cursor is not None:
                raise RuntimeError("Checkpoint has no owned server run")
            return {"output": "", "cursor": None, "truncated_before": False, "has_more": False}
        if not self._owned(record):
            raise RuntimeError("Log record belongs to another context")
        if cursor is not None and cursor["run_id"] != record["run_id"]:
            raise RuntimeError("Checkpoint belongs to a different server run")
        try:
            with Path(record["log"]).open("rb") as file:
                stat = os.fstat(file.fileno())
                if cursor is not None:
                    if cursor["inode"] != stat.st_ino or cursor["offset"] > stat.st_size:
                        raise RuntimeError("Checkpoint log was rotated or truncated")
                    offset = cursor["offset"]
                else:
                    offset = max(0, stat.st_size - max_bytes)
                file.seek(offset)
                data = file.read(min(max_bytes, stat.st_size - offset))
                next_offset = offset + len(data)
                next_cursor = {"run_id": record["run_id"], "inode": stat.st_ino, "offset": next_offset}
                return {"output": data.decode("utf-8", errors="replace"), "cursor": next_cursor,
                        "truncated_before": cursor is None and offset > 0,
                        "has_more": next_offset < os.fstat(file.fileno()).st_size}
        except FileNotFoundError:
            if cursor is not None:
                raise RuntimeError("Checkpoint log is missing")
            return {"output": "", "cursor": None, "truncated_before": False, "has_more": False}

    def logs(self, cursor=None, max_bytes=1024 * 1024):
        record = self._record()
        if not record:
            return ""
        if not self._owned(record):
            raise RuntimeError("Log record belongs to another context")
        path = Path(record["log"])
        if cursor and cursor.get("run_id") != record["run_id"]:
            raise RuntimeError("Checkpoint belongs to a different server run")
        try:
            with path.open("rb") as file:
                stat = os.fstat(file.fileno())
                if cursor:
                    if cursor.get("inode") != stat.st_ino or cursor["offset"] > stat.st_size:
                        raise RuntimeError("Checkpoint log was rotated or truncated")
                    file.seek(cursor["offset"])
                if max_bytes is not None and stat.st_size - file.tell() > max_bytes:
                    file.seek(stat.st_size - max_bytes)
                return file.read().decode("utf-8", errors="replace")
        except FileNotFoundError:
            if cursor:
                raise RuntimeError("Checkpoint log is missing")
            return ""

    def execute(self, command):
        if not command or "\n" in command or "\r" in command:
            raise ValueError("Command must be one nonempty console line")
        return self._request(self._record(), command)["cursor"]

    def signals(self, cursor=None):
        text = self.logs(cursor, max_bytes=None)
        record = self._record()
        connected, ready = {}, set()
        connections = 0
        disconnections = 0
        ready_events = 0
        for line in text.splitlines():
            match = re.search(r"Player '([^']+)'.*has connected!", line)
            if match:
                name = match[1]
                connected[name] = connected.get(name, 0) + 1
                connections += 1
            if "[middleware] Readiness reset" in line:
                ready.clear()
            match = re.search(r"\[middleware\] Player ready: (.+?) \(ID: (\d+)\)", line)
            if match:
                ready.add((match[1], match[2]))
                ready_events += 1
            match = re.search(r"Player '([^']+)'.*has disconnected", line)
            if match:
                name = match[1]
                connected[name] = max(0, connected.get(name, 0) - 1)
                matching = sorted(item for item in ready if item[0] == name)
                if matching:
                    ready.discard(matching[0])
                disconnections += 1
        started = bool(re.search(r"SUCCESS\s+Server started!", text))
        steam = "successfully connected to Steam" in text
        alive = self.process_status(record) if record else "dead"
        started = started and alive == "alive"
        steam = steam and alive == "alive"
        current = self.signals() if cursor else None
        current_connected = current["clients_connected"] if current else sum(connected.values())
        return {"server_started": started, "steam_connected": steam,
                "server_ready": started and (steam or bool(record and record.get("offline"))),
                "clients_connected": sum(connected.values()) if alive == "alive" else 0, "clients_ready": len(ready) if alive == "alive" else 0,
                "connections_total": connections, "client_ready_events": ready_events,
                "disconnections_total": disconnections,
                "client_disconnected": alive == "alive" and disconnections > 0 and current_connected == 0,
                "clients_connected_current": current_connected if alive == "alive" else 0,
                "connected_players": [name for name, n in connected.items() for _ in range(n)],
                "ready_players": sorted(name for name, _ in ready), "process_status": alive}

    def wait(self, signal, count=1, cursor=None, timeout=120, pattern=None):
        if signal not in {"server_started", "steam_connected", "server_ready", "client_connected", "client_ready", "client_disconnected", "pattern"}:
            raise ValueError(f"Unknown signal: {signal}")
        if signal == "pattern" and not pattern:
            raise ValueError("pattern wait requires a nonempty pattern")
        if count < 1 or timeout < 0:
            raise ValueError("count must be positive and timeout non-negative")
        deadline = time.monotonic() + timeout
        while True:
            snapshot = self.signals(cursor)
            if snapshot["process_status"] != "alive":
                raise RuntimeError(f"Target server is {snapshot['process_status']} while waiting for {signal}")
            value = sum(pattern.lower() in line.lower() for line in self.logs(cursor, max_bytes=None).splitlines()) if signal == "pattern" else snapshot.get({"client_connected": "clients_connected", "client_ready": "clients_ready"}.get(signal, signal))
            if (value >= count if signal in ("client_connected", "client_ready", "pattern") else value):
                return snapshot
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for {signal}: {snapshot}")
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def _client_path(self):
        if self.context.client_executable:
            return self.context.client_executable
        for game in ("nanos-world", "nanos-world-playtest"):
            roots = [Path(r"C:\Program Files (x86)\Steam\steamapps\common")] if sys.platform == "win32" else [Path(f"/mnt/{drive}/Program Files (x86)/Steam/steamapps/common") for drive in "cde"]
            for root in roots:
                path = root / game / "NanosWorld.exe"
                if path.exists():
                    return path
        raise FileNotFoundError("Windows NanosWorld.exe missing; client testing is optional")

    def start_clients(self, count, game_port, light=True, timeout=0, connect=None, extra_args=""):
        if count < 1 or timeout < 0 or not 1 <= int(game_port) <= 65535:
            raise ValueError("Invalid client count, timeout or port")
        exe = self._client_path()
        address = connect or f"127.0.0.1:{int(game_port)}"
        if sys.platform != "win32" and (os.environ.get("WSL_DISTRO_NAME") or "microsoft" in Path("/proc/version").read_text().lower()):
            host, _, port = address.rpartition(":")
            if host.lower() in ("127.0.0.1", "localhost", "::1"):
                result = subprocess.run(["hostname", "-I"], capture_output=True, text=True, check=True)
                ip = next((ip for ip in result.stdout.split() if not ip.startswith("127.")), None)
                if not ip:
                    raise RuntimeError("Cannot resolve WSL UDP address")
                address = f"{ip}:{port}"
        windows_exe = str(exe)
        if sys.platform != "win32":
            result = subprocess.run(["wslpath", "-w", str(exe)], capture_output=True, text=True, check=True)
            windows_exe = result.stdout.strip()
        args = ["-playtest", "+connect", address]
        if light:
            args.extend(["-nullrhi", "-log"])
        args.extend(shlex.split(extra_args) if isinstance(extra_args, str) else extra_args)
        records = _read(self.clients_path, [])
        spawned = []
        try:
            for _ in range(count):
                # Start-Process -PassThru resolves the actual Windows PID, not
                # WSL's /init wrapper or an ambiguous process-name difference.
                uncertain = {"kind": "client", "platform": "windows",
                             "context": str(self.context.state_dir), "root": str(self.context.root),
                             "run_id": secrets.token_hex(12), "connect": address, "ownership_uncertain": True,
                             "executable": windows_exe, "timeout": timeout, "spawn_time": time.time(), "light": light}
                records.append(uncertain)
                _write(self.clients_path, records)
                launch_args = args + ["-nanos-session-" + uncertain["run_id"]]
                raw = _powershell(f"$p=Start-Process -FilePath {_psquote(windows_exe)} -ArgumentList {_psquote(subprocess.list2cmdline(launch_args))} -PassThru; $p.Id")
                pid = int(raw)
                uncertain["pid"] = pid
                _write(self.clients_path, records)
                identity = _windows_identity(pid)
                if not identity or not identity.get("identity") or not identity.get("command") or not re.search(r"(?:^|\s)\+connect\s+\"?" + re.escape(address) + r"(?:\"?\s|\"?$)", identity["command"]):
                    raise RuntimeError(f"Cannot verify spawned client PID {pid}; no fallback process was selected")
                if not identity.get("executable") or identity["executable"].casefold() != windows_exe.casefold():
                    raise RuntimeError(f"Spawned client PID {pid} has an unexpected executable")
                record = {"kind": "client", "platform": "windows", "pid": pid, "identity": identity["identity"],
                          "context": str(self.context.state_dir), "root": str(self.context.root),
                          "connect": address, "spawn_time": time.time(), "timeout": timeout,
                          "run_id": uncertain["run_id"], "light": light, "executable": windows_exe}
                records.remove(uncertain)
                records.append(record)
                spawned.append(record)
                _write(self.clients_path, records)
                if timeout:
                    subprocess.Popen([sys.executable, str(Path(__file__).with_name("_client_watch.py")),
                                      str(self.context.root), str(self.context.state_dir), json.dumps(record)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
            return spawned
        except Exception:
            self.stop_clients(spawned)
            raise

    def recover_clients(self):
        """Resolve only durable uniquely tagged launch intents; never adopt by name."""
        records = self.owned_clients()
        changed = False
        for record in records:
            if not record.get("ownership_uncertain") or not record.get("executable"):
                continue
            marker = "-nanos-session-" + record["run_id"]
            script = ("@(Get-CimInstance Win32_Process -Filter " +
                      _psquote("CommandLine LIKE '%" + marker + "%'") +
                      " | ForEach-Object {@{pid=$_.ProcessId; identity=$_.CreationDate.ToUniversalTime().ToString('o'); "
                      "executable=$_.ExecutablePath; command=$_.CommandLine}}) | ConvertTo-Json -Compress")
            try:
                raw = _powershell(script)
                candidates = json.loads(raw) if raw else []
                if isinstance(candidates, dict):
                    candidates = [candidates]
                verified = [candidate for candidate in candidates
                            if candidate.get("identity") and candidate.get("executable", "").casefold() == record["executable"].casefold()
                            and re.search(r"(?:^|\s)" + re.escape(marker) + r"(?:\s|$)", candidate.get("command", ""))
                            and re.search(r"(?:^|\s)\+connect\s+\"?" + re.escape(record["connect"]) + r"(?:\"?\s|\"?$)", candidate.get("command", ""))]
                if len(verified) == 1:
                    record.update(pid=int(verified[0]["pid"]), identity=verified[0]["identity"], ownership_uncertain=False)
                    changed = True
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                continue
        if changed:
            _write(self.clients_path, records)
        return records

    def stop_clients(self, records=None):
        selected = list(_read(self.clients_path, []) if records is None else records)
        for record in selected:
            if not self._owned(record) or record.get("kind") != "client":
                raise RuntimeError("Client record lacks verified context ownership")
            status = self.process_status(record)
            if status == "unknown":
                raise RuntimeError("Cannot verify client identity; refusing termination")
            if status == "dead":
                continue
            # Recheck CreationDate within the same PowerShell operation used
            # for exact-PID termination to narrow the PID reuse race.
            script = (f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={record['pid']}'; "
                      f"if($p -and $p.CreationDate.ToUniversalTime().ToString('o') -eq {_psquote(record['identity'])})"
                      f"{{Stop-Process -Id {record['pid']} -ErrorAction Stop}}")
            _powershell(script)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and self.process_status(record) == "alive":
                time.sleep(0.1)
            if self.process_status(record) != "dead":
                raise RuntimeError("Client termination could not be verified")
        ids = {record["run_id"] for record in selected}
        _write(self.clients_path, [record for record in _read(self.clients_path, []) if record.get("run_id") not in ids])
        return True
