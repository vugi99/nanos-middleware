# nanos-middleware

Python middleware for running the **Nanos World** Server and Client through a single command-line interface.

The middleware lets AI agents and developers control the Nanos World Server and Client processes, execute console commands (`package reload all`, `lua_run`, `client_lua_run`), wait on deterministic runtime signals (instead of guessing sleep durations), spawn lightweight debugging clients, enforce single-instance constraints, inspect WebUIs, capture Windows client windows, and read game logs.

Two setups are supported:

- **Windows** — run the middleware and the server natively on Windows (the client runs through the standard Steam install path).
- **WSL** — run the middleware and the server inside WSL (or WSL2) while the Windows Nanos World client runs on the host. The middleware automatically resolves `/mnt/c/...` paths and rewrites loopback connect targets to the WSL2 VM IP.

---

Multiline Lua can be sent with `exec --file /tmp/probe.lua` or
`exec --lua - < /tmp/probe.lua`. To target a client or package, supply its
execution header: `exec --file /tmp/probe.lua client_lua_run 1` or
`exec --file /tmp/probe.lua package run my-package`.

A multiline request beginning with `lua_run`, `client_lua_run [id]`, or
`package run <package>` is one complete Lua script. Its source is encoded into a
single console line and loaded in text mode with the execution environment.
Use separate requests for a Lua script and subsequent console commands.
Ordinary console files remain one command per line. `.lua` files contain raw Lua;
other file types contain console commands unless `--lua` is supplied.

## Overview

`nanos-middleware` provides a unified `runner.py` entry point (under `scripts/`) composed of several modules:

| Module | Responsibility |
|--------|----------------|
| `runner.py` | Unified CLI entry point (server / client / signals / logs / webui / windows subcommands) |
| `server.py` | Nanos World Server lifecycle: start, stop, status, console command execution via an authenticated IPC daemon (`127.0.0.1:28888`), single-instance enforcement, and auto-stop timeout |
| `client.py` | Nanos World Client lifecycle: spawn lightweight debugging clients (`-nullrhi -log`), WSL2 networking (`+connect` IP rewriting), real-PID resolution, graceful shutdown |
| `signals.py` | Deterministic runtime signal detection (`server_started`, `steam_connected`, `server_ready`, `client_connected`, `client_ready`, `client_disconnected`) and `signals wait` blocking |
| `webui.py` | Requests to the runtime package for WebUI listing, DOM inspection, JavaScript expression evaluation, and DevTools windows |
| `window_capture.py` / `windows_capture_host.py` | Windows client window discovery and PNG screenshots, with process ownership checks |
| `read_logs.py` | Server/client log discovery, tailing, grep filtering, `--since` timestamp filtering, and cleanup with 0-byte/archived-log fallbacks |

The middleware is designed to be run from the **Nanos World Server root directory** (the workspace root), where it writes state and logs to `.logs/` and auto-detects the server executable (`NanosWorldServer.sh` / `NanosWorldServer.exe`).

For full operational rules (single-instance constraints, client log flushing, signal semantics, and failure handling), see [AGENTS.md](AGENTS.md). For security considerations (IPC session authentication), see [docs/security.md](docs/security.md).

---

## Prerequisites

- **Python 3.x** on `PATH`. No external pip dependencies required.
- **Nanos World Server**: server executable in the workspace root (`NanosWorldServer.sh` / `NanosWorldServer` on Linux/WSL, `NanosWorldServer.exe` on Windows).
- **`middleware` runtime package (mandatory for NAT runtime work)**: install in `Packages/middleware/` and list it in server `Config.toml` `[game].packages`. It provides the client readiness handshake and the WebUI inspection bridge.
- **`agent-tools` package (optional, highly recommended)**: load it for `lua_run` / `client_lua_run` diagnostics. Readiness and WebUI inspection work without it.
- **Nanos World Client (Windows)** — for client management only: installed via Steam at `C:\Program Files (x86)\Steam\steamapps\common\nanos-world\NanosWorld.exe`, or at `C:\Program Files (x86)\Steam\steamapps\common\nanos-world-playtest\NanosWorld.exe` for playtest-only accounts. The middleware prefers the regular install and falls back to the playtest install. Client launches include `-playtest`. When running under WSL, the middleware resolves `/mnt/c/...` paths and rewrites loopback connect targets to the WSL2 VM IP automatically.

---

## Installation

Clone the repository into your Nanos World Server root directory:

```bash
git clone https://github.com/vugi99/nanos-middleware.git <NanosServer>/nanos-middleware
```

The Python runner has no pip dependencies. Install the companion runtime package in `Packages/middleware/` and add `"middleware"` to `Config.toml` `[game].packages` before using client readiness or WebUI inspection.

---

## Usage

Run from the Nanos World Server root directory (the workspace root):

