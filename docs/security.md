# Security

Security considerations for the `nanos-middleware` Python tooling.

---

## Local IPC Session Authentication

The server tool (`scripts/server.py`) hosts a command listener daemon on `127.0.0.1:28888` so that agents and developers can send console commands to a running `NanosWorldServer` process. To prevent unauthorized local processes or cross-origin browser payloads from injecting console commands into the server:

- A **cryptographically random session token** (`.logs/.server_token`) is generated per server instance launch.
- The IPC socket handler requires **session token verification** prior to executing stdin commands. Unauthenticated requests are rejected immediately.
- The token is persisted in the server state file (`.logs/server_state.json`) and removed on `server stop`.

The middleware (`runner.py`) manages authentication automatically — callers never need to supply the token manually.

## Windows host bridge

The optional WSL bridge exchanges atomic request/reply files beneath
`.logs/windows-host/`, with a random token per host run, unique request IDs and
bounded expiry. The Linux bootstrap restricts this directory to its owner. This
protects against other local users; trusted processes with access to the workspace
and token can perform the exposed operations. No network listener is opened.

The bridge accepts process/Steam inspection, launch of the configured client,
identity-verified stopping, monitoring, timeout supervision and scoped window
operations. It has no arbitrary command/script execution endpoint. Requests are
claimed before dispatch and never replayed after host interruption. A launch
timeout means delivery is unknown; the launch marker remains tracked for recovery.
Windows process identity is checked again on the host before stopping a game or
scoping windows. Native watchers cannot mutate shared Linux tracking files.
