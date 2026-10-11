# Middleware issues 38 and 39 — 2026-10-11

- Issue [38](https://github.com/vugi99/nanos-middleware/issues/38): inaccessible standalone status, identity-refused stop and inapplicable stale-session recovery identify the runtime directory, run ID and public owner context. Diagnostics give retained-handle, existing durable-session and owner-namespace commands. Foreign observations preserve tracking and cannot authorize process signals.
- Issue [39](https://github.com/vugi99/nanos-middleware/issues/39): global `--host-dir` resolves before changing workspace, selects the explicit client bridge and propagates to retained-session workers. Client records and timeout watchers retain the selected path. Later tree inspection, health checks and stop route through each record's bridge, including mixed bridge selections. Missing or stale explicit bridges refuse launch without direct interop or ownership removal.
- Seven focused regression tests cover both issues, including pre-fix failures, refused operations, bridge launch/inspection/monitor requests and state preservation. The full Python unit/sandbox suite passed: 462 tests, two platform skips. Ruff 0.16.9 lint, CI formatting scope and whitespace checks passed.
- A live standalone CLI client launch used an isolated `/tmp/mw-39-cli-live-*` root and the operator bridge at the original server workspace. Separate status and stop invocations omitted `--host-dir`, successfully used the recorded bridge, and stopped the exact owned client. This check verified transport and ownership, not remote server connection readiness. Credential-free report: `<server-workspace>/nanos-agents-output/middleware-issues-38-39-cli-live.json`.

- The existing WSL live harness passed all 38 checks with direct interop blocked. Two isolated native Linux servers and Windows light clients passed readiness, correlated Lua success/failure, middleware suites, fresh reloads, client round trips, independent stop and memory containment checks. Both owned sessions closed; shared configuration/package sources remained unchanged. Report: `<server-workspace>/nanos-agents-output/middleware-issues-38-39-wsl-20261011/report.json`.

Native Windows server/unit validation was not run. Windows clients were exercised through the existing authenticated WSL bridge; no bridge bootstrap or global cache cleanup was performed.


## Windows CI fixture correction

[Windows CI run 38159050964](https://github.com/vugi99/nanos-middleware/actions/runs/38159050964) failed three new regression tests because Windows returned an 8.3 temporary-directory alias (`RUNNER~1`) while CLI workspace and bridge resolution expanded it to the long path (`runneradmin`). This made otherwise equivalent paths differ in diagnostics, bridge assertions and ownership fixtures.

The issue regression sandbox now changes to its resolved directory before constructing records or invoking the adapter. Ownership assertions remain exact; runtime behavior is unchanged. Failed client-launch assertions also include the captured diagnostic.

A native Windows Python 3.14 probe created a private long-name temporary directory, selected its actual 8.3 alias, and reproduced exactly three failures with the original fixture setup. The corrected setup passed all seven focused tests against that same alias. The complete suite passed on native Windows (462 tests, 77 platform skips) and Linux (462 tests, two skips). Ruff 0.16.9 lint, CI formatting and whitespace checks passed. These are local validation results; the hosted CI rerun requires publishing the correction.
