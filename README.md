# nanos-middleware

Python middleware for running the **Nanos World** Server and Client through a single command-line interface.

The middleware lets AI agents and developers control the Nanos World Server and Client processes, execute console commands (`package reload all`, `lua_run`, `client_lua_run`), wait on deterministic runtime signals (instead of guessing sleep durations), spawn lightweight debugging clients, isolate runtime sessions, inspect WebUIs, capture Windows client windows, and read game logs.

An importable explicit-context API supports manager-backed parallel runtimes;
`runner.py` remains a standalone single-session adapter with no manager required.
See [parallel runtime API and standalone operation](docs/parallel-runtime.md) for
ownership, checkpoints, Windows cache limitations and integration examples.

Two setups are supported:

- **Windows** — run the middleware and the server natively on Windows (the client runs through the standard Steam install path).
- **WSL** — run the middleware and the server inside WSL (or WSL2) while the Windows Nanos World client runs on the host. The middleware automatically resolves `/mnt/c/...` paths and rewrites loopback connect targets to the WSL2 VM IP.

---

## Overview

`nanos-middleware` provides a unified `runner.py` entry point (under `scripts/`) composed of several modules:

| Module | Responsibility |
|--------|----------------|
| `runner.py` | Unified CLI entry point (`host`, `session`, `server`, `exec`, `client`, `signals`, `logs`, `webui`, `windows`) |
| `server.py` | Nanos World Server lifecycle: start, stop, status, console command execution via an private authenticated per-run helper, context ownership, and auto-stop timeout |
| `client.py` | Nanos World Client lifecycle: spawn lightweight debugging clients (`-nullrhi -log`), WSL2 networking (`+connect` IP rewriting), real-PID resolution, cache clearing, graceful shutdown |
| `signals.py` | Deterministic runtime signal detection (`server_started`, `steam_connected`, `server_ready`, `client_connected`, `client_ready`, `client_disconnected`) and `signals wait` blocking |
| `webui.py` | Requests to the runtime package for WebUI listing, DOM inspection, JavaScript expression evaluation, and DevTools windows |
| `window_capture.py` / `windows_capture_host.py` | Windows client window discovery and PNG screenshots, with process ownership checks |
| `read_logs.py` | Server/client log discovery, tailing, grep filtering, `--since` timestamp filtering, and cleanup with 0-byte/archived-log fallbacks |
| `windows_host.py` | Durable Windows host bridge for sandboxed WSL clients |
| `durable_session.py` | Opt-in systemd host session for disposable Linux/WSL sandboxes |
| `session_transport.py` | Long-lived tool session loops via stdin or JSONL workspace files |

The middleware is designed to be run from the **Nanos World Server root directory** (the workspace root), where standalone mode writes state and logs to `.logs/standalone/` and auto-detects the server executable (`NanosWorldServer.sh` / `NanosWorldServer.exe`).

For full operational rules (ownership constraints, client log limitations, signal semantics, and failure handling), see [NAT-AGENTS.md](NAT-AGENTS.md). For security considerations (IPC session authentication), see [docs/security.md](docs/security.md).

---

## Prerequisites

- **Python 3.11+** on `PATH`. No external pip dependencies required.
- **Nanos World Server**: server executable in the workspace root (`NanosWorldServer.sh` / `NanosWorldServer` on Linux/WSL, `NanosWorldServer.exe` on Windows).
- **`middleware` runtime package (mandatory for NAT runtime work)**: install in `Packages/middleware/` and list it in server `Config.toml` `[game].packages`. It provides client readiness, Lua diagnostics, client error forwarding, and the WebUI inspection bridge.
- **Nanos World Client (Windows)** — for client management only: installed via Steam at `C:\Program Files (x86)\Steam\steamapps\common\nanos-world\NanosWorld.exe`, or at `C:\Program Files (x86)\Steam\steamapps\common\nanos-world-playtest\NanosWorld.exe` for playtest-only accounts. The middleware prefers the regular install and falls back to the playtest install. Client launches default to `-steam_app=playtest` (override via `--extra-args`). When running under WSL, the middleware resolves `/mnt/c/...` paths and rewrites loopback connect targets to the WSL2 VM IP automatically.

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
python3 nanos-middleware/scripts/runner.py server start [--timeout 1200] [--offline] [--exe PATH] [--port PORT] [--custom-settings "SETTINGS"] [--extra-args "ARGS"]
python3 nanos-middleware/scripts/runner.py server status
python3 nanos-middleware/scripts/runner.py status  # Unified JSON snapshot of server, clients, session, and host
python3 nanos-middleware/scripts/runner.py exec "<command>"  # e.g. "package reload all", lua_run, client_lua_run (alias: server exec)
python3 nanos-middleware/scripts/runner.py exec "<command>" --wait-for "Testing Session Finished" --timeout 120  # or --wait-for-file <path>
python3 nanos-middleware/scripts/runner.py server stop

