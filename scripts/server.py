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
import time
import uuid
from pathlib import Path

import runtime

SIGKILL = getattr(signal, "SIGKILL", 9)
if not hasattr(signal, "SIGKILL"):
    signal.SIGKILL = SIGKILL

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
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if not tokens:
        return False
    executable = os.path.basename(tokens[0])
    if executable in SERVER_NAME_TOKENS:
        return True
    return (executable in ("bash", "sh", "dash") and len(tokens) > 1
            and os.path.basename(tokens[1]) == SERVER_SCRIPT_LINUX)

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
        res = subprocess.run(cmd, capture_output=True, errors="ignore", **runtime.hidden_process_options())
        if res.returncode == 0 and res.stdout:
            for row in csv.reader(io.StringIO(res.stdout.strip())):
                if len(row) > 1 and row[1].isdigit():
                    win_pid = int(row[1])
                    if win_pid not in pids:
                        pids.append(win_pid)
    except Exception:
        pass
    return pids

def owned_running_pids():
    state = runtime.read_state()
    pid = state.get("pid")
    if pid not in find_running_server_pids():
        return []
    owner = state.get("owner", {})
    current = runtime.owner_context()
    if any(owner.get(key) and owner[key] != current.get(key) for key in ("pid_namespace", "boot_id")):
        return []
    if state.get("process_identity") and runtime.identity(pid) != state["process_identity"]:
        return []
    return [pid]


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
    descriptor = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as f:
        f.write(token)
    os.chmod(TOKEN_FILE, 0o600)

def stop_stale_session():
    """Recover an idle retained Linux session identified by server ownership."""
    state = runtime.read_state()
    if not state:
        print("No stale tracked session found.")
        return True
    owner = state.get('owner', {})
    current = runtime.owner_context()
    if (not state.get('instance_id') or not state.get('process_identity')
            or not owner.get('pid_namespace') or not owner.get('boot_id')
            or owner['boot_id'] != current.get('boot_id')
            or owner.get('workspace') != str(Path.cwd())):
        print("Error: Cannot verify stale session ownership on this host; state preserved.")
        return False
    if runtime.port_conflicts(state.get('port')):
        print("Error: Server ports are occupied; stop the server before recovering its session.")
        return False
    namespace_pids = []
    sessions = []
    runner_path = Path(__file__).with_name('runner.py').resolve()
    for process in Path('/proc').glob('[0-9]*'):
        try:
            if os.readlink(process / 'ns/pid') != owner['pid_namespace']:
                continue
            pid = int(process.name)
            namespace_pids.append(pid)
            args = (process / 'cmdline').read_bytes().decode().strip('\0').split('\0')
            cwd = Path(os.readlink(process / 'cwd'))
            if is_server_cmdline(shlex.join(args)):
                print("Error: Server is still running in the owning namespace; state preserved.")
                return False
            if len(args) < 3 or cwd != Path.cwd() or (cwd / args[1]).resolve() != runner_path:
                continue
            command = args[2:]
            while len(command) >= 2 and command[0] in ('--workspace', '--client-context'):
                command = command[2:]
            if command and command[0] == 'session' and pid != os.getpid():
                sessions.append((pid, runtime.identity(pid)))
        except (OSError, UnicodeError, ValueError):
            continue
    if not namespace_pids:
        print("Error: Owning namespace is not visible; run --stale-session from the host. State preserved.")
        return False
    if len(sessions) != 1 or not sessions[0][1]:
        print("Error: Cannot uniquely verify the retained session; state preserved.")
        return False
    pid, identity = sessions[0]
    try:
        if int(identity) > int(state['process_identity']):
            print("Error: Retained session is newer than the recorded server; state preserved.")
            return False
    except ValueError:
        print("Error: Invalid recorded process identity; state preserved.")
        return False
    # Session commands execute in direct child workers. Do not interrupt one.
    for child in namespace_pids:
        try:
            fields = Path(f'/proc/{child}/stat').read_text().rsplit(')', 1)[1].split()
            if int(fields[1]) == pid and fields[0] != 'Z':
                print("Error: Session has an active worker; state preserved.")
                return False
        except (OSError, ValueError, IndexError):
            continue
    if runtime.read_state().get('instance_id') != state.get('instance_id') or runtime.identity(pid) != identity:
        print("Error: Session or server generation changed; state preserved.")
        return False
    try:
        os.kill(pid, SIGKILL)
    except OSError as exc:
        print(f"Error killing stale session PID {pid}: {exc}")
        return False
    deadline = time.monotonic() + 4
    while runtime.identity(pid) == identity:
        try:
            if Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] == 'Z':
                break
        except OSError:
            break
        if time.monotonic() >= deadline:
            print("Error: Session did not exit; state preserved.")
            return False
        time.sleep(0.1)
    if runtime.read_state().get('instance_id') != state.get('instance_id'):
        print("Error: Server generation changed during cleanup; state preserved.")
        return False
    for path in (PID_FILE, STATE_FILE, TOKEN_FILE):
        Path(path).unlink(missing_ok=True)
    print(f"Killed stale middleware session PID {pid}; removed stale server tracking.")
    return True


