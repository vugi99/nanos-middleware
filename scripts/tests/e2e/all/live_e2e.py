#!/usr/bin/env python3
"""
Live end-to-end test of the Nanos World middleware using a REAL Nanos World
server and client. Manual run only - the file name deliberately has no
`test_` prefix so `unittest discover` never picks it up.

Run from the Nanos World Server root directory (the workspace root), where the
middleware expects to find `.logs/` and the server executable:

    python3 nanos-middleware/scripts/tests/e2e/all/live_e2e.py

Client-focused: this suite verifies the client lifecycle (start, connect,
disconnect, log flush). The server-only lifecycle (IPC commands, marker in
server log, status) is covered by `server_e2e.py`.

The suite temporarily replaces the workspace Config.toml with a zero-package
configuration (restored afterwards), so it never depends on custom packages
such as agent-tools (no `lua_run`).

Safety:
  - Aborts if a NanosWorldServer or NanosWorld client is already running in
    this workspace: the middleware's single-instance logic would stop those
    instances.
  - Always cleans up every spawned process in a finally block, even on failure.
  - Always restores the original Config.toml, even on failure.

Exit codes: 0 = all checks passed, 1 = failure, 2 = aborted (safety guard).
"""

import argparse
import io
import os
import subprocess
import sys
import time
import uuid
from contextlib import redirect_stdout

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
import support  # noqa: F401  (bootstraps sys.path for the middleware modules)
import client
import client_processes
import read_logs
import runtime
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


