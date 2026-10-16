#!/usr/bin/env python3
"""
Signal Detection Tool for Nanos World Middleware (Linux / WSL / Windows).

Internal Behaviors & Architecture:
- Polls the active Nanos World server output log (.logs/server_stdout.log or
  .logs/NanosWorldCore.log, truncated on every server start) for milestone
  lines that mark runtime state transitions:
    * server_started     -> "SUCCESS  Server started!"
    * steam_connected    -> "SUCCESS  Server successfully connected to Steam!"
    * client_connected   -> "Player '...' has connected!"
    * client_ready       -> "[middleware] Player ready: ..." (client packages loaded + local player available)
    * client_disconnected-> "Player '...' has disconnected."
- Connected and ready rosters are counted per player NAME (decremented on
  disconnect), so multiple clients of the SAME account (e.g. a server started
  with --offline) each count toward the totals; ready increments are deduped
  per (name, player id) so a package reload re-emits "ready" without double
  counting.
- Stale-log protection: only current-session logs are inspected and signals are
  only reported while a NanosWorldServer process is running, so archived logs
  or leftovers from a previous session never produce false positives.
- Writes a machine-readable state file (.logs/signals.json) on every check so
  agents and tooling can inspect the current runtime state without parsing
  raw logs.
- Provides a deterministic wait mechanism (`signals wait`) so agents can block
  until the server is ready and clients are connected instead of guessing
  arbitrary sleep durations.

Exit codes (wait): 0 when all requested signals are satisfied, 1 on timeout
or when the server is not running, 2 on usage errors (e.g. no condition given).
"""

import argparse
import json
import os
import re
import sys
import time

SIGNALS_FILE = os.path.join(".logs", "signals.json")

SERVER_STARTED_RE = re.compile(r"SUCCESS\s+Server started!")
STEAM_CONNECTED_RE = re.compile(r"successfully connected to Steam")
PLAYER_CONNECTED_RE = re.compile(r"Player '([^']+)'.*has connected!")
PLAYER_READY_RE = re.compile(r"\[middleware\] Player ready: (.+?) \(ID: (\d+)\)")
PLAYER_DISCONNECTED_RE = re.compile(r"Player '([^']+)'.*has disconnected")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

def ensure_logs_dir():
    os.makedirs(".logs", exist_ok=True)

def get_session_log_path():
    """Returns the current-session server log path, or (None, reason).

    Archived logs (NanosWorldCore_*.log) are never used: they may contain
    stale milestones from previous sessions.
    """
    stdout_log = os.path.abspath(os.path.join(".logs", "server_stdout.log"))
    if os.path.exists(stdout_log):
        return stdout_log, "active output"
    core_log = os.path.abspath(os.path.join(".logs", "NanosWorldCore.log"))
    if os.path.exists(core_log):
        return core_log, "active core log"
    return None, "No current-session server log found."

def is_server_running():
    try:
        import server
        return bool(server.owned_running_pids())
    except Exception:
        return False

def is_offline_mode():
    """Reads the offline flag from the middleware server state file."""
    state_file = os.path.abspath(os.path.join(".logs", "server_state.json"))
    try:
        if os.path.exists(state_file):
            with open(state_file, "r", encoding="utf-8") as f:
                return bool(json.load(f).get("offline"))
    except Exception:
        pass
    return False

