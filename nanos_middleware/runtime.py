"""Ownership-checked runtime API. No cwd changes or global process discovery."""

from __future__ import annotations

import base64
import json
import math
import ntpath
import os
import re
import secrets
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime
from functools import wraps
from pathlib import Path

from .client_launch import (
    DEFAULT_LAUNCH_PROBE_SECONDS,
    LAUNCH_BLOCK_FILENAME,
    RECOVERY_COMMAND,
    RECOVERY_GUIDANCE,
    SCOPE_HOST_WIDE_UNATTRIBUTED,
    SCOPE_STALE_OR_PEER,
    attribute_launch_log,
    client_log_directory,
    compose_launch_failure,
    log_signature,
)
from .console import format_console_command
from .server_diagnostics import (
    PORT_CONFLICT_MESSAGE,
    configured_ports,
    context_matches,
    execution_context,
    port_conflicts,
)
from .versions import installation


class RuntimeError(Exception):
    """A runtime operation could not establish safe ownership or completion."""


def _exclusive_launch_state(operation):
    """Prevent administrative eviction from racing another caller's launch."""

    @wraps(operation)
    def invoke(self, *args, **kwargs):
        lock_path = self.context.state_dir / "runtime_admin.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as lock:
            try:
                if os.name == "nt":
                    import msvcrt

                    if os.fstat(lock.fileno()).st_size == 0:
                        lock.write(b"0")
                        lock.flush()
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise RuntimeError(
                    "Runtime launch or administrative cleanup is in progress; retry later"
                ) from error
            try:
                return operation(self, *args, **kwargs)
            finally:
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    return invoke


class ClientPreflightError(RuntimeError):
    def __init__(self, evidence, message):
        super().__init__(message)
        self.evidence = evidence


class ClientLaunchError(RuntimeError):
    """A client launch failed with classified, launch-scoped log evidence."""

    def __init__(self, evidence, message):
        super().__init__(message)
        self.evidence = evidence


@dataclass(frozen=True)
class RuntimeContext:
    root: Path
    state_dir: Path
    server_executable: Path | None = None
    client_executable: Path | None = None
    windows_host_dir: Path | None = None
    version_policy: str = "allow_unknown"
    memory_cgroup_root: Path | None = None
    require_cgroup: bool = False

    def __post_init__(self):
        if self.version_policy not in ("reject_unknown", "allow_unknown"):
            raise ValueError("Invalid version policy")
        for name in (
            "root",
            "state_dir",
            "server_executable",
            "client_executable",
            "windows_host_dir",
            "memory_cgroup_root",
        ):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, Path(value).absolute())
        if not self.root.is_dir():
            raise ValueError(f"Server root does not exist: {self.root}")


def _replace_file(source, destination):
    """Replace ``destination`` with ``source``, retrying transient Windows locks."""
    deadline = None
    delay = 0.02
    while True:
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if sys.platform != "win32":
                raise
            now = time.monotonic()
            if deadline is None:
                deadline = now + 2.0
            if now >= deadline:
                raise
            time.sleep(min(delay, max(0.0, deadline - now)))
            delay = min(delay * 2, 0.25)


def _same_server_run(first, second):
    """True when both records name the exact same server instance."""
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    return all(
        first.get(key) == second.get(key)
        for key in ("kind", "run_id", "pid", "identity", "channel")
    )


def _write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        _replace_file(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if sys.platform != "win32":
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _recent_log_tail(path, *, max_bytes=16 * 1024, max_lines=12):
    """Read a bounded diagnostic tail from a specific runtime log."""
    if not path:
        return ""
    try:
        with Path(path).open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, size - max_bytes))
            output = stream.read(max_bytes).decode("utf-8", errors="replace")
    except OSError as error:
        return f"[Could not read log: {error}]"
    lines = output.splitlines()
    if size > max_bytes and lines:
        lines[0] = "[Earlier log output omitted] " + lines[0]
    return "\n".join(lines[-max_lines:])


def _startup_failure_details(record, helper_log=None):
    """Format exit status and bounded logs for a failed server startup/readiness wait."""
    details = []
    exit_code = record.get("process_exit_code") if isinstance(record, dict) else None
    if type(exit_code) is int:
        details.append(f"Process exit code: {exit_code}.")

    logs = []
    if isinstance(record, dict) and record.get("log"):
        logs.append(("server", record["log"]))
    if helper_log:
        logs.append(("server helper", helper_log))
    for label, path in logs:
        tail = _recent_log_tail(path)
        if tail:
            details.append(
                f"Recent {label} log (last 12 lines, up to 16 KiB; {path}):\n{tail}"
            )
    return "\n" + "\n".join(details) if details else ""


def _read(path, default=None):
    """Read JSON from ``path``, retrying transient Windows replace locks."""
    deadline = None
    delay = 0.02
    while True:
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except PermissionError:
            if sys.platform != "win32":
                raise
            now = time.monotonic()
            if deadline is None:
                deadline = now + 2.0
            if now >= deadline:
                raise
            time.sleep(min(delay, max(0.0, deadline - now)))
            delay = min(delay * 2, 0.25)


def _powershell(script):
    script = (
        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); $OutputEncoding = [Console]::OutputEncoding; $ErrorActionPreference = 'Stop'; "
        + script
    )
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    exe = "powershell.exe" if sys.platform != "win32" else "powershell"
    result = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        timeout=20,
        **({"creationflags": 0x08000000} if os.name == "nt" else {}),
    )
    stderr = (
        result.stderr.decode("utf-8", errors="replace")
        if isinstance(result.stderr, bytes)
        else result.stderr
    )
    stdout = (
        result.stdout.decode("utf-8", errors="replace")
        if isinstance(result.stdout, bytes)
        else result.stdout
    )
    if result.returncode:
        if "#< CLIXML" in stderr:
            try:
                tree = ET.fromstring(stderr[stderr.index("<Objs") :])
                errors = [
                    element.text or ""
                    for element in tree.iter()
                    if element.tag.endswith("}S") and element.get("S") == "Error"
                ]
                stderr = " ".join(errors) or "PowerShell operation failed"
                stderr = re.sub(
                    r"_x([0-9a-fA-F]{4})_", lambda match: chr(int(match[1], 16)), stderr
                )
            except (ET.ParseError, ValueError):
                stderr = "PowerShell operation failed (unreadable error stream)"
        diagnostic = " ".join(stderr.split()) or "PowerShell operation failed"
        if (
            sys.platform != "win32"
            and "UtilBindVsockAnyPort" in diagnostic
            and "socket failed" in diagnostic
        ):
            raise RuntimeError(
                "WSL_INTEROP_UNAVAILABLE: Windows interoperability is blocked in this execution context. "
                "For client operations, start or recover the Windows bridge outside the sandbox with "
                "runner.py --workspace <operator-workspace> host start --repair-stale, "
                "then pass --host-dir <operator-workspace>/.logs/windows-host before the client or session command. "
                "Managed runtimes use RuntimeContext.windows_host_dir. "
                f"Original diagnostic: {diagnostic}"
            )
        raise RuntimeError(diagnostic)
    return stdout.strip().lstrip("\ufeff")


def _psquote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _windows_identity(pid):
    raw = _powershell(
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
        "if($p){@{identity=$p.CreationDate.ToUniversalTime().ToString('o'); "
        "pid=$p.ProcessId; parent=$p.ParentProcessId; executable=$p.ExecutablePath; command=$p.CommandLine}|ConvertTo-Json -Compress}"
    )
    return json.loads(raw) if raw else None


def _windows_children(pid):
    raw = _powershell(
        f"@(Get-CimInstance Win32_Process -Filter 'ParentProcessId={int(pid)}' | "
        "ForEach-Object {@{pid=$_.ProcessId; parent=$_.ParentProcessId; "
        "identity=$_.CreationDate.ToUniversalTime().ToString('o'); "
        "executable=$_.ExecutablePath; name=$_.Name; command=$_.CommandLine; rss_bytes=[long]$_.WorkingSetSize}}) | ConvertTo-Json -Compress"
    )
    value = json.loads(raw) if raw else []
    return [value] if isinstance(value, dict) else value


def _windows_snapshot(pids=None):
    """One CIM call; ownership is evaluated from exact identities/graphs below."""
    if pids is not None and not pids:
        return {}
    query = "Get-CimInstance Win32_Process"
    if pids is not None:
        query += " -Filter " + _psquote(
            " OR ".join(f"ProcessId={int(pid)}" for pid in sorted(set(pids)))
        )
    raw = _powershell(
        "@("
        + query
        + " | ForEach-Object {@{pid=$_.ProcessId; parent=$_.ParentProcessId; "
        "identity=$_.CreationDate.ToUniversalTime().ToString('o'); "
        "executable=$_.ExecutablePath; name=$_.Name; command=$_.CommandLine; rss_bytes=[long]$_.WorkingSetSize}}) | ConvertTo-Json -Compress"
    )
    values = json.loads(raw) if raw else []
    if isinstance(values, dict):
        values = [values]
    if not isinstance(values, list) or any(
        not isinstance(value, dict) or not isinstance(value.get("pid"), int)
        for value in values
    ):
        raise ValueError("Unexpected Windows process snapshot")
    if len({value["pid"] for value in values}) != len(values):
        raise ValueError("Duplicate PID in Windows process snapshot")
    return {value["pid"]: value for value in values}


def _windows_actions(nodes, action):
    """Pin each process handle before exact CIM verification and native action."""
    if action not in ("close", "terminate"):
        raise ValueError("Unknown pinned Windows action")
    payload = json.dumps(
        [{key: node[key] for key in ("pid", "identity")} for node in nodes]
    )
    native = """using System; using System.Runtime.InteropServices;
public static class NanosPinnedProcess {
[DllImport("kernel32.dll", SetLastError=true)] public static extern IntPtr OpenProcess(uint access,bool inherit,int pid);
[DllImport("kernel32.dll", SetLastError=true)] public static extern bool CloseHandle(IntPtr handle);
[DllImport("kernel32.dll", SetLastError=true)] public static extern bool TerminateProcess(IntPtr handle,uint code);
[DllImport("kernel32.dll", SetLastError=true)] public static extern uint WaitForSingleObject(IntPtr handle,uint milliseconds);
}"""
    script = (
        "Add-Type -TypeDefinition "
        + _psquote(native)
        + "; $action="
        + _psquote(action)
        + "; $nodes=ConvertFrom-Json "
        + _psquote(payload)
        + "; $results=@(); foreach($node in $nodes){"
        "$handle=[NanosPinnedProcess]::OpenProcess(0x00101001,$false,[int]$node.pid); "
        "if($handle -eq [IntPtr]::Zero){$err=[Runtime.InteropServices.Marshal]::GetLastWin32Error(); "
        "if($err -eq 87){$results+=@{pid=$node.pid;status='dead'};continue}; throw ('OpenProcess failed '+$err)}; "
        "try{if([NanosPinnedProcess]::WaitForSingleObject($handle,0) -eq 0){"
        "$results+=@{pid=$node.pid;status='dead'};continue}; "
        "$begin=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0; "
        "$p=Get-CimInstance Win32_Process -Filter ('ProcessId='+$node.pid); "
        "if(-not $p){if([NanosPinnedProcess]::WaitForSingleObject($handle,0) -eq 0){"
        "$results+=@{pid=$node.pid;status='dead'};continue};throw 'Pinned process inspection failed'}; "
        "if($p.CreationDate.ToUniversalTime().ToString('o') -ne $node.identity){"
        "$results+=@{pid=$node.pid;status='mismatch'};continue}; "
        "if($action -eq 'close'){try{$g=Get-Process -Id $node.pid; $null=$g.CloseMainWindow(); "
        "$results+=@{pid=$node.pid;status='closing';verified_at=$begin}}catch{"
        "if([NanosPinnedProcess]::WaitForSingleObject($handle,0) -ne 0){throw}; "
        "$results+=@{pid=$node.pid;status='dead'}}}else{"
        "$terminated=$false; $err=0; for($attempt=0;$attempt -lt 3;$attempt++){"
        "if([NanosPinnedProcess]::WaitForSingleObject($handle,0) -eq 0){$terminated=$true;break}; "
        "if([NanosPinnedProcess]::TerminateProcess($handle,1)){$terminated=$true;break}; "
        "$err=[Runtime.InteropServices.Marshal]::GetLastWin32Error(); "
        "if([NanosPinnedProcess]::WaitForSingleObject($handle,500) -eq 0){$terminated=$true;break}}; "
        "if(-not $terminated){throw ('CLIENT_CHILD_EXIT_PENDING: Pinned termination failed Win32 error '+$err)}; "
        "if([NanosPinnedProcess]::WaitForSingleObject($handle,5000) -ne 0){throw 'Pinned termination wait failed'}; "
        "$results+=@{pid=$node.pid;status='terminated';verified_at=$begin}}"
        "}finally{$null=[NanosPinnedProcess]::CloseHandle($handle)}}; "
        "ConvertTo-Json -InputObject @($results) -Compress"
    )
    raw = _powershell(script)
    result = json.loads(raw) if raw else []
    return [result] if isinstance(result, dict) else result


def _child_born_after(child, parent):
    try:
        return datetime.fromisoformat(child["identity"]) > datetime.fromisoformat(
            parent["identity"]
        )
    except (TypeError, ValueError, KeyError):
        return False


def _shipping_path(executable):
    return ntpath.join(
        ntpath.dirname(executable),
        "NanosWorld",
        "Binaries",
        "Win64",
        "NanosWorld-Win64-Shipping.exe",
    )


def _linux_identity(pid):
    # /proc stat comm can contain spaces and parentheses; split after its final ')'.
    stat = Path(f"/proc/{int(pid)}/stat").read_text()
    fields = stat[stat.rfind(")") + 2 :].split()
    if fields[0] == "Z":
        return None
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return f"{boot}:{fields[19]}"


def _linux_descends_from(pid, ancestor):
    """Require a current parent chain to the pinned engine, not numeric group membership."""
    seen = set()
    while pid != ancestor:
        if pid <= 1 or pid in seen:
            return False
        seen.add(pid)
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rfind(")") + 2 :].split()
        pid = int(fields[1])
    return True


def _linux_group_members(host):
    """Inspect a recorded private group; this grants no termination authority."""
    members = []
    group = host.get("process_group", host["pid"])
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        pid = int(path.name)
        try:
            if os.getpgid(pid) == group and os.getsid(pid) == host["pid"]:
                identity = _linux_identity(pid)
                if identity:
                    members.append(
                        dict(host, kind="descendant", pid=pid, identity=identity)
                    )
        except (FileNotFoundError, ProcessLookupError):
            continue
    return members


