# Ubuntu CI helper-exit race — 2026-10-12

[Ubuntu CI run 38292980295](https://github.com/vugi99/nanos-middleware/actions/runs/38292980295) failed in `test_dead_helper_can_stop_verified_engine_without_touching_other_context`: the helper exited after the recorded identity was checked alive but before `os.pidfd_open(host["pid"])`, producing `ProcessLookupError`.

`Runtime.stop_server()` now handles helper disappearance during pidfd acquisition or pinned signalling. It rechecks the saved helper identity and enters existing orphan-engine recovery only when that helper is confirmed dead. Alive or unknown identities refuse cleanup and preserve ownership. Open handles close even when signalling races with exit; no numeric PID/group signalling fallback was added.

Validation:

- Two deterministic regressions cover exit during pidfd acquisition (dead/alive/unknown observations) and during pinned signalling with handle cleanup.
- The original process integration regression passed 25 consecutive repetitions, verifying the peer context remains alive.
- Full unit/sandbox suite: 503 passed, two native Windows platform skips.
- Required real Linux/WSL server and Windows client gate passed all checks, including shared Lua on both sides, fresh reload and confirmed owned cleanup. Middleware suites: 101 passes, zero errors/skips (84 server, 17 client). See [live-report.json](live-report.json).
- Ruff lint, configured format check and `git diff --check`: passed.

The remote Ubuntu workflow has not yet run against this fix. Native Windows server behavior is unchanged and was not rerun; the changed pidfd branch and regression fixtures are Linux-specific.
