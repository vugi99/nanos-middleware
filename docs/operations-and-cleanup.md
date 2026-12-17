# Operational Guidelines, Sessions, and Cleanup

For repository development, stack, linting, and test rules, read [AGENTS.md](../AGENTS.md).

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
| The tool or sandbox cannot retain that invocation between calls | Use the opt-in [durable host session](durable-session.md) through the host systemd user manager, then send all runtime operations through its request interface. This is standalone-only. |
| Parallel development or concurrent managed runtimes | Use `nanos-session-manager` and its authenticated MCP endpoint. Never use `durable_session.py` for manager sessions. |

For the retained-session setup, file transport, and fallback decision, see
[Agent Sandbox Sessions](../NAT-AGENTS.md#agent-sandbox-sessions). A durable host
session is not needed when the tool can keep the runner invocation alive.

Retained stdin and JSONL file sessions emit `{"event":"accepted","id":...}`
after validating each request, before launching its worker. This acknowledges
acceptance only; command completion and side effects remain unconfirmed until
the matching `{"event":"result","id":...,"exit_code":...,"output":...}`.
Requests run sequentially. Consumers waiting for completion must filter for
`event: "result"`; malformed or refused requests return a result without an
acknowledgement. Valid `session-close` requests also receive both events.

For in-depth operational architecture, client ownership contexts, persistent agent sandbox loops (stdin/JSONL file transports), crash/hang detection, and server recovery rules, consult:
- **[NAT-AGENTS.md](../NAT-AGENTS.md)** — Comprehensive runtime rules, sandbox transport protocols, and error-handling reference.
- **[docs/security.md](security.md)** — IPC authentication and Windows host bridge security architecture.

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
[docs/steam-control.md](steam-control.md).

`Runtime.client_launch_failure(reprobe=True)` and
`Runtime.reset_client_launch_failure(reason=...)` provide the same report and
reset to managers; `Runtime.start_clients(..., launch_failure_probe=0)` skips the
bounded post-spawn log probe (default 3 seconds; it only waits once a log section
is attributed to the launch). A failed launch raises `ClientLaunchError` carrying
`evidence`; other launch failures keep their original error and gain an
attribution note. Launch-rate advice is operational guidance, not an engine limit.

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
See [the full client launch investigation](validation/full-client-launch-20261014.md).

`InputValidationError` (a public `ValueError` subclass) identifies command input
refused locally before console dispatch by `Runtime.execute_report` or
`diagnostic_request`. Failures parsing completion reports after dispatch remain
ordinary `ValueError`s, while failures reported by the game runtime yield
`status="failed"` reports with structured `report.code` values (such as
`LUA_COMPILE_ERROR`, `LUA_RUNTIME_ERROR`, or `PACKAGE_NOT_LOADED`).
