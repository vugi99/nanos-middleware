"""Compatibility adapter: runner commands use one explicit local runtime context."""

import json
import os
import platform
import shlex
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nanos_middleware import ClientLaunchError, Runtime, RuntimeContext
from nanos_middleware import RuntimeError as MiddlewareRuntimeError
from nanos_middleware.client_launch import RECOVERY_COMMAND
from nanos_middleware.server_diagnostics import (
    execution_context,
    server_diagnostics,
)

DEFAULT_CLIENT_CONNECT = "127.0.0.1:7777"
COMMAND_FAILURE_SCHEMA_VERSION = 1
SUMMARY_OUTPUT_LINES = 20
SUMMARY_LINE_CHARS = 240


def _command_failure_message(error):
    """The human part of a command error, without the JSON context suffix."""
    message = getattr(error, "_command_context_message", None)
    if message is None:
        message = str(error)
        if "; command context: " in message:
            message = message.split("; command context: ", 1)[0]
    return message


def command_failure_reply(error, *, command=None):
    """Build the complete, machine-readable failure reply for one command.

    The reply mirrors Runtime's first-class fields (`command_context` and the
    exception attributes) instead of asking callers to unescape a JSON string
    embedded in `error.message`. The bounded tail is retained in full here; only
    the terminal summary is shortened.
    """
    context = getattr(error, "command_context", None)
    context = dict(context) if isinstance(context, dict) else {}
    code = getattr(error, "code", None) or context.get("code") or type(error).__name__
    reply_error = {
        "type": type(error).__name__,
        "code": code,
        "message": _command_failure_message(error),
        "command": context.get("command", command),
        "pattern": context.get("pattern"),
    }
    for key in (
        "output",
        "log_path",
        "run_id",
        "request_id",
        "checkpoint",
        "truncated_before",
        "closest_lines",
        "matched_line",
        "diagnosis",
        "wait_semantics",
        "hint",
        "excluded_echo_lines",
        "echo_match_lines",
        "scanned_lines",
        "completion_observed",
        "completion_status",
        "completion_ok",
        "completion_id",
        "command_completed_without_marker",
        "transport",
        "wait_window",
        "unavailable",
        "client_diagnostics",
    ):
        if key in context and context[key] is not None:
            reply_error[key] = context[key]
    reply_error["command_context"] = context
    return {
        "schema_version": COMMAND_FAILURE_SCHEMA_VERSION,
        "ok": False,
        "kind": "command_failure",
        "error": reply_error,
        "exit_code": 1,
    }


def _summary_lines(text, limit=SUMMARY_OUTPUT_LINES):
    """Bounded readable tail; the complete text stays in the saved reply."""
    lines = [line[:SUMMARY_LINE_CHARS] for line in str(text).splitlines()]
    if len(lines) > limit:
        omitted = len(lines) - limit
        return [f"... ({omitted} earlier line(s) omitted)"] + lines[-limit:]
    return lines


