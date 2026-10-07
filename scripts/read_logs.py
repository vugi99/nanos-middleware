#!/usr/bin/env python3
"""
Log Reader Tool for Nanos World Server & Client (Linux / WSL / Windows).

Internal Behaviors & Architecture:
- Server Log Discovery: Targets .logs/server_stdout.log or .logs/NanosWorldCore.log in the workspace root directory.
- Client Log Path Resolution: Automatically resolves the Windows user AppData directory via %LOCALAPPDATA%
  or /mnt/c/Users/<user>/AppData/Local/NanosWorld/Saved/Logs/ when running in WSL.
- Smart 0-Byte & Lock Fallback: Unreal Engine buffers client log writes in memory while NanosWorld.exe runs.
  Stopping the client process (`runner.py client stop`) forces Unreal Engine to flush all pending Lua logs to disk.
  If NanosWorldCore.log is 0 bytes or locked, the reader automatically scans for and reads the most
  recent non-empty timestamped log file (NanosWorldCore_YYYY.MM.DD_HH.MM.SS.log) in the client log directory.
- Features: Line count limiting (--lines N), case-insensitive substring filtering (--grep PATTERN), and file listing (--list).
"""

import argparse
import glob
import os
import re
import subprocess
import sys
import time

TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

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
        return f"/mnt/{drive}{rest}"
    return path

def resolve_client_log_dir():
    # 1. Environment variable if present
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        wsl_appdata = to_wsl_path(local_appdata)
        if os.path.exists(wsl_appdata):
            return os.path.join(wsl_appdata, "NanosWorld", "Saved", "Logs")

    if sys.platform != "win32":
        # 2. Try wslvar LOCALAPPDATA
        try:
            res = subprocess.run(["wslvar", "LOCALAPPDATA"], capture_output=True, errors="ignore")
            out = res.stdout.decode("utf-8", errors="ignore").strip()
            if out:
                wsl_path = to_wsl_path(out)
                candidate = os.path.join(wsl_path, "NanosWorld", "Saved", "Logs")
                if os.path.exists(candidate):
                    return candidate
        except Exception:
            pass

        # 3. Try cmd.exe /c "echo %LOCALAPPDATA%"
        try:
            res = subprocess.run(["cmd.exe", "/c", "echo %LOCALAPPDATA%"], capture_output=True, errors="ignore")
            out = res.stdout.decode("utf-8", errors="ignore").strip()
            if out and out != "%LOCALAPPDATA%":
                wsl_path = to_wsl_path(out)
                candidate = os.path.join(wsl_path, "NanosWorld", "Saved", "Logs")
                if os.path.exists(candidate):
                    return candidate
        except Exception:
            pass

        # 4. Search /mnt/c/Users/*/AppData/Local/NanosWorld/Saved/Logs
        if os.path.exists("/mnt/c/Users"):
            for user in os.listdir("/mnt/c/Users"):
                candidate = os.path.join("/mnt/c/Users", user, "AppData", "Local", "NanosWorld", "Saved", "Logs")
                if os.path.exists(candidate):
                    return candidate

    return os.path.expanduser(r"~\AppData\Local\NanosWorld\Saved\Logs")

def resolve_client_saved_dir():
    """Resolves the client's `Saved/` directory (the parent of the Logs dir).

    Used by `client cache-clear` to locate `Saved/Packages/<pkg>` cache roots;
    derived from `resolve_client_log_dir()` so the two stay consistent.
    """
    return os.path.dirname(resolve_client_log_dir())

def get_server_log_path(fallback_latest=True):
    stdout_log = os.path.abspath(os.path.join(".logs", "server_stdout.log"))
    if os.path.exists(stdout_log) and os.path.getsize(stdout_log) > 0:
        return stdout_log, "active output"

    active_log = os.path.abspath(os.path.join(".logs", "NanosWorldCore.log"))
    if os.path.exists(active_log) and os.path.getsize(active_log) > 0:
        return active_log, "active core log"

    # Also check root NanosWorldCore.log
    root_log = os.path.abspath("NanosWorldCore.log")
    if os.path.exists(root_log) and os.path.getsize(root_log) > 0:
        return root_log, "root core log"

    if fallback_latest:
        for log_dir in [os.path.abspath(".logs"), os.path.abspath(".")]:
            if os.path.exists(log_dir):
                pattern = os.path.join(log_dir, "NanosWorldCore_*.log")
                timestamp_files = glob.glob(pattern)
                timestamp_files.sort(key=lambda path: (os.path.getmtime(path), os.path.basename(path)), reverse=True)
                for filepath in timestamp_files:
                    if os.path.getsize(filepath) > 0:
                        return filepath, f"archived ({os.path.basename(filepath)})"

    return None, "No server log files found."

