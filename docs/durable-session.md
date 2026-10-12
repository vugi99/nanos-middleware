# Durable Linux control sessions

A detached engine survives an ordinary controller exit, but `setsid()` cannot
save it when a supervisor destroys the controller's PID namespace. Use the
opt-in host session only when the tool cannot keep a `runner.py ... session`
invocation alive across operations. A retained runner session is the normal
choice when the calling tool supports it; the durable helper is the fallback
for disposable Linux/WSL sandboxes with an available host systemd user manager.
It launches the existing JSONL session transport through that manager; the
session, workers and server run outside the caller's sandbox namespace. See
[Agent Sandbox Sessions](../NAT-AGENTS.md#agent-sandbox-sessions) for the route
selection and retained-runner workflow.

## Scope: standalone sessions only

**Do not use `durable_session.py` for parallel sessions managed by
`nanos-session-manager`.** It dispatches standalone runner commands and uses
`.logs/standalone`; manager sessions use their own `.runtime` ownership state.
Pointing this helper at a manager session root creates a separate ownership
context and does not reconnect to the manager-owned runtime.

For parallel sessions, run the shared session-manager daemon in a persistent
host context and use its authenticated MCP endpoint for every session operation.

## Bootstrap and control

Run bootstrap from an authorized host context with access to a running systemd
user manager. The workspace, middleware checkout and Python executable must be
visible to that manager at the same absolute paths. A minimal container without
a host manager cannot provide this guarantee; bootstrap fails without launching
a replacement broker in the sandbox.

```bash
python3 nanos-middleware/scripts/durable_session.py --workspace /absolute/server start
```

The reply identifies the workspace, unit and private transport directory. Later
sandbox invocations only need the shared workspace files:

```bash
python3 nanos-middleware/scripts/durable_session.py --workspace /absolute/server status
python3 nanos-middleware/scripts/durable_session.py --workspace /absolute/server request -- server start --offline --timeout 600
python3 nanos-middleware/scripts/durable_session.py --workspace /absolute/server request -- status
python3 nanos-middleware/scripts/durable_session.py --workspace /absolute/server request --expect-server-port 7777 -- exec players
python3 nanos-middleware/scripts/durable_session.py --workspace /absolute/server request -- signals wait --server-ready --timeout 30
python3 nanos-middleware/scripts/durable_session.py --workspace /absolute/server request -- server stop
python3 nanos-middleware/scripts/durable_session.py --workspace /absolute/server request -- session-close
```

`status` on the helper describes the broker (`RUNNING(detached)`), while the
forwarded `status` describes the owned engine and clients. Broker health contains
its host PID and PID namespace; callers do not treat that PID as a local engine
PID. Use **request** for all operations on this runtime, including stop, logs and
signals. Direct runner calls from an unrelated sandbox cannot safely adopt an
invisible host process. `--expect-server-port` checks the owned live server's
recorded launch port before dispatch and refuses mismatches; it never searches
for another process on that port. It also works with an explicit
`--client-context` in forwarded runner arguments.

For Lua source, use `request --stdin-file script.lua -- exec --lua -`.
The request deadline defaults to 190 seconds and the worker watchdog to 180.
For longer tests, set both helper options before `--`, for example
`request --timeout 630 --worker-timeout 620 -- exec ... --timeout 600`.

## Ownership, interruption and recovery

- The service name and transport directory are derived from the absolute
  workspace and middleware checkout paths. Different workspaces have independent
  services. Repeated bootstrap reuses a healthy broker.
- The transport directory must be owned by the current user with mode `0700`.
  This is a local, same-user control channel, not a network service. Do not share
  it with untrusted users or execute untrusted request writers' commands.
- Workers retain the runtime's exact identity, context and authenticated console
  checks. An inaccessible or changed process identity refuses execution; no PID
  supplied by the sandbox becomes proof of ownership. Stops use the existing
  verified owned-tree logic and preserve other runtimes.
- Controllers serialize requests using a file lock. Each request has a unique ID.
  The existing cursor checkpoint prevents replay after broker interruption.
  Controller timeout means delivery/completion is **unknown**: inspect the
  matching ID in `responses.jsonl` before retrying a command with side effects.
- Killing a controller, including its entire sandbox namespace, leaves the host
  service and server alive. A later controller reconnects to the same broker.
  After broker failure, bootstrap the same service from the host context; its
  workers reuse persisted runtime ownership in the host namespace. Restarting a
  retained unit first verifies its transient-service flag, launch command,
  workspace and process-only kill mode; mismatches refuse recovery. Preserve
  inaccessible state rather than deleting it or guessing a PID.
- `session-close` stops the broker without implicitly stopping game processes.
  Stop the owned server and clients first. `KillMode=process` prevents a service
  stop from broadly killing every descendant as a substitute for ownership checks.
- This does not survive host shutdown, destruction of the host user manager, or
  explicit server timeout/memory enforcement. The user manager must outlive the
  disposable controller; user logout behavior depends on the host configuration.

This broker is not an adoption route for a runtime launched in another retained
session or PID namespace. Use that runtime's live `session --handoff` route,
the original retained session handle, or an external broker/session manager
already running in its owner context.

## Verification

CI exercises controller exit, subsequent status/console/stop, changed identity,
port mismatch, peer preservation and unavailable bootstrap using a stub server.
An additional host integration check in this environment placed the broker in
PID namespace `pid:[4026532212]` and the caller in `pid:[4026532222]`, then started,
queried, executed and stopped the stub through separate sandbox invocations.
Killing the broker itself also left the stub alive; verified service restart
restored console access and owned cleanup.
This checks the cross-namespace file channel; CI does not require systemd or
simulate destruction of a real game server's host namespace.
