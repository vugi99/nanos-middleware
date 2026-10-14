# Host recovery and CI corrections — 2026-10-14

The operator bridge had a stale heartbeat from October 13. An authorized host
invocation of `runner.py host start --repair-stale` restored it. Authenticated
Windows process inspection and the complete live gate then succeeded. The bridge
remained available after the launcher and live gate exited.

WSL booted at 09:09 on October 14; Windows last booted on October 12. The old
host log contained an October 7 heartbeat failure, with no diagnostic for this
outage. The recovered bridge belongs to a Windows job. A disposable process
probe showed that job breakaway is refused with WinError 5. These observations
do not establish why the previous bridge exited, or prove that detached flags
provide durability across WSL shutdown. This recovery is not a verified permanent
fix for bridge disappearance.

CI failures were independent of bridge availability:

- [Ubuntu unit run](https://github.com/vugi99/nanos-middleware/actions/runs/38477527118):
  a zero-second completion-file wait asserted that asynchronous stub output was
  already logged. Give that diagnostic check one second; it still must fail
  because the existing completion file is unchanged, include fresh output and
  exclude the previous command's output.
- [Server E2E run](https://github.com/vugi99/nanos-middleware/actions/runs/38477527039):
  chat waited for a `CONSOLE:` line, which pattern waits intentionally exclude.
  Send chat and wait for the following `players` response as an ordered console
  barrier. Preserve delivery failures and separately check the chat marker.
- The same E2E run expected an active ownership record after verified teardown.
  Check its retirement and the exact stopped run in `runtime_last_server.json`.

Validation:

- Linux unit/sandbox suite: 515 tests, successful, two native Windows skips.
- Native Windows unit/sandbox suite: 515 tests, successful, 84 platform skips.
- Ruff 0.16.9 lint, configured formatting scope and `git diff --check`: successful.
- Corrected real server E2E: all checks successful, including chat, archived
  ownership and command-channel cleanup, in a private staged server workspace.
- Complete real server/client/shared gate: passed, including 101 middleware
  assertions (84 server, 17 client), fresh reload readiness, shared Lua round trips
  and confirmed client/server cleanup.

Operator-local live evidence is retained at
`.logs/live-gate-host-ci-20261014-before/report.json`, with its runtime logs and
staged server. The corrected server E2E log is under
`.logs/server-e2e-ci-20261014/server/.logs/standalone/`.
