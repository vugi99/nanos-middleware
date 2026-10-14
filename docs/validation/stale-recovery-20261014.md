# Stale recovery matrix validation — 2026-10-14

`scripts/tests/test_stale_recovery.py` adds ten test methods with state matrices
for endpoints, host process identity, retained routes, mixed runtime ownership
and native Windows bridge lifecycle. Coverage and commands are documented in
[testing-recovery.md](../testing-recovery.md). The normal CI test runner discovers
the suite automatically.

Before fixes, portable endpoint cases reproduced AttributeError for non-object
JSON. A disposable native Windows bridge also exited when it encountered a
scalar JSON request, causing the following authenticated request to time out.
Endpoint readers now reject non-object JSON as unavailable; the host discards
non-object requests without exiting. No authentication or ownership checks were
relaxed.

Final validation:

- Linux: 525 tests successful, five native Windows skips.
- Native Windows: 525 tests successful, 84 platform-specific skips. Real
  disposable bridge repair, restart, token rotation, mutex preservation and
  stale-request rejection all passed.
- Ruff 0.16.9 lint, configured formatting checks and `git diff --check`: passed.
- Real server/client/shared gate: all 12 checks passed, including the middleware
  suites, fresh reload readiness and shared Lua round trips. Both owned client
  and server cleanup were confirmed.

Operator-local evidence is retained under
`.logs/live-gate-stale-recovery-20261014/`: `report.json`, runtime logs, and the
Linux/Windows unit logs and original failing regression logs.
