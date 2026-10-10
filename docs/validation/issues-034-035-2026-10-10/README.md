# Issues 34 and 35: implementation and live validation

Python runner changes are in `nanos-middleware`; execution-side changes are in
`Packages/middleware`. Neither change uses NAT workflow records.

- `eval --package` / `-p` reaches the correlated server or client request.
  Evaluation reads and writes the selected package globals. Native loaders still
  resolve from their caller's package, so the proxy explicitly resolves target
  side, Shared and root paths before package-qualified loading. Missing packages
  fail with `PACKAGE_NOT_LOADED`. Default execution stays in middleware.
- `server start --memory-cgroup-root PATH --require-cgroup` reaches the runtime
  launch helper. Context and per-launch API settings are supported. A disposable
  child probes actual cgroup migration before the engine starts. Explicit
  unusable roots warn and fall back; strict mode refuses launch. Status and
  terminal records include kernel usage/peak and the backend.
- Python suite: 440 tests, 2 skips, no failures (`python-tests.log`). Ruff passed.
  Lua lint passed for 22 files. Live EvalTests: 12 passes, no failures.
- Kernel containment was independently verified with a disposable 32 MiB tree:
  over-budget allocation killed the group, emptied it and preserved the external
  controller (`cgroup-probe.json`). No peer game session was stopped.

## Collider measurements

A separate server root at `.logs/cgroup-collider-validation`, ports 7810/7811,
loads api-lib, middleware, collider and collider-external. Original Config.toml
was preserved. No game clients were started. Binary hash, package HEADs, exact
configuration, `/proc` status/smaps snapshots, GC responses and terminal runtime
records are retained in the JSON captures. Full-suite reports are copied here.

| Workload | Result | Largest checkpoint RSS | Kernel charged peak |
| --- | --- | --- | --- |
| Focused PTestIsolationTests | 33 passes, 0 errors | 88.84 MiB | included in normal process |
| Normal full Collider, 3 repetitions | 276 passes, 0 errors, 7 skips per run | 91.34 MiB | 46.30 MiB |
| Isolated full Collider, fresh process, 3 repetitions | 272 passes, 4 errors, 7 skips per run | 90.58 MiB | 43.63 MiB |

Every game run used `memory.max=268435456`, swap disabled, and group OOM enabled.
Successful game runs recorded zero memory-limit hits and zero OOM events.
The normal process ran focused tests before its full-suite repetitions, so it
is not a perfectly matched fresh control for the isolated process.

Normal post-GC Lua heap was about 1.78 MiB across the three full runs. Isolated
post-GC heap grew from 2.02 to 2.31 to 2.56 MiB. Three repetitions establish a
bounded observation window, not a plateau or native leak attribution.

The four isolated errors include SpyTests' facade interception assertion,
FileExistsTests' native exception check, and two BarrierTests release assertions.
The retained reports and server logs contain the exact details; Collider source
was not changed in this work. Initial isolated run stopped on `outcome=failed`;
the separate repeated capture explicitly records failed outcomes.

Kernel cgroup charge and RSS are different quantities: file pages charged to
another cgroup can be resident in this process. `/proc` VmHWM in this WSL kernel
tracked current RSS and even decreased between checkpoints, so it is not relied
on as proof of an instantaneous RSS peak. Task 044's hard containment gate is
now available. Task 051's focused/full normal functionality is green, but a
strict instantaneous RSS acceptance claim needs a trustworthy peak RSS measure.
These captures do not close task 044's full attribution investigation.

## Reusing the delegated host setup

The lightweight `nanos-collider-memory.service` remains running as the delegation
anchor. Its root is:

```
/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/nanos-collider-memory.service
```

The service's sleep process is in its `anchor` subgroup and `+memory` is enabled
for children. Only this service subtree was configured. The setup is temporary
and must be recreated after stopping the service or restarting WSL.

Launch server operations through a user service in an allowed host execution
context. The outer `/non-systemd` context cannot migrate across the root-owned
common ancestor. The sandbox cgroup mount is read-only. A writable child alone
therefore does not establish containment; strict preflight detects both cases.

For a persistent runner with file requests (substitute an isolated workspace and
unique request/response filenames when sharing this setup):

```bash
systemd-run --user --unit=nanos-collider-session --property=Type=exec \
  /usr/bin/python3 /home/alexa/nanos/paserver/nanos-middleware/scripts/runner.py \
  --workspace /home/alexa/nanos/paserver/.logs/cgroup-collider-validation session \
  --request-file .logs/cgroup-requests.jsonl --response-file .logs/cgroup-responses.jsonl
```

Append requests inside that workspace after the response stream reports ready:

```json
{"id":"start-1","argv":["server","start","--offline","--port","7810","--timeout","600","--max-memory-mb","256","--memory-cgroup-root","/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/nanos-collider-memory.service","--require-cgroup"]}
{"id":"ready-1","argv":["signals","wait","--server-ready","--timeout","40"]}
{"id":"eval-1","argv":["eval","--package","collider","return Package.GetName()"]}
```

Inspect each matching result before sending dependent commands. Check backend
`cgroup-v2`, then run the desired Collider commands through the same session.
Stop the owned server with a `server stop` request before `session-close`.
Do not stop the delegated anchor while a game server uses one of its children.
When no tests need it, remove the temporary delegation with:

```bash
systemctl --user stop nanos-collider-memory.service
```

`systemd-run --wait` / `--pipe` required the absent user D-Bus socket here.
Default transient-service launch worked through the private manager socket;
results were collected from files. All test game servers have been stopped.
