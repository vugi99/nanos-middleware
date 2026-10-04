#!/usr/bin/env python3
"""
Server Management Tool for Nanos World Server (Linux / WSL / Windows).

Internal Behaviors & Architecture:
- Controls NanosWorldServer.sh (Linux/WSL) or NanosWorldServer.exe (Windows).
- Single-Instance Enforcement: Scans running processes before starting a new instance.
- Auto-Stop Timeout Watcher: Shut down server after timeout.
- Command Execution IPC: Hosts local socket listener daemon (127.0.0.1:28888) to send
  console commands to NanosWorldServer stdin dynamically.
- State Persistence: Tracks server PID, start time, timeout in .logs/server_state.json.
"""

import argparse
import csv
import io
import json
import os
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time

SERVER_SCRIPT_LINUX = "NanosWorldServer.sh"
SERVER_BIN_LINUX = "NanosWorldServer"
SERVER_EXE_WIN = "NanosWorldServer.exe"

PID_FILE = os.path.join(".logs", "server.pid")
STATE_FILE = os.path.join(".logs", "server_state.json")
TOKEN_FILE = os.path.join(".logs", ".server_token")
CMD_PORT = 28888

def is_wsl():
    if sys.platform == "win32":
        return False
    if "WSL_DISTRO_NAME" in os.environ:
        return True
    try:
        if os.path.exists("/proc/version"):
            with open("/proc/version", "r", encoding="utf-8", errors="ignore") as f:
                content = f.read().lower()
                if "microsoft" in content or "wsl" in content:
                    return True
    except Exception:
        pass
    return False

def to_wsl_path(path):
    if not path:
        return path
    if sys.platform != "win32" and len(path) >= 2 and path[1] == ":":
        try:
            res = subprocess.run(["wslpath", "-u", path], capture_output=True, errors="ignore")
            out = res.stdout.decode("utf-8", errors="ignore").strip()
            if res.returncode == 0 and out:
                return out
        except Exception:
            pass
        drive = path[0].lower()
        rest = path[2:].replace("\\", "/")
        candidate = f"/mnt/{drive}{rest}"
        if os.path.exists(candidate):
            return candidate
        # Check /proc/mounts for custom WSL drive mount paths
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

def ensure_logs_dir():
    os.makedirs(".logs", exist_ok=True)

def _server_root_candidates():
    """Yields candidate server-root directories, best-first.

    The middleware normally runs from the Nanos World Server root, but it must
    also work when invoked from elsewhere (e.g. from the middleware repo
    itself). Candidates are: the current working directory, every ancestor of
    the cwd, and the parent of the middleware repo (the workspace root when the
    middleware is checked out at <root>/nanos-middleware).
    """
    seen = set()
    cwd = os.getcwd()
    if cwd not in seen:
        seen.add(cwd)
        yield cwd
    d = cwd
    while True:
        parent = os.path.dirname(d)
        if parent == d:
            break
        if parent not in seen:
            seen.add(parent)
            yield parent
        d = parent
    mw_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if mw_root not in seen:
        yield mw_root

def find_server_binary():
    """Locates the server executable/script by walking candidate server roots."""
    for root in _server_root_candidates():
        for name in (SERVER_SCRIPT_LINUX, SERVER_BIN_LINUX, SERVER_EXE_WIN):
            candidate = os.path.join(root, name)
            if os.path.exists(candidate):
                return os.path.abspath(candidate)
    return None

SERVER_NAME_TOKENS = (SERVER_BIN_LINUX, SERVER_SCRIPT_LINUX)

def is_server_cmdline(cmd):
    """True when a process cmdline contains a token whose basename exactly
    matches a known server binary/script name.

    Token-boundary matching prevents false positives from similarly named
    binaries (e.g. NanosWorldServerTracy must never be detected as the server).
    """
    if ".py" in cmd:
        return False
    for token in cmd.split():
        base = os.path.basename(token.rstrip("'\""))
        if base in SERVER_NAME_TOKENS:
            return True
    return False

