# Command Waits and Terminal Outcomes

### Waiting for Collider PTEST suites

Collider suites can deliberately load invalid Lua fixtures to verify compile-error handling. The runner normally treats a native Lua compile error in the server log as a command failure and stops waiting, even when the suite is expected to continue and report its result. Add `--no-fail-fast` when waiting for a suite that includes these fixtures. This keeps the wait active through fixture compile errors; server exits, memory failures, and timeouts still fail.

For PTEST, use a unique session ID and wait for the matching root-suite completion marker. Require `outcome=complete` so a failed, timed-out, or incomplete test run returns a nonzero exit status:

```bash
SESSION_ID="collider-$(date +%s)"
python3 nanos-middleware/scripts/runner.py exec \
  "collider ptest collider --session-id ${SESSION_ID}" \
  --wait-for "PTEST_SESSION_FINISH id=${SESSION_ID}" \
  --require-outcome complete --no-fail-fast --timeout 600
```

The same flags are available on `server exec`. Prefer the exact `PTEST_SESSION_FINISH` marker over a generic `Summary:` match, which may come from a nested fixture or child suite before the root suite has finished.

`server start` records an owned process identity and returns a nonzero status on an observed launch failure. If the engine exits during startup or a readiness wait, diagnostics include its recorded exit code when available and a bounded tail of the owned server log; helper startup failures also include the helper log tail. Runtime state and logs are retained for diagnosis. Use `signals wait --server-ready --timeout 120` before runtime commands; launch acknowledgment alone does not establish readiness. `server stop --kill` immediately stops only the verified owned engine and checks helper/group cleanup.

> **Client logs (single-client only, last resort).** `logs --target client` exists but is a last resort: Unreal Engine buffers client log output in memory, files are frequently 0 bytes/incomplete while a client runs, and reading does not work for multiple clients. A graceful `client stop` forces a flush, so a **single** client's log is usually complete after `client stop` (force-kill still loses output). These files are one machine-global Unreal directory, so every client-target read is labelled `attribution: unqualified_global` / `per_client_evidence: false` and must never be presented as one client's evidence. NUL padding left by a rotation or crash is removed and reported rather than returned as data.

### Command waits and terminal outcomes

`exec` and `server exec` normally abort waits on observed Lua compile errors.
Use `--no-fail-fast` when a suite intentionally loads invalid syntax fixtures.
Process exits, memory limits and wait timeouts still fail the command.

For structured terminal markers, `--require-outcome VALUE` requires exactly one
`outcome=VALUE` field on the matched log line. A different, missing, unknown or
duplicate outcome returns exit code 1 and prints the command output and matched
marker. This option requires `--wait-for`; command echoes cannot satisfy it.
Two structured forms are accepted and neither depends on JSON key order: an
attribute field (`outcome=complete`) and a JSON field (`"outcome":"complete"`,
as emitted by `COLLIDER_FOCUSED_RESULT`). When a matched line carries no outcome
token at all, the command fails with a hint explaining that `--require-outcome`
is only for structured markers such as `PTEST_SESSION_FINISH`. Focused
single-test runs such as `collider testfile` or `collider testdir` finish with
unstructured summary lines (e.g. `Summary: ...`) without an outcome token; wait
for their normal summary marker without `--require-outcome`. Use a
session-specific marker so an unrelated suite cannot satisfy the wait. Generic
`--wait-for` retains its pattern-appearance semantics when this option is
omitted. The pattern is a **case-insensitive literal substring, not a regular
expression**, and it is matched only against lines written after the command's
own dispatch checkpoint.

Console and diagnostic source echo is never eligible for a pattern wait. The
excluded frames are the native console echo (`CONSOLE: '...'`), the middleware
diagnostic echo (`Executing: <source>`, `[client_lua_run] Executing local client
code: <source>`), and `[echo]` — including relayed client frames
(`[clogs-bridge] ... Scripting [<player>] ...`) and the unstamped continuation
lines of a multiline chunk. Completion JSON (`COMMAND_END <id> {...}`) is
protocol data: it never satisfies an ordinary marker wait, and a pattern that
pins a request id is satisfied only by that request's own frame. Because the
match is literal, text that disagrees with the log — a missing `side=`, a JSON
fragment that assumes a key order, or a typo — waits for the full timeout. On
timeout the error prints the pattern, the literal-match semantics and, when a
checkpoint was supplied, the closest lines from the command era so the near miss
is visible without extending the timeout.

`exec`, `server exec` and the eval forms accept `--json` and `--out PATH`.
Failures print a bounded human summary (pattern, command, run/request identity,
log path, checkpoint, truncation, closest lines and an output tail), while
`--json` prints one machine-readable reply and `--out PATH` saves the complete
reply including the full bounded `command_context`. The same fields are
attributes on the raised Runtime exception (`error.output`, `error.log_path`,
`error.run_id`, `error.request_id`, `error.checkpoint`,
`error.truncated_before`, `error.closest_lines`, `error.matched_line` and
`error.code`) as well as the backwards-compatible `error.command_context`; do not
decode the JSON suffix of `error.message`. A correlated command that completed
without emitting the requested marker is still a timeout, with
`command_completed_without_marker=true` and
`diagnosis=command_completed_without_marker`. A timeout whose literal only
appeared in excluded echo/source lines reports `diagnosis=source_echo_only`.

```sh
# Structured test session wait: requires outcome=complete
python3 nanos-middleware/scripts/runner.py exec "collider ptest collider" \
  --wait-for "PTEST_SESSION_FINISH id=<session-id>" \
  --no-fail-fast --require-outcome complete --timeout 120

# Focused single-test wait: unstructured summary marker without --require-outcome
python3 nanos-middleware/scripts/runner.py exec "collider testfile Packages/my-package/Tests/Unit/Test_Feature.lua" \
  --wait-for "Summary:" --timeout 60
```

The API equivalents are `Runtime.wait("pattern", pattern=marker,
fail_fast=False, required_outcome="complete")` and
`Runtime.execute_report(command, wait_for=marker, fail_fast=False,
required_outcome="complete")`. Use the command's returned cursor for fresh waits.
For unstructured summary waits in Python, call `Runtime.wait("pattern", pattern="Summary:", timeout=60)`
or `Runtime.execute_report(command, wait_for="Summary:")` without `required_outcome`.
A successful pattern wait returns `matched_line`, `matched_raw_line`,
`matched_line_index`, `matched_line_count`, `scanned_lines`,
`excluded_echo_lines`, `echo_match_lines`, `wait_semantics`, `wait_window`,
`checkpoint`, `run_id`, `pattern`, `request_id`, `command`, `transport` and a
consolidated `wait_provenance` mapping. `wait_window` is `post-dispatch` when a
cursor was supplied and `retained-history` otherwise; a retained-history wait is
not anchored to a command checkpoint and can match an older marker, so always
pass the cursor returned by the dispatch. `execute_report` additionally returns
`completion` with the matched `COMMAND_END` frame, its checkpoint and `run_id`,
plus top-level `request_id` and `transport`. Because matching is literal, a
report filename containing a bare run ID is an ordinary match; inspect
`matched_line`/`wait_provenance` to see that the selected marker was a filename
or another nested invocation rather than terminal output.