def parse_signals(log_path):
    """Scans the current-session server log for runtime milestone signals.

    Returns a dict with boolean flags, timestamps, and the roster of players
    currently connected to the server.
    """
    started = False
    started_at = None
    steam = False
    steam_at = None
    connections_total = 0
    connected_at = None
    last_connected = None
    roster = {}
    ready_roster = set()
    ready_by_name = {}
    ready_total = 0
    ready_at = None
    heartbeat_errors = {}

    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                timestamp = None
                m = TIMESTAMP_RE.match(line)
                if m:
                    timestamp = m.group(0)
                if SERVER_STARTED_RE.search(line):
                    started = True
                    started_at = timestamp or started_at
                elif STEAM_CONNECTED_RE.search(line):
                    steam = True
                    steam_at = timestamp or steam_at
                elif PLAYER_CONNECTED_RE.search(line):
                    connections_total += 1
                    connected_at = timestamp or connected_at
                    player = PLAYER_CONNECTED_RE.search(line).group(1)
                    last_connected = player
                    roster[player] = roster.get(player, 0) + 1
                elif "[middleware] Readiness reset" in line:
                    ready_roster.clear()
                    ready_by_name.clear()
                    heartbeat_errors.clear()
                elif PLAYER_READY_RE.search(line):
                    ready_total += 1
                    ready_at = timestamp or ready_at
                    match = PLAYER_READY_RE.search(line)
                    name = match.group(1)
                    pid = int(match.group(2))
                    # Ready state is tracked per (name, id) player instance with
                    # a per-name count, mirroring the connected roster: two
                    # clients of the SAME account (e.g. a server started with
                    # --offline) log the same name but distinct player IDs, so
                    # both count as ready. A re-emitted ready line for an
                    # already-seen instance (package reload) is idempotent.
                    key = (name, pid)
                    if key not in ready_roster:
                        ready_roster.add(key)
                        ready_by_name[name] = ready_by_name.get(name, 0) + 1
                elif "[middleware] Heartbeat:" in line:
                    match = re.search(r"Heartbeat: (.+?) \(ID: (\d+)\) age=([\d.]+)", line)
                    if match:
                        name, player_id, age = match.groups()
                        if float(age) > 8:
                            heartbeat_errors[player_id] = {
                                "code": "CLIENT_HUNG", "player": name, "player_id": int(player_id),
                                "detail": f"No client ticks for {age}s; press Enter/Escape in the client console or restart the client.",
                            }
                        else:
                            heartbeat_errors.pop(player_id, None)
                elif "[middleware] Heartbeat removed:" in line:
                    match = re.search(r"Heartbeat removed: (\d+)", line)
                    if match:
                        heartbeat_errors.pop(match.group(1), None)
                elif PLAYER_DISCONNECTED_RE.search(line):
                    player = PLAYER_DISCONNECTED_RE.search(line).group(1)
                    if roster.get(player, 0) > 0:
                        roster[player] -= 1
                        if roster[player] == 0:
                            del roster[player]
                    # Disconnect lines carry no player ID, so ready state is
                    # decremented per name (all same-account instances share it).
                    if ready_by_name.get(player, 0) > 0:
                        ready_by_name[player] -= 1
                        if ready_by_name[player] == 0:
                            del ready_by_name[player]
    except Exception as e:
        return {
            "error": f"Failed to read server log: {e}",
            "log_path": log_path,
        }

    offline = is_offline_mode()
    ready = started and (steam or offline)

    return {
        "log_path": log_path,
        "client_errors": list(heartbeat_errors.values()),
        "offline_mode": offline,
        "server_started": started,
        "server_started_at": started_at,
        "steam_connected": steam,
        "steam_connected_at": steam_at,
        "server_ready": ready,
        "clients_connected": sum(roster.values()),
        "connections_total": connections_total,
        "clients_connected_at": connected_at,
        "last_connected_player": last_connected,
        # One entry per instance, so same-account clients sharing a name each
        # appear (e.g. ["Voltaism", "Voltaism"] for two connected clients).
        "connected_players": sorted(name for name in roster for _ in range(roster[name])),
        "clients_ready": sum(ready_by_name.values()),
        "clients_ready_total": ready_total,
        "clients_ready_at": ready_at,
        "ready_players": sorted(name for name in ready_by_name for _ in range(ready_by_name[name])),
    }

def collect_signals():
    """Builds the current signal state, guarding against stale logs and
    servers that are not running. Writes the state to .logs/signals.json."""
    signals = {
        "generated_at": time.time(),
        "server_running": False,
        "log_path": None,
        "offline_mode": False,
        "server_started": False,
        "server_started_at": None,
        "steam_connected": False,
        "steam_connected_at": None,
        "server_ready": False,
        "clients_connected": 0,
        "connections_total": 0,
        "clients_connected_at": None,
        "last_connected_player": None,
        "connected_players": [],
        "clients_ready": 0,
        "clients_ready_total": 0,
        "clients_ready_at": None,
        "ready_players": [],
    }

    if not is_server_running():
        import runtime
        state = runtime.read_state()
        conflicts = runtime.port_conflicts(state.get("port"))
        signals["log_path"] = runtime.unavailable_message(conflicts)
        signals["instance_id"] = state.get("instance_id")
        signals["server_visibility"] = ("INACCESSIBLE" if state else "UNTRACKED") if conflicts or state else "STOPPED"
        save_signals(signals)
        return signals

    log_path, status = get_session_log_path()
    if not log_path:
        signals["log_path"] = f"{status} (server process is booting or logs are missing)."
        signals["server_running"] = True
        save_signals(signals)
        return signals

    signals["server_running"] = True
    signals["log_path"] = f"{log_path} ({status})"
    signals.update(parse_signals(log_path))
    save_signals(signals)
    return signals

def save_signals(signals):
    try:
        ensure_logs_dir()
        with open(SIGNALS_FILE, "w", encoding="utf-8") as f:
            json.dump(signals, f, indent=2)
    except Exception:
        pass