def print_command_failure_summary(reply, *, out=None):
    """Print a bounded operator summary; never the whole embedded JSON."""
    failure = reply["error"]
    message = str(failure.get("message", ""))
    code = str(failure.get("code", "COMMAND_FAILURE"))
    if message.startswith(code + ": "):
        message = message[len(code) + 2 :]
    print(f"Error: {code}: {message}")
    for label, key in (
        ("command", "command"),
        ("pattern", "pattern"),
        ("transport", "transport"),
        ("run_id", "run_id"),
        ("request_id", "request_id"),
        ("log", "log_path"),
        ("unavailable", "unavailable"),
    ):
        value = failure.get(key)
        if value not in (None, ""):
            if key == "pattern":
                value = repr(value)
            print(f"  {label}: {value}")
    checkpoint = failure.get("checkpoint")
    if isinstance(checkpoint, dict):
        print(
            "  checkpoint: run_id="
            + str(checkpoint.get("run_id"))
            + " offset="
            + str(checkpoint.get("offset"))
            + " inode="
            + str(checkpoint.get("inode"))
        )
    if failure.get("truncated_before") is not None:
        print(f"  truncated_before: {failure.get('truncated_before')}")
    semantics = failure.get("wait_semantics")
    if semantics:
        print(f"  wait semantics: {semantics}")
    diagnosis = failure.get("diagnosis")
    if failure.get("command_completed_without_marker"):
        print(
            "  command completed: yes; the requested semantic marker was not "
            "emitted after the command checkpoint"
        )
    elif diagnosis == "source_echo_only":
        print(
            "  diagnosis: the pattern appears only in excluded echo/source "
            "lines, not in command output"
        )
    elif diagnosis == "console_command_rejected":
        print("  diagnosis: the console rejected the command")
    elif diagnosis == "completion_missing":
        print("  diagnosis: the correlated COMMAND_END completion was not observed")
    elif diagnosis == "marker_missing":
        print("  diagnosis: no matching line was written after the checkpoint")
    matched = failure.get("matched_line")
    if matched:
        print(f"  matched line: {matched}")
    closest = failure.get("closest_lines") or []
    if closest:
        print("  closest lines:")
        for line in closest:
            print(f"    {line}")
    output = failure.get("output")
    if output:
        print("  output tail (bounded):")
        for line in _summary_lines(output):
            print(f"    {line}")
    hint = failure.get("hint")
    if hint:
        print(f"  hint: {hint}")
    if out:
        print(f"  complete failure reply: {out}")


