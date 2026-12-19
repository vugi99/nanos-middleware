# Explicit runtime contexts

The public Python API requires Python 3.11+ and has no runtime dependencies:

```bash
python3 -m pip install -e /path/to/nanos-middleware
```

```python
from pathlib import Path
from nanos_middleware import Runtime, RuntimeContext

runtime = Runtime(RuntimeContext(
    root=Path('/srv/nanos/session-a'),
    state_dir=Path('/srv/nanos/state/session-a'),
))
server = runtime.start_server(offline=True)
runtime.wait('server_ready', timeout=120)
clients = runtime.start_clients(count=1, game_port=7020, light=True)
runtime.wait('client_ready', count=1, timeout=90)
cursor = runtime.execute('package reload all')
runtime.wait('client_ready', count=1, cursor=cursor, timeout=90)
cursor = runtime.execute('client_lua_run return "round-" .. "trip:" .. tostring(Client.GetLocalPlayer():GetID())')
runtime.wait('pattern', pattern='round-trip:', cursor=cursor, timeout=30)
print(runtime.logs(cursor))
runtime.stop_clients(clients)
runtime.stop_server(server)
```

## Context and Staging

- The session manager selects and stages canonical package sources, writes each isolated `Config.toml`, and assigns game ports. Its adapter constructs `RuntimeContext` and passes the assigned port to client launch; agents using the manager do not allocate ports themselves.
- `Runtime` accepts explicit roots and does **not** create Git worktrees, synchronize packages, rename engine packages, or alter `Config.toml`.
- A staged snapshot can combine several editable worktrees plus frozen dependencies, and two snapshots may contain different builds of the same canonical package name.

## Server Launch and Process-Group Isolation