```bash
# Server lifecycle & command execution
python3 nanos-middleware/scripts/runner.py server start [--timeout 300] [--offline] [--exe PATH] [--port PORT] [--custom-settings "SETTINGS"] [--extra-args "ARGS"]
python3 nanos-middleware/scripts/runner.py server status
python3 nanos-middleware/scripts/runner.py server exec "<command>"  # e.g. "package reload all", lua_run, client_lua_run
python3 nanos-middleware/scripts/runner.py server exec "<command>" --wait-for "Testing Session Finished" --timeout 120  # block until test completion (or "Summary:")
python3 nanos-middleware/scripts/runner.py server stop

# Client lifecycle
python3 nanos-middleware/scripts/runner.py client start [--timeout 600] [--light | --full] [--count N] [--connect 127.0.0.1:7777] [--extra-args "ARGS"]
python3 nanos-middleware/scripts/runner.py client status
python3 nanos-middleware/scripts/runner.py client stop
python3 nanos-middleware/scripts/runner.py client cache-clear --package <package_name>   # force re-download of one package
python3 nanos-middleware/scripts/runner.py client cache-clear --all                       # wipe the whole client cache

# Deterministic runtime signals (replace arbitrary sleep/wait times)
python3 nanos-middleware/scripts/runner.py signals status
python3 nanos-middleware/scripts/runner.py signals wait --server-ready --timeout 120
python3 nanos-middleware/scripts/runner.py signals wait --client-connected --count 1 --timeout 90
python3 nanos-middleware/scripts/runner.py signals wait --client-ready --count 1 --timeout 90
python3 nanos-middleware/scripts/runner.py signals wait --client-disconnected --timeout 30

# Log inspection
python3 nanos-middleware/scripts/runner.py logs --target server [--lines 50] [--grep PATTERN] [--since "YYYY-MM-DD HH:MM:SS"]
python3 nanos-middleware/scripts/runner.py logs --list
python3 nanos-middleware/scripts/runner.py logs --clean
```

`server start` checks for an immediate exit for up to one second. Launch failures and immediate exits return a nonzero CLI status, remove session state, and print the exit code (when available) and startup log. A surviving process is reported as **launched**, with readiness still unchecked; use `signals wait --server-ready --timeout 120` before runtime commands. Later failures remain detectable through status, readiness signals and logs.


> **Client logs (single-client only, last resort).** `logs --target client` exists but is a last resort: Unreal Engine buffers client log output in memory, files are frequently 0 bytes/incomplete while a client runs, and reading does not work for multiple clients. A graceful `client stop` forces a flush, so a **single** client's log is usually complete after `client stop` (force-kill still loses output). Prefer server-side capture (`clogs-bridge`) or `client_lua_run` round-trips (results echo back to the server console).

The server uses the Playtest App ID by default. To start it with the normal game App ID, pass the server option through `--extra-args`:

```bash
python3 nanos-middleware/scripts/runner.py server start --extra-args '--steam_app "game"'
```

Steam launch options can add `-playtest` outside the middleware, so check the account's configured options when diagnosing App ID behavior.

Client launch checks Steam first (Windows `steam.exe` for Windows/WSL clients,
exact `steam` process for native Linux custom clients). If Steam is absent,
`STEAM_NOT_RUNNING` exits with code 1 before spawning a client, avoiding the
"Please launch Steam first" window. If process inspection fails or exceeds five
seconds, `STEAM_CHECK_UNAVAILABLE` also exits with code 1. Agents should ask the
user to start Steam on the client host, explain and continue any work possible
without the client, or stop if the remaining work requires the client. Retry
client launch after Steam starts, then wait for readiness. Mock/custom
environments can opt out with `client start --skip-steam-check`; this flag does
not remove the game's Steam requirement. Server-only commands have no Steam
client preflight.

See [AGENTS.md](AGENTS.md) for the complete command reference and operational rules.

---

## WebUI Inspection and Native Window Capture

The mandatory `middleware` runtime package supplies the WebUI bridge. Wait for `signals wait --client-ready` before requests. Use `exec "players"` to find a player ID and `webui list` to find that player's UI IDs. These are distinct from Windows process IDs and window handles.

```bash
python3 nanos-middleware/scripts/runner.py webui list --player 1
python3 nanos-middleware/scripts/runner.py webui inspect --player 1 --ui 7
python3 nanos-middleware/scripts/runner.py webui eval --player 1 --ui 7 --expression 'document.title'
python3 nanos-middleware/scripts/runner.py webui open-devtools --player 1 --ui 7
python3 nanos-middleware/scripts/runner.py webui close-devtools --player 1 --ui 7

# Use the tracked game PID from client status; select an HWND from windows list.
python3 nanos-middleware/scripts/runner.py windows list --pid 1234
python3 nanos-middleware/scripts/runner.py windows screenshot --pid 1234 --hwnd 5678 --output /tmp/client.png
# Alternatively select an unambiguous window by kind (game, devtools, or any).
python3 nanos-middleware/scripts/runner.py windows screenshot --pid 1234 --kind game --output /tmp/game.png
# Capture only the rendered client area, without the native window frame.
python3 nanos-middleware/scripts/runner.py windows screenshot --pid 1234 --kind game --no-frame --output /tmp/game_client.png
```

