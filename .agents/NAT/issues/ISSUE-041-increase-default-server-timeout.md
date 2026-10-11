# Increase default server auto-stop timeout in runner.py to 1200s

- **GitHub Issue**: [#41](https://github.com/vugi99/nanos-middleware/issues/41)
- **Status**: Open
- **GitHub State**: OPEN
- **Category**: Enhancement
- **Created At**: 2026-10-11T21:50:57Z
- **Updated At**: 2026-10-11

## Original Report

## Problem Description

Currently, `runner.py server start` defaults to an auto-stop timeout of 300 seconds (5 minutes):
```python
server_start.add_argument("--timeout", type=int, default=300, help="Auto-stop timeout in seconds (default: 300)")
```

During interactive feature development, test authoring, running diagnostic probes, and debugging in Nanos World packages, a 5-minute timeout frequently expires while developers and agents are editing code or analyzing logs. When the server quietly auto-stops, subsequent commands fail with:
```
Error: Target server identity is not alive
```
This requires unexpected server restarts, re-initialization of package state, and disrupts automated workflows.

## Proposed Solution

1. Increase the default auto-stop timeout for `runner.py server start` from 300 seconds to 1200 seconds (20 minutes).
2. (Optional enhancement) Allow active `runner.py exec` or test executions to refresh/extend the auto-stop watchdog deadline while commands are actively executing.

## Acceptance Criteria

- [ ] `runner.py server start` default `--timeout` is updated from 300 to 1200 seconds.
- [ ] Help message in CLI argument parser reflects the new 1200s default.
- [ ] Tests asserting default runner arguments are updated and pass.
