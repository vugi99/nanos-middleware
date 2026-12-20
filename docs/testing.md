# Testing and Live Verification

The middleware ships with a cross-platform test suite built exclusively on the Python **standard library `unittest` module — no pip packages, virtualenvs, or test frameworks required**.

| Tier | Files | Requires Nanos binaries | Default |
|------|-------|-------------------------|---------|
| Unit, integration & probe tests | `scripts/tests/unit/`, `scripts/tests/integration/`, `scripts/tests/probes/`, `tests/` | No (stub server scripts for sandbox/integration) | ✅ always (`scripts/tests/run_all.py`) |
| Required runtime gate | `scripts/tests/e2e/all/runtime_e2e.py` | Real server + client + middleware/collider packages | Required after agent changes; see `AGENTS.md` |
| Server end-to-end | `scripts/tests/e2e/server/server_e2e.py`, `server_package_e2e.py` | Yes — real server binary only (`.sh`/`.exe`) | ❌ manual / CI (`scripts/tests/e2e/server/run_all.py`) |
| Full server + client end-to-end | `scripts/tests/e2e/all/` (`live_e2e.py`, `runtime_e2e.py`, `two_servers_e2e.py`, `screenshot_e2e.py`, `webui_e2e.py`, `wsl_e2e.py`) | Yes — real server + client | ❌ manual (`scripts/tests/e2e/all/run_all.py`) |
| Combined E2E runner | `scripts/tests/e2e/run_all.py` | Yes — runs server-only and server+client tiers | ❌ manual run only |

### Prerequisites

- **Python 3.11+** on `PATH` in both environments (WSL and Windows PowerShell).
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

The runner ends with a `TEST SUMMARY` block reporting test, failure, error, skip
and skip-reason counts; the exit code still reflects the run result. Two opt-in
modes support automation and noise control:

```bash
# Exactly one versioned JSON document on stdout; human output goes to stderr.
python3 nanos-middleware/scripts/tests/run_all.py --json

# Suppress expected fixture stdout; failing tests still show tracebacks and the final summary.
python3 nanos-middleware/scripts/tests/run_all.py --quiet
```

The JSON document (schema_version 1) contains `success`, `counts` (`tests`,
`failures`, `errors`, `skipped`, `expected_failures`, `unexpected_successes`),
`skip_reasons` and `failures` (`kind`, `test`, `traceback`). `--tests-dir DIR`
runs a small alternate suite instead of the default test directories.

Both capture modes also redirect the underlying stdout file descriptor during
discovery and execution, so a fixture child process that inherits stdout cannot
corrupt the JSON document or the quiet summary. Descriptor-level output is
discarded on success; when the run fails, it is replayed to stderr as a bounded
`CAPTURED SUBPROCESS OUTPUT` section. Default mode leaves stdout untouched, so
fixture and child output still stream normally.

Unit tests cover log parsing, path translation (`to_wsl_path`, `/mnt/c` fallbacks, WSL2 IP rewriting), process detection, IPC token handling, log discovery fallbacks, and CLI dispatch — all in isolation. The sandbox tier additionally boots a fake `NanosWorldServer.sh` stub inside a temporary directory and drives the real middleware through the full start → signals → authenticated `exec` → stop lifecycle. Both tiers run entirely in temporary directories; **the workspace `.logs/` is never touched**.

The [stale-state recovery matrix](testing-recovery.md) checks bridge repair,
corrupt endpoints, request replay prevention, retained routes and runtime record
eviction. Native Windows tests also repair and restart disposable real bridges.

### Server End-to-End Test (real server binary, no client, manual run)

Requires only the **Nanos World Server binary** (`.sh` on Linux/WSL or `.exe` on Windows) — no client installation needed. It temporarily replaces the workspace `Config.toml` with a **zero-package** configuration (restored afterwards), so it only exercises the built-in console commands and never depends on custom packages (no `middleware`, no `lua_run`). It boots the real server, waits for the `server_ready` signal, verifies `signals.json` state and `server status`, then runs authenticated IPC command round trips with built-in commands (`players` → "There is no Player connected.", `chat <marker>` → marker echoed in the server log, `log_level 2` → change confirmed) and verifies only the default map package was loaded. It finishes by stopping the server and verifying all state files are cleaned up.