- WebUI requests support bounded JSON results and errors, including Promise expressions for `eval`; use `--timeout` to bound waiting. Keep expressions and results small. Run evaluation only on trusted development servers.
- Light clients run CEF, so DOM inspection and native DevTools windows work without game rendering. They cannot produce a game screenshot, and auto-resizing UI dimensions may be tiny. Use `client start --full` for layout and game-rendering checks. `--client-ready` does not guarantee that every UI has reached its final layout.
- **Screenshots require a `--full` client.** A light client runs with `-nullrhi`, so it never creates a game render window (the class the capture helper looks for, alongside DevTools). `windows screenshot` refuses a tracked light client by PID with `restart the client with 'client start --full'` instead of returning an empty window list. A full client still runs CEF, so its DevTools windows are capturable too.
- Window capture is available for Windows clients, natively or through WSL. It uses Windows Python 3 and the standard library; set `NAT_WINDOWS_PYTHON` to the Windows interpreter path if discovery fails. Capture resolves child processes from the tracked game PID and validates the selected window belongs to that client.
- A screenshot needs an unambiguous window: select an HWND from `windows list` or a unique `--kind game|devtools` match. Inspect the PNG to verify visible content.
- **Frame capture is composited from two passes, because no single one suffices.** `PrintWindow` with `PW_RENDERFULLCONTENT` is the only variant that returns GPU-composited (DirectX) content, but it leaves the title bar and borders blank — measured on a live windowed client, the whole chrome strip comes back as the flat window brush with a black border, so `--no-frame` is not a frame-less picture of a *decorated* window, just a border-less one. Plain `PrintWindow` paints those decorations correctly but returns a blank/white client area for the game. The default capture therefore splices the rendered client area onto the decorated frame, so the PNG is the full window (`window size = client size + frame`) with both the rendered game and the frame visible. Known cosmetic artifact: the title-bar strip is composited from a separate pass, so it can occasionally show a stale or overlapping window there; the client area is always the requested window's content.
- A minimized window is refused (`restore it before capture`), and a window whose handle changed owner between `windows list` and the capture is rejected rather than captured.
- Verified on a windowed full client (`-windowed -ResX=1280 -ResY=720`, 1296×759 PNG = 1280×720 client + frame) and on the borderless fullscreen window a plain `client start --full` produces (1920×1080). A borderless window has no chrome at all, so there the composite is a no-op — pass `-windowed` via `--extra-args` when the frame itself matters. Exclusive-fullscreen rendering has not been verified.
- Native DevTools opening and screenshots do not imply remote CDP support. No remote CDP endpoint has been verified for the tested client flags.

---

## Testing (Python Test Suite)

The middleware ships with a cross-platform test suite built exclusively on the Python **standard library `unittest` module — no pip packages, virtualenvs, or test frameworks required**.

| Tier | Files | Requires Nanos binaries | Default |
|------|-------|-------------------------|---------|
| Unit tests | `tests/test_*.py` (`server`, `client`, `signals`, `read_logs`, `runner` CLI) | No | ✅ always |
| Sandbox end-to-end | `tests/test_sandbox_e2e.py` | No (stub server scripts) | ✅ always (POSIX/WSL; skipped on native Windows) |
| Server end-to-end | `tests/server_e2e.py` | Yes — real server binary only (`.sh`/`.exe`) | ❌ manual run only |
| Live end-to-end | `tests/live_e2e.py` | Yes — real server + client | ❌ manual run only |

### Prerequisites

- **Python 3.x** on `PATH` in both environments (WSL and Windows PowerShell).
- **Nanos World Server**: server executable in the workspace root (`NanosWorldServer.sh` / `NanosWorldServer` on Linux/WSL, `NanosWorldServer.exe` on Windows). Required for the live tiers (`server_e2e.py`, `live_e2e.py`).
- **Nanos World Client (Windows)**: installed via Steam at `C:\Program Files (x86)\Steam\steamapps\common\nanos-world\NanosWorld.exe`, or at `C:\Program Files (x86)\Steam\steamapps\common\nanos-world-playtest\NanosWorld.exe` for playtest-only accounts. Required for the `live_e2e.py` tier only — even when running the tests from WSL, the client process runs on the **Windows host**; the middleware resolves `/mnt/c/...` paths and rewrites loopback connects to the WSL2 VM IP automatically.

### Quick Start — Unit & Sandbox Tests (no server needed)

Run from the workspace root:

```bash
# WSL / Linux
python3 -m unittest discover -s nanos-middleware/scripts/tests -p "test_*.py" -v
```

```powershell
# Windows PowerShell
python3 -m unittest discover -s nanos-middleware\scripts\tests -p "test_*.py" -v
```

Or use the cross-platform convenience runner (identical behavior on both):

```bash
python3 nanos-middleware/scripts/tests/run_all.py -v
```

Unit tests cover log parsing, path translation (`to_wsl_path`, `/mnt/c` fallbacks, WSL2 IP rewriting), process detection, IPC token handling, log discovery fallbacks, and CLI dispatch — all in isolation. The sandbox tier additionally boots a fake `NanosWorldServer.sh` stub inside a temporary directory and drives the real middleware through the full start → signals → authenticated `exec` → stop lifecycle. Both tiers run entirely in temporary directories; **the workspace `.logs/` is never touched**.

### Server End-to-End Test (real server binary, no client, manual run)

Requires only the **Nanos World Server binary** (`.sh` on Linux/WSL or `.exe` on Windows) — no client installation needed. It temporarily replaces the workspace `Config.toml` with a **zero-package** configuration (restored afterwards), so it only exercises the built-in console commands and never depends on custom packages (no `agent-tools`, no `lua_run`). It boots the real server, waits for the `server_ready` signal, verifies `signals.json` state and `server status`, then runs authenticated IPC command round trips with built-in commands (`players` → "There is no Player connected.", `chat <marker>` → marker echoed in the server log, `log_level 2` → change confirmed) and verifies only the default map package was loaded. It finishes by stopping the server and verifying all state files are cleaned up.

