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
    wrapper PID, not the real NanosWorld.exe PID; the real PID is resolved via
    tasklist and used for tracking/stopping.
- Graceful Shutdown Mechanism:
  - On Windows: Uses EnumWindows and AttachConsole Win32 API calls.
  - On WSL/Linux: Invokes taskkill.exe /IM NanosWorld.exe to send WM_CLOSE to top-level client windows.
  - Gives Unreal Engine up to 4 seconds to flush stdout/log buffers to disk and disconnect cleanly.
  - Falls back to force termination (taskkill /F /T /PID) if client process fails to exit cleanly.
- Tracks active spawned client PIDs in .logs/clients.json.
"""

import argparse
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import time

import runtime

DEFAULT_CLIENT_PATH_WIN = r"C:\Program Files (x86)\Steam\steamapps\common\nanos-world\NanosWorld.exe"
PLAYTEST_CLIENT_PATH_WIN = r"C:\Program Files (x86)\Steam\steamapps\common\nanos-world-playtest\NanosWorld.exe"
DEFAULT_CLIENT_PATH_WSL = r"/mnt/c/Program Files (x86)/Steam/steamapps/common/nanos-world/NanosWorld.exe"
PLAYTEST_CLIENT_PATH_WSL = r"/mnt/c/Program Files (x86)/Steam/steamapps/common/nanos-world-playtest/NanosWorld.exe"
CLIENTS_STATE_FILE = os.path.join(".logs", "clients.json")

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

def load_clients_state():
    if os.path.exists(CLIENTS_STATE_FILE):
        try:
            with open(CLIENTS_STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return []

def save_clients_state(clients):
    ensure_logs_dir()
    with open(CLIENTS_STATE_FILE, "w") as f:
        json.dump(clients, f, indent=2)

def find_running_client_pids():
    pids = []
    tasklist_cmd = "tasklist.exe" if sys.platform != "win32" else "tasklist"
    try:
        cmd = [tasklist_cmd, '/FI', 'IMAGENAME eq NanosWorld.exe', '/FO', 'CSV', '/NH']
        res = subprocess.run(cmd, capture_output=True, errors='ignore')
        if res.returncode == 0 and res.stdout:
            for row in csv.reader(io.StringIO(res.stdout.strip())):
                if len(row) > 1 and row[1].isdigit():
                    pids.append(int(row[1]))
    except Exception:
        pass
    return pids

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

def stop_clients(target_pid=None):
    """Gracefully terminates client processes, falling back to force-kill if needed."""
    running_pids = find_running_client_pids()
    tracked_clients = load_clients_state()
    tracked_pids = [c["pid"] for c in tracked_clients if c.get("pid")]

    if target_pid:
        pids_to_stop = [target_pid]
    elif tracked_pids:
        pids_to_stop = [p for p in tracked_pids if p in running_pids]
    else:
        pids_to_stop = running_pids

    if not pids_to_stop:
        print("No running target NanosWorld client processes found.")
        if not target_pid:
            save_clients_state([])
        return True

    print(f"Attempting graceful shutdown for client PIDs: {pids_to_stop}...")
    taskkill_cmd = "taskkill.exe" if sys.platform != "win32" else "taskkill"

    for pid in pids_to_stop:
        if sys.platform == "win32":
            close_pid_gracefully_win32(pid)
        else:
            try:
                subprocess.run([taskkill_cmd, "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass

    start_time = time.time()
    while time.time() - start_time < 4:
        remaining = [p for p in pids_to_stop if p in find_running_client_pids()]
        if not remaining:
            print("All target clients exited gracefully.")
            break
        time.sleep(0.5)

    remaining = [p for p in pids_to_stop if p in find_running_client_pids()]
    if remaining:
        print(f"Forcing taskkill for remaining client PIDs: {remaining}...")
        for pid in remaining:
            try:
                subprocess.run([taskkill_cmd, "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass

    active = [c for c in load_clients_state() if c.get("pid") not in pids_to_stop]
    save_clients_state(active)
    return True

def run_timeout_watcher(pid, timeout_seconds):
    """Background daemon process that monitors a client PID and shuts it down after timeout_seconds."""
    start_time = time.time()
    try:
        while True:
            time.sleep(2.0)
            pids = find_running_client_pids()
            if pid not in pids:
                break
            if time.time() - start_time >= timeout_seconds:
                print(f"\n[Auto-Stop] Client PID {pid} exceeded timeout of {timeout_seconds}s. Shutting down...")
                stop_clients(target_pid=pid)
                break
    finally:
        watcher_log_path = os.path.join(".logs", f"watcher_{pid}.log")
        if os.path.exists(watcher_log_path) and os.path.getsize(watcher_log_path) == 0:
            try:
                os.remove(watcher_log_path)
            except Exception:
                pass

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

def resolve_real_client_pid(prev_pids):
    """Resolves the real NanosWorld.exe Windows PID after spawning from WSL.

    subprocess.Popen of a Windows exe from WSL returns the /init interop
    wrapper PID, which tasklist does not report; the real game PID appears in
    tasklist shortly after launch. Returns None on failure/timeout.
    """
    deadline = time.time() + 10
    while time.time() < deadline:
        current = find_running_client_pids()
        new = [p for p in current if p not in prev_pids]
        if new:
            return new[0]
        time.sleep(0.5)
    return None

def split_windows_args(args_str):
    """Splits a Windows command-line string into a list of arguments according to Windows rules.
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
                             stderr=monitor_log, start_new_session=True)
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
    windows_host = sys.platform == "win32" or exe_path.lower().endswith(".exe")
    if windows_host:
        tasklist = "tasklist" if sys.platform == "win32" else "tasklist.exe"
        cmd = [tasklist, "/FI", "IMAGENAME eq steam.exe", "/FO", "CSV", "/NH"]
    else:
        cmd = ["pgrep", "-x", "steam"]
    try:
        result = subprocess.run(cmd, capture_output=True, errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if windows_host:
        if result.returncode != 0:
            return None
        return any(len(row) > 1 and row[0].casefold() == "steam.exe" and row[1].isdigit()
                   for row in csv.reader(io.StringIO(result.stdout)))
    if result.returncode not in (0, 1):
        return None
    return result.returncode == 0


def start_client(connect="127.0.0.1:7777", light=True, count=1, client_path=None, timeout=600, extra_args="", skip_steam_check=False):
    """Spawns N client instances with specified options and optional extra Unreal Engine arguments."""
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

    known_pids = set(find_running_client_pids())
    # A new launch begins a new attempt; retire dead clients from older attempts.
    clients_state = [entry for entry in load_clients_state() if entry.get("pid") in known_pids]
    spawned = []
    server_state = runtime.read_state()
    # Remote targets are not members of this workspace's server generation.
    host, _, target_port = connect.rpartition(":")
    local_target = host.lower() in ("127.0.0.1", "localhost", "::1", "") and target_port == str(server_state.get("port") or runtime.configured_ports()[0][1])

    for i in range(count):
        parsed_extra = split_windows_args(extra_args) if extra_args else []
        cmd = [exe_path]
        if not any(arg.casefold() == "-playtest" for arg in parsed_extra):
            cmd.append("-playtest")
        cmd.extend(["+connect", resolved_connect])
        if light:
            cmd.extend(['-nullrhi', '-log'])

        if parsed_extra:
            cmd.extend(parsed_extra)

        print(f"Spawning client #{i+1}: {' '.join(cmd)}" + (f" (Timeout: {timeout}s)" if timeout > 0 else ""))
        # Detach stdio: the Windows exe (via WSL interop) inherits and holds the
        # parent's stdout/stderr pipes, which would hang the caller until exit.
        proc = subprocess.Popen(cmd, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        client_pid = resolve_real_client_pid(known_pids)
        if client_pid is None:
            print("Warning: Could not resolve the real NanosWorld.exe PID; tracking the wrapper PID instead.")
            client_pid = proc.pid
        else:
            known_pids.add(client_pid)
        client_info = {
            "pid": client_pid,
            "spawn_time": time.time(),
            "timeout": timeout,
            "connect": resolved_connect,
            "server_instance_id": server_state.get("instance_id") if local_target else None,
            "local_server": local_target,
            "light": light,
            "extra_args": extra_args if isinstance(extra_args, str) else " ".join(extra_args)
        }
        client_info["health_monitor"] = start_health_monitor(client_pid, client_info["spawn_time"])
        if light or any(arg.casefold() == "-log" for arg in parsed_extra):
            print("[client] Disabling console QuickEdit via native monitor; avoid clicking/selecting text until protected. "
                  "If frozen, press Enter/Escape or restart the client.")
        clients_state.append(client_info)
        spawned.append(client_pid)

        if timeout > 0:
            try:
                watcher_log_path = os.path.join(".logs", f"watcher_{client_pid}.log")
                watcher_log_file = open(watcher_log_path, "w", buffering=1, encoding="utf-8")
                subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__), "--watcher", str(client_pid), str(timeout)],
                    stdout=watcher_log_file,
                    stderr=watcher_log_file,
                    start_new_session=True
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

    running = find_running_client_pids()
    if running:
        print("Warning: the following client processes are running and may re-lock or rewrite the cache:")
        for pid in running:
            print(f"  - PID {pid}")
        print("Prefer `runner.py client stop` before clearing the cache.")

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


