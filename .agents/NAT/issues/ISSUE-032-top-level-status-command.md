# Add unified top-level status command to runner.py

- **GitHub Issue**: [#32](https://github.com/vugi99/nanos-middleware/issues/32)
- **Status**: Open
- **GitHub State**: OPEN
- **Category**: Feature Request
- **Created At**: 2026-10-10T17:02:08Z
- **Updated At**: 2026-10-10

## Original Report

## Problem Description

Currently, checking the status of running components requires issuing separate subcommands:
- `python3 nanos-middleware/scripts/runner.py server status`
- `python3 nanos-middleware/scripts/runner.py client status`

Attempting to run a top-level `python3 nanos-middleware/scripts/runner.py status` fails with an argument parser error:
```
runner.py: error: argument component: invalid choice: 'status' (choose from host, session, server, exec, eval, client, signals, logs, webui, windows)
```

## Proposed Solution

Add a top-level `status` command (`runner.py status`) that aggregates:
1. **Server Status**: Process state (`RUNNING`/`STOPPED`), PID, UDP port, auto-stop timer, and memory watchdog telemetry (`limit_mb`, `rss_bytes`, `backend`).
2. **Client Status**: Process states, PIDs, connected client count, and ready status.
3. **Session / Host Status**: Active session ID if any, host environment details.

This provides an immediate, unified snapshot of the entire runtime environment with a single command.

## Acceptance Criteria

- [ ] `runner.py status` is available at the root CLI command level.
- [ ] Aggregates host environment, server status/telemetry, and client status.
- [ ] Subcommand status queries (`server status`, `client status`) continue working unchanged.
- [ ] Unit tests cover the new top-level status command.