```bash
# WSL / Linux
python3 nanos-middleware/scripts/tests/server_e2e.py

# Windows PowerShell
python3 nanos-middleware\scripts\tests\server_e2e.py
```

The file name deliberately has no `test_` prefix, so `unittest discover` never picks it up; invoke it explicitly.

**Safety rules (read before running):**
- Run from the workspace root so the middleware finds the server executable and writes `.logs/` in the right place.
- **The test aborts if a server is already running** — the middleware's single-instance logic would otherwise stop your active session.
- **The workspace `Config.toml` is temporarily replaced with a zero-package test configuration and always restored afterwards** (even on failure).
- All spawned processes are stopped in a `finally` block, even on failure.

Options:

| Option | Default | Description |
|--------|---------|-------------|
| `--offline` / `--online` | offline | Server Steam mode |
| `--server-exe <path>` | auto-detect | Custom server binary/script |
| `--timeout <sec>` | `300` | Process auto-stop timeout |

Environment variables fall back into the flags above: `NANOS_TEST_SERVER_EXE`, `NANOS_TEST_SERVER_TIMEOUT`.

### Live End-to-End Test (real server + client, manual run)

Client-focused: it temporarily replaces the workspace `Config.toml` with a **zero-package** configuration (restored afterwards, no custom package dependencies), boots a real server (`--offline`), spawns one lightweight client (`-nullrhi -log`), waits for the `client_connected` signal, stops the client, waits for `client_disconnected`, then validates the client log flush after stop. The server-only lifecycle (IPC command round trips, status checks) is covered by `server_e2e.py` instead. Expect 2–5 minutes.

```bash
# WSL / Linux
python3 nanos-middleware/scripts/tests/live_e2e.py

# Windows PowerShell
python3 nanos-middleware\scripts\tests\live_e2e.py
```

To verify Windows client ownership across two contexts, run
`python scripts/tests/live_e2e.py --client-contexts --timeout 600` from the middleware
repository, or use its workspace-qualified path. The offline test launches two
clients, stops the first context, verifies that the second remains connected,
then cleans up both contexts and restores Config.toml. Tracking selects the
uniquely tagged `NanosWorld-Win64-Shipping.exe` game process; `NanosWorld.exe`
is its launcher. Native process queries, Taskkill, and background monitors run
without opening helper console windows.
Add `--context-timeout 3` to exercise the timeout watcher instead of an explicit stop.

The file name deliberately has no `test_` prefix, so `unittest discover` never picks it up; invoke it explicitly.

**Safety rules (read before running):**
- Run from the workspace root so the middleware finds the server executable and writes `.logs/` in the right place.
- **The test aborts if a server or client is already running** — the middleware's single-instance logic would otherwise stop your active session.
- **The workspace `Config.toml` is temporarily replaced with a zero-package test configuration and always restored afterwards** (even on failure).
- All spawned processes are stopped in a `finally` block, even on failure.

Options:

| Option | Default | Description |
|--------|---------|-------------|
| `--offline` / `--online` | offline | Server Steam mode |
| `--server-exe <path>` | auto-detect | Custom server binary/script |
| `--client-exe <path>` | Steam default | Custom client executable |
| `--connect host:port` | `127.0.0.1:7777` | Server address for the client |
| `--timeout <sec>` | `300` | Process auto-stop timeout |

Environment variables fall back into the flags above: `NANOS_TEST_SERVER_EXE`, `NANOS_TEST_CLIENT_EXE`, `NANOS_TEST_LIVE_TIMEOUT`.

### Troubleshooting

- **`Server executable not found`** — the server binary is located automatically by walking up from the current directory and from the middleware repo's parent. If it is still not found, pass `--server-exe` with an explicit path.
- **`Client executable not found`** — install Nanos World on the Windows host via Steam, or pass `--client-exe`.
- **Live tests abort with "already running"** — stop your instances first with `python3 nanos-middleware/scripts/runner.py server stop` / `client stop`.
- **`chat` marker not found in the server log** (`server_e2e.py`) — the built-in `chat` command echoes its message to the server console; if it is missing, the IPC round trip or log capture is broken (verify the server was started via `runner.py server start` so it writes `.logs/server_stdout.log`).
- **`players` reports unexpected output** (`server_e2e.py`) — expected with zero packages loaded: `There is no Player connected.`; the suite replaces `Config.toml` with a zero-package configuration for this.
- **Sandbox tests skip on Windows** — expected: the stub-server tier needs a POSIX shell; run the live tiers instead (`server_e2e.py` needs no client).
- **Port 28888 bind retries** — IPC daemons from previous sessions release the port within ~2s; the middleware retries the bind for 10s and the sandbox tests warm up deterministically against the current session's daemon.

---

## License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.

### Client crash and hang detection

Client launches start a Windows Python monitor (native Windows or WSL; configure
`NAT_WINDOWS_PYTHON` if needed). It polls the tracked process tree every 0.5s,
retains process handles for exit codes, detects error dialogs (`#32770`, fatal
error/crash titles) and descendant CrashReportClient processes, and disables
QuickEdit on each available client console. No global console registry settings
are changed. Monitor snapshots and diagnostics live in
`.logs/client_health_<launcher-pid>.json` and its `.log` sibling.