def find_running_server_pids():
    pids = []
    if sys.platform != "win32" and os.path.exists("/proc"):
        my_pid = os.getpid()
        my_ppid = os.getppid()
        for pid_str in os.listdir("/proc"):
            if not pid_str.isdigit():
                continue
            pid = int(pid_str)
            if pid == my_pid or pid == my_ppid:
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
                    if is_server_cmdline(cmd):
                        pids.append(pid)
            except Exception:
                pass

    tasklist_cmd = "tasklist.exe" if sys.platform != "win32" else "tasklist"
    try:
        cmd = [tasklist_cmd, "/FI", f"IMAGENAME eq {SERVER_EXE_WIN}", "/FO", "CSV", "/NH"]
        res = subprocess.run(cmd, capture_output=True, errors="ignore")
        if res.returncode == 0 and res.stdout:
            for row in csv.reader(io.StringIO(res.stdout.strip())):
                if len(row) > 1 and row[1].isdigit():
                    win_pid = int(row[1])
                    if win_pid not in pids:
                        pids.append(win_pid)
    except Exception:
        pass
    return pids

def get_session_token():
    """Reads or generates IPC authentication session token."""
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8") as f:
                token = f.read().strip()
                if token:
                    return token
        except Exception:
            pass
    return None

def save_session_token(token):
    ensure_logs_dir()
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(token)

