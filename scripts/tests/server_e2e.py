#!/usr/bin/env python3
"""
Live server end-to-end test of the Nanos World middleware using a REAL Nanos
World server binary (NanosWorldServer.sh / NanosWorldServer.exe). No client
required. Manual run only - the file name deliberately has no `test_` prefix
so `unittest discover` never picks it up.

Run from the Nanos World Server root directory (the workspace root), where the
middleware expects to find `.logs/` and the server executable:

    python3 nanos-middleware/scripts/tests/server_e2e.py

The suite temporarily replaces the workspace Config.toml with a zero-package
configuration (restored afterwards), so it only exercises the built-in console
commands - it never depends on custom packages such as agent-tools (no
`lua_run`).

Covered: server start, server_ready signal, signals.json state, status output,
authenticated IPC command round trips via built-in commands (`players`,
`chat`, `log_level`), and clean shutdown. The client lifecycle
(connect/disconnect signals, log flush) is covered by `live_e2e.py` instead.

Safety:
  - Aborts if a NanosWorldServer is already running in this workspace: the
    middleware's single-instance logic would stop those instances.
  - Always cleans up every spawned process in a finally block, even on failure.
  - Always restores the original Config.toml, even on failure.

Exit codes: 0 = all checks passed, 1 = failure, 2 = aborted (safety guard).
"""

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: F401  (bootstraps sys.path for the middleware modules)
import read_logs
import server
import signals
from support import zero_packages_config_toml

FAILURES = []


def check(name, condition, detail=""):
    marker = "PASS" if condition else "FAIL"
    print(f"[{marker}] {name}" + (f" - {detail}" if detail else ""))
    if not condition:
        FAILURES.append(name)
    return condition


def cleanup():
    with redirect_stdout(io.StringIO()):
        server.stop_server()


