# nanos-middleware

Python middleware for running the **Nanos World** Server and Client through a single command-line interface.

The middleware lets AI agents and developers control the Nanos World Server and Client processes, execute console commands (`package reload all`, `lua_run`, `client_lua_run`), wait on deterministic runtime signals (instead of guessing sleep durations), spawn lightweight debugging clients, enforce single-instance constraints, inspect WebUIs, capture Windows client windows, and read game logs.

Two setups are supported:

- **Windows** — run the middleware and the server natively on Windows (the client runs through the standard Steam install path).
- **WSL** — run the middleware and the server inside WSL (or WSL2) while the Windows Nanos World client runs on the host. The middleware automatically resolves `/mnt/c/...` paths and rewrites loopback connect targets to the WSL2 VM IP.

---

## Overview

`nanos-middleware` provides a unified `runner.py` entry point (under `scripts/`) composed of several modules:

| Module | Responsibility |
|--------|----------------|
| `runner.py` | Unified CLI entry point (`host`, `session`, `server`, `exec`, `client`, `signals`, `logs`, `webui`, `windows`) |
| `server.py` | Nanos World Server lifecycle: start, stop, status, console command execution via an authenticated IPC daemon (`127.0.0.1:28888`), single-instance enforcement, and auto-stop timeout |
| `client.py` | Nanos World Client lifecycle: spawn lightweight debugging clients (`-nullrhi -log`), WSL2 networking (`+connect` IP rewriting), real-PID resolution, cache clearing, graceful shutdown |
| `signals.py` | Deterministic runtime signal detection (`server_started`, `steam_connected`, `server_ready`, `client_connected`, `client_ready`, `client_disconnected`) and `signals wait` blocking |
| `webui.py` | Requests to the runtime package for WebUI listing, DOM inspection, JavaScript expression evaluation, and DevTools windows |
| `window_capture.py` / `windows_capture_host.py` | Windows client window discovery and PNG screenshots, with process ownership checks |
| `read_logs.py` | Server/client log discovery, tailing, grep filtering, `--since` timestamp filtering, and cleanup with 0-byte/archived-log fallbacks |
| `windows_host.py` | Durable Windows host bridge for sandboxed WSL clients |
| `session_transport.py` | Long-lived tool session loops via stdin or JSONL workspace files |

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
python3 nanos-middleware/scripts/runner.py exec "<command>"  # e.g. "package reload all", lua_run, client_lua_run (alias: server exec)
python3 nanos-middleware/scripts/runner.py exec "<command>" --wait-for "Testing Session Finished" --timeout 120  # or --wait-for-file <path>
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

### Multiline Lua & Script Execution

Execute Lua files or scripts directly via `exec --file` or standard input:

```bash
# Server Lua evaluation from file
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua

# Targeted client Lua evaluation (e.g. Player ID 1)
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua client_lua_run 1

# Package execution
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua package run my-package

# Interactive or piped stdin stream
python3 nanos-middleware/scripts/runner.py exec --lua - < /tmp/probe.lua
```

A multiline request beginning with `lua_run`, `client_lua_run [id]`, or `package run <package>` is treated as one complete Lua script, encoded into a single console line, and loaded in text mode with the execution environment. Separate console commands must be submitted as distinct requests. Files with `.lua` extension are automatically treated as raw Lua source; other file types are treated as console commands unless `--lua` is specified.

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

## Operational Guidelines & Agent Tool Sessions

For in-depth operational architecture, client ownership contexts, persistent agent sandbox loops (stdin/JSONL file transports), crash/hang detection, and server recovery rules, consult:
- **[AGENTS.md](AGENTS.md)** — Comprehensive runtime rules, sandbox transport protocols, and error-handling reference.
- **[docs/security.md](docs/security.md)** — IPC authentication and Windows host bridge security architecture.

---

## License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.
