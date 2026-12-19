# Agent Guidance for nanos-middleware

This file governs development in the `nanos-middleware` repository. Read [NAT-AGENTS.md](NAT-AGENTS.md) before controlling game servers or clients through the middleware. It contains runtime operations and NAT integration guidance; this repository is a Python tool, and NAT package planning and record workflows do not apply to repository development.

## Stack and Layout

- **Python 3.11+**, with the standard library as the runtime dependency. Packaging uses setuptools through `pyproject.toml`.
- **`nanos_middleware/`**: Reusable `Runtime` and `RuntimeContext` API, ownership tracking, authenticated IPC, command reports, platform adapters, and memory containment.
- **`scripts/runner.py`**: CLI entry point. `scripts/standalone.py` adapts the CLI to the reusable runtime; the other scripts provide server, client, signals, logs, WebUI, and Windows host operations.
- **Linux, WSL, and native Windows** are supported execution environments. Windows process inspection and host operations use PowerShell and platform APIs; POSIX process and socket behavior needs separate handling.
- **`scripts/tests/` and `tests/`**: Standard-library `unittest` suites, temporary workspace fixtures, and opt-in live harnesses. `scripts/tests/run_all.py` discovers both unit-test directories.
- **Markdown**: Public behavior belongs in `README.md` and `docs/`. Runtime instructions belong in `NAT-AGENTS.md`.
- **Lua execution bridge**: The separate `Packages/middleware` repository supplies in-game command handling. Protocol changes may require coordinated Python and Lua changes; keep the repositories and their checks distinct.

## Change Rules

- Preserve CLI arguments, public Python APIs, state ownership, and structured error/report contracts unless the task explicitly changes them. Update documentation and regression coverage when behavior changes.
- Keep Python 3.11 compatibility. Prefer the standard library; do not add dependencies without a concrete need.
- Keep reusable runtime code independent of the caller's working directory. Use explicit runtime contexts and retain identity checks when launching, inspecting, or stopping processes.
- Preserve private IPC authentication, bounded requests, command correlation, and uncertain-delivery reporting. Never infer process ownership from a PID or executable name alone.
- Keep process-tree memory enforcement distinct from sampled RSS monitoring. Strict cgroup requests must fail before launching the game when containment cannot be established.
- Write repository content and comments in English. Keep changes scoped to the requested behavior and preserve unrelated user edits.
- **Nanos World engine support**: Drop support for older Nanos World versions (they cannot be downloaded anymore). Target only the current engine schema and behavior (such as `[network]` `port`/`query_port` and `--query_port`) and do not add or retain legacy engine fallbacks.
- **Evidence and validation logs**: Do not commit validation logs, crash reports, or evidence files containing server/client IP addresses (public or private LAN/WSL IPs) or raw native Unreal client logs (`NanosWorld.log`, `NanosWorldCore*.log`). Steam IDs and Nanos account UUIDs are acceptable. Run `nanos-agent-tools/scripts/nat-evidence-anonymize.py` (or redact IPs to `<REDACTED_IP>`) before committing any validation capture under `docs/validation/`.

## Linting and Formatting

Run the same checks as `.github/workflows/ruff.yml` from this repository root. CI pins Ruff to **0.17.7**:

```bash
python3 -m pip install ruff==0.17.7
ruff check --output-format=github .
ruff format --check nanos_middleware tests scripts/standalone.py scripts/steam_control.py
```

`pyproject.toml` sets the Python target to 3.11 and enables Ruff's E, F, and I rules, with E501 disabled. Follow its import ordering, including the test `support` bootstrap. Lint and formatting are separate checks; passing `ruff check` does not establish that formatting passes.

Apply formatting to changed files within the configured formatting scope:

```bash
ruff format <changed-files>
```

Avoid formatting unrelated legacy scripts. Run `git diff --check` before finishing. The repository currently has no configured Markdown linter.

## Test Rules

When Python behavior or tests change, run the complete unit and sandbox suite from the repository root:

```bash
python3 scripts/tests/run_all.py -v
```

This is the CI entry point and requires no Nanos binaries. Tests run in fresh temporary workspaces; do not let them inspect or mutate the real workspace's `.logs/` or configuration. Keep CLI fixtures based on `SandboxTestCase` and use `reserved_test_port` for test ports. Game and query ports must be usable by both UDP and TCP because Windows exclusion ranges can differ. Mock unrelated host operations and preserve cleanup on failure.

Add focused regression coverage for behavioral fixes. Test both successful and refused operations when changing ownership, IPC, memory enforcement, or recovery. Keep platform skips explicit and justified. CI runs the suite on Ubuntu and Windows; verify platform-sensitive changes on both when available and report any unverified platform.

## Required Live Gate

After changing middleware code, tests, runtime instructions or startup workflows, run the real server/client/shared gate as well as the unit and lint checks. Unit tests and a server-only run cannot satisfy this requirement. Documentation-only edits outside runtime instructions may omit it with an explicit explanation.

```bash
python3 scripts/tests/e2e/all/runtime_e2e.py --server-root /absolute/operator-server \
  --host-dir /absolute/operator-server/.logs/windows-host \
  --output /absolute/operator-server/.logs/live-gate-<unique-run>
```

Run from one retained host invocation. The output directory must be new; the gate stages private packages/configuration and uses explicit runtime ownership. Require every check and owned cleanup to pass in `report.json`: authenticated Windows snapshot and installation preflight, server IPC, real client readiness, shared Lua on server and client, middleware suites, fresh reload readiness and a post-reload client round trip. Keep the report and runtime logs as evidence and link them in the final response.

In WSL, first run `runner.py --workspace <operator-server> host status` and verify an authenticated snapshot through the gate. A heartbeat alone is insufficient. If unavailable, run `host start --repair-stale` from an allowed operator host context, then retry with the explicit `--host-dir`. `UtilBindVsockAnyPort` means the caller cannot bootstrap Windows interoperability; repeating bootstrap inside that sandbox or changing the Linux server launch route cannot repair it. Use the available host execution route. Never fall back to direct interop when an explicit bridge fails.

For sandboxed agent work, use the retained session/handoff route, durable host fallback or manager-owned host route described in `NAT-AGENTS.md`; do not launch a detached standalone server across disposable tool contexts. Native local CLI startup remains supported. Never adopt or stop an unowned runtime.

A failed or unavailable bridge, missing client, failed readiness, failed round trip or uncertain cleanup makes live verification **incomplete**. Continue independent fixes and attempt recovery, but do not mark the change fully verified or claim completion of client/shared checks. Report the exact failure and outstanding checks. On native Windows, omit `--host-dir` and verify native process handling; report any platform that was not exercised.

The narrower `server_e2e.py` and `live_e2e.py` harnesses remain useful for targeted lifecycle diagnosis and CI. `wsl_e2e.py` adds the optional two-runtime session-manager matrix; it is not a prerequisite for the standalone gate.