- **Linux / WSL**: Launches the native `NanosWorldServer` executable directly with an explicit `cwd` and `LD_LIBRARY_PATH` (avoiding `NanosWorldServer.sh`'s resolved-path `cd`), using a private per-run Unix socket in a random directory under the OS temp directory. WSL Windows `.exe` server launch is unsupported — use the native Linux server.
- **Native Windows**: Uses a private authenticated loopback endpoint.
- **Detached helper & process groups**:
  - The helper retains `stdin` across manager restarts, and its PID/start identity is persisted alongside the engine identity.
  - On Linux, the native server and ordinary descendants inherit the detached helper's private process group. `stop_server` signals that verified helper via `pidfd`; only the still-live helper sends `TERM`/`KILL` to its own group, and the caller verifies both helper and engine exit.
  - If the helper has already died, `stop_server` pins the surviving engine, verifies its private group, and pins and stops discovered members individually (no numeric group signal is sent from the caller). Context B therefore remains untouched even when Context A has a child that ignores `TERM`.
  - Deliberately detached `setsid`/daemonized descendants escape this ownership contract and are unsupported; managed-test packages must keep subprocesses in the owned group. Missing ownership still requires operator recovery.

## State Files and Durable Launch Gate

- State files live under `state_dir`:
  - `runtime_server.json` (server ownership record)
  - `runtime_clients.json` (Windows client ownership records)
  - `server-<run>.log` (per-run server log)
  - `ipc-<run>/launch.json`, `go`, and `helper.log` (retained after stop for diagnosis; `launch.json` holds the expired IPC token; mode `0600` on Linux)
- State and channel files are private to the owning OS account (protect directory permissions and Windows ACLs), and tokens/channel paths rotate every run. Operators may remove stopped run directories after inspecting their evidence.
- The helper cannot spawn a child until its identity and pending launch have been persisted. Atomic ownership writes `fsync` the file (and, on Linux, its directory) before releasing the durable launch gate. `owned_server()` and `owned_clients()` support restart recovery.

## Process Identity, Client Recovery and Shutdown

- **Identity & status**:
  - Records store PID, process identity, platform, context, root, and run identity. Linux identity combines `boot_id` and `/proc` start time; Windows uses CIM `CreationDate`.
  - `process_status(record)` returns `alive`, `dead`, or `unknown`. Missing identity, foreign context, or unavailable Windows inspection returns `unknown` and refuses termination; managers must retain capacity for uncertain records.
- **Client launch & attribution**:
  - Client launch records retain the launcher and verified Shipping game/CEF descendant identities. The Shipping game is the primary client PID; launcher exit alone never establishes that the client stopped.
  - Child discovery follows only a verified parent identity with a strictly later `CreationDate` (no process-name kill or broad process adoption).
  - Windows launch uses `Start-Process -PassThru`, verifies the executable and exact `+connect` address, and persists a durable unknown launch intent before spawning so failed attribution retains that intent/PID without adopting another process.
  - Each client receives a unique `-nanos-session-<run_id>` command-line tag. `recover_clients()` queries only that exact tag and promotes a single candidate after executable, endpoint, and identity verification; zero or ambiguous matches remain uncertain and retain capacity. Recovery never claims or stops untagged clients. Localized PowerShell diagnostics are decoded safely using explicit UTF-8 output.
- **Client shutdown**:
  - Only verified selected PIDs are stopped; a failure stopping one client does not prevent attempts on other selected clients. Successful exits are archived in `runtime_clients_history.json`, while uncertain records and aggregate errors remain visible.
  - `stop_clients` sends `CloseMainWindow` to the verified Shipping game, refreshes its descendant graph (two batched process snapshots verifying parent identities before and after discovery; status uses one batch), and force-stops remaining exact identities in leaf-before-parent order.
  - Graceful parent exit preserves already-verified descendants. A final graph audit catches late children created while a recorded parent was provably alive; an untracked child born after the last parent proof remains uncertain and retains ownership. Avoid packages that spawn new Windows subprocesses during shutdown.
  - Both graceful close and force termination hold a native `OpenProcess` handle across exact CIM `CreationDate` verification and the action (`TerminateProcess` + exit wait on that same handle), so numeric PID reuse cannot redirect termination. Active ownership is removed only after verified absence of the full recorded tree.
  - `owned_clients()` refreshes known live graphs and remains `alive` if any verified owned descendant is still running.

## Lifecycle Errors, Readiness and Checkpoints

- **Lifecycle guarantees**:
  - `start_server` refuses an existing live or uncertain run. `stop_server(record)` and `stop_clients(records)` return `True` only after verified absence.
  - Errors raise `nanos_middleware.RuntimeError`, invalid arguments raise `ValueError`, and expired waits raise `TimeoutError`. Waits fail immediately on server exit or uncertain ownership. Timeout helpers operate on their captured run identity, never a future run.
  - Server launch failures retain logs and available ownership state for diagnosis.
  - Client connection/readiness waits report fresh engine version rejections as `CLIENT_VERSION_MISMATCH` (with server and client versions in `client_connection_errors`); a launch checkpoint excludes earlier rejections. The client watcher refreshes its context-owned graph before each check so launcher exit does not abandon a still-running game or late CEF helper.
- **Checkpoints, logs and paging**:
  - `execute(command)` returns the checkpoint (`run_id`, `inode`, `offset`) captured immediately before writing to the target server's `stdin`.
  - `logs(cursor)` and `signals(cursor)` reject foreign runs, rotated files, or truncation and never fall back to archived/unrelated logs.
  - `logs()` returns at most 1 MiB by default (tail without a cursor; first bytes after the offset with a cursor; pass `max_bytes=None` for all matching bytes).
  - `read_log_page(cursor=None, max_bytes=65536)` returns `{output, cursor, truncated_before, has_more}` (page size bounded to 1 MiB; malformed bytes decoded with replacement characters).
  - Checkpointed readiness waits require newly emitted ready lines (a ready line before package reload cannot satisfy them). Pattern waits accept `count` and require that many matching lines after the checkpoint.
  - Client-originated output uses the same cursor shape via `client_output`; see [Attributed client output](#attributed-client-output).

## Standalone workflow

No manager installation or MCP connection is required. Run from a server root
containing Config.toml, Packages and the native server binary. The direct
commands below assume the server remains accessible after each command returns.
For per-invocation PID namespaces, use a retained `runner.py ... session` and
send these operations through its request handle. If the tool cannot keep that
invocation alive, use the [durable host fallback](durable-session.md) for
standalone work; parallel runtimes must use `nanos-session-manager`. See
[Agent Sandbox Sessions](../NAT-AGENTS.md#agent-sandbox-sessions) for the route
selection and transports.

```bash
python3 nanos-middleware/scripts/runner.py server start --offline
python3 nanos-middleware/scripts/runner.py signals wait --server-ready --timeout 120
python3 nanos-middleware/scripts/runner.py client start --count 1 --connect 127.0.0.1:7777
python3 nanos-middleware/scripts/runner.py signals wait --client-ready --timeout 90
python3 nanos-middleware/scripts/runner.py exec 'list_players'
python3 nanos-middleware/scripts/runner.py exec 'package reload all' --wait-for '[middleware] Player ready:' --timeout 90
python3 nanos-middleware/scripts/runner.py logs --target server
python3 nanos-middleware/scripts/runner.py client stop
python3 nanos-middleware/scripts/runner.py server stop
```

Standalone state is isolated in `.logs/standalone/`. Start replaces only this
standalone context's server; stop never adopts an untracked process or manager
record. Existing global `.logs/server.pid` files are not ownership evidence and
are not adopted by the adapter. An existing manually launched/legacy server must
be stopped by its operator before a conflicting standalone launch. Server/client
stop status always concerns the selected local context.

## Windows client cache verification

Clients share Unreal's Saved/Packages cache and buffered client log paths. Default
simulated tests establish runtime routing and state isolation; they cannot prove
the engine cache isolates same-name, same-version package builds. Use fresh
checkpointed client-ready signals and per-build client Lua markers before and
after reload/reconnect. A complete live matrix passed on nanos world 1.157.1
with offline Linux/WSL servers and Windows clients on 2026-10-03. Two repository
worktrees per session supplied divergent builds of the same canonical package
names and versions. Client replies proved initial builds, isolated reload and
deletion, fresh reconnects, and a separate combined integration snapshot while
the other session remained active. Five client launches and 35 saved process
identities were verified stopped; all three servers exited. Evidence is retained
in `<server-workspace>/session-validation/process-tree-final-20261003-resumed/report.json`.

This establishes the tested engine/client configuration only. Repeat the matrix
after engine/client upgrades or cache changes; do not infer support for other
platforms from simulated tests. If fresh build checks fail or are unavailable,
use server-only parallel testing or serial client verification after other
clients have stopped. Do not rename packages to
hide this matrix or clear another active session's cache. `client cache-clear`
refuses deletion while any Windows Nanos game or WebUI helper process is detected running. Standalone
cache clear remains available when clients are stopped.

Independent user sessions require no supervising agent or child-agent delegation.
NAT's `parallel_agents` setting concerns coexistence and editable worktrees;
optional delegation is a separate choice. See the
[NAT guide](https://github.com/vugi99/nanos-agent-tools/blob/master/NAT-AGENTS.md),
[manager guide](https://github.com/vugi99/nanos-session-manager/blob/master/README.md)
and manager's operator guide for source selection, synchronization and targeted
build verification through its implemented session API.

## Validation

```bash
python3 scripts/tests/run_all.py
python3 -m unittest discover -s tests -v
```

The default suite preserves CLI parsing, utility, WebUI and sandbox regressions
and includes the explicit Runtime tests. The second command runs just those
Runtime tests, which start stub servers in two contexts, verifies routing, recovery,
reload checkpoints, same-name staged builds, frozen dependencies, exact client
ownership, attribution failure, timeouts and the actual standalone subprocess CLI.
Both run without game binaries or Windows interop. The opt-in manager live harness
is the integration test for two offline real servers, Windows clients and the
per-build cache matrix; invoke it explicitly from nanos-session-manager. It must
preserve original Config.toml/source checkouts, retain per-session logs and clean
up only identities it created. Missing client interop is reported as a limitation,
not evidence of successful cache isolation.

The multi-server/multi-client live matrix is maintained in
`nanos-session-manager/scripts/live_parallel.py`; it exercises this API through
its real adapter. Middleware's own live harnesses cover standalone commands.
CI triggers on the reusable package and its tests, and checks their formatting.

For a standalone client record that remains irrecoverable, quiesce all writers
and timeout watchers for that context, inspect every recorded process and
establish absence or take responsibility for any remaining process before
releasing ownership. Use the explicit operator command:

```bash
python -m nanos_middleware.recovery --root /srv/nanos/session-a \
  --state-dir /srv/nanos/state/session-a --run-id <client-run-id> \
  --reason "Manually verified recorded process tree absent" \
  --acknowledge-processes-checked
```

It performs no process termination and retains an abandonment tombstone plus
all recorded identities in client history. Delayed watchers refuse to stop or
re-persist an abandoned record. For manager-owned contexts, stop the manager
and use its offline session recovery command instead. No normal stop command
automatically discards uncertain ownership.

## Master workflow compatibility

`Runtime.execute` accepts multiline Lua requests with `lua_run`, targeted `client_lua_run`, or `package run <name>` headers. The shared encoder preserves UTF-8 and line endings in one physical console command. Other multiline batches are rejected; send their commands separately. The standalone CLI also supports `--file`, stdin, `--lua`, completion-file waits and client/player signal aliases.

New helpers advertise request-ID support. A failed console connection is retried once with the same authenticated ID; the helper returns the original checkpoint without repeating stdin delivery. It retains bounded replies/unknown-delivery tombstones for sixty seconds, and rejects expired retry requests before fresh dispatch. Old helpers receive no automatic replay. An unconfirmed result reports delivery unknown and requires log inspection. `--verbose` displays a retry. `stop_server(kill=True)` skips graceful engine shutdown after exact identity verification and still verifies owned-helper/group cleanup. Standalone `--force --pid` can select only its already-owned PID; untracked PID adoption and legacy `--stale-session` recovery are unavailable on this route.

Standalone `--workspace` resolves the explicit root before installing the adapter. `--client-context NAME` selects a private `.logs/contexts/NAME` runtime; the default remains `.logs/standalone`. A `runner.py session` handle retains a sandbox invocation, while a manager handle owns an application runtime. Concurrent managed development always uses the manager route. Console sessions, source worktrees and manager handles are separate resources.

Client records retain their server run ID. Readiness waits report stale-run disconnection, unavailable ownership, exited clients and session-scoped heartbeat hangs before timing out. They never infer a process-to-player mapping. Shared cache deletion fails closed if any Windows game is active or inspection is unavailable.

For sandboxed WSL clients without direct Windows interoperability, an operator starts `runner.py --workspace <host-workspace> host start` outside the sandbox. Set `RuntimeContext.windows_host_dir` to that workspace's absolute `.logs/windows-host` directory; the manager exposes the same operator setting. The reusable package sends authenticated, bounded file requests without changing cwd or invoking local PowerShell. It supports launch, full process snapshots, pinned identity actions, Steam preflight and native client health monitoring. The read-only `steam_status` action includes verified Steam state, cooldown, shared auth-ticket degradation and Windows physical memory; Steam's pending-ticket count is explicitly unknown because no supported query exists. An observed host-wide exhaustion is shared through the bridge and blocks later launches until Steam's process identity changes after recovery. A configured but unavailable or outdated host never falls back to another launch path. Each runtime keeps its own launch intents, client identities and timeout watcher; the watcher retains the explicit bridge path across manager restarts. Bridge stop actions are limited to recorded identities inside the configured client installation. The operator must restart the Windows bridge after updating its host script.

Native host monitoring supplies crash/modal/Steam diagnostics and protects client console QuickEdit. Heartbeats supply game-thread hang evidence in both direct and bridge routes. Native monitoring without the bridge and native Windows server execution require separate verification. No new process-to-player attribution guarantee is introduced.

### Diagnostic completion and versions

`Runtime.execute_report(command, wait_for=None, timeout=30)` sends middleware diagnostics with unique IDs and awaits their exact completion signal. It returns failed Lua results as failed reports and raises on a missing completion/transport timeout. Native engine commands return `sent`, or `observed` following the requested fresh log wait. Loading the Lua `middleware` package is sufficient.

Diagnostic arguments are bounded to 8192 UTF-8 bytes total, and the encoded JSON transport request is bounded to 9000 bytes (18,000 hex characters). Exceeding these limits raises `InputValidationError` locally before console dispatch. For larger probes, stage the script in a package source file (e.g. `Packages/<pkg>/Server/Probe.lua`) and execute a short loader: `runtime.execute_report('lua_run return Package.Require("Server/Probe.lua")', package="<pkg>")`.

Engine parse rejections return `report["input_diagnostic"]` (mirrored at top-level) containing `code` (`LUA_INPUT_TRUNCATED` or `LUA_SYNTAX_ERROR`), `truncated`, `received_bytes`, `submitted_bytes`, `limit`, `location`, `source_line`, `excerpt`, `artifact`, and `message`. Probes evaluating to callables carry `incomplete: true` and `probe` (`executed: false`, `PROBE_RETURNED_CALLABLE`, artifact pointer).

Failed middleware diagnostics return `status="failed"` and the complete correlated
report in `result["report"]`. Its `code` field preserves stable failure codes such
as `LUA_COMPILE_ERROR` and `LUA_RUNTIME_ERROR`. A failed terminal report returns
immediately without waiting for an optional `wait_for` success marker.

When using `required_outcome`, the matched line must have a structured outcome
field (`outcome=TOKEN` or `"outcome":"TOKEN"`). Unstructured summary markers (such
as focused `collider testfile` runs) must be awaited without `required_outcome`.

`Runtime.preflight_clients(policy=...)` returns and persists selected server/client installations and exact engine build comparison evidence. Managed callers use `reject_unknown`; standalone contexts default to `allow_unknown`. Metadata detection uses engine-specific binary literals, never arbitrary version strings or Unreal file product versions. Unknown layouts remain unknown; no automatic updates occur. Checks are repeated before client launch and changed running server installation identities require an owned restart. Windows bridge hosts expose the read-only `runtime_installation` action for their configured client installation.

### Command waits and failure evidence

Pattern waits with a command cursor inspect output after the dispatch checkpoint. Command console echoes (`CONSOLE:`, `Executing:`, `[client_lua_run] Executing local client code:`, `[echo]`, relayed client frames, and unstamped multiline continuation lines) and completion frames (`COMMAND_END <id> {...}`) are excluded from ordinary marker waits. Completion waits must pin the request ID; a generic `COMMAND_END` pattern is insufficient.

Matching is a **case-insensitive literal substring, not a regex**. Successful waits return `matched_line`, `matched_raw_line`, `matched_line_index`, `matched_line_count`, `scanned_lines`, `excluded_echo_lines`, `echo_match_lines`, `wait_semantics`, `wait_window` (`post-dispatch` with cursor, `retained-history` without), `checkpoint`, `run_id`, `pattern`, `request_id`, `command`, `transport` and `wait_provenance`. `execute_report` also returns top-level `request_id`/`transport` and `completion` with the matched `COMMAND_END` frame. A report filename containing a bare run ID is an ordinary literal match, not a source echo; `matched_line` and `wait_provenance` show which raw line satisfied the wait. Always pass the dispatch cursor to avoid matching retained history, and use a fresh PTest caller ID for each invocation.

Command rejection (`Usage:`, `Unknown command:`, `Command not found:`) fails the wait with `CONSOLE_COMMAND_REJECTED`; nested usage lines from running PTest suites are excluded. Wait failures include `command_context` (checkpoint, server `run_id`, `request_id`, `command`, `transport`, `log_path`, up to 64 KiB current output, awaited `pattern`, `wait_semantics`, `hint`, `closest_lines`, `truncated_before`, and `diagnosis`) and expose the same values as attributes on the exception (`error.output`, `error.log_path`, `error.run_id`, `error.request_id`, `error.checkpoint`, `error.truncated_before`, `error.closest_lines`, `error.matched_line`, `error.code`). `diagnosis=source_echo_only` means the literal appeared only in excluded echo/source lines. When a correlated report completed but the requested marker was not emitted, the wait remains a timeout and reports `command_completed_without_marker=true` with `diagnosis=command_completed_without_marker`; completion never satisfies an arbitrary marker. The CLI prints a bounded summary, and `--json`/`--out PATH` emit or save the complete reply.

For complete long-run capture, start `read_log_page` from the command's cursor
and follow its returned cursor while `has_more` is true. Without a cursor the
first page intentionally reads a tail: `truncated_before=true` means earlier data
was omitted even if `has_more=false`. Neither flag alone proves a complete run
was captured. Retain the complete log path with bounded captures.

### Client process, monitor and command readiness

Process identity/liveness, Windows host heartbeat, native health publication,
engine Player-ready events and correlated Lua replies are independent facts.
`CLIENT_HEALTH_UNAVAILABLE` reports a missing, stale or unreadable native monitor;
it does not prove that a live process failed to launch. A failed monitor request
includes its predicate, the live `process_status`, host availability and heartbeat
age where readable. Monitor startup failures preserve a verified live client and
record `health_monitor` on its launch record. Dead or uninspectable processes,
reported crashes/hangs and server-generation disconnects still fail readiness.

`clients_ready` continues to count engine Player-ready events. For light clients
that can answer diagnostics without that log event, use a fresh command gate:

```python
receipt = runtime.wait("client_command_ready", count=1, timeout=30)
proof = receipt["client_command_readiness"]
assert proof["command_ready"]
print(proof["ready_player_ids"], proof["request_id"], proof["checkpoint"])
```

`probe_client_readiness(count=1, timeout=30)` performs one such probe. The gate
requires successful nonce-correlated client replies containing a new marker and
returns their player IDs; it does not increase `clients_ready` or infer which
Windows process replied. This proof concerns the observed instant and must be
repeated after reload/reconnect. Failure to reply is distinct from an unavailable
native monitor. Health warnings remain in signal snapshots for diagnosis while
`CLIENT_HEALTH_UNAVAILABLE` alone does not abort connection/readiness waits.

A client that starts, stays alive and never connects can still have failed at
launch. Steam auth-ticket exhaustion in the launch's own attributed client log is
classified as `CLIENT_STEAM_AUTH_EXHAUSTED` (`client_steam_auth_exhausted`):
`start_clients` and the command-readiness gate raise `ClientLaunchError` with
bounded evidence instead of reporting only a timeout, and the recorded block
refuses new launches until the operator resets it. Stale or peer log sections are
never attributed to this launch. A fresh log containing the FATAL without this
launch's run marker is reported separately as `host_wide_unattributed` evidence
(`error.host_wide_launch_failure`); it does not create a per-launch block or prove
which client failed. See
[Client launch failure and Steam auth-ticket exhaustion](operations-and-cleanup.md#client-launch-failure-and-steam-auth-ticket-exhaustion).

### Attributed client output

Three sources must not be conflated, and only two of them carry an exact client
identity into this process. Collected **evaluation returns** come from a
correlated `client_lua_run` report and name the player that answered.
**Bridge-forwarded** client output is the echo the in-game middleware writes into
the server console (`ClientLuaResult ...`, `Client runtime error from <name>
(ID: n):`); its identity is the echoed player ID and its source is a log echo.
Raw client `Console.Log` lines are not forwarded by the middleware bridge.
Native **Windows client logs** are machine-global Unreal files with no player or
process attribution; `logs --target client` labels them `unqualified_global` and
they are never per-client evidence.

Every `client_lua_run` result carries `client_output`:

```python
result = runtime.execute_report('client_lua_run all return "value"')
page = result["client_output"]
print(page["attribution"]["clients"], page["truncation"])
entry = result["report"]["clients"][0]
print(entry["truncated"], entry["truncation_evidence"], entry["remainder"])
```

`client_output` contains `entries`, `truncation`, `attribution`, `not_captured`,
`artifact`, `cursor`, `output`, `truncated_before` and `has_more`. The in-game
bridge cuts each client entry before transmission at 512 UTF-8 bytes (trimming incomplete code points), so `truncated` is `True` only
when incompleteness is proven (its ` [truncated]` marker or a NUL-padded record),
`None` when the entry is within three bytes of the bridge bound or the composite reply reported
truncation without naming an entry, and `False` when the entry is below the
bound. `None` is not "captured everything"; `not_captured` states that text
beyond the bridge bound was never transmitted and cannot be recovered here.

Retention and paging mirror server logs. `read_client_output_page(cursor,
max_bytes=65536)` returns `{output, cursor, truncated_before, has_more}` with the
same strictly validated cursor (`run_id`, `artifact`, `inode`, `offset`),
1 MiB page bound and refusal of foreign sessions, unretained artifacts and
rotated/truncated files. `client_probe_output(player=..., request_id=...)` starts
at the beginning of the newest retained probe and never substitutes another
client's output; `client_output_channel(cursor=None, max_bytes=65536)` pages the
session channel of bridge echoes and refreshes it incrementally, so a line that
arrives after the command completed is still observed. Probes are retained for
the most recent 32 requests per context and the channel artifact rotates at 4 MiB;
a cursor whose artifact was pruned or rotated is refused rather than served from
another session. The channel also starts a new generation when the owned server log
is **replaced** rather than appended to -- a replacement can reuse the inode, so the
previously scanned bytes are compared as well -- and entries describing the replaced
bytes are dropped rather than carried into the new generation. Absence of forwarded lines is reported as `not_observed`, which
is not proof that a client produced no output -- a disabled bridge and Unreal's
buffered client writes look identical.

`Runtime._client_diagnostic_snapshot(cursor)` (used by timeout and failure
diagnostics) now also carries a bounded `client_output` document, so a failed
client probe includes attributed context instead of only global error tails.

### Live server version regression

`runtime_e2e.py` requires recognized server build metadata before launch and
compares the actual launched binary's version with its fresh `Starting Server`
log line. An unknown, ambiguous or mismatched version fails the live gate; it
cannot pass because the default standalone policy allows unknown metadata.
Fixtures cover both the historical `Failed to erase Entity #` neighborhood and
the 1.160.0 `Re-Spawning Entity ID #` layout. Unknown preflight results explain
`version_policy=reject_unknown` and the operator's `version_policy=allow_unknown`
option; this option never allows a known version mismatch or changed running
installation identity.

### Isolated staging and asset links

`runtime_e2e.py` is the only middleware-owned harness that stages a private
server root. It continues to copy `middleware`/`collider` package scripts and
stages the engine binaries and libraries used by the platform path, but it no
longer recursively copies the operator's `Assets/` library on any platform:

- POSIX stages a directory symlink at `<output>/server/Assets`.
- Native Windows stages an NTFS junction created with `cmd.exe /d /c mklink /J`,
  which requires no administrator or Developer Mode privilege and resolves the
  same shared files. Junctions require a local filesystem target; that is the
  supported placement for the private output root.
- With no `Assets/` directory, no asset entry is staged.

A failed link raises `ASSET_LINK_FAILED` with the platform mechanism, the
underlying diagnostic, and the remedy. The gate never silently falls back to a
full copy. `--copy-assets` is the explicit opt-in for operators who need a real
copy on a filesystem where links are unavailable; it is documented as slow and
duplicative, not as the default.

Staging writes an ownership marker, `<output>/staged-session.json`, recording
the root name, platform and asset mode. A later failure rolls back only
`<output>/server`; `--prune-staged` removes that root and the marker after a run
while retaining `report.json` and runtime logs. Both paths unlink symlinks and
junctions instead of entering them, and prune refuses a missing or tampered
marker, so the operator's `Assets/` directory is never traversed for deletion
or modification.

Only `runtime_e2e.py` had a full asset copy. `live_e2e.py` and `server_e2e.py`
run in place against the operator workspace and swap `Config.toml` temporarily
without staging a root or copying assets; `wsl_e2e.py` delegates session roots
to `nanos-session-manager`, whose independent asset copy is tracked separately
(session-manager issue #37).
