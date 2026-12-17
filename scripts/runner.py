#!/usr/bin/env python3
"""
Unified Nanos World Tooling Runner (Linux / WSL / Windows).

Single command entrypoint for AI Agents and developers to manage Nanos World
Server, Client instances, Log inspection, and Command execution.

Usage:
  python3 runner.py server start [--timeout 1200] [--offline] [--exe PATH] [--port PORT] [--custom-settings SETTINGS] [--extra-args ARGS]
  python3 runner.py server stop
  python3 runner.py server status
  python3 runner.py status
  python3 runner.py server exec <command> [--wait-for PATTERN] [--timeout S]
  python3 runner.py exec <command> [--wait-for PATTERN] [--timeout S]
  python3 runner.py client start [--count 1] [--light] [--connect HOST:PORT] [--timeout 1200] [--exe PATH] [--extra-args ARGS]
  python3 runner.py client stop [--pid PID] [--wait-disconnected] [--wait-timeout S]
  python3 runner.py client status
  python3 runner.py signals status
  python3 runner.py signals wait [--server-started] [--steam-connected] [--server-ready] [--client-connected [--count N]] [--client-disconnected] [--timeout S]
  python3 runner.py logs [--target server|client|all] [--lines 50] [--grep PATTERN]
  python3 runner.py steam status|start|restart [--config PATH]   # native Windows only
"""

import argparse
import json
import math
import os
import subprocess
import sys
from functools import partial
from pathlib import Path

import client
import read_logs
import runtime
import server
import signals
import steam_control
import webui
import window_capture
import windows_host


def dispatch_session_request(line, workspace, host_dir=None, emit=None):
    """Run one bounded worker in the retained session's namespace."""
    request_id = None
    try:
        request = json.loads(line)
        if not isinstance(request, dict):
            raise ValueError("Request must be an object with argv and optional id/stdin/timeout")
        request_id = request.get("id")
        argv = request.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            raise ValueError("argv must be a nonempty array of strings")
        if argv == ["session-close"]:
            if request.get("handoff") is not None:
                _verify_handoff_target(request["handoff"], argv, workspace, host_dir)
            if emit is not None:
                emit({"event": "accepted", "id": request_id})
            return {"event": "result", "id": request_id, "exit_code": 0, "output": "Session closed; processes are not stopped.\n"}, True
        if argv[0] == "session" or any(arg == "--workspace" or arg.startswith("--workspace=") for arg in argv):
            raise ValueError("Session requests cannot nest sessions or change workspace")
        stdin_text = request.get("stdin", "")
        if not isinstance(stdin_text, str):
            raise ValueError("stdin must be a string")
        timeout = request.get("timeout", 180)
        if isinstance(timeout, bool) or not isinstance(timeout, (float, int)) or not 0 < timeout <= 86400 or not math.isfinite(timeout):
            raise ValueError("timeout must be a positive finite number of seconds (maximum 86400)")
        handoff = request.get("handoff")
        if handoff is not None:
            _verify_handoff_target(handoff, argv, workspace, host_dir)
        if handoff is not None and argv == ["status"]:
            argv = ["status", "--no-client-inspection"]
        if emit is not None:
            emit({"event": "accepted", "id": request_id})
        completed = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--workspace", workspace,
             *(["--host-dir", host_dir] if host_dir else []), *argv],
            input=stdin_text, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", cwd=workspace, timeout=timeout)
        code, output = completed.returncode, completed.stdout
    except subprocess.TimeoutExpired as exc:
        code = 1
        partial = exc.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        output = partial + "\nSESSION_WATCHDOG: request worker terminated; command delivery/completion may be unknown. Inspect logs before retrying.\n"
    except (ValueError, TypeError) as exc:
        code, output = 2, str(exc) + "\n"
    except OSError as exc:
        code, output = 1, str(exc) + "\n"
    return {"event": "result", "id": request_id, "exit_code": code, "output": output}, False


