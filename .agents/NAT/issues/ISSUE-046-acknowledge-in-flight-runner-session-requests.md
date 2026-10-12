# Acknowledge In-Flight Runner Session Requests

- **GitHub Issue**: [#46](https://github.com/vugi99/nanos-middleware/issues/46)
- **Status**: Open
- **GitHub State**: OPEN
- **Category**: Enhancement
- **Created At**: 2026-10-12T17:41:19Z
- **Updated At**: 2026-10-12

## Original Report

### Problem Description

The retained `runner.py ... session` JSONL transport emits a request's `event: result` only after its worker process exits. There is no response while a valid long-running request is in progress, so callers cannot distinguish an accepted request from input that was lost or a session that has stalled.

During live verification cleanup, after sending client-stop and server-stop requests through the retained stdin session, the first short read showed only the echoed JSON, a following five-second read had no output, and both matching results became visible on a later 30-second poll. Both requests eventually returned `exit_code: 0`, and a status query confirmed the clients and server were stopped. No process-control failure occurred; the uncertainty was whether the requests had been accepted and were still running.

### Proposed Solution

- Emit an immediate acknowledgement event for each valid request before starting its worker, carrying the request's `id` and a state such as `accepted` or `started`.
- Continue to emit exactly one final `event: result` with the same `id`, exit code and captured output after the worker completes.
- Document that an acknowledgement means only that the request was accepted; it does not confirm command completion or side effects.
- Preserve request ordering, timeout/watchdog behavior, malformed-request reporting, and compatibility for consumers that wait for the final `result` event.

### Acceptance Criteria

- A blocked-worker test demonstrates that the matching acknowledgement is observable before the worker completes, followed by one correlated final result after it is released.
- Sequential requests retain their order and IDs; malformed requests still return a terminal error without terminating the session.
- Existing request timeout and captured-output behavior remains intact.
- README and session protocol documentation describe acknowledgement and completion as distinct states.

### Related Issues

- [#20](https://github.com/vugi99/nanos-middleware/issues/20) and [#21](https://github.com/vugi99/nanos-middleware/issues/21) provide interactive and file-based retained-session transports.
- [#31](https://github.com/vugi99/nanos-middleware/issues/31) covers waiting for a Nanos console command's actual response after its command echo. This issue concerns acknowledgement from the outer runner session transport while its worker is still executing.

## AI Remediation Suggestion

Add a backward-compatible session event emitted after request validation and before worker execution. Keep the existing correlated terminal `result` as the sole completion signal. Test the ordering with a worker held behind a synchronization gate, then release it and assert the final exit code/output. Include malformed input, sequential requests and watchdog timeout paths so the new event cannot be mistaken for successful command completion.
