#!/usr/bin/env python3
"""Operator Steam start/restart control for the middleware host tooling.

Steam is controlled only on native Windows. Every other platform gets an
``unsupported_platform`` refusal; this module never simulates a restart.

``Config.json`` at the middleware repository root is the single configuration
source. All keys are optional, documented defaults apply when a key is absent,
unknown keys and invalid values fail before any process inspection or state
write, and the file never carries credentials.

Mutating commands record an intent timestamp in the cooldown state file before
they touch a process. The 120 second floor cannot be lowered, refusals report
the remaining seconds without rewriting the state, and process actions are
limited to identity-verified Steam PIDs (never a process-name kill).
"""

import base64
import hashlib
import json
import math
import ntpath
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

MIN_MUTATION_COOLDOWN_SECONDS = 120
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "Config.json"
DEFAULT_ALLOWED_COMMANDS = ("start", "restart")
DEFAULT_EXECUTABLE_PATHS = (r"C:\Program Files (x86)\Steam\steam.exe",)
DEFAULT_CANDIDATE_PATHS = (r"C:\Program Files\Steam\steam.exe",)
DEFAULT_PROCESS_NAMES = ("steam.exe",)
DEFAULT_RESTART_COOLDOWN_SECONDS = 120
DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS = 20.0
DEFAULT_STATE_FILE = ".logs/steam_control_state.json"
DEFAULT_DEGRADATION_FILE = ".logs/windows-host/steam_degradation.json"
START_CONFIRMATION_TIMEOUT_SECONDS = 20.0
SHUTDOWN_CONFIRMATION_TIMEOUT_SECONDS = 10.0
LOCK_TIMEOUT_SECONDS = 10.0
POLL_INTERVAL_SECONDS = 0.25
MAX_CONTROL_TARGETS = 8
MAX_PROCESS_ROWS = 16
MAX_PATH_CHARS = 512
MAX_TEXT_CHARS = 320
COMMANDS = ("start", "restart")
SCHEMA_KEYS = (
    "allowed_commands",
    "executable_paths",
    "candidate_paths",
    "process_names",
    "restart_cooldown_seconds",
    "graceful_shutdown_timeout_seconds",
    "state_file",
)
PROCESS_NAME_PATTERN = re.compile(r"[A-Za-z0-9_.-]+\.exe")


class SteamError(Exception):
    """A typed refusal or failure safe to serialize as a bounded receipt."""

    def __init__(self, code, message, *, exit_code=1, details=None):
        super().__init__(message)
        self.code = code
        text = str(message)
        self.message = text if len(text) <= 1200 else text[:1197] + "..."
        self.exit_code = exit_code
        self.details = dict(details or {})

    def result(self, command):
        result = {
            "ok": False,
            "command": command,
            "code": self.code,
            "message": self.message,
        }
        for key, value in self.details.items():
            result[key] = _bounded_text(value) if isinstance(value, str) else value
        result["exit_code"] = self.exit_code
        return result


@dataclass(frozen=True)
class SteamConfig:
    """Validated steam control configuration with defaults already applied."""

    config_path: Path
    allowed_commands: tuple
    executable_paths: tuple
    candidate_paths: tuple
    process_names: tuple
    restart_cooldown_seconds: int
    graceful_shutdown_timeout_seconds: float
    state_file: str

    @property
    def cooldown_seconds(self):
        """The configured window, never below the hard floor."""
        return max(MIN_MUTATION_COOLDOWN_SECONDS, self.restart_cooldown_seconds)

    def all_executable_paths(self):
        return _dedupe_paths((*self.executable_paths, *self.candidate_paths))

    def state_path(self, base_dir=None):
        path = Path(self.state_file).expanduser()
        if not path.is_absolute():
            path = Path(base_dir or Path.cwd()) / path
        return path.resolve(strict=False)


def _path_key(path):
    return ntpath.normcase(ntpath.normpath(path))