def format_state(signals):
    lines = ["=== Runtime Signals ==="]
    if "error" in signals:
        lines.append(f"Error: {signals['error']}")
        return "\n".join(lines)

    visibility = signals.get("server_visibility", "RUNNING" if signals['server_running'] else "STOPPED")
    lines.append(f"Server process: {visibility}")
    lines.append(f"Log: {signals.get('log_path')}")
    lines.append(f"Offline mode: {'ON' if signals.get('offline_mode') else 'OFF'}")
    started_at = signals.get("server_started_at") or "-"
    steam_at = signals.get("steam_connected_at") or "-"
    ready = "YES" if signals.get("server_ready") else "NO"
    lines.append(f"server_started:      {'YES' if signals.get('server_started') else 'NO'} (at {started_at})")
    lines.append(f"steam_connected:     {'YES' if signals.get('steam_connected') else 'NO'} (at {steam_at})")
    lines.append(f"server_ready:        {ready}")
    clients = signals.get("clients_connected", 0)
    connected_at = signals.get("clients_connected_at") or "-"
    players = signals.get("connected_players") or []
    players_str = f" ({', '.join(players)})" if players else ""
    lines.append(f"clients_connected:   {clients} (at {connected_at}){players_str}")
    ready = signals.get("clients_ready", 0)
    ready_at = signals.get("clients_ready_at") or "-"
    ready_players = signals.get("ready_players") or []
    ready_str = f" ({', '.join(ready_players)})" if ready_players else ""
    lines.append(f"clients_ready:       {ready} (at {ready_at}){ready_str}")
    if signals.get("connections_total"):
        lines.append(f"connections_total:    {signals['connections_total']}")
    return "\n".join(lines)

def print_status():
    signals = collect_signals()
    print(format_state(signals))

def check_conditions(signals, wait_flags, count):
    """Returns (satisfied: bool, pending: list of human-readable conditions)."""
    pending = []
    if wait_flags.get("server_started") and not signals.get("server_started"):
        pending.append("server_started")
    if wait_flags.get("steam_connected") and not signals.get("steam_connected"):
        pending.append("steam_connected")
    if wait_flags.get("server_ready") and not signals.get("server_ready"):
        pending.append("server_ready")
    if wait_flags.get("client_connected") and signals.get("clients_connected", 0) < count:
        pending.append(f"client_connected (need {count}, have {signals.get('clients_connected', 0)})")
    if wait_flags.get("client_ready") and signals.get("clients_ready", 0) < count:
        pending.append(f"client_ready (need {count}, have {signals.get('clients_ready', 0)})")
    if wait_flags.get("client_disconnected"):
        if signals.get("clients_connected", 0) > 0:
            pending.append("client_disconnected")
        elif signals.get("connections_total", 0) == 0:
            pending.append("client_disconnected (no client has connected yet this session)")
    return (not pending), pending

def client_failures(signals):
    """Read session-scoped native monitor results; preserve unavailable exit codes."""
    import client

    failures = list(signals.get("client_errors", []))
    running = None
    for entry in client.load_clients_state():
        pid = entry.get("pid")
        if not pid:
            if entry.get("attribution") == "unresolved":
                failures.append({"code": "CLIENT_PID_UNRESOLVED", "pid": None,
                                 "detail": "Launch attribution failed; inspect the Windows host before retrying."})
            continue
        from native_health import read_health

        health = read_health(entry)
        if health.get("code") == "CLIENT_HEALTH_UNAVAILABLE":
            if running is None:
                running = client.find_running_client_pids()
            process_status = "unknown" if running is None else "alive" if pid in running else "dead"
            failures.append({**health, "process_status": process_status})
            if process_status == "unknown":
                failures.append({"code": "CLIENT_HOST_UNAVAILABLE", "pid": pid,
                                 "detail": "Windows host inspection unavailable; process exit is unknown."})
            elif process_status == "dead":
                failures.append({"code": "CLIENT_EXITED", "pid": pid,
                                 "detail": "Tracked process terminated; exit code unavailable (native monitor unavailable)."})
            elif client.connection_state(entry, signals).startswith("DISCONNECTED (server restarted)"):
                failures.append({"code": "CLIENT_DISCONNECTED", "pid": pid,
                                 "detail": "DISCONNECTED (server restarted); " + client.RECONNECT_HINT})
        elif health.get("code"):
            failures.append(health)
        elif client.connection_state(entry, signals).startswith("DISCONNECTED (server restarted)"):
            if running is None:
                running = client.find_running_client_pids()
            if running is None:
                failures.append({"code": "CLIENT_HOST_UNAVAILABLE", "pid": pid,
                                 "detail": "Windows host inspection unavailable; process exit is unknown."})
                continue
            if pid in running:
                failures.append({"code": "CLIENT_DISCONNECTED", "pid": pid,
                                 "detail": "DISCONNECTED (server restarted); " + client.RECONNECT_HINT})
            else:
                failures.append({"code": "CLIENT_EXITED", "pid": pid,
                                 "detail": "Tracked process terminated; exit code unavailable."})
    return failures


