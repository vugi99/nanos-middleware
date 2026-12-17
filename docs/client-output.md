# Attributed Client Output and Log Sessions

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

Client launch checks Steam on the Windows host before spawning. If Steam or host inspection is unavailable, the client action fails before launch; server-only work remains available. Mock/custom environments can opt out with `client start --skip-steam-check`; this does not remove the game's Steam requirement. See [explicit runtime compatibility](parallel-runtime.md#master-workflow-compatibility) for the durable Windows bridge, native health monitoring and direct-runtime limits.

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
