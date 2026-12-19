# Operator Steam start/restart control

`runner.py steam` gives an operator or orchestrator one bounded command for the
Steam restarts that clear an exhausted Web API auth-ticket pool. It is
**native Windows only**. On Linux and WSL it returns a structured
`unsupported_platform` refusal and never fakes a restart, even when a Windows
host bridge is available for clients.

It is **orchestrator/operator-only**. Worker agents must not invoke it: a worker
reports a host-wide client failure to its coordinator, and NAT worker runbooks
and seat briefs carry that prohibition explicitly.

This page documents the configuration, the safety and cooldown contract, the
receipt, the exact orchestrator usage, and the manual native Windows gate that
still has to be run by an operator. The parallel-run orchestrator guidance points
here from
[nanos-agent-tools/docs/parallel-agents.md](https://github.com/vugi99/nanos-agent-tools/blob/master/docs/parallel-agents.md#steam-recovery-orchestrator-only).

## Commands

Run from the Nanos World Server workspace, or pass `--workspace`:

```bash
python3 scripts/runner.py steam status
python3 scripts/runner.py steam start
python3 scripts/runner.py steam restart
python3 scripts/runner.py steam restart --config D:\ops\middleware-config.json
```

Each command prints exactly one compact JSON object to stdout. The process exit
code is `0` for success or a no-op, `1` for an operational refusal/failure, and
`2` for a configuration error or unsupported platform. The JSON `code` field is
the stable machine-readable reason; the exit code alone is not enough.

| Command | Behavior |
| --- | --- |
| `status` | Read-only. Returns the identity-verified Steam process snapshot, the last persisted operation, current cooldown, host degradation and Windows physical memory. Never writes either state file. |
| `start` | Launches the first existing configured Steam executable when Steam is not running. If a verified Steam is already running it returns `no_op: true` (`changed: false`) without touching cooldown. |
| `restart` | Refuses if Steam is not running (`steam_not_running`). Otherwise closes only identity-verified Steam PIDs gracefully, force-closes any survivor after the graceful timeout, confirms all targets are gone, then launches Steam and confirms a verified process. |

`status` is always enabled. `start` and `restart` can be disabled independently
with the configuration allow-list.

## Exact orchestrator usage

Run the mutation on the Windows host whose process table contains Steam, for
example from PowerShell:

```powershell
py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos steam status
py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos steam restart
```

If the orchestrator itself runs on native Windows, `--workspace` may be omitted
when the current directory is already the server workspace. Do **not** pass
`--host-dir`: Steam control is not relayed through the client bridge.

Recommended recovery sequence after `CLIENT_STEAM_AUTH_EXHAUSTED`:

If a failed launch reports `host_wide_unattributed` / `CLIENT_STEAM_AUTH_EXHAUSTED_UNATTRIBUTED`
instead of a recorded block, the shared client log had the FATAL but not this
launch's run marker. There is nothing to reset; restart Steam once and let the next
launch write its own marker and probe again.

The authenticated Windows bridge exposes the same receipt through its
`steam_status` action. `runner.py host status` includes that receipt in its
`steam` field. A host-wide exhaustion observation is saved in
`.logs/windows-host/steam_degradation.json` with the identity of the verified
Steam process. The middleware and session manager refuse a later bridged client
launch while that same Steam process remains active. Once Steam is restarted and
a different verified process identity appears, the degradation is reported as
recovered; the new process's pending-ticket count remains unknown.

If Steam is stopped or its executable and creation identity are not verified
when exhaustion is reported, the bridge refuses to persist a degradation marker
and returns `steam_identity_unavailable` with `recorded: false`. Steam status
remains degraded while stopped or unverified. This avoids leaving a marker that
cannot be tied to a process and therefore could never be safely cleared; retry
after Steam status shows a verified process.

`auth_tickets.pending` and `auth_tickets.available` are `null` because Steam
does not expose a supported count. `auth_tickets.state` is `exhausted` only after
the middleware observes a fresh host-wide exhaustion FATAL; otherwise it is
`unknown` with a reason. `host_state.memory_mb.available` and `total` are measured
from Windows CIM in MiB with an `observed_at` timestamp. Failed or unsupported
memory inspection returns null values and a reason; callers must not substitute
memory from WSL or a container.

An older bridge process does not recognize `steam_status`. Its `host status`
receipt reports Steam state as unknown, and bridged client launches fail closed
until the Windows bridge is restarted from an allowed host context so it loads
the updated `scripts/windows_host.py`.

1. `steam status`. If the command returns `unsupported_platform`, move the
   invocation to native Windows; do not retry it in a loop from WSL.
2. If `cooldown.active` is `true`, wait at least `cooldown.remaining_seconds`
   before invoking a mutating command. Do not retry earlier.
3. Invoke `steam restart` once. If Steam is not running, use `steam start`
   instead and wait for Steam to finish signing in.
4. On `ok: true` and `after.state: "running"`, clear the recorded client launch
   block and retry the client launch once:

   ```powershell
   py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos client launch-status
   py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos client reset-launch-failure --reason "steam restart"
   py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos client start --count 1
   ```

5. On `cooldown_active`, report `remaining_seconds` and stop. On
   `process_identity_mismatch`, `steam_shutdown_failed`, `steam_start_failed`,
   `steam_start_unconfirmed`, or `cooldown_state_unreadable`, stop and inspect
   the returned evidence instead of retrying blindly.

A minimal orchestrator decision is:

```text
status = steam status
if status.code == "unsupported_platform": escalate to the native Windows lane
elif status.cooldown.active: wait status.cooldown.remaining_seconds
elif status.process.state == "running":
    result = steam restart
    if result.ok: clear client launch failure; retry client once
    else: report result.code/message and stop
else:
    result = steam start; then retry client once when verified running
```

## Configuration

The committed [`Config.json`](../Config.json) at the middleware repository root
is the single source of truth. It is read on every invocation and never
contains credentials. All keys are optional; when a key is absent its documented
default applies. Unknown top-level keys and unknown `steam_control` keys are
rejected, as are wrong types, duplicates, relative executable paths, an empty
primary executable list and a cooldown below the floor. Errors name the file and
the exact key.

```json
{
  "steam_control": {
    "allowed_commands": ["start", "restart"],
    "executable_paths": ["C:\\Program Files (x86)\\Steam\\steam.exe"],
    "candidate_paths": ["C:\\Program Files\\Steam\\steam.exe"],
    "process_names": ["steam.exe"],
    "restart_cooldown_seconds": 120,
    "graceful_shutdown_timeout_seconds": 20,
    "state_file": ".logs/steam_control_state.json"
  }
}
```

| Key | Type | Default | Meaning and validation |
| --- | --- | --- | --- |
| `allowed_commands` | array of strings | `["start", "restart"]` | Commands permitted to mutate Steam. Each value must be `start` or `restart`; duplicates are rejected; an empty array disables both and leaves `status` usable. |
| `executable_paths` | non-empty array of absolute Windows paths | `["C:\\Program Files (x86)\\Steam\\steam.exe"]` | Primary Steam executables. Used to verify running process identity and as the first launch candidates. At least one entry is required. |
| `candidate_paths` | array of absolute Windows paths | `["C:\\Program Files\\Steam\\steam.exe"]` | Optional alternate installs. Used for identity verification and launch fallback after `executable_paths`. May be empty. |
| `process_names` | non-empty array of executable file names | `["steam.exe"]` | Names inspected in the Windows process table. Each name must match the basename of an entry in `executable_paths` or `candidate_paths`; directories and wildcards are rejected. |
| `restart_cooldown_seconds` | integer | `120` | Minimum seconds between any two mutating operations (`start` or `restart`). Must be `>= 120`; the 120 s floor cannot be lowered. A higher value only slows operations down. Named for the restart use case, but applied to `start` as well because launching Steam also churns the ticket pool. |
| `graceful_shutdown_timeout_seconds` | number | `20` | Seconds to wait for the verified Steam PIDs to exit after the graceful close before a force close of those same PIDs. Must be greater than `0` and at most `600`. |
| `state_file` | non-empty string | `".logs/steam_control_state.json"` | Cooldown and last-operation state. A relative path resolves against the runner workspace (the directory `runner.py` changes into); an absolute path is used as written. The sibling `<state_file>.lock` file serializes mutating invocations. **Must be on a local Windows filesystem** (not a UNC/network share such as `\\wsl.localhost\...`, where Windows `msvcrt` byte-range locking is unsupported); mutating commands fail fast with `state_fs_unsupported` instead of timing out with `cooldown_state_busy`. |

To use a non-default Steam install, point both the executable and the process
name at it:

```json
{
  "steam_control": {
    "executable_paths": ["D:\\Steam\\steam.exe"],
    "candidate_paths": [],
    "process_names": ["steam.exe"]
  }
}
```

Pass `--config PATH` for a host-specific file. `Config.json` is not the game's
`Config.toml`; both can coexist in one server workspace.

## Cooldown and state

`MIN_MUTATION_COOLDOWN_SECONDS = 120` is a code constant with a regression test.
The configured value may raise the window but never lower it. The same window
applies to every pair of mutating operations, including two `start` calls and a
`start` followed by a `restart`.

Before a mutating command touches a process it writes an `in_progress` intent
timestamp to the state file. A crash, a timeout or a concurrent invocation
therefore still observes the cooldown. The last result is written on completion:

```json
{
  "version": 1,
  "last_operation": {
    "command": "restart",
    "status": "completed",
    "started_at": "2026-10-17T12:00:00Z",
    "epoch": 1790000000.0,
    "finished_at": "2026-10-17T12:00:04Z",
    "duration_seconds": 4.0,
    "exit_codes": {"shutdown": 0, "start": 0}
  }
}
```

- A refused call reports `cooldown.remaining_seconds`, `cooldown.seconds`,
  `cooldown.last_operation` and `changed: false`; it does not rewrite the state
  file.
- A no-op `start` while Steam is already running is read-only and does not
  consume or refresh the cooldown.
- A mutating command that fails after its intent is written still consumes the
  cooldown. This is deliberate: shutdown or launch may already have churned the
  auth-ticket pool, so an immediate blind retry is unsafe.
- The state is written atomically (temporary file plus replace) and the lock is
  held for the whole mutation. A second mutating invocation either observes the
  active intent (and reports the remaining seconds) or waits briefly for the
  lock, then refuses with `cooldown_state_busy`.
- Corrupt or unreadable state fails closed with `cooldown_state_unreadable`; it
  is never treated as “no previous operation”.

## Safety contract

- **No process-name kills.** The tool never runs `taskkill /IM`, `pkill`, or any
  global name kill. Every graceful close and force close targets a specific PID
  that was first matched to a configured executable path.
- **Identity re-checked.** Windows process snapshots provide the executable path
  and creation time. A matching name with a foreign path, an unreadable path, or
  a changed creation time is refused with `process_identity_mismatch` or
  `process_identity_changed`. A PID is revalidated immediately before a shutdown
  batch and before the force fallback, so PID reuse cannot silently kill another
  process.
- **No launch over leftovers.** `restart` aborts with `steam_still_running` if
  any matched Steam process remains after shutdown, and with
  `steam_shutdown_unconfirmed` if inspection is unavailable; it never starts a
  second instance over unverified processes.
- **Bounded output.** At most 16 process rows, 320-character text fields,
  512-character paths, and the last-operation result are serialized. There are
  no credentials in the configuration or state, and no command lines are
  included. `taskkill` output is trimmed to one bounded string.
- **No shell.** Steam is launched with an argv list of the exact configured
  executable; no command line is assembled from operator text.

## Receipt schema

A successful mutating receipt contains:

```json
{
  "command": "restart",
  "platform": "win32",
  "config_path": "C:\\tools\\nanos-middleware\\Config.json",
  "state_file": "C:\\servers\\nanos\\.logs\\steam_control_state.json",
  "allowed_commands": ["start", "restart"],
  "cooldown_floor_seconds": 120,
  "ok": true,
  "exit_code": 0,
  "changed": true,
  "before": {"state": "running", "inspection": "ok", "matched": [], "total": 1, "verified_count": 1, "truncated": false},
  "after": {"state": "running", "inspection": "ok", "matched": [], "total": 1, "verified_count": 1, "truncated": false},
  "launch": {"path": "C:\\Program Files (x86)\\Steam\\steam.exe", "pid": 12345},
  "steps": [
    {"action": "shutdown", "mode": "graceful", "pid": 4444, "exit_code": 0},
    {"action": "start", "path": "C:\\Program Files (x86)\\Steam\\steam.exe", "pid": 12345}
  ],
  "cooldown": {"floor_seconds": 120, "seconds": 120, "remaining_seconds": 120, "active": true, "last_operation": {}},
  "process_exit_codes": {"shutdown": 0, "start": 0}
}
```

`matched` rows in real output contain `pid`, `name`, `executable`, `created`
and `verified`; the array is omitted above for readability. A refused or failed
command has `ok: false`, a stable `code`, a human-readable `message`, and the
same evidence fields where they exist (`before`, `after`, `steps`,
`process_exit_codes`, `cooldown`). `status` adds `read_only: true` and
`host_state` with `status`, `degraded`, `reason`, `auth_tickets`, `memory_mb`,
and `recovery`. `steam_process` repeats the process state inside `host_state` so
bridge clients can consume the status in one object.

## Manual native Windows verification gate

**This gate has not been run from the Linux/WSL development host.** Unit tests
use a fake process table and clock; they cannot prove that the real Steam
`taskkill` sequence, the CIM executable path and the auth-ticket recovery work.
An operator must run the following on the Windows host and keep the receipts.
Every mutating step consumes the 120 second cooldown; run `steam status` and
wait for `cooldown.remaining_seconds == 0` before the next mutating step.

1. Record the baseline:

   ```powershell
   Get-Process steam -ErrorAction SilentlyContinue | Select-Object Id, StartTime, Path
   py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos steam status
   ```

   Expect one JSON line with `process.state` matching reality and
   `cooldown.active` reflecting any previous operation. `status` must not create
   the state file.

2. With Steam **not running**, run `steam start`:

   ```powershell
   py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos steam start
   ```

   Expect `ok: true`, `changed: true`, `after.state: "running"`, the configured
   launch path and `process_exit_codes.start: 0`. Verify Steam's UI finishes
   signing in.

3. Wait at least 120 seconds after the last mutation, then run `steam restart`:

   ```powershell
   py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos steam restart
   ```

   Expect `ok: true`, `before.state: "running"`, `after.state: "running"`, a
   graceful shutdown step (and a force step only if graceful timed out), a start
   step, and `process_exit_codes: {"shutdown": 0, "start": 0}`. Verify
   `Get-Process steam | Select-Object Id, StartTime` now shows a newer start
   time. Confirm no unrelated process was stopped.

4. Immediately run `steam restart` again:

   ```powershell
   py -3 C:\tools\nanos-middleware\scripts\runner.py --workspace C:\servers\nanos steam restart
   ```

   Expect `ok: false`, `code: "cooldown_active"`, a positive
   `cooldown.remaining_seconds`, `changed: false`, exit code `1`, and an
   unchanged state-file timestamp. Do not wait less than the reported remaining
   seconds.

5. Stop Steam manually, then run `steam restart` while it is stopped. Expect
   `code: "steam_not_running"` and no launch. `steam start` is the recovery
   command.

6. Optional identity check: point `executable_paths` at a different path while
   Steam runs from the real path, then run `steam restart`. Expect
   `code: "process_identity_mismatch"` and no shutdown. Restore the config.

7. From WSL/Linux, run `steam status`. Expect exit code `2` and
   `code: "unsupported_platform"` with no state file created. This refusal is
   expected, not a bug; move the command to native Windows.

8. Run a real client launch after the restart and record whether the
   `CLIENT_STEAM_AUTH_EXHAUSTED` block clears. This is the actual recovery
   evidence; a green unit suite is not.

Do not mark the live Windows path or the Steam auth-ticket recovery as verified
until steps 1–8 have been executed and their receipts retained. The automated
test suite covers only the deterministic fake-host behavior described below.

## Automated test coverage

`scripts/tests/unit/test_steam_control.py` uses a fake Windows process table, fake
clock, fake path checker and temporary workspace. It covers:

- committed default allow-list and default values;
- defaults applied when keys are absent;
- unknown top-level and `steam_control` keys, wrong types, invalid ranges,
  duplicate paths, relative executable paths and missing/invalid JSON;
- the 120 s cooldown floor constant, a raised configured window, a refused
  cooldown that leaves the state file byte-identical, and an in-progress
  operation observed by another invocation;
- the full restart sequence, the graceful-to-force fallback, a shutdown
  survivor that blocks the launch, and a changed identity between inspection and
  shutdown;
- a second restart refused by the persisted cooldown, and an in-progress
  operation observed by another invocation;
- `start` no-op while already running (including during cooldown), real start,
  missing executable, and unconfirmed launch;
- process-identity mismatch by executable path or missing creation identity;
- `unsupported_platform` for all three commands;
- corrupt cooldown state failing closed and status returning a partial receipt
  when process inspection fails.

`scripts/tests/unit/test_runner_cli.py` verifies the `runner.py steam` wiring and exit
codes. Run them with:

```bash
python3 scripts/tests/run_all.py -v
```