def get_client_log_path(fallback_latest=True):
    log_dir = resolve_client_log_dir()
    if not os.path.exists(log_dir):
        return None, "Client log directory does not exist."

    active_log = os.path.join(log_dir, "NanosWorldCore.log")

    # If active log exists and has content, return it
    if os.path.exists(active_log) and os.path.getsize(active_log) > 0:
        return active_log, "active"

    # If active log is empty or missing, find newest non-empty timestamped log in log_dir
    if fallback_latest:
        pattern = os.path.join(log_dir, "NanosWorldCore_*.log")
        timestamp_files = glob.glob(pattern)
        timestamp_files.sort(key=os.path.getmtime, reverse=True)

        for filepath in timestamp_files:
            if os.path.getsize(filepath) > 0:
                return filepath, f"archived ({os.path.basename(filepath)})"

    if os.path.exists(active_log):
        return active_log, "active"

    return None, "No client log files found."

def list_client_logs():
    log_dir = resolve_client_log_dir()
    print(f"Client Log Directory: {log_dir}")
    if not os.path.exists(log_dir):
        print("  (Directory does not exist)")
        return

    pattern = os.path.join(log_dir, "*.log")
    files = glob.glob(pattern)
    files.sort(key=os.path.getmtime, reverse=True)

    if not files:
        print("  (No log files found)")
        return

    for f in files:
        size = os.path.getsize(f)
        mtime = os.path.getmtime(f)
        time_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(mtime))
        print(f"  - {os.path.basename(f)} ({size} bytes, modified: {time_str})")

def _line_timestamp(line):
    m = TIMESTAMP_RE.match(line)
    return m.group(0) if m else None

def _since_key(since):
    """Normalizes a --since value for timestamp comparison.

    Accepts "YYYY-MM-DD HH:MM:SS" (full) or "HH:MM:SS" (same-day time only,
    compared against the time portion of each line's timestamp).
    """
    since = (since or "").strip()
    if not since:
        return None
    if len(since) == 8 and since.count(":") == 2:
        return ("time", since)
    return ("full", since)

def _line_matches_since(line, since_key):
    if since_key is None:
        return True
    ts = _line_timestamp(line)
    if ts is None:
        return True  # continuation lines (stack traces, multiline output)
    kind, value = since_key
    if kind == "time":
        return ts[11:19] >= value
    return ts >= value

def read_log_file(filepath, lines=50, grep_pattern=None, since=None):
    if not filepath or not os.path.exists(filepath):
        print(f"File not found: {filepath}")
        return

    size = os.path.getsize(filepath)
    print(f"--- Reading Log: {filepath} ({size} bytes) ---")

    since_key = _since_key(since)

    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            all_lines = f.readlines()

        if since_key is not None:
            all_lines = [line for line in all_lines if _line_matches_since(line, since_key)]

        if grep_pattern:
            pattern_lower = grep_pattern.lower()
            all_lines = [line for line in all_lines if pattern_lower in line.lower()]

        output_lines = all_lines[-lines:] if lines > 0 else all_lines
        for line in output_lines:
            sys.stdout.write(line)
    except Exception as e:
        print(f"Error reading log file: {e}")

def wait_for_pattern(pattern, timeout_seconds, log_path=None, start_offset=0, poll_interval=0.5):
    """Blocks until a line appended to the server log matches `pattern`.

    Polls the server log for new lines (case-insensitive substring match)
    starting at `start_offset` (a byte offset into `log_path`). Only lines
    appended after that offset are considered, so a pattern that is already
    present in the log before the wait begins is never matched. Returns
    `(matched, matched_line)`; `matched_line` is None on timeout. When
    `log_path` is omitted, the active server log is resolved via
    `get_server_log_path()` (re-resolved each poll if still missing).
    """
    if not pattern:
        return False, None
    pat = pattern.lower()
    deadline = time.time() + timeout_seconds
    offset = start_offset
    while True:
        path = log_path
        if not path:
            path, _ = get_server_log_path()
        if path and os.path.exists(path):
            try:
                with open(path, "rb") as f:
                    f.seek(offset)
                    chunk = f.read()
                if chunk:
                    offset += len(chunk)
                    text = chunk.decode("utf-8", errors="ignore")
                    for line in text.splitlines():
                        if pat in line.lower():
                            return True, line
            except Exception:
                pass
        if time.time() >= deadline:
            return False, None
        time.sleep(poll_interval)


