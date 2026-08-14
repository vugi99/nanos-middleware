#!/usr/bin/env python3
"""
Live end-to-end test of the Nanos World middleware using a REAL Nanos World
server and client. Manual run only - the file name deliberately has no
`test_` prefix so `unittest discover` never picks it up.

Run from the Nanos World Server root directory (the workspace root), where the
middleware expects to find `.logs/` and the server executable:

    python nanos-middleware/scripts/tests/live_e2e.py

Safety:
  - Aborts if a NanosWorldServer or NanosWorld client is already running in
    this workspace: the middleware's single-instance logic would stop those
    instances.
  - Always cleans up every spawned process in a finally block, even on failure.

Exit codes: 0 = all checks passed, 1 = failure, 2 = aborted (safety guard).
"""

import argparse
import io
import os
import sys
import time
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: F401  (bootstraps sys.path for the middleware modules)

import client
import read_logs
import server
import signals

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
        client.stop_clients()


def main():
    parser = argparse.ArgumentParser(description="Live end-to-end middleware test (real server + client)")
    parser.add_argument("--offline", dest="offline", action="store_true", default=True, help="Start the server in offline mode (default: on)")
    parser.add_argument("--online", dest="offline", action="store_false", help="Start the server with Steam mode enabled")
    parser.add_argument("--server-exe", default=os.environ.get("NANOS_TEST_SERVER_EXE"), help="Path to NanosWorldServer.sh/.exe (default: auto-detect in workspace root)")
    parser.add_argument("--client-exe", default=os.environ.get("NANOS_TEST_CLIENT_EXE"), help="Path to NanosWorld.exe (default: Steam install path)")
    parser.add_argument("--connect", default="127.0.0.1:7777", help="Server address for the client (default: 127.0.0.1:7777)")
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("NANOS_TEST_LIVE_TIMEOUT", "300")), help="Process auto-stop timeout in seconds (default: 300)")
    args = parser.parse_args()

    print("=== Live E2E: Nanos World Middleware ===")
    print(f"Platform: {sys.platform}")

    running_server = server.find_running_server_pids()
    running_clients = client.find_running_client_pids()
    if running_server or running_clients:
        print(f"ABORT: A Nanos server ({running_server}) or client ({running_clients}) is already running.")
        print("This test stops every instance it spawns and must not run on an active workspace.")
        return 2

    try:
        print("\n[1/6] Starting server...")
        with redirect_stdout(io.StringIO()):
            ok = server.start_server(timeout=args.timeout, offline=args.offline, exe_path=args.server_exe)
        if not check("server start", ok):
            return 1

        print("[2/6] Waiting for server_ready signal...")
        with redirect_stdout(io.StringIO()):
            code = signals.wait_for({"server_ready": True}, 1, 120)
        if not check("server_ready", code == 0, f"wait_for exit {code}"):
            return 1

        print("[3/6] Starting light client...")
        with redirect_stdout(io.StringIO()):
            ok = client.start_client(
                connect=args.connect, light=True, count=1, client_path=args.client_exe, timeout=args.timeout
            )
        if not check("client start", ok):
            return 1

        print("[4/6] Waiting for client_connected signal...")
        with redirect_stdout(io.StringIO()):
            code = signals.wait_for({"client_connected": True}, 1, 180)
        if not check("client_connected", code == 0, f"wait_for exit {code}"):
            return 1

        print("[5/6] Executing a marker command via IPC...")
        marker = f"live-e2e-marker-{int(time.time())}"
        buf = io.StringIO()
        with redirect_stdout(buf):
            ok = server.execute_command(f'lua_run Console.Log("{marker}")')
        exec_output = buf.getvalue()
        check("server exec", ok, exec_output.strip()[:200])
        marker_found = marker in exec_output
        if not marker_found:
            server_log, _ = read_logs.get_server_log_path()
            if server_log:
                with open(server_log, encoding="utf-8", errors="ignore") as f:
                    marker_found = marker in f.read()
        check("marker in server log", marker_found)
        if not marker_found:
            print("  (hint: lua_run requires the `agent-tools` package enabled in Config.toml)")

        print("[6/6] Stopping client, checking logs, stopping server...")
        with redirect_stdout(io.StringIO()):
            client.stop_clients()
        with redirect_stdout(io.StringIO()):
            code = signals.wait_for({"client_disconnected": True}, 1, 60)
        check("client_disconnected", code == 0, f"wait_for exit {code}")

        with redirect_stdout(io.StringIO()):
            client_log, client_status = read_logs.get_client_log_path()
        check("client log available after stop", bool(client_log), client_status)
        if client_log:
            check("client log non-empty", os.path.getsize(client_log) > 0, client_log)

        with redirect_stdout(io.StringIO()):
            server.stop_server()
        check("no server processes remain", not server.find_running_server_pids())
        check("no client processes remain", not client.find_running_client_pids())

        print("\n=== Live E2E finished ===")
        print(f"Server log: {os.path.abspath('.logs/server_stdout.log')}")
        client_log, _ = read_logs.get_client_log_path()
        print(f"Client log: {client_log}")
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
