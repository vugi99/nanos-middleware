# Windows host recovery validation — 2026-10-10

The operator reported bootstrap timeouts even outside the sandbox and Windows
client launch failures with WSL bind errors. The existing host log contained a
heartbeat-thread PermissionError from replacing host.json over the WSL UNC share.
Windows inspection found an exact workspace windows_host.py --serve process
without a heartbeat file. A new operator-side bootstrap also timed out because
the existing host held the Windows mutex.

After verifying the old host's command line, executable and creation time, the
repair stopped only that bridge and bootstrapped the corrected implementation.
Sandbox-side authenticated process snapshots succeeded. A private client context
launched a real Windows light client and confirmed its process was alive. The
first stop retained uncertain late-child ownership; a subsequent exact-context
stop completed, and final status reported no owned clients. No server was started,
so this check establishes client launch/control rather than engine readiness.

The new host start --repair-stale option performs verified recovery from a host
context. It preserves healthy or newly starting bridges, checks exact paths and
creation identity, refuses ambiguity and unconfirmed termination, and uses the
existing pinned-handle Windows action implementation. Initial heartbeat writes
are synchronous; later sustained write failures terminate the bridge and release
its mutex. Startup timeouts include bounded new host-log diagnostics.

Validation:

- Linux host regressions: 27 passed, two native Windows tests skipped.
- Native Windows host regressions: all 29 passed, including quoted path parsing
  and termination of a real disposable host fixture while another workspace's
  process remained alive. The fixture advances only the recovery age guard;
  actual CIM identities and pinned process actions are unmodified.
- CLI dispatch regressions: all 49 passed.
- Client regressions: all 57 passed.
- Window capture regressions: all 20 passed.
- A sandbox host start --repair-stale preserved the healthy running bridge.

Stale recovery selection has controlled snapshot coverage and a native Windows
process integration test. The actual broken host was recovered before adding
the new flag. The bridge remains running for agent use.
