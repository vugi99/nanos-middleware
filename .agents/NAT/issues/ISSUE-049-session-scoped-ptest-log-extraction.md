# Add Session-Scoped PTest Log Extraction

- **GitHub Issue**: [#49](https://github.com/vugi99/nanos-middleware/issues/49)
- **Status**: Open
- **GitHub State**: OPEN
- **Category**: Enhancement
- **Created At**: 2026-10-15T15:47:52Z
- **Updated At**: 2026-10-15

## Original Report

### Problem Description

`runner.py logs` selects the current or most recent game log and can filter by tail length, substring, or timestamp, but it cannot extract one complete Collider PTest session from a log containing several consecutive runs.

During repeated verification runs in one server process, manually slicing the combined log by timestamp initially selected the wrong invocation for focused evidence; a client capture also included 16,487 lines. The session start and finish markers already identify the desired root run, for example:

```text
[collider] PTEST_SESSION_START id=vclass-035-final-d selector=vclass
[collider] PTEST_SESSION_FINISH id=vclass-035-final-d selector=vclass outcome=complete
```

Using `--grep` can find marker lines, but it does not extract the full bounded session block or make missing/incomplete captures obvious.

### Proposed Solution

Add a session selector to `runner.py logs`, such as:

```bash
python3 nanos-middleware/scripts/runner.py logs --target server --session-id vclass-035-final-d
```

The command should extract the matching root PTest block from its start marker through its matching finish marker, inclusive. It should preserve original log lines and exclude adjacent sessions. If output is written to a file, retain the selected session ID in the capture metadata or filename.

When the requested session cannot be found, has duplicate start markers, or has no matching finish marker, report that state explicitly instead of silently falling back to the latest tail. A live, unfinished session may be returned as explicitly partial. Respect current client-log buffering and availability limits; do not claim a complete client capture when the source log is incomplete.

Define how `--session-id` composes with `--target`, `--lines`, `--grep`, and `--since`. Existing behavior without the new option must remain unchanged.

### Acceptance Criteria

- A fixture log containing adjacent completed PTest sessions yields only the requested session's complete block, including its matching start and finish markers.
- Nested or unrelated session markers do not terminate or contaminate the selected root session.
- Missing sessions, duplicate starts, and missing finish markers produce explicit not-found, ambiguous, or incomplete results; unrelated tail output is never presented as a successful extraction.
- A live incomplete session is clearly identified as partial, and client log buffering limitations remain explicit.
- Existing `logs` options keep their current behavior when `--session-id` is omitted; their interaction with session extraction is documented and tested.
- Unit tests cover adjacent sessions, nested markers, missing/duplicate markers, incomplete sessions, and option interactions.
- README documentation includes a command example and explains extraction status and client-log limits.

## AI Remediation Suggestion

Implement exact root-session block extraction in the existing log reader using the `PTEST_SESSION_START` and `PTEST_SESSION_FINISH` marker IDs. Keep the current latest-log selection as the source lookup, but when `--session-id` is supplied, return an explicit extraction result state and never silently substitute a different log tail. Use temporary log fixtures for the repeated-session and incomplete-session cases.
