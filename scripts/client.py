#!/usr/bin/env python3
"""
Client Management Tool for Nanos World Client (WSL & Windows Bridge).

Internal Behaviors & Architecture:
- Spawns NanosWorld.exe from the regular Steam install, falling back to the
  nanos-world-playtest install for playtest-only accounts.
- Adds -playtest to client launches by default.
- Supports lightweight debugging clients using -nullrhi -log (disables rendering pipeline).
- WSL2 Networking:
  - Nanos World game traffic runs over UDP. WSL2 `localhost` forwarding relays
    TCP only, so a Windows client joining `127.0.0.1:<port>` can never reach a
    server running inside WSL2. Loopback connect targets are therefore rewritten
    to the WSL2 VM IP automatically (e.g. 172.x.x.x) when spawned from WSL.
  - Launches use the canonical `+connect <ip>:<port>` argument form.
  - `subprocess.Popen` of a Windows exe from WSL returns the /init interop
    wrapper PID, not the Shipping game PID; the game PID is resolved using
    a unique launch marker and Windows process identity for tracking/stopping.
- Graceful Shutdown Mechanism:
  - On Windows: Uses EnumWindows and AttachConsole Win32 API calls.
  - On WSL/Linux: Invokes taskkill.exe /PID only for identity-verified owned clients.
  - Gives Unreal Engine up to 4 seconds to flush stdout/log buffers to disk and disconnect cleanly.
  - Falls back to force termination (taskkill /F /T /PID) if client process fails to exit cleanly.
- Tracks active spawned client PIDs in .logs/clients.json.
"""

import argparse
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from functools import wraps

import client_processes
import runtime
import windows_host

DEFAULT_CLIENT_PATH_WIN = r"C:\Program Files (x86)\Steam\steamapps\common\nanos-world\NanosWorld.exe"
PLAYTEST_CLIENT_PATH_WIN = r"C:\Program Files (x86)\Steam\steamapps\common\nanos-world-playtest\NanosWorld.exe"
DEFAULT_CLIENT_PATH_WSL = r"/mnt/c/Program Files (x86)/Steam/steamapps/common/nanos-world/NanosWorld.exe"
PLAYTEST_CLIENT_PATH_WSL = r"/mnt/c/Program Files (x86)/Steam/steamapps/common/nanos-world-playtest/NanosWorld.exe"
CLIENTS_STATE_FILE = os.path.join(".logs", "clients.json")
DEFAULT_CONNECT = "127.0.0.1:7777"
DEFAULT_LIGHT_CLIENT_TIMEOUT = 1200
DEFAULT_FULL_CLIENT_TIMEOUT = 600

WM_CLOSE = 0x0010
WM_SYSCOMMAND = 0x0112
SC_CLOSE = 0xF060

def to_wsl_path(path):
    if not path:
        return path
    if sys.platform != "win32" and len(path) >= 2 and path[1] == ":":
        try:
            res = subprocess.run(["wslpath", "-u", path], capture_output=True, text=True)
            out = res.stdout.strip()
            if res.returncode == 0 and out:
                return out
        except Exception:
            pass
        drive = path[0].lower()
        rest = path[2:].replace("\\", "/")
        candidate = f"/mnt/{drive}{rest}"
        if os.path.exists(candidate):
            return candidate
        try:
            if os.path.exists("/proc/mounts"):
                with open("/proc/mounts", "r", encoding="utf-8", errors="ignore") as mf:
                    for line in mf:
                        parts = line.split()
                        if len(parts) >= 2 and parts[0].lower().startswith(f"{drive}:"):
                            return f"{parts[1]}{rest}"
        except Exception:
            pass
        return candidate
    return path

def resolve_client_path(client_path=None):
    if client_path:
        resolved = to_wsl_path(client_path)
        if os.path.exists(resolved):
            return resolved
        return client_path

    if sys.platform == "win32":
        if os.path.exists(DEFAULT_CLIENT_PATH_WIN):
            return DEFAULT_CLIENT_PATH_WIN
        if os.path.exists(PLAYTEST_CLIENT_PATH_WIN):
            return PLAYTEST_CLIENT_PATH_WIN
        return DEFAULT_CLIENT_PATH_WIN

    # Prefer a regular game install on any mounted Steam drive. Accounts with
    # access only to the playtest install use its separate Steam library path.
    for game_dir in ("nanos-world", "nanos-world-playtest"):
        for drive in ("c", "d", "e"):
            candidate = f"/mnt/{drive}/Program Files (x86)/Steam/steamapps/common/{game_dir}/NanosWorld.exe"
            if os.path.exists(candidate):
                return candidate
    return DEFAULT_CLIENT_PATH_WSL