```bash
# WSL / Linux
python3 nanos-middleware/scripts/tests/e2e/server/server_e2e.py

# Windows PowerShell
python3 nanos-middleware\scripts\tests\e2e\server\server_e2e.py
```

The file name deliberately has no `test_` prefix, so `unittest discover` never picks it up; invoke it explicitly.

**Safety rules (read before running):**
- Run from the workspace root so the middleware finds the server executable and writes `.logs/` in the right place.
- **The test aborts if a server is already running** — these legacy live harnesses share their temporary workspace configuration.
- **The workspace `Config.toml` is temporarily replaced with a zero-package test configuration and always restored afterwards** (even on failure).
- All spawned processes are stopped in a `finally` block, even on failure.

### Package-Enabled Server End-to-End Test (real server + `middleware`, no client)

`scripts/tests/e2e/server/server_package_e2e.py` stages isolated offline server roots (without modifying the workspace `Config.toml`) with a checked-out `nanos-middleware-package` loaded as `Packages/middleware`, then runs correlated diagnostics (`lua_run`, `eval --file`, stdin, multiline/UTF-8, compile/runtime error codes, `list_players`, `list_entities`, `server_stats`, `list_packages`, `dump_table`, `dump_special`), reload, `--require-outcome`, `--wait-for-file`, invalid IPC token rejection, two-context isolation, and restart. Client-dependent paths stay outside this suite.

```bash
python3 nanos-middleware/scripts/tests/e2e/server/server_package_e2e.py \
  --server-root /path/to/server \
  --middleware-package /path/to/nanos-middleware-package \
  --output /path/to/new-output-dir
```

CI runs both `server_e2e.py` and `server_package_e2e.py` on `ubuntu-latest` and `windows-latest` in `.github/workflows/server-e2e.yml` (`fail-fast: false`), accepting an optional `middleware_package_ref` input on `workflow_dispatch` and uploading sanitized reports and logs.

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
python3 nanos-middleware/scripts/tests/e2e/all/live_e2e.py

# Windows PowerShell
python3 nanos-middleware\scripts\tests\e2e\all\live_e2e.py
```

To verify Windows client ownership across two contexts, run
`python scripts/tests/e2e/all/live_e2e.py --client-contexts --timeout 600` from the middleware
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
- **The test aborts if a server or client is already running** — these legacy live harnesses share their temporary workspace configuration.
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
- **`chat` marker not found in the server log** (`server_e2e.py`) — the built-in `chat` command echoes its message to the server console; if it is missing, the IPC round trip or log capture is broken (verify the server was started via `runner.py server start` to use its owned run log in `.logs/standalone/`).
- **`players` reports unexpected output** (`server_e2e.py`) — expected with zero packages loaded: `There is no Player connected.`; the suite replaces `Config.toml` with a zero-package configuration for this.
- **Sandbox tests skip on Windows** — expected: the stub-server tier needs a POSIX shell; run the live tiers instead (`server_e2e.py` needs no client).
- **IPC startup failures** — inspect the selected run's `ipc-<run>/helper.log`; each run has its own private endpoint and cannot reuse another session's channel.

### Additional Live E2E Suites & Unified Runners

All opt-in live suites live under `scripts/tests/e2e/`:

- **`scripts/tests/e2e/all/two_servers_e2e.py`**: Stages an isolated server root with dynamic free ports, starts two concurrent servers on distinct `port`/`query_port` pairs via separate `--client-context` names, swaps staged `Config.toml` between two probe packages without reloading Server 1, joins two lightweight clients simultaneously, and verifies single-client reconnect to Server 2.
- **`scripts/tests/e2e/all/screenshot_e2e.py`**: Stages an isolated offline server root, launches a `--full` client, and verifies `windows list` and `windows screenshot` (default framed, `--no-frame`, and explicit `--hwnd`) with valid PNG output.
- **`scripts/tests/e2e/all/webui_e2e.py`**: Stages an isolated offline server root with `Packages/middleware` and a minimal probe WebUI package, launches a `--full` client (or `--light` to skip native DevTools window checks), and verifies `webui list`, `webui inspect`, sync/async/error `webui eval`, `webui open-devtools` / `close-devtools`, and unknown UI ID error handling.

Use the unified E2E runners to execute suites in batch:

```bash
# Server-only E2E suites (server_e2e, server_package_e2e)
python3 nanos-middleware/scripts/tests/e2e/server/run_all.py --server-root /absolute/operator-server