def _dedupe_paths(paths):
    seen = set()
    result = []
    for path in paths:
        key = _path_key(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return tuple(result)


def _bounded_text(value, limit=MAX_TEXT_CHARS):
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _bounded_paths(paths, limit=MAX_PATH_CHARS, count=8):
    return [_bounded_text(path, limit) for path in list(paths)[:count]]


def _utc_iso(epoch):
    return (
        datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")
    )


def load_config(config_path=None):
    """Parse the middleware config, apply defaults, and validate every key."""
    path = (
        Path(config_path).expanduser()
        if config_path is not None
        else DEFAULT_CONFIG_PATH
    )
    path = path.resolve(strict=False)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise SteamError(
            "config_unreadable",
            f"Middleware config {path} cannot be read: {exc}. Pass --config PATH or restore the committed Config.json.",
            exit_code=2,
            details={"config_path": str(path)},
        ) from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise SteamError(
            "config_invalid",
            f"{path}: invalid JSON: {exc}",
            exit_code=2,
            details={"config_path": str(path)},
        ) from exc
    if not isinstance(document, dict):
        raise SteamError(
            "config_invalid",
            f"{path}: the top level must be a JSON object",
            exit_code=2,
            details={"config_path": str(path)},
        )
    unknown_top = sorted(set(document) - {"steam_control"})
    if unknown_top:
        raise SteamError(
            "config_invalid",
            f"{path}: unknown top-level key(s) {', '.join(map(repr, unknown_top))}; supported: 'steam_control'",
            exit_code=2,
            details={"config_path": str(path)},
        )
    section = document.get("steam_control", {})
    if not isinstance(section, dict):
        raise SteamError(
            "config_invalid",
            f"{path}: 'steam_control' must be a JSON object",
            exit_code=2,
            details={"config_path": str(path)},
        )
    unknown = sorted(set(section) - set(SCHEMA_KEYS))
    if unknown:
        raise SteamError(
            "config_invalid",
            f"{path}: steam_control has unknown key(s) {', '.join(map(repr, unknown))}; supported keys: {', '.join(SCHEMA_KEYS)}",
            exit_code=2,
            details={"config_path": str(path)},
        )

    def invalid(key, message):
        raise SteamError(
            "config_invalid",
            f"{path}: steam_control.{key}: {message}",
            exit_code=2,
            details={
                "config_path": str(path),
                "key": _bounded_text(f"steam_control.{key}", 160),
            },
        )

    if "allowed_commands" in section:
        value = section["allowed_commands"]
        if not isinstance(value, list):
            invalid("allowed_commands", "must be a JSON array of command names")
        allowed = []
        for index, item in enumerate(value):
            if not isinstance(item, str) or item not in COMMANDS:
                invalid(
                    f"allowed_commands[{index}]",
                    f"must be one of {', '.join(map(repr, COMMANDS))}",
                )
            if item in allowed:
                invalid(f"allowed_commands[{index}]", f"duplicate command {item!r}")
            allowed.append(item)
        allowed_commands = tuple(allowed)
    else:
        allowed_commands = DEFAULT_ALLOWED_COMMANDS

    executable_paths = _path_list(
        section,
        "executable_paths",
        DEFAULT_EXECUTABLE_PATHS,
        invalid,
        allow_empty=False,
    )
    candidate_paths = _path_list(
        section, "candidate_paths", DEFAULT_CANDIDATE_PATHS, invalid, allow_empty=True
    )

    if "process_names" in section:
        value = section["process_names"]
        if not isinstance(value, list) or not value:
            invalid(
                "process_names",
                "must be a non-empty JSON array of executable file names",
            )
        process_names = []
        for index, item in enumerate(value):
            if not isinstance(item, str) or not PROCESS_NAME_PATTERN.fullmatch(item):
                invalid(
                    f"process_names[{index}]",
                    "must be a Windows executable file name such as 'steam.exe' (no directory)",
                )
            if any(
                item.casefold() == existing.casefold() for existing in process_names
            ):
                invalid(f"process_names[{index}]", f"duplicate process name {item!r}")
            process_names.append(item)
        process_names = tuple(process_names)
    else:
        process_names = DEFAULT_PROCESS_NAMES

    basenames = {
        ntpath.basename(item).casefold()
        for item in (*executable_paths, *candidate_paths)
    }
    for index, name in enumerate(process_names):
        if name.casefold() not in basenames:
            invalid(
                f"process_names[{index}]",
                f"{name!r} does not match the file name of any configured executable path; add that executable to executable_paths or candidate_paths",
            )

    raw_cooldown = section.get(
        "restart_cooldown_seconds", DEFAULT_RESTART_COOLDOWN_SECONDS
    )
    if isinstance(raw_cooldown, bool) or not isinstance(raw_cooldown, int):
        invalid("restart_cooldown_seconds", "must be an integer number of seconds")
    if raw_cooldown < MIN_MUTATION_COOLDOWN_SECONDS:
        invalid(
            "restart_cooldown_seconds",
            f"must be >= {MIN_MUTATION_COOLDOWN_SECONDS}; the cooldown floor cannot be lowered",
        )

    raw_timeout = section.get(
        "graceful_shutdown_timeout_seconds", DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS
    )
    if (
        isinstance(raw_timeout, bool)
        or not isinstance(raw_timeout, (int, float))
        or not math.isfinite(float(raw_timeout))
        or not 0 < float(raw_timeout) <= 600
    ):
        invalid(
            "graceful_shutdown_timeout_seconds",
            "must be a number greater than 0 and at most 600 seconds",
        )
    graceful_timeout = float(raw_timeout)

    raw_state = section.get("state_file", DEFAULT_STATE_FILE)
    if not isinstance(raw_state, str) or not raw_state.strip():
        invalid("state_file", "must be a non-empty path string")
    if "\x00" in raw_state:
        invalid("state_file", "must not contain NUL characters")

    return SteamConfig(
        config_path=path,
        allowed_commands=allowed_commands,
        executable_paths=executable_paths,
        candidate_paths=candidate_paths,
        process_names=process_names,
        restart_cooldown_seconds=raw_cooldown,
        graceful_shutdown_timeout_seconds=graceful_timeout,
        state_file=raw_state,
    )


def _path_list(section, key, default, invalid, *, allow_empty):
    if key not in section:
        return tuple(default)
    value = section[key]
    if not isinstance(value, list):
        invalid(key, "must be a JSON array of absolute Windows paths")
    paths = []
    seen = set()
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            invalid(f"{key}[{index}]", "must be a non-empty absolute Windows path")
        if "\x00" in item:
            invalid(f"{key}[{index}]", "must not contain NUL characters")
        if not ntpath.isabs(item):
            invalid(
                f"{key}[{index}]",
                f"{item!r} is not absolute; use a Windows path such as 'C:\\Program Files (x86)\\Steam\\steam.exe'",
            )
        marker = _path_key(item)
        if marker in seen:
            invalid(f"{key}[{index}]", f"duplicate path {item!r}")
        seen.add(marker)
        paths.append(item)
    if not paths and not allow_empty:
        invalid(key, "must contain at least one absolute Windows path")
    return tuple(paths)


def _read_state(path):
    """Read the cooldown state, failing closed on an unreadable document."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": 1}
    except (OSError, UnicodeError) as exc:
        raise SteamError(
            "cooldown_state_unreadable",
            f"Cooldown state {path} cannot be read: {exc}. Refusing to mutate Steam because the cooldown cannot be established.",
            details={"state_file": str(path)},
        ) from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise SteamError(
            "cooldown_state_unreadable",
            f"Cooldown state {path} is not valid JSON: {exc}. Refusing to mutate Steam because the cooldown cannot be established.",
            details={"state_file": str(path)},
        ) from exc
    if (
        not isinstance(document, dict)
        or isinstance(document.get("version"), bool)
        or document.get("version") != 1
    ):
        raise SteamError(
            "cooldown_state_unreadable",
            f"Cooldown state {path} does not use the supported schema version 1. Inspect and remove the file only after confirming no Steam operation is in progress.",
            details={"state_file": str(path)},
        )
    last = document.get("last_operation")
    if last is not None:
        if not isinstance(last, dict):
            raise SteamError(
                "cooldown_state_unreadable",
                f"Cooldown state {path} has an invalid last_operation record.",
                details={"state_file": str(path)},
            )
        epoch = last.get("epoch")
        if (
            isinstance(epoch, bool)
            or not isinstance(epoch, (int, float))
            or not math.isfinite(float(epoch))
        ):
            raise SteamError(
                "cooldown_state_unreadable",
                f"Cooldown state {path} has an invalid last_operation epoch.",
                details={"state_file": str(path)},
            )
        if last.get("command") not in COMMANDS:
            raise SteamError(
                "cooldown_state_unreadable",
                f"Cooldown state {path} has an invalid last_operation command.",
                details={"state_file": str(path)},
            )
        if last.get("status") not in ("in_progress", "completed", "failed"):
            raise SteamError(
                "cooldown_state_unreadable",
                f"Cooldown state {path} has an invalid last_operation status.",
                details={"state_file": str(path)},
            )
    return document


def _atomic_write(path, document):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(
                document,
                stream,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        deadline = time.monotonic() + 2
        while True:
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _is_unc_path(path):
    """True when ``path`` points at a Windows UNC/network share (e.g. ``\\\\wsl.localhost\\...``)."""
    text = str(path).replace("/", "\\")
    upper = text.upper()
    if upper.startswith("\\\\?\\UNC\\") or upper.startswith("\\\\.\\UNC\\"):
        return True
    if text.startswith("\\\\?\\") or text.startswith("\\\\.\\"):
        return False
    return text.startswith("\\\\")


def _unsupported_state_fs_error(path, *, lock_path=None, detail=None):
    suffix = f" ({detail})" if detail else ""
    details = {"state_file": _bounded_text(path, MAX_PATH_CHARS)}
    if lock_path is not None:
        details["lock_file"] = _bounded_text(lock_path, MAX_PATH_CHARS)
    return SteamError(
        "state_fs_unsupported",
        f"Steam control state file {path} is on a UNC/network or unsupported filesystem{suffix}. "
        "Windows byte-range locking (msvcrt.locking) requires a local state file path; "
        "configure 'steam_control.state_file' to a local Windows drive (for example under C:\\tools\\nanos-middleware\\.logs).",
        details=details,
    )


@contextmanager
def _state_lock(path, *, state_path=None):
    """Hold an inter-process lock so only one mutating command can run."""
    path = Path(path)
    reported_state = Path(state_path) if state_path is not None else path
    if os.name == "nt" and (_is_unc_path(path) or _is_unc_path(reported_state)):
        raise _unsupported_state_fs_error(reported_state, lock_path=path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise SteamError(
            "cooldown_state_unwritable",
            f"Cannot create or open the cooldown lock {path}: {exc}. The Steam state directory must be writable.",
            details={"lock_file": str(path)},
        ) from exc
    acquired = False
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    if os.fstat(descriptor).st_size == 0:
                        os.write(descriptor, b"\0")
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) in (1, 50):
                    raise _unsupported_state_fs_error(
                        reported_state, lock_path=path, detail=str(exc)
                    ) from exc
                if time.monotonic() >= deadline:
                    raise SteamError(
                        "cooldown_state_busy",
                        f"Another Steam control invocation holds the cooldown lock {path} after {LOCK_TIMEOUT_SECONDS:.0f} s. Run 'steam status' before retrying; do not start a second mutating invocation.",
                        details={"lock_file": str(path)},
                    ) from exc
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(descriptor)


def _snapshot_script(process_names):
    filter_expression = " OR ".join(f"Name = '{name}'" for name in process_names)
    return f"""$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$items = @(Get-CimInstance Win32_Process -Filter "{filter_expression}" |
    ForEach-Object {{ @{{pid=[int]$_.ProcessId; name=$_.Name; executable=$_.ExecutablePath;
        created=$_.CreationDate.ToUniversalTime().ToString('o')}} }})
ConvertTo-Json -InputObject $items -Compress
"""


class WindowsSteamHost:
    """Native Windows process inspection and Steam-only actions."""

    def __init__(self, process_names, platform=None):
        self.process_names = tuple(process_names)
        self.platform = sys.platform if platform is None else platform

    def snapshot(self):
        if self.platform != "win32":
            raise SteamError(
                "unsupported_platform",
                f"Windows process inspection is unavailable on platform {self.platform!r}.",
                exit_code=2,
                details={"platform": self.platform, "supported_platform": "win32"},
            )
        script = _snapshot_script(self.process_names)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        command = "powershell" if self.platform == "win32" else "powershell.exe"
        try:
            completed = subprocess.run(
                [command, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                **_hidden_process_options(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SteamError(
                "process_inspection_failed",
                f"Windows process inspection could not run: {exc}",
            ) from exc
        if completed.returncode != 0:
            raise SteamError(
                "process_inspection_failed",
                f"Windows process inspection failed (PowerShell exit {completed.returncode}): {_bounded_text(completed.stderr)}",
            )
        text = (completed.stdout or "").lstrip("\ufeff").strip()
        if not text or text.casefold() == "null":
            return []
        try:
            rows = json.loads(text)
        except ValueError as exc:
            raise SteamError(
                "process_inspection_failed",
                f"Windows process inspection returned invalid JSON: {exc}",
            ) from exc
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            raise SteamError(
                "process_inspection_failed",
                "Windows process inspection returned an unexpected document",
            )
        normalized = []
        for row in rows:
            if not isinstance(row, dict):
                raise SteamError(
                    "process_inspection_failed",
                    "Windows process inspection returned a malformed process row",
                )
            pid = row.get("pid")
            if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
                raise SteamError(
                    "process_inspection_failed",
                    "Windows process inspection returned a row without a valid PID",
                )
            executable = row.get("executable")
            created = row.get("created")
            normalized.append(
                {
                    "pid": pid,
                    "name": row.get("name") if isinstance(row.get("name"), str) else "",
                    "executable": executable if isinstance(executable, str) else "",
                    "created": created if isinstance(created, str) else "",
                }
            )
        return normalized

    def memory_snapshot(self):
        """Return native Windows physical memory counters in KiB."""
        if self.platform != "win32":
            raise SteamError(
                "unsupported_platform",
                f"Windows memory inspection is unavailable on platform {self.platform!r}.",
                exit_code=2,
                details={"platform": self.platform, "supported_platform": "win32"},
            )
        script = """$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$item = Get-CimInstance Win32_OperatingSystem
ConvertTo-Json -InputObject @{
    available_kb=[int64]$item.FreePhysicalMemory
    total_kb=[int64]$item.TotalVisibleMemorySize
} -Compress
"""
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        try:
            completed = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-EncodedCommand",
                    encoded,
                ],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                **_hidden_process_options(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SteamError(
                "memory_inspection_failed",
                f"Windows memory inspection could not run: {exc}",
            ) from exc
        if completed.returncode != 0:
            raise SteamError(
                "memory_inspection_failed",
                "Windows memory inspection failed (PowerShell exit "
                f"{completed.returncode}): {_bounded_text(completed.stderr)}",
            )
        try:
            result = json.loads((completed.stdout or "").lstrip("\ufeff"))
        except ValueError as exc:
            raise SteamError(
                "memory_inspection_failed",
                f"Windows memory inspection returned invalid JSON: {exc}",
            ) from exc
        if not isinstance(result, dict):
            raise SteamError(
                "memory_inspection_failed",
                "Windows memory inspection returned an unexpected document",
            )
        available = result.get("available_kb")
        total = result.get("total_kb")
        if (
            isinstance(available, bool)
            or not isinstance(available, int)
            or available < 0
            or isinstance(total, bool)
            or not isinstance(total, int)
            or total < 1
            or available > total
        ):
            raise SteamError(
                "memory_inspection_failed",
                "Windows memory inspection returned invalid physical memory counters",
            )
        return {"available_kb": available, "total_kb": total}

    def launch(self, executable):
        if self.platform != "win32":
            raise SteamError(
                "unsupported_platform",
                f"Cannot launch Steam on platform {self.platform!r}.",
                exit_code=2,
                details={"platform": self.platform, "supported_platform": "win32"},
            )
        launch_options = (
            {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {}
        )
        try:
            process = subprocess.Popen(
                [executable],
                cwd=os.path.dirname(executable) or None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                **launch_options,
            )
        except (OSError, ValueError) as exc:
            raise SteamError(
                "steam_start_failed",
                f"Cannot launch the configured Steam executable {executable}: {exc}",
                details={"launch_path": _bounded_text(executable)},
            ) from exc
        return {"pid": process.pid}

    def close(self, pid):
        return self._taskkill(pid, force=False)

    def force(self, pid):
        return self._taskkill(pid, force=True)

    def _taskkill(self, pid, *, force):
        if self.platform != "win32":
            raise SteamError(
                "unsupported_platform",
                f"Cannot control Steam processes on platform {self.platform!r}.",
                exit_code=2,
                details={"platform": self.platform, "supported_platform": "win32"},
            )
        argv = ["taskkill"]
        if force:
            argv.append("/F")
        argv.extend(["/PID", str(pid)])
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                **_hidden_process_options(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SteamError(
                "steam_shutdown_failed",
                f"taskkill for Steam PID {pid} could not run: {exc}",
                details={"pid": pid, "force": force},
            ) from exc
        output = (completed.stdout or completed.stderr or "").strip()
        return {
            "pid": pid,
            "force": force,
            "exit_code": completed.returncode,
            "output": _bounded_text(output),
        }


def _hidden_process_options():
    return {"creationflags": 0x08000000} if os.name == "nt" else {}


def _same_identity(current, target):
    return current.get("created") == target.get("created") and _path_key(
        current.get("executable") or ""
    ) == _path_key(target.get("executable") or "")


class SteamController:
    """One command execution over an injected host, clock and path checker."""

    def __init__(
        self,
        config,
        host,
        *,
        clock=time.time,
        sleep=time.sleep,
        exists=os.path.isfile,
        base_dir=None,
        degradation_path=None,
    ):
        self.config = config
        self.host = host
        self.clock = clock
        self.sleep = sleep
        self.exists = exists
        self.state_path = config.state_path(base_dir)
        self.lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        self.degradation_path = (
            Path(degradation_path).expanduser().resolve(strict=False)
            if degradation_path is not None
            else (Path(base_dir or Path.cwd()) / DEFAULT_DEGRADATION_FILE).resolve(
                strict=False
            )
        )

    def error_result(self, command, error):
        result = self._base(command)
        result.update(error.result(command))
        return result

    def status(self):
        self._require_windows("status")
        try:
            state = _read_state(self.state_path)
        except SteamError as exc:
            result = self.error_result("status", exc)
            result["read_only"] = True
            result["process"] = self._unavailable_process()
            result["host_state"] = self._host_state(
                None, self._unknown_memory(exc.message), cooldown=None
            )
            return result
        cooldown = self._cooldown(state)
        try:
            matched = self._inspect()
        except SteamError as exc:
            result = self.error_result("status", exc)
            result["read_only"] = True
            result["cooldown"] = cooldown
            result["process"] = self._unavailable_process()
            result["host_state"] = self._host_state(
                None, self._unknown_memory(exc.message), cooldown=cooldown
            )
            return result
        result = self._base("status")
        memory = self._memory_status()
        result.update(
            {
                "ok": True,
                "exit_code": 0,
                "read_only": True,
                "cooldown": cooldown,
                "process": self._public_process(matched),
                "host_state": self._host_state(matched, memory, cooldown=cooldown),
            }
        )
        return result

    def report_auth_ticket_exhaustion(self):
        """Persist a host-wide auth-ticket failure for later launch preflight."""
        self._require_windows("status")
        matched = self._inspect()
        identity = self._steam_identity(matched)
        if identity is None:
            process_state = self._public_process(matched)["state"]
            raise SteamError(
                "steam_identity_unavailable",
                "Cannot persist host-wide Steam auth-ticket exhaustion because "
                "Steam is stopped or its executable and creation identity are "
                "not verified. No degradation marker was written; inspect "
                "'steam status' and retry after Steam is verified.",
                details={"steam_process_state": process_state, "recorded": False},
            )
        try:
            prior = self._read_degradation()
        except SteamError:
            prior = None
        document = (
            prior
            if prior and identity and prior.get("steam_identity") == identity
            else {
                "version": 1,
                "code": "CLIENT_STEAM_AUTH_EXHAUSTED",
                "detected_at": _utc_iso(self.clock()),
                "steam_identity": identity,
                "steam_process_state": self._public_process(matched)["state"],
            }
        )
        try:
            _atomic_write(self.degradation_path, document)
        except OSError as exc:
            raise SteamError(
                "degradation_state_write_failed",
                f"Cannot write host degradation state {self.degradation_path}: {exc}.",
                details={"state_file": str(self.degradation_path)},
            ) from exc
        state = _read_state(self.state_path)
        return {
            "ok": True,
            "command": "report_auth_ticket_exhaustion",
            "recorded": True,
            "host_state": self._host_state(
                matched,
                self._memory_status(),
                cooldown=self._cooldown(state),
            ),
        }

    def _memory_status(self):
        observed_at = _utc_iso(self.clock())
        inspect_memory = getattr(self.host, "memory_snapshot", None)
        if not callable(inspect_memory):
            return self._unknown_memory(
                "This host implementation does not expose Windows physical memory."
            )
        try:
            snapshot = inspect_memory()
        except (SteamError, OSError) as exc:
            return self._unknown_memory(str(exc))
        if not isinstance(snapshot, dict):
            return self._unknown_memory("Windows memory inspection returned no object.")
        available = snapshot.get("available_kb")
        total = snapshot.get("total_kb")
        if (
            isinstance(available, bool)
            or not isinstance(available, int)
            or available < 0
            or isinstance(total, bool)
            or not isinstance(total, int)
            or total < 1
            or available > total
        ):
            return self._unknown_memory(
                "Windows memory inspection returned invalid physical memory counters."
            )
        return {
            "available": available // 1024,
            "total": total // 1024,
            "observed_at": observed_at,
            "reason": None,
        }

    @staticmethod
    def _unknown_memory(reason):
        return {
            "available": None,
            "total": None,
            "observed_at": None,
            "reason": _bounded_text(reason, 512),
        }

    def _steam_identity(self, matched):
        if not matched or any(
            not row.get("executable") or not row.get("created") for row in matched
        ):
            return None
        rows = sorted(
            (
                _path_key(row.get("executable") or ""),
                row.get("created") or "",
            )
            for row in matched
        )
        encoded = json.dumps(rows, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _read_degradation(self):
        try:
            text = self.degradation_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError) as exc:
            raise SteamError(
                "degradation_state_unreadable",
                f"Host degradation state {self.degradation_path} cannot be read: {exc}.",
                details={"state_file": str(self.degradation_path)},
            ) from exc
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise SteamError(
                "degradation_state_unreadable",
                f"Host degradation state {self.degradation_path} is not valid JSON: {exc}.",
                details={"state_file": str(self.degradation_path)},
            ) from exc
        if (
            not isinstance(document, dict)
            or type(document.get("version")) is not int
            or document.get("version") != 1
            or document.get("code") != "CLIENT_STEAM_AUTH_EXHAUSTED"
            or not isinstance(document.get("detected_at"), str)
            or document.get("steam_process_state")
            not in ("stopped", "running", "running_unverified")
            or document.get("steam_identity") is not None
            and not re.fullmatch(r"[0-9a-f]{64}", str(document["steam_identity"]))
        ):
            raise SteamError(
                "degradation_state_unreadable",
                f"Host degradation state {self.degradation_path} has an unsupported or invalid schema.",
                details={"state_file": str(self.degradation_path)},
            )
        return document

    def _host_state(self, matched, memory, *, cooldown):
        process = (
            self._unavailable_process()
            if matched is None
            else self._public_process(matched)
        )
        try:
            degradation = self._read_degradation()
        except SteamError as exc:
            degradation = None
            degradation_error = exc.message
        else:
            degradation_error = None

        current_identity = (
            self._steam_identity(matched) if matched is not None else None
        )
        observed_failure = bool(degradation)
        identity_known = bool(degradation and degradation.get("steam_identity"))
        recovered = bool(
            observed_failure
            and current_identity
            and (
                (identity_known and current_identity != degradation["steam_identity"])
                or degradation.get("steam_process_state") == "stopped"
            )
        )
        if degradation_error:
            status = "unknown"
            degraded = None
            reason = degradation_error
        elif matched is None:
            status = "unknown"
            degraded = None
            reason = "Steam process inspection is unavailable."
        elif not matched:
            status = "degraded"
            degraded = True
            reason = "Steam is not running on the Windows host."
        elif any(not row.get("verified") for row in matched):
            status = "degraded"
            degraded = True
            reason = "A Steam process is present but its executable identity is not verified."
        elif observed_failure and not recovered:
            status = "degraded"
            degraded = True
            reason = (
                "Host-wide Steam auth-ticket exhaustion was observed; restart Steam "
                "on this Windows host before launching more clients."
            )
        else:
            status = "healthy"
            degraded = False
            reason = (
                "Steam process identity changed after the recorded auth-ticket "
                "exhaustion; the current ticket count is unknown."
                if recovered
                else None
            )

        if observed_failure and not recovered:
            ticket_state = "exhausted"
            ticket_reason = "A host-wide auth-ticket exhaustion was observed."
        elif recovered:
            ticket_state = "unknown"
            ticket_reason = (
                "Steam was restarted; the current pending-ticket count is not exposed."
            )
        else:
            ticket_state = "unknown"
            ticket_reason = (
                "Steam does not expose a supported API for its pending Web API auth-ticket count; "
                "no host-wide exhaustion has been observed."
            )

        recovery_action = (
            "steam restart" if process["state"] == "running" else "steam start"
        )
        recovery = {
            "steam_command": recovery_action,
            "cooldown_state_file": _bounded_text(self.state_path, MAX_PATH_CHARS),
            "degradation_state_file": _bounded_text(
                self.degradation_path, MAX_PATH_CHARS
            ),
            "client_reset_command": (
                'runner.py client reset-launch-failure --reason "Steam host recovered"'
            ),
        }
        return {
            "status": status,
            "degraded": degraded,
            "reason": reason,
            "steam_process": process,
            "degradation_detected_at": (
                degradation.get("detected_at") if degradation else None
            ),
            "degradation_recovered": recovered,
            "auth_tickets": {
                "state": ticket_state,
                "pending": None,
                "available": None,
                "reason": ticket_reason,
            },
            "memory_mb": memory,
            "recovery": recovery,
            "cooldown": cooldown,
        }

    def start(self):
        self._require_allowed("start")
        self._require_windows("start")
        # A running Steam makes start a read-only no-op even during cooldown.
        matched = self._inspect()
        if matched:
            self._require_verified(matched, before=self._public_process(matched))
            return self._start_noop(self._read_state(), matched)
        state = self._read_state()
        self._check_cooldown(state, "start")
        with _state_lock(self.lock_path, state_path=self.state_path):
            state = self._read_state()
            matched = self._inspect()
            if matched:
                self._require_verified(matched, before=self._public_process(matched))
                return self._start_noop(state, matched)
            self._check_cooldown(state, "start")
            before = self._public_process([])
            launch_path = self._resolve_launch_path()
            state = self._begin_operation(state, "start")
            exit_codes = {"shutdown": None, "start": 1}
            steps = [{"action": "start", "path": _bounded_text(launch_path)}]
            launch = {}
            after = before
            try:
                launch = self.host.launch(launch_path)
                steps[-1]["pid"] = launch.get("pid")
                after_matched, inspection_error = self._wait_for_verified_running(
                    self.clock() + START_CONFIRMATION_TIMEOUT_SECONDS
                )
                after = (
                    self._public_process(after_matched)
                    if after_matched or inspection_error is None
                    else self._unavailable_process()
                )
                if not after_matched or not all(
                    row["verified"] for row in after_matched
                ):
                    raise SteamError(
                        "steam_start_unconfirmed",
                        f"Steam launch was issued but no identity-verified Steam process appeared within {START_CONFIRMATION_TIMEOUT_SECONDS:.0f} s. Run 'steam status' before retrying; the cooldown remains active.",
                        details={
                            "launch": {
                                "path": _bounded_text(launch_path),
                                "pid": launch.get("pid"),
                            },
                            "inspection_error": (
                                inspection_error.message if inspection_error else None
                            ),
                        },
                    )
                exit_codes["start"] = 0
                state = self._finish_operation(state, "completed", exit_codes)
                result = self._base("start")
                result.update(
                    {
                        "ok": True,
                        "exit_code": 0,
                        "changed": True,
                        "no_op": False,
                        "before": before,
                        "after": after,
                        "launch": {
                            "path": _bounded_text(launch_path),
                            "pid": launch.get("pid"),
                        },
                        "steps": steps,
                        "cooldown": self._cooldown(state),
                        "process_exit_codes": exit_codes,
                    }
                )
                return result
            except SteamError as exc:
                raise self._fail_operation(
                    state,
                    exc,
                    before=before,
                    after=after,
                    steps=steps,
                    exit_codes=exit_codes,
                ) from exc

    def restart(self):
        self._require_allowed("restart")
        self._require_windows("restart")
        state = self._read_state()
        self._check_cooldown(state, "restart")
        with _state_lock(self.lock_path, state_path=self.state_path):
            state = self._read_state()
            self._check_cooldown(state, "restart")
            matched = self._inspect()
            before = self._public_process(matched)
            if not matched:
                raise SteamError(
                    "steam_not_running",
                    "Steam is not running. 'steam restart' never invents a restart; use 'steam start' and retry the client once Steam has signed in.",
                    details={
                        "before": before,
                        "cooldown": self._cooldown(state),
                        "changed": False,
                    },
                )
            self._require_verified(matched, before=before)
            if len(matched) > MAX_CONTROL_TARGETS:
                raise SteamError(
                    "too_many_steam_processes",
                    f"Matched {len(matched)} Steam processes, more than the supported {MAX_CONTROL_TARGETS}. Inspect manually; no process was changed.",
                    details={"before": before, "changed": False},
                )
            launch_path = self._resolve_launch_path()
            state = self._begin_operation(state, "restart")
            exit_codes = {"shutdown": 1, "start": None}
            steps = []
            after = before
            try:
                targets = self._revalidate_targets(matched)
                for target in targets:
                    step = self.host.close(target["pid"])
                    steps.append(
                        {
                            "action": "shutdown",
                            "mode": "graceful",
                            "pid": target["pid"],
                            "exit_code": step.get("exit_code"),
                        }
                    )
                remaining, inspected = self._wait_for_targets_gone(
                    targets,
                    self.clock() + self.config.graceful_shutdown_timeout_seconds,
                )
                if remaining and not inspected:
                    raise SteamError(
                        "steam_shutdown_unconfirmed",
                        "Steam process inspection became unavailable during the graceful shutdown wait; restart aborted without force-killing an unverified PID. Run 'steam status' after host inspection recovers.",
                        details={
                            "remaining_pids": [target["pid"] for target in remaining]
                        },
                    )
                if remaining:
                    remaining = self._revalidate_targets(remaining)
                    for target in remaining:
                        step = self.host.force(target["pid"])
                        steps.append(
                            {
                                "action": "shutdown",
                                "mode": "force",
                                "pid": target["pid"],
                                "exit_code": step.get("exit_code"),
                            }
                        )
                    remaining, inspected = self._wait_for_targets_gone(
                        remaining,
                        self.clock() + SHUTDOWN_CONFIRMATION_TIMEOUT_SECONDS,
                    )
                    if remaining and not inspected:
                        raise SteamError(
                            "steam_shutdown_unconfirmed",
                            "Steam process inspection became unavailable after the force attempt; restart aborted without starting a new Steam. Run 'steam status' after host inspection recovers.",
                            details={
                                "remaining_pids": [
                                    target["pid"] for target in remaining
                                ]
                            },
                        )
                leftover = self._inspect()
                after = self._public_process(leftover)
                if remaining:
                    raise SteamError(
                        "steam_shutdown_failed",
                        "Steam did not exit within the graceful and force deadlines; restart aborted before starting a new Steam. Inspect the process manually; the cooldown remains active.",
                        details={
                            "remaining_pids": [target["pid"] for target in remaining]
                        },
                    )
                if leftover:
                    raise SteamError(
                        "steam_still_running",
                        "Steam processes are still present after shutdown; restart aborted before starting another instance. Run 'steam status' and inspect the processes manually.",
                        details={"process": after},
                    )
                exit_codes["shutdown"] = 0
                exit_codes["start"] = 1
                launch = self.host.launch(launch_path)
                steps.append(
                    {
                        "action": "start",
                        "path": _bounded_text(launch_path),
                        "pid": launch.get("pid"),
                    }
                )
                after_matched, inspection_error = self._wait_for_verified_running(
                    self.clock() + START_CONFIRMATION_TIMEOUT_SECONDS
                )
                after = (
                    self._public_process(after_matched)
                    if after_matched or inspection_error is None
                    else self._unavailable_process()
                )
                if not after_matched or not all(
                    row["verified"] for row in after_matched
                ):
                    raise SteamError(
                        "steam_start_unconfirmed",
                        f"Steam was shut down, but no identity-verified Steam process appeared within {START_CONFIRMATION_TIMEOUT_SECONDS:.0f} s after launch. Run 'steam status' before retrying; the cooldown remains active.",
                        details={
                            "launch": {
                                "path": _bounded_text(launch_path),
                                "pid": launch.get("pid"),
                            },
                            "inspection_error": (
                                inspection_error.message if inspection_error else None
                            ),
                        },
                    )
                exit_codes["start"] = 0
                state = self._finish_operation(state, "completed", exit_codes)
                result = self._base("restart")
                result.update(
                    {
                        "ok": True,
                        "exit_code": 0,
                        "changed": True,
                        "before": before,
                        "after": after,
                        "launch": {
                            "path": _bounded_text(launch_path),
                            "pid": launch.get("pid"),
                        },
                        "steps": steps,
                        "cooldown": self._cooldown(state),
                        "process_exit_codes": exit_codes,
                    }
                )
                return result
            except SteamError as exc:
                raise self._fail_operation(
                    state,
                    exc,
                    before=before,
                    after=after,
                    steps=steps,
                    exit_codes=exit_codes,
                ) from exc

    def _start_noop(self, state, matched):
        process = self._public_process(matched)
        result = self._base("start")
        result.update(
            {
                "ok": True,
                "exit_code": 0,
                "changed": False,
                "no_op": True,
                "reason": "already_running",
                "before": process,
                "after": process,
                "cooldown": self._cooldown(state),
                "process_exit_codes": {},
            }
        )
        return result

    def _fail_operation(self, state, error, *, before, after, steps, exit_codes):
        try:
            self._finish_operation(state, "failed", exit_codes)
        except SteamError as finish_error:
            finish_error.details.setdefault("before", before)
            finish_error.details.setdefault("after", after)
            finish_error.details.setdefault("steps", steps)
            finish_error.details.setdefault("process_exit_codes", exit_codes)
            return finish_error
        error.details.setdefault("before", before)
        error.details.setdefault("after", after)
        error.details.setdefault("steps", steps)
        error.details.setdefault("process_exit_codes", exit_codes)
        error.details.setdefault("cooldown", self._cooldown(state))
        return error

    def _base(self, command):
        return {
            "command": command,
            "platform": self.host.platform,
            "config_path": _bounded_text(self.config.config_path, MAX_PATH_CHARS),
            "state_file": _bounded_text(self.state_path, MAX_PATH_CHARS),
            "allowed_commands": list(self.config.allowed_commands),
            "cooldown_floor_seconds": MIN_MUTATION_COOLDOWN_SECONDS,
        }

    def _require_allowed(self, command):
        if command in self.config.allowed_commands:
            return
        raise SteamError(
            "command_disabled",
            f"Steam {command} is disabled by steam_control.allowed_commands in {self.config.config_path}. Add {command!r} to that array to enable it. Nothing was changed.",
            details={
                "allowed_commands": list(self.config.allowed_commands),
                "changed": False,
            },
        )

    def _require_windows(self, command):
        if self.host.platform == "win32":
            return
        raise SteamError(
            "unsupported_platform",
            f"Steam {command} is supported only on native Windows (host platform is {self.host.platform!r}). Run runner.py on the Windows host that runs Steam. No process or state was changed.",
            exit_code=2,
            details={
                "platform": self.host.platform,
                "supported_platform": "win32",
                "changed": False,
            },
        )

    def _inspect(self):
        rows = self.host.snapshot()
        if not isinstance(rows, list):
            raise SteamError(
                "process_inspection_failed",
                "Process inspection returned an unexpected document; no process was changed.",
            )
        configured = {_path_key(path) for path in self.config.all_executable_paths()}
        matched = []
        for row in rows:
            pid = row.get("pid")
            if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
                raise SteamError(
                    "process_inspection_failed",
                    "Process inspection returned a row without a valid PID; no process was changed.",
                )
            executable = row.get("executable") or ""
            created = row.get("created") or ""
            matched.append(
                {
                    "pid": pid,
                    "name": row.get("name") or "",
                    "executable": executable,
                    "created": created,
                    "verified": bool(executable)
                    and bool(created)
                    and _path_key(executable) in configured,
                }
            )
        return matched

    def _require_verified(self, matched, *, before):
        unverified = [row for row in matched if not row["verified"]]
        if not unverified:
            return
        raise SteamError(
            "process_identity_mismatch",
            "Refusing to control Steam by process name alone: at least one matching process does not run from a configured Steam executable path. Update steam_control.executable_paths or candidate_paths, or stop the foreign process manually. No process was changed.",
            details={
                "before": before,
                "expected_paths": _bounded_paths(self.config.all_executable_paths()),
                "unverified_pids": [row["pid"] for row in unverified][
                    :MAX_PROCESS_ROWS
                ],
                "changed": False,
            },
        )

    def _resolve_launch_path(self):
        tried = []
        for path in self.config.all_executable_paths():
            tried.append(path)
            try:
                present = self.exists(path)
            except OSError:
                present = False
            if present:
                return path
        raise SteamError(
            "steam_executable_not_found",
            "No configured Steam executable exists. Set steam_control.executable_paths or candidate_paths to the steam.exe path on this host. Nothing was changed.",
            details={"tried_paths": _bounded_paths(tried), "changed": False},
        )

    def _revalidate_targets(self, targets):
        current = {row["pid"]: row for row in self._inspect()}
        live = []
        for target in targets:
            row = current.get(target["pid"])
            if row is None:
                continue
            if not row["verified"] or not _same_identity(row, target):
                raise SteamError(
                    "process_identity_changed",
                    f"PID {target['pid']} no longer has the verified Steam identity. No process action was taken for that PID; inspect 'steam status'.",
                    details={
                        "pid": target["pid"],
                        "expected_executable": _bounded_text(target["executable"]),
                        "observed_executable": _bounded_text(row["executable"]),
                    },
                )
            live.append(target)
        return live

    def _wait_for_targets_gone(self, targets, deadline):
        """Return (remaining targets, inspection succeeded at least once)."""
        if not targets:
            return [], True
        remaining = list(targets)
        inspection_ok = False
        while True:
            try:
                current = {row["pid"]: row for row in self._inspect()}
                inspection_ok = True
                remaining = [
                    target
                    for target in targets
                    if current.get(target["pid"]) is not None
                    and _same_identity(current[target["pid"]], target)
                ]
                if not remaining:
                    return [], True
            except SteamError:
                inspection_ok = False
            if self.clock() >= deadline:
                return remaining, inspection_ok
            self.sleep(POLL_INTERVAL_SECONDS)

    def _wait_for_verified_running(self, deadline):
        matched = []
        inspection_error = None
        while True:
            try:
                matched = self._inspect()
                inspection_error = None
                if matched and all(row["verified"] for row in matched):
                    return matched, None
            except SteamError as exc:
                inspection_error = exc
            if self.clock() >= deadline:
                return matched, inspection_error
            self.sleep(POLL_INTERVAL_SECONDS)

    def _public_process(self, matched):
        if not matched:
            state = "stopped"
        elif all(row["verified"] for row in matched):
            state = "running"
        else:
            state = "running_unverified"
        return {
            "state": state,
            "inspection": "ok",
            "matched": [self._public_row(row) for row in matched[:MAX_PROCESS_ROWS]],
            "total": len(matched),
            "verified_count": sum(1 for row in matched if row["verified"]),
            "truncated": len(matched) > MAX_PROCESS_ROWS,
        }

    def _unavailable_process(self):
        return {
            "state": "unavailable",
            "inspection": "unavailable",
            "matched": [],
            "total": 0,
            "verified_count": 0,
            "truncated": False,
        }

    def _public_row(self, row):
        return {
            "pid": row["pid"],
            "name": _bounded_text(row["name"], 96),
            "executable": _bounded_text(row["executable"]),
            "created": _bounded_text(row["created"], 64),
            "verified": bool(row["verified"]),
        }

    def _read_state(self):
        return _read_state(self.state_path)

    def _cooldown(self, state):
        last = state.get("last_operation")
        seconds = self.config.cooldown_seconds
        remaining = 0
        if last:
            now = self.clock()
            elapsed = now - float(last["epoch"])
            if elapsed < 0:
                remaining = seconds
            elif elapsed < seconds:
                remaining = max(1, math.ceil(seconds - elapsed))
        return {
            "floor_seconds": MIN_MUTATION_COOLDOWN_SECONDS,
            "seconds": seconds,
            "remaining_seconds": remaining,
            "active": remaining > 0,
            "last_operation": self._public_last_operation(last),
        }

    def _public_last_operation(self, last):
        if not last:
            return None
        codes = {}
        if isinstance(last.get("exit_codes"), dict):
            codes = {
                key: value
                for key, value in last["exit_codes"].items()
                if isinstance(value, int) and not isinstance(value, bool)
            }
        duration = last.get("duration_seconds")
        return {
            "command": last.get("command"),
            "status": last.get("status"),
            "started_at": _bounded_text(last.get("started_at"), 64),
            "finished_at": _bounded_text(last.get("finished_at"), 64),
            "duration_seconds": (
                duration
                if isinstance(duration, (int, float)) and not isinstance(duration, bool)
                else None
            ),
            "exit_codes": codes,
        }

    def _check_cooldown(self, state, command):
        cooldown = self._cooldown(state)
        if not cooldown["active"]:
            return cooldown
        raise SteamError(
            "cooldown_active",
            f"Steam {command} refused: {cooldown['remaining_seconds']} s of the {cooldown['seconds']} s cooldown remain. Wait before retrying; repeated Steam restarts churn the auth-ticket pool. Nothing was changed.",
            details={
                "cooldown": cooldown,
                "last_operation": cooldown["last_operation"],
                "changed": False,
            },
        )

    def _begin_operation(self, state, command):
        now = self.clock()
        document = {
            "version": 1,
            "last_operation": {
                "command": command,
                "status": "in_progress",
                "started_at": _utc_iso(now),
                "epoch": now,
            },
        }
        self._write_state(document)
        return document

    def _finish_operation(self, state, status, exit_codes):
        last = state["last_operation"]
        now = self.clock()
        last["status"] = status
        last["finished_at"] = _utc_iso(now)
        last["duration_seconds"] = round(max(0.0, now - float(last["epoch"])), 3)
        last["exit_codes"] = exit_codes
        self._write_state(state)
        return state

    def _write_state(self, state):
        try:
            _atomic_write(self.state_path, state)
        except OSError as exc:
            raise SteamError(
                "cooldown_state_write_failed",
                f"Cannot write cooldown state {self.state_path}: {exc}. The Steam operation may have completed; run 'steam status' before retrying.",
                details={"state_file": _bounded_text(self.state_path, MAX_PATH_CHARS)},
            ) from exc


def dispatch(
    command,
    config,
    *,
    host=None,
    clock=time.time,
    sleep=time.sleep,
    exists=os.path.isfile,
    base_dir=None,
    degradation_path=None,
):
    """Run one command and always return a serializable receipt."""
    host = host if host is not None else WindowsSteamHost(config.process_names)
    controller = SteamController(
        config,
        host,
        clock=clock,
        sleep=sleep,
        exists=exists,
        base_dir=base_dir,
        degradation_path=degradation_path,
    )
    try:
        if command == "status":
            result = controller.status()
        elif command == "start":
            result = controller.start()
        elif command == "restart":
            result = controller.restart()
        elif command == "report_auth_ticket_exhaustion":
            result = controller.report_auth_ticket_exhaustion()
        else:
            raise SteamError(
                "unknown_command",
                f"Unsupported Steam command {command!r}; expected status, start or restart.",
                exit_code=2,
            )
    except SteamError as exc:
        result = controller.error_result(command, exc)
    result.setdefault("exit_code", 0 if result.get("ok") else 1)
    return result


def cli(action, config_path=None):
    """Print one compact JSON receipt and return the process exit code."""
    try:
        config = load_config(config_path)
    except SteamError as exc:
        result = exc.result(action)
        if "config_path" not in result:
            default = DEFAULT_CONFIG_PATH if config_path is None else Path(config_path)
            result["config_path"] = _bounded_text(
                Path(default).expanduser().resolve(strict=False), MAX_PATH_CHARS
            )
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return exc.exit_code
    result = dispatch(action, config)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return int(result.get("exit_code", 1))
