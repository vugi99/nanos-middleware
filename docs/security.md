# Security

Each runtime context has an authenticated per-run console channel. Linux/WSL
uses a private Unix socket in a random directory with 0700 directory and 0600
socket permissions. Native Windows binds an ephemeral loopback TCP port. Each
run has a fresh cryptographically random token. The helper rejects a wrong token
before writing any command to stdin and bounds request size and receive time.

Tokens are persisted with the exact process identity in the context-owned
`runtime_server.json` file. Protect runtime state directories against other OS
users; Windows deployments must use account-private ACLs. The runner's
standalone context is `.logs/standalone/`. Neither API nor adapter adopts
untracked game processes. Old global PID/token files are not adopted by the
standalone adapter. Tokens are retained with stopped run diagnostics; a new run
uses a fresh token and endpoint, and the old endpoint is closed.

An opt-in retained JSONL session can publish a short-lived owner route for
later invocations. On POSIX, the route and its request/response files are mode
0600; on Windows, protect the workspace with account-private ACLs. The route
contains a random capability token and is refreshed while the retained session is alive. Handoff is a
same-workspace, same-operating-account control channel: the owner worker checks
the recorded run ID and exact owner record, and verifies PID/network namespace
and boot context before dispatch. Do not expose the workspace route files to
untrusted users. If the route expires or does not match, the caller refuses the
request and preserves runtime state.

Commands provide arbitrary console/Lua execution on the development server;
use trusted local callers and development runtime packages. See the
[explicit runtime guide](parallel-runtime.md) for ownership, restart recovery,
uncertain Windows attribution, checkpoints and cache limitations.

The durable Windows host uses a private operator-owned `.logs/windows-host`
directory and authenticated file requests. Managed runtimes select this directory
explicitly; they never change global cwd to find it. Runtime requests permit
client launch with a unique session marker, process snapshots, native health
monitoring and pinned close/terminate actions on identified client-installation
processes. They do not accept arbitrary scripts or console commands. Keep the
host directory and token private to the operating account. A timed-out launch
is not replayed; the runtime retains its ownership intent for reconciliation.