def clean_logs():
    """Cleans up stale log files, empty watcher logs, and old rotated backups in .logs/."""
    logs_dir = os.path.abspath(".logs")
    if not os.path.exists(logs_dir):
        print("No .logs directory found.")
        return

    cleaned_count = 0
    freed_bytes = 0

    for fname in os.listdir(logs_dir):
        fpath = os.path.join(logs_dir, fname)
        if not os.path.isfile(fpath):
            continue

        # Remove empty watcher logs or old watcher logs
        if fname.startswith("watcher_") and fname.endswith(".log"):
            try:
                sz = os.path.getsize(fpath)
                os.remove(fpath)
                cleaned_count += 1
                freed_bytes += sz
            except Exception:
                pass

        # Remove old rotated stdout logs
        elif fname.startswith("server_stdout_") and fname.endswith(".log"):
            try:
                sz = os.path.getsize(fpath)
                os.remove(fpath)
                cleaned_count += 1
                freed_bytes += sz
            except Exception:
                pass

    print(f"Cleaned up {cleaned_count} log file(s) ({freed_bytes} bytes freed).")

def main():
    parser = argparse.ArgumentParser(description="Nanos World Log Reader Tool")
    parser.add_argument("--target", choices=["server", "client", "all"], default="server", help="Log target (default: server)")
    parser.add_argument("--lines", type=int, default=50, help="Number of lines to tail (default: 50, 0 for all)")
    parser.add_argument("--grep", type=str, default=None, help="Filter lines by case-insensitive substring match")
    parser.add_argument("--since", type=str, default=None, help="Only show lines at or after a timestamp (YYYY-MM-DD HH:MM:SS or HH:MM:SS)")
    parser.add_argument("--list", action="store_true", help="List available log files and metadata")
    parser.add_argument("--clean", action="store_true", help="Clean up stale log files and empty watcher logs")

    args = parser.parse_args()

    if args.clean:
        clean_logs()
        return

    if args.list:
        print("=== Server Log ===")
        server_log, s_status = get_server_log_path()
        if server_log and os.path.exists(server_log):
            print(f"  - {server_log} ({os.path.getsize(server_log)} bytes, status: {s_status})")
        else:
            print("  - (Server log does not exist)")
        print("\n=== Client Logs ===")
        list_client_logs()
        return

    if args.target in ["server", "all"]:
        server_log, s_status = get_server_log_path()
        print(f"\n[SERVER LOG] Status: {s_status}, Path: {server_log}")
        if server_log:
            read_log_file(server_log, lines=args.lines, grep_pattern=args.grep, since=args.since)

    if args.target in ["client", "all"]:
        client_log, status = get_client_log_path()
        print(f"\n[CLIENT LOG] Status: {status}, Path: {client_log}")
        if client_log:
            read_log_file(client_log, lines=args.lines, grep_pattern=args.grep, since=args.since)

if __name__ == "__main__":
    main()


def file_stamp(path):
    """Return a regular file's nanosecond mtime, or None if absent."""
    from pathlib import Path
    try:
        target = Path(path)
        return target.stat().st_mtime_ns if target.is_file() else None
    except OSError:
        return None


def wait_for_file(path, timeout_seconds, initial_stamp=None, max_age=None, poll_interval=0.5):
    """Wait for creation or an mtime advance relative to command issue."""
    if max_age is not None and max_age < 0:
        raise ValueError('File maximum age must be nonnegative')
    deadline = time.monotonic() + timeout_seconds
    while True:
        stamp = file_stamp(path)
        changed = stamp is not None and (initial_stamp is None or stamp > initial_stamp)
        fresh = stamp is not None and (max_age is None or time.time() - stamp / 1e9 <= max_age)
        if changed and fresh:
            return True, str(path)
        if time.monotonic() >= deadline:
            return False, None
        time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))


def command_tail(log_path, start_offset, lines=20):
    """Bound timeout diagnostics to output produced after command issue."""
    if not log_path:
        return '(No current command log available)'
    try:
        with open(log_path, 'rb') as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(start_offset, stream.tell() - 16384))
            text = stream.read(16384).decode('utf-8', errors='replace')
        return ''.join(text.splitlines(keepends=True)[-lines:]) or '(No log output after command issue)'
    except OSError as exc:
        return f'(Command log unavailable: {exc})'