def client_status(verbose=False):
    pids = find_running_client_pids()
    state = load_clients_state()
    active_state = [c for c in state if c.get("pid") in pids]
    if len(active_state) != len(state):
        save_clients_state(active_state)

    if not pids:
        print("Status: STOPPED (No running NanosWorld client processes found)")
        print_auto_stop_notes(verbose)
        return False

    print(f"Status: RUNNING ({len(pids)} active client process(es): {pids})")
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
    parser.add_argument("--watcher", nargs=2, metavar=("PID", "TIMEOUT"), help=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command", help="Client command")

    start_parser = subparsers.add_parser("start", help="Start client instance(s)")
    start_parser.add_argument("--connect", type=str, default="127.0.0.1:7777", help="Server address to join (default: 127.0.0.1:7777)")
    start_parser.add_argument("--light", action="store_true", default=True, help="Enable lightweight mode (-nullrhi -log)")
    start_parser.add_argument("--full", action="store_false", dest="light", help="Disable lightweight mode (full graphics)")
    start_parser.add_argument("--count", type=int, default=1, help="Number of clients to spawn (default: 1)")
    start_parser.add_argument("--timeout", type=int, default=600, help="Auto-stop timeout in seconds (default: 600)")
    start_parser.add_argument("--exe", type=str, default=None, help="Custom path to NanosWorld.exe")
    start_parser.add_argument("--extra-args", type=str, default="", help="Extra CLI arguments to pass to NanosWorld client(s)")
    start_parser.add_argument("--skip-steam-check", action="store_true", help="Bypass Steam preflight for mock/custom environments")

    stop_parser = subparsers.add_parser("stop", help="Stop client instance(s)")
    stop_parser.add_argument("--pid", type=int, default=None, help="Specific PID to stop (default: all)")

    status_parser = subparsers.add_parser("status", help="Check client status")
    status_parser.add_argument("--verbose", action="store_true", help="Show all historical auto-stop notes")

    cache_clear_parser = subparsers.add_parser("cache-clear", help="Clear a package's client-side cache so deletions sync on next join")
    cache_clear_parser.add_argument("--package", type=str, default=None, help="Package name to clear (e.g. collider)")
    cache_clear_parser.add_argument("--all", action="store_true", help="Clear the entire client package cache")

    args = parser.parse_args(_normalize_argv(argv))

    if args.watcher:
        try:
            pid = int(args.watcher[0])
            timeout_sec = int(args.watcher[1])
            run_timeout_watcher(pid, timeout_sec)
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
        stop_clients(target_pid=args.pid)
    elif args.command == "status":
        client_status(verbose=args.verbose)
    elif args.command == "cache-clear":
        clear_client_cache(package_name=args.package, all_packages=args.all)
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