The companion `middleware` package sends client heartbeats every two seconds.
The server reports their measured age; ages over eight seconds identify
`CLIENT_HUNG` and include Enter/Escape/restart recovery advice. Reload resets
heartbeat state and disconnect removes the player. Update the companion package
together with the Python middleware to enable this check.

`signals wait --client-connected/--client-ready` checks health before accepting
previously logged readiness. It exits 1 on `CLIENT_CRASHED`, `CLIENT_EXITED` or
`CLIENT_HUNG`, prints recent server log context, and saves structured failures
in `signals.json`. Server-only and disconnect waits do not reject client exits.
This is a readiness check, not a continuous supervisor after a successful wait.
Remote clients get heartbeat checks but only locally tracked clients get native
window/exit-code checks. Without the native monitor, PID death is still detected,
but exit codes cannot be recovered retroactively. Start a new client attempt or
stop failed clients to retire their tracked state.

The CI unit/sandbox suite simulates modal crashes, access-violation exits,
heartbeat loss/recovery, stale-ready rejection, and force-killing a frozen client.
For a manual QuickEdit fixture: start a light client, wait for readiness, confirm
clicking its console does not stop heartbeats, then temporarily enable QuickEdit
in **that console's** Properties and select text. While it is selected, run
`signals wait --client-ready --count 2 --timeout 30` (with one client connected).
Expect `CLIENT_HUNG` after eight seconds without ticks. Press Enter/Escape to
verify recovery, or `client stop` to verify forced cleanup; restart afterwards to
restore protection. Do not enable QuickEdit globally.

IPC connections retry connection-refused errors within the command's existing
`ipc_timeout` budget because server readiness can precede the command daemon's
bind. Commands are sent once; errors after sending never trigger replay.

### Client reconnect after a server restart

A client connects exactly once, at launch, through the game's command line
(`NanosWorld.exe +connect <host>:<port>`, which this middleware generates from
`--connect`/the resolved server address). Nothing re-issues that command: the
engine has no reconnect call, and the middleware cannot attach an already-running
client process to a different server. **Restarting the server therefore always
requires restarting its clients.**

The failure is easy to misread because nothing crashes:

| Observation | Meaning |
| :--- | :--- |
| `client status` reports `RUNNING` with the old `connect:` target | The process is alive; it is not connected to the new server. |
| `server exec list_players` / `signals status` report `clients_connected: 0` | The new server has no players. |
| `signals wait --client-ready` runs to its full timeout | Readiness never arrives because no client is connected; this is not a hung or crashed client. |
| Server log shows no `Player '...' has connected!` for the new session | Confirms the client never re-joined. |

Recovery sequence after any `server start`:

```bash
python3 nanos-middleware/scripts/runner.py client stop
python3 nanos-middleware/scripts/runner.py client start --count 1 --timeout 3600
python3 nanos-middleware/scripts/runner.py signals wait --client-ready --count 1 --timeout 120
```

Notes for follow-up work in the same session:

- A relaunched client receives a **new, higher player ID**; IDs are never reused,
  so re-read `list_players` before `client_lua_run <id>` or any other ID-targeted
  command.
- Re-run `package reload all` after the client reconnects before dispatching
  client Lua or client tests, then wait for `client-ready` again.
- Client auto-stop can kill a client while the server keeps running. `client
  status` surfaces the recorded `[Auto-Stop]` note, and readiness waits report it
  on timeout, so an auto-stopped client is distinguishable from a disconnected one.

### Workspace, instance visibility, and recovery

CLI commands resolve a stable server workspace by walking up from the caller's
working directory to a server executable, then falling back to the middleware
repository's parent. For another installation or an unrelated working directory,
select it explicitly **before the subcommand**:

```bash
python3 /path/to/nanos-middleware/scripts/runner.py --workspace /path/to/server server start --offline --timeout 600
python3 /path/to/nanos-middleware/scripts/runner.py --workspace /path/to/server server status
python3 /path/to/nanos-middleware/scripts/runner.py --workspace /path/to/server exec players
```

All CLI state, logs, signals and IPC credentials then use that workspace's
`.logs/`. Relative completion-file paths use the workspace; `--file` and `--exe`
paths resolve from the caller's directory. Direct Python module APIs retain their
current-directory behavior. There is one active server/IPC channel per host;
`--workspace` selects state, not a separate network namespace or IPC port.

The server and command daemon launch in detached sessions with redirected I/O.
A separate, instance-scoped auto-stop process survives the starting shell.
`server start` waits for an authenticated, command-free IPC readiness probe;
engine readiness still requires `signals wait --server-ready`. State includes an
instance ID, workspace, launching PID, Linux PID namespace/boot ID, process start
identity, configured ports and IPC PID. Status prints the instance and owner.
Status never deletes state just because it cannot see the process. A sandbox's
supervisor can still kill detached descendants or hide PIDs; ordinary shell
detachment cannot override that supervisor. In an agent environment, launch from
a persistent host execution context, and use that same host context for process
recovery. When its state/token are readable, `exec` can use authenticated IPC even
if the querying context cannot enumerate the server PID.