def _normalize_argv(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    normalized = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--server-extra-args", "--client-extra-args", "--server-custom-settings") and i + 1 < len(argv):
            normalized.append(f"{arg}={argv[i+1]}")
            i += 2
        else:
            normalized.append(arg)
            i += 1
    return normalized


def main():
    parser = argparse.ArgumentParser(description="Live end-to-end middleware test (real server + client)")
    parser.add_argument("--offline", dest="offline", action="store_true", default=True, help="Start the server in offline mode (default: on)")
    parser.add_argument("--online", dest="offline", action="store_false", help="Start the server with Steam mode enabled")
    parser.add_argument("--server-exe", default=os.environ.get("NANOS_TEST_SERVER_EXE"), help="Path to NanosWorldServer.sh/.exe (default: auto-detect in workspace root)")
    parser.add_argument("--client-exe", default=os.environ.get("NANOS_TEST_CLIENT_EXE"), help="Path to NanosWorld.exe (default: Steam install path)")
    parser.add_argument("--connect", default="127.0.0.1:7777", help="Server address for the client (default: 127.0.0.1:7777)")
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("NANOS_TEST_LIVE_TIMEOUT", "300")), help="Process auto-stop timeout in seconds (default: 300)")
    parser.add_argument("--server-port", type=int, default=None, help="Optional server UDP port override")
    parser.add_argument("--server-custom-settings", default=None, help="Optional server custom settings string")
    parser.add_argument("--server-extra-args", default="", help="Optional server extra CLI arguments")
    parser.add_argument("--client-extra-args", default="", help="Optional client extra CLI arguments")
    parser.add_argument("--client-contexts", action="store_true", help="Verify two independent Windows client ownership contexts (offline only)")
    parser.add_argument("--context-timeout", type=int, default=0, help="Expire the first context via its watcher instead of explicit stop (requires --client-contexts)")
    parser.add_argument("--host-dir", help="Operator Windows bridge directory (required in sandboxed WSL)")
    args = parser.parse_args(_normalize_argv())
    FAILURES.clear()
    if args.client_contexts and not args.offline:
        parser.error('--client-contexts requires --offline')
    if args.context_timeout < 0 or (args.context_timeout and not args.client_contexts):
        parser.error('--context-timeout requires --client-contexts and a positive number')

    print("=== Live E2E: Nanos World Middleware ===")
    print(f"Platform: {sys.platform}")

    from pathlib import Path

    from standalone import Runtime, RuntimeContext

    import windows_host

    # Preserve this legacy harness's dynamic client ownership contexts.
    if args.host_dir:
        host_dir = Path(args.host_dir).resolve()
        windows_host.directory = lambda: host_dir
    owned_runtime = Runtime(RuntimeContext(
        Path.cwd(), Path.cwd() / '.logs/standalone', windows_host_dir=args.host_dir))
    try:
        owned_runtime._windows_snapshot()
        evidence = owned_runtime.preflight_clients()
        if not check("client preflight", evidence["allowed"], str(evidence)):
            return 1
    except Exception as error:
        check("client transport preflight", False, str(error))
        return 1

    running_server = server.find_running_server_pids()
    running_clients = client.find_running_client_pids()
    if running_server or running_clients:
        print(f"ABORT: A Nanos server ({running_server}) or client ({running_clients}) is already running.")
        print("This test stops every instance it spawns and must not run on an active workspace.")
        return 2

    original_context = os.environ.get('NANOS_CLIENT_CONTEXT')
    contexts = [original_context or 'standalone']
    if args.client_contexts:
        prefix = 'live-' + uuid.uuid4().hex[:10]
        contexts = [prefix + '-a', prefix + '-b']
        os.environ['NANOS_CLIENT_CONTEXT'] = contexts[0]
    try:
        with zero_packages_config_toml():
            print("\n[1/5] Starting server (zero packages loaded)...")
            with redirect_stdout(io.StringIO()):
                ok = server.start_server(
                    timeout=args.timeout,
                    offline=args.offline,
                    exe_path=args.server_exe,
                    port=args.server_port,
                    custom_settings=args.server_custom_settings,
                    extra_args=args.server_extra_args,
                )
            if not check("server start", ok):
                return 1

            print("[2/5] Waiting for server_ready signal...")
            with redirect_stdout(io.StringIO()):
                code = signals.wait_for({"server_ready": True}, 1, 120)
            if not check("server_ready", code == 0, f"wait_for exit {code}"):
                return 1

            print("[3/5] Starting light client...")
            client_output = io.StringIO()
            with redirect_stdout(client_output):
                ok = client.start_client(
                    connect=args.connect,
                    light=True,
                    count=1,
                    client_path=args.client_exe,
                    timeout=args.timeout,
                    extra_args=args.client_extra_args,
                )
            if not check("client start", ok, client_output.getvalue().strip()):
                return 1

            if args.client_extra_args:
                clients_state = client.load_clients_state()
                if clients_state:
                    check("clients.json records extra_args", clients_state[0].get("extra_args") == args.client_extra_args)

            print("[4/5] Waiting for client_connected signal...")
            with redirect_stdout(io.StringIO()):
                code = signals.wait_for({"client_connected": True}, 1, 180)
            if not check("client_connected", code == 0, f"wait_for exit {code}"):
                return 1

            if args.client_contexts:
                first = client.load_clients_state()[0]
                os.environ['NANOS_CLIENT_CONTEXT'] = contexts[1]
                if not check('second context client start', client.start_client(
                        connect=args.connect, light=True, count=1, client_path=args.client_exe,
                        timeout=args.timeout, extra_args=args.client_extra_args)):
                    return 1
                second = client.load_clients_state()[0]
                check('distinct verified client PIDs', first['pid'] != second['pid'])
                if not check('both clients connected', signals.wait_for({'client_connected': True}, 2, 180) == 0):
                    return 1
                os.environ['NANOS_CLIENT_CONTEXT'] = contexts[0]
                watcher = None
                if args.context_timeout:
                    watcher = subprocess.Popen(
                        [sys.executable, client.__file__, '--watcher', str(first['pid']),
                         str(args.context_timeout), first['launch_marker']],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        **runtime.hidden_process_options())
                else:
                    check('stop first context', client.stop_clients())
                deadline = time.monotonic() + args.context_timeout + 30
                while signals.collect_signals()['clients_connected'] != 1 and time.monotonic() < deadline:
                    time.sleep(0.25)  # Poll the actual disconnect event, not a boot delay.
                check('one client remains connected', signals.collect_signals()['clients_connected'] == 1)
                if watcher:
                    check('first context timeout watcher completed', watcher.wait(timeout=15) == 0)
                check('first game exited', client_processes.matches(first, client_processes.snapshot()) is False)
                os.environ['NANOS_CLIENT_CONTEXT'] = contexts[1]
                check('second context identity remains alive', client_processes.matches(second, client_processes.snapshot()) is True)
                check('second context tracking unchanged', client.load_clients_state() == [second])

            print("[5/5] Stopping client, checking logs, stopping server...")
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
        for context in contexts:
            os.environ['NANOS_CLIENT_CONTEXT'] = context
            with redirect_stdout(io.StringIO()):
                client.stop_clients()
        with redirect_stdout(io.StringIO()):
            server.stop_server()
        if original_context is None:
            os.environ.pop('NANOS_CLIENT_CONTEXT', None)
        else:
            os.environ['NANOS_CLIENT_CONTEXT'] = original_context


if __name__ == "__main__":
    sys.exit(main())
