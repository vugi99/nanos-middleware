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

## Linting and Formatting

Run the same checks as `.github/workflows/ruff.yml` from this repository root. CI pins Ruff to **0.16.9**:

```bash
python3 -m pip install ruff==0.16.9
ruff check --output-format=github .
ruff format --check nanos_middleware tests scripts/standalone.py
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

Real-server and client harnesses (`server_e2e.py`, `live_e2e.py`, and `wsl_e2e.py`) are opt-in and are not discovered by the unit runner. Use them when the change requires real engine or host integration. Read their prerequisites in [README.md](README.md) and [NAT-AGENTS.md](NAT-AGENTS.md), use an isolated owned workspace, wait on deterministic signals, restore temporary configuration, and stop only the processes created for the run. Report which checks passed, which were skipped, and any live verification limits.
