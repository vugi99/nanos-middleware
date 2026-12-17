# nanos-middleware — NAT Runtime Operations

Python middleware for controlling the Nanos World Server and Client, executing console commands, inspecting WebUIs, capturing client windows, waiting on deterministic runtime signals, and reading game logs.

- **Entry point**: `nanos-middleware/scripts/runner.py`

> [!NOTE]
> When working inside `nanos-agent-tools`, agents should invoke the `nanos-middleware` skill, which points to this file. This document is the single source of truth for the middleware's runtime operations.

Read [the explicit runtime/operator guide](docs/parallel-runtime.md) for API contracts, fresh reload checkpoints, staged worktree builds, ownership/failure rules, cache limitations and a complete standalone workflow. Independent user sessions do not require delegation; NAT worktrees, manager staging/ports and middleware runtime contexts have separate responsibilities.

## Operational Rules
- **Choose the runtime session for the tool boundary**: Use ordinary `runner.py` commands only when the server remains accessible after the launch command returns in that tool environment. For later calls in separate PID namespaces, a retained JSONL session started with `session --handoff` publishes a route that runs commands in the recorded owner's context. If the tool can retain only stdin, keep using that same handle. Without a live owner route, a new session cannot adopt the inaccessible process; return to its owning host or use an external broker/session manager already running in that context. The opt-in [durable host session](docs/durable-session.md) controls runtimes launched through that broker. Parallel work always uses `nanos-session-manager`; never point `durable_session.py` at a manager runtime. See [Agent Sandbox Sessions](#agent-sandbox-sessions) for the decision and transports. Windows host access is a separate prerequisite.
- **Never Use Random Wait Times**: Do **NOT** guess arbitrary sleep/wait durations after starting the server or clients. Always block on deterministic runtime signals via `runner.py signals wait` (see [Signal-Based Waiting](#signal-based-waiting-replaces-random-waits)). Signals are detected from the server log by the middleware, not by timing guesses.
- **Client Boot Time**: Clients take 5-15 seconds to boot and connect to the server. Wait for the `client_connected` signal (`signals wait --client-connected`) instead of a fixed sleep before checking server logs or performing tests.
- **Full client startup crashes**: Avoid `-nosound` for full clients. On the tested UE 5.7.4 client, adding it causes an immediate null pointer access violation; the same full launch without it connects and completes a client Lua round trip. Native health monitoring reports tracked UE fatal dialogs as `CLIENT_CRASHED`, including bounded dialog text when Windows exposes it, through client status and readiness waits. See [the launch investigation](docs/validation/full-client-launch-20261014.md). A crash reporter with custom rendered text may expose only its title; use the matching local UE crash context for the exception details.
- **Sandboxed WSL client transport**: Before launching clients in an isolated workspace, inspect the operator workspace's Windows bridge with `runner.py --workspace <operator-workspace> host status`. Pass `--host-dir <operator-workspace>/.logs/windows-host` before `client` or a retained `session`; the server session does not provide Windows interoperability. If the heartbeat is stale, use `host start --repair-stale` from an allowed host context. `WSL_INTEROP_UNAVAILABLE` identifies a blocked direct Windows invocation, not a game startup failure. Managed runtimes select the same transport through `RuntimeContext.windows_host_dir`; keep their lifecycle on the manager route. See [the explicit bridge guide](README.md#usage).
- **Client restart diagnosis**: Local client launch records carry the server instance ID. A changed instance produces `DISCONNECTED (server restarted)` in `client status` and fails client-ready/connected waits with `CLIENT_DISCONNECTED` and the `client stop` then `client start` recovery hint. Process liveness remains separate. Multi-client PID-to-player mapping and remote server connections are unknown; do not infer individual readiness from roster counts. Auto-stop notes are bounded; use `client status --verbose` for the full history.
- **Clients Never Reconnect After a Server Restart**: A client connects exactly once, at launch, through the game's `+connect <host>:<port>` command line. Nothing re-issues it: there is no reconnect API in the middleware or the engine, and a running client process cannot be attached to another server. After any `server start`, previously tracked clients stay alive but disconnected — `client status` reports a disconnected connection state, and readiness waits fail with `CLIENT_DISCONNECTED`. Recover by restarting them: `client stop`, then `client start --count N`, then wait for `client_ready` again. A relaunched client receives a **new, higher player ID** (IDs are never reused), so re-read `list_players` before any `client_lua_run <id>` or other ID-targeted command.
- **Default Client Target**: `runner.py client start` without `--connect` uses the live server owned by the current standalone runtime, including its selected port. If no live owned server is available, it keeps the `127.0.0.1:7777` fallback; explicit `--connect` always takes precedence.
- **Attributed Client Output**: A `client_lua_run` reply now carries a `client_output` block with per-entry truncation marks, a retained artifact and a continuation cursor; read it with `runner.py client output --player <id>` (add `--channel` for the session channel of bridge echoes). **Never claim missing text was captured**: `truncated: null` means completeness could not be established, and text beyond the in-game bridge bound was never transmitted. See [Attributed Client Output](#attributed-client-output-preferred-path) below for the three sources and the return-and-print recipe.
- **Client Log Reading (last resort, single-client only)**: Unreal Engine buffers client-side log writes in memory, so client log files are frequently **0 bytes or incomplete** while a client runs, and reading them does **not** work for multiple concurrent clients at all. A graceful `client stop` forces a flush, so a **single** client's log is usually complete and readable after `client stop` (a force-kill still loses buffered output). Client-target files are one machine-global Unreal directory, so every `logs --target client` read is labelled `attribution: unqualified_global` and is **never** per-client evidence; NUL padding is removed and reported. **Prefer the attributed channel** (`client output`) for client diagnostics; use `logs --target client` only as a last resort, and only for a single client after a graceful stop.
- **Explicit Contexts & Targeted Stopping**: Parallel runtimes use `nanos_middleware.Runtime(RuntimeContext(root, state_dir))`. Standalone `runner.py` replaces only its own `.logs/standalone/` server. Stop requires exact process identity; never stop every Nanos process or adopt an unrelated PID. Manager sessions obtain ports from the manager.
- **Offline Mode Required for Multiple Local Clients**: Steam authenticates a single client per account per machine, so spawning more than one client on the same computer (`client start --count 2`) makes the additional client(s) fail to connect. Start the server with `--offline` (`runner.py server start --offline`) so every local client can connect.
- **Auto-Stop Timeout**: Server and client instances auto-stop after the specified timeout (server default: 1200s; light client default: 1200s; full client default: 600s). Check the remaining time with `server status` / `client status`, which report `Auto-Stop in: <n>s` so a client does not silently die mid-test.
- **Session IPC Authentication**: Each context has a private authenticated channel and a fresh random token per server run. Linux uses a Unix socket; native Windows uses an assigned loopback endpoint. `runner.py` automatically manages standalone authentication.
- **Server Configuration (`Config.toml`)**: The server is launched with parameters set in `Config.toml` (the middleware does not pass package names or configuration settings via CLI). Make sure `Config.toml` is correctly configured (e.g. correct loaded packages and settings) before launching the server or using the middleware. **Do not confuse this with `nanos-agent-tools/Config.md`** — the latter is the agent-tools configuration file (rule precedence, `<project-docs-dir>`), not a server setting.
- **Steam App ID / Playtest launches**: The server uses the Playtest App ID by default. Client launches add `-playtest` automatically. The client path resolver prefers the regular Steam install (`.../common/nanos-world/NanosWorld.exe`) and falls back to the playtest-only install (`.../common/nanos-world-playtest/NanosWorld.exe`) when no regular install exists. To run the server with the normal game App ID, pass `--steam_app "game"` through `--extra-args`, for example:
  ```bash
  python3 nanos-middleware/scripts/runner.py server start --extra-args '--steam_app "game"'
  ```
  Steam launch options can also add `-playtest` outside the middleware, so account for configured launch options when diagnosing app ID behavior.
- **`middleware` Is Mandatory for NAT Runtime Work**: Load `Packages/middleware/` in the server's `Config.toml` `[game].packages`. It supplies the client readiness handshake used by `signals wait --client-ready` and the agent WebUI inspection bridge.
- **Middleware Owns Diagnostics**: Load the `middleware` package for `lua_run` / `client_lua_run`, readiness, WebUI commands and client error forwarding. Dynamic Lua and JavaScript evaluation grant arbitrary execution privileges; use these development packages only on trusted development and testing servers.

The explicit runtime guide describes shared multiline encoding, deduplicated IPC retries, completion-file waits, owned immediate shutdown, current client health signals and the operator-configured Windows bridge. Legacy untracked-PID/session recovery is not available through the standalone adapter; preserve uncertain ownership and use operator recovery.

## Agent Sandbox Sessions

Use this workflow when separate tool calls report `INACCESSIBLE or stale tracked
instance`, or a server launched in one call disappears in the next. A route
published by a live file-backed session lets later invocations hand commands to
that exact owner context. Keep the session invocation alive while the runtime is
in use. If the tool cannot retain that invocation, use the
[Durable host fallback](#durable-host-fallback) before starting a server;
ordinary detached processes cannot survive a sandbox that destroys their PID
namespace.

1. Open one long-lived tool invocation:
   `python3 /absolute/path/to/nanos-middleware/scripts/runner.py --workspace /absolute/path/to/server session`.
   In agent environments supporting persistent background processes (e.g. bash interactive sessions or stdin pipes), keep this invocation open and retain its session/command handle.
2. Send newline-terminated JSON requests to the process's standard input using that **same persistent session handle**. The JSON `id` correlates replies and is independent of the agent runner's process handle.
3. Wait for the initial `{"event":"ready",...}` reply. Send `server start`,
   inspect its matching `event: "result"` and `exit_code`, then send the Server
   readiness wait. Only send dependent commands after the preceding result
   succeeds. A successful launch alone does not establish engine readiness.
4. Run Server status, readiness, console commands, and stop through this retained
   invocation. Spawning a new isolated command for those operations creates
   another namespace and loses the session benefit. Filesystem reads can use separate
   calls. Poll or read stdout from the retained invocation to collect output;
   starting another runner process does not resume the session.
5. Stop the processes started for the work before closing stdin. EOF exits the
   command loop without performing cleanup, and the sandbox supervisor may
   terminate descendants when the tool invocation ends.

Example requests, sent **one at a time after inspecting each reply**:

```json
{"id":"start","argv":["server","start","--offline"]}
{"id":"ready","argv":["signals","wait","--server-ready","--timeout","30"]}
{"id":"exec","argv":["exec","list_players"]}
{"id":"stop","argv":["server","stop"]}
```

If the CLI session is unavailable in an older checkout, keep one interactive
shell invocation alive and send ordinary runner commands through its stdin.
This is the same namespace/lifetime workaround. Test the execution context
before changing versions; rollback alone does not solve namespace isolation.

### File transport when stdin is unavailable

Use a retained long-running invocation of:

```bash
python3 nanos-middleware/scripts/runner.py --workspace /absolute/path/to/server session \
  --request-file .logs/agent-requests.jsonl --response-file .logs/agent-responses.jsonl --handoff
```

The live owner route is recorded at `.logs/standalone/session_route.json` (or
under `.logs/contexts/<name>/` for `--client-context`). From later invocations,
use the runner command to query, execute against or stop the recorded runtime:

```bash
python3 nanos-middleware/scripts/runner.py --workspace /absolute/path/to/server handoff -- status
python3 nanos-middleware/scripts/runner.py --workspace /absolute/path/to/server handoff -- exec players
python3 nanos-middleware/scripts/runner.py --workspace /absolute/path/to/server handoff -- server stop
python3 nanos-middleware/scripts/runner.py --workspace /absolute/path/to/server handoff -- session-close
```

Handoff checks the route heartbeat, private session token, runtime run ID and
recorded owner identity inside the owner context before dispatch. Keep both
transport files in the shared workspace. The route expires when its retained
session exits or stops heartbeating; missing, expired or mismatched routes leave
runtime state intact. Stop the server before closing the session.

Without a live route, return to the recorded owning host/PID namespace. A new
retained or durable session cannot adopt an inaccessible process. If that owner
context cannot be reached, only an external broker or session manager already
running there can provide the handoff. The durable host fallback controls
standalone runtimes launched through that broker; it is not an adoption service.

Requests run sequentially in worker processes in the retained namespace. Each
has a 180-second watchdog, adjustable with the request's JSON `timeout` field;
set it above any command `--timeout`. A watchdog returns `SESSION_WATCHDOG` and
permits later requests to run; it does not prove that an engine command stopped.
Stop owned processes explicitly before sending
`{"id":"close","argv":["session-close"]}` or closing stdin.

Both stdin and file transports flush `{"event":"accepted","id":...}` after
request validation and before worker launch. The acknowledgement confirms only
acceptance, not completion, delivery to the engine, or side effects. Queued
requests are acknowledged when their turn begins. Each request then emits one
matching `event: "result"` with its `id`, `exit_code`, and captured `output`;
wait for that result before sending dependent commands. Malformed or refused
requests emit a terminal result without an acknowledgement and leave the
session available for later requests. Valid `session-close` requests receive
an acknowledgement followed by their final result. Consumers that wait for
completion must ignore `accepted` events and select the matching `result`.

Do not truncate/replace active stream files or reuse request IDs. Partial lines
wait for completion; after 30 seconds without growth, `PARTIAL_REQUEST` rejects
the trailing fragment (null ID). Append a newline before submitting more work.
Malformed complete lines return errors without stopping the stream. On restart,
the response `.cursor` resumes consumption; in-flight requests return
`SESSION_INTERRUPTED` with unknown delivery and are never replayed. Readers must
ignore unrelated IDs and tolerate a damaged trailing response or duplicate
interruption diagnostics. See [file session contract](README.md#file-sessions-for-tools-without-writable-stdin)
for examples, locking, checkpoints and reader recovery.

### Durable host fallback

Use the [durable Linux host session](docs/durable-session.md) when the calling
tool cannot keep a `runner.py session` invocation alive across its operations
and an authorized host context has a systemd user manager. Bootstrap the host
service before launching the runtime, then send every runner operation through
`durable_session.py ... request`; do not mix direct runner calls with requests
for the same runtime. The durable helper creates standalone `.logs/standalone`
ownership and cannot attach to a `nanos-session-manager` runtime. If neither a
retained runner invocation nor the host systemd fallback is available, report
runtime verification as unavailable instead of launching a server that later
tool calls cannot inspect or stop.

### Windows clients from a Server session

A persistent Linux session fixes Server lifetime and namespace continuity. It
cannot restore Windows interoperability. Errors such as
`WSL ... UtilBindVsockAnyPort ... socket failed 1`, failed host process queries,
or a launcher falling back to a short-lived wrapper PID mean Windows host
access needs diagnosis. A wrapper exit alone does not establish that a real
Windows client crashed. Check the owned client through a context that can
inspect the Windows host before classifying the failure.

When Windows interoperability is unavailable inside the sandbox, use an
allowed host execution context to run
`python3 nanos-middleware/scripts/runner.py host start` from WSL once. When
running inside a restricted sandbox, use an escalated host execution context or direct host shell for this
bootstrap. The detached Windows Python bridge then handles Client launch,
Steam/process inspection, stop, native windows, health monitoring and timeout
watchers through authenticated files in `.logs/windows-host/`. Ordinary sandbox
commands select a healthy bridge automatically, including retained sessions.
This is the preferred recovery for `UtilBindVsockAnyPort ... socket failed 1`;
do not repeatedly attempt direct Windows launches in that sandbox. The bridge
survives Linux runner exits and sandbox disposal; bootstrap it again after
Windows/WSL restarts or explicit `host stop`. Use `host status` to check readiness.
If bootstrap also times out outside the sandbox, inspect `.logs/windows-host/host.log`.
A missing or stale heartbeat with a live `windows_host.py --serve` process can
indicate an old bridge holding the Windows mutex after heartbeat failure. Try
`host start --repair-stale` from an allowed host context. This stops only one
verified stale host for the exact workspace, script, interpreter and client
installation, using a pinned process identity. Healthy hosts, hosts younger than
15 seconds and ambiguous or unverifiable identities are preserved. New hosts
exit on sustained heartbeat publication failure so their mutex can be reused.
If automatic recovery refuses, try `host stop` using the retained endpoint, or inspect
the process command line, workspace, executable and creation identity from
Windows, then stop only that verified host process and retry `host start`.
Preserve client ownership records; stopping the bridge does not stop game clients.
It requires Windows Python and allows only the client executable selected at
bootstrap (`host start --exe PATH`); use `host stop` before changing it. Keep
Server commands and `signals wait --client-ready` in the retained Server
session. Read the client launch result before waiting for a
Client; after connection and after `package reload all`, require a fresh
Client-ready signal before sending Client Lua or tests. Files shared between
contexts do not imply shared process visibility.

Run the manual WSL live regression from a retained sandbox invocation after
bootstrap: `python3 -u nanos-middleware/scripts/tests/wsl_e2e.py --require-blocked-interop`.
It verifies the actual socket failure, readiness, native window inspection, two
ownership contexts, isolated stopping, and Windows timeout/monitor survival
after the Linux launchers exit. It aborts for active/inaccessible runtimes,
temporarily loads only `middleware`, restores `Config.toml`, and cleans up its
owned clients and server. Omit the flag when testing unrestricted WSL. This
suite complements the native Windows `live_e2e.py` suite.

Confirm `STEAM_NOT_RUNNING` before asking the user to start Steam. An
unavailable query or WSL socket error is not that confirmation. Preserve
inaccessible state and use the owning context for recovery; do not delete state
or force-stop a guessed PID. Protocol details and cleanup behavior are in
[README: Agent tool sessions](README.md#agent-tool-sessions).

For independent clients, select `--client-context <name>` before the runner
subcommand or set `NANOS_CLIENT_CONTEXT`; retain that context for status, stop,
signals and native window commands. Session workers and timeout watchers inherit
it. The default remains `standalone`. See [client ownership contexts](README.md#client-ownership-contexts).
Windows host inspection is required before launch. `CLIENT_HOST_UNAVAILABLE`
blocks launch; `CLIENT_PID_UNRESOLVED` after spawn means the real client may still
be running, and the recorded wrapper PID must never be stopped as a game PID.
Stops require a matching launch marker, executable and creation time. Legacy
PID-only records require manual host verification. Never infer ownership from a
process name or an empty tracking file.

For standalone sessions requiring issue #23's survival guarantee, use the opt-in
[durable Linux host session](docs/durable-session.md): bootstrap
`scripts/durable_session.py --workspace <root> start` through the host systemd
user manager, then use its `request -- <runner arguments>` from disposable
sandboxes. Ordinary retained sessions still cannot survive destruction of their
namespace. Preserve inaccessible state for diagnosis; never adopt a guessed PID.

**Do not use `durable_session.py` for parallel `nanos-session-manager` sessions
or point it at manager session roots.** It creates standalone ownership state
rather than accessing the manager's runtime. Run the shared manager daemon in a
persistent host context and control parallel sessions through its authenticated
MCP endpoint.

## Agent Behavior & Error Handling

### Middleware Not Working / Not Installed Properly
If `python3 nanos-middleware/scripts/runner.py` fails to run or exits with an error:
- **Diagnose**: Identify the root cause of the failure (e.g., missing Python interpreter, permission denied, or invalid path).
- **Report & Guide**: Display the error message to the user and suggest steps to resolve (e.g., checking Python installation or verifying paths).
- **Ask User**: Ask the user how they wish to proceed.

### Missing Client Executable (Voluntary / Optional)
If the Nanos World client fails to start because `NanosWorld.exe` is missing or not installed:
- **Acknowledge Voluntary Absence**: Recognize that missing the client may be voluntary or intentional (e.g., headless server development, server-only testing, or running the client manually on a separate instance/machine).
- **Do Not Halt as Fatal**: Do not treat a missing client as a fatal pipeline failure.
- **Ask User**: Inform the user that the client executable was not found, explain that client testing is optional, and ask the user how to proceed (e.g., provide a custom path via `--exe`, skip client execution, or run the client manually).

### Steam Not Running / Client Launch Blocked
`client start` checks for Steam before spawning any clients. Windows clients,
including those launched through WSL, require `steam.exe` on the Windows host;
native Linux custom clients check the exact `steam` process name. Missing Steam
returns `STEAM_NOT_RUNNING` and exit code 1, preventing the "Please launch Steam
first" modal and subsequent connection timeout. An unavailable or timed-out
process query prints `STEAM_CHECK_UNAVAILABLE` and permits launch. The native
monitor checks tracked client window titles and child text for a Steam-required
dialog and reports `STEAM_NOT_RUNNING` through readiness failure diagnostics.

- Ask the user to start Steam when its absence is confirmed by the process
  check or the client's Steam-required dialog. An unavailable check alone does
  not establish absence.
- If useful work can continue without the client, tell the user and continue it.
- If the remaining work requires the client, stop and wait for the user to start Steam.
- Do not launch Steam automatically or wait for client readiness after a failed launch.
- Use `client start --skip-steam-check` only for mock/custom environments or a manually verified prerequisite when process inspection is unavailable. The bypass does not remove the game's Steam requirement.
- If the sandbox cannot access Windows process/window APIs, report that host
  control is unavailable; closing/opening Steam will not repair that visibility.
- For per-invocation PID namespaces, follow [Agent Sandbox Sessions](#agent-sandbox-sessions); keep the Server session and Windows host-access diagnosis separate.

### Steam Auth-Ticket Exhaustion (Client Started, Never Connected)
A client can start, stay alive and never connect because Steam refused a Web API
auth ticket. Its log then contains `FATAL Failed to get Steam Auth Ticket for Web
API! Too many Steam auth tickets may be pending.` `client start` and the client
readiness wait classify this as `CLIENT_STEAM_AUTH_EXHAUSTED`
(`client_steam_auth_exhausted`), stop the failed launch, and record the evidence in
the context state directory (`client_launch_failure.json`). This is a launch
failure, not an ordinary readiness timeout.

- Report the code, the matched FATAL line and the bounded excerpt. The excerpt is
  attributed to this launch's `-nanos-session-<run_id>` section, so stale or peer
  client log lines are not presented as this launch's failure.
- While the classified block is active, `client start` refuses before spawning;
  do not retry in a loop or treat repeated attempts as progress.
- Recovery: ask the user to restart Steam on the Windows host and wait for it to
  finish signing in. While tickets are pending, reuse an already connected client
  (`client status`, `client eval --player <id>`) instead of launching more.
- After recovery, clear the block so the next launch probes again:
  ```bash
  python3 nanos-middleware/scripts/runner.py client launch-status
  python3 nanos-middleware/scripts/runner.py client reset-launch-failure --reason "restarted Steam"
  python3 nanos-middleware/scripts/runner.py client start --count 1
  ```
- `client launch-status` prints the recorded evidence and exits nonzero while a
  block is active. Lower launch rates are operational guidance, not an engine limit.
- An unavailable client log is reported as unavailable; it is never treated as
  proof of exhaustion. Excerpts redact credentials and tokens.

### Server Not Working / Failures
If the Nanos World Server fails to start, crashes, exits prematurely, or fails command execution via the IPC daemon:
- **Collect Error Logs**: Retrieve process output, warnings, and server logs via `python3 nanos-middleware/scripts/runner.py logs --target server`.
- **Show Error Messages & Warnings**: Display all captured error messages, warnings, and log excerpts clearly to the user.
- **Ask User**: Ask the user how they want to proceed (e.g., troubleshoot configuration issues, restart the server, inspect full log files, or proceed without server execution).

### Client Instability, Hangs, and Crash Modes
Clients on Windows can encounter specific crash and freeze conditions that AI agents and middleware must recognize:

1. **Unreal Fatal Error Modal Hang (Full Client)**:
   - When a full client encounters an unhandled exception, assertion failure, or GPU crash, Unreal Engine typically does **not** exit immediately. Instead, it displays a modal message box (`Fatal error!` or `The UE5-... Game has crashed and will close`) and suspends its main thread.
   - **Symptom**: The client PID remains listed as "running" in Windows Task Manager and `.logs/clients.json`, but the game is completely frozen, no network packets are sent, and `signals wait --client-ready` hangs until timeout. The process only terminates when a user manually clicks "OK" on the error dialog.
   - **Remediation**: Middleware window enumeration (`windows_capture_host.py`) can scan top-level windows for modal dialogs (`#32770` or title matching `Fatal error`) or child processes like `CrashReportClient.exe` to fail fast and notify the agent immediately.

2. **Windows Console QuickEdit Mode Hang (Light Client / `-log`)**:
   - When running a client with a console window (default for lightweight clients or `-log`), clicking or selecting text inside the Windows command prompt window activates **QuickEdit / Mark Mode**.
   - **Symptom**: Windows conhost.exe suspends all console I/O on the calling thread. In Unreal Engine, this freezes the main or logging thread indefinitely until a key (e.g. Enter or Escape) is pressed inside the console window.
   - **Remediation**: The native health monitor disables QuickEdit with `SetConsoleMode` on each client console, without changing registry defaults. If protection is unavailable, launch output warns against selection. `CLIENT_HUNG` includes the Enter/Escape/restart recovery hint.

3. **Light Client (`-nullrhi`) Render Pipeline Crashes**:
   - Lightweight debugging clients run with `-nullrhi`, disabling the GPU rendering backend to conserve system resources.
   - **Symptom**: Any engine or package feature that assumes an active RHI without null checks (e.g. tyre marks, certain decal projections, post-processing traces, or GPU particle emitters) causes an immediate null-pointer dereference (`0xC0000005` Access Violation) and crashes the client.
   - **Remediation**: Restrict light clients to non-rendering test suites (headless logic, networking, RPCs, WebUI DOM). Use `--full` whenever testing visual or vehicle/tyre-mark subsystems.

4. **Crash Detection & Fast-Fail Strategy**:
   - Client connected/ready waits check native monitor snapshots and server-measured heartbeat age before accepting readiness. The Windows monitor polls process trees/windows every 0.5s and retains process handles to capture crash exit codes. Missing client ticks for more than eight seconds produce `CLIENT_HUNG`; exits and modals produce `CLIENT_EXITED`/`CLIENT_CRASHED`. Each failure aborts the wait with structured diagnostics and recent server log context.
   - Native monitoring requires Windows Python; without it, liveness fallback reports death with an unavailable exit code. Heartbeats require an updated companion `middleware` package. A successful readiness wait returns immediately; it does not supervise later gameplay. Server-only and disconnect waits tolerate client exits.

## Middleware Commands

### Server Management & Command Execution
```bash
# Start server (loads configuration & packages from Config.toml, passes optional port/custom_settings/extra CLI flags)
python3 nanos-middleware/scripts/runner.py server start [--timeout 1200] [--offline] [--port 7020] [--custom-settings "dev_mode=true"] [--extra-args "--enable_unsafe_libs"]

# Check server status
python3 nanos-middleware/scripts/runner.py server status

# Execute server console commands
python3 nanos-middleware/scripts/runner.py server exec "<command>"
# Shortcut:
python3 nanos-middleware/scripts/runner.py exec "<command>"
```

### Multiline Lua & Script Execution
A multiline request beginning with `lua_run`, `client_lua_run [id]`, or `package run <package>` is treated as one complete Lua script. Its source is encoded into a single console line and loaded in text mode with the execution environment. Use separate requests for a Lua script and subsequent console commands. Ordinary console files remain one command per line; `.lua` files contain raw Lua, while other file types contain console commands unless `--lua` is supplied.

```bash
# Multiline Lua: .lua files select lua_run automatically; '-' reads stdin.
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua
python3 nanos-middleware/scripts/runner.py exec --lua - < /tmp/probe.lua
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua client_lua_run 1
python3 nanos-middleware/scripts/runner.py exec --file /tmp/probe.lua package run my-package
```

> [!IMPORTANT]
> **Diagnostic size bounds and probe staging**:
> - Evaluated diagnostic arguments are strictly limited to **8192 UTF-8 bytes** total.
> - Encoded diagnostic transport requests are strictly limited to **9000 bytes (18,000 hex characters)**.
> - Exceeding these bounds raises `InputValidationError` locally *before* dispatch to the console. This is a local input rejection, NOT an engine runtime failure. The message names the received byte length, the limit, the cut position and a bounded redacted excerpt.
> - These limits are deliberate transport bounds; never attempt to expand them for large inline source.
> - **Never read `unfinished string near <eof>` as proof of bad Lua.** It means the source the engine parsed ended mid-construct: check `report["input_diagnostic"]` (`LUA_INPUT_TRUNCATED`, `received_bytes`/`submitted_bytes`, `limit`, `location`, `excerpt`) or the CLI's `[input diagnostic] ...` line before rewriting the probe.
> - To run probes or test scripts larger than 8192 bytes, stage the script inside the package directory (e.g. `Packages/<pkg>/Server/Probe.lua`) and run a short diagnostic loader:
>   ```bash
>   python3 nanos-middleware/scripts/runner.py eval --package <pkg> 'return Package.Require("Server/Probe.lua")'
>   ```
>   or via API:
>   ```python
>   runtime.execute_report('lua_run return Package.Require("Server/Probe.lua")', package="<pkg>")
>   ```
>   For **client** probes larger than 8192 bytes, stage the `.lua` file under `Packages/<pkg>/Client/` or `Packages/<pkg>/Shared/` (reload the package after adding or editing it so clients receive the file) and run it with `--staged` (or `staged_probe=` in Python):
>   ```bash
>   python3 nanos-middleware/scripts/runner.py client eval --player 1 --staged Packages/<pkg>/Client/Probe.lua --json
>   ```
>   The reply keeps the same request correlation, output bounds, and explicit `truncated` / `incomplete` reporting, and attaches `staged_source` with the canonical path and SHA-256 digest of the server-staged file.
>   This preserves authentication, package scoping, and the bounded transport contract.
> - **Scope matters.** A plain `lua_run` evaluates in the middleware's own environment and cannot see another package's exported globals (`_G["_<pkg>_ENV"]` is nil there) — that is scope, not a missing package. Use `--package <pkg>` for package-scoped evaluation.
> - **`Package.LoadFile(path)` returns a compiled chunk, never the file's value.** Call it (`Package.LoadFile(path)()`) to run the body; a file ending in `return function() ... end` needs a second call. `Package.Require(path)` runs the file and returns its values (cached). A probe whose value is a callable is reported as `incomplete: true` with `probe.executed == false` (`PROBE_RETURNED_CALLABLE`) — never treat that reply as a passing probe.
> - **The `File` class is an instance API.** There is no static `File.Read`/`File.Write`; use `File(path, truncate)` plus `:Read()`, `:Write()`, `:Flush()`, `:Close()` and check `:IsGood()`. Only `.txt .dat .json .toml .xml .csv .log .png .jpg .jpeg .webp .webm .mp3 .wav .ogg .mp4` can be opened (reads and writes alike), so `.lua` and `.md` cannot be read from Lua. Server paths are relative to the server folder (`Config.toml` is refused); client writes go only inside `Packages/.transient/`.

### Running Tests & Commands
```bash
# Execute a command, then block until a server log line matches a pattern
# (e.g. wait for a collider session to finish instead of sleep + logs polling):
python3 nanos-middleware/scripts/runner.py exec "collider ptest <package> --session-id <session-id>" --wait-for "PTEST_SESSION_FINISH id=<session-id>" --require-outcome complete --timeout 120

# Key Console Commands for Agents:
# - "package reload all" : Instantly reloads all Lua packages across server and client without restarting the server.
# - "collider ptest <package_name>" : Starts the collider test session for a package (tests are NOT auto-run on startup).
# - "lua_run <code>"       : Evaluates server Lua code dynamically.
# - "client_lua_run [id] <code>" : Evaluates client Lua code via Nanos remote events (results echo back to the server console). Player-ID targeting uses a verified `pairs()`-based lookup (`Middleware.Diagnostics.FindPlayerById`); a missing ID prints the connected ID/name list. Player IDs simply increase with each join and are **never reused** — a player who leaves leaves a hole (verified live: after stop+reconnect, the reconnected client got a new, higher ID).
# - "dump_special <expr>"  : Safe recursive dump of tables, metatables, and Nanos builtin classes (e.g. Character).
# - "list_players" / "list_entities" / "server_stats" : Diagnostic runtime info.

# Stop server
python3 nanos-middleware/scripts/runner.py server stop
```

> [!NOTE]
> **`--wait-for` only matches lines logged *after* the command is issued, and it is a literal substring match.** Source echo lines (`CONSOLE:`, diagnostic `Executing:`, `[client_lua_run] Executing local client code:`, `[echo]`, their relayed `[clogs-bridge]` client form and the unstamped continuation lines of a multiline chunk) are excluded, and completion JSON (`COMMAND_END <id> {...}`) never satisfies an ordinary marker wait. The wait is anchored to the server log's size at command-issue time, so a pattern that already exists in the log (e.g. a previous run's `Summary:` line) can never end the wait early and make you misjudge whether the command actually completed. Matching is case-insensitive but **not** a regular expression and not order-aware: wait for `COLLIDER_FOCUSED_RESULT` with `outcome=complete`/`"outcome":"complete"` rather than for a JSON fragment whose key order you assume. When a wait times out, the error names the pattern, states the literal semantics and lists the closest command-era lines — compare those before extending the timeout.

> [!WARNING]
> **Never use `--wait-for "Finished in"`.** Collider does not emit that string. For `collider ptest`, use a fresh `--session-id` and wait for `PTEST_SESSION_FINISH id=<id>`; generic `Summary:` or `Testing Session Finished` markers can match nested fixture output before the root suite ends. A manual `collider clientfile` has no ptest lifecycle marker, so wait for its server-side `Summary:` line, written after client reports are aggregated. Do not wait for `Client test run finished`, which is a client log and can precede aggregation.

### Running a Single Test File (fast iteration)

For quick iteration you do **not** need a full `collider ptest` run. Run one test file directly:

**Server-side** (a package's `Server/Tests/` or `Shared/Tests/` file):
```bash
python3 nanos-middleware/scripts/runner.py exec "collider testfile Packages/<pkg>/Server/Tests/MyTest.lua" --wait-for "Testing Session Finished" --timeout 60
```
The path must be package-qualified with `Packages/<pkg>/...` — collider's path parser expects `Packages/` to resolve the owning package reliably. Bare paths like `Server/Tests/MyTest.lua` resolve to collider's own folder.
For a changed, loaded external package, add `--reload` before or after the path; Collider reloads that owner and waits for readiness before running. Reloading Collider itself is rejected, so run `package reload all` and rerun the command without `--reload`.

**Client-side** (a package's `Client/Tests/` or `Shared/Tests/` file):
```bash
# Ensure at least one connected client is ready:
python3 nanos-middleware/scripts/runner.py signals wait --client-ready --count 1 --timeout 90

# Reload a loaded external owner and wait for the aggregated server summary:
python3 nanos-middleware/scripts/runner.py exec "collider clientfile --reload Packages/<pkg>/Client/Tests/MyClientTest.lua" --wait-for "Summary:" --timeout 120

# Option B: Direct client evaluation via client_lua_run (requires middleware):
python3 nanos-middleware/scripts/runner.py exec "client_lua_run Collider.RunTestFile('Packages/<pkg>/Client/Tests/MyClientTest.lua')"
```
`clientfile --reload` refreshes the external owning package and waits for server/client readiness before dispatch. For Collider's own files, `--reload` is rejected: run `package reload all`, wait for client readiness, then rerun `collider clientfile` without the flag. The client echoes back a pass/fail boolean; per-file counts are logged to the client console (visible server-side via `clogs-bridge`, or `logs --target client` after a graceful `client stop`).

> [!WARNING]
> **Keep connected clients' package files current.** For an edited test in a loaded external package, use `collider clientfile --reload <path>`; Collider reloads the owner and waits for readiness before dispatch. After deleting or renaming package files, run `package reload all` so connected clients receive the updated file list. `client cache-clear --package <pkg>` is the fallback when a reload did not reach an offline client; it downloads the package on the next join.

> [!NOTE]
> **Stable workspace**: All CLI commands resolve the server root from the caller's ancestors or the middleware repository's parent. Select another installation with global `--workspace /path/to/server` before the subcommand. Config.toml, packages, state, logs, and signals use that root. Status preserves invisible instance state and reports occupied ports; process recovery requires the owning host/PID namespace. See [workspace and recovery](README.md#workspace-instance-visibility-and-recovery).

### Runtime Signals (Server Ready & Client Connected)
Signals are deterministic runtime milestones detected by the middleware from the current-session server log. **Always use `signals wait` instead of arbitrary sleeps** after starting the server or spawning clients.

```bash
# Report the current signal state (also writes .logs/signals.json)
python3 nanos-middleware/scripts/runner.py signals status

# Wait until the server has fully booted (Server started + Steam connected, or started in offline mode)
python3 nanos-middleware/scripts/runner.py signals wait --server-ready --timeout 120

# Wait until at least N clients have connected to the server
python3 nanos-middleware/scripts/runner.py signals wait --client-connected --count 1 --timeout 90

# Wait until at least N clients are ready (packages loaded + local player available)
python3 nanos-middleware/scripts/runner.py signals wait --client-ready --count 1 --timeout 90

# Wait until all connected clients have left the server
python3 nanos-middleware/scripts/runner.py signals wait --client-disconnected --timeout 30

# Stop owned clients and wait for their server-scoped disconnect events
python3 nanos-middleware/scripts/runner.py client stop --wait-disconnected --wait-timeout 30
```

Signal reference:

| Signal | Meaning | Satisfied when |
|---|---|---|
| `server_started` | Server process booted | Log shows `SUCCESS  Server started!` |
| `steam_connected` | Steam connectivity established | Log shows `successfully connected to Steam` |
| `server_ready` | Server fully started & ready for clients/commands | `server_started` AND (`steam_connected` OR offline mode) |
| `client_connected` | Client(s) joined the server | Log shows `Player '...' has connected!` (`--count N` requires N currently-connected clients) |
| `client_ready` | Client(s) ready to run client code | Log shows `[middleware] Player ready: ...` (`--count N` requires N currently-ready clients) |
| `client_disconnected` | All clients left the server | Log shows `Player '...' has disconnected` and no players remain connected |

`client stop --wait-disconnected` is for stopping selected owned client process(es): it captures the current owned server run's log checkpoint, stops the processes, and waits for one new disconnect event per stopped client. It scopes waits by the recorded server run and counts events rather than matching SteamID/Nanos UID, so duplicate offline identities can be counted separately. An unrelated disconnect on that same server after the checkpoint also contributes to the count. The option refuses before stopping when the client record is remote, stale, or not associated with the current owned server run. A timeout means the processes were stopped but the expected server log events were not observed.

Exit codes: `0` = all requested signals satisfied, `1` = timeout or no server process running, `2` = usage error. Standalone signal state is written to `.logs/signals.json`; runtime ownership/log state lives in `.logs/standalone/`. The signal snapshot is updated on every `status`/`wait` check (and after `server stop`/`client stop`).

#### Signal-Based Waiting Workflow (Replaces Random Waits)
```bash
# 1. Start the server and wait until it is fully ready (no fixed sleep!)
python3 nanos-middleware/scripts/runner.py server start
python3 nanos-middleware/scripts/runner.py signals wait --server-ready --timeout 120

# 2. Spawn client(s) and wait until they are actually connected (no fixed sleep!)
python3 nanos-middleware/scripts/runner.py client start --count 1
python3 nanos-middleware/scripts/runner.py signals wait --client-connected --count 1 --timeout 90

# 3. Wait until the client is READY before dispatching client-side work.
#    client_connected fires before the client has downloaded/loaded its packages;
#    dispatching client_lua_run / client tests right after it can lose events.
python3 nanos-middleware/scripts/runner.py signals wait --client-ready --count 1 --timeout 90

# 4. Now it is safe to execute commands and run tests
python3 nanos-middleware/scripts/runner.py server exec "list_players"
python3 nanos-middleware/scripts/runner.py server exec "collider ptest <package_name>"  # start collider tests explicitly

# 5. When done, stop clients, then stop the server
python3 nanos-middleware/scripts/runner.py client stop
python3 nanos-middleware/scripts/runner.py server stop
```
If `signals wait` exits `1`, it prints the timeout reason and the current signal state (`runner.py signals status`) so you can diagnose whether the server crashed, is still booting, or clients failed to connect.

### Client Management
```bash
# Start lightweight debugging client(s) with optional extra Unreal Engine arguments
python3 nanos-middleware/scripts/runner.py client start [--timeout 1200] [--light | --full] [--count N] [--connect HOST:PORT] [--extra-args "-windowed -ResX=1280 -ResY=720"]

# Check client status
python3 nanos-middleware/scripts/runner.py client status

# Stop client(s)
python3 nanos-middleware/scripts/runner.py client stop [--pid PID]

# Clear a package's client-side cache (deletions/renames sync to connected
# clients via `package reload all`, but a client that was offline at reload
# time keeps its stale copy — wipe the cache to force a clean re-download on
# the next join):
python3 nanos-middleware/scripts/runner.py client cache-clear --package <package_name>
python3 nanos-middleware/scripts/runner.py client cache-clear --all

# Report a terminal launch failure (Steam auth-ticket exhaustion) with its
# attributed log excerpt; exits nonzero while a block is active:
python3 nanos-middleware/scripts/runner.py client launch-status

# Clear the recorded launch failure after operator recovery (for example after
# restarting Steam) so the next launch probes again:
python3 nanos-middleware/scripts/runner.py client reset-launch-failure --reason "restarted Steam"
```

> [!NOTE]
> **Client timeout ownership**: Client records include `spawn_time` and `timeout`. Exact-identity timeout watchers stop only their selected client. Check client status and these records when readiness fails; a missing client must not be mistaken for successful validation.

### WebUI Inspection and Native Window Capture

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
- **Screenshots require a `--full` client.** A light client runs with `-nullrhi`, so it never creates a game render window; `windows screenshot` refuses a tracked light client by PID (telling you to restart with `client start --full`) instead of returning an empty window list.
- Window capture is available for Windows clients, natively or through WSL. It uses Windows Python 3 and the standard library; set `NAT_WINDOWS_PYTHON` to the Windows interpreter path if discovery fails. Capture resolves child processes from the tracked client PID and validates the selected window belongs to that client.
- A screenshot needs an unambiguous window: select an HWND from `windows list` or a unique `--kind game|devtools` match. Inspect the PNG to verify visible content.
- The default capture composites two passes: `PrintWindow(PW_RENDERFULLCONTENT)` supplies the GPU-composited client area (plain `PrintWindow` returns it blank/white for the game), and plain `PrintWindow` supplies the title bar and borders (which the full-content call leaves blank — `--no-frame` returns flat window brush there, not real chrome). The result is the whole window, `window size = client size + frame`. Verified live on a full client (UE 5.7.4): the game window class is `NanosWorld-Win64-Shipping` in game and `UnrealWindow` on the splash screen, so both are accepted. A bare `client start --full` opens a borderless fullscreen window with no chrome, where the composite is a no-op; pass `-windowed` via `--extra-args` when the frame matters.
- Native DevTools opening and screenshots do not imply remote CDP support. No remote CDP endpoint has been verified for the tested client flags.

### Reading & Cleaning Game Logs
```bash
# Read server log
python3 nanos-middleware/scripts/runner.py logs --target server [--lines 50] [--grep PATTERN] [--since "YYYY-MM-DD HH:MM:SS"]

# List log files
python3 nanos-middleware/scripts/runner.py logs --list

# Clean up stale watcher logs and rotated log backups
python3 nanos-middleware/scripts/runner.py logs --clean
```

> [!WARNING]
> **Treat `logs --target client` as a last resort, single-client only.** Client logs are buffered in Unreal Engine memory, are frequently 0 bytes or incomplete while a client runs, and reading them does **not** work for multiple concurrent clients. A graceful `client stop` forces a flush, so a **single** client's log is usually complete and readable after `client stop` (force-kill still loses buffered output). For client diagnostics, prefer server-side log capture via `clogs-bridge` (in development) or `client_lua_run` round-trips, whose results are echoed back to the server console.

#### Attributed Client Output (preferred path)

Client-originated text reaches the middleware in three distinct ways; do not
conflate them:

| Source | Attribution | Command |
| --- | --- | --- |
| Collected evaluation returns from `client_lua_run` | Exact player ID from the correlated report | `client eval --player <id> ...`, then `client output --player <id>` |
| Bridge-forwarded client output echoed into the server console (`ClientLuaResult ...`, `Client runtime error from <name> (ID: n):`) | Exact echoed player ID; raw client `Console.Log` is **not** forwarded by the middleware bridge | `client output --channel` |
| Native Unreal client log files on the host | None (machine-global); single-client, last resort | `logs --target client` |

Each `client_lua_run` reply carries `client_output` with `entries`, `truncation`,
`attribution`, `not_captured`, `artifact`, `cursor`, `output` and `has_more`, and
every report entry gains `truncated`, `truncation_evidence` and `remainder`.
`truncated: true` means the retained text is provably incomplete; `null` means it
cannot be proven complete (the entry reached the bridge bound, or the composite
reply reported truncation without naming an entry); `false` means the entry is
below the bound. Treat `null` as "unknown", never as "captured everything", and
never present a retained page as a complete value.

Paging mirrors server logs: start with `client output --player <id>` (or
`client output --channel`), then follow the `--cursor` printed on stderr until it
is absent. A cursor that does not belong to the requested client or session is
refused instead of substituted. Clients whose bridge is disabled are reported as
`bridge_forwarded: not_observed`; that is not proof the client produced no
output.

Return-and-print recipe for a loaded file chunk (inline source is capped at 8192
UTF-8 bytes, so stage larger probes in a package file):

```lua
-- Packages/<pkg>/Client/Probe.lua
local probe = {}
function probe.Run()
    -- Return a bounded value: client `print` is not a supported transport.
    return string.format("total=%d", 42)
end
return probe
```

```bash
python3 nanos-middleware/scripts/runner.py exec "package reload all"
python3 nanos-middleware/scripts/runner.py signals wait --client-ready --count 1 --timeout 90
python3 nanos-middleware/scripts/runner.py client eval --player 7 'return Package.Require("Client/Probe.lua").Run()'
python3 nanos-middleware/scripts/runner.py client output --player 7 --json
```

If a measurement exceeds the bridge bound, write it to a file from Lua and return
the path plus a short summary; read the full text from that file.

The same recipe, corrected for the chunk/returned-function contract:

```lua
-- Packages/<pkg>/Server/Probe.lua — the body runs on the first call.
local probe = {}
function probe.Run()
    return string.format("total=%d", 42)
end
return probe
```

```bash
# File body runs once and Require returns the file's value (cached).
python3 nanos-middleware/scripts/runner.py eval --package <pkg> 'return Package.Require("Server/Probe.lua").Run()'

# LoadFile returns the compiled chunk: the first call runs the body and returns
# the file's value, so a file returning a function needs a second call.
python3 nanos-middleware/scripts/runner.py eval --package <pkg> 'return Package.LoadFile("Server/Probe.lua")()'
python3 nanos-middleware/scripts/runner.py eval --package <pkg> 'return Package.LoadFile("Server/Probe.lua")()(arg)'
```

A reply whose value is `function: 0x...` means the probe body never ran. The
middleware flags it as `incomplete: true` with `probe.executed == false` and
`probe.code == "PROBE_RETURNED_CALLABLE"`; do not cite such a reply as evidence
that the probe passed. See [probe scope, staging and the File API](README.md#return-and-print-recipe-for-loaded-file-chunks).

#### Server Log Sources (logs vs signals divergence)
`runner.py logs --target server` and standalone signals both inspect the owned run log in `.logs/standalone/`. The session-aware API uses its explicit state directory and never selects an archived or unrelated log. Use the cursor returned by command execution to require fresh post-reload readiness.

#### `--lines` / `--since` semantics
- `--lines N` tails the last `N` lines (`--lines 0` returns the whole file). When combined with `--grep`/`--since`, filtering is applied **before** the tail.
- `--since "<time>"` keeps only lines at or after a timestamp. Accepts a full `YYYY-MM-DD HH:MM:SS` timestamp or a same-day `HH:MM:SS` time; continuation lines (stack traces, multiline output) without a timestamp are always kept.

#### Client-Ready Signal (`--client-ready`)
`client_connected` fires as soon as a player's connection is established, **before** the client has downloaded and loaded its packages. Dispatching remote events or client tests immediately after `client_connected` can lose events (the client-side handler is not yet subscribed).

`--client-ready` solves this: the client's **mandatory `middleware`** package sends a "ready" handshake to the server once its scripts are loaded and the local player is available — on a first join this is deferred until `SpawnLocalPlayer` fires, and on `package reload all` it is re-sent when the reload completes. The server logs `[middleware] Player ready: ...`, which the middleware detects. Always wait for `--client-ready` before dispatching WebUI requests, `client_lua_run`, or client tests, and after reload use `exec "package reload all" --wait-for "[middleware] Player ready:"` or the API's returned cursor so an earlier ready line cannot satisfy the wait.

> **Note:** `--client-ready` depends on the `middleware` package being loaded. It reports a per-player **ready state** (idempotent per player), not a raw count of ready events.

File-based completion is available with `exec --wait-for-file PATH [--wait-for-file-max-age SECONDS] --timeout SECONDS`. Existing files require an mtime advance after command issue. `--wait-for` remains a case-insensitive literal substring, not regex alternation; waits are mutually exclusive. Timeouts print recent command-era output plus the pattern, the literal-match semantics and the closest command-era lines. See [completion files](README.md#completion-files-and-timeout-diagnostics).


### Expected fixture errors and structured completion

For suites containing intentional invalid Lua fixtures, pass `--no-fail-fast` to
`exec` or `server exec`. Server exits, memory failures and timeouts still fail.

**Supported command and wait marker pairings:**
- **Structured test sessions (`collider ptest`)**:
  Emits `PTEST_SESSION_FINISH id=<session-id> selector=<pkg> outcome=<status>`.
  Wait for `PTEST_SESSION_FINISH id=<session-id>` with `--require-outcome complete`.
  Failed, timed_out, missing, or unknown outcomes fail with a nonzero exit code and retain
  the marker and output.
- **Focused single-test runs (`collider testfile`, `collider testdir`, `collider clientfile`)**:
  Finish with ordinary summary lines (e.g. `Summary:` or `Testing Session Finished`) without
  an `outcome=` token. Callers must wait for the normal summary marker **without**
  `--require-outcome`. Passing `--require-outcome` to an unstructured summary marker fails
  with an explanation that the matched marker has no outcome field. Generic pattern waits
  only require a substring match when `--require-outcome` is omitted.
- **Collider JSON result markers (`COLLIDER_FOCUSED_RESULT {...}`)**:
  Emit a JSON payload whose key order is alphabetical and is **not** a contract. Wait for
  `COLLIDER_FOCUSED_RESULT` with `--require-outcome complete`: the outcome is read from the
  JSON `"outcome"` field, so a reordered payload still validates. Never wait for a JSON
  fragment such as `{"version":1,"session_id":` — that assumes an order and stalls until
  the timeout.