If the owning sandbox namespace has been destroyed, a later invocation cannot
re-adopt that server. A durable broker outside the sandbox would be required to
guarantee survival across that boundary; issue #23 remains deferred for that
scope. Keep the retained session alive for current sandbox workflows.

### Client ownership contexts

Select a stable context with `runner.py --client-context probe client start`
and use the same `--client-context probe` for status, stop, signals, windows and
session commands. `NANOS_CLIENT_CONTEXT=probe` is the equivalent environment
setting and is inherited by session workers and timeout watchers. Names contain
1–64 letters, digits, underscores or hyphens. Named contexts store records in
`.logs/clients/<context>.json`; the default `standalone` context retains
`.logs/clients.json` for existing CLI users. Contexts share the same server and
Windows installation. Use distinct names for independent sessions.

Windows/WSL launches require a successful, bounded PowerShell CIM process query.
Each launch carries a random command-line marker; attribution requires exactly
one new process with that marker, an executable path and creation timestamp.
Stop and timeout verify that identity again before sending a PID-specific kill.
Untracked clients are never stopped, even when the context has no records;
`client stop --pid` also requires ownership by the selected context. Cache clear
does not stop clients. State writes are atomic and context mutations are locked.

`CLIENT_HOST_UNAVAILABLE` means host inspection failed, including WSL interop
errors such as `UtilBindVsockAnyPort`; it does not establish missing Steam or a
client exit. No launch occurs after a failed preflight. An attribution failure
after spawning returns `CLIENT_PID_UNRESOLVED`: the wrapper PID is recorded only
as a diagnostic, with no monitor or timeout kill scheduled. Inspect the Windows
host before retrying, because the client may have launched. Inaccessible and
unresolved records are preserved. Legacy PID-only records remain readable but
cannot authorize stopping a process; verify and stop them manually on the host.
Once host inspection works again, status/start/stop can resolve a unique process
with the saved launch marker. This recovery does not retroactively schedule a
timeout watcher; stop that recovered client explicitly when finished.

### Durable Windows host for WSL sandboxes

If sandboxed Windows commands fail with `UtilBindVsockAnyPort ... socket failed 1`,
bootstrap the host bridge **outside the sandbox**, using Linux Python in WSL:

```bash
python3 nanos-middleware/scripts/runner.py host start
python3 nanos-middleware/scripts/runner.py host status
```

In Codex, use an allowed `exec_command` with `sandbox_permissions: require_escalated`
for `host start`. It starts detached Windows Python once. Subsequent sandbox
client and window commands automatically use authenticated workspace files;
they no longer need direct Windows interoperability. Client identity checks,
launch markers, ownership contexts and WSL connect-address rewriting still apply.
Steam checks, game launch/stop, window operations, health monitoring and timeout
watchers run on Windows. The host and its watchers survive Linux launcher exits
and disposable sandboxes. Server operations still require a retained session.

The host permits only the client executable selected at startup. Select Windows
Python with `host start --python-exe PATH` or `NAT_WINDOWS_PYTHON`, and select a
client with `host start --exe PATH`. Use `host stop` before changing the configured
client. `host stop` stops the bridge without killing game processes or their
watchers; stop owned clients first. Bootstrap again after Windows/WSL restarts.
Heartbeat failure preserves tracking and reports host unavailability. Timed-out
launches preserve their marker for reconciliation; requests are never replayed.

Native timeout watchers stop verified games without editing shared tracking files:
Windows and Linux locks cannot coordinate over a WSL UNC share. The next Linux
`client stop` or `client start` retires confirmed dead records. Native Windows
clients without the bridge retain their existing watcher behavior.

Run the WSL live regression **inside a retained sandbox invocation**:

```bash
python3 -u nanos-middleware/scripts/tests/wsl_e2e.py --require-blocked-interop
```

This manual suite requires the bridge and real server/client installations. It
checks that direct WSL interoperability fails while real clients reach readiness,
then verifies status, native windows, two independent contexts, isolated stopping,
and watcher/monitor survival after launcher exit. It temporarily loads only the
`middleware` package, restores `Config.toml`, and stops its own clients/server.
Omit the flag in unrestricted WSL. Run unit/sandbox and live suites sequentially;
their servers share ports.

### Agent tool sessions

For tool sandboxes that create a fresh PID namespace per invocation, keep one
interactive invocation open with the persistent command loop:

```bash
python3 nanos-middleware/scripts/runner.py --workspace /path/to/server session
```

Keep the tool invocation alive and send subsequent requests through its existing
stdin handle. In Codex, start it with `exec_command` (`tty: true`, a short
`yield_time_ms`), retain its returned `session_id`, and use `write_stdin` with that
same ID. Starting another shell command for each request creates another
namespace. The tool session ID and each JSON request ID are distinct.

Send one JSON object per line through that invocation's stdin, inspect the
matching result and its `exit_code`, then send the next dependent request:

```json
{"id":"start","argv":["server","start","--offline","--timeout","600"]}
{"id":"ready","argv":["signals","wait","--server-ready","--timeout","30"]}
{"id":"test","argv":["exec","collider ptest collider","--wait-for","Summary:","--timeout","60"]}
{"id":"stop","argv":["server","stop"]}
```

