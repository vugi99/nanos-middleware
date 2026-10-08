"""Scoped native game/CEF window screenshots on Windows and WSL.

WSL needs a Windows Python interpreter (NAT_WINDOWS_PYTHON may name it).
Only windows owned by tracked client launchers or their descendants are exposed.
Screenshots require a `--full` client: a light client runs with -nullrhi and
never creates a game render window, so it is refused before the host is spawned.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import client
import runtime
import windows_host


class CaptureError(RuntimeError):
    """A native window operation could not be completed."""


def _positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CaptureError(f"{name} must be a positive integer")
    return value


def _tracked_clients():
    entries = []
    for entry in client.load_clients_state():
        if (not isinstance(entry, dict) or type(entry.get('pid')) is not int or entry['pid'] < 1):
            continue
        if isinstance(entry.get('identity'), str):
            primary = next((node for node in entry.get('processes', [])
                            if node.get('pid') == entry['pid'] and node.get('identity') == entry['identity']), None)
            if not entry.get('verified_tree') or entry.get('tree_uncertain') or not primary or not entry.get('run_id'):
                raise CaptureError('Client runtime identity is unavailable; preserve ownership and inspect the host')
            entry = {**entry, 'runtime_record': True,
                     'identity': {'created': primary['identity'], 'executable': primary['executable']},
                     'launch_marker': '-nanos-session-' + entry['run_id']}
        entries.append(entry)
    return entries


def _tracked_pids(client_pid):
    tracked = {entry.get("pid") for entry in _tracked_clients()}
    if client_pid is not None:
        _positive_int(client_pid, "client PID")
        if client_pid not in tracked:
            raise CaptureError(f"Client PID {client_pid} is not tracked by middleware")
        return [client_pid]
    if not tracked:
        raise CaptureError("No tracked clients; start a client through middleware first")
    return sorted(tracked)


def _reject_light_clients(client_pid):
    """Refuse before spawning the Windows helper when the target cannot render.

    A light client runs with -nullrhi, so it never creates a game render window
    and PrintWindow has nothing to capture. Failing here explains why instead of
    surfacing an empty window list.
    """
    light = [entry for entry in _tracked_clients()
             if entry.get("light") and (client_pid is None or entry.get("pid") == client_pid)]
    if light:
        pids = ", ".join(str(entry["pid"]) for entry in light)
        raise CaptureError(
            f"Client PID(s) {pids} run in light mode (-nullrhi) and have no game window; "
            "restart the client with 'client start --full' to capture screenshots")


def _windows_path(path):
    if sys.platform == "win32":
        return str(path)
    try:
        result = subprocess.run(["wslpath", "-w", str(path)], capture_output=True,
                                text=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CaptureError("Native screenshots require Windows or WSL with wslpath") from exc
    return result.stdout.strip()


def _python_command(python_exe=None):
    if sys.platform == "win32":
        return [python_exe or os.environ.get("NAT_WINDOWS_PYTHON") or sys.executable]
    configured = python_exe or os.environ.get("NAT_WINDOWS_PYTHON")
    if configured:
        return [client.to_wsl_path(configured)]
    found = shutil.which("python.exe")
    if found:
        return [found]
    # Common standalone installation paths; no dependency on a specific version.
    candidates = sorted(Path("/mnt/c").glob("Python*/python.exe"), reverse=True)
    if candidates:
        return [str(candidates[0])]
    raise CaptureError("Windows Python is required for screenshots; set NAT_WINDOWS_PYTHON to python.exe")


def _call_host(request, timeout, python_exe):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 120:
        raise CaptureError("Timeout must be between 0 and 120 seconds")
    request = {**request, "timeout": max(0.1, timeout - 2)}
    if windows_host.available():
        try:
            return windows_host.request('capture', {'request': request, 'entries': _tracked_clients()}, timeout=timeout)
        except windows_host.HostError as exc:
            raise CaptureError(str(exc)) from exc
    identities = [entry for entry in _tracked_clients() if entry.get('runtime_record')]
    if identities:
        request['identities'] = identities
    script = Path(__file__).resolve().with_name("windows_capture_host.py")
    command = _python_command(python_exe) + [_windows_path(script)]
    try:
        result = subprocess.run(command, input=json.dumps(request), capture_output=True,
                                text=True, timeout=timeout, encoding="utf-8", **runtime.hidden_process_options())
    except subprocess.TimeoutExpired as exc:
        raise CaptureError("Native window operation timed out; the target may be unresponsive") from exc
    except OSError as exc:
        raise CaptureError(f"Could not run Windows Python: {exc}") from exc
    try:
        reply = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise CaptureError(f"Windows capture helper failed: {result.stderr.strip()[:1000]}") from exc
    if result.returncode or not isinstance(reply, dict) or not reply.get("ok"):
        reason = reply.get("error", "invalid response") if isinstance(reply, dict) else "invalid response"
        raise CaptureError(f"Windows capture helper: {reason}")
    return reply["result"]


def list_windows(client_pid=None, timeout=15, python_exe=None):
    """Return visible native windows scoped to tracked clients and their children."""
    return _call_host({"action": "list", "roots": _tracked_pids(client_pid)}, timeout, python_exe)


def capture_window(output, client_pid=None, hwnd=None, kind="game", timeout=15,
                   python_exe=None, frame=True):
    """Capture one native window with PrintWindow, refusing ambiguous selection.

    kind is game, devtools, or any; an explicit hwnd overrides kind selection.
    frame=True composites the native title bar and borders around the rendered
    client area; frame=False returns the client area alone. Light clients have
    no render window and are refused. Minimized windows must be restored
    manually.
    """
    if not isinstance(frame, bool):
        raise CaptureError("Frame selection must be a boolean")
    roots = _tracked_pids(client_pid)
    if hwnd is not None:
        _positive_int(hwnd, "window handle")
    if kind not in ("game", "devtools", "any"):
        raise CaptureError("Window kind must be game, devtools, or any")
    _reject_light_clients(client_pid)
    path = Path(output).expanduser().resolve()
    if path.suffix.lower() != ".png":
        raise CaptureError("Screenshot output must use the .png extension")
    path.parent.mkdir(parents=True, exist_ok=True)
    result = _call_host({"action": "capture", "roots": roots, "hwnd": hwnd,
                         "kind": kind, "frame": frame, "output": _windows_path(path)},
                        timeout, python_exe)
    result["output"] = str(path)
    return result