def stop_server(force=False, target_pid=None, kill=False, stale_session=False):
    """Stop an owned instance or an explicitly selected, verified server."""
    if stale_session:
        if not force or target_pid is not None:
            print("Error: --stale-session requires --force and cannot be combined with --pid.")
            return False
        return stop_stale_session()
    state = runtime.read_state()
    tracked_pid = state.get("pid")
    if not tracked_pid:
        try:
            with open(PID_FILE) as stream:
                tracked_pid = int(stream.read().strip())
        except (OSError, ValueError):
            pass
    visible = find_running_server_pids()
    owner = state.get("owner", {})
    current = runtime.owner_context()
    if tracked_pid in visible and any(owner.get(key) and owner[key] != current.get(key) for key in ("pid_namespace", "boot_id")) and not (force and target_pid is not None):
        print("Error: Tracked instance belongs to another host/PID namespace; state preserved. Use the owning host or explicitly verify a recovery PID.")
        return False
    if target_pid is not None and (target_pid <= 0 or target_pid not in visible):
        print(f"Error: PID {target_pid} is not a visible, verified NanosWorldServer; refusing to signal it.")
        return False
    if target_pid is not None and target_pid != tracked_pid and not force:
        print("Error: Untracked PID requires server stop --force --pid PID.")
        return False
    if tracked_pid in visible and state.get("process_identity") and runtime.identity(tracked_pid) != state["process_identity"] and not (force and target_pid == tracked_pid):
        print("Error: Tracked PID was reused; refusing to signal it. Inspect server status and use an explicit verified PID.")
        return False
    conflicts = None
    if target_pid is not None:
        pids = [target_pid]
    elif tracked_pid in visible:
        pids = [tracked_pid]
    elif force:
        conflicts = runtime.port_conflicts(state.get("port"))
        owners = {pid for item in conflicts for pid in item["pids"]}
        pids = sorted(owners.intersection(visible))
    else:
        pids = []
    if not pids:
        conflicts = runtime.port_conflicts(state.get("port")) if conflicts is None else conflicts
        if conflicts or state or visible:
            print(runtime.unavailable_message(conflicts))
            if visible:
                print(f"Visible untracked server PIDs: {visible}; use server stop --force --pid PID after checking ownership.")
            return False
        print("No running server instance found.")
        return True
    print(f"Stopping NanosWorldServer (PIDs: {pids})...")
    taskkill_cmd = "taskkill.exe" if sys.platform != "win32" else "taskkill"
    for pid in ([] if kill else pids):
        try:
            if sys.platform != "win32":
                os.kill(pid, signal.SIGTERM)
            else:
                subprocess.run([taskkill_cmd, "/PID", str(pid)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **runtime.hidden_process_options())
        except subprocess.CalledProcessError as exc:
            if sys.platform != "win32":
                print(f"Error stopping PID {pid}: {exc}")
                return False
            # Detached console servers cannot always accept taskkill's
            # graceful window-close request. Continue to verified escalation.
            print(f"Graceful shutdown unavailable for PID {pid}; checking for forced cleanup.")
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Error stopping PID {pid}: {exc}")
            return False
    deadline = time.monotonic() + (0 if kill else 4)
    while True:
        remaining = [pid for pid in pids if pid in find_running_server_pids()]
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    if remaining:
        print(f"Forcing termination for remaining server PIDs: {remaining}...")
        for pid in remaining:
            try:
                if sys.platform != "win32":
                    os.kill(pid, SIGKILL)
                else:
                    subprocess.run([taskkill_cmd, "/F", "/T", "/PID", str(pid)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **runtime.hidden_process_options())
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"Error terminating PID {pid}: {exc}")
                return False
        deadline = time.monotonic() + 4
        while True:
            remaining = [pid for pid in pids if pid in find_running_server_pids()]
            if not remaining or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if remaining:
            print(f"Error: Server PIDs still running after forced termination: {remaining}; state preserved.")
            return False
    if tracked_pid in pids:
        for path in (PID_FILE, STATE_FILE, TOKEN_FILE):
            Path(path).unlink(missing_ok=True)
    print("Server stopped successfully.")
    return True

def start_timeout_watcher(pid, timeout_seconds, instance_id=None):
    """A detached watcher may stop only the generation it was started for."""
    state = runtime.read_state()
    remaining = max(0, state.get("start_time", time.time()) + timeout_seconds - time.time())
    time.sleep(remaining)
    state = runtime.read_state()
    if instance_id and state.get("instance_id") != instance_id:
        return
    if state.get("pid") == pid and pid in find_running_server_pids():
        print(f"[Auto-Stop] Server PID {pid} exceeded timeout of {timeout_seconds}s.")
        stop_server(target_pid=pid)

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

    replies = {}  # v2 request IDs make one lost-response retry safe.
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

                request_id = None
                if cmd_data.startswith("__NAT_REQUEST__"):
                    envelope = json.loads(cmd_data[len("__NAT_REQUEST__"):])
                    request_id, cmd_data = envelope["id"], envelope["command"]
                    if not isinstance(request_id, str) or not isinstance(cmd_data, str):
                        raise ValueError("Invalid IPC request envelope")
                    if request_id in replies:
                        conn.sendall(replies[request_id])
                        continue
                    replies[request_id] = b"Error: IPC request delivery/completion unknown; reserved ID will not be replayed."
                    if len(replies) > 128:
                        del replies[next(iter(replies))]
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
                    # with a two-second ceiling so continuous log activity
                    # cannot occupy the IPC queue beyond the client deadline.
                    # Longer jobs use --wait-for/--wait-for-file for completion.
                    wait_deadline = time.time() + 2.0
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

                    encoded = output.encode("utf-8", errors="ignore")
                    if request_id is not None:
                        replies[request_id] = encoded[:262144] + (b"\n[Cached output truncated; inspect server log.]" if len(encoded) > 262144 else b"")
                    conn.sendall(encoded)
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

# Only execution headers need recognition; console commands are registered dynamically.
LUA_COMMAND_HEADER = re.compile(
    r"\A[ \t]*(lua_run|client_lua_run(?:[ \t]+\d+)?|package[ \t]+run[ \t]+[^\s]+)"
    r"(?=[ \t\r\n]|\Z)[ \t]*(?:\r\n|\r|\n)?"
)


def format_console_command(command: str) -> str:
    """Encode a multiline Lua request as one console line, preserving its source.

    A Lua header owns the entire remaining request. Ordinary console batches
    stay line-oriented; send Lua scripts and other commands in separate requests.
    """
    if "\n" not in command and "\r" not in command:
        return command.strip()
    match = LUA_COMMAND_HEADER.match(command)
    if not match:
        return command.strip()
    source = command[match.end():]
    # Lua decimal escapes are byte-based and at most three digits. Fixed width
    # preserves UTF-8, all literal delimiters, and physical line endings verbatim.
    encoded = "".join(f"\\{byte:03d}" for byte in source.encode("utf-8"))
    return f'{match.group(1)} return assert(load("{encoded}", "=middleware", "t", _ENV))()'


def execute_command(command_str, wait_for=None, wait_timeout=120, ipc_timeout=5.0,
                    wait_for_file=None, wait_for_file_max_age=None, verbose=False):
    """Sends a console command to the running server via authenticated IPC socket.

    When `wait_for` is set, after the command's output is captured the middleware
    additionally polls the server log until a line matches `wait_for`
    (case-insensitive substring) or `wait_timeout` seconds elapse. Returns True
    only if the pattern matched (or `wait_for` is None).
    """
    if wait_for and wait_for_file:
        raise ValueError("Choose --wait-for or --wait-for-file")
    if wait_for_file_max_age is not None and (not wait_for_file or wait_for_file_max_age < 0):
        raise ValueError("--wait-for-file-max-age requires a file target and a nonnegative age")
    command_str = format_console_command(command_str)
    pids = find_running_server_pids()
    token = get_session_token()
    # A separate PID namespace can still reach the authenticated local IPC
    # channel. Keep filesystem/IPC access independent of process visibility.
    if not pids and not (token and runtime.read_state().get("instance_id")):
        print("Error: Cannot execute command. " + runtime.unavailable_message())
        return False

    if not token:
        print("Error: Server IPC token not found in " + str(Path(TOKEN_FILE).resolve()) + ". " + runtime.unavailable_message())
        return False

    sock = None
    send_attempted = False
    delivery_path = Path(".logs/server_stdout.log")
    delivery_offset = delivery_path.stat().st_size if delivery_path.exists() else 0
    try:
        import read_logs

        # Anchor --wait-for to lines logged AFTER this command is issued.
        # Without this, a pattern that already exists in the log (e.g. a
        # previous run's "Summary:" line) would end the wait immediately and
        # make the caller misjudge whether the command actually completed.
        wait_log_path = None
        wait_start_offset = 0
        if wait_for or wait_for_file:
            wait_log_path, _ = read_logs.get_server_log_path()
            if wait_log_path and os.path.exists(wait_log_path):
                wait_start_offset = os.path.getsize(wait_log_path)

        initial_stamp = read_logs.file_stamp(wait_for_file) if wait_for_file else None
        if wait_log_path and os.path.exists(wait_log_path):
            wait_start_offset = os.path.getsize(wait_log_path)
        supports_retry = runtime.read_state().get("ipc_protocol") == 2
        wire_command = command_str
        if supports_retry:
            wire_command = "__NAT_REQUEST__" + json.dumps({"id": uuid.uuid4().hex, "command": command_str})
        payload = f"{token}\n{wire_command}".encode("utf-8", errors="ignore")
        for attempt in range(2 if supports_retry else 1):
            ipc_deadline = time.monotonic() + ipc_timeout
            try:
                # Engine readiness can precede the daemon bind. Only unsent
                # legacy commands are retried; v2 retries reuse a cached ID.
                while True:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    remaining = ipc_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Server IPC daemon did not become ready")
                    sock.settimeout(remaining)
                    try:
                        sock.connect(("127.0.0.1", CMD_PORT))
                        break
                    except ConnectionRefusedError:
                        sock.close()
                        sock = None
                        if time.monotonic() >= ipc_deadline:
                            raise
                        if verbose:
                            print("[IPC] Connection refused; retrying before delivery.")
                        time.sleep(min(0.1, max(0, ipc_deadline - time.monotonic())))
                if not send_attempted:
                    delivery_offset = delivery_path.stat().st_size if delivery_path.exists() else 0
                send_attempted = True
                sock.sendall(payload)
                sock.shutdown(socket.SHUT_WR)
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
                if not response:
                    raise ConnectionError("IPC closed without a response")
                break
            except OSError:
                if not supports_retry or attempt == 1:
                    raise
                if sock is not None:
                    sock.close()
                    sock = None
                if verbose:
                    print("[IPC] Retrying once with the same request ID; daemon suppresses duplicate delivery.")
                time.sleep(0.1)

        print(f"=== Command Output ('{command_str}') ===")
        decoded = response.decode("utf-8", errors="ignore").strip()
        print(decoded)
        if decoded.startswith("Error: IPC"):
            return False

        if wait_for_file:
            matched, filename = read_logs.wait_for_file(wait_for_file, wait_timeout, initial_stamp, wait_for_file_max_age)
            if matched:
                print(f"[wait-for-file] File created/updated: {filename}")
                return True
            print(f"[wait-for-file] Timed out after {wait_timeout}s: {wait_for_file}; initial mtime={initial_stamp}, current mtime={read_logs.file_stamp(wait_for_file)}")
            print("Log output after command issue:\n" + read_logs.command_tail(wait_log_path, wait_start_offset))
            return False
        if wait_for:
            if not wait_log_path:
                wait_log_path, _ = read_logs.get_server_log_path()
            matched, line = read_logs.wait_for_pattern(
                wait_for, wait_timeout, log_path=wait_log_path, start_offset=wait_start_offset
            )
            if matched:
                print(f"[wait-for] Matched log line: {line}")
                return True
            print(f"[wait-for] Timed out after {wait_timeout}s waiting for literal substring: {wait_for}")
            print("Log output after command issue:\n" + read_logs.command_tail(wait_log_path, wait_start_offset))
            return False
        return True
    except Exception as e:
        print(f"Error executing command via IPC: {e}")
        echo = False
        try:
            with delivery_path.open("rb") as log:
                log.seek(delivery_offset)
                fresh = log.read().decode("utf-8", errors="replace")
            echo = all(f"CONSOLE: '{line}'" in fresh for line in command_str.splitlines() if line.strip())
        except OSError:
            pass
        if echo and send_attempted:
            print("Delivery: delivered (response lost); fresh console echo found. Do not replay automatically.")
        elif send_attempted:
            print("Delivery: delivery unknown (no fresh console echo); absence of a buffered echo cannot prove non-delivery. Inspect logs before retrying.")
        else:
            print("Delivery: not delivered (request was not sent).")
        if owned_running_pids():
            print("Tracked server is alive; IPC failure does not establish an engine exit.")
        else:
            print(runtime.unavailable_message())
        return False
    finally:
        if sock is not None:
            sock.close()

def wait_ipc_ready(token, timeout=10):
    """An authenticated empty request verifies this session without a command."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", CMD_PORT), timeout=min(1, max(0.01, deadline - time.monotonic()))) as channel:
                channel.sendall((token + "\n").encode())
                channel.shutdown(socket.SHUT_WR)
                # Empty authenticated requests close without sending output.
                if channel.recv(256) == b"":
                    return True
        except (OSError, TimeoutError):
            pass
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    return False


def start_server(timeout=300, offline=False, exe_path=None, port=None, custom_settings=None, extra_args=""):
    """Enforces single instance, starts NanosWorldServer with IPC stdin daemon and optional port/settings/extra arguments."""
    ensure_logs_dir()
    stop_server()
    if find_running_server_pids():
        print("Error: A visible server remains; inspect server status and stop the verified instance explicitly.")
        return False
    conflicts = runtime.port_conflicts(port)
    if conflicts:
        print("Error: " + runtime.unavailable_message(conflicts))
        print("Start from the owning host/PID namespace; a detached process cannot escape an invocation supervisor's sandbox cleanup.")
        return False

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

    # A surviving launcher is not proof of engine readiness. Catch immediate
    # startup failures before persisting a session or starting the IPC daemon.
    try:
        proc = subprocess.Popen(args, cwd=".", stdin=subprocess.PIPE, stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as error:
        log_file.close()
        if os.path.exists(TOKEN_FILE):
            os.remove(TOKEN_FILE)
        print(f"Error: Could not launch server: {error}")
        print(f"Startup log: {log_file_path}")
        return False
    log_file.close()
    try:
        exit_code = proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        exit_code = None
    if exit_code is not None:
        if proc.stdin is not None:
            proc.stdin.close()
        for path in (PID_FILE, STATE_FILE, TOKEN_FILE):
            if os.path.exists(path):
                os.remove(path)
        print(f"Error: Server exited during startup with exit code {exit_code}.")
        print(f"Startup log: {log_file_path}")
        with open(log_file_path, encoding="utf-8", errors="replace") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 8192))
            print(stream.read())
        return False
    server_pid = proc.pid

    # Only this daemon retains the server's console pipe after the caller exits.
    with open(os.path.join(".logs", "ipc_daemon.log"), "a", encoding="utf-8") as daemon_log:
        try:
            daemon = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--daemon", str(server_pid)],
                stdout=proc.stdin, stderr=daemon_log, start_new_session=True, **runtime.hidden_process_options())
            daemon_pid = daemon.pid
        except OSError as exc:
            proc.terminate()
            proc.wait(timeout=5)
            print(f"Error: Could not launch command daemon: {exc}")
            Path(TOKEN_FILE).unlink(missing_ok=True)
            return False
        finally:
            proc.stdin.close()

    with open(PID_FILE, "w") as f:
        f.write(str(server_pid))
        
    state = {
        "pid": server_pid,
        "instance_id": uuid.uuid4().hex,
        "owner": runtime.owner_context(),
        "process_identity": runtime.identity(server_pid),
        "ports": runtime.configured_ports(port),
        "detached": True,
        "ipc_port": CMD_PORT,
        "ipc_protocol": 2,
        "ipc_pid": daemon_pid,
        "start_time": time.time(),
        "timeout": timeout,
        "offline": offline,
        "port": port,
        "custom_settings": custom_settings,
        "extra_args": extra_args if isinstance(extra_args, str) else " ".join(extra_args),
        "cmd": args,
        "token": token
    }
    state_temporary = STATE_FILE + ".tmp"
    descriptor = os.open(state_temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as f:
        json.dump(state, f, indent=2)
    os.chmod(state_temporary, 0o600)
    os.replace(state_temporary, STATE_FILE)

    if not wait_ipc_ready(token):
        print("Error: Current-session authenticated IPC daemon did not become ready; inspect .logs/ipc_daemon.log.")
        stop_server()
        return False
    import client
    if client.load_clients_state():
        print("Tracked clients may be disconnected (server restarted); run 'client stop' then 'client start' to reconnect tracked clients.")
    print(f"Server launched with PID {server_pid}; engine readiness has not been checked.")
    print("Wait for readiness: python3 nanos-middleware/scripts/runner.py signals wait --server-ready")

    if timeout > 0:
        with open(os.path.join(".logs", "server_watcher.log"), "a", encoding="utf-8") as watcher_log:
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "--watcher", str(server_pid),
                              str(timeout), state["instance_id"]], stdin=subprocess.DEVNULL,
                             stdout=watcher_log, stderr=watcher_log, start_new_session=True, **runtime.hidden_process_options())

    return True

def server_status():
    pids = find_running_server_pids()
    if not pids:
        print("Status: " + runtime.unavailable_message())
        return False

    state = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)
        except Exception:
            pass

    owner = state.get("owner", {})
    current = runtime.owner_context()
    if any(owner.get(key) and owner[key] != current.get(key) for key in ("pid_namespace", "boot_id")):
        print("Status: INACCESSIBLE instance belongs to another host/PID namespace; state preserved.")
        return False
    if not state.get("pid") or state["pid"] not in pids:
        print(f"Status: UNTRACKED visible server PIDs {pids}; " + runtime.unavailable_message())
        return False
    if state.get("process_identity") and runtime.identity(state["pid"]) != state["process_identity"]:
        print("Status: STALE tracked PID was reused; state preserved. " + runtime.unavailable_message())
        return False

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

    print(f"Status: RUNNING (Instance: {state.get('instance_id', 'untracked')}, Owner: {state.get('owner', {})}, State: {Path(STATE_FILE).resolve()}, PIDs: {pids}{uptime}{timeout_info}{offline_info}{port_info}{settings_info}{extra_info})")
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
    parser.add_argument("--workspace", help="Stable server workspace (default: discover from cwd or middleware location)")
    parser.add_argument("--watcher", nargs=3, help=argparse.SUPPRESS)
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
    exec_parser.add_argument("--wait-for", help="Literal substring completion marker")
    exec_parser.add_argument("--wait-for-file", help="Completion file path")
    exec_parser.add_argument("--wait-for-file-max-age", type=float)
    exec_parser.add_argument("--timeout", type=int, default=120)

    stop_parser = subparsers.add_parser("stop", help="Stop the server")
    stop_parser.add_argument("--force", action="store_true", help="Recover a verified untracked server")
    stop_parser.add_argument("--kill", action="store_true", help="Terminate immediately without graceful shutdown (combine with --force for recovery)")
    stop_parser.add_argument("--stale-session", action="store_true", help="Kill the recorded idle middleware session and clear stale tracking (requires --force and Linux host visibility)")
    stop_parser.add_argument("--pid", type=int, help="Explicit verified server PID")
    subparsers.add_parser("status", help="Check server status")

    args = parser.parse_args(_normalize_argv(argv))

    if args.watcher:
        start_timeout_watcher(int(args.watcher[0]), float(args.watcher[1]), args.watcher[2])
        return
    if args.daemon:
        run_command_daemon(args.daemon)
        return

    os.chdir(runtime.workspace(args.workspace))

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
        if not execute_command(" ".join(args.cmd), wait_for=args.wait_for, wait_timeout=args.timeout,
                               wait_for_file=args.wait_for_file, wait_for_file_max_age=args.wait_for_file_max_age):
            sys.exit(1)
    elif args.command == "stop":
        if not stop_server(force=args.force, target_pid=args.pid, kill=args.kill, stale_session=args.stale_session):
            sys.exit(1)
    elif args.command == "status":
        server_status()
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