def ensure_logs_dir():
    os.makedirs(".logs", exist_ok=True)

def client_context():
    context = os.environ.get("NANOS_CLIENT_CONTEXT", "standalone")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", context):
        raise ValueError("Client context must contain 1-64 letters, digits, underscores or hyphens")
    return context


def clients_state_path():
    context = client_context()
    return CLIENTS_STATE_FILE if context == "standalone" else os.path.join(".logs", "clients", context + ".json")


def serialized(operation):
    """Serialize state mutations in one context, including timeout watchers."""
    @wraps(operation)
    def wrapped(*args, **kwargs):
        path = clients_state_path() + ".lock"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a+b") as lock:
            if os.name == "nt":
                import msvcrt
                if lock.tell() == 0:
                    lock.write(b"0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            return operation(*args, **kwargs)
    return wrapped


def load_clients_state():
    try:
        with open(clients_state_path(), encoding="utf-8") as stream:
            state = json.load(stream)
            return state if isinstance(state, list) else []
    except (OSError, ValueError):
        return []


def save_clients_state(clients):
    path = clients_state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(clients, stream, indent=2)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def find_running_client_pids():
    processes = client_processes.snapshot()
    return None if processes is None else list(processes)


def reconcile_attribution(entries, processes):
    """Recover unresolved launches once the owning Windows host is accessible."""
    changed = False
    for entry in entries:
        if not processes:
            continue
        marker = entry.get("launch_marker")
        candidates = client_processes.game_candidates(processes, marker)
        if len(candidates) == 1 and (entry.get('pid') != candidates[0]['pid'] or entry.get('attribution') == 'unresolved'):
            identity = candidates[0]
            entry.update(pid=identity["pid"], identity=identity, attribution="verified",
                         context=client_context())
            changed = True
    if changed:
        save_clients_state(entries)
    return entries


def close_pid_gracefully_win32(pid):
    """Attempts Win32 window and console shutdown for a specific PID when running on native Windows."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        hwnds = []

        def enum_cb(hwnd, lparam):
            window_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
            if window_pid.value == pid:
                hwnds.append(hwnd)
            return True

        user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
        for hwnd in hwnds:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            user32.PostMessageW(hwnd, WM_SYSCOMMAND, SC_CLOSE, 0)

        kernel32.FreeConsole()
        if kernel32.AttachConsole(pid):
            console_hwnd = kernel32.GetConsoleWindow()
            if console_hwnd:
                user32.PostMessageW(console_hwnd, WM_CLOSE, 0, 0)
                user32.PostMessageW(console_hwnd, WM_SYSCOMMAND, SC_CLOSE, 0)
            kernel32.SetConsoleCtrlHandler(None, True)
            kernel32.GenerateConsoleCtrlEvent(0, 0) # CTRL_C_EVENT
            kernel32.FreeConsole()
    except Exception:
        pass

@serialized
def stop_clients(target_pid=None, launch_marker=None):
    """Stop only identity-verified clients owned by the selected context."""
    processes = client_processes.snapshot()
    tracked = reconcile_attribution(load_clients_state(), processes)
    targets = [entry for entry in tracked if
               (target_pid is None or entry.get("pid") == target_pid) and
               (launch_marker is None or entry.get("launch_marker") == launch_marker)]
    if not targets:
        print("No running target NanosWorld client processes tracked in this context.")
        return target_pid is None
    succeeded = True
    removed = set()
    taskkill = "taskkill" if sys.platform == "win32" else "taskkill.exe"
    for index, entry in enumerate(targets):
        if index:
            processes = client_processes.snapshot()
        pid = entry.get("pid")
        verified = client_processes.matches(entry, processes)
        if verified is None:
            print(f"CLIENT_HOST_UNAVAILABLE: PID {pid} cannot be verified; state preserved. "
                  "Use the owning Windows host context. Legacy PID-only records require manual host verification.")
            succeeded = False
            continue
        if not verified:
            removed.add((pid, entry.get("launch_marker")))
            continue
        print(f"Attempting graceful shutdown for client PID: {pid}...")
        try:
            if sys.platform == "win32":
                close_pid_gracefully_win32(pid)
            elif windows_host.available():
                windows_host.request('stop', {'entry': entry})
            else:
                subprocess.run([taskkill, "/PID", str(pid)], capture_output=True, timeout=5)
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                verified = client_processes.matches(entry, client_processes.snapshot())
                if verified is not True:
                    break
                time.sleep(0.5)
            # Recheck identity immediately before escalation; never kill a reused PID.
            verified = client_processes.matches(entry, client_processes.snapshot())
            if verified is True:
                print(f"Forcing taskkill for remaining client PID: {pid}...")
                if windows_host.available():
                    windows_host.request('stop', {'entry': entry, 'force': True})
                else:
                    subprocess.run([taskkill, "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=5, **runtime.hidden_process_options())
                verified = client_processes.matches(entry, client_processes.snapshot())
            if verified is False:
                print(f"Client PID {pid} exited.")
                removed.add((pid, entry.get("launch_marker")))
            else:
                print(f"CLIENT_STOP_UNCONFIRMED: PID {pid}; state preserved.")
                succeeded = False
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"CLIENT_STOP_UNCONFIRMED: PID {pid}: {exc}; state preserved.")
            succeeded = False
    if removed:
        save_clients_state([entry for entry in load_clients_state()
                            if (entry.get("pid"), entry.get("launch_marker")) not in removed])
    return succeeded


def run_timeout_watcher(pid, timeout_seconds, launch_marker=None):
    """Never substitute a reused PID or a client from another launch/context."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        entries = [entry for entry in load_clients_state() if entry.get("pid") == pid and
                   entry.get("launch_marker") == launch_marker]
        if not entries:
            return
        verified = client_processes.matches(entries[0], client_processes.snapshot())
        if verified is False:
            return
        if time.monotonic() >= deadline:
            print(f"[Auto-Stop] Client PID {pid} exceeded timeout of {timeout_seconds}s.")
            stop_clients(target_pid=pid, launch_marker=launch_marker)
            return
        time.sleep(2.0)