The first reply has `event: "ready"`. Each request then produces a JSON reply
with `event: "result"`, its `id`, `exit_code` and captured `output`. A failed
request does not terminate the loop. For multiline Lua, use
`{"argv":["exec","--lua","-"],"stdin":"local x = 1\nprint(x)"}`;
request input cannot consume later command lines. Commands execute in bounded
worker processes inside the retained namespace, without a new shell or namespace. The workspace stays fixed; nested sessions
are rejected. Relative file paths resolve in the selected workspace. Each request
has a 180-second watchdog by default; an optional JSON `"timeout": 240` changes
that bound (maximum one day) independently of a command's `--timeout`. Set it above the requested
readiness/completion wait. A watchdog terminates that worker and returns
`SESSION_WATCHDOG` for its ID, allowing the next request to run. Delivery or
completion can remain unknown; inspect logs before retrying. Requests are
sequential, so status queued behind a command runs after its result/watchdog.
`{"id":"close","argv":["session-close"]}` ends the loop without stopping
servers or clients.

Send explicit server/client stop requests before closing stdin. EOF exits the
loop without stopping pre-existing processes; normal auto-stop timeouts apply,
and a sandbox supervisor may kill descendants when the invocation ends. This
mode cannot escape host restrictions or repair an already inaccessible instance.
Windows client control still requires working Windows interoperability and a
host process/window monitor.

### File sessions for tools without writable stdin

Keep a long-lived tool invocation running the file transport. Later tool calls
only append requests and read replies; they do not need access to its stdin:

```bash
python3 nanos-middleware/scripts/runner.py --workspace /path/to/server session \
  --request-file .logs/agent-requests.jsonl \
  --response-file .logs/agent-responses.jsonl
```

Both files must be inside the selected workspace. Sandbox invocations may have
separate `/tmp` mounts. File mode still requires the launching invocation or
host context to remain alive; it cannot survive a supervisor destroying its
namespace. Use stdin mode when the tool can feed the retained stdin handle.

Append one complete JSON object and newline per request, then read its matching
`event: "result"` and `exit_code` before sending a dependent request. For example,
from the workspace in a later tool call:

```python
import json
from pathlib import Path

request = {"id": "start-1", "argv": ["server", "start", "--offline", "--timeout", "600"]}
with Path(".logs/agent-requests.jsonl").open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(request) + "\n")
```

Read `.logs/agent-responses.jsonl` line by line, ignoring incomplete/invalid JSON
and unrelated IDs. Use unique IDs; restarting a reader must not treat an old
result as the answer to a new request. The reply format matches stdin mode.
Follow with `signals wait --server-ready`, `exec`, optional client start and
`signals wait --client-ready`, explicit process stop requests, then
`session-close`. Client launches require Windows host access where applicable.

A partial trailing request waits for completion. After 30 seconds without
growth (`--partial-timeout` changes this), it returns `PARTIAL_REQUEST` with a
null ID; append a newline before submitting the next request. Malformed complete
lines return an error and the loop continues. Serialize writers to prevent
interleaved JSON. Keep both files append-only; truncating/replacing the request
file stops the session. Use a new file pair when retiring an old stream.

The response's `.cursor` stores the consumed request offset and any in-flight
ID; `.lock` permits one session consumer. Restart with the same pair to resume
without replaying consumed commands. An in-flight request interrupted before
checkpointing its result returns `SESSION_INTERRUPTED` for its ID, with unknown
delivery/completion, and is not replayed. A crash between result append and
checkpoint can yield both a prior result and an interrupted-result diagnostic;
readers should retain those diagnostics and inspect logs. A damaged trailing
response is separated before new replies; readers must tolerate that line.
Transport restarts do not restore processes killed by sandbox cleanup.

If the sandbox prints `WSL ... UtilBindVsockAnyPort ... socket failed 1`, or can
only track a short-lived launcher wrapper, check Windows host access separately.
The session keeps Linux Server processes visible; it does not grant access to
Windows processes or windows. Use an allowed host context for Client
launch/status/stop when needed, and keep Server commands and Client-ready waits
in the retained Server session. Verify launch success and fresh Client readiness
before dispatching tests, including after `package reload all`. An unavailable
host query is not evidence that Steam is stopped, and a wrapper exit is not
proof of a real Client crash.

