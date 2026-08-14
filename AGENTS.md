# nanos-middleware — Agent Guidelines

Python middleware for controlling the Nanos World Server and Client, executing console commands, waiting on deterministic runtime signals, and reading game logs.

- **Entry point**: `nanos-middleware/scripts/runner.py`

> [!NOTE]
> When working inside `nanos-agent-tools`, agents should invoke the `nanos-middleware` skill (via the `skill` tool), which points to this file. This document is the single source of truth for the middleware's runtime operations.

## Operational Rules
- **Never Use Random Wait Times**: Do **NOT** guess arbitrary sleep/wait durations after starting the server or clients. Always block on deterministic runtime signals via `runner.py signals wait` (see [Signal-Based Waiting](#signal-based-waiting-replaces-random-waits)). Signals are detected from the server log by the middleware, not by timing guesses.
- **Client Boot Time**: Clients take 5-15 seconds to boot and connect to the server. Wait for the `client_connected` signal (`signals wait --client-connected`) instead of a fixed sleep before checking server logs or performing tests.
- **Client Log Buffering & Flushing**: Unreal Engine buffers client-side log writes in memory. Active client logs are written to `%LOCALAPPDATA%\NanosWorld\Saved\Logs\NanosWorldCore.log` (or `/mnt/c/Users/<user>/AppData/Local/NanosWorld/Saved/Logs/` under WSL). While the client process is running, `NanosWorldCore.log` may be 0 bytes or incomplete. **You MUST run `python nanos-middleware/scripts/runner.py client stop` before pulling client logs** to force Unreal Engine to flush all pending Lua `Console.Log` and error output to disk.
- **Single Server Instance & Targeted Stopping**: Only one server instance can run at a time. Spawning a new server automatically terminates any existing server instance. `runner.py server stop` targets tracked server PIDs.
- **Auto-Stop Timeout**: Server and client instances auto-stop after the specified timeout (default: 300s).
- **Session IPC Authentication**: The local server command daemon (`127.0.0.1:28888`) enforces random session token authentication generated per server run. `runner.py` automatically manages authentication.
- **Server Configuration (`Config.toml`)**: The server is launched with parameters set in `Config.toml` (the middleware does not pass package names or configuration settings via CLI). Make sure `Config.toml` is correctly configured (e.g. correct loaded packages and settings) before launching the server or using the middleware. **Do not confuse this with `nanos-agent-tools/Config.md`** — the latter is the agent-tools configuration file (rule precedence, `<project-docs-dir>`), not a server setting.
- **Development & Testing Only**: Dynamic Lua evaluation commands (`lua_run`, `client_lua_run`) grant arbitrary execution privileges and are strictly intended for development and testing environments. Do not enable `agent-tools` on production game servers.

## Agent Behavior & Error Handling

### Middleware Not Working / Not Installed Properly
If `python nanos-middleware/scripts/runner.py` fails to run or exits with an error:
- **Diagnose**: Identify the root cause of the failure (e.g., missing Python interpreter, permission denied, or invalid path).
- **Report & Guide**: Display the error message to the user and suggest steps to resolve (e.g., checking Python installation or verifying paths).
- **Ask User**: Ask the user how they wish to proceed.

### Missing Client Executable (Voluntary / Optional)
If the Nanos World client fails to start because `NanosWorld.exe` is missing or not installed:
- **Acknowledge Voluntary Absence**: Recognize that missing the client may be voluntary or intentional (e.g., headless server development, server-only testing, or running the client manually on a separate instance/machine).
- **Do Not Halt as Fatal**: Do not treat a missing client as a fatal pipeline failure.
- **Ask User**: Inform the user that the client executable was not found, explain that client testing is optional, and ask the user how to proceed (e.g., provide a custom path via `--exe`, skip client execution, or run the client manually).

### Server Not Working / Failures
If the Nanos World Server fails to start, crashes, exits prematurely, or fails command execution via the IPC daemon:
- **Collect Error Logs**: Retrieve process output, warnings, and server logs via `python nanos-middleware/scripts/runner.py logs --target server`.
- **Show Error Messages & Warnings**: Display all captured error messages, warnings, and log excerpts clearly to the user.
- **Ask User**: Ask the user how they want to proceed (e.g., troubleshoot configuration issues, restart the server, inspect full log files, or proceed without server execution).

## Middleware Commands

### Server Management & Command Execution
```bash
# Start server (loads configuration & packages from Config.toml)
python nanos-middleware/scripts/runner.py server start [--timeout 300] [--offline]

# Check server status
python nanos-middleware/scripts/runner.py server status

# Execute server console commands
python nanos-middleware/scripts/runner.py server exec "<command>"
# Shortcut:
python nanos-middleware/scripts/runner.py exec "<command>"

# Key Console Commands for Agents:
# - "package reload all" : Instantly reloads all Lua packages across server and client without restarting the server.
# - "collider ptest <package_name>" : Starts the collider test session for a package (tests are NOT auto-run on startup).
# - "lua_run <code>"       : Evaluates server Lua code dynamically.
# - "client_lua_run [id] <code>" : Evaluates client Lua code via Nanos remote events.
# - "dump_special <expr>"  : Safe recursive dump of tables, metatables, and Nanos builtin classes (e.g. Character).
# - "list_players" / "list_entities" / "server_stats" : Diagnostic runtime info.

# Stop server
python nanos-middleware/scripts/runner.py server stop
```

### Runtime Signals (Server Ready & Client Connected)
Signals are deterministic runtime milestones detected by the middleware from the current-session server log. **Always use `signals wait` instead of arbitrary sleeps** after starting the server or spawning clients.

```bash
# Report the current signal state (also writes .logs/signals.json)
python nanos-middleware/scripts/runner.py signals status

# Wait until the server has fully booted (Server started + Steam connected, or started in offline mode)
python nanos-middleware/scripts/runner.py signals wait --server-ready --timeout 120

# Wait until at least N clients have connected to the server
python nanos-middleware/scripts/runner.py signals wait --client-connected --count 1 --timeout 90

# Wait until all connected clients have left the server
python nanos-middleware/scripts/runner.py signals wait --client-disconnected --timeout 30
```

Signal reference:

| Signal | Meaning | Satisfied when |
|---|---|---|
| `server_started` | Server process booted | Log shows `SUCCESS  Server started!` |
| `steam_connected` | Steam connectivity established | Log shows `successfully connected to Steam` |
| `server_ready` | Server fully started & ready for clients/commands | `server_started` AND (`steam_connected` OR offline mode) |
| `client_connected` | Client(s) joined the server | Log shows `Player '...' has connected!` (`--count N` requires N currently-connected clients) |
| `client_disconnected` | All clients left the server | Log shows `Player '...' has disconnected` and no players remain connected |

Exit codes: `0` = all requested signals satisfied, `1` = timeout or no server process running, `2` = usage error. The machine-readable state is written to `.logs/signals.json` on every `status`/`wait` check (and after `server stop`/`client stop`).

#### Signal-Based Waiting Workflow (Replaces Random Waits)
```bash
# 1. Start the server and wait until it is fully ready (no fixed sleep!)
python nanos-middleware/scripts/runner.py server start --timeout 300
python nanos-middleware/scripts/runner.py signals wait --server-ready --timeout 120

# 2. Spawn client(s) and wait until they are actually connected (no fixed sleep!)
python nanos-middleware/scripts/runner.py client start --count 1 --timeout 300
python nanos-middleware/scripts/runner.py signals wait --client-connected --count 1 --timeout 90

# 3. Now it is safe to execute commands and run tests
python nanos-middleware/scripts/runner.py server exec "list_players"
python nanos-middleware/scripts/runner.py server exec "collider ptest <package_name>"  # start collider tests explicitly

# 4. When done, stop clients (flushes their logs to disk), then stop the server
python nanos-middleware/scripts/runner.py client stop
python nanos-middleware/scripts/runner.py server stop
```
If `signals wait` exits `1`, it prints the timeout reason and the current signal state (`runner.py signals status`) so you can diagnose whether the server crashed, is still booting, or clients failed to connect.

### Client Management
```bash
# Start lightweight debugging client(s)
python nanos-middleware/scripts/runner.py client start [--timeout 300] [--light] [--count N] [--connect 127.0.0.1:7777]

# Check client status
python nanos-middleware/scripts/runner.py client status

# Stop client(s)
python nanos-middleware/scripts/runner.py client stop [--pid PID]
```

### Reading & Cleaning Game Logs
```bash
# Read server log
python nanos-middleware/scripts/runner.py logs --target server [--lines 50] [--grep PATTERN]

# Read client log (Stop client first to ensure Unreal Engine flushes memory buffers to disk!)
python nanos-middleware/scripts/runner.py client stop
python nanos-middleware/scripts/runner.py logs --target client [--lines 50] [--grep PATTERN]

# List log files
python nanos-middleware/scripts/runner.py logs --list

# Clean up stale watcher logs and rotated log backups
python nanos-middleware/scripts/runner.py logs --clean
```

#### Server Log Sources (logs vs signals divergence)
`runner.py logs --target server` reads the most recent non-empty server log (`.logs/server_stdout.log`, `.logs/NanosWorldCore.log`, or the workspace root `NanosWorldCore.log`, falling back to archived `NanosWorldCore_*.log` files). `signals status`/`wait`, however, deliberately inspect **only** current-session logs (`.logs/server_stdout.log` / `.logs/NanosWorldCore.log`) while a server process is running, to protect against stale logs. Consequently, if a server writes only to the root `NanosWorldCore.log`, `logs` may show it while `signals wait` reports "No current-session server log" and times out — start the server via `runner.py server start` (which writes `.logs/server_stdout.log`) to keep both tools consistent.

#### Client Log Pulling Workflow:
1. Client logs are stored in `%LOCALAPPDATA%\NanosWorld\Saved\Logs\` (or WSL equivalent `/mnt/c/Users/<user>/AppData/Local/NanosWorld/Saved/Logs/`).
2. While `NanosWorld.exe` is running, Unreal Engine buffers logs in memory, so `NanosWorldCore.log` on disk might be empty or incomplete.
3. **Always run `python nanos-middleware/scripts/runner.py client stop` before reading client logs**. Stopping the process gracefully signals Unreal Engine to flush all in-memory `Console.Log` and Lua error output to `NanosWorldCore.log`.
4. If `NanosWorldCore.log` is empty or missing, `read_logs.py` automatically falls back to reading the latest non-empty timestamped log file (`NanosWorldCore_YYYY.MM.DD_HH.MM.SS.log`) in the client log directory.