def get_wsl_ip():
    """Returns the primary WSL2 VM IPv4 address, or None when not resolvable.

    WSL2 uses a NAT'd VM network: the Windows host reaches WSL services through
    this IP (localhost forwarding is TCP-only, see module docstring).
    """
    if sys.platform == "win32":
        return None
    try:
        res = subprocess.run(["hostname", "-I"], capture_output=True, text=True)
        if res.returncode == 0:
            for ip in res.stdout.split():
                ip = ip.strip()
                if ip and not ip.startswith("127."):
                    return ip
    except Exception:
        pass
    try:
        res = subprocess.run(["ip", "-4", "addr", "show", "eth0"], capture_output=True, text=True)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                line = line.strip()
                if line.startswith("inet "):
                    ip = line.split()[1].split("/")[0]
                    if not ip.startswith("127."):
                        return ip
    except Exception:
        pass
    return None

def resolve_connect_address(connect):
    """Rewrites loopback connect targets to the WSL2 VM IP when the Windows
    client is spawned from WSL, so UDP game traffic can reach the WSL server.

    Non-loopback targets and native-Windows runs are returned unchanged.
    """
    if sys.platform == "win32" or not connect:
        return connect
    host, sep, port = connect.rpartition(":")
    if host.lower() not in ("127.0.0.1", "localhost", "::1", ""):
        return connect
    wsl_ip = get_wsl_ip()
    if not wsl_ip:
        return connect
    if sep and port.isdigit():
        return f"{wsl_ip}:{port}"
    return f"{wsl_ip}:7777"

