# Propagate failed Collider PTEST outcomes from exec waits

- **GitHub Issue**: [#30](https://github.com/vugi99/nanos-middleware/issues/30)
- **Status**: Implemented locally
- **GitHub State**: OPEN
- **Category**: Bug Report
- **Created At**: 2026-10-10T12:17:43Z
- **Updated At**: 2026-10-10

## Original Report

## Problem

`runner.py exec --wait-for "PTEST_SESSION_FINISH id=..." "collider ptest collider"` treats the appearance of the terminal marker as successful completion without interpreting its `outcome` field. Collider emits `outcome=failed` or `outcome=timed_out` when a suite fails, but the middleware command can still return exit code 0. A live suite reached the finish marker with one test error and was reported as a successful exec to the caller.

This differs from #29: that issue covers expected syntax-error logs aborting before a finish marker. Here the marker is reached and its failure outcome is ignored.

## Expected behavior

- Callers can distinguish a completed operation from a successful operation when waiting for a structured terminal marker.
- For a Collider session marker, `outcome=complete` returns success; `outcome=failed` and `outcome=timed_out` return a nonzero status while preserving the matched marker and output.
- A missing marker or wait timeout remains a failure.
- Ordinary `--wait-for` use remains compatible for callers that only need to know whether a log pattern appeared.

## Acceptance criteria

- [ ] Add a supported way for `exec` callers to declare or interpret a structured terminal failure outcome.
- [ ] Tests cover complete, failed, timed-out, and missing terminal outcomes, including output preservation.
- [ ] Existing generic log-pattern waits retain their current completion semantics.


## Resolution

Added --require-outcome VALUE to exec/server exec and required_outcome to Runtime.wait/execute_report. A matched marker must contain exactly one matching outcome field. Other or missing outcomes fail with retained output; command echoes cannot satisfy structured waits. Generic waits retain appearance semantics.

## Validation

Pre-fix regression output excerpts: [middleware-issues-29-30-failure.log](../evidence/issues/middleware-issues-29-30-failure.log).

Command: `python3 -m unittest discover -s tests` from the repository root. Full output: [middleware-issues-29-30-validation.log](../evidence/issues/middleware-issues-29-30-validation.log). Regression tests exercise the CLI and API in isolated workspaces or mocked runtime logs. No live Nanos server or client was started.

GitHub has no comments. Fixes are local; publication is pending.