The fallback for an older checkout without `session` is one retained interactive
shell running ordinary CLI commands. Namespace failures can persist across
middleware versions; establish the execution-context workaround before
attributing them to a regression or rolling back. See
[agent workflow](AGENTS.md#agent-sandbox-sessions) for the step-by-step procedure.

Steam process inspection remains an early check when available. If inspection
is unavailable, the client launches and its native window monitor watches for
Steam-required dialogs, including their child text, within the tracked client
process tree. A recognized dialog reports `STEAM_NOT_RUNNING` to readiness
waits. Unknown inspection is not proof Steam is absent. Without host monitor
access, dialog detection remains unavailable; generic unrecognized error modals
retain the existing crash diagnostic.

When configured game TCP/UDP or query UDP ports cannot be bound, status reports
`UNTRACKED` or `INACCESSIBLE` and start refuses to launch another instance. Linux
socket ownership uses `/proc/net` and `/proc/<pid>/fd`; no `ss`/`fuser` installation
is required. Signals and log inspection also explain visibility problems. An
unknown owner stays unknown; the middleware does not kill unrelated listeners.

```bash
# Stop this workspace's tracked, verified server.
python3 nanos-middleware/scripts/runner.py server stop
# Recover a visible, verified NanosWorldServer owning the configured ports.
python3 nanos-middleware/scripts/runner.py server stop --force
# Target a known, verified server PID explicitly.
python3 nanos-middleware/scripts/runner.py server stop --force --pid 1234
# Kill a verified stale server immediately, skipping graceful shutdown.
python3 nanos-middleware/scripts/runner.py server stop --force --kill --pid 1234
# Recover the recorded idle middleware session after its server has exited.
# Run from the Linux host if the session belongs to another sandbox namespace.
python3 nanos-middleware/scripts/runner.py server stop --force --stale-session
```

Default stop/start do not stop untracked servers. Recovery verifies the process
is a server executable or server script, rejects unrelated PIDs and reused
tracked PIDs, and signals exact PIDs. If port owners are hidden or inaccessible,
repeat recovery in the owning PID namespace/host with sufficient permissions.
Avoid `pkill -f` patterns, which can match an agent's invoking shell.
`--kill` sends SIGKILL on Linux or uses `taskkill /F /T` on Windows and confirms
the server has exited before clearing its tracked state. It retains the same
process verification and namespace checks as ordinary stopping; use the owning
host context when the server is invisible inside an agent sandbox.
`--stale-session` discovers the retained runner using the recorded namespace
and workspace, kills that session, and clears stale server tracking. It refuses
recovery while a server, occupied game port, or active session worker remains,
and preserves state when host visibility or process ownership cannot be verified.

### Completion files and timeout diagnostics

```bash
python3 nanos-middleware/scripts/runner.py exec "vnetbench performance" \
  --wait-for-file benchmarks/perf/expected-report.json --timeout 200
# Optionally require the changed file to be at most five seconds old.
python3 nanos-middleware/scripts/runner.py exec "my_command" \
  --wait-for-file report.json --wait-for-file-max-age 5 --timeout 60
```

Use an exact report path emitted by your command. A file that already existed at
command issue does not satisfy the wait unless its mtime advances; a newly
created file does. `--wait-for-file` and `--wait-for` are mutually exclusive.
Timeouts print the last twenty command-era log lines (bounded to 16 KiB), and
file waits also print the target's before/after mtime. Exec failures return a
nonzero CLI exit status, including IPC authentication failures.

`--wait-for` is a case-insensitive **literal substring**, not a regular expression.
For example, `collider|Summary|benchmark` searches for those literal characters.
Current local command markers are:

| Command | Literal completion marker |
| --- | --- |
| `collider ptest <package>` | `Testing Session Finished` or `Summary:` |
| `collider testfile <package>/Server/Tests/<file>.lua` | `Testing Session Finished` or `Summary:` |
| `vnetbench <mode>` that writes a report | `[VNetBench] Report written to:` |
| `package reload all` | Follow with `signals wait --client-ready`; no guessed log marker |

> [!WARNING]
> **Never use `--wait-for "Finished in"`.** Collider emits `=== Collider Testing Session Finished: <package> ===` and `Summary: <passes> passes, <errors> errors, <skips> skips`. It never outputs `"Finished in"` (a common external test runner misconception). Waiting for unlogged patterns will cause the runner to block until `--timeout` expires.

A report's creation proves the command wrote the artifact; check its contents or
test error count to determine whether the underlying work passed.

### IPC response timeouts and retries

New server launches record IPC protocol v2. Each command carries a random request
ID; the daemon reserves that ID before writing to the console and caches the
response. A socket failure triggers one retry with the same ID after a short
backoff. `exec --verbose` prints retry diagnostics. Cached replies do not execute
the command again; cache retention covers the most recent 128 requests, with up
to 256 KiB of output per request. Inspect the server log for larger output.
Restart an older server launch to enable v2; legacy daemons only retry connection
refusal before sending and never automatically replay a sent command.

IPC output collection stops after two seconds even with continuous log growth.
Use `--wait-for` or `--wait-for-file` to observe longer jobs completing. If both
attempts fail, diagnostics distinguish a fresh console echo (`delivered
(response lost)`), a failure before sending (`not delivered`), and a sent request
without an echo (`delivery unknown`). Missing buffered log output cannot prove
non-delivery. A verified live tracked server is reported as alive instead of
showing its own occupied ports as an inaccessible-instance failure.

`client status` retains process liveness and adds local connection classification.
Clients launched against the local server record its instance ID; an instance
change yields `DISCONNECTED (server restarted)` and client readiness waits fail
with `CLIENT_DISCONNECTED` plus the stop/start recovery sequence. Older launch
records use spawn time versus server start time. A fresh launch with an empty
roster is `CONNECTING`; a previously populated empty roster is disconnected.
With one tracked local client and one server connection, `CONNECTED` describes
the observed roster. Multiple clients lack a verified PID-to-player mapping and
report `UNKNOWN` with connection/tracked counts; remote targets report unknown.
These roster labels do not establish that an individual PID is healthy. Native
crash/heartbeat diagnostics still apply to readiness. Historical auto-stop
output shows at most three notes plus a count; `client status --verbose` shows
all notes. Server start prints the recovery hint when client launch records
remain. No automatic client restart/reconnect is performed.