def exec_command(command_str):
    """Runs server.execute_command and returns (ok, captured output)."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        ok = server.execute_command(command_str)
    return ok, buf.getvalue()


def _normalize_argv(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    normalized = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--extra-args", "--custom-settings") and i + 1 < len(argv):
            normalized.append(f"{arg}={argv[i+1]}")
            i += 2
        else:
            normalized.append(arg)
            i += 1
    return normalized


def main():
    parser = argparse.ArgumentParser(description="Live server-only end-to-end middleware test (real server, no client)")
    parser.add_argument("--offline", dest="offline", action="store_true", default=True, help="Start the server in offline mode (default: on)")
    parser.add_argument("--online", dest="offline", action="store_false", help="Start the server with Steam mode enabled")
    parser.add_argument("--server-exe", default=os.environ.get("NANOS_TEST_SERVER_EXE"), help="Path to NanosWorldServer.sh/.exe (default: auto-detect in workspace root)")
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("NANOS_TEST_SERVER_TIMEOUT", "300")), help="Process auto-stop timeout in seconds (default: 300)")
    parser.add_argument("--port", type=int, default=None, help="Optional server UDP port override")
    parser.add_argument("--custom-settings", dest="custom_settings", default=None, help="Optional custom settings string")
    parser.add_argument("--extra-args", default="", help="Optional extra CLI arguments")
    args = parser.parse_args(_normalize_argv())

    print("=== Server E2E: Nanos World Middleware (server only) ===")
    print(f"Platform: {sys.platform}")

    running_server = server.find_running_server_pids()
    if running_server:
        print(f"ABORT: A Nanos server ({running_server}) is already running.")
        print("This test stops every instance it spawns and must not run on an active workspace.")
        return 2

    try:
        with zero_packages_config_toml():
            print("\n[1/6] Starting server (zero packages loaded)...")
            with redirect_stdout(io.StringIO()):
                ok = server.start_server(
                    timeout=args.timeout,
                    offline=args.offline,
                    exe_path=args.server_exe,
                    port=args.port,
                    custom_settings=args.custom_settings,
                    extra_args=args.extra_args,
                )
            if not check("server start", ok):
                return 1

            print("[2/6] Waiting for server_ready signal...")
            with redirect_stdout(io.StringIO()):
                code = signals.wait_for({"server_ready": True}, 1, 120)
            if not check("server_ready", code == 0, f"wait_for exit {code}"):
                return 1

            print("[3/6] Checking signals state file...")
            state_file_exists = os.path.exists(signals.SIGNALS_FILE)
            check("signals.json written", state_file_exists, signals.SIGNALS_FILE)
            if state_file_exists:
                with open(signals.SIGNALS_FILE, encoding="utf-8") as f:
                    state = json.load(f)
                check("signals.json reports server running", state.get("server_running") is True)
                check("signals.json reports server_ready", state.get("server_ready") is True)

            if os.path.exists(server.STATE_FILE):
                with open(server.STATE_FILE, encoding="utf-8") as f:
                    srv_state = json.load(f)
                if args.port is not None:
                    check("server_state.json records port", srv_state.get("port") == args.port)
                if args.custom_settings is not None:
                    check("server_state.json records custom_settings", srv_state.get("custom_settings") == args.custom_settings)
                if args.extra_args:
                    check("server_state.json records extra_args", srv_state.get("extra_args") == args.extra_args)

            print("[4/6] Checking server status...")
            buf = io.StringIO()
            with redirect_stdout(buf):
                ok = server.server_status()
            status_output = buf.getvalue()
            check("server status reports RUNNING", ok and "RUNNING" in status_output, status_output.strip()[:200])
            with open(server.PID_FILE) as f:
                pid = f.read().strip()
            check("server status shows PID", pid in status_output, f"pid {pid}")
            if args.port is not None:
                check("server status shows port", f"Port: {args.port}" in status_output)
            if args.custom_settings is not None:
                check("server status shows custom settings", f"Custom Settings: '{args.custom_settings}'" in status_output)
            if args.extra_args:
                check("server status shows extra args", f"Extra Args: '{args.extra_args}'" in status_output)

            # Fresh invocation from an unrelated directory uses the same state.
            runner_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "runner.py"))
            workspace_path = os.getcwd()
            with tempfile.TemporaryDirectory() as other_directory:
                result = subprocess.run([sys.executable, runner_path, "--workspace", workspace_path,
                                         "server", "status"], cwd=other_directory,
                                        capture_output=True, text=True, timeout=15)
                check("cross-invocation instance discovery", result.returncode == 0 and pid in result.stdout,
                      result.stdout.strip()[:200])
                result = subprocess.run([sys.executable, runner_path, "--workspace", workspace_path,
                                         "exec", "players"], cwd=other_directory,
                                        capture_output=True, text=True, timeout=15)
                check("cross-invocation authenticated exec", result.returncode == 0 and "There is no Player connected" in result.stdout,
                      result.stdout.strip()[:200])
                result = subprocess.run([sys.executable, runner_path, "--workspace", workspace_path,
                                         "exec", "chat file-completion-fixture", "--wait-for-file", ".logs/server_stdout.log", "--timeout", "5"],
                                        cwd=other_directory, capture_output=True, text=True, timeout=15)
                check("file-based command completion", result.returncode == 0 and "[wait-for-file] File created/updated" in result.stdout,
                      result.stdout.strip()[:200])

            print("[5/6] Executing built-in console commands via IPC...")
            ok, output = exec_command("players")
            check("server exec (players)", ok, output.strip()[:200])
            check("players reports no connected players", "There is no Player connected" in output, output.strip()[:200])

            marker = f"server-e2e-marker-{int(time.time())}"
            ok, output = exec_command(f"chat {marker}")
            check("server exec (chat)", ok, output.strip()[:200])
            marker_found = marker in output
            if not marker_found:
                server_log, _ = read_logs.get_server_log_path()
                if server_log:
                    with open(server_log, encoding="utf-8", errors="ignore") as f:
                        marker_found = marker in f.read()
            check("chat marker in server log", marker_found)

            ok, output = exec_command("log_level 2")
            check("server exec (log_level 2)", ok, output.strip()[:200])
            check("log_level change confirmed", "The log level has been changed" in output, output.strip()[:200])

            server_log, _ = read_logs.get_server_log_path()
            boot_packages = 0
            if server_log:
                with open(server_log, encoding="utf-8", errors="ignore") as f:
                    boot_packages = sum(1 for line in f if "Loading Package" in line)
            check("only the default map package loaded", boot_packages == 1, f"{boot_packages} packages loaded")

            print("[6/6] Stopping server...")
            with redirect_stdout(io.StringIO()):
                ok = server.stop_server()
            check("server stop", ok)
            check("no server processes remain", not server.find_running_server_pids())
            check("PID file removed", not os.path.exists(server.PID_FILE))
            check("state file removed", not os.path.exists(server.STATE_FILE))
            check("token file removed", not os.path.exists(server.TOKEN_FILE))

        print("\n=== Server E2E finished ===")
        print(f"Server log: {os.path.abspath('.logs/server_stdout.log')}")
        if FAILURES:
            print(f"FAILURES ({len(FAILURES)}): {', '.join(FAILURES)}")
            return 1
        print("ALL CHECKS PASSED")
        return 0
    finally:
        print("\n[cleanup] Stopping any remaining processes...")
        cleanup()


if __name__ == "__main__":
    sys.exit(main())
