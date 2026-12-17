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
- **`middleware` runtime package (mandatory for NAT runtime work)**: install in `Packages/middleware/` and list it in server `Config.toml` `[game].packages`. It provides the client readiness handshake and the WebUI inspection bridge.
- **`middleware` package**: supplies Lua diagnostics, readiness, WebUI inspection and client error forwarding.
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

### Waiting for Collider PTEST suites

Collider suites can deliberately load invalid Lua fixtures to verify compile-error handling. The runner normally treats a native Lua compile error in the server log as a command failure and stops waiting, even when the suite is expected to continue and report its result. Add `--no-fail-fast` when waiting for a suite that includes these fixtures. This keeps the wait active through fixture compile errors; server exits, memory failures, and timeouts still fail.

For PTEST, use a unique session ID and wait for the matching root-suite completion marker. Require `outcome=complete` so a failed, timed-out, or incomplete test run returns a nonzero exit status:

```bash
SESSION_ID="collider-$(date +%s)"
python3 nanos-middleware/scripts/runner.py exec \
  "collider ptest collider --session-id ${SESSION_ID}" \
  --wait-for "PTEST_SESSION_FINISH id=${SESSION_ID}" \
  --require-outcome complete --no-fail-fast --timeout 600
```

The same flags are available on `server exec`. Prefer the exact `PTEST_SESSION_FINISH` marker over a generic `Summary:` match, which may come from a nested fixture or child suite before the root suite has finished.

`server start` records an owned process identity and returns a nonzero status on an observed launch failure. If the engine exits during startup or a readiness wait, diagnostics include its recorded exit code when available and a bounded tail of the owned server log; helper startup failures also include the helper log tail. Runtime state and logs are retained for diagnosis. Use `signals wait --server-ready --timeout 120` before runtime commands; launch acknowledgment alone does not establish readiness. `server stop --kill` immediately stops only the verified owned engine and checks helper/group cleanup.

> **Client logs (single-client only, last resort).** `logs --target client` exists but is a last resort: Unreal Engine buffers client log output in memory, files are frequently 0 bytes/incomplete while a client runs, and reading does not work for multiple clients. A graceful `client stop` forces a flush, so a **single** client's log is usually complete after `client stop` (force-kill still loses output). These files are one machine-global Unreal directory, so every client-target read is labelled `attribution: unqualified_global` / `per_client_evidence: false` and must never be presented as one client's evidence. NUL padding left by a rotation or crash is removed and reported rather than returned as data.

### Attributed client output

Three different things are easily confused. Only the first two reach this process and can be attributed to an exact client:

| Source | What it is | Attribution | How to read it |
| --- | --- | --- | --- |
| Collected evaluation returns | The value a `client_lua_run` probe returns, one entry per addressed client | Exact: the report names the player ID that answered | `client eval` / `exec 'client_lua_run <id> ...'`, then `client output --player <id>` |
| Bridge-forwarded client output | The in-game middleware bridge echoes a client's evaluation returns (`ClientLuaResult ...`) and error-level client diagnostics (`Client runtime error from <name> (ID: n):`) into the **server** console | Exact: the echoed player ID. Raw `Console.Log` lines are **not** forwarded by the middleware bridge; that is `clogs-bridge`'s job | `client output --channel` |
| Native Windows client logs | Unreal Engine log files on the host filesystem | None: machine-global, buffered, rotated and NUL padded | `logs --target client` (last resort, single client) |

Every `client_lua_run` reply now carries a `client_output` block with `artifact`, `cursor`, per-entry marks and a `not_captured` list, and each entry in the report is marked individually:

