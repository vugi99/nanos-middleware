# runner.py exec --wait-for fails fast on expected syntax errors in test fixtures

- **GitHub Issue**: [#29](https://github.com/vugi99/nanos-middleware/issues/29)
- **Status**: Implemented locally
- **GitHub State**: OPEN
- **Category**: Bug Report
- **Created At**: 2026-10-10T11:08:34Z
- **Updated At**: 2026-10-10

## Original Report

## Problem

When executing test suites via `runner.py exec --wait-for "<pattern>"` (such as `python3 nanos-middleware/scripts/runner.py exec --wait-for "PTEST_SESSION_FINISH id=..." "collider ptest collider"`), the command fails prematurely with `LUA_COMPILE_ERROR`.

In `nanos_middleware/commands.py:compilation_failure` and `nanos_middleware/runtime.py:wait(fail_fast=True)`, any log line containing engine syntax error markers (`S_ERR`, `ScriptingError`, `Syntax Error:`, `unexpected symbol near`) triggers an immediate fatal exception.

Test runners like Collider frequently include intentional syntax-error test fixtures (e.g. `Shared/Tests/Fixtures/LoadFailures/InvalidSyntax.lua`) to verify that the runner catches syntax errors, records structured infrastructure failures, and reports them cleanly. When the engine executes these fixtures, it outputs an `S_ERR` syntax error line to the console. The middleware's `fail_fast` logic intercepts this line and aborts before the test suite can emit its terminal completion token (`PTEST_SESSION_FINISH`).

Additionally, in `scripts/standalone.py:128`, `fail_fast=True` is hardcoded with no CLI mechanism to disable it:
```python
runtime.wait(
    "pattern",
    cursor=cursor,
    timeout=wait_timeout,
    pattern=wait_for,
    fail_fast=True,
)
```

## Proposed Solution

1. Add a flag such as `--no-fail-fast` or `--ignore-compile-errors` to `runner.py exec`.
2. Forward this flag to `runtime.wait(..., fail_fast=False)` when specified.
3. Optionally allow `compilation_failure` to ignore syntax errors that occur within known test runner contexts.

## Reproduction Steps

1. Start server with Collider package loaded.
2. Run `python3 nanos-middleware/scripts/runner.py exec --wait-for "PTEST_SESSION_FINISH id=test" "collider ptest collider"`.
3. Command raises `RuntimeError: LUA_COMPILE_ERROR (observed after command): S_ERR [collider] Syntax Error: unexpected symbol near ')'` when `InvalidSyntax.lua` runs.

## Resolution

Added --no-fail-fast to exec/server exec and forwarded fail_fast through standalone and Runtime.execute_report. Pattern and file waits can tolerate expected native compile errors. Process exits, memory failures and timeouts still fail.

## Validation

Pre-fix regression output excerpts: [middleware-issues-29-30-failure.log](../evidence/issues/middleware-issues-29-30-failure.log).

Command: `python3 -m unittest discover -s tests` from the repository root. Full output: [middleware-issues-29-30-validation.log](../evidence/issues/middleware-issues-29-30-validation.log). Regression tests exercise the CLI and API in isolated workspaces or mocked runtime logs. No live Nanos server or client was started.

GitHub has no comments. Fixes are local; publication is pending.