class Runtime:
    def __init__(self, context: RuntimeContext):
        self.context = context
        from .windows_bridge import WindowsBridge

        self.bridge = (
            WindowsBridge(context.windows_host_dir)
            if context.windows_host_dir
            else None
        )
        context.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_path = context.state_dir / "runtime_server.json"
        self.clients_path = context.state_dir / "runtime_clients.json"
        self.client_history_path = context.state_dir / "runtime_clients_history.json"

    @_exclusive_launch_state
    def clean_stale_state(self, *, force=False, reason="", records=()):
        """Archive dead state; force acknowledges inaccessible processes are gone.

        This never terminates a process and never permits eviction of a verified
        live process. A dead launcher alone does not prove its children exited.
        Operators must quiesce other callers before using this administrative API.
        """
        if force and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError(
                "Forced eviction requires a reason and acknowledgement that processes are gone"
            )
        paths = [
            self.state_path,
            self.clients_path,
            self.context.state_dir / "runtime_client.json",
        ]
        found = list(records)
        for path in paths:
            data = _read(path)
            if data:
                found.extend(data if isinstance(data, list) else [data])
        for record in found:
            if (
                not isinstance(record, dict)
                or record.get("context") != str(self.context.state_dir)
                or record.get("root") != str(self.context.root)
            ):
                raise RuntimeError(
                    "State does not belong to this runtime context; retained"
                )
            status = self.process_status(record)
            if status == "alive":
                raise RuntimeError(
                    "Live runtime must be stopped through verified teardown; state retained"
                )
            if status != "dead" and force and context_matches(record.get("owner", {})):
                raise RuntimeError(
                    "Ownership uncertain in the current context; inspect and stop exact processes before eviction"
                )
            if status != "dead" and not force:
                raise RuntimeError(
                    "Ownership uncertain or inaccessible; use force with a reason only after checking the owning host"
                )
        # Restrict socket cleanup to recorded Unix sockets, never arbitrary files.
        sockets = []
        for record in found:
            channel = record.get("channel")
            if not isinstance(channel, str):
                continue
            path = Path(channel)
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISSOCK(mode):
                raise RuntimeError("Recorded channel is not a socket; retained")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except (ConnectionRefusedError, FileNotFoundError):
                    pass
                except OSError as error:
                    raise RuntimeError(
                        "Cannot verify orphaned socket; retained"
                    ) from error
                else:
                    raise RuntimeError(
                        "Recorded channel is still accepting connections; retained"
                    )
            sockets.append(path)
        existing = [path for path in paths if path.exists()]
        if not existing and not sockets and not found:
            return {"archive": None, "evicted": []}
        archive = (
            self.context.state_dir
            / "evicted"
            / (str(time.time_ns()) + "-" + secrets.token_hex(4))
        )
        archive.mkdir(parents=True, mode=0o700)
        _write(
            archive / "eviction.json",
            {
                "reason": reason.strip(),
                "forced": force,
                "at": time.time(),
                "records": found,
                "sockets": [str(p) for p in sockets],
            },
        )
        for path in existing:
            path.replace(archive / path.name)
        for path in sockets:
            path.unlink(missing_ok=True)
        return {"archive": str(archive), "evicted": [str(p) for p in existing]}

    def _windows_snapshot(self, pids=None):
        if self.bridge is None:
            return _windows_snapshot(pids)
        rows = self.bridge.request("runtime_snapshot", {"pids": pids})
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or type(row.get("pid")) is not int for row in rows
        ):
            raise RuntimeError("Invalid Windows host snapshot")
        if len({row["pid"] for row in rows}) != len(rows):
            raise RuntimeError("Duplicate PID in Windows host snapshot")
        return {row["pid"]: row for row in rows}

    def _windows_identity(self, pid):
        return (
            self._windows_snapshot([pid]).get(pid)
            if self.bridge
            else _windows_identity(pid)
        )

    def _windows_actions(self, nodes, action):
        if self.bridge is None:
            return _windows_actions(nodes, action)
        # Subtract the 2 s WSL/Windows clock-skew margin so a PID reused within
        # that window cannot appear born before the parent was verified alive.
        checked_at = time.time() - 2.0
        snapshot = self._windows_snapshot([node["pid"] for node in nodes])
        live_nodes = []
        for node in nodes:
            if snapshot.get(node["pid"], {}).get("identity") == node.get("identity"):
                node["verified_at"] = max(node.get("verified_at") or 0.0, checked_at)
                live_nodes.append(node)
        if not live_nodes:
            return []
        return self.bridge.request(
            "runtime_actions", {"nodes": live_nodes, "action": action}
        )

    def _owned(self, record):
        return bool(
            isinstance(record, dict)
            and record.get("context") == str(self.context.state_dir)
            and record.get("root") == str(self.context.root)
            and record.get("identity")
        )

    def _single_process_status(self, record):
        if not self._owned(record):
            return "unknown"
        if not context_matches(record.get("owner", {})):
            return "unknown"
        try:
            identity = (
                self._windows_identity(record["pid"])
                if record.get("platform") == "windows"
                else _linux_identity(record["pid"])
            )
            actual = (
                identity.get("identity") if isinstance(identity, dict) else identity
            )
            return "alive" if actual == record["identity"] else "dead"
        except (FileNotFoundError, ProcessLookupError):
            return "dead"
        except (
            OSError,
            ValueError,
            KeyError,
            RuntimeError,
            subprocess.SubprocessError,
        ):
            return "unknown"

    def _client_runtime(self, record):
        """Recorded client transport remains authoritative across invocations."""
        directory = record.get("windows_host_dir")
        if (
            record.get("kind") == "client"
            and directory
            and record.get("root") == str(self.context.root)
            and record.get("context") == str(self.context.state_dir)
            and Path(directory).absolute() != self.context.windows_host_dir
        ):
            return Runtime(replace(self.context, windows_host_dir=Path(directory)))
        return self

    def process_status(self, record):
        if isinstance(record, dict):
            routed = self._client_runtime(record)
            if routed is not self:
                return routed.process_status(record)
        if (
            isinstance(record, dict)
            and record.get("kind") == "server"
            and record.get("platform") == "linux"
        ):
            if record.get("tree_uncertain"):
                return "unknown"
            status = self._single_process_status(record)
            host = record.get("host")
            if status == "dead" and host:
                try:
                    host_status = self._single_process_status(host)
                    if host_status == "alive":
                        try:
                            actual = _linux_identity(record["pid"])
                        except (FileNotFoundError, ProcessLookupError):
                            actual = None
                        if actual is not None and actual != record["identity"]:
                            return "dead"
                        return "alive"
                    if (
                        host_status == "unknown"
                        or host_status == "dead"
                        and _linux_group_members(host)
                    ):
                        return "unknown"
                except OSError:
                    return "unknown"
            return status
        if (
            isinstance(record, dict)
            and record.get("kind") == "client"
            and record.get("platform") == "windows"
        ):
            if record.get("context") != str(self.context.state_dir) or record.get(
                "root"
            ) != str(self.context.root):
                return "unknown"
            if not record.get("processes"):
                # Legacy launcher-only identities cannot prove the game exited.
                return (
                    "alive"
                    if self._single_process_status(record) == "alive"
                    else "unknown"
                )
            try:
                snapshot = self._windows_snapshot(
                    [node["pid"] for node in record["processes"]]
                )
                statuses = [
                    "alive"
                    if snapshot.get(node["pid"], {}).get("identity") == node["identity"]
                    else "dead"
                    for node in record["processes"]
                ]
            except (
                OSError,
                TypeError,
                ValueError,
                RuntimeError,
                subprocess.SubprocessError,
            ):
                return "unknown"
            if "alive" in statuses:
                return "alive"
            if record.get("tree_uncertain") or not record.get("verified_tree"):
                return "unknown"
            return "dead"
        return self._single_process_status(record)

    def _persist_client(self, record):
        history = _read(self.client_history_path, [])
        if any(
            r.get("run_id") == record.get("run_id") and r.get("stop_status") == "dead"
            for r in history
        ):
            return
        if any(
            r.get("run_id") == record.get("run_id")
            and r.get("stop_status") == "abandoned"
            for r in history
        ):
            raise RuntimeError(
                "Client ownership was explicitly abandoned by the operator"
            )
        records = _read(self.clients_path, [])
        for index, stored in enumerate(records):
            if stored.get("run_id") == record.get("run_id"):
                records[index] = record
                _write(self.clients_path, records)
                return
        records.append(record)
        _write(self.clients_path, records)

    def _tagged_shipping(self, record, snapshot=None):
        marker = "-nanos-session-" + record["run_id"]
        script = (
            "@(Get-CimInstance Win32_Process -Filter "
            + _psquote("CommandLine LIKE '%" + marker + "%'")
            + " | ForEach-Object {@{pid=$_.ProcessId; parent=$_.ParentProcessId; "
            "identity=$_.CreationDate.ToUniversalTime().ToString('o'); "
            "executable=$_.ExecutablePath; name=$_.Name; command=$_.CommandLine; rss_bytes=[long]$_.WorkingSetSize}}) | ConvertTo-Json -Compress"
        )
        if snapshot is None and self.bridge:
            snapshot = self._windows_snapshot()
        if snapshot is None:
            raw = _powershell(script)
            candidates = json.loads(raw) if raw else []
            if isinstance(candidates, dict):
                candidates = [candidates]
        else:
            candidates = list(snapshot.values())
        if not isinstance(candidates, list) or any(
            not isinstance(candidate, dict) for candidate in candidates
        ):
            raise ValueError("Unexpected process identity response")
        expected = _shipping_path(record["executable"])
        verified = [
            candidate
            for candidate in candidates
            if candidate.get("identity")
            and (candidate.get("executable") or "").casefold() == expected.casefold()
            and re.search(
                r"(?:^|\s)" + re.escape(marker) + r"(?:\s|$)",
                (candidate.get("command") or ""),
            )
            and re.search(
                r"(?:^|\s)\+connect\s+\"?"
                + re.escape(record["connect"])
                + r"(?:\"?\s|\"?$)",
                (candidate.get("command") or ""),
            )
        ]
        return verified[0] if len(verified) == 1 else None

    def _refresh_client_tree(self, record, recover=False, snapshots=None):
        """Two identity snapshots anchor only this launch's verified graph."""
        if record.get("context") != str(self.context.state_dir) or record.get(
            "root"
        ) != str(self.context.root):
            raise RuntimeError("Client record belongs to another context")
        routed = self._client_runtime(record)
        if routed is not self:
            result = routed._refresh_client_tree(record, recover=recover)
            self._last_tree_uncertain_settleable = getattr(
                routed, "_last_tree_uncertain_settleable", False
            )
            return result
        try:
            if snapshots is None:
                before_at = time.time()
                before = self._windows_snapshot()
                after = self._windows_snapshot()
            else:
                before_at, before, after = snapshots
        except (
            OSError,
            TypeError,
            ValueError,
            RuntimeError,
            subprocess.SubprocessError,
        ):
            self._last_tree_uncertain_settleable = False
            record["tree_uncertain"] = True
            self._persist_client(record)
            return record
        nodes = {int(node["pid"]): dict(node) for node in record.get("processes", [])}
        if record.get("identity") and record.get("pid") not in nodes:
            nodes[int(record["pid"])] = {
                key: record[key]
                for key in ("pid", "identity", "executable")
                if key in record
            }
        if recover or not record.get("verified_tree"):
            shipping = self._tagged_shipping(record, after)
            if shipping:
                nodes[int(shipping["pid"])] = shipping
                record.update(
                    pid=int(shipping["pid"]),
                    identity=shipping["identity"],
                    verified_tree=True,
                    ownership_uncertain=False,
                )
        children = {}
        for child in after.values():
            children.setdefault(child.get("parent"), []).append(child)
        queue, visited, live_ids = list(nodes.values()), set(), set()
        uncertain = False
        late_child_uncertain = False
        non_settleable = False
        while queue:
            parent = queue.pop(0)
            pid = int(parent["pid"])
            if pid in visited:
                continue
            visited.add(pid)
            if len(visited) > 256:
                uncertain = True
                non_settleable = True
                break
            earlier, current = before.get(pid), after.get(pid)
            if current and current.get("identity") == parent.get("identity"):
                live_ids.add(pid)
            anchored = (
                earlier
                and current
                and earlier.get("identity") == parent.get("identity")
                and current.get("identity") == parent.get("identity")
            )
            if anchored:
                parent["verified_at"] = before_at
                nodes[pid] = parent
            for child in children.get(pid, []):
                child_pid = int(child["pid"])
                if child_pid in nodes:
                    if nodes[child_pid].get("identity") == child.get("identity"):
                        queue.append(nodes[child_pid])
                    continue
                if not child.get("executable") or not _child_born_after(child, parent):
                    continue
                if not anchored:
                    # Expected graceful parent exit does not invalidate saved
                    # descendants. New edges need proof that the old parent
                    # existed at the child's creation, never a reused PID.
                    proof = parent.get("verified_at")
                    try:
                        born = datetime.fromisoformat(child["identity"]).timestamp()
                    except (ValueError, TypeError, KeyError):
                        uncertain = True
                        non_settleable = True
                        continue
                    if proof is None or born > proof:
                        # A presently reused parent owns its own later children;
                        # these are unrelated, not candidates for this context.
                        if (
                            current
                            and current.get("identity") != parent.get("identity")
                            and _child_born_after(child, current)
                        ):
                            continue
                        uncertain = True
                        late_child_uncertain = True
                        continue
                child = dict(child, parent_identity=parent["identity"])
                nodes[child_pid] = child
                queue.append(child)
        expected = _shipping_path(record["executable"]).casefold()
        shipping = [
            node
            for node in nodes.values()
            if (node.get("executable") or "").casefold() == expected
            and int(node["pid"]) in live_ids
        ]
        if len(shipping) == 1:
            record.update(
                pid=int(shipping[0]["pid"]),
                identity=shipping[0]["identity"],
                verified_tree=True,
                ownership_uncertain=False,
            )
        record["processes"] = list(nodes.values())
        record["tree_uncertain"] = uncertain
        self._last_tree_uncertain_settleable = bool(
            uncertain and late_child_uncertain and not non_settleable
        )
        self._persist_client(record)
        return record

    def _settle_client_tree(self, record, timeout=2.0):
        """Refresh the client tree, allowing brief settle time for dying late children."""
        self._refresh_client_tree(record)
        if (
            not record.get("tree_uncertain")
            or not getattr(self, "_last_tree_uncertain_settleable", False)
            or timeout <= 0
        ):
            return record
        deadline = time.monotonic() + timeout
        while (
            record.get("tree_uncertain")
            and getattr(self, "_last_tree_uncertain_settleable", False)
            and time.monotonic() < deadline
        ):
            time.sleep(0.25)
            self._refresh_client_tree(record)
        return record

    def _record(self):
        return _read(self.state_path)

    def owned_server(self):
        return self._record()

    def recorded_clients(self):
        """Read saved client records without inspecting Windows processes.

        These records are not evidence of liveness or authority to stop a PID.
        """
        return _read(self.clients_path, [])

    def owned_clients(self):
        records = self.recorded_clients()
        selected = [
            record
            for record in records
            if record.get("identity") or record.get("processes")
        ]
        groups = {}
        for record in selected:
            route = self._client_runtime(record)
            key = route.context.windows_host_dir
            groups.setdefault(key, (route, []))[1].append(record)
        for route, selected in groups.values():
            try:
                before_at = time.time()
                snapshots = (
                    before_at,
                    route._windows_snapshot(),
                    route._windows_snapshot(),
                )
                for record in selected:
                    route._refresh_client_tree(record, snapshots=snapshots)
            except (
                OSError,
                TypeError,
                ValueError,
                RuntimeError,
                subprocess.SubprocessError,
            ):
                for record in selected:
                    record["tree_uncertain"] = True
                    self._persist_client(record)
        return records

    @_exclusive_launch_state
    def start_server(
        self,
        offline=True,
        timeout=0,
        port=None,
        extra_args="",
        custom_settings=None,
        max_memory_mb=1024,
        memory_cgroup_root=None,
        require_cgroup=None,
    ):
        from .memory import validate_limit

        validate_limit(max_memory_mb)
        require_cgroup = (
            self.context.require_cgroup if require_cgroup is None else require_cgroup
        )
        if type(require_cgroup) is not bool:
            raise ValueError("require_cgroup must be a boolean")
        if require_cgroup and not max_memory_mb:
            raise ValueError("require_cgroup requires a positive memory limit")
        cgroup_root = (
            memory_cgroup_root
            if memory_cgroup_root is not None
            else self.context.memory_cgroup_root
        )
        if cgroup_root is not None:
            cgroup_root = Path(cgroup_root).absolute()
        if timeout < 0:
            raise ValueError("timeout must be non-negative")
        previous = self._record()
        if previous:
            status = self.process_status(previous)
            if status == "alive":
                raise RuntimeError(
                    "Context already owns a live server; stop it before starting"
                )
            if status == "unknown":
                raise RuntimeError("Cannot verify prior server ownership")
        exe = self.context.server_executable
        if exe is None:
            names = (
                ("NanosWorldServer.exe",)
                if sys.platform == "win32"
                else ("NanosWorldServer", "NanosWorldServer.sh")
            )
            exe = next(
                (
                    self.context.root / name
                    for name in names
                    if (self.context.root / name).is_file()
                ),
                None,
            )
        if exe is None or not exe.is_file():
            raise FileNotFoundError(f"Server executable missing in {self.context.root}")
        # Engine's shell launcher cd's to the resolved binary directory. Invoke
        # its adjacent binary directly so an isolated root remains the cwd.
        if exe.suffix == ".sh" and exe.with_suffix("").is_file():
            exe = exe.with_suffix("")
        if sys.platform != "win32" and exe.suffix == ".exe":
            raise RuntimeError(
                "Use the native Linux server under WSL; Windows server interop identity is unsupported"
            )
        args = [str(exe)]
        if offline:
            args.append("--offline")
        if port is not None:
            args.extend(["--port", str(int(port))])
        if custom_settings is not None:
            args.extend(["--custom_settings", str(custom_settings)])
        args.extend(
            shlex.split(extra_args) if isinstance(extra_args, str) else extra_args
        )
        ports = configured_ports(self.context.root, port, args[1:], custom_settings)
        conflicts = port_conflicts(ports)
        if conflicts:
            raise RuntimeError(
                f"{PORT_CONFLICT_MESSAGE} Conflicts: {conflicts}; "
                f"context={self.context.state_dir}; execution={execution_context()}"
            )
        run_id = secrets.token_hex(12)
        game_port = ports[0][1]
        run_dir = self.context.state_dir / ("ipc-" + run_id)
        run_dir.mkdir(mode=0o700)
        channel_dir = Path(tempfile.mkdtemp(prefix="nanos-ipc-"))
        channel = channel_dir / "console.sock"
        # Unix sockets have a small path limit. Refuse before launching.
        if len(os.fsencode(channel)) >= 104:
            channel_dir.rmdir()
            raise RuntimeError("State path is too long for a Unix command socket")
        launch = dict(
            args=args,
            installation=installation(exe, "server"),
            root=str(self.context.root),
            state=str(self.state_path),
            context=str(self.context.state_dir),
            run_id=run_id,
            token=secrets.token_hex(32),
            channel=str(channel),
            log=str(self.context.state_dir / ("server-" + run_id + ".log")),
            offline=bool(offline),
            timeout=timeout,
            port=game_port,
            ports=ports,
            owner=execution_context(),
            library_dir=str(exe.resolve().parent),
            max_memory_mb=max_memory_mb,
            memory_cgroup_root=str(cgroup_root) if cgroup_root is not None else None,
            require_cgroup=require_cgroup,
            platform="windows" if sys.platform == "win32" else "linux",
        )
        launch_path = run_dir / "launch.json"
        _write(launch_path, launch)
        helper_log = os.fdopen(
            os.open(
                run_dir / "helper.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
            ),
            "ab",
            buffering=0,
        )
        try:
            helper = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).with_name("_server_host.py")),
                    str(launch_path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=helper_log,
                stderr=helper_log,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            helper_log.close()
        # The helper waits for a gate before spawning: persist its identity
        # first, so a crash never leaves an unrecorded runtime child.
        try:
            identity = (
                self._windows_identity(helper.pid)
                if sys.platform == "win32"
                else _linux_identity(helper.pid)
            )
            host_identity = (
                identity.get("identity") if isinstance(identity, dict) else identity
            )
        except (FileNotFoundError, ProcessLookupError):
            host_identity = None
        if not host_identity:
            helper.wait(timeout=5)
            raise RuntimeError(
                "Server helper exited before identity capture; inspect "
                f"{run_dir / 'helper.log'}"
                + _startup_failure_details(launch, run_dir / "helper.log")
            )
        pending = dict(
            kind="server_host",
            platform=launch["platform"],
            pid=helper.pid,
            identity=host_identity,
            context=str(self.context.state_dir),
            root=str(self.context.root),
            run_id=run_id,
            channel=str(channel),
            log=launch["log"],
            pending_launch=True,
            owner=launch["owner"],
            ports=ports,
        )
        _write(self.state_path, pending)
        _write(run_dir / "go", {"ready": True})
        # Retain/reap only this helper handle; manager reconstruction uses JSON.
        threading.Thread(target=helper.wait, daemon=True).start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            record = self._record()
            if record and record.get("run_id") == run_id:
                if record.get("error"):
                    raise RuntimeError(
                        record["error"]
                        + _startup_failure_details(record, run_dir / "helper.log")
                    )
                if record.get("pending_launch"):
                    if helper.poll() is not None:
                        raise RuntimeError(
                            "Server helper exited before engine launch; inspect "
                            f"{run_dir / 'helper.log'}"
                            + _startup_failure_details(record, run_dir / "helper.log")
                        )
                    time.sleep(0.02)
                    continue
                if self.process_status(record) == "alive":
                    return record
                raise RuntimeError(
                    "Server exited at launch."
                    + _startup_failure_details(record, run_dir / "helper.log")
                )
            if helper.poll() is not None:
                raise RuntimeError(
                    f"Server helper exited; inspect {run_dir / 'helper.log'}"
                    + _startup_failure_details({}, run_dir / "helper.log")
                )
            time.sleep(0.02)
        raise RuntimeError(
            f"Server helper startup timed out; inspect {run_dir / 'helper.log'}"
            + _startup_failure_details(self._record() or {}, run_dir / "helper.log")
        )

    def _request(self, record, command, *, verbose=False):
        request_id = secrets.token_hex(16)
        cursor = self.checkpoint()
        payload = (
            json.dumps(
                {
                    "token": (record or {}).get("token"),
                    "command": command,
                    "request_id": request_id,
                    "expires": time.time() + 15,
                }
            ).encode()
            + b"\n"
        )
        transport = (
            socket.AF_INET
            if (record or {}).get("transport") == "tcp"
            else socket.AF_UNIX
        )
        for attempt in range(2):
            if self.process_status(record) != "alive":
                raise RuntimeError("Target server identity is not alive")
            try:
                with socket.socket(transport, socket.SOCK_STREAM) as sock:
                    sock.settimeout(5)
                    sock.connect(
                        tuple(record["channel"])
                        if transport == socket.AF_INET
                        else record["channel"]
                    )
                    sock.sendall(payload)
                    data = b""
                    while not data.endswith(b"\n"):
                        chunk = sock.recv(4096)
                        if not chunk:
                            raise ConnectionError(
                                "Console channel closed before acknowledging delivery"
                            )
                        data += chunk
                        if len(data) > 65536:
                            raise RuntimeError("Oversized command response")
                reply = json.loads(data)
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error", "Command failed"))
                return reply
            except (OSError, ConnectionError) as error:
                if attempt or not record.get("request_ids"):
                    try:
                        fresh = self.logs(cursor)
                    except (OSError, ValueError, RuntimeError):
                        fresh = ""
                    echo = "CONSOLE: '" + command + "'"
                    delivery = (
                        "delivered (response lost)"
                        if echo in fresh
                        else "delivery unknown (no fresh console echo)"
                    )
                    raise RuntimeError(
                        "IPC_TIMEOUT: "
                        + delivery
                        + "; request "
                        + request_id
                        + "; inspect runtime logs before retrying"
                    ) from error
            if verbose:
                print(
                    f"[ipc] Retrying request {request_id} after lost connection; console delivery is deduplicated"
                )
            time.sleep(0.05)
        raise RuntimeError("Console delivery unknown")

    @_exclusive_launch_state
    def stop_server(self, record=None, *, kill=False):
        record = record or self._record()
        result = self._stop_server(record, kill=kill)
        # Retire only the exact active record whose teardown just succeeded.
        # Future namespaces must not have to re-prove an already verified stop.
        current = self._record()
        if record and _same_server_run(current, record):
            archive = (
                self.context.state_dir
                / "stopped"
                / (str(time.time_ns()) + "-" + secrets.token_hex(4))
            )
            archive.mkdir(parents=True, mode=0o700)
            _write(self.context.state_dir / "runtime_last_server.json", current)
            _replace_file(self.state_path, archive / self.state_path.name)
        return result

    def _stop_server(self, record=None, *, kill=False):
        record = record or self._record()
        if record is None:
            return True
        if not self._owned(record) or record.get("kind") not in (
            "server",
            "server_host",
        ):
            raise RuntimeError(
                "Server record belongs to another context or lacks identity"
            )
        status = self.process_status(record)
        if status == "unknown":
            raise RuntimeError("Cannot verify server identity; refusing termination")
        if (
            kill
            and record.get("platform") == "linux"
            and self._single_process_status(record) == "alive"
        ):
            pidfd = os.pidfd_open(record["pid"])
            try:
                if self._single_process_status(record) != "alive":
                    raise RuntimeError(
                        "Server identity changed before immediate termination"
                    )
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            finally:
                os.close(pidfd)
        host = record.get("host") if record.get("platform") == "linux" else None
        if host:
            if not self._owned(host) or host.get("kind") != "server_host":
                raise RuntimeError("Server host ownership record is invalid")
            host_status = self._single_process_status(host)
            if host_status == "unknown":
                raise RuntimeError("Cannot verify the server host identity")
            if status == "dead":
                try:
                    actual = _linux_identity(record["pid"])
                except FileNotFoundError:
                    actual = None
                if actual is not None and actual != record["identity"]:
                    # Reused or forged leader PID cannot authorize another kill.
                    return True
            if host_status == "alive":
                try:
                    pidfd = os.pidfd_open(host["pid"])
                    try:
                        if self._single_process_status(host) == "alive":
                            # The verified host signals its own private process group;
                            # the caller never sends a numeric group signal.
                            signal.pidfd_send_signal(pidfd, signal.SIGTERM)
                    finally:
                        os.close(pidfd)
                except ProcessLookupError as error:
                    # The helper can exit after inspection or while signalling
                    # its pinned handle. Only confirmed death permits recovery.
                    host_status = self._single_process_status(host)
                    if host_status != "dead":
                        raise RuntimeError(
                            "Server host exit cannot be verified; ownership retained"
                        ) from error
            if host_status == "dead" and status == "alive":
                return self._stop_orphaned_server(record, host)
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                if (
                    self._single_process_status(host) == "dead"
                    and self._single_process_status(record) == "dead"
                ):
                    if self.process_status(record) != "dead":
                        raise RuntimeError(
                            "Server group exit cannot be verified; ownership retained"
                        )
                    return True
                if (
                    self._single_process_status(host) == "dead"
                    and self._single_process_status(record) == "alive"
                ):
                    return self._stop_orphaned_server(record, host)
                time.sleep(0.05)
            raise RuntimeError(
                "Owned server process-group shutdown could not be verified"
            )
        if status == "dead":
            return True
        # Kill only the verified leader. The helper launched it in a private
        # process session; helper reaps its owned child and closes the channel.
        if record.get("platform") == "windows":
            self._windows_actions([record], "terminate")
            deadline = time.monotonic() + 5
            while (
                time.monotonic() < deadline and self.process_status(record) == "alive"
            ):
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
        deadline = time.monotonic() + (7 if record.get("kind") == "server_host" else 4)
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

    def _stop_orphaned_server(self, record, host):
        """Pin a surviving engine as the anchor of its recorded private group."""
        handles = []
        try:
            engine_fd = os.pidfd_open(record["pid"])
            handles.append((engine_fd, record))
            group = host.get("process_group", host["pid"])
            if (
                self._single_process_status(record) != "alive"
                or os.getpgid(record["pid"]) != group
                or os.getsid(record["pid"]) != host["pid"]
            ):
                raise RuntimeError("Orphaned engine identity or private group changed")
            for path in Path("/proc").iterdir():
                if not path.name.isdigit() or int(path.name) == record["pid"]:
                    continue
                pid = int(path.name)
                try:
                    if os.getpgid(pid) != group or os.getsid(pid) != host["pid"]:
                        continue
                    identity = _linux_identity(pid)
                    if not identity:
                        continue
                    if not _linux_descends_from(pid, record["pid"]):
                        raise RuntimeError(
                            "Unproven orphaned process ancestry; refusing termination"
                        )
                    fd = os.pidfd_open(pid)
                    node = dict(record, pid=pid, identity=identity)
                    handles.append((fd, node))
                    if (
                        self._single_process_status(node) != "alive"
                        or not _linux_descends_from(pid, record["pid"])
                        or os.getpgid(pid) != group
                        or os.getsid(pid) != host["pid"]
                    ):
                        raise RuntimeError("Orphaned descendant identity changed")
                except (FileNotFoundError, ProcessLookupError):
                    continue
            # Numeric group signals are never used. Each discovered member is
            # pinned while the original engine still anchors the private group.
            record["orphan_processes"] = [dict(node) for _, node in handles[1:]]
            current = self._record()
            if current and current.get("run_id") == record.get("run_id"):
                _write(self.state_path, record)
            for fd, node in reversed(handles):
                if self._single_process_status(node) == "alive":
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if all(
                    self._single_process_status(node) == "dead" for _, node in handles
                ):
                    if _linux_group_members(host):
                        record["tree_uncertain"] = True
                        current = self._record()
                        if current and current.get("run_id") == record.get("run_id"):
                            _write(self.state_path, record)
                        raise RuntimeError(
                            "Unrecorded orphaned descendants remain; ownership retained"
                        )
                    return True
                time.sleep(0.05)
            raise RuntimeError("Orphaned server exit could not be verified")
        finally:
            for fd, _ in handles:
                os.close(fd)

    def checkpoint(self):
        record = self._record() or _read(
            self.context.state_dir / "runtime_last_server.json"
        )
        if not record or not self._owned(record):
            raise RuntimeError("No owned server run")
        path = Path(record["log"])
        stat = path.stat()
        return {
            "run_id": record["run_id"],
            "inode": stat.st_ino,
            "offset": stat.st_size,
        }

    def read_log_page(self, cursor=None, max_bytes=65536):
        """Read a bounded byte page and return an opaque continuation cursor."""
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not 1 <= max_bytes <= 1024 * 1024
        ):
            raise ValueError("max_bytes must be an integer between 1 and 1048576")
        if cursor is not None:
            if not isinstance(cursor, dict) or set(cursor) != {
                "run_id",
                "inode",
                "offset",
            }:
                raise ValueError("Expected a checkpoint with run_id, inode and offset")
            if not isinstance(cursor["run_id"], str):
                raise ValueError("Checkpoint run_id must be a string")
            for key in ("inode", "offset"):
                if (
                    isinstance(cursor[key], bool)
                    or not isinstance(cursor[key], int)
                    or cursor[key] < 0
                ):
                    raise ValueError(f"Checkpoint {key} must be a non-negative integer")
        record = self._record() or _read(
            self.context.state_dir / "runtime_last_server.json"
        )
        if record is None:
            if cursor is not None:
                raise RuntimeError("Checkpoint has no owned server run")
            return {
                "output": "",
                "cursor": None,
                "truncated_before": False,
                "has_more": False,
            }
        if not self._owned(record):
            raise RuntimeError("Log record belongs to another context")
        if cursor is not None and cursor["run_id"] != record["run_id"]:
            raise RuntimeError("Checkpoint belongs to a different server run")
        try:
            with Path(record["log"]).open("rb") as file:
                stat = os.fstat(file.fileno())
                if cursor is not None:
                    if (
                        cursor["inode"] != stat.st_ino
                        or cursor["offset"] > stat.st_size
                    ):
                        raise RuntimeError("Checkpoint log was rotated or truncated")
                    offset = cursor["offset"]
                else:
                    offset = max(0, stat.st_size - max_bytes)
                file.seek(offset)
                data = file.read(min(max_bytes, stat.st_size - offset))
                next_offset = offset + len(data)
                next_cursor = {
                    "run_id": record["run_id"],
                    "inode": stat.st_ino,
                    "offset": next_offset,
                }
                return {
                    "output": data.decode("utf-8", errors="replace"),
                    "cursor": next_cursor,
                    "truncated_before": cursor is None and offset > 0,
                    "has_more": next_offset < os.fstat(file.fileno()).st_size,
                }
        except FileNotFoundError:
            if cursor is not None:
                raise RuntimeError("Checkpoint log is missing")
            return {
                "output": "",
                "cursor": None,
                "truncated_before": False,
                "has_more": False,
            }

    def logs(self, cursor=None, max_bytes=1024 * 1024):
        record = self._record() or _read(
            self.context.state_dir / "runtime_last_server.json"
        )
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
                    if (
                        cursor.get("inode") != stat.st_ino
                        or cursor["offset"] > stat.st_size
                    ):
                        raise RuntimeError("Checkpoint log was rotated or truncated")
                    file.seek(cursor["offset"])
                if (
                    not cursor
                    and max_bytes is not None
                    and stat.st_size - file.tell() > max_bytes
                ):
                    file.seek(stat.st_size - max_bytes)
                return file.read(-1 if max_bytes is None else max_bytes).decode(
                    "utf-8", errors="replace"
                )
        except FileNotFoundError:
            if cursor:
                raise RuntimeError("Checkpoint log is missing")
            return ""

    def execute(self, command, *, verbose=False):
        if not isinstance(command, str) or not command.strip():
            raise ValueError("Command must be nonempty text")
        record = self._record()
        if record and record.get("memory_failure"):
            raise RuntimeError(
                "SERVER_MEMORY_LIMIT_EXCEEDED: " + json.dumps(record["memory_failure"])
            )
        command = format_console_command(command)
        if "\n" in command or "\r" in command:
            raise ValueError(
                "Send console batches as separate requests; multiline input requires a Lua header"
            )
        if len(json.dumps({"command": command}).encode("utf-8")) > 65000:
            raise ValueError("Encoded command exceeds the console transport limit")
        return self._request(self._record(), command, verbose=verbose)["cursor"]

    def execute_report(
        self,
        command,
        *,
        wait_for=None,
        timeout=30,
        verbose=False,
        fail_fast=True,
        required_outcome=None,
        package=None,
        staged_probe=None,
    ):
        """Await a nonce-bound diagnostic result; native dispatch is separately labelled.

        Matches the protocol frame `COMMAND_END <request id>`, excluding command
        echoes. `wait_for` is a case-insensitive literal substring match evaluated
        after a successful report. Optional `required_outcome` accepts structured
        `outcome=TOKEN` or JSON `"outcome":"TOKEN"` fields.

        Enforces transport bounds (8192 UTF-8 bytes for arguments, 9000 bytes /
        18,000 hex characters for encoded requests) locally before dispatch,
        raising InputValidationError on overflow. For larger client probes,
        pass ``staged_probe`` pointing at a ``.lua`` file under
        ``Packages/<package>/Client/`` or ``Shared/``; the file is hashed on
        disk and executed via ``Package.LoadFile(...)()`` with the same request
        correlation and output bounds, and the reply carries ``staged_source``.

        Rejected reports carry `report["input_diagnostic"]` (code, truncation
        flags, byte counts, location, redacted excerpt, actionable message). Probes
        evaluating to callables carry `report["probe"]` with executed=False and
        `report["incomplete"]=True`.
        """
        from .commands import (
            DIAGNOSTIC_HEX_LIMIT,
            compile_diagnostic,
            diagnostic_request,
            echoed_source,
            encoded_limit_error,
            parse_report,
            parse_staged_client_command,
            probe_diagnostic,
            resolve_staged_probe,
        )
        from .errors import InputValidationError

        if required_outcome is not None and not wait_for:
            raise InputValidationError("required_outcome requires wait_for")
        staged_source = None
        if staged_probe is not None:
            target = parse_staged_client_command(command)
            loader, staged_source = resolve_staged_probe(
                staged_probe, self.context.root, package=package
            )
            command = f"client_lua_run {target} {loader}"
        request = diagnostic_request(command, package=package)
        if request is None:
            cursor = self.execute(command)
            wait_result = None
            if wait_for:
                wait_result = self.wait(
                    "pattern",
                    pattern=wait_for,
                    cursor=cursor,
                    timeout=timeout,
                    fail_fast=fail_fast,
                    required_outcome=required_outcome,
                    command=command,
                    transport="console",
                )
            return {
                "cursor": cursor,
                "output": self.logs(cursor),
                "status": "observed" if wait_for else "sent",
                "command": command,
                "request_id": None,
                "transport": "console",
                "wait": wait_result,
                "completion": None,
            }
        deadline = time.monotonic() + timeout
        if (
            request["command"] == "client_lua_run"
            and request["args"]
            and request["args"][0].isdigit()
        ):
            roster = self.execute_report(
                "list_players", timeout=max(0, deadline - time.monotonic())
            )
            report = roster.get("report", {})
            text = report.get("output", "")
            players = re.findall(
                r"^  - ID: (\d+) \| Name: (.*?) \| Ping:", text, re.MULTILINE
            )
            count = re.search(
                r"^=== Connected Players \((\d+)\) ===", text, re.MULTILINE
            )
            if (
                report.get("ok")
                and not report.get("truncated")
                and count
                and int(count[1]) == len(players)
            ):
                if int(request["args"][0]) not in [int(pid) for pid, _ in players]:
                    error = (
                        "Player ID "
                        + request["args"][0]
                        + " not found. Connected players: "
                        + ", ".join(pid + ": " + name for pid, name in players)
                    )
                    missing_report = {
                        "id": request["id"],
                        "command": request["command"],
                        "ok": False,
                        "status": "failed",
                        "code": "PLAYER_NOT_CONNECTED",
                        "error": error,
                    }
                    missing_result = {
                        "cursor": roster["cursor"],
                        "output": error,
                        "status": "failed",
                        "report": missing_report,
                    }
                    if staged_source is not None:
                        missing_report["staged_source"] = staged_source
                        missing_result["staged_source"] = staged_source
                    return missing_result
        encoded = (
            json.dumps(request, separators=(",", ":"), ensure_ascii=False)
            .encode("utf-8")
            .hex()
        )
        if len(encoded) > DIAGNOSTIC_HEX_LIMIT:
            raise encoded_limit_error(
                request["args"], len(encoded) // 2, len(encoded), package=package
            )
        cursor = self.execute(
            "middleware_command " + encoded, **({"verbose": True} if verbose else {})
        )
        completion = {}
        try:
            completion = (
                self.wait(
                    "pattern",
                    pattern="COMMAND_END " + request["id"] + " ",
                    cursor=cursor,
                    timeout=max(0, deadline - time.monotonic()),
                    request_id=request["id"],
                    command=request["command"],
                    transport="diagnostic_console",
                )
                or {}
            )
        except TimeoutError as error:
            context = dict(getattr(error, "command_context", None) or {})
            context.update(
                request_id=request["id"],
                command=request["command"],
                transport="diagnostic_console",
                completion_observed=False,
                command_completed_without_marker=False,
                diagnosis="completion_missing",
            )
            if staged_source is not None:
                context["staged_source"] = staged_source
            self._set_command_context(error, context)
            if request["command"] == "client_lua_run":
                diagnostics = self._client_diagnostic_snapshot(cursor)
                context["client_diagnostics"] = diagnostics
                base_message = getattr(error, "_command_context_message", None)
                if base_message is None:
                    base_message = str(error).split("; command context: ", 1)[0]
                self._set_command_context(
                    error,
                    context,
                    base_message=base_message
                    + "; client diagnostics: "
                    + json.dumps(diagnostics),
                )
            raise
        output = self.logs(cursor)
        report = parse_report(output, request)
        source = request["args"][-1] if request["args"] else ""
        if not report["ok"] and report.get("code") == "LUA_COMPILE_ERROR":
            # A parse rejection is diagnosed from evidence: the `<eof>` parser
            # position, the byte count the engine echoed back against the bytes
            # submitted, the engine's source line, and a bounded redacted excerpt.
            received = None
            echoed = echoed_source(report.get("output") or "", tag=request["command"])
            if echoed is not None and source and source.startswith(echoed):
                received = len(echoed.encode("utf-8"))
            failure_text = str(report.get("error") or report.get("output") or "")
            failure_text += "".join(
                "\n" + str(client.get("output") or "")
                for client in report.get("clients") or []
                if isinstance(client, dict) and client.get("ok") is False
            )
            report["input_diagnostic"] = compile_diagnostic(
                failure_text, source=source, received=received, package=package
            )
        client_output = None
        if request["command"] == "client_lua_run":
            client_output = self._retain_client_probe(report, request)
            if client_output is not None:
                report["client_output"] = client_output["summary"]
        diagnostics = (
            self._client_diagnostic_snapshot(cursor)
            if request["command"] == "client_lua_run" and not report["ok"]
            else None
        )
        if diagnostics is not None:
            report["diagnostics"] = diagnostics
            output += "\nClient diagnostic snapshot: " + json.dumps(diagnostics)
        probe = None
        if report["ok"] and source:
            # A callable result means the probe body never ran, so the correlated
            # `completed` verdict must not be readable as a completed probe.
            probe = probe_diagnostic(
                "\n".join(
                    [str(report.get("output") or "")]
                    + [
                        str(client.get("output") or "")
                        for client in report.get("clients") or []
                        if isinstance(client, dict)
                    ]
                ),
                source=source,
                package=package,
            )
            if probe is not None:
                report["probe"] = probe
                report["incomplete"] = True
        wait_result = None
        if report["ok"] and wait_for:
            try:
                wait_result = self.wait(
                    "pattern",
                    pattern=wait_for,
                    cursor=cursor,
                    timeout=max(0, deadline - time.monotonic()),
                    fail_fast=fail_fast,
                    required_outcome=required_outcome,
                    request_id=request["id"],
                    command=request["command"],
                    transport="diagnostic_console",
                )
            except TimeoutError as error:
                # The correlated report proved the command completed, but the
                # caller-selected semantic marker is absent. Keep the wait a
                # timeout (never satisfy it implicitly) and say explicitly what
                # was observed, with the request identity and matched window.
                context = dict(getattr(error, "command_context", None) or {})
                context.update(
                    request_id=request["id"],
                    command=request["command"],
                    transport="diagnostic_console",
                    completion_observed=True,
                    completion_status=report.get("status"),
                    completion_ok=report.get("ok"),
                    completion_id=request["id"],
                    completion_checkpoint=completion.get("checkpoint"),
                    command_completed_without_marker=True,
                    diagnosis="command_completed_without_marker",
                )
                if staged_source is not None:
                    context["staged_source"] = staged_source
                self._set_command_context(error, context)
                raise
            output = self.logs(cursor)
        truncated = bool(report.get("truncated")) or bool(
            client_output
            and (client_output["document"].get("truncation") or {}).get("any")
        )
        if staged_source is not None:
            report["staged_source"] = staged_source
        if truncated:
            report["incomplete"] = True
        result = {
            "cursor": cursor,
            "output": output,
            "status": report["status"],
            "report": report,
            "wait": wait_result,
            "request_id": request["id"],
            "transport": "diagnostic_console",
            "truncated": truncated,
            "completion_observed": bool(completion),
            # Structured completion contract: the id-bound protocol frame, never
            # a JSON key order or a source echo. `parse_report` validates the
            # payload fields (id/command/ok/status) independently.
            "completion": {
                "protocol": "COMMAND_END <id> <json>",
                "id": request["id"],
                "command": request["command"],
                "matched_line": completion.get("matched_line"),
                "checkpoint": cursor,
                "run_id": (cursor or {}).get("run_id"),
            },
        }
        if client_output is not None:
            result["client_output"] = client_output["document"]
        if "input_diagnostic" in report:
            result["input_diagnostic"] = report["input_diagnostic"]
        if staged_source is not None:
            result["staged_source"] = staged_source
        if probe is not None:
            result["probe"] = probe
        if probe is not None or truncated:
            result["incomplete"] = True
        return result

    def probe_client_readiness(self, count=1, timeout=30):
        """Prove fresh player command replies without claiming process attribution."""
        if type(count) is not int or count < 1 or timeout < 0:
            raise ValueError("count must be positive and timeout non-negative")
        marker = "client-ready-" + secrets.token_hex(16)
        result = self.execute_report(
            'client_lua_run all return "' + marker + '"', timeout=timeout
        )
        report = result.get("report", {})
        clients = report.get("clients") or []
        players = {
            item.get("player")
            for item in clients
            if item.get("ok") is True
            and marker in item.get("output", "")
            and type(item.get("player")) is int
        }
        return {
            "command_ready": report.get("ok") is True and len(players) >= count,
            "ready_player_ids": sorted(players),
            "request_id": report.get("id"),
            "checkpoint": result.get("cursor"),
            "result": result,
            "process_attribution": "unavailable",
        }

    def _client_diagnostic_snapshot(self, cursor):
        """Health and recent errors are context, never proof of a reply."""
        try:
            health = self.signals()
            lines = self.logs().splitlines()
            errors = [
                line[-512:]
                for line in lines
                if re.search(r"S_ERR|ERROR|ClientError|ClientLuaResult", line)
            ][-8:]
            heartbeats = [line[-512:] for line in lines if "Heartbeat" in line][-16:]
            snapshot = {
                "readiness_health": health,
                "recent_diagnostics": errors,
                "recent_heartbeats": heartbeats,
            }
        except Exception as error:
            return {"unavailable": str(error)[:512]}
        snapshot.update(self._client_output_snapshot(cursor))
        return snapshot

    def _client_output_store(self):
        """Retained attributed client output for this runtime context."""
        store = getattr(self, "_client_output_retention", None)
        if store is None:
            from .client_output import ClientOutputStore

            store = ClientOutputStore(self.context.state_dir / "client_output")
            self._client_output_retention = store
        return store

    def _owned_run(self, *, require=True):
        """The owned server record, refusing another context's session."""
        record = self._record() or _read(self.state_path)
        if record is None:
            if require:
                raise RuntimeError("No owned server run")
            return None
        if not self._owned(record):
            raise RuntimeError("Client output belongs to another context")
        return record

    @staticmethod
    def _client_output_attribution(record):
        """Exact client identity for one retained record, or an explicit none."""
        entries = [
            entry
            for entry in record.get("entries") or []
            if (entry.get("client") or {}).get("player") is not None
        ]
        players = {(entry["client"]["player"]) for entry in entries}
        client = None
        if len(players) == 1:
            client = next(
                entry["client"]
                for entry in entries
                if entry["client"]["player"] in players
            )
        return {
            "session": record.get("run_id"),
            "request_id": record.get("request_id"),
            "command": record.get("command"),
            "target": record.get("target"),
            "client": client,
            "clients": sorted(players),
            "process_attribution": "unavailable",
            "per_client_evidence": True,
            "source": record.get("source") or "server_log_echo",
        }

    @staticmethod
    def _bounded_entries(entries):
        """Keep the entry view bounded; the artifact keeps every retained byte."""
        from .client_output import MAX_DOCUMENT_ENTRIES

        if len(entries) <= MAX_DOCUMENT_ENTRIES:
            return entries, 0
        omitted = len(entries) - MAX_DOCUMENT_ENTRIES
        return entries[-MAX_DOCUMENT_ENTRIES:], omitted

    def _client_output_document(self, record, page=None):
        """Publish one retained record; text only travels in an explicit page."""
        entries, omitted = self._bounded_entries(record.get("entries") or [])
        from .client_output import truncation_summary

        document = {
            "kind": record.get("kind"),
            "run_id": record.get("run_id"),
            "request_id": record.get("request_id"),
            "artifact": record.get("artifact"),
            "entries": entries,
            "truncation": record.get("truncation") or truncation_summary(entries),
            "attribution": self._client_output_attribution(record),
            "not_captured": record.get("not_captured") or [],
            "retained_bytes": record.get("bytes") or 0,
        }
        if omitted:
            document["entries_omitted"] = omitted
            document["entries_note"] = (
                "Older retained entries are omitted from this bounded view; page "
                "the artifact for every retained byte."
            )
        if record.get("kind") == "channel":
            document["observed"] = record.get("observed")
            document["scan"] = record.get("scan")
        if page is not None:
            document.update(page)
        return document

    def _client_output_summary(self, record):
        """Compact in-report view: marks and the cursor, never the entry text."""
        return {
            "kind": record.get("kind"),
            "request_id": record.get("request_id"),
            "artifact": record.get("artifact"),
            "entries": record.get("entries") or [],
            "truncation": record.get("truncation"),
            "attribution": self._client_output_attribution(record),
            "not_captured": record.get("not_captured") or [],
        }

    def _retain_client_probe(self, report, request):
        """Retain a correlated client probe and mark each entry's truncation.

        Returns ``{"document": ..., "summary": ...}`` or ``None`` when the
        report cannot be attributed (retention never invents an entry).
        """
        from .client_output import MAX_PAGE_BYTES

        clients = report.get("clients")
        if not isinstance(clients, list):
            return None
        try:
            record = self._owned_run()
            args = request.get("args") or []
            target = "all"
            if len(args) > 1 and (args[0] == "all" or str(args[0]).isdigit()):
                target = args[0]
            retained = self._client_output_store().retain_probe(
                run_id=record["run_id"],
                request_id=request["id"],
                command=request["command"],
                target=target,
                clients=clients,
                composite_truncated=report.get("truncated") is True,
                composite_output=report.get("output")
                if isinstance(report.get("output"), str)
                else "",
            )
            marks = retained["entries"][1:]
            addressed = [raw for raw in clients if isinstance(raw, dict)]
            for raw, mark in zip(addressed, marks):
                raw["truncated"] = mark["truncated"]
                raw["truncation_evidence"] = mark["truncation_evidence"]
                raw["truncation_detail"] = mark["detail"]
                raw["retained_bytes"] = mark["retained_bytes"]
                raw["remainder"] = mark["remainder"]
            page = self._client_output_store().page(
                retained, max_bytes=min(16384, MAX_PAGE_BYTES), head=True
            )
            return {
                "document": self._client_output_document(retained, page),
                "summary": self._client_output_summary(retained),
            }
        except Exception:
            # Retention is diagnostic; an unwritable state directory must not
            # replace the correlated reply the caller asked for.
            return None

    def _client_output_snapshot(self, cursor, max_bytes=8192):
        """Bounded attributed client output for a failure/timeout snapshot."""
        try:
            record = self._owned_run()
            channel = self._client_output_store().refresh_channel(
                run_id=record["run_id"], source=record.get("log")
            )
            page = self._client_output_store().page(channel, max_bytes=max_bytes)
            document = self._client_output_document(channel, page)
            document["command_cursor"] = cursor
            return {"client_output": document}
        except Exception as error:
            return {
                "client_output": {
                    "unavailable": str(error)[:512],
                    "per_client_evidence": False,
                }
            }

    def client_output_channel(self, cursor=None, max_bytes=65536):
        """Bounded, session-attributed page of client output echoes.

        The channel carries the attributed lines the in-game bridge echoes into
        the owned server log (client evaluation returns and forwarded client
        diagnostics). It is refreshed incrementally on every initial call, so a
        line that arrives after a command completed is still observed. An
        initial call returns a bounded tail; pass the returned cursor to
        ``read_client_output_page`` for the continuation.
        """
        store = self._client_output_store()
        if cursor is not None:
            return self.read_client_output_page(cursor, max_bytes=max_bytes)
        record = self._owned_run()
        channel = store.refresh_channel(
            run_id=record["run_id"], source=record.get("log")
        )
        page = store.page(channel, max_bytes=max_bytes)
        return self._client_output_document(channel, page)

    def client_probe_output(
        self, cursor=None, max_bytes=65536, player=None, request_id=None
    ):
        """Bounded, run-attributed page of one retained client probe result.

        Without a cursor the newest retained probe for this session is selected,
        optionally narrowed to one exact client identity (player ID) or one
        request ID. Output for a different client is never substituted. The
        retained text is paged from its beginning; follow ``cursor`` with
        ``read_client_output_page`` for the remainder.
        """
        if player is not None and (type(player) is not int or player < 1):
            raise ValueError("Client player must be a positive player ID")
        if request_id is not None and not isinstance(request_id, str):
            raise ValueError("Client request id must be a string")
        store = self._client_output_store()
        if cursor is not None:
            page = self.read_client_output_page(cursor, max_bytes=max_bytes)
            clients = (page.get("attribution") or {}).get("clients") or []
            if player is not None and player not in clients:
                raise ValueError(
                    f"Cursor does not describe client output for player {player}"
                )
            if request_id is not None and page.get("request_id") != request_id:
                raise ValueError("Cursor does not describe the requested client probe")
            return page
        record = self._owned_run()
        probe = store.select_probe(
            run_id=record["run_id"], player=player, request_id=request_id
        )
        if probe is None:
            raise RuntimeError(
                "No retained client output for that exact client identity in this session"
            )
        page = store.page(probe, max_bytes=max_bytes, head=True)
        return self._client_output_document(probe, page)

    def read_client_output_page(self, cursor, max_bytes=65536):
        """Continue a retained client output page from an explicit cursor.

        Cursors are validated exactly like log checkpoints: unknown keys,
        foreign sessions, pruned artifacts and rotated/truncated files are
        refused instead of being served from another client's output.
        """
        from .client_output import UnretainedArtifact

        if cursor is None:
            raise ValueError("A client output cursor is required")
        store = self._client_output_store()
        record = self._owned_run()
        try:
            found, page = store.read(cursor, max_bytes)
        except UnretainedArtifact as error:
            raise RuntimeError(str(error)) from error
        if found.get("run_id") != record["run_id"]:
            raise RuntimeError("Client output belongs to a different session")
        return self._client_output_document(found, page)

    def client_health(self):
        failures = []
        server_run = (self._record() or {}).get("run_id")
        for record in self.owned_clients():
            status = self.process_status(record)
            launch_failure = record.get("launch_failure")
            if isinstance(launch_failure, dict) and launch_failure.get("code"):
                # A launch that never obtained a Steam auth ticket stays alive
                # without ever connecting; report the classified reason, not the
                # ordinary liveness status.
                failures.append(
                    {
                        **launch_failure,
                        "pid": record.get("pid"),
                        "process_status": status,
                    }
                )
                continue
            if status != "alive":
                failures.append(
                    {
                        "code": "CLIENT_EXITED"
                        if status == "dead"
                        else "CLIENT_HOST_UNAVAILABLE",
                        "pid": record.get("pid"),
                        "detail": "Owned client process status: " + status,
                    }
                )
            elif record.get("server_run_id") and record["server_run_id"] != server_run:
                failures.append(
                    {
                        "code": "CLIENT_DISCONNECTED",
                        "pid": record.get("pid"),
                        "detail": "Server restarted; stop then start the owned clients",
                    }
                )
            elif self._client_runtime(record).bridge:
                try:
                    health = self._client_runtime(record).bridge.request(
                        "runtime_health", {"entry": record}
                    )
                    if health.get("code"):
                        if health["code"] == "CLIENT_HEALTH_UNAVAILABLE":
                            health = dict(
                                health,
                                process_status=status,
                                predicate="fresh_native_health_snapshot",
                                host=self._client_runtime(
                                    record
                                ).bridge.health_status(),
                            )
                        failures.append(health)
                except (RuntimeError, OSError, ValueError) as error:
                    failures.append(
                        {
                            "code": "CLIENT_HEALTH_UNAVAILABLE",
                            "pid": record.get("pid"),
                            "process_status": status,
                            "health_status": "unavailable",
                            "predicate": "runtime_health",
                            "host": self._client_runtime(record).bridge.health_status(),
                            "detail": str(error),
                        }
                    )
            elif record.get("platform") == "windows":
                from .client_health import read_health

                health = read_health(record, directory=self.context.root / ".logs")
                if health.get("code"):
                    failures.append({**health, "process_status": status})
        return failures

    def signals(self, cursor=None, *, include_client_health=True):
        text = self.logs(cursor, max_bytes=None)
        record = self._record()
        connected, ready = {}, set()
        connections = 0
        disconnections = 0
        ready_events = 0
        heartbeat_errors = {}
        connection_errors = []
        for line in text.splitlines():
            match = re.search(r"Player '([^']+)'.*has connected!", line)
            if match:
                name = match[1]
                connected[name] = connected.get(name, 0) + 1
                connections += 1
            if "[middleware] Readiness reset" in line:
                ready.clear()
                heartbeat_errors.clear()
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
                mismatch = re.search(
                    r"Version mismatch! Server Version: ([\d.]+)\. "
                    r"Your Version: ([\d.]+)\.",
                    line,
                )
                if mismatch:
                    connection_errors.append(
                        {
                            "code": "CLIENT_VERSION_MISMATCH",
                            "player": name,
                            "server_version": mismatch[1],
                            "client_version": mismatch[2],
                            "detail": "Update the private server installation to match the client before relaunching.",
                        }
                    )
            match = re.search(
                r"\[middleware\] Heartbeat: (.+?) \(ID: (\d+)\) age=([\d.]+)", line
            )
            if match:
                name, player_id, age = match.groups()
                if float(age) > 8:
                    heartbeat_errors[player_id] = {
                        "code": "CLIENT_HUNG",
                        "player": name,
                        "player_id": int(player_id),
                        "detail": f"No client ticks for {age}s; press Enter/Escape or restart the owned client.",
                    }
                else:
                    heartbeat_errors.pop(player_id, None)
            match = re.search(r"\[middleware\] Heartbeat removed: (\d+)", line)
            if match:
                heartbeat_errors.pop(match[1], None)
        started = bool(re.search(r"SUCCESS\s+Server started!", text))
        steam = "successfully connected to Steam" in text
        alive = self.process_status(record) if record else "dead"
        started = started and alive == "alive"
        steam = steam and alive == "alive"
        current = (
            self.signals(include_client_health=include_client_health)
            if cursor
            else None
        )
        current_connected = (
            current["clients_connected"] if current else sum(connected.values())
        )
        return {
            "server_started": started,
            "steam_connected": steam,
            "server_ready": started
            and (steam or bool(record and record.get("offline"))),
            "clients_connected": sum(connected.values()) if alive == "alive" else 0,
            "clients_ready": len(ready) if alive == "alive" else 0,
            "connections_total": connections,
            "client_ready_events": ready_events,
            "disconnections_total": disconnections,
            "client_disconnected": alive == "alive"
            and disconnections > 0
            and current_connected == 0,
            "clients_connected_current": current_connected if alive == "alive" else 0,
            "connected_players": [
                name for name, n in connected.items() for _ in range(n)
            ],
            "ready_players": sorted(name for name, _ in ready),
            "ready_player_ids": sorted(int(player_id) for _, player_id in ready)
            if alive == "alive"
            else [],
            "process_status": alive,
            "server_memory": (record or {}).get("memory"),
            "server_memory_failure": (record or {}).get("memory_failure"),
            "client_connection_errors": connection_errors,
            "client_errors": (
                list(heartbeat_errors.values())
                + (self.client_health() if include_client_health else [])
            )
            if alive == "alive"
            else [],
        }

    @staticmethod
    def _set_command_context(error, evidence, *, base_message=None):
        """Attach a command-failure context as structured fields.

        The mapping is retained under ``command_context`` for backwards
        compatibility and every field also becomes an attribute of the raised
        exception, so callers (and the CLI) do not have to decode the JSON
        suffix of ``error.message``. The message suffix is rebuilt once, never
        appended repeatedly when a later layer adds more context.
        """
        error.command_context = evidence
        if base_message is None:
            base_message = getattr(error, "_command_context_message", None)
        if base_message is None:
            base_message = str(error)
            if "; command context: " in base_message:
                base_message = base_message.split("; command context: ", 1)[0]
        error._command_context_message = base_message
        for key, value in evidence.items():
            if not isinstance(key, str) or not key.isidentifier():
                continue
            try:
                setattr(error, key, value)
            except (AttributeError, TypeError):
                continue
        error.args = (base_message + "; command context: " + json.dumps(evidence),)
        return error

    def _wait_evidence(
        self,
        cursor,
        max_bytes=65536,
        pattern=None,
        *,
        request_id=None,
        command=None,
        transport=None,
    ):
        """Bounded command-era tail with the location of the complete owned log."""
        from .commands import WAIT_HINT, WAIT_SEMANTICS, closest_lines

        evidence = {
            "checkpoint": cursor,
            "run_id": (cursor or {}).get("run_id"),
            "request_id": request_id,
            "command": command,
            "transport": transport
            or ("console" if cursor is not None else "retained-log"),
        }
        if pattern is not None:
            evidence.update(
                pattern=pattern, wait_semantics=WAIT_SEMANTICS, hint=WAIT_HINT
            )
        try:
            record = self._record() or {}
            if record and not self._owned(record):
                raise RuntimeError("Command evidence belongs to another context")
            evidence.update(run_id=record.get("run_id"), log_path=record.get("log"))
            if record.get("log") and cursor is not None:
                with Path(record["log"]).open("rb") as file:
                    stat = os.fstat(file.fileno())
                    if (
                        record.get("run_id") != cursor.get("run_id")
                        or stat.st_ino != cursor.get("inode")
                        or stat.st_size < cursor["offset"]
                    ):
                        raise RuntimeError("Command checkpoint log changed")
                    offset = max(cursor["offset"], stat.st_size - max_bytes)
                    file.seek(offset)
                    evidence.update(
                        output=file.read(max_bytes).decode("utf-8", errors="replace"),
                        truncated_before=offset > cursor["offset"],
                    )
            else:
                text = self.logs(cursor)
                evidence.update(
                    output=text[-max_bytes:], truncated_before=len(text) > max_bytes
                )
        except (OSError, RuntimeError, AttributeError, KeyError) as error:
            evidence["unavailable"] = str(error)
        if pattern is not None and evidence.get("output"):
            evidence["closest_lines"] = closest_lines(evidence["output"], pattern)
        return evidence

    def wait(
        self,
        signal,
        count=1,
        cursor=None,
        timeout=120,
        pattern=None,
        fail_fast=False,
        failure_pattern=None,
        required_outcome=None,
        *,
        request_id=None,
        command=None,
        transport=None,
    ):
        """Wait for a signal; `pattern` waits match a case-insensitive literal substring.

        Pass the cursor returned by the command dispatch. On success a pattern
        wait returns `matched_line`, `matched_raw_line`, `matched_line_index`,
        `matched_line_count`, `scanned_lines`, `excluded_echo_lines`,
        `wait_semantics`, `wait_window`, `checkpoint`, `run_id`, `pattern`,
        `request_id`, `command`, `transport` and a consolidated
        `wait_provenance` mapping. `wait_window` is `post-dispatch` when a cursor
        was supplied and `retained-history` otherwise, so callers can see when a
        wait was not anchored to a command checkpoint. Console and diagnostic
        source echoes (`CONSOLE:`, `Executing:`, `Executing local client code:`,
        `[echo]`, including their multiline captured source) and completion JSON
        are never eligible. On timeout, `command_context` carries bounded command
        -era output, the pattern, the literal-match semantics, a hint and the
        closest lines when a cursor was supplied. The same values are exposed as
        attributes of the raised exception (for example `error.output`,
        `error.log_path`, `error.run_id`, `error.request_id`,
        `error.checkpoint`, `error.truncated_before`, `error.closest_lines` and
        `error.matched_line`) with `error.code` naming the failure kind.
        """
        try:
            if signal == "client_command_ready":
                if type(count) is not int or count < 1 or timeout < 0:
                    raise ValueError("count must be positive and timeout non-negative")
                deadline = time.monotonic() + timeout
                while True:
                    health = self.signals()
                    failures = [
                        item
                        for item in health.get("client_errors", [])
                        if item.get("code") != "CLIENT_HEALTH_UNAVAILABLE"
                    ]
                    if health["process_status"] != "alive" or failures:
                        failure = self._detect_client_launch_failure()
                        if failure:
                            raise ClientLaunchError(
                                failure, self._launch_failure_message(failure)
                            )
                        raise RuntimeError(
                            "Client command readiness health failure: "
                            + json.dumps(health)
                        )
                    receipt = self.probe_client_readiness(
                        count, max(0, deadline - time.monotonic())
                    )
                    if receipt["command_ready"]:
                        return dict(health, client_command_readiness=receipt)
                    if time.monotonic() >= deadline:
                        failure = self._detect_client_launch_failure()
                        if failure:
                            raise ClientLaunchError(
                                failure, self._launch_failure_message(failure)
                            )
                        raise TimeoutError(
                            "Client command readiness not observed: "
                            + json.dumps(receipt)
                        )
                    time.sleep(min(0.1, max(0, deadline - time.monotonic())))
            return self._wait(
                signal,
                count,
                cursor,
                timeout,
                pattern,
                fail_fast,
                failure_pattern,
                required_outcome,
                request_id=request_id,
                command=command,
                transport=transport,
            )
        except (TimeoutError, RuntimeError) as error:
            if cursor is None:
                raise
            evidence = self._wait_evidence(
                cursor,
                pattern=pattern,
                request_id=request_id,
                command=command,
                transport=transport,
            )
            if isinstance(error, TimeoutError):
                evidence["code"] = "COMMAND_TIMEOUT"
            else:
                message = str(error)
                for prefix, code in (
                    ("CONSOLE_COMMAND_REJECTED: ", "CONSOLE_COMMAND_REJECTED"),
                    ("TERMINAL_OUTCOME: ", "TERMINAL_OUTCOME"),
                    ("LUA_COMPILE_ERROR", "LUA_COMPILE_ERROR"),
                    ("SERVER_MEMORY_LIMIT_EXCEEDED", "SERVER_MEMORY_LIMIT_EXCEEDED"),
                ):
                    if message.startswith(prefix):
                        evidence["code"] = code
                        break
                else:
                    evidence["code"] = "COMMAND_WAIT_FAILED"
            for key in (
                "diagnosis",
                "excluded_echo_lines",
                "echo_match_lines",
                "scanned_lines",
            ):
                value = getattr(error, key, None)
                if value is not None:
                    evidence[key] = value
            message = str(error)
            if message.startswith("CONSOLE_COMMAND_REJECTED: "):
                evidence["matched_line"] = message.split(": ", 1)[1]
                evidence.setdefault("diagnosis", "console_command_rejected")
            elif message.startswith("TERMINAL_OUTCOME: ") and "; matched: " in message:
                evidence["matched_line"] = message.rsplit("; matched: ", 1)[1]
                evidence.setdefault("diagnosis", "terminal_outcome")
            self._set_command_context(error, evidence)
            raise

    def _wait(
        self,
        signal,
        count=1,
        cursor=None,
        timeout=120,
        pattern=None,
        fail_fast=False,
        failure_pattern=None,
        required_outcome=None,
        *,
        request_id=None,
        command=None,
        transport=None,
    ):
        if signal not in {
            "server_started",
            "steam_connected",
            "server_ready",
            "client_connected",
            "client_ready",
            "client_disconnected",
            "client_disconnect_event",
            "pattern",
        }:
            raise ValueError(f"Unknown signal: {signal}")
        if signal == "pattern" and not pattern:
            raise ValueError("pattern wait requires a nonempty pattern")
        if signal == "client_disconnect_event" and cursor is None:
            raise ValueError(
                "client_disconnect_event wait requires a checkpoint captured before stopping clients"
            )
        if required_outcome is not None and (
            signal != "pattern" or not re.fullmatch(r"[A-Za-z0-9_-]+", required_outcome)
        ):
            raise ValueError(
                "required_outcome requires a pattern wait and a nonempty outcome token"
            )
        if count < 1 or timeout < 0:
            raise ValueError("count must be positive and timeout non-negative")
        deadline = time.monotonic() + timeout
        if signal == "pattern":
            from .commands import (
                COMMAND_END_MARKER,
                WAIT_SEMANTICS,
                EchoFilter,
                completion_frame_pattern,
                completion_id,
            )
            from .commands import strip_ansi as _strip

        while True:
            # One command-era snapshot per poll: every check below must judge the
            # same bytes, and a pattern wait scans the whole era.
            window = None
            if signal == "pattern":
                window = self.logs(cursor, max_bytes=None)
            elif failure_pattern or fail_fast:
                window = self.logs(cursor)
            if failure_pattern:
                for line in window.splitlines():
                    if failure_pattern in line:
                        raise RuntimeError(line.strip())
            if fail_fast:
                from .commands import (
                    compilation_failure,
                    compile_diagnostic,
                    echoed_source,
                )

                error = compilation_failure(window)
                if error:
                    # The correlated report may never arrive on this path, so the
                    # diagnosis is built from the engine echo in the same window:
                    # a `<eof>` parse position is reported as truncation with the
                    # byte count the engine received, never as a bare syntax error.
                    echoed = echoed_source(window)
                    diagnostic = compile_diagnostic(
                        error, received=len(echoed.encode("utf-8")) if echoed else None
                    )
                    raise RuntimeError(
                        "LUA_COMPILE_ERROR (observed after command): "
                        + error
                        + "; diagnosis: "
                        + diagnostic["message"]
                    )
            snapshot = self.signals(
                cursor,
                include_client_health=signal
                in ("client_connected", "client_ready", "client_disconnected"),
            )
            if snapshot.get("server_memory_failure"):
                raise RuntimeError(
                    "SERVER_MEMORY_LIMIT_EXCEEDED: "
                    + json.dumps(snapshot["server_memory_failure"])
                )
            if snapshot["process_status"] != "alive":
                record = {}
                if hasattr(self, "state_path"):
                    record = self._record() or {}
                raise RuntimeError(
                    f"Target server is {snapshot['process_status']} while waiting for {signal}"
                    + _startup_failure_details(record)
                )
            if signal in ("client_connected", "client_ready"):
                health = self.signals() if cursor else snapshot
                failures = [
                    item
                    for item in health["client_errors"]
                    if item.get("code") != "CLIENT_HEALTH_UNAVAILABLE"
                ]
                if failures:
                    raise RuntimeError("Client health failure: " + json.dumps(failures))
            matched_lines = []
            matched_raw_lines = []
            match_count = 0
            excluded_echoes = 0
            echo_match_lines = 0
            scanned_lines = 0
            if signal == "pattern":
                completion = completion_id(pattern)
                echoes = EchoFilter()
                # Keep at least the lines `required_outcome` must inspect.
                keep = max(count, 8)
                for index, line in enumerate(window.splitlines()):
                    scanned_lines += 1
                    clean = _strip(line)
                    # Supported echo frames and their captured multiline source
                    # are never deferred user marker output. Count echo lines
                    # that would otherwise have been a literal match so a
                    # timeout can distinguish an echo-only near miss from a
                    # genuinely missed or delayed post-checkpoint marker.
                    if echoes.rejects(clean):
                        if pattern.lower() in clean.lower():
                            echo_match_lines += 1
                        continue
                    if COMMAND_END_MARKER in clean:
                        # Completion JSON embeds the echoed source in its payload.
                        # It is protocol data: an ordinary marker wait never
                        # inspects it, and a pattern that pins one request id is
                        # never satisfied by another request's payload.
                        if not completion_frame_pattern(pattern):
                            excluded_echoes += 1
                            if pattern.lower() in clean.lower():
                                echo_match_lines += 1
                            continue
                        own = (
                            COMMAND_END_MARKER + completion + " " if completion else ""
                        ).lower()
                        if own and own not in clean.lower():
                            excluded_echoes += 1
                            if pattern.lower() in clean.lower():
                                echo_match_lines += 1
                            continue
                    if pattern.lower() in clean.lower():
                        match_count += 1
                        if len(matched_lines) < keep:
                            matched_lines.append((index, clean))
                            matched_raw_lines.append((index, line))
                excluded_echoes += echoes.excluded
            if signal == "pattern" and cursor is not None and not matched_lines:
                from .commands import console_rejection

                rejection = console_rejection(window)
                if rejection:
                    raise RuntimeError("CONSOLE_COMMAND_REJECTED: " + rejection)
            value = (
                match_count
                if signal == "pattern"
                else snapshot.get(
                    {
                        "client_connected": "clients_connected",
                        "client_ready": "clients_ready",
                        "client_disconnect_event": "disconnections_total",
                    }.get(signal, signal)
                )
            )
            if (
                value >= count
                if signal
                in (
                    "client_connected",
                    "client_ready",
                    "client_disconnect_event",
                    "pattern",
                )
                else value
            ):
                if required_outcome is not None:
                    from .commands import structured_outcomes

                    for _, line in matched_lines[:count]:
                        outcomes = structured_outcomes(line)
                        if outcomes != [required_outcome]:
                            if not outcomes:
                                raise RuntimeError(
                                    'TERMINAL_OUTCOME: matched marker has no outcome field (required_outcome is for structured markers such as PTEST_SESSION_FINISH or JSON markers with an "outcome" field; focused testfile/testdir callers should inspect their normal summary without required_outcome); matched: '
                                    + line
                                )
                            raise RuntimeError(
                                "TERMINAL_OUTCOME: expected outcome="
                                + required_outcome
                                + "; matched: "
                                + line
                            )
                if signal == "pattern":
                    index, line = matched_lines[count - 1]
                    raw_line = matched_raw_lines[count - 1][1]
                    wait_window = (
                        "post-dispatch" if cursor is not None else "retained-history"
                    )
                    wait_transport = transport or (
                        "console" if cursor is not None else "retained-log"
                    )
                    wait_provenance = {
                        "pattern": pattern,
                        "matched_line": line,
                        "matched_raw_line": raw_line,
                        "matched_line_index": index,
                        "matched_line_count": match_count,
                        "scanned_lines": scanned_lines,
                        "excluded_echo_lines": excluded_echoes,
                        "echo_match_lines": echo_match_lines,
                        "run_id": (cursor or {}).get("run_id"),
                        "request_id": request_id,
                        "checkpoint": cursor,
                        "command": command,
                        "transport": wait_transport,
                        "wait_semantics": WAIT_SEMANTICS,
                        "wait_window": wait_window,
                    }
                    snapshot = dict(
                        snapshot,
                        matched_line=line,
                        matched_raw_line=raw_line,
                        matched_line_index=index,
                        matched_line_count=match_count,
                        scanned_lines=scanned_lines,
                        excluded_echo_lines=excluded_echoes,
                        echo_match_lines=echo_match_lines,
                        wait_semantics=WAIT_SEMANTICS,
                        wait_window=wait_window,
                        checkpoint=cursor,
                        run_id=(cursor or {}).get("run_id"),
                        pattern=pattern,
                        request_id=request_id,
                        command=command,
                        transport=wait_transport,
                        wait_provenance=wait_provenance,
                    )
                return snapshot
            if (
                signal in ("client_connected", "client_ready")
                and snapshot["client_connection_errors"]
            ):
                raise RuntimeError(
                    "Fresh client connection failure: "
                    + json.dumps(snapshot["client_connection_errors"])
                )
            if time.monotonic() >= deadline:
                error = TimeoutError(
                    f"Timed out waiting for {signal}: {snapshot}"
                    + (
                        "; pattern "
                        + repr(pattern)
                        + " not found ("
                        + WAIT_SEMANTICS
                        + "; "
                        + str(excluded_echoes)
                        + " echo frame line(s) excluded)"
                        if signal == "pattern"
                        else ""
                    )
                )
                if signal == "pattern":
                    error.excluded_echo_lines = excluded_echoes
                    error.echo_match_lines = echo_match_lines
                    error.scanned_lines = scanned_lines
                    error.diagnosis = (
                        "source_echo_only"
                        if echo_match_lines and not match_count
                        else "marker_missing"
                    )
                raise error
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def _client_path(self):
        if self.context.client_executable:
            return self.context.client_executable
        for game in ("nanos-world", "nanos-world-playtest"):
            roots = (
                [Path(r"C:\Program Files (x86)\Steam\steamapps\common")]
                if sys.platform == "win32"
                else [
                    Path(f"/mnt/{drive}/Program Files (x86)/Steam/steamapps/common")
                    for drive in "cde"
                ]
            )
            for root in roots:
                path = root / game / "NanosWorld.exe"
                if path.exists():
                    return path
        raise FileNotFoundError(
            "Windows NanosWorld.exe missing; client testing is optional"
        )

    def preflight_clients(self, policy=None):
        from .versions import client_installation, compare, installation

        record = self._record() or {}
        launched = record.get("installation")
        default_server = self.context.root / "NanosWorldServer"
        if (
            sys.platform == "win32"
            and (self.context.root / "NanosWorldServer.exe").is_file()
        ):
            default_server = self.context.root / "NanosWorldServer.exe"
        exe = (
            Path(launched["path"])
            if launched
            else (self.context.server_executable or default_server)
        )
        server = installation(exe, "server")
        if record and not launched:
            server.update(
                status="unknown",
                version=None,
                detail="Server launch has no installation provenance; restart the owned server",
            )
        changed_server = bool(
            launched and server["identity"] != launched.get("identity")
        )
        if changed_server:
            server.update(
                status="unknown",
                version=None,
                detail="Server binary changed after launch; restart the owned server",
            )
        try:
            client = (
                self.bridge.request("runtime_installation")
                if self.bridge
                else client_installation(self._client_path())
            )
        except FileNotFoundError as error:
            client = {
                "path": None,
                "status": "unknown",
                "version": None,
                "identity": None,
                "source": "installation_discovery",
                "detail": str(error),
            }
        self._client_version_policy = policy or self.context.version_policy
        evidence = compare(server, client, self._client_version_policy)
        missing_client = client.get("identity") is None or (
            "launcher" in client and client["launcher"].get("identity") is None
        )
        if changed_server or missing_client:
            evidence["allowed"] = False
        if missing_client:
            evidence["status"] = "unknown"
            evidence["detail"] = (
                "Selected client executable is inaccessible; repair its installation path"
            )
        _write(self.context.state_dir / "client-preflight.json", evidence)
        return evidence

    def _checked_client_preflight(self):
        evidence = self.preflight_clients(getattr(self, "_client_version_policy", None))
        if not evidence["allowed"]:
            raise ClientPreflightError(
                evidence,
                "CLIENT_VERSION_"
                + evidence["status"].upper()
                + ": "
                + json.dumps(evidence),
            )
        return evidence

    def client_launch_failure(self, *, reprobe=False):
        """Active terminal client launch failure, or None when none is recorded.

        ``reprobe`` re-attributes the recorded launch's client log so an operator
        can inspect the evidence that blocked further launches.
        """
        block = _read(self.context.state_dir / LAUNCH_BLOCK_FILENAME)
        if (
            not isinstance(block, dict)
            or not block.get("code")
            or not block.get("blocked")
        ):
            return None
        if reprobe:
            return dict(block, log_reprobe=self._reprobe_client_launch_log(block))
        return block

    def reset_client_launch_failure(self, *, reason=""):
        """Forget a recorded launch failure after the operator restored Steam.

        The recorded evidence is retained for diagnosis, the launch block is
        released and tracked client records stop reporting the old failure. The
        next launch probes fresh evidence.
        """
        if not isinstance(reason, str):
            raise ValueError("Reset reason must be text")
        path = self.context.state_dir / LAUNCH_BLOCK_FILENAME
        recorded = _read(path)
        if not isinstance(recorded, dict):
            recorded = None
        cleared_at = time.time()
        _write(
            path,
            {
                "blocked": False,
                "cleared_at": cleared_at,
                "reason": reason.strip(),
                "recorded": recorded,
            },
        )
        records = _read(self.clients_path, [])
        changed = False
        for index, record in enumerate(records):
            if isinstance(record.get("launch_failure"), dict):
                record = dict(record)
                record.pop("launch_failure", None)
                records[index] = record
                changed = True
        if changed:
            _write(self.clients_path, records)
        return {
            "cleared": bool(recorded and recorded.get("code")),
            "cleared_at": cleared_at,
            "recorded": recorded,
            "records_updated": changed,
            "reason": reason.strip(),
        }

    def _reprobe_client_launch_log(self, block):
        """Re-attribute the blocked launch's log section for operator inspection."""
        run_id = block.get("run_id")
        spawn_time = block.get("spawn_time")
        if not isinstance(run_id, str) or type(spawn_time) not in (int, float):
            return {"available": False, "reason": "recorded_launch_missing"}
        try:
            evidence = attribute_launch_log(client_log_directory(), run_id, spawn_time)
        except OSError as error:
            return {
                "available": False,
                "reason": "client_log_unavailable",
                "detail": str(error)[:256],
            }
        if not evidence.get("attributed"):
            return {
                "available": False,
                "reason": evidence.get("reason", "no_attributed_log"),
                "scope": evidence.get("scope"),
                "candidates": evidence.get("candidates", []),
                "host_wide": evidence.get("host_wide"),
                "stale_or_peer": evidence.get("stale_or_peer"),
            }
        return {
            "available": True,
            "reason": "run_marker",
            "scope": evidence.get("scope"),
            "path": evidence.get("path"),
            "excerpt": evidence.get("excerpt", []),
            "still_present": compose_launch_failure(evidence) is not None,
        }

    def _launch_failure_floor(self):
        """Spawn time before which launch records were already resolved."""
        state = _read(self.context.state_dir / LAUNCH_BLOCK_FILENAME)
        if not isinstance(state, dict):
            return 0.0
        cleared_at = state.get("cleared_at")
        return cleared_at if type(cleared_at) in (int, float) else 0.0

    def _client_launch_log_evidence(self, records, directory=None):
        """Bounded log section attributed to the freshest of these launches."""
        directory = client_log_directory() if directory is None else directory
        best = None
        for record in records:
            if not isinstance(record, dict):
                continue
            run_id = record.get("run_id")
            spawn_time = record.get("spawn_time")
            if not isinstance(run_id, str) or type(spawn_time) not in (int, float):
                continue
            if best is not None and spawn_time <= best[0]:
                continue
            try:
                evidence = attribute_launch_log(directory, run_id, spawn_time)
            except OSError as error:
                evidence = {
                    "attributed": False,
                    "reason": "client_log_unavailable",
                    "scope": "unavailable",
                    "detail": str(error)[:256],
                }
            best = (spawn_time, evidence)
        if best is None:
            return {
                "attributed": False,
                "reason": "no_launch_records",
                "scope": "unattributed",
            }
        return best[1]

    def _record_client_launch_failure(self, failure):
        """Persist launch-failure evidence on the client record and context block."""
        block_path = self.context.state_dir / LAUNCH_BLOCK_FILENAME
        existing = _read(block_path)
        if not (
            isinstance(existing, dict)
            and existing.get("blocked")
            and existing.get("code")
        ):
            _write(
                block_path,
                {
                    **failure,
                    "detected_at": time.time(),
                    "blocked": True,
                    "reset_command": RECOVERY_COMMAND,
                },
            )
        records = _read(self.clients_path, [])
        changed = False
        for index, record in enumerate(records):
            if record.get("run_id") == failure.get("run_id"):
                records[index] = {**record, "launch_failure": dict(failure)}
                changed = True
        if changed:
            _write(self.clients_path, records)

    def _pending_launch_records(self, records):
        """Launch records that still need terminal-failure classification.

        Records that already carry a failure are left alone: their evidence was
        reported once, and re-reporting it after an operator reset would block a
        recovered host. Records spawned before an operator reset are resolved.
        """
        floor = self._launch_failure_floor()
        return [
            record
            for record in records
            if isinstance(record, dict)
            and not isinstance(record.get("launch_failure"), dict)
            and type(record.get("spawn_time")) in (int, float)
            and record.get("spawn_time") > floor
        ]

    def _record_launch_failure(self, evidence):
        """Persist launch failures and share verified exhaustion with the host."""
        failure = compose_launch_failure(evidence)
        if failure:
            self._record_client_launch_failure(failure)
        host_wide = evidence.get("host_wide")
        attributable_exhaustion = (
            failure is not None and failure.get("code") == "CLIENT_STEAM_AUTH_EXHAUSTED"
        )
        unattrib_host_exhaustion = (
            evidence.get("scope") == SCOPE_HOST_WIDE_UNATTRIBUTED
            and isinstance(host_wide, dict)
            and host_wide.get("code") == "CLIENT_STEAM_AUTH_EXHAUSTED"
        )
        if self.bridge and (attributable_exhaustion or unattrib_host_exhaustion):
            try:
                report = self.bridge.request(
                    "steam_degradation_report",
                    {"code": "CLIENT_STEAM_AUTH_EXHAUSTED"},
                )
                if (
                    not isinstance(report, dict)
                    or report.get("recorded") is not True
                    or report.get("ok") is False
                ):
                    code = report.get("code") if isinstance(report, dict) else None
                    raw_message = (
                        report.get("message") if isinstance(report, dict) else None
                    )
                    message = raw_message if isinstance(raw_message, str) else ""
                    detail = ": ".join(
                        part
                        for part in (str(code) if code else "", message or "")
                        if part
                    )
                    raise RuntimeError(
                        "Windows host did not persist Steam degradation"
                        + (
                            ": " + detail
                            if detail
                            else "; response was not a recorded receipt"
                        )
                    )
            except (RuntimeError, OSError, ValueError) as error:
                detail = str(error)[:512]
                evidence["host_state_report_error"] = detail
                if failure is not None:
                    failure["host_state_report_error"] = detail
        return failure

    def _detect_client_launch_failure(
        self, records=None, *, probe_seconds=0.0, interval=0.25
    ):
        """Detect a terminal launch failure, waiting at most ``probe_seconds``.

        The bounded wait only starts once a client log section is attributed to
        one of these launches, so a missing or unreadable log never delays a
        launch. Candidate logs are re-read only when they changed, and probing
        stops after a bounded number of polls even if a clock is unavailable.
        """
        if records is None:
            records = self.recorded_clients()
        records = [record for record in records if isinstance(record, dict)]
        directory = client_log_directory()
        pending = self._pending_launch_records(records)
        evidence = self._client_launch_log_evidence(pending, directory)
        failure = self._record_launch_failure(evidence)
        if evidence.get("host_state_report_error") and not failure:
            raise RuntimeError(
                "STEAM_HOST_STATE_UNAVAILABLE: observed host-wide auth-ticket "
                "exhaustion could not be persisted for launch preflight: "
                + str(evidence["host_state_report_error"])
            )
        if failure or probe_seconds <= 0 or not evidence.get("attributed"):
            return failure
        deadline = time.monotonic() + probe_seconds
        polls = max(1, int(probe_seconds / interval) + 2)
        signature = log_signature(directory)
        while polls > 0:
            polls -= 1
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))
            try:
                current = log_signature(directory)
            except OSError:
                current = None
            if current == signature:
                continue
            signature = current
            failure = self._record_launch_failure(
                self._client_launch_log_evidence(pending, directory)
            )
            if failure:
                return failure
        return failure

    @staticmethod
    def _launch_failure_message(failure):
        """Structured message so CLI and manager callers see the exact reason."""
        return (
            str(failure.get("code", "CLIENT_LAUNCH_FAILED"))
            + " ("
            + str(failure.get("reason", "client_launch_failed"))
            + "): "
            + json.dumps(failure)
        )

    @staticmethod
    def _blocked_launch_message(block):
        """Explain the blocked retry and the supported recovery entry point."""
        return (
            str(block.get("code", "CLIENT_LAUNCH_BLOCKED"))
            + " ("
            + str(block.get("reason", "client_launch_blocked"))
            + "): automatic client launch is blocked until operator recovery; "
            + RECOVERY_COMMAND
            + "; recorded evidence: "
            + json.dumps(block)
        )

    def _annotate_client_launch_error(self, error, records):
        """Attach launch-scoped log evidence to a launch failure.

        Terminal evidence becomes a ClientLaunchError; otherwise the original
        error gains a bounded diagnostic note (or a note that the client log for
        this launch is unavailable) and stays unchanged. Preflight refusals keep
        their own error contract: no launch was attempted for them.
        """
        if isinstance(error, (ClientLaunchError, ClientPreflightError)):
            return error
        evidence = self._client_launch_log_evidence(
            self._pending_launch_records(records)
        )
        failure = self._record_launch_failure(evidence)
        if failure:
            return ClientLaunchError(failure, self._launch_failure_message(failure))
        error.launch_evidence = evidence
        host_wide = evidence.get("host_wide")
        if host_wide:
            error.host_wide_launch_failure = host_wide
            error.add_note(
                "CLIENT_STEAM_AUTH_EXHAUSTED_UNATTRIBUTED: Steam auth-ticket "
                "exhaustion was observed in a fresh client log but could not be "
                "attributed to this launch (no run marker): "
                + str((host_wide.get("matched") or [host_wide.get("detail")])[0])
                + ". No per-launch failure was recorded and no launch block was "
                "created. " + RECOVERY_GUIDANCE
            )
        if evidence.get("host_state_report_error"):
            error.add_note(
                "Windows host degradation report could not be persisted; "
                "host-wide auth-ticket preflight may be unavailable: "
                + str(evidence["host_state_report_error"])
            )
        if evidence.get("attributed"):
            error.add_note(
                "Client log attributed to this launch ("
                + str(evidence.get("path"))
                + "): "
                + " | ".join(evidence.get("excerpt", [])[-4:])
            )
        if not host_wide:
            stale = evidence.get("stale_or_peer") or {}
            if evidence.get("scope") == SCOPE_STALE_OR_PEER or stale:
                error.stale_or_peer_launch_evidence = stale
                error.add_note(
                    "Client log evidence was excluded as stale or peer data: "
                    + str(stale.get("detail", evidence.get("reason", "unknown")))
                    + (
                        " Matched: " + str((stale.get("matched") or [""])[0])
                        if stale.get("matched")
                        else ""
                    )
                )
            elif not evidence.get("attributed"):
                error.add_note(
                    "No client log could be attributed to this launch: "
                    + str(evidence.get("reason", "unknown"))
                )
        return error

    @_exclusive_launch_state
    def start_clients(
        self,
        count,
        game_port,
        light=True,
        timeout=0,
        connect=None,
        extra_args="",
        *,
        skip_steam_check=False,
        launch_failure_probe=DEFAULT_LAUNCH_PROBE_SECONDS,
    ):
        if count < 1 or timeout < 0 or not 1 <= int(game_port) <= 65535:
            raise ValueError("Invalid client count, timeout or port")
        if (
            isinstance(launch_failure_probe, bool)
            or not isinstance(launch_failure_probe, (int, float))
            or not math.isfinite(launch_failure_probe)
            or not 0 <= launch_failure_probe <= 60
        ):
            raise ValueError(
                "launch_failure_probe must be a finite number from 0 to 60 seconds"
            )
        block = self.client_launch_failure()
        if block:
            raise ClientLaunchError(block, self._blocked_launch_message(block))
        preflight = self._checked_client_preflight()
        exe = (
            self._client_path()
            if not self.bridge or self.context.client_executable
            else Path(".")
        )
        host_executable = None
        if self.bridge:
            host_executable = self.bridge.request("runtime_executable")
            if self.context.client_executable:
                expected = str(exe)
                match = re.fullmatch(r"/mnt/([a-zA-Z])/(.*)", expected)
                if match:
                    expected = match[1].upper() + ":\\" + match[2].replace("/", "\\")
                if ntpath.normcase(expected) != ntpath.normcase(host_executable):
                    raise RuntimeError(
                        "Configured client executable does not match Windows host"
                    )
            if not skip_steam_check:
                steam_status = self.bridge.request("steam_status")
                host_state = (
                    steam_status.get("host_state")
                    if isinstance(steam_status, dict)
                    else None
                )
                if (
                    not isinstance(steam_status, dict)
                    or steam_status.get("ok") is not True
                    or not isinstance(host_state, dict)
                ):
                    raise RuntimeError(
                        "STEAM_HOST_STATUS_UNKNOWN: the Windows host could not "
                        "provide a verified Steam status before client launch: "
                        + json.dumps(steam_status, default=str)
                    )
                if host_state.get("degraded") is True:
                    raise ClientPreflightError(
                        host_state,
                        "CLIENT_HOST_DEGRADED: client launch refused before "
                        "spawning because the Windows Steam host is degraded; "
                        + json.dumps(host_state),
                    )
                steam_process = host_state.get("steam_process")
                if (
                    host_state.get("degraded") is not False
                    or not isinstance(steam_process, dict)
                    or steam_process.get("state") != "running"
                ):
                    raise RuntimeError(
                        "STEAM_HOST_STATUS_UNKNOWN: Windows Steam process state "
                        "is not verified; launch was refused: " + json.dumps(host_state)
                    )
        if not self.bridge and not skip_steam_check:
            steam = _powershell(
                "if(Get-Process -Name steam -ErrorAction SilentlyContinue){'true'}else{'false'}"
            )
            if steam != "true":
                raise RuntimeError(
                    "STEAM_NOT_RUNNING: Start Steam on the Windows host before launching clients"
                )
        address = connect or f"127.0.0.1:{int(game_port)}"
        server_record = self._record()
        server_run_id = None
        if server_record:
            try:
                server_port = int(server_record.get("port"))
            except (TypeError, ValueError):
                server_port = 0
            if connect is None and int(game_port) == server_port:
                server_run_id = server_record.get("run_id")
            elif connect is not None:
                host, separator, endpoint_port = connect.rpartition(":")
                if (
                    separator
                    and host.strip("[]").lower() in {"localhost", "127.0.0.1", "::1"}
                    and endpoint_port.isdecimal()
                    and int(endpoint_port) == server_port
                ):
                    server_run_id = server_record.get("run_id")
        if sys.platform != "win32" and (
            os.environ.get("WSL_DISTRO_NAME")
            or "microsoft" in Path("/proc/version").read_text().lower()
        ):
            host, _, port = address.rpartition(":")
            if host.lower() in ("127.0.0.1", "localhost", "::1"):
                result = subprocess.run(
                    ["hostname", "-I"], capture_output=True, text=True, check=True
                )
                ip = next(
                    (ip for ip in result.stdout.split() if not ip.startswith("127.")),
                    None,
                )
                if not ip:
                    raise RuntimeError("Cannot resolve WSL UDP address")
                address = f"{ip}:{port}"
        windows_exe = str(exe)
        if host_executable:
            windows_exe = host_executable
        elif sys.platform != "win32":
            result = subprocess.run(
                ["wslpath", "-w", str(exe)], capture_output=True, text=True, check=True
            )
            windows_exe = result.stdout.strip()
        parsed_extra = (
            shlex.split(extra_args) if isinstance(extra_args, str) else list(extra_args)
        )
        args = ["+connect", address]
        if not any(
            arg.casefold() == "-playtest" or arg.casefold().startswith("-steam_app=")
            for arg in parsed_extra
        ):
            args.append("-steam_app=playtest")
        if light:
            args.extend(["-nullrhi", "-log"])
        args.extend(parsed_extra)
        records = _read(self.clients_path, [])
        spawned = []
        try:
            for _ in range(count):
                preflight = self._checked_client_preflight()
                # Start-Process -PassThru resolves the actual Windows PID, not
                # WSL's /init wrapper or an ambiguous process-name difference.
                uncertain = {
                    "kind": "client",
                    "owner": execution_context(),
                    "platform": "windows",
                    "context": str(self.context.state_dir),
                    "root": str(self.context.root),
                    "run_id": secrets.token_hex(12),
                    "connect": address,
                    "ownership_uncertain": True,
                    "executable": windows_exe,
                    "timeout": timeout,
                    "spawn_time": time.time(),
                    "light": light,
                    "windows_host_dir": str(self.context.windows_host_dir)
                    if self.context.windows_host_dir
                    else None,
                    "server_run_id": server_run_id,
                    "installation_preflight": preflight,
                }
                records.append(uncertain)
                _write(self.clients_path, records)
                launch_args = args + ["-nanos-session-" + uncertain["run_id"]]
                work_dir = ntpath.dirname(windows_exe)
                cwd_flag = (
                    f" -WorkingDirectory {_psquote(work_dir)}" if work_dir else ""
                )
                raw = (
                    self.bridge.request(
                        "launch", {"argv": [windows_exe, *launch_args]}
                    )["pid"]
                    if self.bridge
                    else _powershell(
                        f"$p=Start-Process -FilePath {_psquote(windows_exe)}{cwd_flag} -ArgumentList {_psquote(subprocess.list2cmdline(launch_args))} -PassThru; $p.Id"
                    )
                )
                pid = int(raw)
                uncertain["pid"] = pid
                _write(self.clients_path, records)
                identity = self._windows_identity(pid)
                if (
                    identity
                    and identity.get("identity")
                    and (identity.get("executable") or "").casefold()
                    == windows_exe.casefold()
                    and re.search(
                        r"(?:^|\s)-nanos-session-"
                        + re.escape(uncertain["run_id"])
                        + r"(?:\s|$)",
                        (identity.get("command") or ""),
                    )
                    and re.search(
                        r"(?:^|\s)\+connect\s+\"?"
                        + re.escape(address)
                        + r"(?:\"?\s|\"?$)",
                        (identity.get("command") or ""),
                    )
                ):
                    uncertain["launcher"] = dict(identity, pid=pid)
                    uncertain["processes"] = [dict(identity, pid=pid)]
                    uncertain["identity"] = identity["identity"]
                    _write(self.clients_path, records)
                deadline = time.monotonic() + 10
                while True:
                    self._refresh_client_tree(uncertain, recover=True)
                    if uncertain.get("verified_tree") and not uncertain.get(
                        "tree_uncertain"
                    ):
                        break
                    if time.monotonic() >= deadline:
                        raise RuntimeError(
                            f"Cannot verify spawned game process tree for launcher {pid}; ownership intent retained"
                        )
                    time.sleep(0.1)
                record = uncertain
                spawned.append(record)
                if self.bridge:
                    try:
                        self.bridge.request("runtime_monitor", {"entry": record})
                    except (RuntimeError, OSError, ValueError) as error:
                        if self.process_status(record) != "alive":
                            raise
                        record["health_monitor"] = {
                            "health_status": "unavailable",
                            "predicate": "runtime_monitor",
                            "detail": str(error),
                            "host": self.bridge.health_status(),
                        }
                _write(self.clients_path, records)
                if timeout:
                    subprocess.Popen(
                        [
                            sys.executable,
                            str(Path(__file__).with_name("_client_watch.py")),
                            str(self.context.root),
                            str(self.context.state_dir),
                            json.dumps(record),
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
            failure = self._detect_client_launch_failure(
                records, probe_seconds=launch_failure_probe
            )
            if failure:
                raise ClientLaunchError(failure, self._launch_failure_message(failure))
            return spawned
        except Exception as error:
            try:
                self.stop_clients(spawned)
            except Exception as cleanup_error:
                error.add_note("Client batch cleanup failed: " + str(cleanup_error))
            annotated = self._annotate_client_launch_error(error, records)
            if annotated is error:
                raise
            raise annotated from error

    def recover_clients(self):
        """Resolve uniquely tagged Shipping trees; retain absent/ambiguous intents."""
        records = _read(self.clients_path, [])
        for record in records:
            if record.get("executable"):
                self._refresh_client_tree(record, recover=True)
        return records

    @staticmethod
    def _client_installation_node(record, node):
        directory = ntpath.normcase(ntpath.dirname(record["executable"])) + "\\"
        path = ntpath.normcase(node.get("executable", "")).replace("/", "\\")
        return path.startswith(directory.replace("/", "\\"))

    def _await_external_children(self, record, timeout=5):
        """Observe captured out-of-installation descendants; never force-kill them."""
        nodes = [
            node
            for node in record["processes"]
            if not self._client_installation_node(record, node)
        ]
        if not nodes:
            return
        deadline = time.monotonic() + timeout
        while True:
            snapshot = self._windows_snapshot([node["pid"] for node in nodes])
            pending = []
            for node in nodes:
                actual = snapshot.get(node["pid"])
                if actual is None:
                    continue
                if actual.get("identity") != node["identity"] or ntpath.normcase(
                    actual.get("executable", "")
                ) != ntpath.normcase(node.get("executable", "")):
                    raise RuntimeError(
                        "CLIENT_CHILD_OWNERSHIP_CHANGED: "
                        + json.dumps(
                            dict(
                                pid=node["pid"],
                                role="external_child",
                                identity_status="changed",
                            )
                        )
                    )
                pending.append(
                    dict(
                        pid=node["pid"],
                        role="external_child",
                        identity_status="verified_alive",
                    )
                )
            if not pending:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "CLIENT_CHILD_EXIT_PENDING: "
                    + json.dumps(pending)
                    + "; retry cleanup after these exact children exit; ownership retained"
                )
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def stop_clients(self, records=None, *, wait_disconnected=False, wait_timeout=30):
        selected = list(_read(self.clients_path, []) if records is None else records)
        if wait_disconnected:
            if (
                isinstance(wait_timeout, bool)
                or not isinstance(wait_timeout, (float, int))
                or not math.isfinite(wait_timeout)
                or wait_timeout < 0
                or wait_timeout > 86400
            ):
                raise ValueError(
                    "wait_timeout must be a finite number from 0 to 86400 seconds"
                )
            if not selected:
                return True

            groups = {}
            for record in selected:
                route = self._client_runtime(record)
                if (
                    record.get("context") != str(route.context.state_dir)
                    or record.get("root") != str(route.context.root)
                    or record.get("kind") != "client"
                ):
                    raise RuntimeError("Client record lacks verified context ownership")
                server = route._record()
                if not server or route.process_status(server) != "alive":
                    raise RuntimeError(
                        "CLIENT_DISCONNECT_WAIT_UNAVAILABLE: the owned server for this client is not running"
                    )
                if record.get("server_run_id") != server.get("run_id"):
                    raise RuntimeError(
                        "CLIENT_DISCONNECT_WAIT_UNAVAILABLE: client PID "
                        + str(record.get("pid", "unknown"))
                        + " is not associated with the current owned server run; "
                        "relaunch it through this runtime or stop without --wait-disconnected"
                    )

                group_key = (
                    str(route.context.root),
                    str(route.context.state_dir),
                    server["run_id"],
                )
                group = groups.setdefault(
                    group_key,
                    {"waiter": route, "routes": {}, "count": 0},
                )
                group["routes"].setdefault(route, []).append(record)
                group["count"] += 1

            for group in groups.values():
                group["cursor"] = group["waiter"].checkpoint()

            for group in groups.values():
                for route, route_records in group["routes"].items():
                    route.stop_clients(route_records)
            deadline = time.monotonic() + wait_timeout
            for group in groups.values():
                remaining = max(0, deadline - time.monotonic())
                group["waiter"].wait(
                    "client_disconnect_event",
                    count=group["count"],
                    cursor=group["cursor"],
                    timeout=remaining,
                )
            return True

        stopped, failures = [], []
        for record in selected:
            try:
                if any(
                    r.get("run_id") == record.get("run_id")
                    and r.get("stop_status") == "abandoned"
                    for r in _read(self.client_history_path, [])
                ):
                    raise RuntimeError(
                        "Client ownership was explicitly abandoned by the operator"
                    )
                if (
                    record.get("context") != str(self.context.state_dir)
                    or record.get("root") != str(self.context.root)
                    or record.get("kind") != "client"
                ):
                    raise RuntimeError("Client record lacks verified context ownership")
                stored = next(
                    (
                        item
                        for item in _read(self.clients_path, [])
                        if item.get("run_id") == record.get("run_id")
                    ),
                    None,
                )
                if stored:
                    record.update(stored)
                routed = self._client_runtime(record)
                if routed is not self:
                    routed.stop_clients([record])
                    stopped.append(record)
                    continue
                self._refresh_client_tree(
                    record, recover=not record.get("verified_tree")
                )
                if not record.get("verified_tree") or record.get("tree_uncertain"):
                    raise RuntimeError(
                        "Cannot verify complete client process tree; refusing to discard ownership"
                    )
                if self.process_status(record) == "dead":
                    stopped.append(record)
                    continue
                # Graceful close is sent to the verified engine, never the launcher.
                shipping = next(
                    (
                        node
                        for node in record["processes"]
                        if node["pid"] == record["pid"]
                    ),
                    None,
                )
                if (
                    shipping
                    and self._single_process_status(
                        dict(
                            shipping,
                            context=record["context"],
                            root=record["root"],
                            platform="windows",
                        )
                    )
                    == "alive"
                ):
                    for proof in self._windows_actions([shipping], "close"):
                        if proof.get("verified_at") is not None:
                            shipping["verified_at"] = proof["verified_at"]
                    self._persist_client(record)
                    deadline = time.monotonic() + 2
                    while (
                        time.monotonic() < deadline
                        and self.process_status(record) == "alive"
                    ):
                        time.sleep(0.1)
                # Refresh before force-stop so newly created CEF descendants are
                # recorded while their verified parent still anchors the graph.
                self._settle_client_tree(record)
                if record.get("tree_uncertain"):
                    raise RuntimeError(
                        "Client tree inspection failed before termination"
                    )
                if self.process_status(record) == "dead":
                    stopped.append(record)
                    continue
                if (
                    shipping
                    and self._single_process_status(
                        dict(
                            shipping,
                            context=record["context"],
                            root=record["root"],
                            platform="windows",
                        )
                    )
                    == "dead"
                ):
                    self._await_external_children(record)
                nodes = record["processes"]

                def depth(node):
                    value, seen = 0, set()
                    while node.get("parent") and node["parent"] not in seen:
                        seen.add(node["parent"])
                        parent = next(
                            (
                                item
                                for item in nodes
                                if item["pid"] == node["parent"]
                                and item.get("identity") == node.get("parent_identity")
                            ),
                            None,
                        )
                        if parent is None:
                            break
                        value += 1
                        node = parent
                    return value

                ordered = sorted(
                    [
                        node
                        for node in nodes
                        if self._client_installation_node(record, node)
                    ],
                    key=depth,
                    reverse=True,
                )
                proofs = self._windows_actions(ordered, "terminate") if ordered else []
                for proof in proofs:
                    node = next(
                        (item for item in nodes if item["pid"] == proof.get("pid")),
                        None,
                    )
                    if node and proof.get("verified_at") is not None:
                        node["verified_at"] = max(
                            node.get("verified_at") or 0.0, proof["verified_at"]
                        )
                self._persist_client(record)
                # Audit descendants after stopping the recorded parents. Children
                # born while a verified parent existed are attributable even after
                # its exit. Later/unprovable births retain unknown capacity.
                self._settle_client_tree(record)
                if record.get("tree_uncertain"):
                    raise RuntimeError(
                        "A late client descendant could not be safely attributed; ownership retained"
                    )
                self._await_external_children(record)
                remaining = self.process_status(record)
                if remaining == "alive":
                    extra = [
                        node
                        for node in record["processes"]
                        if node["pid"] not in {item["pid"] for item in nodes}
                    ]
                    for node in extra:
                        if self._client_installation_node(record, node):
                            self._windows_actions([node], "terminate")
                deadline = time.monotonic() + 5
                while (
                    time.monotonic() < deadline
                    and self.process_status(record) == "alive"
                ):
                    time.sleep(0.1)
                if self.process_status(record) != "dead":
                    raise RuntimeError("Client tree termination could not be verified")
                stopped.append(record)
            except Exception as error:
                failures.append(f"{record.get('run_id', 'unknown')}: {error}")
        history = _read(self.client_history_path, [])
        prior = {record.get("run_id") for record in history}
        for record in stopped:
            if record["run_id"] not in prior:
                history.append(dict(record, stopped_at=time.time(), stop_status="dead"))
        _write(self.client_history_path, history)
        ids = {record["run_id"] for record in stopped}
        _write(
            self.clients_path,
            [
                record
                for record in _read(self.clients_path, [])
                if record.get("run_id") not in ids
            ],
        )
        if failures:
            raise RuntimeError("Client cleanup incomplete: " + "; ".join(failures))
        return True