def save_reply(path, reply):
    """Write the complete failure reply, creating its parent directory."""
    target = Path(path).expanduser()
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(reply, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return target


def print_exception(error, label="Error"):
    """Print an operator error plus Python exception notes.

    Plain `print(error)` hides `__notes__`, which is where launch attribution
    diagnostics (including host-wide but unattributed Steam exhaustion) live.
    """
    evidence = getattr(error, "evidence", None)
    if isinstance(error, ClientLaunchError) and isinstance(evidence, dict):
        print(
            f"{label}: {evidence.get('code', 'CLIENT_LAUNCH_FAILED')} "
            f"({evidence.get('reason', 'client_launch_failed')})"
        )
        for field, key in (
            ("run_id", "run_id"),
            ("log", "log"),
            ("matched", "matched"),
            ("recovery", "recovery"),
        ):
            value = evidence.get(key)
            if value not in (None, "", []):
                if field == "log" and isinstance(value, dict):
                    value = value.get("path")
                elif field == "matched" and isinstance(value, list):
                    value = " | ".join(str(line) for line in value)
                print(f"  {field}: {value}")
        print(f"  after recovery: {RECOVERY_COMMAND}")
    else:
        print(f"{label}: {error}")
    for note in getattr(error, "__notes__", []):
        print(f"{label} note: {note}")


def report_client_truncation(result):
    """Make per-entry client truncation visible on the operator's terminal.

    The composite reply already carries a truncation flag; without this notice a
    cut client entry was only discoverable by reading the raw report JSON.
    """
    document = result.get("client_output") or {}
    truncation = document.get("truncation") or {}
    if not truncation.get("any"):
        return
    print(f"[client output] {truncation.get('detail')}", file=sys.stderr)
    cut = [
        entry
        for entry in document.get("entries") or []
        if (entry.get("client") or {}).get("player") is not None
        and entry.get("truncated") is not False
    ]
    for entry in cut:
        player = entry["client"]["player"]
        state = (
            "truncated" if entry.get("truncated") is True else "not provably complete"
        )
        print(
            f"[client output] player {player}: {state} "
            f"({entry.get('truncation_evidence')}); page the retained result with "
            f"'client output --player {player}'",
            file=sys.stderr,
        )


def report_result_diagnostics(result):
    """Surface compile/truncation and unexecuted-probe verdicts on stderr.

    The correlated result already carries both verdicts (`input_diagnostic` for
    a rejected source, `probe` for a callable that was never called). Without
    this notice an operator only sees the raw engine output, which is how a
    truncated payload was mistaken for bad Lua.
    """
    staged = result.get("staged_source") or {}
    if staged.get("path") and staged.get("digest"):
        print(
            f"[staged source] {staged['path']} ({staged.get('bytes')} bytes, "
            f"{staged['digest']}, {staged.get('digest_source', 'server_staged_file')}; "
            "reload the package if edited since client load)",
            file=sys.stderr,
        )
    input_diagnostic = result.get("input_diagnostic") or {}
    if input_diagnostic.get("message"):
        print(f"[input diagnostic] {input_diagnostic['message']}", file=sys.stderr)
    probe = result.get("probe") or {}
    if probe.get("message"):
        print(f"[probe] {probe['message']}", file=sys.stderr)


def resolve_client_connect(connect, runtime):
    """Use the live standalone-owned server when no endpoint was supplied."""
    if connect is not None:
        return connect

    record = runtime.owned_server()
    if record and runtime.process_status(record) == "alive":
        try:
            port = int(record.get("port"))
        except (TypeError, ValueError):
            port = 0
        if 1 <= port <= 65535:
            return f"127.0.0.1:{port}"

    return DEFAULT_CLIENT_CONNECT


def runtime_status_snapshot(runtime, root, context_name, *, inspect_clients=True):
    """Return one machine-readable view of the active standalone runtime."""
    server_record = runtime.owned_server()
    server_process = runtime.process_status(server_record) if server_record else "dead"
    server_status = {
        **server_diagnostics(root, server_record, server_process),
        "context": server_record.get("context") if server_record else None,
        "owner": server_record.get("owner") if server_record else None,
        "pid": server_record.get("pid") if server_record else None,
        "udp_port": server_record.get("port") if server_record else None,
        "auto_stop_in_seconds": None,
        "memory": None,
    }
    if server_record:
        timeout = server_record.get("timeout")
        spawn_time = server_record.get("spawn_time")
        if timeout and spawn_time is not None and server_process == "alive":
            server_status["auto_stop_in_seconds"] = max(
                0, int(spawn_time + timeout - time.time())
            )
        memory = server_record.get("memory")
        if memory:
            server_status["memory"] = {
                "limit_mb": memory.get("limit_mb"),
                "rss_bytes": memory.get("rss_bytes"),
                "backend": memory.get("backend"),
                "cgroup_bytes": memory.get("cgroup_bytes"),
                "cgroup_peak_bytes": memory.get("cgroup_peak_bytes"),
                "diagnostic": server_record.get("memory_diagnostic"),
            }

    client_records = (
        runtime.owned_clients() if inspect_clients else runtime.recorded_clients()
    )
    client_processes = [
        {
            "pid": record.get("pid"),
            "state": {
                "alive": "RUNNING",
                "dead": "STOPPED",
                "unknown": "UNKNOWN",
            }.get(runtime.process_status(record), "UNKNOWN")
            if inspect_clients
            else "UNVERIFIED",
            "connect": record.get("connect"),
        }
        for record in client_records
    ]
    client_states = [entry["state"] for entry in client_processes]
    clients_state = (
        "RUNNING"
        if "RUNNING" in client_states
        else "UNKNOWN"
        if any(state in ("UNKNOWN", "UNVERIFIED") for state in client_states)
        else "STOPPED"
    )
    signal_state = runtime.signals(include_client_health=False)
    connected = int(signal_state.get("clients_connected", 0))
    ready = int(signal_state.get("clients_ready", 0))

    import windows_host

    bridge_dir = getattr(getattr(runtime, "context", None), "windows_host_dir", None)
    recorded_bridges = {
        entry.get("windows_host_dir")
        for entry in client_records
        if entry.get("windows_host_dir")
    }
    if bridge_dir is None and len(recorded_bridges) == 1:
        bridge_dir = Path(next(iter(recorded_bridges)))
    if bridge_dir:
        try:
            bridge = json.loads((bridge_dir / "host.json").read_text())
            if (
                not bridge.get("token")
                or not 0 <= time.time() - bridge["heartbeat"] < 5
            ):
                bridge = None
        except (OSError, ValueError, KeyError, TypeError):
            bridge = None
    else:
        bridge = windows_host.endpoint()
    if bridge:
        bridge_status = {key: value for key, value in bridge.items() if key != "token"}
        bridge_status["available"] = True
    else:
        bridge_status = {"available": False}
    try:
        pid_namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        pid_namespace = None
    active_server = server_process == "alive"
    return {
        "server": {
            **server_status,
            "memory_failure": server_record.get("memory_failure")
            if server_record
            else None,
        },
        "clients": {
            "state": clients_state,
            "processes": client_processes,
            "health_errors": runtime.client_health() if inspect_clients else [],
            "inspection": "performed" if inspect_clients else "skipped",
            "connected_count": connected,
            "ready_count": ready,
            "ready": connected > 0 and ready >= connected,
        },
        "session": {
            "active": active_server,
            "id": server_record.get("run_id") if active_server else None,
            "client_context": context_name,
            "state_dir": str(
                Path(root)
                / ".logs"
                / (
                    "standalone"
                    if context_name == "standalone"
                    else "contexts/" + context_name
                )
            ),
            "execution_context": execution_context(),
            "recorded_id": server_record.get("run_id") if server_record else None,
        },
        "host": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "pid": os.getpid(),
            "pid_namespace": pid_namespace,
            "workspace": str(root),
            "windows_bridge": bridge_status,
        },
    }


