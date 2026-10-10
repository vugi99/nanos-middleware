# Middleware issue validation — 2026-10-09

Issues: #19, #22, #25, #26 and #27. Companion sources: nanos-middleware-package and nanos-session-manager.

- `ruff check .` and the CI formatting scope passed. CI's original failure was the formatting of `tests/test_review_regressions.py`.
- `python3 scripts/tests/run_all.py`: 401 tests passed on Python 3.13.
- Session manager `python scripts/check.py`: Ruff/formatting and 66 tests passed, including total/per-mode in-flight limits and negative/zero count semantics.
- Package `nanos-lint`: no problems across 22 files using a frozen Collider dependency.
- The final `scripts/tests/wsl_e2e.py` run passed on engine 1.158.2: two private Linux/WSL servers and Windows light clients, 85 package tests per server (72 server / 13 client), zero errors/skips.
- Quoted UTF-8/multiline Lua, valid imports, server/client compile errors, runtime errors and required-file compile errors produced correlated verdicts. Failures skipped the impossible success wait in under 5 seconds. Fresh reload and client round trips passed.
- The first server used a 256 MiB override; the second used the 1024 MiB default. A 320 MiB allocation stopped only the first server with SERVER_MEMORY_LIMIT_EXCEEDED; its peer still answered Lua.
- Both complete owned sessions closed. Shared Config.toml/package digests stayed unchanged. Existing Windows game-process inspection was empty before the run.

Retained local report: `<server-workspace>/nanos-agents-output/middleware-issues-20261009-wsl-11/report.json`. A credential-free copy and lint output are in middleware package `.agents/NAT/evidence/plans/007-wsl-live.json` and `007-lint.log`. Task 007 remains Implemented with acceptance review pending.

WSL used the RSS watchdog; cgroup delegation and native Windows servers were not exercised. RSS sampling can overshoot and count shared mappings more than once. Intentionally detached descendants remain outside private process-group ownership. Managed reload honestly reported process-to-player build attribution as unavailable.

Run the live harness with explicit server/package/Collider/Windows-host roots and a new output directory as documented in README.md. Early retained attempts exposed obsolete config schema, stale bridge code, client-health polling latency, misleading test-title matching, and the engine's failed-loader C placeholder. The final run includes their fixes.

## Windows CI follow-up

The first pushed follow-up passed Ruff and server E2E, but Windows unit tests failed in two new fixtures: the IPC test assumed AF_UNIX, and Path.write_text translated LF into CRLF while the eval assertion expected unchanged LF. The mocked IPC fixture now uses the supported loopback TCP transport; eval fixtures write explicit bytes and exercise both LF and CRLF for file/stdin inputs.

The complete suite passed locally on Linux Python (401 tests, no skips) and native Windows Python (401 tests, 64 platform-specific skips). Ruff and the CI formatting scope also passed. Runtime behavior is unchanged by these fixture fixes.

All three workflows restrict push triggers to main/master and retain pull_request triggers, so feature PR pushes execute one workflow run. The unit-test matrix uses fail-fast=false to preserve both platform results if either fails.
