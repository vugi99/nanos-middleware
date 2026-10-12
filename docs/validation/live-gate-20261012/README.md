# Required live gate and startup audit — 2026-10-12

The sandbox reproduced `CLIENT_HOST_UNAVAILABLE` with `UtilBindVsockAnyPort:317: socket failed 1` on Windows bridge bootstrap. Bootstrap from the allowed operator host context recovered the bridge. This is a Windows interoperability boundary; changing the Linux server lifecycle cannot fix it.

`runtime_e2e.py` now supplies a required isolated real-engine gate without a session-manager dependency. It checks an authenticated Windows snapshot and compatible installation before staging or starting an engine. It then checks server IPC, real client readiness, nonce-marked shared Lua on both execution sides, middleware suites, fresh reload readiness and a post-reload client round trip. Suite parsing requires actual server and client passes with zero errors/skips. Exceptions and uncertain cleanup fail the report and exit code. Exact runtime ownership scopes cleanup; other runtimes are untouched.

Validation:

- Final real WSL/Linux server and Windows client gate: passed. Collider reported 101 passes, 0 errors, 0 skips: 84 server and 17 client. Both owned cleanup checks confirmed dead. See [passed.json](passed.json).
- Deliberately unavailable explicit bridge: exit 1 before staging or server launch, with preserved recovery diagnostics. See [unavailable.json](unavailable.json).
- Full Python unit/sandbox suite: 501 tests passed, two native Windows platform skips. See [unit.log](unit.log).
- Focused native Windows host and gate regressions: 37 passed, no skips. Includes actual pinned stale-host process recovery and peer preservation. See [windows-regressions.log](windows-regressions.log).
- Ruff lint, configured formatting and `git diff --check`: passed.
- A native Windows dedicated-server live run and optional two-runtime manager matrix were not exercised.

Startup and cleanup audit:

- Keep ordinary CLI startup for native terminals and CI. The retained JSONL session handles disposable tool contexts; the durable systemd helper handles callers unable to retain a process; the session-manager route handles independent managed runtimes. These have distinct ownership and lifetime contracts, so deleting local startup or forcing all callers through one host would remove supported use cases without repairing Windows interoperability.
- Agent runtime guidance now requires a retained/host-owned control route for sandboxed work, explicit Windows bridge preflight, recovery from an allowed host context and a passing complete live gate after changes. A successful server-only test cannot establish client/shared verification.
- Keep the narrow zero-package lifecycle harnesses and optional WSL manager matrix for their distinct diagnostic coverage. The legacy client harness now checks the transport before startup and preserves client startup diagnostics, explicit bridge selection and dynamic ownership contexts.
- Remove the unused legacy cleanup helper, generated pytest/Ruff caches and prevent cache directories entering source control. Retain historical reports, regression fixtures and compatibility adapters; these still document or test supported contracts. Other sibling repositories, game packages, worktrees and operator logs are outside this middleware cleanup.