def install(host_dir=None):
    import client
    import read_logs
    import server
    import signals
    import webui

    # Standalone state is deliberately separate from manager records.
    root = Path.cwd()
    context_name = client.client_context()
    state_dir = (
        root
        / ".logs"
        / ("standalone" if context_name == "standalone" else "contexts/" + context_name)
    )
    bridge_dir = (
        Path(host_dir).resolve()
        if host_dir
        else (
            root / ".logs/windows-host"
            if (root / ".logs/windows-host/host.json").is_file()
            else None
        )
    )

    def recovery(record):
        record = record or {}
        command = shlex.join(
            [
                sys.executable,
                str(Path(__file__).with_name("runner.py")),
                "--workspace",
                str(root),
                "--client-context",
                context_name,
            ]
        )
        durable = shlex.join(
            [
                sys.executable,
                str(Path(__file__).with_name("durable_session.py")),
                "--workspace",
                str(root),
            ]
        )
        # Select only public context fields; records may contain private IPC credentials.
        owner = {
            key: record.get("owner", {}).get(key)
            for key in ("launcher_pid", "pid_namespace", "network_namespace", "boot_id")
        }
        return (
            "Explicit runtime: --stale-session is not applicable; no retained control session is recorded. "
            f"State preserved at {state_dir}; runtime={record.get('run_id')}; owner={owner}. "
            "If you retained the launching runner session handle, send "
            '\'{"argv":["server","status"]}\' then \'{"argv":["server","stop"]}\' through that handle. '
            f"If this runtime was launched through a configured durable host session, check `{durable} status` "
            f"and use `{durable} request -- --client-context {shlex.quote(context_name)} server stop`. "
            "Otherwise inspect from the recorded owning host/PID namespace, "
            f"run `{command} server status`, then `{command} server stop`, then status again. "
            "Starting a new session cannot attach to the inaccessible owner; middleware preserves state."
        )

    class LazyRuntime:
        def __init__(self):
            self.value = None

        def __getattr__(self, name):
            if self.value is None:
                self.value = Runtime(
                    RuntimeContext(root, state_dir, windows_host_dir=bridge_dir)
                )
            return getattr(self.value, name)

    runtime = LazyRuntime()

    def start(
        timeout=1200,
        offline=False,
        exe_path=None,
        port=None,
        custom_settings=None,
        extra_args="",
        max_memory_mb=1024,
        memory_cgroup_root=None,
        require_cgroup=False,
    ):
        try:
            from nanos_middleware.memory import validate_limit

            validate_limit(max_memory_mb)
            previous = runtime.owned_server()
            if previous and runtime.process_status(previous) != "alive":
                diagnostic = server_diagnostics(
                    root, previous, runtime.process_status(previous)
                )
                if diagnostic["state"] == "INACCESSIBLE":
                    raise ValueError(
                        "Prior server is inaccessible from this execution context; "
                        "inspect through the retained session or owning host. "
                        f"State preserved at {runtime.context.state_dir}; "
                        f"session={previous.get('run_id')}; owner={previous.get('owner')}; "
                        f"execution={execution_context()}; "
                        f"conflicts={diagnostic['port_conflicts']}"
                    )
            runtime.stop_server()
            exe = Path(server.to_wsl_path(exe_path)) if exe_path else None
            launch_runtime = Runtime(
                RuntimeContext(
                    root,
                    runtime.context.state_dir,
                    server_executable=exe,
                    memory_cgroup_root=memory_cgroup_root,
                    require_cgroup=require_cgroup,
                )
            )
            record = launch_runtime.start_server(
                offline, timeout, port, extra_args, custom_settings, max_memory_mb
            )
            print("Memory: " + json.dumps(record["memory"]))
            if record.get("memory_diagnostic"):
                print("Warning: " + record["memory_diagnostic"])
            print(f"Started owned server PID {record['pid']} (timeout {timeout}s)")
            return True
        except Exception as exc:
            print_exception(exc)
            return False

    def stop(force=False, target_pid=None, kill=False, stale_session=False):
        try:
            if stale_session:
                raise ValueError(recovery(runtime.owned_server()))
            record = runtime.owned_server()
            if target_pid is not None and (
                not record or record.get("pid") != target_pid
            ):
                raise ValueError("PID is not owned by this standalone context")
            try:
                runtime.stop_server(kill=kill)
            except Exception as exc:
                if record and runtime.process_status(record) == "unknown":
                    raise ValueError(f"{exc}. {recovery(record)}") from exc
                raise
            print("Owned standalone server stopped.")
            return True
        except Exception as exc:
            print_exception(exc)
            return False

    def execute(
        command_str,
        wait_for=None,
        wait_timeout=120,
        ipc_timeout=5,
        wait_for_file=None,
        wait_for_file_max_age=None,
        verbose=False,
        fail_fast=True,
        required_outcome=None,
        package=None,
        staged_probe=None,
        as_json=False,
        out=None,
    ):
        cursor = None
        result = None
        try:
            if wait_for and wait_for_file:
                raise ValueError("Choose --wait-for or --wait-for-file")
            if required_outcome is not None and not wait_for:
                raise ValueError("required_outcome requires --wait-for")
            initial_stamp = (
                read_logs.file_stamp(wait_for_file) if wait_for_file else None
            )
            from nanos_middleware.commands import diagnostic_request

            is_diagnostic = (
                staged_probe is not None
                or diagnostic_request(command_str, package=package) is not None
            )
            if is_diagnostic:
                result = runtime.execute_report(
                    command_str,
                    wait_for=wait_for,
                    timeout=wait_timeout,
                    verbose=verbose,
                    fail_fast=fail_fast,
                    required_outcome=required_outcome,
                    package=package,
                    staged_probe=staged_probe,
                )
                cursor = result["cursor"]
                report_client_truncation(result)
                report_result_diagnostics(result)
                if result["status"] == "failed":
                    failed = {
                        "schema_version": COMMAND_FAILURE_SCHEMA_VERSION,
                        "ok": False,
                        "kind": "command_reply",
                        "command": command_str,
                        "cursor": cursor,
                        "status": "failed",
                        "report": result.get("report"),
                        "output": result.get("output"),
                        "request_id": result.get("request_id"),
                        "transport": result.get("transport"),
                        "completion": result.get("completion"),
                        "exit_code": 1,
                    }
                    for key in ("staged_source", "truncated", "incomplete"):
                        if key in result:
                            failed[key] = result[key]
                    if out:
                        failed["saved_to"] = str(Path(out).expanduser())
                        save_reply(out, failed)
                    if as_json:
                        print(json.dumps(failed, ensure_ascii=False))
                    else:
                        print(result["output"])
                    return False
            else:
                cursor = runtime.execute(command_str, verbose=verbose)
            if wait_for and not is_diagnostic:
                runtime.wait(
                    "pattern",
                    cursor=cursor,
                    timeout=wait_timeout,
                    pattern=wait_for,
                    fail_fast=fail_fast,
                    required_outcome=required_outcome,
                    command=command_str,
                    transport="console",
                )
            elif wait_for_file:
                from nanos_middleware.commands import (
                    compilation_failure,
                    compile_diagnostic,
                    echoed_source,
                )

                deadline = time.monotonic() + wait_timeout
                while True:
                    window = runtime.logs(cursor) if fail_fast else ""
                    error = compilation_failure(window) if fail_fast else None
                    if error:
                        echoed = echoed_source(window)
                        diagnostic = compile_diagnostic(
                            error,
                            received=len(echoed.encode("utf-8")) if echoed else None,
                        )
                        raise RuntimeError(
                            "LUA_COMPILE_ERROR (observed after command): "
                            + error
                            + "; diagnosis: "
                            + diagnostic["message"]
                        )
                    record = runtime.owned_server()
                    if record and record.get("memory_failure"):
                        raise RuntimeError(
                            "SERVER_MEMORY_LIMIT_EXCEEDED: "
                            + str(record["memory_failure"])
                        )
                    matched, filename = read_logs.wait_for_file(
                        wait_for_file, 0, initial_stamp, wait_for_file_max_age
                    )
                    if matched or time.monotonic() >= deadline:
                        break
                    if runtime.process_status(record) != "alive":
                        raise RuntimeError(
                            "Target server exited while waiting for completion file"
                        )
                    time.sleep(min(0.1, max(0, deadline - time.monotonic())))
                if not matched:
                    raise TimeoutError(
                        f"Timed out waiting for completion file: {wait_for_file}"
                    )
                notice = f"[wait-for-file] File created/updated: {filename}"
                print(notice, file=sys.stderr if as_json else sys.stdout)
            else:
                # Bound waiting for actual output rather than boot-time sleeps.
                deadline = time.monotonic() + 1
                while not runtime.logs(cursor) and time.monotonic() < deadline:
                    if runtime.process_status(runtime.owned_server()) != "alive":
                        break
                    time.sleep(0.02)
            output_text = runtime.logs(cursor) or f"[Command sent: {command_str}]"
            if as_json:
                success = {
                    "schema_version": COMMAND_FAILURE_SCHEMA_VERSION,
                    "ok": True,
                    "kind": "command_reply",
                    "command": command_str,
                    "cursor": cursor,
                    "status": (result or {}).get("status", "observed"),
                    "output": output_text,
                    "exit_code": 0,
                }
                if result is not None:
                    for key in (
                        "report",
                        "wait",
                        "completion",
                        "request_id",
                        "transport",
                        "client_output",
                        "input_diagnostic",
                        "staged_source",
                        "truncated",
                        "probe",
                        "incomplete",
                    ):
                        if key in result:
                            success[key] = result[key]
                    if result.get("output"):
                        success["output"] = result["output"]
                if out:
                    success["saved_to"] = str(Path(out).expanduser())
                    save_reply(out, success)
                print(json.dumps(success, ensure_ascii=False))
            else:
                print(output_text)
            return True
        except Exception as exc:
            reply = command_failure_reply(exc, command=command_str)
            if out:
                reply["saved_to"] = str(Path(out).expanduser())
                try:
                    save_reply(out, reply)
                except OSError as save_error:
                    print(
                        f"Error: could not save failure reply: {save_error}",
                        file=sys.stderr,
                    )
            if as_json:
                print(json.dumps(reply, ensure_ascii=False))
            else:
                print_command_failure_summary(reply, out=out)
                context = getattr(exc, "command_context", None)
                if cursor and not (isinstance(context, dict) and context.get("output")):
                    try:
                        tail = runtime.logs(cursor)
                    except Exception:
                        tail = ""
                    if tail:
                        print("Log output after command issue:")
                        for line in _summary_lines(tail):
                            print(line)
            return False

    def status():
        record = runtime.owned_server()
        state = runtime.process_status(record) if record else "dead"
        diagnostic = server_diagnostics(root, record, state)
        text = diagnostic["state"]
        print(
            f"Status: {text}"
            + (f" (PID: {record['pid']})" if record and record.get("pid") else "")
        )
        print(
            f"Context: {runtime.context.state_dir}; Execution: {execution_context()}; "
            f"Recorded session: {(record or {}).get('run_id')}; "
            f"Owner: {(record or {}).get('owner')}"
        )
        if diagnostic["state"] == "INACCESSIBLE":
            print(recovery(record))
        if diagnostic["port_conflicts"]:
            print(
                "Configured ports unavailable: "
                + json.dumps(diagnostic["port_conflicts"])
            )
            print(
                "Inspect through the retained session or owning host; process ownership is unverified."
            )
        if record and record.get("memory"):
            print("Memory: " + json.dumps(record["memory"]))
        if record and record.get("memory_failure"):
            print(
                "SERVER_MEMORY_LIMIT_EXCEEDED: " + json.dumps(record["memory_failure"])
            )
        if record and record.get("timeout") and state == "alive":
            print(
                f"Auto-Stop in: {max(0, int(record['spawn_time'] + record['timeout'] - time.time()))}s"
            )
        return state == "alive"

    runtime.status_snapshot = lambda **options: runtime_status_snapshot(
        runtime, root, context_name, **options
    )

    def collect():
        record = runtime.owned_server() or {}
        path = record.get("log")
        snapshot = {
            "generated_at": time.time(),
            "log_path": path,
            "server_started_at": None,
            "steam_connected_at": None,
            "clients_connected_at": None,
            "clients_ready_at": None,
            "last_connected_player": None,
        }
        if path:
            snapshot.update(signals.parse_signals(path))
        snapshot.update(runtime.signals())
        snapshot["clients_ready_total"] = snapshot["client_ready_events"]
        snapshot["offline_mode"] = bool((runtime.owned_server() or {}).get("offline"))
        snapshot["server_running"] = snapshot["process_status"] == "alive"
        signals.ensure_logs_dir()
        Path(signals.SIGNALS_FILE).write_text(json.dumps(snapshot))
        return snapshot

    def wait(flags, count, timeout):
        selected = [name for name, enabled in flags.items() if enabled]
        if not selected:
            print("Specify a signal condition")
            return 2
        try:
            deadline = time.monotonic() + timeout
            for name in selected:
                runtime.wait(
                    name, count=count, timeout=max(0, deadline - time.monotonic())
                )
            print(signals.format_state(collect()))
            return 0
        except Exception as exc:
            print_exception(exc)
            return 1

    def start_clients(
        connect=None,
        light=True,
        count=1,
        client_path=None,
        timeout=None,
        extra_args="",
        skip_steam_check=False,
    ):
        try:
            requested_connect = connect
            connect = resolve_client_connect(connect, runtime)
            timeout = client.resolve_client_timeout(timeout, light)
            port = int(connect.rpartition(":")[2])
            exe = Path(client.to_wsl_path(client_path)) if client_path else None
            client_runtime = Runtime(
                RuntimeContext(
                    root,
                    runtime.context.state_dir,
                    client_executable=exe,
                    windows_host_dir=bridge_dir,
                )
            )
            records = client_runtime.start_clients(
                count,
                port,
                light,
                timeout,
                requested_connect,
                client.split_windows_args(extra_args),
                skip_steam_check=skip_steam_check,
            )
            print(f"Started owned clients: {[record['pid'] for record in records]}")
            return True
        except Exception as exc:
            print_exception(exc)
            return False

    def stop_clients(target_pid=None, wait_disconnected=False, wait_timeout=30):
        try:
            records = runtime.owned_clients()
            if target_pid is not None:
                records = [
                    record for record in records if record.get("pid") == target_pid
                ]
                if not records:
                    raise ValueError("PID is not owned by this standalone context")
            runtime.stop_clients(
                records,
                wait_disconnected=wait_disconnected,
                wait_timeout=wait_timeout,
            )
            print("Owned standalone clients stopped.")
            return True
        except Exception as exc:
            print_exception(exc)
            return False

    def client_status(verbose=False):
        records = runtime.owned_clients()
        if not records:
            print("No owned standalone clients.")
        for record in records:
            print(
                f"PID: {record.get('pid', 'unknown')} Status: {runtime.process_status(record)} Connect: {record.get('connect')}"
            )
        return any(runtime.process_status(record) == "alive" for record in records)

    def client_launch_status():
        return client.print_launch_failure(runtime.client_launch_failure(reprobe=True))

    def reset_launch_failure(reason=""):
        result = runtime.reset_client_launch_failure(reason=reason)
        print(json.dumps(result, indent=2))
        print("Next 'client start' performs a fresh launch probe.")
        return True

    def client_output(
        player=None,
        request_id=None,
        channel=False,
        cursor=None,
        max_bytes=16384,
        as_json=False,
    ):
        """Print a bounded page of attributed client output with its marks."""
        try:
            if max_bytes <= 0:
                raise ValueError("Page size must be positive")
            parsed = json.loads(cursor) if cursor else None
            if parsed is not None and not isinstance(parsed, dict):
                raise ValueError("Cursor must be a JSON object")
            if channel:
                page = runtime.client_output_channel(parsed, max_bytes=max_bytes)
            elif parsed is not None:
                page = runtime.read_client_output_page(parsed, max_bytes=max_bytes)
                clients = (page.get("attribution") or {}).get("clients") or []
                if player is not None and player not in clients:
                    raise ValueError(
                        f"Cursor does not describe client output for player {player}"
                    )
            else:
                page = runtime.client_probe_output(
                    max_bytes=max_bytes, player=player, request_id=request_id
                )
            if as_json:
                print(json.dumps(page, ensure_ascii=False))
                return True
            print(page.get("output", ""), end="")
            truncation = page.get("truncation") or {}
            if truncation.get("any"):
                print(f"[client output] {truncation.get('detail')}", file=sys.stderr)
            for notice in page.get("not_captured") or []:
                print(f"[client output] not captured: {notice}", file=sys.stderr)
            if page.get("has_more") and page.get("cursor"):
                print(
                    "[client output] more retained bytes remain; continue with "
                    "--cursor " + json.dumps(page["cursor"]),
                    file=sys.stderr,
                )
            return True
        except (OSError, ValueError, RuntimeError, MiddlewareRuntimeError) as exc:
            print_exception(exc)
            return False

    def log_path(fallback_latest=True):
        record = runtime.owned_server()
        return (
            (record["log"], "owned standalone output")
            if record and record.get("log")
            else (None, "No standalone log")
        )

    def current_log():
        record = runtime.owned_server()
        if (
            not record
            or runtime.process_status(record) != "alive"
            or not Path(record["log"]).is_file()
        ):
            raise RuntimeError(
                "No current-session server output; start server with runner.py"
            )
        return Path(record["log"])

    webui.current_log = current_log
    server.find_running_server_pids = lambda: (
        [r["pid"]]
        if (r := runtime.owned_server()) and runtime.process_status(r) == "alive"
        else []
    )
    server.start_server, server.stop_server = start, stop
    server.execute_command, server.server_status = execute, status
    signals.collect_signals, signals.wait_for = collect, wait
    signals.is_server_running = lambda: (
        runtime.process_status(runtime.owned_server()) == "alive"
    )
    signals.get_session_log_path = log_path
    client.start_client, client.stop_clients, client.client_status = (
        start_clients,
        stop_clients,
        client_status,
    )
    client.client_launch_status, client.reset_launch_failure = (
        client_launch_status,
        reset_launch_failure,
    )
    client.client_output = client_output
    client.load_clients_state = lambda: runtime.owned_clients()
    read_logs.get_server_log_path = log_path
    return runtime