# Server + client E2E suites (live_e2e, runtime_e2e, two_servers_e2e, screenshot_e2e, webui_e2e; add --include-wsl for wsl_e2e)
python3 nanos-middleware/scripts/tests/e2e/all/run_all.py \
  --server-root /absolute/operator-server \
  --host-dir /absolute/operator-server/.logs/windows-host

# Combined runner (both server-only and server+client tiers; supports --only server|all, --include-wsl, --fail-fast, --keep-staged)
python3 nanos-middleware/scripts/tests/e2e/run_all.py \
  --server-root /absolute/operator-server \
  --host-dir /absolute/operator-server/.logs/windows-host
```

Staged E2E suites (`server_package_e2e`, `two_servers_e2e`, `screenshot_e2e`, `webui_e2e`, `wsl_e2e`) automatically prune their staged `server/` directories on pass after moving any `<staged>/.logs` into `<output>/logs`, leaving only `report.json`, logs, and captured screenshots; failed runs retain the staged directory for debugging. Pass `--keep-staged` to retain staged server directories even on pass.

---

### Live WSL verification

Install the session manager from the matching source branch, bootstrap the durable
Windows host from an authorized host context, then run the opt-in suite:

```bash
python scripts/tests/e2e/all/wsl_e2e.py --server-root /workspace/server \
  --middleware-source /workspace/Packages/middleware \
  --collider-source /workspace/Packages/collider \
  --host-dir /workspace/server/.logs/windows-host --output /workspace/validation/wsl-run
```

The output directory must be new. The suite creates two manager-owned server roots,
uses fresh command/reload checkpoints, verifies correlated success/failure and peer
preservation, and retains a cleanup report. It never swaps the source Config.toml,
clears shared caches, or stops existing game processes. Failed/uncertain cleanup
makes the suite fail. Player build replies remain `unattributed` until a
process-to-player identity bridge is available.

### Required agent live verification

Run the isolated gate after middleware changes, from one retained host invocation:

```bash
python3 nanos-middleware/scripts/tests/e2e/all/runtime_e2e.py --server-root /absolute/operator-server \
  --host-dir /absolute/operator-server/.logs/windows-host \
  --output /absolute/operator-server/.logs/live-gate-<unique-run>
```

It authenticates the bridge before launching an engine, copies `middleware` and `collider` into a private server root, verifies server IPC, client readiness, shared Lua on both sides, middleware suites and fresh reload, then confirms owned cleanup. Shared configuration and sources are untouched. `report.json` and runtime logs remain under the output directory. A missing bridge or client returns failure; a server-only success cannot pass this gate. WSL requires the explicit operator bridge; native Windows can omit `--host-dir`. The host must see staged packages at the same path used by the retained invocation.

The staged root shares the operator's `Assets/` library instead of recursively copying it. POSIX uses a directory symlink; native Windows uses an NTFS junction (`mklink /J`), which needs no administrator privilege and resolves the same shared files. If the link cannot be created, staging stops with an actionable `ASSET_LINK_FAILED` error naming the cause and remedy; it never falls back to a silent full copy. Re-run with `--copy-assets` only to request an explicit, slow copy. Asset-free server roots stage no `Assets` entry, and engine binaries/libraries plus `middleware`/`collider` package scripts are staged normally. `--prune-staged` removes only the gate's private `server/` root and its ownership marker after the run, retaining `report.json` and runtime logs; staging failures roll back the same way, unlinking links without traversing them.

If bridge bootstrap reports `UtilBindVsockAnyPort`, run `runner.py --workspace <operator-server> host start --repair-stale` from an allowed host context. A retained Linux server session cannot repair Windows interoperability. Direct local startup remains supported for native terminals; disposable agent sandboxes use the retained session, durable host or manager routes documented in `NAT-AGENTS.md`.