def _verify_handoff_target(handoff, argv, workspace, host_dir):
    """Verify a route request still targets the runtime recorded by its caller."""
    if not isinstance(handoff, dict):
        raise ValueError("Invalid handoff metadata")
    run_id = handoff.get("run_id")
    owner = handoff.get("owner")
    allow_start = handoff.get("allow_start") is True
    allow_close = handoff.get("allow_close") is True
    route_owner = handoff.get("route_owner")
    if not isinstance(handoff.get("route_session_id"), str) or not isinstance(route_owner, dict):
        raise ValueError("HANDOFF_REFUSED: request is missing its live owner route identity")
    if handoff.get("clients") is not None:
        from session_handoff import client_bindings
        from session_route import context_directory

        if argv[:2] not in (["client", "status"], ["client", "stop"],
                            ["client", "launch-status"], ["client", "reset-launch-failure"]):
            raise ValueError("HANDOFF_REFUSED: invalid client lifecycle request")
        context = os.environ.get("NANOS_CLIENT_CONTEXT", "standalone")
        state_dir = context_directory(workspace, context).resolve()
        if client_bindings(state_dir, workspace, route_owner) != handoff["clients"]:
            raise ValueError("HANDOFF_REFUSED: recorded client runs or owners changed before dispatch")
        return
    if handoff.get("allow_idle") is True:
        if argv not in (["status"], ["server", "status"]) or run_id is not None or owner is not None:
            raise ValueError("HANDOFF_REFUSED: invalid idle status request")
        context = os.environ.get("NANOS_CLIENT_CONTEXT", "standalone")
        state_dir = Path(workspace) / ".logs" / (
            Path("standalone") if context == "standalone" else Path("contexts") / context
        )
        if (state_dir / "runtime_server.json").exists():
            raise ValueError("HANDOFF_REFUSED: runtime state changed before idle status")
        return
    if allow_start:
        if argv[:2] != ["server", "start"]:
            raise ValueError("Handoff without a recorded runtime only permits server start")
        context = os.environ.get("NANOS_CLIENT_CONTEXT", "standalone")
        state_dir = Path(workspace) / ".logs" / (
            Path("standalone") if context == "standalone" else Path("contexts") / context
        )
        if (state_dir / "runtime_server.json").exists():
            raise ValueError("HANDOFF_REFUSED: a runtime record already exists; inspect it through the owner route")
        return
    if allow_close:
        if argv != ["session-close"]:
            raise ValueError("Handoff without a recorded runtime only permits session-close")
        context = os.environ.get("NANOS_CLIENT_CONTEXT", "standalone")
        state_dir = Path(workspace) / ".logs" / (
            Path("standalone") if context == "standalone" else Path("contexts") / context
        )
        if run_id is None and owner is None:
            if (state_dir / "runtime_server.json").exists():
                raise ValueError("HANDOFF_REFUSED: runtime state is present; inspect it through the owner route")
            return
        if not isinstance(run_id, str) or not isinstance(owner, dict):
            raise ValueError("HANDOFF_REFUSED: close request lacks the recorded owner identity")
        context_args = []
        if context != "standalone":
            context_args = ["--client-context", context]
        status_command = [
            sys.executable, os.path.abspath(__file__), "--workspace", workspace,
            *(["--host-dir", host_dir] if host_dir else []), *context_args, "status", "--no-client-inspection",
        ]
        completed = subprocess.run(
            status_command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", cwd=workspace, timeout=15,
        )
        try:
            snapshot = json.loads(completed.stdout)
            server = snapshot["server"]
            recorded_id = snapshot["session"]["recorded_id"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("HANDOFF_REFUSED: owner status did not return a server identity") from exc
        if (
            completed.returncode
            or server.get("state") != "STOPPED"
            or recorded_id != run_id
            or server.get("owner") != owner
        ):
            raise ValueError("HANDOFF_REFUSED: stop the recorded runtime before closing its route")
        if any(
            owner.get(key) != route_owner.get(key)
            for key in ("pid_namespace", "network_namespace", "boot_id")
            if owner.get(key) is not None
        ):
            raise ValueError("HANDOFF_REFUSED: route belongs to a different owner context")
        return
    if not isinstance(run_id, str) or not run_id or not isinstance(owner, dict):
        raise ValueError("Handoff requires the recorded run ID and owner identity")

    context_args = []
    context = os.environ.get("NANOS_CLIENT_CONTEXT", "standalone")
    if context != "standalone":
        context_args = ["--client-context", context]
    command = [sys.executable, os.path.abspath(__file__), "--workspace", workspace,
               *(["--host-dir", host_dir] if host_dir else []), *context_args, "status", "--no-client-inspection"]
    completed = subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", cwd=workspace, timeout=15,
    )
    if completed.returncode:
        raise ValueError("HANDOFF_REFUSED: owner status failed: " + completed.stdout.strip())
    try:
        snapshot = json.loads(completed.stdout)
        server = snapshot["server"]
        session = snapshot["session"]
        session_id = session["id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("HANDOFF_REFUSED: owner status did not return a server identity") from exc
    stopped_status = (
        (argv in (["status"], ["server", "status"]) or argv[:2] in (["server", "start"], ["client", "status"], ["client", "stop"], ["client", "launch-status"], ["client", "reset-launch-failure"]))
        and server.get("state") == "STOPPED"
        and session.get("recorded_id") == run_id
    )
    if argv[:2] == ["server", "start"] and server.get("state") == "RUNNING":
        raise ValueError(
            "HANDOFF_REFUSED: the recorded server is already running; use handoff status or control commands"
        )
    if (server.get("state") != "RUNNING" or session_id != run_id) and not stopped_status:
        raise ValueError(
            f"HANDOFF_REFUSED: expected recorded server {run_id}; observed state={server.get('state')} id={session_id}"
        )
    if server.get("owner") != owner:
        raise ValueError("HANDOFF_REFUSED: recorded owner identity does not match the runtime")
    if not isinstance(route_owner, dict) or any(
        owner.get(key) != route_owner.get(key)
        for key in ("pid_namespace", "network_namespace", "boot_id")
        if owner.get(key) is not None
    ):
        raise ValueError("HANDOFF_REFUSED: route belongs to a different owner context")


def run_session(workspace, input_stream=None, host_dir=None):
    """Keep the namespace alive; EOF/close do not implicitly stop processes."""
    workspace = os.path.abspath(workspace)
    stream = input_stream if input_stream is not None else sys.stdin
    def emit(reply):
        print(json.dumps(reply, ensure_ascii=False), flush=True)

    emit({"event": "ready", "workspace": workspace})
    for line in stream:
        if not line.strip():
            continue
        reply, close = dispatch_session_request(line, workspace, host_dir=host_dir, emit=emit)
        emit(reply)
        if close:
            break


def resolve_command_input(cmd_args, file_path=None, force_lua=False, raw_source=False):
    """Resolves and combines command arguments, optional script file, and stdin input."""
    if file_path and cmd_args and cmd_args[-1] == "-":
        raise ValueError("--file and stdin input cannot be combined")
    if file_path:
        with open(file_path, "r", encoding="utf-8", newline="") as f:
            content = f.read()
        if cmd_args:
            prefix = " ".join(cmd_args).strip()
            command_str = f"{prefix}\n{content}"
        else:
            command_str = content
    elif cmd_args == ["-"] or (cmd_args and cmd_args[-1] == "-"):
        stdin_content = sys.stdin.read()
        if len(cmd_args) > 1:
            prefix = " ".join(cmd_args[:-1]).strip()
            command_str = f"{prefix}\n{stdin_content}"
        else:
            command_str = stdin_content
    elif cmd_args:
        command_str = " ".join(cmd_args)
    else:
        command_str = ""

    if not raw_source and (
        force_lua or (file_path and file_path.lower().endswith(".lua"))):
        has_external_source = file_path or (cmd_args and cmd_args[-1] == "-")
        has_explicit_header = has_external_source and cmd_args != ["-"] and server.LUA_COMMAND_HEADER.match(" ".join(cmd_args))
        if not has_explicit_header:
            command_str = f"lua_run {command_str}"

    if not command_str.strip() or command_str.strip() == "lua_run":
        raise ValueError("command input is empty")
    return command_str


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

def _add_command_reply_options(parser):
    """Machine-readable command reply plus a complete saved failure reply."""
    parser.add_argument(
        "--json",
        dest="json_reply",
        action="store_true",
        help="Print one JSON command reply (human diagnostics stay on stderr)",
    )
    parser.add_argument(
        "--out",
        metavar="PATH",
        help=(
            "Write the complete JSON command reply to PATH (including the "
            "bounded command context on failure)"
        ),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Unified Nanos World Middleware Tooling")
    parser.add_argument("--host-dir", help="Operator-started Windows bridge directory, independent of --workspace")
    parser.add_argument("--workspace", help="Stable server workspace (default: auto-detect)")
    parser.add_argument("--client-context", help="Client ownership context (default: NANOS_CLIENT_CONTEXT or standalone)")
    subparsers = parser.add_subparsers(dest="component", help="Component tool to run")
    host_parser = subparsers.add_parser('host', help='Durable Windows host bridge for sandbox clients')
    host_parser.add_argument('action', choices=['start', 'status', 'stop'])
    host_parser.add_argument('--python-exe', help='Windows Python interpreter')
    host_parser.add_argument('--exe', help='Client executable allowed by the bridge')
    host_parser.add_argument('--repair-stale', action='store_true',
                             help='With start, stop one verified stale host before bootstrap; requires Windows host access')
    status_parser = subparsers.add_parser("status", help="Show unified server, client, session and host status")
    status_parser.add_argument("--no-client-inspection", action="store_true", help="Read client records without Windows process/health inspection")
    session_parser = subparsers.add_parser("session", help="Keep one sandbox invocation alive; accept JSON-line argv/stdin requests")
    session_parser.add_argument("--request-file", help="Append-only JSONL requests inside the workspace")
    session_parser.add_argument("--response-file", help="Append-only JSONL replies inside the workspace")
    session_parser.add_argument("--partial-timeout", type=float, default=30, help="Reject a trailing partial line after this many seconds without growth")
    session_parser.add_argument("--handoff", action="store_true", help="Publish an authenticated owner route for later runner invocations (requires JSONL files)")

    handoff_parser = subparsers.add_parser("handoff", help="Attach to the recorded live owner session for this runtime")
    handoff_parser.add_argument("--timeout", type=float, default=190, help="Wait deadline in seconds (default: 190)")
    handoff_parser.add_argument("--worker-timeout", type=float, default=180, help="Owner command watchdog in seconds (default: 180)")
    handoff_parser.add_argument("argv", nargs=argparse.REMAINDER, help="Runner command after --")

    # --- Server Subcommands ---
    server_parser = subparsers.add_parser("server", help="Server management")
    server_sub = server_parser.add_subparsers(dest="action", help="Server action")
    
    server_start = server_sub.add_parser("start", help="Start NanosWorldServer")
    server_start.add_argument("--timeout", type=int, default=1200, help="Auto-stop timeout in seconds (default: 1200)")
    server_start.add_argument(
        "--max-memory-mb",
        type=int,
        default=1024,
        help="Owned server-tree memory budget in MiB (default: 1024; 0: unlimited)",
    )
    server_start.add_argument("--memory-cgroup-root", help="Operator-delegated cgroup v2 subtree")
    server_start.add_argument("--require-cgroup", action="store_true", help="Refuse launch without a kernel-enforced memory cgroup")
    server_start.add_argument("--offline", action="store_true", help="Enable offline mode (--offline)")
    server_start.add_argument("--exe", type=str, default=None, help="Custom path to server executable or script (NanosWorldServer.sh or NanosWorldServer.exe)")
    server_start.add_argument("--port", "-p", type=int, default=None, help="Server UDP port override (e.g. 7020, passes '--port <port>' to NanosWorldServer)")
    server_start.add_argument("--custom-settings", "--custom_settings", dest="custom_settings", type=str, default=None, help="Custom settings TOML string passed to NanosWorldServer (e.g. 'dev_mode=true, benchmark=true')")
    server_start.add_argument("--extra-args", type=str, default="", help="Extra arbitrary CLI arguments to pass to NanosWorldServer (e.g. '--enable_unsafe_libs --map \"my-map\"')")

    server_exec = server_sub.add_parser("exec", help="Execute server console command")
    server_exec.add_argument("--verbose", action="store_true", help="Show IPC retry diagnostics")
    server_exec.add_argument("cmd", nargs="*", help="Console command to execute")
    server_exec.add_argument("--file", "-f", type=str, default=None, help="Execute commands or Lua code from a file")
    server_exec.add_argument("--lua", "-l", action="store_true", help="Treat input as Lua source (default command: lua_run)")
    server_exec.add_argument("--wait-for", type=str, default=None, help="After executing, wait for this case-insensitive literal substring (not a regex) written after the command checkpoint; source echoes are excluded")
    server_exec.add_argument("--wait-for-file", help="Wait for a completion file to appear or advance its mtime")
    server_exec.add_argument("--wait-for-file-max-age", type=float, help="Maximum age in seconds for the completion file")
    server_exec.add_argument("--timeout", type=int, default=120, help="Timeout in seconds for --wait-for (default: 120)")

    server_cleanup = server_sub.add_parser("cleanup", help="Archive dead runtime state without deleting logs or sources")
    server_cleanup.add_argument("--force", action="store_true", help="Acknowledge inaccessible owner processes are gone after checking the owning host")
    server_cleanup.add_argument("--reason", default="", help="Required reason for forced eviction")

    server_stop = server_sub.add_parser("stop", help="Stop NanosWorldServer")
    server_stop.add_argument("--force", action="store_true", help="Recover a verified untracked server")
    server_stop.add_argument("--kill", action="store_true", help="Terminate immediately without graceful shutdown (combine with --force for recovery)")
    server_stop.add_argument("--stale-session", action="store_true", help="Kill the recorded idle middleware session and clear stale tracking (requires --force and Linux host visibility)")
    server_stop.add_argument("--pid", type=int, help="Explicit verified server PID")
    server_sub.add_parser("status", help="Check NanosWorldServer status")

    # --- Direct Exec Shortcut ---
    exec_parser = subparsers.add_parser("exec", help="Execute server console command")
    exec_parser.add_argument("--verbose", action="store_true", help="Show IPC retry diagnostics")
    exec_parser.add_argument("cmd", nargs="*", help="Console command to execute")
    exec_parser.add_argument("--file", "-f", type=str, default=None, help="Execute commands or Lua code from a file")
    exec_parser.add_argument("--lua", "-l", action="store_true", help="Treat input as Lua source (default command: lua_run)")
    exec_parser.add_argument("--wait-for", type=str, default=None, help="After executing, wait for this case-insensitive literal substring (not a regex) written after the command checkpoint; source echoes are excluded")
    exec_parser.add_argument("--wait-for-file", help="Wait for a completion file to appear or advance its mtime")
    exec_parser.add_argument("--wait-for-file-max-age", type=float, help="Maximum age in seconds for the completion file")
    exec_parser.add_argument("--timeout", type=int, default=120, help="Timeout in seconds for --wait-for (default: 120)")

    for command_parser in (exec_parser, server_exec):
        command_parser.add_argument('--no-fail-fast', dest='fail_fast', action='store_false',
                                    help='Keep waiting through native Lua compile errors from expected fixtures')
        command_parser.add_argument('--require-outcome', dest='required_outcome',
                                    help='Require exactly one structured outcome on the matched --wait-for line, written as outcome=VALUE or JSON "outcome":"VALUE" (order-independent); other or missing outcomes fail (use for structured markers such as PTEST_SESSION_FINISH or COLLIDER_FOCUSED_RESULT; do not use for unstructured testfile/testdir summaries)')
        command_parser.add_argument(
            "--staged",
            type=str,
            default=None,
            help="Execute a package-staged client Lua probe (Packages/<pkg>/Client/... or Shared/...) without inline size limits",
        )
        _add_command_reply_options(command_parser)

    # Lua evaluation always uses the correlated diagnostics route, even for one line.
    for parent in (subparsers, server_sub):
        evaluation = parent.add_parser("eval", help="Evaluate raw Lua source")
        evaluation.add_argument("cmd", nargs="*")
        evaluation.add_argument("--file", "-f")
        evaluation.add_argument(
            "--staged",
            help="Execute a package-staged client Lua probe (Packages/<pkg>/Client/... or Shared/...) without inline size limits",
        )
        evaluation.add_argument("--package", "-p", help="Evaluate in this loaded package environment")
        evaluation.add_argument(
            "--client",
            action="store_const",
            const="all",
            help="Evaluate on all ready clients",
        )
        evaluation.add_argument(
            "--player", dest="client", help="Evaluate on this player ID"
        )
        evaluation.add_argument("--wait-for")
        evaluation.add_argument("--wait-for-file")
        evaluation.add_argument("--wait-for-file-max-age", type=float)
        evaluation.add_argument("--timeout", type=int, default=120)
        evaluation.add_argument("--verbose", action="store_true")
        _add_command_reply_options(evaluation)
        evaluation.set_defaults(lua=True)

    # --- Client Subcommands ---
    client_parser = subparsers.add_parser("client", help="Client management")
    client_sub = client_parser.add_subparsers(dest="action", help="Client action")

    client_eval = client_sub.add_parser("eval", help="Evaluate Lua on ready clients")
    client_eval.add_argument("cmd", nargs="*")
    client_eval.add_argument("--file", "-f")
    client_eval.add_argument(
        "--staged",
        help="Execute a package-staged client Lua probe (Packages/<pkg>/Client/... or Shared/...) without inline size limits",
    )
    client_eval.add_argument("--package", "-p", help="Evaluate in this loaded client package environment")
    client_eval.add_argument("--player", dest="client", default="all")
    client_eval.add_argument("--wait-for")
    client_eval.add_argument("--wait-for-file")
    client_eval.add_argument("--wait-for-file-max-age", type=float)
    client_eval.add_argument("--timeout", type=int, default=120)
    client_eval.add_argument("--verbose", action="store_true")
    _add_command_reply_options(client_eval)
    client_eval.set_defaults(lua=True)

    client_start = client_sub.add_parser("start", help="Start NanosWorld client(s)")
    client_start.add_argument("--connect", type=str, default=None, help="Server address (default: active owned server, otherwise 127.0.0.1:7777)")
    client_start.add_argument("--light", "--lightweight", action="store_true", default=True, help="Enable lightweight mode (-nullrhi -log)")
    client_start.add_argument("--full", action="store_false", dest="light", help="Disable lightweight mode (full graphics)")
    client_start.add_argument("--count", type=int, default=1, help="Number of clients to spawn (default: 1)")
    client_start.add_argument("--timeout", type=int, default=None, help="Auto-stop timeout in seconds (default: 1200 light, 600 full)")
    client_start.add_argument("--exe", type=str, default=None, help="Custom path to NanosWorld.exe")
    client_start.add_argument("--skip-steam-check", action="store_true", help="Bypass Steam preflight for mock/custom environments")
    client_start.add_argument("--extra-args", type=str, default="", help="Extra CLI arguments to pass to NanosWorld client(s) (e.g. '-windowed -ResX=1280 -ResY=720')")

    client_stop = client_sub.add_parser("stop", help="Stop NanosWorld client(s)")
    client_stop.add_argument("--pid", type=int, default=None, help="Specific PID to stop (default: all)")
    client_stop.add_argument(
        "--wait-disconnected",
        action="store_true",
        help="Wait for one new server disconnect event per stopped client",
    )
    client_stop.add_argument(
        "--wait-timeout",
        type=float,
        default=30,
        help="Disconnect wait timeout in seconds (default: 30)",
    )

    client_status = client_sub.add_parser("status", help="Check NanosWorld client status")
    client_status.add_argument("--verbose", action="store_true", help="Show all historical auto-stop notes")

    client_sub.add_parser("launch-status", help="Report a terminal client launch failure that blocks new launches")

    client_launch_reset = client_sub.add_parser("reset-launch-failure", help="Clear a recorded client launch failure after operator recovery")
    client_launch_reset.add_argument("--reason", type=str, default="", help="What changed (for example: restarted Steam)")

    client_cache_clear = client_sub.add_parser("cache-clear", help="Clear a package's client-side cache so deletions sync on next join")
    client_cache_clear.add_argument("--package", type=str, default=None, help="Package name to clear (e.g. collider)")
    client_cache_clear.add_argument("--all", action="store_true", help="Clear the entire client package cache")

    client_output = client_sub.add_parser(
        "output",
        help="Read attributed client probe output (bounded, paged, with per-entry truncation)",
    )
    client_output.add_argument("--player", type=int, default=None, help="Exact client player ID")
    client_output.add_argument("--request-id", dest="request_id", default=None, help="Retained client probe request ID")
    client_output.add_argument("--channel", action="store_true", help="Read the session channel of client output echoes instead of a retained probe")
    client_output.add_argument("--cursor", default=None, help="Continuation cursor (JSON) from a previous page")
    client_output.add_argument("--max-bytes", dest="max_bytes", type=int, default=16384, help="Page size in bytes (default: 16384)")
    client_output.add_argument("--json", action="store_true", help="Print the full page object as JSON")

    # --- Signals Subcommand ---
    signals_parser = subparsers.add_parser("signals", help="Inspect and wait for runtime signals")
    signals_sub = signals_parser.add_subparsers(dest="action", help="Signals action")

    signals_sub.add_parser("status", help="Report current runtime signal state")

    signals_wait = signals_sub.add_parser("wait", help="Wait until runtime signals are satisfied")
    signals_wait.add_argument("--server-started", action="store_true", help="Wait until the server log shows 'Server started!'")
    signals_wait.add_argument("--steam-connected", action="store_true", help="Wait until the server is connected to Steam")
    signals_wait.add_argument("--server-ready", action="store_true", help="Wait until the server is ready (started + Steam, or started in offline mode)")
    signals_wait.add_argument(
        "--client-connected",
        "--player-connected",
        "--client-join",
        "--player-join",
        dest="client_connected",
        action="store_true",
        help="Wait until at least --count clients have connected to the server",
    )
    signals_wait.add_argument(
        "--client-ready",
        "--player-ready",
        dest="client_ready",
        action="store_true",
        help="Wait until at least --count clients are ready (packages loaded + local player available)",
    )
    signals_wait.add_argument(
        "--client-disconnected",
        "--player-disconnected",
        "--client-leave",
        "--player-leave",
        dest="client_disconnected",
        action="store_true",
        help="Wait until all connected clients have disconnected",
    )
    signals_wait.add_argument("--count", type=int, default=1, help="Required number of connected clients (default: 1)")
    signals_wait.add_argument("--timeout", type=int, default=120, help="Timeout in seconds (default: 120)")

    # --- Logs Subcommand ---
    log_parser = subparsers.add_parser("logs", help="Read game logs")
    log_parser.add_argument("--target", choices=["server", "client", "all"], default="server", help="Log target (default: server)")
    log_parser.add_argument("--lines", "--tail", dest="lines", type=int, default=None,
                            help="Number of lines to read (default: 50)")
    log_parser.add_argument("--grep", type=str, default=None, help="Pattern filter")
    log_parser.add_argument("--since", type=str, default=None, help="Only show lines at or after a timestamp (YYYY-MM-DD HH:MM:SS or HH:MM:SS)")
    log_parser.add_argument("--list", action="store_true", help="List log files")
    log_parser.add_argument("--clean", action="store_true", help="Clean up stale log files and watcher logs")
    read_logs.add_session_arguments(log_parser)

    webui_parser = subparsers.add_parser("webui", help="Inspect client WebUIs (middleware package required)")
    webui_sub = webui_parser.add_subparsers(dest="action", required=True)
    for action in sorted(webui.ACTIONS):
        action_parser = webui_sub.add_parser(action)
        action_parser.add_argument("--player", type=int, required=True, help="Server player ID")
        if action != "list":
            action_parser.add_argument("--ui", type=int, required=True, help="WebUI instance ID")
        if action == "eval":
            action_parser.add_argument("--expression", required=True, help="JavaScript expression; promises are awaited")
        action_parser.add_argument("--timeout", type=float, default=15)

    windows_parser = subparsers.add_parser("windows", help="Inspect/capture tracked Windows client windows")
    windows_sub = windows_parser.add_subparsers(dest="action", required=True)
    for action in ("list", "screenshot"):
        action_parser = windows_sub.add_parser(action)
        action_parser.add_argument("--pid", type=int, help="Tracked client game PID")
        action_parser.add_argument("--timeout", type=float, default=15)
        if action == "screenshot":
            action_parser.add_argument("--hwnd", type=lambda value: int(value, 0), help="Window handle from windows list")
            action_parser.add_argument("--kind", choices=["game", "devtools", "any"], default="game",
                                       help="Window kind to select when --hwnd is omitted (default: game)")
            action_parser.add_argument("--no-frame", action="store_false", dest="frame",
                                       help="Capture only the client area, without the native title bar and borders")
            action_parser.add_argument("--output", required=True, help="PNG file path")

    steam_parser = subparsers.add_parser("steam", help="Operator Steam start/restart control (native Windows only)")
    steam_parser.add_argument("steam_action", choices=["status", "start", "restart"], help="Steam action")
    steam_parser.add_argument("--config", help="Middleware JSON config (default: <middleware>/Config.json)")

    args = parser.parse_args(_normalize_argv(argv))
    for name in ("file", "exe", "host_dir"):
        value = getattr(args, name, None)
        if value and value != "-":
            setattr(args, name, os.path.abspath(value))
    if getattr(args, "wait_for_file_max_age", None) is not None and args.wait_for_file_max_age < 0:
        parser.error("--wait-for-file-max-age must be nonnegative")
    try:
        os.chdir(runtime.workspace(args.workspace))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))

    if args.client_context is not None:
        os.environ["NANOS_CLIENT_CONTEXT"] = args.client_context
    try:
        client.client_context()
    except ValueError as exc:
        parser.error(str(exc))

    if args.component == "steam":
        exit_code = steam_control.cli(args.steam_action, config_path=args.config)
        if exit_code:
            sys.exit(exit_code)
        return

    active_runtime = None
    if __name__ == "__main__":
        from standalone import install
        active_runtime = install(host_dir=args.host_dir)

    if args.component == 'host':
        if args.repair_stale and args.action != 'start':
            host_parser.error('--repair-stale requires host start')
        try:
            if args.action == 'start':
                windows_host.start(args.python_exe, args.exe, repair=args.repair_stale)
            elif args.action == 'stop':
                windows_host.request('shutdown', host=windows_host.endpoint(max_age=None))
                print('Windows host bridge stopped; client processes and watchers retain ownership.')
            else:
                host = windows_host.endpoint()
                steam_status = None
                if host is not None:
                    try:
                        steam_status = windows_host.request('steam_status', host=host)
                    except windows_host.HostError as exc:
                        steam_status = {
                            'ok': False,
                            'host_state': {
                                'status': 'unknown',
                                'degraded': None,
                                'reason': (
                                    'The Windows bridge does not provide Steam host status; '
                                    'stop and restart it from an allowed Windows host context '
                                    'to load the current middleware script. ' + str(exc)
                                ),
                            },
                        }
                print(json.dumps({
                    'available': host is not None,
                    'host': {
                        key: value for key, value in (host or {}).items() if key != 'token'
                    },
                    'steam': steam_status,
                }))
                if not windows_host.available():
                    sys.exit(1)
        except windows_host.HostError as exc:
            print(f'CLIENT_HOST_UNAVAILABLE: {exc}')
            sys.exit(1)
        return

    if args.component == "status":
        if active_runtime is None:
            from standalone import install

            active_runtime = install(host_dir=args.host_dir)
        snapshot = active_runtime.status_snapshot(inspect_clients=False) if args.no_client_inspection else active_runtime.status_snapshot()
        print(json.dumps(snapshot, indent=2, ensure_ascii=False))
        return

    if args.component == "session":
        if args.handoff and not (args.request_file and args.response_file):
            session_parser.error("--handoff requires --request-file and --response-file")
        if bool(args.request_file) != bool(args.response_file):
            session_parser.error("--request-file and --response-file must be supplied together")
        if args.request_file:
            import session_transport
            try:
                session_transport.run_file_session(os.getcwd(), args.request_file, args.response_file,
                                                   partial(dispatch_session_request, host_dir=args.host_dir) if args.host_dir else dispatch_session_request, args.partial_timeout,
                                                   handoff_route=Path(".logs") / (Path("standalone") if client.client_context() == "standalone" else Path("contexts") / client.client_context()) / "session_route.json" if args.handoff else None,
                                                   context=client.client_context())
            except (OSError, RuntimeError, ValueError) as exc:
                session_parser.error(str(exc))
        else:
            run_session(os.getcwd(), host_dir=args.host_dir)
        return

    if args.component == "handoff":
        import session_handoff

        command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        try:
            reply = session_handoff.request(
                os.getcwd(), client.client_context(), command,
                timeout=args.timeout, worker_timeout=args.worker_timeout,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"HANDOFF_UNAVAILABLE: {exc}", file=sys.stderr)
            sys.exit(1)
        print(reply["output"], end="")
        sys.exit(reply["exit_code"])

    if args.component in ("webui", "windows"):
        try:
            if args.component == "webui":
                reply = webui.request(args.action, args.player, getattr(args, "ui", None),
                                      getattr(args, "expression", ""), args.timeout)
            elif args.action == "list":
                reply = {"ok": True, "result": window_capture.list_windows(args.pid, args.timeout)}
            else:
                reply = {"ok": True, "result": window_capture.capture_window(
                    args.output, args.pid, args.hwnd, args.kind, args.timeout, frame=args.frame)}
        except (ValueError, RuntimeError, OSError) as exc:
            reply = {"ok": False, "error": str(exc)}
        print(json.dumps(reply, ensure_ascii=False))
        if not reply.get("ok"):
            sys.exit(1)
        return

    is_eval = (
        args.component == "eval"
        or getattr(args, "action", None) == "eval"
        and args.component in ("server", "client")
    )
    if is_eval:
        try:
            staged = getattr(args, "staged", None)
            target = args.client
            if (
                target is not None
                and target != "all"
                and (not str(target).isdigit() or int(target) < 1)
            ):
                raise ValueError("Client target must be a positive player ID or all")
            if staged is not None:
                if args.file or args.cmd:
                    raise ValueError(
                        "--staged cannot be combined with --file or inline code"
                    )
                if target is None:
                    raise ValueError(
                        "--staged requires --client or --player (or use 'client eval --staged')"
                    )
                command = "client_lua_run " + str(target)
            else:
                source = resolve_command_input(
                    args.cmd, file_path=args.file, raw_source=True
                )
                command = (
                    "client_lua_run " + str(target) + " "
                    if target is not None
                    else "lua_run "
                ) + source
            if args.wait_for and args.wait_for_file:
                raise ValueError("Choose --wait-for or --wait-for-file")
            if args.wait_for_file_max_age is not None and not args.wait_for_file:
                raise ValueError("--wait-for-file-max-age requires --wait-for-file")
        except (OSError, UnicodeError, ValueError) as error:
            parser.error(str(error))
        if not server.execute_command(
            command,
            wait_for=args.wait_for,
            wait_timeout=args.timeout,
            wait_for_file=args.wait_for_file,
            wait_for_file_max_age=args.wait_for_file_max_age,
            verbose=args.verbose,
            **({"package": args.package} if args.package is not None else {}),
            **({"staged_probe": staged} if staged is not None else {}),
            **({"as_json": True} if getattr(args, "json_reply", False) else {}),
            **({"out": args.out} if getattr(args, "out", None) else {}),
        ):
            sys.exit(1)
        return

    if args.component == "server":
        if args.action == "start":
            started = server.start_server(
                timeout=args.timeout,
                offline=args.offline,
                exe_path=args.exe,
                port=args.port,
                custom_settings=args.custom_settings,
                extra_args=args.extra_args,
                max_memory_mb=args.max_memory_mb,
                memory_cgroup_root=args.memory_cgroup_root,
                require_cgroup=args.require_cgroup,
            )
            if not started:
                sys.exit(1)
        elif args.action == "exec":
            staged = getattr(args, "staged", None)
            if not args.cmd and not getattr(args, "file", None) and staged is None:
                server_exec.error("the following arguments are required: cmd (or --file / --staged)")
            if staged is not None:
                if getattr(args, "file", None):
                    server_exec.error("--staged cannot be combined with --file")
                if args.lua:
                    server_exec.error("--staged cannot be combined with --lua")
                cmd_str = " ".join(args.cmd).strip() if args.cmd else "client_lua_run all"
            else:
                try:
                    cmd_str = resolve_command_input(args.cmd, file_path=args.file, force_lua=args.lua)
                except (OSError, UnicodeError, ValueError) as error:
                    server_exec.error(str(error))
            execute_options = {"wait_for": args.wait_for, "wait_timeout": args.timeout}
            if staged is not None:
                execute_options["staged_probe"] = staged
            if not args.fail_fast:
                execute_options["fail_fast"] = False
            if args.required_outcome is not None:
                if not args.wait_for:
                    server_exec.error("--require-outcome requires --wait-for")
                execute_options["required_outcome"] = args.required_outcome
            if args.verbose:
                execute_options["verbose"] = True
            if getattr(args, "json_reply", False):
                execute_options["as_json"] = True
            if getattr(args, "out", None):
                execute_options["out"] = args.out
            if args.wait_for_file:
                execute_options.update(wait_for_file=args.wait_for_file, wait_for_file_max_age=args.wait_for_file_max_age)
            if args.wait_for_file_max_age is not None and not args.wait_for_file:
                server_exec.error("--wait-for-file-max-age requires --wait-for-file")
            if args.wait_for and args.wait_for_file:
                server_exec.error("Choose --wait-for or --wait-for-file")
            if not server.execute_command(cmd_str, **execute_options):
                sys.exit(1)
        elif args.action == "cleanup":
            try:
                if active_runtime is None:
                    from standalone import install
                    active_runtime = install(host_dir=args.host_dir)
                print(json.dumps(active_runtime.clean_stale_state(force=args.force, reason=args.reason)))
            except Exception as error:
                print(f"Error: {error}")
                sys.exit(1)
        elif args.action == "stop":
            if not server.stop_server(force=args.force, target_pid=args.pid, kill=args.kill, stale_session=args.stale_session):
                sys.exit(1)
            signals.collect_signals()
        elif args.action == "status":
            server.server_status()
        else:
            server_parser.print_help()

    elif args.component == "exec":
        staged = getattr(args, "staged", None)
        if not args.cmd and not getattr(args, "file", None) and staged is None:
            exec_parser.error("the following arguments are required: cmd (or --file / --staged)")
        if staged is not None:
            if getattr(args, "file", None):
                exec_parser.error("--staged cannot be combined with --file")
            if args.lua:
                exec_parser.error("--staged cannot be combined with --lua")
            cmd_str = " ".join(args.cmd).strip() if args.cmd else "client_lua_run all"
        else:
            try:
                cmd_str = resolve_command_input(args.cmd, file_path=args.file, force_lua=args.lua)
            except (OSError, UnicodeError, ValueError) as error:
                exec_parser.error(str(error))
        execute_options = {"wait_for": args.wait_for, "wait_timeout": args.timeout}
        if staged is not None:
            execute_options["staged_probe"] = staged
        if not args.fail_fast:
            execute_options["fail_fast"] = False
        if args.required_outcome is not None:
            if not args.wait_for:
                exec_parser.error("--require-outcome requires --wait-for")
            execute_options["required_outcome"] = args.required_outcome
        if args.verbose:
            execute_options["verbose"] = True
        if getattr(args, "json_reply", False):
            execute_options["as_json"] = True
        if getattr(args, "out", None):
            execute_options["out"] = args.out
        if args.wait_for_file:
            execute_options.update(wait_for_file=args.wait_for_file, wait_for_file_max_age=args.wait_for_file_max_age)
        if args.wait_for_file_max_age is not None and not args.wait_for_file:
            exec_parser.error("--wait-for-file-max-age requires --wait-for-file")
        if args.wait_for and args.wait_for_file:
            exec_parser.error("Choose --wait-for or --wait-for-file")
        if not server.execute_command(cmd_str, **execute_options):
            sys.exit(1)

    elif args.component == "client":
        if args.action == "start":
            if not client.start_client(
                connect=args.connect,
                light=args.light,
                count=args.count,
                client_path=args.exe,
                timeout=args.timeout,
                extra_args=args.extra_args,
                skip_steam_check=args.skip_steam_check,
            ):
                sys.exit(1)
        elif args.action == "stop":
            if not client.stop_clients(
                target_pid=args.pid,
                wait_disconnected=args.wait_disconnected,
                wait_timeout=args.wait_timeout,
            ):
                sys.exit(1)
            signals.collect_signals()
        elif args.action == "status":
            client.client_status(verbose=args.verbose)
        elif args.action == "launch-status":
            if not client.client_launch_status():
                sys.exit(1)
        elif args.action == "reset-launch-failure":
            if not client.reset_launch_failure(reason=args.reason):
                sys.exit(1)
        elif args.action == "output":
            if not client.client_output(
                player=args.player,
                request_id=args.request_id,
                channel=args.channel,
                cursor=args.cursor,
                max_bytes=args.max_bytes,
                as_json=args.json,
            ):
                sys.exit(1)
        elif args.action == "cache-clear":
            if not client.clear_client_cache(package_name=args.package, all_packages=args.all):
                sys.exit(1)
        else:
            client_parser.print_help()

    elif args.component == "signals":
        if args.action == "status":
            signals.print_status()
        elif args.action == "wait":
            wait_flags = {
                "server_started": args.server_started,
                "steam_connected": args.steam_connected,
                "server_ready": args.server_ready,
                "client_connected": args.client_connected,
                "client_ready": args.client_ready,
                "client_disconnected": args.client_disconnected,
            }
            sys.exit(signals.wait_for(wait_flags, args.count, args.timeout))
        else:
            signals_parser.print_help()

    elif args.component == "logs":
        try:
            markers = read_logs.session_options(args)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log_parser.error(str(exc))
        if markers is not None:
            codes = []
            for target in (["server", "client"] if args.target == "all" else [args.target]):
                lookup = read_logs.get_server_log_path if target == "server" else read_logs.get_client_log_path
                path, _ = lookup()
                try:
                    codes.append(read_logs.read_session_file(path, args.session_id, markers, target=target, output=args.output))
                except (OSError, ValueError) as exc:
                    print(str(exc), file=sys.stderr)
                    codes.append(1)
            sys.exit(max(codes))
        if not server.find_running_server_pids():
            print("Instance: " + runtime.unavailable_message())
        if args.clean:
            read_logs.clean_logs()
        elif args.list:
            print("=== Server Log ===")
            server_log, s_status = read_logs.get_server_log_path()
            if server_log and os.path.exists(server_log):
                print(f"  - {server_log} ({os.path.getsize(server_log)} bytes, status: {s_status})")
            else:
                print("  - (Server log does not exist)")
            print("\n=== Client Logs ===")
            read_logs.list_client_logs()
        else:
            if args.target in ["server", "all"]:
                server_log, status = read_logs.get_server_log_path()
                print(f"\n[SERVER LOG] Status: {status}, Path: {server_log}")
                if server_log:
                    read_logs.read_log_file(server_log, lines=50 if args.lines is None else args.lines, grep_pattern=args.grep, since=args.since)
            if args.target in ["client", "all"]:
                client_log, status = read_logs.get_client_log_path()
                print(f"\n[CLIENT LOG] Status: {status}, Path: {client_log}")
                if client_log:
                    read_logs.read_log_file(client_log, lines=50 if args.lines is None else args.lines, grep_pattern=args.grep, since=args.since, target="client")
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