def print_log_context():
    path, _ = get_session_log_path()
    if path:
        try:
            from collections import deque
            with open(path, encoding="utf-8", errors="replace") as stream:
                print("Recent server log:\n" + "".join(deque(stream, maxlen=12)))
        except OSError:
            pass


def wait_for(wait_flags, count, timeout):
    if not any(wait_flags.values()):
        print("Error: Specify at least one condition to wait for, e.g. --server-ready or --client-connected.")
        return 2

    if not is_server_running():
        import runtime
        print("Error: " + runtime.unavailable_message())
        return 1

    labels = [name for name, enabled in wait_flags.items() if enabled]
    count_hint = (f" (count >= {count})"
                  if (wait_flags.get("client_connected") or wait_flags.get("client_ready"))
                  else "")
    print(f"Waiting for signals: {', '.join(labels)}{count_hint} [timeout: {timeout}s]...")

    deadline = time.time() + timeout
    while True:
        signals = collect_signals()
        if not signals.get("server_running"):
            print("Error: Server exited while waiting for signals.")
            return 1
        if wait_flags.get("client_connected") or wait_flags.get("client_ready"):
            failures = client_failures(signals)
            signals["client_errors"] = failures
            save_signals(signals)
            fatal_failures = [failure for failure in failures
                              if failure.get("code") != "CLIENT_HEALTH_UNAVAILABLE"]
            if fatal_failures:
                for failure in fatal_failures:
                    print(f"{failure['code']}: {json.dumps(failure)}")
                print_log_context()
                return 1
        satisfied, pending = check_conditions(signals, wait_flags, count)
        if satisfied:
            print(f"Signals satisfied: {', '.join(labels)}")
            print(format_state(signals))
            return 0
        if time.time() >= deadline:
            print(f"Timeout after {timeout}s. Still waiting for: {', '.join(pending)}")
            print(format_state(signals))
            # A client that auto-stopped (timeout) looks identical to "no
            # connected clients"; surface the real cause so the agent does not
            # mistake it for a genuine skip.
            if wait_flags.get("client_connected") or wait_flags.get("client_ready"):
                if signals.get("clients_connected", 0) == 0:
                    try:
                        import client
                        client.print_auto_stop_notes()
                    except Exception:
                        pass
            return 1
        time.sleep(0.5)

def main():
    parser = argparse.ArgumentParser(description="Nanos World Runtime Signal Detection Tool")
    subparsers = parser.add_subparsers(dest="command", help="Signal command")

    subparsers.add_parser("status", help="Report current runtime signal state")

    wait_parser = subparsers.add_parser("wait", help="Wait until signals are satisfied")
    wait_parser.add_argument("--server-started", action="store_true", help="Wait until the server log shows 'Server started!'")
    wait_parser.add_argument("--steam-connected", action="store_true", help="Wait until the server is connected to Steam")
    wait_parser.add_argument("--server-ready", action="store_true", help="Wait until the server is ready (started + Steam, or started in offline mode)")
    wait_parser.add_argument("--client-connected", action="store_true", help="Wait until at least --count clients have connected to the server")
    wait_parser.add_argument("--client-ready", action="store_true", help="Wait until at least --count clients are ready (packages loaded + local player available)")
    wait_parser.add_argument("--client-disconnected", action="store_true", help="Wait until all connected clients have disconnected")
    wait_parser.add_argument("--count", type=int, default=1, help="Required number of connected clients (default: 1)")
    wait_parser.add_argument("--timeout", type=int, default=120, help="Timeout in seconds (default: 120)")

    args = parser.parse_args()

    if args.command == "status":
        print_status()
        return 0
    elif args.command == "wait":
        wait_flags = {
            "server_started": args.server_started,
            "steam_connected": args.steam_connected,
            "server_ready": args.server_ready,
            "client_connected": args.client_connected,
            "client_ready": args.client_ready,
            "client_disconnected": args.client_disconnected,
        }
        return wait_for(wait_flags, args.count, args.timeout)
    else:
        parser.print_help()
        return 2

if __name__ == "__main__":
    from standalone import install
    install()
    sys.exit(main())