def stop_server():
    """Stops tracked running instances of NanosWorldServer cleanly."""
    pids = []
    if os.path.exists(PID_FILE):
        try:
            with open(PID_FILE, "r") as f:
                pids.append(int(f.read().strip()))
        except Exception:
            pass
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                st = json.load(f)
                if st.get("pid") and st["pid"] not in pids:
                    pids.append(st["pid"])
        except Exception:
            pass

    # If no tracked PIDs found, fall back to checking active processes
    if not pids:
        pids = find_running_server_pids()

    if not pids and not os.path.exists(PID_FILE):
        print("No running server instance found.")
        return True

    print(f"Stopping NanosWorldServer (PIDs: {pids})...")
    taskkill_cmd = "taskkill.exe" if sys.platform != "win32" else "taskkill"

    for pid in pids:
        if sys.platform != "win32":
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
        else:
            try:
                subprocess.run([taskkill_cmd, "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass

    start_time = time.time()
    while time.time() - start_time < 4:
        remaining = [p for p in pids if p in find_running_server_pids()]
        if not remaining:
            break
        time.sleep(0.5)

    remaining = [p for p in pids if p in find_running_server_pids()]
    if remaining:
        print(f"Forcing termination for remaining server PIDs: {remaining}...")
        for pid in remaining:
            if sys.platform != "win32":
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            else:
                try:
                    subprocess.run([taskkill_cmd, "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception:
                    pass

    for fpath in [PID_FILE, STATE_FILE, TOKEN_FILE]:
        if os.path.exists(fpath):
            try:
                os.remove(fpath)
            except Exception:
                pass

    print("Server stopped successfully.")
    return True

def start_timeout_watcher(pid, timeout_seconds):
    """Background watcher that terminates the server process after timeout_seconds."""
    time.sleep(timeout_seconds)
    pids = find_running_server_pids()
    if pid in pids:
        print(f"\n[Auto-Stop] Server PID {pid} exceeded timeout of {timeout_seconds}s. Shutting down...")
        stop_server()

def run_command_daemon(server_pid):
    """Daemon process that listens on 127.0.0.1:28888 with token auth and forwards commands to stdin."""
    log_file_path = os.path.join(".logs", "server_stdout.log")
    token = get_session_token()

    # The previous session's daemon may still hold the IPC port for up to ~2s
    # (until its accept-timeout notices the old server PID is gone), so retry
    # the bind instead of dying silently on EADDRINUSE.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    bind_deadline = time.time() + 10.0
    while True:
        try:
            sock.bind(("127.0.0.1", CMD_PORT))
            sock.listen(5)
            sock.settimeout(2.0)
            break
        except OSError as e:
            if time.time() >= bind_deadline:
                _log_daemon_error(f"Failed to bind IPC port {CMD_PORT} after retries: {e}")
                sys.exit(1)
            time.sleep(0.2)

    while True:
        # Check if target server PID is still alive
        pids = find_running_server_pids()
        if int(server_pid) not in pids:
            break

        try:
            conn, _ = sock.accept()
        except socket.timeout:
            continue
        except Exception:
            break

        try:
            # Read the full request: the client closes its write side (SHUT_WR)
            # after sending, so EOF marks the end of the payload. A short
            # receive timeout guards against clients that do not shut down.
            conn.settimeout(0.5)
            chunks = []
            while True:
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            raw_data = b"".join(chunks).decode("utf-8", errors="ignore").strip()
            if raw_data:
                parts = raw_data.split("\n", 1)
                auth_token = parts[0].strip()
                cmd_data = parts[1].strip() if len(parts) > 1 else ""

                if not token or auth_token != token:
                    conn.sendall(b"Error: IPC Authentication failed (Invalid token).\n")
                    conn.close()
                    continue

                if cmd_data:
                    cmd_data = format_console_command(cmd_data)
                    # Record log size before writing command
                    start_offset = 0
                    if os.path.exists(log_file_path):
                        start_offset = os.path.getsize(log_file_path)

                    # Write command to server's stdin (sys.stdout in this daemon)
                    sys.stdout.write(cmd_data + "\n")
                    sys.stdout.flush()

                    # Poll the log until output settles (no growth for 0.6s)
                    # instead of a fixed sleep, so slow/large outputs are not
                    # truncated.
                    wait_deadline = time.time() + 15.0
                    quiet_checks = 0
                    last_size = start_offset
                    while time.time() < wait_deadline:
                        time.sleep(0.2)
                        cur_size = last_size
                        if os.path.exists(log_file_path):
                            cur_size = os.path.getsize(log_file_path)
                        if cur_size > last_size:
                            last_size = cur_size
                            quiet_checks = 0
                        else:
                            quiet_checks += 1
                            if quiet_checks >= 3:
                                break

                    output = ""
                    if os.path.exists(log_file_path) and last_size > start_offset:
                        with open(log_file_path, "r", encoding="utf-8", errors="ignore") as lf:
                            lf.seek(start_offset)
                            output = lf.read()

                    if not output:
                        output = f"[Command sent: {cmd_data}]"

                    conn.sendall(output.encode("utf-8", errors="ignore"))
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    try:
        sock.close()
    except Exception:
        pass

def _log_daemon_error(message):
    """Records daemon failures to .logs/ipc_daemon.log.

    The daemon's stdout is the server's stdin, so print() must never be used
    for daemon-side errors (it would inject a bogus console command).
    """
    try:
        ensure_logs_dir()
        with open(os.path.join(".logs", "ipc_daemon.log"), "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    except Exception:
        pass

KNOWN_CONSOLE_COMMANDS = (
    "chat ", "clear", "distance_optimization ", "kick ", "log_level ", "map ",
    "max_file_transfer_rate ", "max_send_rate ", "max_sync_rate ", "max_tick_rate ",
    "package hotreload ", "package load ", "package reload", "package unload ", "package run ",
    "password ", "players", "profiling ", "restart", "stop",
    "lua_run", "client_lua_run", "dump_special ", "dump_table ",
    "list_entities", "list_players", "server_stats", "collider ", "clogs ",
    "camera_lookat ", "camera_set ", "middleware_webui ",
)

def collapse_lua_snippet(code: str) -> str:
    """Collapses a multiline Lua snippet into a single line suitable for
    transmission over line-oriented console interfaces (e.g. NanosWorldServer console).
    """
    if not code:
        return ""

    i = 0
    n = len(code)
    tokens = []  # list of (is_str, text)

    while i < n:
        # Check comments
        if code.startswith("--", i):
            long_comment_match = re.match(r"^--\[(=*)\[", code[i:])
            if long_comment_match:
                eqs = long_comment_match.group(1)
                closer = f"]{eqs}]"
                close_pos = code.find(closer, i + len(long_comment_match.group(0)))
                if close_pos != -1:
                    i = close_pos + len(closer)
                    tokens.append((False, " "))
                else:
                    break
            else:
                newline_pos = code.find("\n", i)
                if newline_pos != -1:
                    i = newline_pos + 1
                    tokens.append((False, "\n"))
                else:
                    break
            continue

        # Check quoted strings
        if code[i] in ('"', "'"):
            quote = code[i]
            s_buf = [quote]
            i += 1
            while i < n:
                ch = code[i]
                if ch == "\\":
                    s_buf.append(ch)
                    i += 1
                    if i < n:
                        s_buf.append(code[i])
                        i += 1
                    continue
                elif ch == quote:
                    s_buf.append(quote)
                    i += 1
                    break
                elif ch == "\r":
                    if i + 1 < n and code[i+1] == "\n":
                        i += 1
                    s_buf.append("\\n")
                    i += 1
                elif ch == "\n":
                    s_buf.append("\\n")
                    i += 1
                else:
                    s_buf.append(ch)
                    i += 1
            tokens.append((True, "".join(s_buf)))
            continue

        # Check long bracket strings
        bracket_match = re.match(r"^\[(=*)\[", code[i:])
        if bracket_match:
            eqs = bracket_match.group(1)
            closer = f"]{eqs}]"
            start_content = i + len(bracket_match.group(0))
            close_pos = code.find(closer, start_content)
            if close_pos != -1:
                content = code[start_content:close_pos]
                if content.startswith("\r\n"):
                    content = content[2:]
                elif content.startswith("\n") or content.startswith("\r"):
                    content = content[1:]
                content = content.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")
                content = content.replace('"', '\\"')
                tokens.append((True, f'"{content}"'))
                i = close_pos + len(closer)
                continue

        # Newlines outside strings/comments
        if code[i] in ("\r", "\n"):
            tokens.append((False, "\n"))
            i += 1
            continue

        # Regular character
        tokens.append((False, code[i]))
        i += 1

    # Merge consecutive non-string tokens and collapse spaces
    merged = []
    for is_str, text in tokens:
        if merged and not is_str and not merged[-1][0]:
            merged[-1] = (False, merged[-1][1] + text)
        else:
            merged.append((is_str, text))

    cleaned = []
    for is_str, text in merged:
        if is_str:
            cleaned.append(text)
        else:
            cleaned.append(re.sub(r"[ \t]+", " ", text))

    raw = "".join(cleaned)
    lines = raw.split("\n")
    cleaned_lines = [s for s in (line.strip() for line in lines) if s]

    # Reconstruct single-line Lua, inserting ; before '(' or '[' if needed
    result = []
    for j, line in enumerate(cleaned_lines):
        if j > 0:
            if line.startswith("(") or line.startswith("["):
                result.append(";")
            result.append(" ")
        result.append(line)

    return "".join(result).strip()

def is_console_command_start(line: str) -> bool:
    stripped = line.strip().lower()
    for prefix in KNOWN_CONSOLE_COMMANDS:
        if stripped == prefix.strip() or stripped.startswith(prefix):
            return True
    return False

def format_console_command(cmd_str: str) -> str:
    """Normalizes console command string(s) for the Nanos World server console.
    
    Collapses multiline Lua snippets in 'lua_run', 'client_lua_run', and 'package run'
    into single-line Lua chunks so line-oriented server consoles do not split code blocks.
    """
    if not cmd_str:
        return ""
    if "\n" not in cmd_str and "\r" not in cmd_str:
        return cmd_str.strip()

    normalized = cmd_str.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    commands = []
    i = 0
    n = len(lines)

    lua_header_re = re.compile(
        r"^\s*(lua_run|client_lua_run(?:\s+\d+)?|package\s+run\s+[a-zA-Z0-9_\-]+)\b\s*(.*)$",
        re.IGNORECASE
    )

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        match = lua_header_re.match(line)
        if match:
            prefix = match.group(1).strip()
            first_line_code = match.group(2)
            lua_lines = [first_line_code] if first_line_code else []
            i += 1
            while i < n:
                next_line = lines[i]
                next_stripped = next_line.strip()
                if next_stripped and is_console_command_start(next_line):
                    break
                lua_lines.append(next_line)
                i += 1
            collapsed = collapse_lua_snippet("\n".join(lua_lines))
            if collapsed:
                commands.append(f"{prefix} {collapsed}")
            else:
                commands.append(prefix)
        else:
            commands.append(stripped)
            i += 1

    return "\n".join(commands)

def execute_command(command_str, wait_for=None, wait_timeout=120, ipc_timeout=5.0):
    """Sends a console command to the running server via authenticated IPC socket.

    When `wait_for` is set, after the command's output is captured the middleware
    additionally polls the server log until a line matches `wait_for`
    (case-insensitive substring) or `wait_timeout` seconds elapse. Returns True
    only if the pattern matched (or `wait_for` is None).
    """
    command_str = format_console_command(command_str)
    pids = find_running_server_pids()
    if not pids:
        print("Error: Cannot execute command. Server is not running.")
        return False

    token = get_session_token()
    if not token:
        print("Error: Server IPC token not found. Please restart the server.")
        return False

    sock = None
    try:
        import read_logs

        # Anchor --wait-for to lines logged AFTER this command is issued.
        # Without this, a pattern that already exists in the log (e.g. a
        # previous run's "Summary:" line) would end the wait immediately and
        # make the caller misjudge whether the command actually completed.
        wait_log_path = None
        wait_start_offset = 0
        if wait_for:
            wait_log_path, _ = read_logs.get_server_log_path()
            if wait_log_path and os.path.exists(wait_log_path):
                wait_start_offset = os.path.getsize(wait_log_path)

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ipc_deadline = time.monotonic() + ipc_timeout
        sock.settimeout(ipc_timeout)
        sock.connect(("127.0.0.1", CMD_PORT))
        
        payload = f"{token}\n{command_str}"
        sock.sendall(payload.encode("utf-8", errors="ignore"))
        # Signal end of request; the daemon replies and closes the connection.
        sock.shutdown(socket.SHUT_WR)

        # Receive until EOF so large command outputs are not truncated.
        response = b""
        while True:
            remaining = ipc_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Server command IPC timed out")
            sock.settimeout(remaining)
            chunk = sock.recv(65536)
            if not chunk:
                break
            response += chunk

        print(f"=== Command Output ('{command_str}') ===")
        print(response.decode("utf-8", errors="ignore").strip())

        if wait_for:
            if not wait_log_path:
                wait_log_path, _ = read_logs.get_server_log_path()
            matched, line = read_logs.wait_for_pattern(
                wait_for, wait_timeout, log_path=wait_log_path, start_offset=wait_start_offset
            )
            if matched:
                print(f"[wait-for] Matched log line: {line}")
                return True
            print(f"[wait-for] Timed out after {wait_timeout}s waiting for pattern: {wait_for}")
            return False
        return True
    except Exception as e:
        print(f"Error executing command via IPC: {e}")
        return False
    finally:
        if sock is not None:
            sock.close()

def start_server(timeout=300, offline=False, exe_path=None, port=None, custom_settings=None, extra_args=""):
    """Enforces single instance, starts NanosWorldServer with IPC stdin daemon and optional port/settings/extra arguments."""
    ensure_logs_dir()
    stop_server()

    server_path = None
    if exe_path:
        server_path = to_wsl_path(exe_path)
    else:
        server_path = find_server_binary()

    if not server_path or not os.path.exists(server_path):
        print("Error: Server executable not found.")
        print("Hints:")
        print("  - Run the middleware from the Nanos World Server root directory (where NanosWorldServer.sh / NanosWorldServer.exe lives).")
        print("  - Or pass --exe <path> to point at the server executable/script explicitly.")
        return False

    if sys.platform != "win32" and not server_path.endswith(".exe"):
        try:
            st = os.stat(server_path)
            os.chmod(server_path, st.st_mode | 0o755)
            bin_path = os.path.join(os.path.dirname(server_path), SERVER_BIN_LINUX)
            if os.path.exists(bin_path):
                st_bin = os.stat(bin_path)
                os.chmod(bin_path, st_bin.st_mode | 0o755)
        except Exception:
            pass

    if sys.platform != "win32" and server_path.endswith(".exe"):
        args = ["cmd.exe", "/c", server_path]
    else:
        args = [server_path]

    if offline:
        args.append("--offline")

    if port is not None:
        args.extend(["--port", str(port)])

    if custom_settings is not None:
        args.extend(["--custom_settings", str(custom_settings)])

    if extra_args:
        parsed_extra = shlex.split(extra_args) if isinstance(extra_args, str) else list(extra_args)
        args.extend(parsed_extra)

    print(f"Starting server: {' '.join(args)} (Timeout: {timeout}s)...")
    
    token = secrets.token_hex(16)
    save_session_token(token)

    log_file_path = os.path.join(".logs", "server_stdout.log")
    if os.path.exists(log_file_path) and os.path.getsize(log_file_path) > 10 * 1024 * 1024:
        try:
            rotated_path = os.path.join(".logs", f"server_stdout_{int(time.time())}.log")
            os.rename(log_file_path, rotated_path)
        except Exception:
            pass

    log_file = open(log_file_path, "w", buffering=1, encoding="utf-8")

    # Spawn server process with piped stdin
    proc = subprocess.Popen(args, cwd=".", stdin=subprocess.PIPE, stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True)
    server_pid = proc.pid

    # Spawn IPC daemon to write to proc.stdin
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--daemon", str(server_pid)],
            stdout=proc.stdin,
            stderr=subprocess.DEVNULL,
            start_new_session=True
        )
    except Exception as e:
        print(f"Warning: Failed to launch command daemon: {e}")
    
    with open(PID_FILE, "w") as f:
        f.write(str(server_pid))
        
    state = {
        "pid": server_pid,
        "start_time": time.time(),
        "timeout": timeout,
        "offline": offline,
        "port": port,
        "custom_settings": custom_settings,
        "extra_args": extra_args if isinstance(extra_args, str) else " ".join(extra_args),
        "cmd": args,
        "token": token
    }
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

    print(f"Server started successfully with PID {server_pid}.")

    if timeout > 0:
        watcher = threading.Thread(target=start_timeout_watcher, args=(server_pid, timeout), daemon=True)
        watcher.start()

    return True

def server_status():
    pids = find_running_server_pids()
    if not pids:
        for fpath in [PID_FILE, STATE_FILE, TOKEN_FILE]:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass
        print("Status: STOPPED (No running NanosWorldServer processes found)")
        return False

    state = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)
        except Exception:
            pass

    uptime = ""
    if "start_time" in state:
        elapsed = int(time.time() - state["start_time"])
        uptime = f", Uptime: {elapsed}s"

    timeout_info = ""
    if "timeout" in state:
        timeout_val = state["timeout"]
        timeout_info = f", Timeout: {timeout_val}s"
        if timeout_val > 0 and "start_time" in state:
            remaining = max(0, int(timeout_val - (time.time() - state["start_time"])))
            timeout_info += f", Auto-Stop in: {remaining}s"

    offline_info = ""
    if state.get("offline"):
        offline_info = ", Offline Mode: ON"

    port_info = ""
    if state.get("port") is not None:
        port_info = f", Port: {state['port']}"

    settings_info = ""
    if state.get("custom_settings") is not None:
        settings_info = f", Custom Settings: '{state['custom_settings']}'"

    extra_info = ""
    if state.get("extra_args"):
        extra_info = f", Extra Args: '{state['extra_args']}'"

    print(f"Status: RUNNING (PIDs: {pids}{uptime}{timeout_info}{offline_info}{port_info}{settings_info}{extra_info})")
    return True

def _normalize_argv(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    normalized = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--extra-args", "--custom-settings", "--custom_settings") and i + 1 < len(argv):
            normalized.append(f"{arg}={argv[i+1]}")
            i += 2
        else:
            normalized.append(arg)
            i += 1
    return normalized

def main(argv=None):
    parser = argparse.ArgumentParser(description="Nanos World Server Management Tool")
    parser.add_argument("--daemon", type=str, default=None, help=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command", help="Server command")

    start_parser = subparsers.add_parser("start", help="Start the server")
    start_parser.add_argument("--timeout", type=int, default=300, help="Auto-stop timeout in seconds (default: 300)")
    start_parser.add_argument("--offline", action="store_true", help="Enable offline mode (--offline)")
    start_parser.add_argument("--exe", type=str, default=None, help="Custom path to server executable or script")
    start_parser.add_argument("--port", "-p", type=int, default=None, help="Server UDP port override (e.g. 7020)")
    start_parser.add_argument("--custom-settings", "--custom_settings", dest="custom_settings", type=str, default=None, help="Custom settings TOML string")
    start_parser.add_argument("--extra-args", type=str, default="", help="Extra CLI arguments to pass to NanosWorldServer")

    exec_parser = subparsers.add_parser("exec", help="Execute server console command")
    exec_parser.add_argument("cmd", nargs="+", help="Command string to execute")

    subparsers.add_parser("stop", help="Stop the server")
    subparsers.add_parser("status", help="Check server status")

    args = parser.parse_args(_normalize_argv(argv))

    if args.daemon:
        run_command_daemon(args.daemon)
        return

    if args.command == "start":
        start_server(
            timeout=args.timeout,
            offline=args.offline,
            exe_path=args.exe,
            port=args.port,
            custom_settings=args.custom_settings,
            extra_args=args.extra_args,
        )
    elif args.command == "exec":
        execute_command(" ".join(args.cmd))
    elif args.command == "stop":
        stop_server()
    elif args.command == "status":
        server_status()
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
