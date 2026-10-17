# Issue 61 validation

Isolated live-gate staging links the operator `Assets/` library instead of
recursively copying it. POSIX keeps its existing directory symlink; native
Windows now creates an NTFS junction with `cmd.exe /d /c mklink /J`, which does
not require administrator rights or Developer Mode. Engine binaries and
libraries plus `middleware`/`collider` package scripts are staged as before.

## Behavior covered

`scripts/tests/runtime_e2e.py`:

- `stage_assets()` links `Assets/` and records the mode in
  `<output>/staged-session.json`; an absent directory stages no asset entry.
- A link failure raises `ASSET_LINK_FAILED` naming the mechanism, the underlying
  diagnostic and the `--copy-assets` remedy. There is no silent copy fallback.
- `--copy-assets` is the explicit, slow copy opt-in.
- Staging failure rolls back only `<output>/server`, unlinking links rather than
  traversing them.
- `--prune-staged` removes only `<output>/server` plus the ownership marker;
  `report.json` and runtime logs remain. Prune refuses a missing or tampered
  marker and a linked root.

`scripts/tests/test_runtime_e2e.py` adds temporary-tree coverage for linked
staging, the platform mechanism, engine/package staging, explicit copy opt-in,
asset-free roots, link failure without copying, later-failure rollback,
non-directory asset refusal, safe prune/rollback, an adversarial replaced asset
link, and the `mklink /J` command and failure diagnostics. Gate wiring tests
verify the copy opt-in and prune cleanup entries.

Only `runtime_e2e.py` staged a private server root with assets. `live_e2e.py`
and `server_e2e.py` run in place and swap `Config.toml` temporarily without
copying assets; `wsl_e2e.py` delegates session roots to
`nanos-session-manager`, whose independent asset copy is session-manager issue
#37.

## Staging evidence

Measured on this checkout (2026-10-17): `Assets/` is 24,161 bytes with 7 entries
(4 of them files). In the temporary-tree fixture the default staged
`Assets` passes `os.path.samefile` with the operator directory, a
`shutil.copytree` spy observes no destination named `Assets`, and the marker
records `{"mode": "link", "copy_assets": false}`. The explicit opt-in records
`copy` and produces a distinct copy.

This is correctness/storage evidence for the staging path, not a claimed byte
saving for a different operator library: the linked entry adds no copied asset
bytes and resolves the existing files. Larger libraries are the motivation, and
their savings depend on their size.

## Verification

Linux/WSL2 (`6.18.54.1-microsoft-standard-WSL2`), Python 3.13.5, Ruff 0.16.9,
2026-10-17:

- `python3 scripts/tests/run_all.py -v`: 734 tests, OK, 5 skips (the existing
  native-Windows-only bridge/recovery and Windows command-line parser suites).
- `ruff check --output-format=github .`: passed.
- `ruff format --check nanos_middleware tests scripts/standalone.py`: 35 files
  already formatted.
- `git diff --check`: clean.

The Windows junction command, success verification and failure diagnostics are
covered by unit tests with a mocked process here. Real junction creation was not
exercised on this Linux host.

## Residual gate: native Windows live gate with linked assets (not run)

The real server/client/shared gate was not run from this delegated WSL2 context:
there is no authenticated Windows bridge and no client/engine invocation in this
sandbox. Do not claim the live gate. Run it from one retained native Windows
invocation with a new output directory:

```powershell
python3 nanos-middleware\scripts\tests\runtime_e2e.py `
  --server-root C:\absolute\operator-server `
  --output C:\absolute\operator-server\.logs\live-gate-<unique-run>
```

Omit `--host-dir` on native Windows. Require in `report.json`:

- `staging.assets.mode == "link"` and `staging.platform == "win32"`.
- The staged `Assets` path is a junction (`Get-Item <output>\server\Assets |
  Select-Object LinkType, Target` reports `LinkType: Junction`).
- Authenticated Windows snapshot and installation preflight, server IPC, real
  client readiness, shared Lua on server and client, middleware suites, fresh
  reload readiness, and the post-reload client round trip.
- Every owned cleanup check passes.

Then confirm prune behavior separately by re-running with `--prune-staged` on a
new output: `<output>\server` is removed, `report.json` and runtime logs remain,
and the operator's `Assets/` directory is unchanged. If junction creation fails
(for example the output root is on a network share), the gate must fail with
`ASSET_LINK_FAILED`; a successful copied `Assets/` would be a regression.

The equivalent Linux/WSL real gate with `--host-dir` was also not run in this
delegated context and remains unverified.