- `"truncated": true` -- the retained text is provably incomplete (the bridge's ` [truncated]` marker, or a NUL-padded record).
- `"truncated": null` -- completeness cannot be established (the entry reached the bridge's 512-character bound, or the composite reply reported truncation without naming the entry). Never read this as "everything was captured".
- `"truncated": false` -- the entry is below the bridge bound.

The text that was actually transmitted is retained under the runtime state directory and paged with the same cursor shape as `Runtime.read_log_page`: `client output --player 7` starts at the beginning of the retained result, and each page prints its continuation `--cursor` on stderr. Text beyond the bridge bound was never transmitted to this process; the reply says so instead of pretending the value is complete.

`client output --player <id>` refuses to substitute another client's output: a cursor whose retained record does not contain that player is rejected. The `--channel` form pages the session channel of bridge echoes, and reports `bridge_forwarded: not_observed` (never "no output") when no forwarded line was seen, because a disabled bridge and buffered client writes are indistinguishable from silence.

#### Return-and-print recipe for loaded file chunks

Inline evaluation source is capped at 8192 UTF-8 bytes, so larger probes are staged in a package file and loaded with `Package.Require`. A staged chunk should **return** a bounded value; a client `print` is not a supported transport (only error-level client output is forwarded).

```lua
-- Packages/<pkg>/Client/Probe.lua
local probe = {}

function probe.Run()
    local total = 0
    for index = 1, 1000 do total = total + index end
    -- Return one short value; longer results are cut at the bridge bound.
    return string.format("total=%d", total)
end

return probe
```

```bash
# 1. Load the staged file on the clients and wait for readiness.
python3 scripts/runner.py exec "package reload all"
python3 scripts/runner.py signals wait --client-ready --count 1 --timeout 90

# 2. Run the loaded chunk on one client and return its value.
python3 scripts/runner.py client eval --player 7 'return Package.Require("Client/Probe.lua").Run()'

# 3. Page the retained, attributed result for that exact client.
python3 scripts/runner.py client output --player 7 --json
python3 scripts/runner.py client output --cursor '<cursor from the previous page>'
```

If a measurement is larger than the bridge bound, write it from Lua to a file inside the package/staging directory and return the path plus a short summary; the full text is then read from that file instead of being cut in transport.

##### Execution scope of a loaded probe

The probe runs wherever the evaluation command runs, and the scope decides what the chunk can see:

| Command | Evaluates on | Environment |
| --- | --- | --- |
| `lua_run <source>` | Server | The middleware console environment (`_ENV`), **not** any package's exported globals |
| `lua_run --package <pkg> <source>` | Server | The target package's environment export (`_<pkg>_ENV`); package-relative `Package.Require`/`Package.LoadFile` resolve against that package |
| `client_lua_run [id\|all] <source>` | Client(s) | The client's own environment; only `Client/` and `Shared/` files were downloaded there |

A plain `lua_run` that reads `_G["_<pkg>_ENV"]` therefore returns `nil` even for a loaded package: that is the evaluation scope, not a missing package. Ask for package scope explicitly with `--package <pkg>` (or the `package=` argument of `Runtime.execute_report`) before concluding that a package export is absent. Existing package imports keep their cache; only this chunk's direct `Package` calls are scoped.

##### Chunk versus returned function

`Package.LoadFile(path)` **compiles** the file and returns the chunk function; it does not run the body and never returns the file's value. `Package.Require(path)` runs the file and returns the file's own return values (cached after the first call). A file that returns a function needs a second call:

```lua
-- File body runs once, the value is the file's return value (cached).
return Package.Require("Server/Probe.lua")

-- LoadFile returns the compiled chunk: call it to run the body.
return Package.LoadFile("Server/Probe.lua")()

-- A file ending in `return function() ... end` returns a second callable.
return Package.LoadFile("Server/Probe.lua")()(arg)
```

A probe whose evaluated value is a callable is **not** a completed probe: either the chunk was never called, or the function the file returned was never invoked. The middleware reports that case explicitly instead of returning a silent success:

```json
{
  "status": "completed",
  "incomplete": true,
  "probe": {
    "code": "PROBE_RETURNED_CALLABLE",
    "executed": false,
    "callable": "function: 0x63f838e8eb20",
    "artifact": "Packages/<pkg>/Server/Probe.lua",
    "message": "The probe evaluated to a callable (...) instead of a result: Package.LoadFile(path) compiles the file and returns its chunk, so the chunk was never run. ..."
  }
}
```

The correlated engine verdict (`ok`/`status`) is preserved verbatim beside it: `incomplete: true` is the middleware's verdict that the probe body did not run, and the CLI prints the same warning on stderr as `[probe] ...`. Both are reported rather than rewritten because returning a chunk is also how a compile-only probe is written (`return Package.LoadFile(path)` inside `pcall`); the flag states what happened, not what the probe intended.

##### Supported staging paths

| Probe side | Staged path | Notes |
| --- | --- | --- |
| Server | `Packages/<pkg>/Server/Probe.lua` | Server-only source never leaves the server |
| Client | `Packages/<pkg>/Client/Probe.lua` | Only `Client/` and `Shared/` files are downloaded to clients |
| Both | `Packages/<pkg>/Shared/Probe.lua` | Shared source is available on both sides |

`.lua` is the only loadable extension. Run `package reload all` after adding or editing a staged file and wait for client readiness again before a client probe: a connected client keeps its cached copy of a package until a reload.

##### Checked loading under package scope

Under `--package <pkg>` the middleware replaces the `Package` table of the evaluated chunk with a checked wrapper, so the staged path is verified instead of silently loading nothing:

- Package-relative candidates are resolved in order (`<pkg>/Server/<path>`, `<pkg>/Shared/<path>`, `<pkg>/<path>`, then the path as given), so a probe may pass `"Server/Probe.lua"` for a package file.
- A missing file raises with the searcher list; an engine build that returns its C loader after logging a compile failure is converted into `LUA_COMPILE_ERROR` with `Required Lua file could not compile: <path>` instead of a stub function.
- `Package.Require(<path>.lua)` runs the same check first and then defers to the cached require, so a broken staged file is reported even when a previous probe already imported it.

The wrapper is installed only for the chunk under evaluation, so wrap an existence probe in `pcall`; outside package scope the engine's own `Package.LoadFile` can still return a stub for a file that failed to compile. A rejected staged file is reported through the same `input_diagnostic` block, with the file named as the `artifact` pointer.

##### Writing probe data with the Lua File API

The `File` class is an **instance** API. There is no static `File.Read` and no static `File.Write`; both are instance methods reached through a constructed object, and the documented constructor signature is `File(file_path, truncate)`:

```lua
-- Server: read a whitelisted data file shipped inside a package.
local file = File("Packages/<pkg>/Server/data.json", false)
if file:IsGood() then
    local text = file:Read()
    file:Close()
end

-- Client: write a report. Client writes are allowed only inside Packages/.transient/.
local report = File("Probe/report.json", true)
report:Write(JSON.stringify({ passes = 1 }))
report:Flush()
report:Close()
```

`Read`, `Write`, `ReadLine`, `ReadJSON`, `IsGood`, `IsBad`, `IsEOF`, `HasFailed`, `Size`, `Tell`, `Seek`, `Skip`, `Flush` and `Close` are instance methods; `File.Exists`, `File.GetFiles`, `File.GetDirectories`, `File.CreateDirectory`, `File.Remove`, `File.Rename`, `File.IsDirectory`, `File.IsRegularFile`, `File.GetFullPath` and `File.Time` are the static helpers. Only these extensions can be accessed at all, for reads and writes alike:

```
.txt .dat .json .toml .xml .csv .log .png .jpg .jpeg .webp .webm .mp3 .wav .ogg .mp4
```

`.lua` and `.md` are **not** whitelisted, so a probe cannot read its own source or a Markdown file through `File`; a documentation link check belongs in a workspace Python script. The server can reach any path inside the server folder except `Config.toml`; clients read from their cached `Packages/` tree and write only inside `Packages/.transient/`. `io.*`/`os.*` file helpers stay disabled unless the server was started with `--enable_unsafe_libs`.

The server uses the Playtest App ID by default. To start it with the normal game App ID, pass the server option through `--extra-args`:

```bash
python3 nanos-middleware/scripts/runner.py server start --extra-args '--steam_app "game"'
```

Steam launch options can add `-playtest` outside the middleware, so check the account's configured options when diagnosing App ID behavior.

Client launch checks Steam on the Windows host before spawning. If Steam or host inspection is unavailable, the client action fails before launch; server-only work remains available. Mock/custom environments can opt out with `client start --skip-steam-check`; this does not remove the game's Steam requirement. See [explicit runtime compatibility](docs/parallel-runtime.md#master-workflow-compatibility) for the durable Windows bridge, native health monitoring and direct-runtime limits.

For sandboxed WSL agents, start the durable Windows bridge once from an allowed
host shell. If bootstrap also times out outside the sandbox, use:

```bash
python3 nanos-middleware/scripts/runner.py host start --repair-stale
python3 nanos-middleware/scripts/runner.py host status
```

`host status` includes the authenticated Windows `steam_status` receipt when a
bridge is available: verified Steam process state, the persisted recovery
cooldown, the shared auth-ticket degradation state, and Windows physical memory
with an observation time. Steam does not expose a pending-ticket count, so the
receipt reports that value as unknown with a reason. If the bridge reports Steam
status as unknown because it predates this action, restart the bridge from an
allowed host context before launching bridged clients; they fail closed until
the host status contract is available.

Repair verifies the exact workspace, host script, Python interpreter, client
installation and process creation identity before stopping a stale bridge. It
preserves healthy hosts and refuses new, ambiguous or unverifiable processes.
The bridge exits after persistent heartbeat write failure, and startup timeouts
include new diagnostics from `.logs/windows-host/host.log`. Repair requires
Windows interoperability; the healthy bridge then serves ordinary sandbox
commands through workspace files.

Startup checks for an authenticated bridge response even when the WSL launcher
returns an error, since its detached host may already be running. If no bridge
responds within the startup bound, the error includes the launcher exit code.

Native client monitors retry transient Windows/UNC status-file replacement
errors and keep monitoring after publication failures. They reapply the console
QuickEdit guard while the client runs, because startup code can reset console
input mode. A console title beginning with “Selection” indicates active text
selection; restart only the affected owned client when it stops responding.

An isolated CLI runtime can reuse that operator-started bridge without moving
server state or copying credentials. Put the global option before the command;
relative paths resolve against the caller's directory, before changing workspace:

```bash
python3 nanos-middleware/scripts/runner.py --workspace /tmp/isolated-runtime --host-dir /absolute/server/.logs/windows-host client start --connect 192.0.2.1:7777
python3 nanos-middleware/scripts/runner.py --workspace /tmp/isolated-runtime client status
python3 nanos-middleware/scripts/runner.py --workspace /tmp/isolated-runtime client stop
```

`--host-dir` selects the client transport independently of the server workspace.
It is also forwarded to workers of a retained `session`. The selected path is
stored in each owned client record and watcher; subsequent inspection, health
checks and stop use that recorded path, even when the option is omitted or a
new launch selects a different bridge. Authentication and the bridge's configured
executable restrictions still apply. An explicitly selected missing or unhealthy
bridge fails with `CLIENT_HOST_UNAVAILABLE` before launch and preserves existing
ownership; it never falls back to direct Windows interop. From an allowed host
shell, check `runner.py --workspace /absolute/server host status` and restore the
original bridge with `host start --repair-stale`, then retry the client operation.
Without `--host-dir`, new launches keep using a workspace-local bridge when present.
The option does not relocate the operator's `host start` service.

An isolated workspace without its own bridge uses direct Windows interoperability.
In a sandbox this can fail before the game starts with `WSL_INTEROP_UNAVAILABLE`
and `UtilBindVsockAnyPort: socket failed`. Select the operator bridge explicitly
with `--host-dir`; inspect its heartbeat with `host status` in the operator
workspace and recover a stale endpoint from an allowed host context. A retained
server session alone does not provide Windows access to its client workers.

### Capture one log session

The extractor works with any framework that emits session boundaries. The default
format is `SESSION_START id=<id>` / `SESSION_FINISH id=<id>`. Collider is an optional
marker adapter and is not required by the middleware:

```bash
python3 nanos-middleware/scripts/runner.py logs --target server --session-id run-42
python3 nanos-middleware/scripts/runner.py logs --target server --session-format collider --session-id vclass-035-final-d --output capture.log
python3 nanos-middleware/scripts/runner.py logs --session-id run-42 --session-markers /path/to/markers.json
```

A custom JSON marker definition contains two Python regular expressions, each
with a named `id` capture. For example, a framework emitting `BEGIN[run-42]` and
`END[run-42]` can use:

```json
{
  "start": "BEGIN\\[(?P<id>[^\\]]+)\\]",
  "finish": "END\\[(?P<id>[^\\]]+)\\]"
}
```

The reusable Python API is `nanos_middleware.log_sessions.extract_session(lines,
session_id, SessionMarkers(start, finish))`. Marker adapters only parse text;
they do not load or invoke test frameworks. Matching IDs are exact and case
sensitive. Regexes run against individual lines; use trusted, bounded patterns.

Extraction inspects the entire selected source for duplicate starts, then returns
the selected start through its finish, inclusive. Other marked session blocks,
including their nested content, are omitted; unmarked lines inside the selected
block are preserved. A matching boundary means the block ended, not that its tests
passed. JSON metadata on stderr reports `complete`, `not_found`, `ambiguous`,
`incomplete` (with `partial: true`), or `unavailable`. Only `complete` exits 0;
other capture states exit 1, invalid options exit 2. Missing/ambiguous sessions
return no log lines. An unfinished session returns the available partial block.
`--output` writes the lines plus `<output>.metadata.json`, retaining the requested
ID and capture state even for failed/partial extraction. It requires one target.

`--target server|client|all` keeps the existing source lookup; `all` extracts each
source independently and fails if either capture fails. Extraction uses the whole
source and permits `--lines 0`; nonzero `--lines`/`--tail`, `--grep`, `--since`,
`--list` and `--clean` are rejected so they cannot silently truncate a session.
Without `--session-id`, existing filtering and the default 50-line tail are unchanged.

Client sources remain single-client and potentially buffered, empty or archived.
Even with both boundaries present, metadata reports client source completeness as
`unknown`: the extractor cannot prove all client output was flushed. Prefer
server capture or a graceful client stop before reading client logs.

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

A multiline request beginning with `lua_run`, `client_lua_run [id]`, or `package run <package>` is treated as one complete Lua script, encoded into a single console line, and loaded in text mode with the execution environment. Separate console commands must be submitted as distinct requests. Files with `.lua` extension are automatically treated as raw Lua source; other file types are treated as console commands unless `--lua` is specified. Inline evaluation arguments are bounded to 8192 UTF-8 bytes (see [Diagnostic request size limits and staging](#diagnostic-request-size-limits-and-staging)); stage larger scripts inside a package source file and load them with `Package.Require`.

See [NAT-AGENTS.md](NAT-AGENTS.md) for the complete command reference and operational rules.

---

## WebUI Inspection and Native Window Capture

The mandatory `middleware` runtime package supplies the WebUI bridge. Wait for `signals wait --client-ready` before requests. Use `exec "players"` to find a player ID and `webui list` to find that player's UI IDs. These are distinct from Windows process IDs and window handles.

```bash
python3 nanos-middleware/scripts/runner.py webui list --player 1
python3 nanos-middleware/scripts/runner.py webui inspect --player 1 --ui 7
python3 nanos-middleware/scripts/runner.py webui eval --player 1 --ui 7 --expression 'document.title'
python3 nanos-middleware/scripts/runner.py webui open-devtools --player 1 --ui 7
python3 nanos-middleware/scripts/runner.py webui close-devtools --player 1 --ui 7

# Use the tracked client PID from client status (Shipping when available); select an HWND from windows list.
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
- Window capture is available for Windows clients, natively or through WSL. It uses Windows Python 3 and the standard library; set `NAT_WINDOWS_PYTHON` to the Windows interpreter path if discovery fails. Capture resolves child processes from the tracked client PID and validates the selected window belongs to that client.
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
| Required runtime gate | `tests/runtime_e2e.py` | Real server + client + middleware/collider packages | Required after agent changes; see `AGENTS.md` |
| Server end-to-end | `tests/server_e2e.py` | Yes — real server binary only (`.sh`/`.exe`) | ❌ manual run only |
| Live end-to-end | `tests/live_e2e.py` | Yes — real server + client | ❌ manual run only |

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

The [stale-state recovery matrix](docs/testing-recovery.md) checks bridge repair,
corrupt endpoints, request replay prevention, retained routes and runtime record
eviction. Native Windows tests also repair and restart disposable real bridges.

### Server End-to-End Test (real server binary, no client, manual run)

Requires only the **Nanos World Server binary** (`.sh` on Linux/WSL or `.exe` on Windows) — no client installation needed. It temporarily replaces the workspace `Config.toml` with a **zero-package** configuration (restored afterwards), so it only exercises the built-in console commands and never depends on custom packages (no `middleware`, no `lua_run`). It boots the real server, waits for the `server_ready` signal, verifies `signals.json` state and `server status`, then runs authenticated IPC command round trips with built-in commands (`players` → "There is no Player connected.", `chat <marker>` → marker echoed in the server log, `log_level 2` → change confirmed) and verifies only the default map package was loaded. It finishes by stopping the server and verifying all state files are cleaned up.

```bash
# WSL / Linux
python3 nanos-middleware/scripts/tests/server_e2e.py

# Windows PowerShell
python3 nanos-middleware\scripts\tests\server_e2e.py
```

The file name deliberately has no `test_` prefix, so `unittest discover` never picks it up; invoke it explicitly.

**Safety rules (read before running):**
- Run from the workspace root so the middleware finds the server executable and writes `.logs/` in the right place.
- **The test aborts if a server is already running** — these legacy live harnesses share their temporary workspace configuration.
- **The workspace `Config.toml` is temporarily replaced with a zero-package test configuration and always restored afterwards** (even on failure).
- All spawned processes are stopped in a `finally` block, even on failure.

### Package-Enabled Server End-to-End Test (real server + `middleware`, no client)

`scripts/tests/server_package_e2e.py` stages isolated offline server roots (without modifying the workspace `Config.toml`) with a checked-out `nanos-middleware-package` loaded as `Packages/middleware`, then runs correlated diagnostics (`lua_run`, `eval --file`, stdin, multiline/UTF-8, compile/runtime error codes, `list_players`, `list_entities`, `server_stats`, `list_packages`, `dump_table`, `dump_special`), reload, `--require-outcome`, `--wait-for-file`, invalid IPC token rejection, two-context isolation, and restart. Client-dependent paths stay outside this suite.

```bash
python3 nanos-middleware/scripts/tests/server_package_e2e.py \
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

---

## Operational Guidelines & Agent Tool Sessions

For repository development, stack, linting, and test rules, read [AGENTS.md](AGENTS.md).

Choose the runtime route that matches the caller's process lifetime:

`server status` and unified JSON `status` show the state directory, current
execution identity (including Linux PID and network namespaces), recorded owner,
and session ID. Client connection counts describe only the selected context's
logs. A zero count in a fresh context does not establish that another session has
no connected clients. With no verified live server, status probes the configured
TCP game port and UDP game/query ports: occupied or restricted ports produce
`UNTRACKED` (no record) or `INACCESSIBLE` (record present), with conflict details.
`server start` checks these ports before launching and points to another possible
execution context/session. Port probes are observations in the current network
namespace and cannot identify or authorize actions against the owning process;
use the retained session or owning host for further inspection. A start can still
lose a race to another process after the probe.

For an explicit runtime reporting `INACCESSIBLE`, `server stop` refuses unverified
termination and `server stop --force --stale-session` is inapplicable. Diagnostics
preserve state and identify the runtime directory, run ID and recorded owner
namespace. When a retained file session published an owner route, use
`runner.py handoff` to run commands through that session:

```bash
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server handoff -- status
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server handoff -- exec players
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server handoff -- server stop
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server handoff -- session-close
```

The owner session must be in the recorded runtime's PID, network and boot
context. Handoff checks the exact run ID and recorded owner identity in that
context before it dispatches a command. The verification subprocess has a
15-second deadline and uses `status --no-client-inspection`, which reads client
records without Windows process or health inspection. `handoff -- status` also
uses this mode: `clients.inspection` is `skipped`, individual client states are
`UNVERIFIED`, and aggregate client state is `UNKNOWN` when records exist. Normal
`runner.py status` retains detailed process/health inspection; its
`clients.inspection` is `performed`, and unavailable process inspection remains
`UNKNOWN`. A lightweight snapshot never authorizes stopping a PID.

Keep the owner session open after `server stop` when clients remain. The following
commands continue to work without a server record:

```bash
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server handoff -- client status
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server handoff -- client stop
```

New client records retain their launch owner identity. Handoff binds client run
IDs and owners to the selected workspace/context and live authenticated route,
then rechecks those bindings in the owner before dispatch. Client status and stop
still verify Windows process identities; unrelated/reused PIDs are never adopted.
After cleanup, client status reports idle and client stop is a no-op through the
live route. Old client records without an owner cannot establish this independent
route; inspect them from the original owner context. Stop clients and the server
before closing the route.
If the route is absent, expired or mismatched, return to the recorded owning
host/PID namespace. A new retained or durable session cannot adopt that runtime;
when the owner context cannot be reached, an external broker or session manager
already running there is required to provide control.

If the original launching runner handle is still retained, send
`{"argv":["server","status"]}` then `{"argv":["server","stop"]}` through that
same handle. For a JSONL file session created with `session --handoff`, use the
`handoff` commands above from later invocations. For a runtime originally
launched through a configured durable host session, check
`durable_session.py --workspace /absolute/server status`, then use
`durable_session.py --workspace /absolute/server request -- server stop`.
If neither controller is available, return to the recorded owning host/PID
namespace and run:

```bash
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server server status
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server server stop
python3 nanos-middleware/scripts/runner.py --workspace /absolute/server server status
```

Include the original `--client-context` when used. If no live owner route exists
and its context cannot be reached, leave ownership records intact until an
external broker or session manager in that context can inspect them; port
visibility alone does not establish that the engine is dead.

| Work mode | Runtime route |
| --- | --- |
| The server remains accessible after a one-shot runner command | Use ordinary `runner.py` commands. |
| Standalone calls use separate namespaces, but the tool can retain a live invocation | Use a stdin session through its retained handle, or start JSONL mode with `--handoff` and run later commands through `runner.py ... handoff -- <command>`. |
| The tool or sandbox cannot retain that invocation between calls | Use the opt-in [durable host session](docs/durable-session.md) through the host systemd user manager, then send all runtime operations through its request interface. This is standalone-only. |
| Parallel development or concurrent managed runtimes | Use `nanos-session-manager` and its authenticated MCP endpoint. Never use `durable_session.py` for manager sessions. |

For the retained-session setup, file transport, and fallback decision, see
[Agent Sandbox Sessions](NAT-AGENTS.md#agent-sandbox-sessions). A durable host
session is not needed when the tool can keep the runner invocation alive.

Retained stdin and JSONL file sessions emit `{"event":"accepted","id":...}`
after validating each request, before launching its worker. This acknowledges
acceptance only; command completion and side effects remain unconfirmed until
the matching `{"event":"result","id":...,"exit_code":...,"output":...}`.
Requests run sequentially. Consumers waiting for completion must filter for
`event: "result"`; malformed or refused requests return a result without an
acknowledgement. Valid `session-close` requests also receive both events.

For in-depth operational architecture, client ownership contexts, persistent agent sandbox loops (stdin/JSONL file transports), crash/hang detection, and server recovery rules, consult:
- **[NAT-AGENTS.md](NAT-AGENTS.md)** — Comprehensive runtime rules, sandbox transport protocols, and error-handling reference.
- **[docs/security.md](docs/security.md)** — IPC authentication and Windows host bridge security architecture.

---

## License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.

### Lua evaluation and command failures

`eval` accepts raw Lua, including single-line nested quotes, UTF-8 and multiline sources:

```bash
python scripts/runner.py eval 'return "quoted value"'
python scripts/runner.py server eval -f probe.lua
cat probe.lua | python scripts/runner.py eval -
python scripts/runner.py eval --client 'return Client.GetTime()'
python scripts/runner.py client eval --player 7 'return "client"'
```

The CLI transports source bytes in hex-encoded JSON through `middleware_command`.
This avoids console quote parsing entirely; raw `Runtime.execute` retains decimal
escaping for multiline Lua. `eval` and diagnostic `exec` commands require the
middleware package and wait for their exact `COMMAND_END` ID. Compile and runtime
errors return failed reports, print the actual error, and exit nonzero before any
requested success marker or completion file wait. Native commands report dispatch
or observed output, not a correlated verdict; fresh native compilation errors
abort waits, while echoed commands and nested diagnostic negative tests are excluded.

IPC retries reuse the same deduplicated request ID once. Timeout diagnostics use
only post-request console echoes to distinguish delivered/response-lost from
unknown delivery; missing buffered echoes cannot prove non-delivery. The helper
bounds stdin writes and incoming requests so a stalled command cannot block its
resource guard or status inspection. Do not blindly replay unknown delivery.

### Server memory and client cleanup

`server start --max-memory-mb 1024` is the default server-tree budget (1024 MiB,
1 GiB). `Runtime.start_server(max_memory_mb=512)` overrides it; 0 explicitly means
unlimited. Negative/bool/non-integer budgets are invalid. Clients have no memory cap.

Linux prefers a new server-only cgroup v2 under a delegated subtree; it sets
`memory.max`, disables swap with `memory.swap.max=0`, and leaves the controller
outside the cgroup. Set `RuntimeContext(memory_cgroup_root=...)` for an operator
provided delegated root, or use the standalone CLI (including JSON session requests):

```bash
python3 scripts/runner.py server start --max-memory-mb 256 \
  --memory-cgroup-root /sys/fs/cgroup/my-delegated-service --require-cgroup
```

`Runtime.start_server(memory_cgroup_root=path, require_cgroup=True)` also accepts
per-launch settings; `RuntimeContext(require_cgroup=True)` supplies the default.
The root must already have its memory controller enabled and permit creating
children and moving the engine into them. Middleware creates only its own new
child and changes no ancestor limits. An explicitly unusable root emits
`CGROUP_UNAVAILABLE` and reports the RSS fallback. `--require-cgroup` refuses to
launch the engine if containment cannot be established, including on non-Linux
hosts; it requires a positive budget. Omit these settings to retain automatic
cgroup discovery and fallback behavior. Setup probes actual process migration with a disposable child before engine launch.
A writable child directory alone is insufficient when the launching process
cannot cross the common cgroup ancestor. A read-only sandbox mount needs an
allowed host execution context even when the host has delegation.

Status and terminal records expose `backend`, `cgroup_bytes`, and, where the
kernel supports it, `cgroup_peak_bytes` from `memory.peak`. The kernel peak covers
the whole contained tree between samples and remains in the terminal record.

No ancestor limits are changed. Without delegation,
a persistent identity/ownership-scoped RSS watchdog monitors the private process
group, including ordinary descendants, independently of IPC calls. Its 50 ms
sampling can overshoot, shared mappings can be counted more than once, and
intentionally detached descendants are outside the existing group-ownership
contract. This is not a virtual-address-space limit. Kernel cgroup accounting
includes more than RSS; reports distinguish `rss_bytes` and `cgroup_bytes`.
See the [kernel cgroup reference](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html).

Native Windows servers use a sampled exact-process/descendant RSS fallback;
Job Object containment and native Windows server execution remain unverified.
`SERVER_MEMORY_LIMIT_EXCEEDED` includes the limit, observed usage, run ID and
retained log path. Status and signals expose the memory state. The manager's
client count caps are separate from memory budgets.

Client cleanup never force-kills captured children outside the game installation.
It waits for their exact identities under a bounded deadline; a still-live child
returns `CLIENT_CHILD_EXIT_PENDING` with its PID/role and a retry hint. PID reuse,
foreign executable changes or failed inspection preserve ownership. Reservations
are released only after the complete owned tree is proven dead.

### Client launch failure and Steam auth-ticket exhaustion

A Windows client can start, stay alive and never connect because Steam refused a
Web API auth ticket. The client log then contains:

```
FATAL Failed to get Steam Auth Ticket for Web API! Too many Steam auth tickets may be pending.
```

`start_clients` and the client readiness wait classify that condition as
`CLIENT_STEAM_AUTH_EXHAUSTED` (`client_steam_auth_exhausted`) instead of reporting
only a readiness timeout, stop the failed launch, and record the failure in the
context state directory as `client_launch_failure.json`. While that record is
active, new launches are refused before any process is spawned, so an agent cannot
burn time and tickets on blind retries.

The reported evidence is a bounded excerpt of the client log **attributed to this
launch**: the run marker `-nanos-session-<run_id>`, the spawn time and the log
file identity select the section, which ends at the next launch marker. A FATAL
line in an older section (a previous client or a peer) is never reported as the
current launch's failure, and rotated, NUL-padded or UTF-16LE records are decoded
before matching. Evidence carries only the log path, the section bounds and the
redacted excerpt, so no credential or token is printed.

A fresh client log can contain the exhaustion FATAL without any marker for the
current launch (for example when the shared log rotated or was overwritten before
the marker was written). That is reported as `host_wide_unattributed` evidence in
`error.host_wide_launch_failure` / `error.launch_evidence`, not as this launch's
failure: no launch block is recorded, because it does not prove that any specific
client failed. Stale and peer sections are reported as `stale_or_peer` evidence
instead. Restart Steam once and let the next launch write its own marker and probe
again; do not treat the host-wide observation as a retryable per-launch timeout.

Client logs are discovered like `logs --target client`: `NANOS_CLIENT_LOG_DIR`
overrides discovery, otherwise `LOCALAPPDATA` and the mounted Windows user
profiles under `/mnt/c/Users/*/AppData/Local/NanosWorld/Saved/Logs` are used.
Unavailable or unreadable logs are reported as such and never guessed at.

Recovery is operational: restart Steam on the Windows host (this clears the
pending-ticket state), reuse an already connected client for further work when one
exists, then clear the block and let the next launch probe again:

```bash
# Run steam control on the native Windows host that runs Steam. It deliberately
# refuses from WSL/Linux with unsupported_platform.
python3 scripts/runner.py steam status
python3 scripts/runner.py steam restart
python3 scripts/runner.py client launch-status
python3 scripts/runner.py client reset-launch-failure --reason "restarted Steam"
python3 scripts/runner.py client start --count 1
```

`steam start` launches Steam when it is not running; `steam restart` closes only
identity-verified Steam PIDs, confirms they are gone, and launches Steam again.
Both mutating commands share a persisted cooldown with a hard 120 second floor,
so a refused call reports the remaining seconds instead of allowing a churn
loop. Configuration, receipts, the exact orchestrator recipe and the manual
native Windows verification gate are documented in
[docs/steam-control.md](docs/steam-control.md).

`Runtime.client_launch_failure(reprobe=True)` and
`Runtime.reset_client_launch_failure(reason=...)` provide the same report and
reset to managers; `Runtime.start_clients(..., launch_failure_probe=0)` skips the
bounded post-spawn log probe (default 3 seconds; it only waits once a log section
is attributed to the launch). A failed launch raises `ClientLaunchError` carrying
`evidence`; other launch failures keep their original error and gain an
attribution note. Launch-rate advice is operational guidance, not an engine limit.

### Live WSL verification

Install the session manager from the matching source branch, bootstrap the durable
Windows host from an authorized host context, then run the opt-in suite:

```bash
python scripts/tests/wsl_e2e.py --server-root /workspace/server \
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

### Command waits and terminal outcomes

`exec` and `server exec` normally abort waits on observed Lua compile errors.
Use `--no-fail-fast` when a suite intentionally loads invalid syntax fixtures.
Process exits, memory limits and wait timeouts still fail the command.

For structured terminal markers, `--require-outcome VALUE` requires exactly one
`outcome=VALUE` field on the matched log line. A different, missing, unknown or
duplicate outcome returns exit code 1 and prints the command output and matched
marker. This option requires `--wait-for`; command echoes cannot satisfy it.
Two structured forms are accepted and neither depends on JSON key order: an
attribute field (`outcome=complete`) and a JSON field (`"outcome":"complete"`,
as emitted by `COLLIDER_FOCUSED_RESULT`). When a matched line carries no outcome
token at all, the command fails with a hint explaining that `--require-outcome`
is only for structured markers such as `PTEST_SESSION_FINISH`. Focused
single-test runs such as `collider testfile` or `collider testdir` finish with
unstructured summary lines (e.g. `Summary: ...`) without an outcome token; wait
for their normal summary marker without `--require-outcome`. Use a
session-specific marker so an unrelated suite cannot satisfy the wait. Generic
`--wait-for` retains its pattern-appearance semantics when this option is
omitted. The pattern is a **case-insensitive literal substring, not a regular
expression**, and it is matched only against lines written after the command's
own dispatch checkpoint.

Console and diagnostic source echo is never eligible for a pattern wait. The
excluded frames are the native console echo (`CONSOLE: '...'`), the middleware
diagnostic echo (`Executing: <source>`, `[client_lua_run] Executing local client
code: <source>`), and `[echo]` — including relayed client frames
(`[clogs-bridge] ... Scripting [<player>] ...`) and the unstamped continuation
lines of a multiline chunk. Completion JSON (`COMMAND_END <id> {...}`) is
protocol data: it never satisfies an ordinary marker wait, and a pattern that
pins a request id is satisfied only by that request's own frame. Because the
match is literal, text that disagrees with the log — a missing `side=`, a JSON
fragment that assumes a key order, or a typo — waits for the full timeout. On
timeout the error prints the pattern, the literal-match semantics and, when a
checkpoint was supplied, the closest lines from the command era so the near miss
is visible without extending the timeout.

`exec`, `server exec` and the eval forms accept `--json` and `--out PATH`.
Failures print a bounded human summary (pattern, command, run/request identity,
log path, checkpoint, truncation, closest lines and an output tail), while
`--json` prints one machine-readable reply and `--out PATH` saves the complete
reply including the full bounded `command_context`. The same fields are
attributes on the raised Runtime exception (`error.output`, `error.log_path`,
`error.run_id`, `error.request_id`, `error.checkpoint`,
`error.truncated_before`, `error.closest_lines`, `error.matched_line` and
`error.code`) as well as the backwards-compatible `error.command_context`; do not
decode the JSON suffix of `error.message`. A correlated command that completed
without emitting the requested marker is still a timeout, with
`command_completed_without_marker=true` and
`diagnosis=command_completed_without_marker`. A timeout whose literal only
appeared in excluded echo/source lines reports `diagnosis=source_echo_only`.

```sh
# Structured test session wait: requires outcome=complete
python3 nanos-middleware/scripts/runner.py exec "collider ptest collider" \
  --wait-for "PTEST_SESSION_FINISH id=<session-id>" \
  --no-fail-fast --require-outcome complete --timeout 120

# Focused single-test wait: unstructured summary marker without --require-outcome
python3 nanos-middleware/scripts/runner.py exec "collider testfile Packages/my-package/Tests/Unit/Test_Feature.lua" \
  --wait-for "Summary:" --timeout 60
```

The API equivalents are `Runtime.wait("pattern", pattern=marker,
fail_fast=False, required_outcome="complete")` and
`Runtime.execute_report(command, wait_for=marker, fail_fast=False,
required_outcome="complete")`. Use the command's returned cursor for fresh waits.
For unstructured summary waits in Python, call `Runtime.wait("pattern", pattern="Summary:", timeout=60)`
or `Runtime.execute_report(command, wait_for="Summary:")` without `required_outcome`.
A successful pattern wait returns `matched_line`, `matched_raw_line`,
`matched_line_index`, `matched_line_count`, `scanned_lines`,
`excluded_echo_lines`, `echo_match_lines`, `wait_semantics`, `wait_window`,
`checkpoint`, `run_id`, `pattern`, `request_id`, `command`, `transport` and a
consolidated `wait_provenance` mapping. `wait_window` is `post-dispatch` when a
cursor was supplied and `retained-history` otherwise; a retained-history wait is
not anchored to a command checkpoint and can match an older marker, so always
pass the cursor returned by the dispatch. `execute_report` additionally returns
`completion` with the matched `COMMAND_END` frame, its checkpoint and `run_id`,
plus top-level `request_id` and `transport`. Because matching is literal, a
report filename containing a bare run ID is an ordinary match; inspect
`matched_line`/`wait_provenance` to see that the selected marker was a filename
or another nested invocation rather than terminal output.

### Evaluating in a package environment

```bash
python3 scripts/runner.py eval --package collider 'return Package.GetName()'
python3 scripts/runner.py eval -p collider 'return Package.Require("Shared/Sandbox.lua")'
python3 scripts/runner.py client eval --player 7 --package collider 'return Package.GetName()'
```

`--package` / `-p` selects a loaded package on the execution side. Globals and
package-relative loaders use that environment; global assignments update it.
Omission keeps middleware's environment. Missing packages produce a correlated
`PACKAGE_NOT_LOADED` failure, including client replies. The Python equivalent is
`Runtime.execute_report("lua_run return Package.GetName()", package="collider")`.

### Administrative runtime cleanup

`runner.py server start` defaults to a 1200-second (20-minute) auto-stop
watchdog. Set `--timeout` explicitly to override it; `--timeout 0` disables it.
The separate live test harnesses retain their own timeout defaults.

Use the selected workspace and `--client-context` when archiving dead runtime
state. Stop verified live clients and servers before cleanup:

```bash
python3 nanos-middleware/scripts/runner.py server cleanup
python3 nanos-middleware/scripts/runner.py --client-context isolated server cleanup \
  --force --reason "Owning container removed; host processes checked"
```

Successful owned server stops retire the active `runtime_server.json` into
`<state_dir>/stopped/<unique-id>/`. Logs remain in place. A later retained session
can reuse this context without depending on the stopped owner's PID namespace.
Failed or uncertain teardown keeps the active record and refuses reuse. Start,
stop and administrative cleanup share the context lock. Retained handoff supports
status and a new server start after a verified stop.

Targeted `client_lua_run <id>` requests fetch a fresh correlated player roster
before dispatch. A complete roster missing the target returns
`PLAYER_NOT_CONNECTED` with current IDs/names. An incomplete roster does not prove
absence; the server still validates the target during dispatch. Client diagnostic
failures and missing-reply timeouts attach readiness/health and up to eight recent
bounded diagnostic lines. Health does not establish probe completion, and no Lua
probe is automatically retried. The roster and reply share the caller's timeout.

Scoped Lua evaluation requires the target package to export its environment:
`Package.Export("_" .. Package.GetName() .. "_ENV", _ENV)`. Middleware verifies
loaded state and export ownership without unsafe debug registry access.

The reusable API is `Runtime.clean_stale_state(force=False, reason="", records=())`.
Default cleanup requires verified dead processes. `--force` explicitly acknowledges
that inaccessible owner processes are gone and requires a reason. Inspect through
the recorded owning host before using it: a dead launcher alone does not prove
that its server, helper or Windows clients have exited. Live identities and
uncertain ownership in the current PID namespace remain refused even with force.
Cleanup never signals processes. It archives runtime server/client records and
an eviction audit under `<state_dir>/evicted/`, removes recorded orphaned Unix
sockets, and preserves client history, logs, diagnostics, packages and source
worktrees. Launches and cleanup share an exclusive per-context lock; quiesce
other operations before administrative intervention. A listening channel or
foreign context record prevents eviction.

Native client health requires a launch-matching snapshot published within three
seconds. Missing, malformed, wrong-spawn, unreadable, and stale snapshots report
`CLIENT_HEALTH_UNAVAILABLE`, with `health_status="unavailable"`, a `reason`,
`snapshot_age_seconds` and `publication_error` when available. This result does
not mean the client crashed: `process_status` independently reports `alive`,
`dead`, or `unknown`. Dead processes and unavailable host inspection also keep
`CLIENT_EXITED` and `CLIENT_HOST_UNAVAILABLE` evidence. Fresh monitor failures
retain their original codes. CLI JSON `status` includes `clients.health_errors`; CLI signals and managed MCP `get_signals` expose
these structured results; process-only status is not proof of native health.

Tracked UE fatal dialogs report `CLIENT_CRASHED` with the owning PID, window
handle, title and up to 8192 characters of dialog text. Native control reads
use bounded Windows messages; a crash reporter process is the fallback when no
dialog is readable. Client readiness waits surface this failure to the caller.
For full clients, avoid `-nosound`: it reproduced an immediate startup access
violation on the tested UE 5.7.4 build, while the same launch without it worked.
See [the full client launch investigation](docs/validation/full-client-launch-20261014.md).

`InputValidationError` (a public `ValueError` subclass) identifies command input
refused locally before console dispatch by `Runtime.execute_report` or
`diagnostic_request`. Failures parsing completion reports after dispatch remain
ordinary `ValueError`s, while failures reported by the game runtime yield
`status="failed"` reports with structured `report.code` values (such as
`LUA_COMPILE_ERROR`, `LUA_RUNTIME_ERROR`, or `PACKAGE_NOT_LOADED`).

### Diagnostic request size limits and staging

Middleware diagnostic commands (`lua_run`, `client_lua_run`, `eval`) enforce
strict transport size bounds:
- **Diagnostic argument limit:** The total UTF-8 byte length across evaluated
  command arguments cannot exceed **8192 bytes**. Exceeding this limit raises
  `InputValidationError: Middleware diagnostic arguments exceed 8192 bytes`,
  extended with the received byte count, the cut position and a redacted excerpt
  (see [below](#local-limits-and-truncation-are-never-reported-as-lua-syntax-errors)).
- **Encoded request limit:** The hex-encoded JSON request cannot exceed
  **18,000 hex characters (9000 bytes)**. Exceeding this limit raises
  `InputValidationError: Encoded middleware diagnostic exceeds 9000 bytes`,
  extended with the encoded byte length, the hex-character count and the
  submitted source size.

These bounds are deliberate transport contracts to prevent IPC buffer exhaustion
and unbounded console payloads; do not attempt to increase them to fit large
inline scripts.

When a probe or diagnostic script exceeds the 8192-byte limit (such as large inline
source or extensive data structures), stage the probe as a file inside the target
package (e.g. `Packages/<package>/Server/Probe.lua` or
`Packages/<package>/Shared/Probe.lua`) and execute it via a short diagnostic call:

```bash
# Staged probe execution via CLI
python3 nanos-middleware/scripts/runner.py eval --package <package> 'return Package.Require("Server/Probe.lua")'
```

Or via the Python API:

```python
# Staged probe execution via Runtime API
result = runtime.execute_report(
    'lua_run return Package.Require("Server/Probe.lua")',
    package="<package>",
)
```

For **client** probes larger than 8192 bytes, use the first-class staged probe path (`--staged` on `client eval`, `eval --client`/`--player`, or `exec`, or `staged_probe=` on `Runtime.execute_report`). Place the `.lua` file under `Packages/<package>/Client/` or `Packages/<package>/Shared/` (because `Server/` files are not downloaded to clients):

```bash
python3 nanos-middleware/scripts/runner.py client eval --staged Packages/<package>/Client/Probe.lua
python3 nanos-middleware/scripts/runner.py client eval --player 7 --package <package> --staged Client/Probe.lua --json
python3 nanos-middleware/scripts/runner.py exec --staged Packages/<package>/Shared/Probe.lua client_lua_run 7
```

```python
result = runtime.execute_report(
    "client_lua_run 7",
    package="<package>",
    staged_probe="Client/Probe.lua",
)
```

The middleware validates that the path stays inside `Packages/<package>/Client/` or `Shared/` (rejecting traversal, symlinks escaping the package, `Server/` paths, and non-`.lua` files), hashes the server-staged file with SHA-256, and dispatches a short `return Package.LoadFile("<package>/<rel>")()` loader over the existing correlated `client_lua_run` transport. Replies include `staged_source` (`path`, `load_path`, `package`, `scope`, `bytes`, `sha256`, `digest`, `digest_source`, `client_sync`) and preserve the exact same output bounds (`report["truncated"]`, top-level `truncated`, and `incomplete: true` whenever any output is truncated or not provably complete). Because Nanos client Lua cannot read `.lua` bytes via `File`, the digest covers the server-staged file at dispatch time; reload the package after adding or editing a staged probe so connected clients receive the updated file.

This pattern preserves authentication, package scoping, and the bounded transport
contract while allowing larger probe logic to execute reliably. The scope,
chunk-versus-returned-function contract, supported staging paths and the File API
limits are documented under [the probe recipe](#return-and-print-recipe-for-loaded-file-chunks).

#### Local limits and truncation diagnostics

Input rejections are diagnosed explicitly before dispatch rather than surfacing as engine syntax errors:

- **Local argument limit overflow:** Names the received byte count, limit (8192 UTF-8 bytes), cut position, and a bounded redacted excerpt, confirming the request was rejected locally and never dispatched.
- **Encoded request limit overflow:** Reports encoded byte length, hex-character count against the 18,000 limit, and submitted source size.

A parse rejection returned by the game runtime carries `report["input_diagnostic"]`
(and the same block at the top level of the result) with the diagnosis, the byte
counts, the parser location and a source pointer:

| Field | Meaning |
| --- | --- |
| `code` | `LUA_INPUT_TRUNCATED` or `LUA_SYNTAX_ERROR` |
| `truncated` | `true` when the parser stopped at `<eof>` or the engine echoed fewer bytes than were submitted |
| `received_bytes` / `submitted_bytes` | Bytes the engine echoed back / bytes this process submitted |
| `limit` | The 8192-byte diagnostic argument bound |
| `location` | `{"chunk": "lua_run", "line": 3}` when the engine named one |
| `source_line` | The bounded, redacted text of that line |
| `excerpt` | Bounded, redacted head and tail of the submitted source |
| `artifact` | `Packages/<pkg>/...` pointer when the probe loads a staged file |
| `message` | One-line actionable sentence, also printed by the CLI as `[input diagnostic] ...` |

`truncated: true` is only claimed from evidence: the engine parser reporting
`<eof>`, or an engine echo shorter than the submitted source. The raw parser text
is preserved in `engine_error` as evidence; the operator-facing `message` never
reduces to it. Excerpts always pass through the same secret redaction as client
launch diagnostics, so a quoted source line cannot leak a credential.

The `_wait` fail-fast compile path (`LUA_COMPILE_ERROR (observed after command)`)
appends the same diagnosis, so a command whose correlated report never arrives is
still diagnosed as truncation with the byte count the engine echoed.

### Required agent live verification

Run the isolated gate after middleware changes, from one retained host invocation:

```bash
python3 nanos-middleware/scripts/tests/runtime_e2e.py --server-root /absolute/operator-server \
  --host-dir /absolute/operator-server/.logs/windows-host \
  --output /absolute/operator-server/.logs/live-gate-<unique-run>
```

It authenticates the bridge before launching an engine, copies `middleware` and `collider` into a private server root, verifies server IPC, client readiness, shared Lua on both sides, middleware suites and fresh reload, then confirms owned cleanup. Shared configuration and sources are untouched. `report.json` and runtime logs remain under the output directory. A missing bridge or client returns failure; a server-only success cannot pass this gate. WSL requires the explicit operator bridge; native Windows can omit `--host-dir`. The host must see staged packages at the same path used by the retained invocation.

The staged root shares the operator's `Assets/` library instead of recursively copying it. POSIX uses a directory symlink; native Windows uses an NTFS junction (`mklink /J`), which needs no administrator privilege and resolves the same shared files. If the link cannot be created, staging stops with an actionable `ASSET_LINK_FAILED` error naming the cause and remedy; it never falls back to a silent full copy. Re-run with `--copy-assets` only to request an explicit, slow copy. Asset-free server roots stage no `Assets` entry, and engine binaries/libraries plus `middleware`/`collider` package scripts are staged normally. `--prune-staged` removes only the gate's private `server/` root and its ownership marker after the run, retaining `report.json` and runtime logs; staging failures roll back the same way, unlinking links without traversing them.

If bridge bootstrap reports `UtilBindVsockAnyPort`, run `runner.py --workspace <operator-server> host start --repair-stale` from an allowed host context. A retained Linux server session cannot repair Windows interoperability. Direct local startup remains supported for native terminals; disposable agent sandboxes use the retained session, durable host or manager routes documented in `NAT-AGENTS.md`.