def resolve_real_client_pid(prev_pids, launch_marker=None):
    """Resolve only a unique process carrying this launch's random marker."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        processes = client_processes.snapshot()
        if processes is None:
            return None
        candidates = client_processes.game_candidates(processes, launch_marker, prev_pids)
        if len(candidates) == 1:
            return candidates[0]['pid']
        if len(candidates) > 1:
            return None
        time.sleep(0.5)
    return None

def split_windows_args(args_str):
    r"""Splits a Windows command-line string into a list of arguments according to Windows rules.
    Preserves Windows backslashes in paths (e.g. C:\path\to\file) and handles double-quoted arguments with spaces.
    """
    if not args_str:
        return []
    if isinstance(args_str, (list, tuple)):
        return list(args_str)
    tokens = []
    current = []
    in_quotes = False
    for c in args_str:
        if c == '"':
            in_quotes = not in_quotes
        elif c in (' ', '\t') and not in_quotes:
            if current:
                tokens.append(''.join(current))
                current = []
        else:
            current.append(c)
    if current:
        tokens.append(''.join(current))
    return tokens

def start_health_monitor(pid, spawn_time):
    """Keep Windows process handles alive to retain crash exit codes after death."""
    try:
        from pathlib import Path

        import window_capture

        output = Path(".logs", f"client_health_{pid}.json").resolve()
        output.unlink(missing_ok=True)
        host = Path(__file__).resolve().with_name("windows_capture_host.py")
        cmd = window_capture._python_command() + [window_capture._windows_path(host),
               "--monitor", str(pid), str(spawn_time), window_capture._windows_path(output)]
        with open(output.with_suffix(".log"), "w", encoding="utf-8") as monitor_log:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=monitor_log,
                             stderr=monitor_log, start_new_session=True, **runtime.hidden_process_options())
        return True
    except Exception as exc:
        print(f"Warning: Native client health monitor unavailable: {exc}. "
              "QuickEdit may freeze the console; do not click/select text. Press Enter/Escape to recover.")
        return False


def steam_running(exe_path):
    """Return True/False for the client's host, or None if querying failed.

    Windows executables launched through WSL require Windows Steam; a Linux
    Steam process cannot satisfy that prerequisite.
    """
    is_windows_host = sys.platform == "win32" or exe_path.lower().endswith(".exe")
    if windows_host.available() and is_windows_host:
        try:
            return windows_host.request('steam')
        except windows_host.HostError:
            return None
    if is_windows_host:
        tasklist = "tasklist" if sys.platform == "win32" else "tasklist.exe"
        cmd = [tasklist, "/FI", "IMAGENAME eq steam.exe", "/FO", "CSV", "/NH"]
    else:
        cmd = ["pgrep", "-x", "steam"]
    try:
        result = subprocess.run(cmd, capture_output=True, errors="replace", timeout=5, **runtime.hidden_process_options())
    except (OSError, subprocess.TimeoutExpired):
        return None
    if is_windows_host:
        if result.returncode != 0:
            return None
        return any(len(row) > 1 and row[0].casefold() == "steam.exe" and row[1].isdigit()
                   for row in csv.reader(io.StringIO(result.stdout)))
    if result.returncode not in (0, 1):
        return None
    return result.returncode == 0


def resolve_client_timeout(timeout, light):
    """Apply mode-specific auto-stop defaults while preserving explicit values."""
    if timeout is not None:
        return timeout
    return DEFAULT_LIGHT_CLIENT_TIMEOUT if light else DEFAULT_FULL_CLIENT_TIMEOUT


@serialized
def start_client(connect=None, light=True, count=1, client_path=None, timeout=None, extra_args="", skip_steam_check=False):
    """Spawns N client instances with specified options and optional extra Unreal Engine arguments."""
    if connect is None:
        connect = DEFAULT_CONNECT
    timeout = resolve_client_timeout(timeout, light)
    exe_path = resolve_client_path(client_path)
    if not os.path.exists(exe_path):
        print(f"Error: Client executable not found at '{os.path.abspath(exe_path)}'")
        print("Tip: Pass a custom path via --exe <path>, or skip the client if this is an intentional headless run.")
        return False

    if not skip_steam_check:
        steam = steam_running(exe_path)
        if steam is not True:
            if steam is False:
                print("STEAM_NOT_RUNNING: Steam is not running. Please start Steam before launching a Nanos World client.")
                print("Agent action: Ask the user to start Steam on the client host. "
                      "If work can be done without the client, continue that work; otherwise stop until Steam is running.")
                return False
            else:
                print("STEAM_CHECK_UNAVAILABLE: Could not verify Steam on the client host. "
                      "Launching and watching for the client's Steam-required dialog. "
                      "Window monitoring requires Windows host access; unavailable inspection is not proof Steam is missing.")

    resolved_connect = resolve_connect_address(connect)
    if resolved_connect != connect:
        print(f"Info: Rewrote connect target '{connect}' to WSL2 IP '{resolved_connect}' (UDP is not forwarded over WSL localhost).")

    processes = client_processes.snapshot()
    if processes is None:
        print("CLIENT_HOST_UNAVAILABLE: Windows process inspection failed (including possible WSL interop/socket failure). "
              "Run runner.py host start from an allowed host context, then retry; "
              "the durable bridge restores sandbox client operations. No client was launched and state is preserved.")
        return False
    known_pids = set(processes)
    # A new launch begins a new attempt; retire dead clients from older attempts.
    clients_state = [entry for entry in reconcile_attribution(load_clients_state(), processes)
                     if client_processes.matches(entry, processes) is not False]
    spawned = []
    server_state = runtime.read_state()
    # Remote targets are not members of this workspace's server generation.
    host, _, target_port = connect.rpartition(":")
    local_target = host.lower() in ("127.0.0.1", "localhost", "::1", "") and target_port == str(server_state.get("port") or runtime.configured_ports()[0][1])

    for i in range(count):
        parsed_extra = split_windows_args(extra_args) if extra_args else []
        marker = "-NanosMiddlewareLaunch=" + uuid.uuid4().hex
        cmd = [exe_path, marker]
        if not any(
            arg.casefold() == "-playtest" or arg.casefold().startswith("-steam_app=")
            for arg in parsed_extra
        ):
            cmd.append("-steam_app=playtest")
        cmd.extend(["+connect", resolved_connect])
        if light:
            cmd.extend(['-nullrhi', '-log'])

        if parsed_extra:
            cmd.extend(parsed_extra)

        print(f"Spawning client #{i+1}: {' '.join(cmd)}" + (f" (Timeout: {timeout}s)" if timeout > 0 else ""))
        # Detach stdio: the Windows exe (via WSL interop) inherits and holds the
        # parent's stdout/stderr pipes, which would hang the caller until exit.
        try:
            if windows_host.available():
                from types import SimpleNamespace

                import window_capture
                host_cmd = [window_capture._windows_path(exe_path), *cmd[1:]]
                proc = SimpleNamespace(**windows_host.request('launch', {'argv': host_cmd}))
            else:
                proc = subprocess.Popen(cmd, cwd=os.path.dirname(exe_path) or None,
                                        start_new_session=True,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            # A host timeout can happen after launch; keep the marker for reconciliation.
            if isinstance(exc, windows_host.HostError):
                clients_state.append({'pid': None, 'launch_marker': marker,
                                      'spawn_time': time.time(), 'attribution': 'unresolved'})
            save_clients_state(clients_state)
            print(f"CLIENT_LAUNCH_FAILED: {exc}; existing client records preserved.")
            return False
        client_pid = resolve_real_client_pid(known_pids, marker)
        identity = (client_processes.snapshot() or {}).get(client_pid)
        if client_pid is None or not identity or marker not in (identity.get("command") or ""):
            clients_state.append({"pid": None, "wrapper_pid": proc.pid, "launch_marker": marker,
                                  "spawn_time": time.time(), "attribution": "unresolved"})
            save_clients_state(clients_state)
            print("CLIENT_PID_UNRESOLVED: Cannot uniquely verify the Windows client PID. "
                  "The wrapper PID is diagnostic only; no monitor or timeout kill was scheduled. "
                  "Launch may have succeeded; inspect the owning Windows host before retrying.")
            return False
        known_pids.add(client_pid)
        client_info = {
            "pid": client_pid,
            "identity": identity,
            "launch_marker": marker,
            "context": client_context(),
            "spawn_time": time.time(),
            "timeout": timeout,
            "connect": resolved_connect,
            "server_instance_id": server_state.get("instance_id") if local_target else None,
            "local_server": local_target,
            "light": light,
            "extra_args": extra_args if isinstance(extra_args, str) else " ".join(extra_args)
        }
        if windows_host.available():
            try:
                client_info['health_monitor'] = windows_host.request('monitor', {'entry': client_info})
            except windows_host.HostError as exc:
                client_info['health_monitor'] = False
                print(f'Warning: Native client health monitor unavailable: {exc}')
        else:
            client_info["health_monitor"] = start_health_monitor(client_pid, client_info["spawn_time"])
        if light or any(arg.casefold() == "-log" for arg in parsed_extra):
            print("[client] Disabling console QuickEdit via native monitor; avoid clicking/selecting text until protected. "
                  "If frozen, press Enter/Escape or restart the client.")
        clients_state.append(client_info)
        spawned.append(client_pid)
        save_clients_state(clients_state)

        if timeout > 0:
            try:
                if windows_host.available():
                    windows_host.request('watch', {'entry': client_info, 'context': client_context()})
                    continue
                watcher_log_path = os.path.join(".logs", f"watcher_{client_pid}.log")
                with open(watcher_log_path, "w", buffering=1, encoding="utf-8") as watcher_log_file:
                    subprocess.Popen(
                        [sys.executable, os.path.abspath(__file__), "--watcher", str(client_pid), str(timeout), marker],
                        stdout=watcher_log_file,
                        stderr=watcher_log_file,
                        start_new_session=True,
                        **runtime.hidden_process_options()
                    )
            except Exception as e:
                print(f"Warning: Failed to launch timeout watcher for PID {client_pid}: {e}")

    save_clients_state(clients_state)
    print(f"Successfully spawned {count} client(s) with PIDs: {spawned}")
    print("Note: Clients take 5-15 seconds to connect to the server.")
    return True

def recent_auto_stops(logs_dir=".logs"):
    """Scans `.logs/watcher_*.log` for `[Auto-Stop]` lines emitted by the client
    timeout watcher, returning a list of human-readable descriptions.

    A client that silently auto-stopped (timeout) is otherwise indistinguishable
    from "no connected clients", which made live test runs look like a bug. This
    lets `client status` and `signals wait` surface the real cause.
    """
    events = []
    if not logs_dir or not os.path.isdir(logs_dir):
        return events
    try:
        for fname in sorted(os.listdir(logs_dir)):
            if not (fname.startswith("watcher_") and fname.endswith(".log")):
                continue
            path = os.path.join(logs_dir, fname)
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        stripped = line.strip()
                        if "[Auto-Stop]" in stripped:
                            events.append(stripped)
            except Exception:
                continue
    except Exception:
        pass
    return events

def clear_client_cache(package_name=None, all_packages=False):
    """Deletes a package's client-side cache directories so a subsequent join
    re-downloads its files.

    Deleted/renamed package files sync to CONNECTED clients via `package
    reload all` (the server re-scans its Packages/ folders and pushes the
    updated file list), but a client that was offline at reload time keeps its
    stale copy. Clearing the cache forces a clean re-download on the next join
    for those cases. Cache roots are `Saved/Packages/<pkg>` and
    `Saved/Packages/_1/<pkg>`.
    """
    import read_logs

    if not package_name and not all_packages:
        print("Error: specify --package <name> (clear one package) or --all (clear the whole cache).")
        return False

    saved_dir = read_logs.resolve_client_saved_dir()
    packages_dir = os.path.join(saved_dir, "Packages")

    if not os.path.isdir(packages_dir):
        print(f"Client package cache not found at: {packages_dir}")
        print("Note: the client must have been run at least once on this machine.")
        return False

    active = find_running_client_pids()
    if active is None or active:
        print("Error: Cannot clear shared caches while clients are active or host inspection is unavailable.")
        return False

    targets = []
    if all_packages:
        targets.append(packages_dir)
    else:
        targets.append(os.path.join(packages_dir, package_name))
        targets.append(os.path.join(packages_dir, "_1", package_name))

    removed = []
    for target in targets:
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
            removed.append(target)

    if not removed:
        print(f"Nothing to clear (no matching client cache found for {package_name or 'all packages'}).")
        return True

    for target in removed:
        print(f"Removed client cache: {target}")
    print("On the next join (after `package reload all`) the client will re-download the package files.")
    return True

RECONNECT_HINT = "run 'client stop' then 'client start' to reconnect tracked clients"


def connection_state(entry, signals, tracked_count=1):
    """Classify local tracked launches without guessing a PID-to-player mapping."""
    state = runtime.read_state()
    if entry.get("local_server") is False:
        return "UNKNOWN (remote server connection not observed)"
    current = state.get("instance_id")
    launched = entry.get("server_instance_id")
    if current and ((launched and launched != current) or
                    (not launched and entry.get("spawn_time", float("inf")) < state.get("start_time", 0))):
        return "DISCONNECTED (server restarted)"
    if not signals.get("server_running", True):
        return "DISCONNECTED (server stopped or inaccessible)"
    connected = signals.get("clients_connected", 0)
    if connected == 0:
        if signals.get("connections_total", 0):
            return "DISCONNECTED (server roster empty)"
        return "CONNECTING"
    if connected == tracked_count == 1:
        return "CONNECTED"
    return f"UNKNOWN (server has {connected} connections for {tracked_count} tracked clients)"


def print_auto_stop_notes(verbose=False):
    events = recent_auto_stops()
    if len(events) > 3 and not verbose:
        print(f"Note: {len(events)} historical auto-stop events; use client status --verbose for all.")
    for event in events if verbose else events[-3:]:
        print(f"Note: {event}")


def middleware_client_runtime():
    """Runtime view of this workspace and client ownership context.

    ``standalone.install()`` overrides the launch-failure commands with its own
    installed runtime; this default keeps direct ``scripts/client.py`` usage and
    non-runner callers working with the same context layout.
    """
    parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if parent not in sys.path:
        sys.path.insert(0, parent)
    from pathlib import Path

    from nanos_middleware import Runtime, RuntimeContext

    root = Path(os.getcwd()).resolve()
    context = client_context()
    state_dir = root / ".logs" / ("standalone" if context == "standalone" else os.path.join("contexts", context))
    return Runtime(RuntimeContext(root, state_dir))


def print_launch_failure(block):
    """Print one recorded launch failure and the recovery it requires."""
    if block is None:
        print("No client launch failure is recorded; new launches are not blocked.")
        return True
    print(json.dumps(block, indent=2))
    reprobe = block.get("log_reprobe") or {}
    if reprobe:
        print("Client log reprobe: " + json.dumps(reprobe))
    print("Recovery: " + str(block.get("recovery", "")))
    print("After recovery, clear the block: " + str(block.get("reset_command", "runner.py client reset-launch-failure")))
    return False


def client_launch_status(middleware_runtime=None):
    """Report and reprobe a terminal client launch failure.

    Returns False while the recorded failure blocks new launches.
    """
    runtime = middleware_runtime or middleware_client_runtime()
    return print_launch_failure(runtime.client_launch_failure(reprobe=True))


def reset_launch_failure(reason="", middleware_runtime=None):
    """Clear a recorded launch failure so the next launch probes fresh evidence."""
    runtime = middleware_runtime or middleware_client_runtime()
    result = runtime.reset_client_launch_failure(reason=reason)
    print(json.dumps(result, indent=2))
    print("Next 'client start' performs a fresh launch probe.")
    return True


@serialized
def client_status(verbose=False):
    processes = client_processes.snapshot()
    pids = None if processes is None else list(processes)
    state = reconcile_attribution(load_clients_state(), processes)
    active_state = [c for c in state if client_processes.matches(c, processes) is True]

    if pids is None:
        print("Status: INACCESSIBLE (Windows host process inspection unavailable); state preserved.")
        return False
    if any(entry.get("attribution") == "unresolved" for entry in state):
        print("Status: CLIENT_PID_UNRESOLVED; inspect the owning Windows host; state preserved.")
        return False
    if any(client_processes.matches(c, processes) is None for c in state):
        print("Status: INACCESSIBLE (client identity unavailable); state preserved. Verify legacy records on the Windows host.")
        return False
    if not active_state:
        print("Status: STOPPED (No running NanosWorld client processes found)")
        print_auto_stop_notes(verbose)
        return False

    print(f"Status: RUNNING ({len(active_state)} tracked client process(es): {[c['pid'] for c in active_state]})")
    if active_state:
        import signals
        connection_signals = signals.collect_signals()
        for c in active_state:
            elapsed = int(time.time() - c.get("spawn_time", time.time()))
            light_str = "light (-nullrhi -log)" if c.get("light") else "full"
            timeout_val = c.get("timeout")
            if timeout_val is not None:
                remaining = max(0, int(timeout_val - elapsed))
                timeout_str = f", timeout: {timeout_val}s, auto-stop in {remaining}s"
            else:
                timeout_str = ""
            extra_str = f", extra_args: '{c['extra_args']}'" if c.get("extra_args") else ""
            connection = connection_state(c, connection_signals, len(active_state))
            print(f"  - PID {c['pid']}: {connection}, {light_str}, connect: {c.get('connect')}, uptime: {elapsed}s{timeout_str}{extra_str}")
    return True

def client_output(
    player=None,
    request_id=None,
    channel=False,
    cursor=None,
    max_bytes=16384,
    as_json=False,
):
    """Read attributed client output from the owning runtime context.

    Attributed client output is retained per owned runtime context, so this
    action needs the owning standalone runtime (installed by `standalone`).
    Machine-global client log files are read with `logs --target client` and are
    never per-client evidence.
    """
    print(
        "Client output requires the owning runtime context; "
        "run this from the owning workspace (or its session route)."
    )
    return False


def _normalize_argv(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    normalized = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--extra-args" and i + 1 < len(argv):
            normalized.append(f"{arg}={argv[i+1]}")
            i += 2
        else:
            normalized.append(arg)
            i += 1
    return normalized

def main(argv=None):
    parser = argparse.ArgumentParser(description="Nanos World Client Management Tool")
    parser.add_argument("--client-context", help="Client ownership context")
    parser.add_argument("--watcher", nargs=3, metavar=("PID", "TIMEOUT", "MARKER"), help=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command", help="Client command")

    start_parser = subparsers.add_parser("start", help="Start client instance(s)")
    start_parser.add_argument("--connect", type=str, default=None, help="Server address to join (default: 127.0.0.1:7777; runner uses its active owned server)")
    start_parser.add_argument("--light", action="store_true", default=True, help="Enable lightweight mode (-nullrhi -log)")
    start_parser.add_argument("--full", action="store_false", dest="light", help="Disable lightweight mode (full graphics)")
    start_parser.add_argument("--count", type=int, default=1, help="Number of clients to spawn (default: 1)")
    start_parser.add_argument("--timeout", type=int, default=None, help="Auto-stop timeout in seconds (default: 1200 light, 600 full)")
    start_parser.add_argument("--exe", type=str, default=None, help="Custom path to NanosWorld.exe")
    start_parser.add_argument("--extra-args", type=str, default="", help="Extra CLI arguments to pass to NanosWorld client(s)")
    start_parser.add_argument("--skip-steam-check", action="store_true", help="Bypass Steam preflight for mock/custom environments")

    stop_parser = subparsers.add_parser("stop", help="Stop client instance(s)")
    stop_parser.add_argument("--pid", type=int, default=None, help="Specific PID to stop (default: all)")

    status_parser = subparsers.add_parser("status", help="Check client status")
    status_parser.add_argument("--verbose", action="store_true", help="Show all historical auto-stop notes")

    subparsers.add_parser("launch-status", help="Report a terminal launch failure that blocks new launches")

    reset_parser = subparsers.add_parser("reset-launch-failure", help="Clear a recorded launch failure after operator recovery")
    reset_parser.add_argument("--reason", type=str, default="", help="What changed (for example: restarted Steam)")

    cache_clear_parser = subparsers.add_parser("cache-clear", help="Clear a package's client-side cache so deletions sync on next join")
    cache_clear_parser.add_argument("--package", type=str, default=None, help="Package name to clear (e.g. collider)")
    cache_clear_parser.add_argument("--all", action="store_true", help="Clear the entire client package cache")

    args = parser.parse_args(_normalize_argv(argv))

    if args.client_context is not None:
        os.environ["NANOS_CLIENT_CONTEXT"] = args.client_context
    try:
        client_context()
    except ValueError as exc:
        parser.error(str(exc))

    if args.watcher:
        try:
            pid = int(args.watcher[0])
            timeout_sec = int(args.watcher[1])
            run_timeout_watcher(pid, timeout_sec, args.watcher[2])
        except Exception:
            pass
        return

    if args.command == "start":
        if not start_client(
            connect=args.connect,
            light=args.light,
            count=args.count,
            client_path=args.exe,
            timeout=args.timeout,
            extra_args=args.extra_args,
            skip_steam_check=args.skip_steam_check,
        ):
            sys.exit(1)
    elif args.command == "stop":
        if not stop_clients(target_pid=args.pid):
            sys.exit(1)
    elif args.command == "status":
        client_status(verbose=args.verbose)
    elif args.command == "launch-status":
        if not client_launch_status():
            sys.exit(1)
    elif args.command == "reset-launch-failure":
        reset_launch_failure(args.reason)
    elif args.command == "cache-clear":
        clear_client_cache(package_name=args.package, all_packages=args.all)
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