# Client lifecycle
python3 nanos-middleware/scripts/runner.py client start [--timeout 1200] [--light | --full] [--count N] [--connect HOST:PORT] [--extra-args "ARGS"]
python3 nanos-middleware/scripts/runner.py client status
python3 nanos-middleware/scripts/runner.py client stop
python3 nanos-middleware/scripts/runner.py client stop --wait-disconnected --wait-timeout 30
python3 nanos-middleware/scripts/runner.py client cache-clear --package <package_name>   # force re-download of one package
python3 nanos-middleware/scripts/runner.py client cache-clear --all                       # wipe the whole client cache

# Operator Steam control (native Windows only; refuses with unsupported_platform elsewhere)
python3 nanos-middleware/scripts/runner.py steam status
python3 nanos-middleware/scripts/runner.py steam start
python3 nanos-middleware/scripts/runner.py steam restart
python3 nanos-middleware/scripts/runner.py steam restart --config PATH

# Deterministic runtime signals (replace arbitrary sleep/wait times)
python3 nanos-middleware/scripts/runner.py signals status
python3 nanos-middleware/scripts/runner.py signals wait --server-ready --timeout 120
python3 nanos-middleware/scripts/runner.py signals wait --client-connected --count 1 --timeout 90
python3 nanos-middleware/scripts/runner.py signals wait --client-ready --count 1 --timeout 90
python3 nanos-middleware/scripts/runner.py signals wait --client-disconnected --timeout 30

# Log inspection
python3 nanos-middleware/scripts/runner.py logs --target server [--lines 50 | --tail 50] [--grep PATTERN] [--since "YYYY-MM-DD HH:MM:SS"]
python3 nanos-middleware/scripts/runner.py logs --list
python3 nanos-middleware/scripts/runner.py logs --clean

# Attributed client output (bounded, paged, per-entry truncation)
python3 nanos-middleware/scripts/runner.py client output --player 7 [--json]
python3 nanos-middleware/scripts/runner.py client output --channel [--json]
python3 nanos-middleware/scripts/runner.py client output --cursor '{"run_id": "...", "artifact": "...", "inode": 1, "offset": 0}'
```

With no `--connect`, client start targets the live server owned by this standalone runtime; if none is available, it keeps the `127.0.0.1:7777` fallback. The default auto-stop timeout is 1200 seconds for light clients and 600 seconds for full clients.

`client stop --wait-disconnected` stops the selected owned client process(es), then waits for one new server disconnect event per stopped client. It uses the server run recorded when each client was launched and a fresh log checkpoint; it does not match by SteamID or Nanos UID, so identical offline identities can be counted independently. The wait requires clients launched against the current owned server (the default target or its loopback address); it refuses before stopping if the client belongs to another or an older server run. Any unrelated disconnect on that same server after the checkpoint also contributes to the event count. `--wait-timeout` defaults to 30 seconds. If the timeout expires, the client process is already stopped and the command returns failure because the server event was not observed.

---

## Documentation

Detailed guides live under `docs/`:

| Guide | Topics |
| --- | --- |
| [Lua Evaluation & Staging](docs/lua-evaluation.md) | `eval`, multiline/UTF-8 Lua, package-scoped evaluation, `8192`-byte inline limits, `--staged` client probes, and truncation diagnostics |
| [Command Waits & Outcomes](docs/command-waits.md) | `--wait-for`, `--wait-for-file`, `--require-outcome`, Collider `ptest` waits, echo filtering, and timeout diagnostics |
| [Attributed Client Output](docs/client-output.md) | `client output`, bounded paging, per-entry truncation marks, chunk return recipes, and log session capture |
| [WebUI & Window Capture](docs/webui-and-capture.md) | `webui` inspection/JS evaluation/DevTools and native Windows screenshots |
| [Operations, Sessions & Cleanup](docs/operations-and-cleanup.md) | Agent tool sessions, `handoff`, server memory limits, client launch failures, Steam auth exhaustion, and administrative cleanup |
| [Testing & Live Verification](docs/testing.md) | Unit/sandbox suite, zero-package & package-enabled server E2E, live gate, WSL verification, and troubleshooting |
| [Parallel Runtime API](docs/parallel-runtime.md) | Importable `Runtime` / `RuntimeContext` API, ownership, checkpoints, and Windows cache limitations |
| [Durable Host Session](docs/durable-session.md) | Opt-in systemd user-manager host session for disposable Linux/WSL sandboxes |
| [Steam Control](docs/steam-control.md) | Native Windows `runner.py steam status\|start\|restart`, cooldown floor, and state-file locality |
| [Security](docs/security.md) | IPC token authentication, process ownership, and Windows host bridge security |
| [Stale-State Recovery Tests](docs/testing-recovery.md) | Recovery test matrix and bridge repair verification |

For agent runtime rules, see [NAT-AGENTS.md](NAT-AGENTS.md). For repository development and CI conventions, see [AGENTS.md](AGENTS.md).

---

## License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.
