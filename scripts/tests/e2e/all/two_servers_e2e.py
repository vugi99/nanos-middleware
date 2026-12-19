#!/usr/bin/env python3
"""Manual live E2E test: two servers on different ports, Config.toml swap
between two packages (`e2e-1` and `e2e-2`) without package reload, simultaneous
2-client join, and single-client reconnect to server 2.

Stages an isolated server root (never mutating the real workspace `Config.toml`
or `Packages/`) and allocates dynamic free ports by default so it cannot clash
with an already-running server on port 7777.

Intentionally has NO `test_` prefix so `run_all.py` / `unittest discover`
never picks it up. Run directly from the Nanos World Server workspace root (or
pass `--server-root`):

    python3 nanos-middleware/scripts/tests/e2e/all/two_servers_e2e.py

What this exercises:
1. Stages an isolated server root with `Packages/middleware`, `Packages/e2e-1`,
   and `Packages/e2e-2`, each probe with distinct `Shared/Index.lua` code that
   logs a unique startup line and exports `E2E_SWAP_MARKER`.
2. Server 1 starts on its allocated game/query ports with `e2e-1` in staged
   `Config.toml`; verifies both the Shared log print and server Lua probe.
3. Staged `Config.toml` is swapped in place to Server 2's game/query ports and
   `e2e-2` WITHOUT reloading packages on Server 1.
4. Server 2 starts on its allocated game/query ports via a second
   `--client-context` (verifying `configured_ports` reads `[network]`
   `query_port` instead of colliding); verifies Server 2's Shared log print +
   server Lua probe while Server 1 still runs `e2e-1`.
5. Two lightweight clients join Server 1 and Server 2 simultaneously; client
   Lua probes prove Server 1 + Client 1 run `e2e-1` while Server 2 + Client 2
   run `e2e-2`.
6. Both clients disconnect cleanly, and a single fresh client reconnects to
   Server 2, proving it receives `e2e-2`.
7. Both servers stop cleanly even on failure.
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
TESTS_DIR = THIS_DIR.parents[1]
SCRIPTS_DIR = TESTS_DIR.parent
REPO_ROOT = SCRIPTS_DIR.parent
RUNNER = SCRIPTS_DIR / "runner.py"
for _entry in (str(REPO_ROOT), str(TESTS_DIR), str(SCRIPTS_DIR), str(THIS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from runtime_e2e import _stage_engine_entries, cleanup_staged_root  # noqa: E402

from support import TEST_CONFIG_TOML, reserved_test_port  # noqa: E402

SERVER_PROBE = (
    "local names = {}; "
    "for _, p in ipairs(Server.GetPackages(true)) do "
    "names[#names+1] = p.name or p.folder or tostring(p) end; "
    'return tostring(E2E_SWAP_MARKER) .. "|" .. table.concat(names, ",")'
)

CLIENT_PROBE = (
    'return tostring(E2E_SWAP_MARKER) .. "|pid=" .. tostring(Client.GetLocalPlayer():GetID())'
)

PACKAGE_TOML_TEMPLATE = """\
[meta]
    title = "{name}"
    author = "nanos-middleware-e2e"
    version = "0.1.0"

[script]
    force_no_map_package = false
    auto_cleanup = true
    load_level_entities = false
    compatibility_version = "1.173"
    packages_requirements = []
    assets_requirements = []
    compatible_game_modes = []
"""

SHARED_INDEX_TEMPLATE = """\
local MARKER = "{marker}"
Package.Export("E2E_SWAP_MARKER", MARKER)
Console.Log("{log_line}")
"""


def _detect_server_root(explicit):
    if explicit is not None:
        return explicit.resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "Config.toml").is_file() or (cwd / "Packages").is_dir():
        return cwd
    candidate = SCRIPTS_DIR.parent.parent
    if (candidate / "Config.toml").is_file() or (candidate / "Packages").is_dir():
        return candidate
    return cwd


def _ensure_e2e_package(packages_dir, name, marker, log_line):
    """Create Packages/<name> if it does not already exist. Returns True if created."""
    pkg_dir = packages_dir / name
    if pkg_dir.exists():
        return False
    shared_dir = pkg_dir / "Shared"
    shared_dir.mkdir(parents=True, exist_ok=False)
    (pkg_dir / "Package.toml").write_text(
        PACKAGE_TOML_TEMPLATE.format(name=name), encoding="utf-8", newline="\n"
    )
    (shared_dir / "Index.lua").write_text(
        SHARED_INDEX_TEMPLATE.format(marker=marker, log_line=log_line),
        encoding="utf-8",
        newline="\n",
    )
    return True


def _build_config(*, port, query_port, package_name):
    """Build a clean 1.173.0+ Config.toml for the given port, query_port, and package."""
    config = TEST_CONFIG_TOML.replace("port = 7777", f"port = {int(port)}").replace(
        "query_port = 7778", f"query_port = {int(query_port)}"
    )
    return config.replace(
        "packages = [\n    ]",
        f'packages = ["middleware", "{package_name}"]',
    )


def _run_cli(server_root, host_dir, context, *args, check=True):
    cmd = [
        sys.executable,
        str(RUNNER),
        "--workspace",
        str(server_root),
        "--client-context",
        context,
    ]
    if host_dir is not None:
        cmd.extend(["--host-dir", str(host_dir)])
    cmd.extend(args)
    print(f"\n>>> [{context}] {' '.join(args)}", flush=True)
    proc = subprocess.run(
        cmd,
        cwd=str(server_root),
        text=True,
        capture_output=True,
    )
    if proc.stdout.strip():
        print(proc.stdout.strip(), flush=True)
    if proc.stderr.strip():
        print(f"[stderr] {proc.stderr.strip()}", flush=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}")
    return proc


def _extract_server_eval_result(reply):
    output = (reply.get("report") or {}).get("output", "")
    for line in output.splitlines():
        if "[lua_run] Result: " in line:
            return line.split("[lua_run] Result: ", 1)[1].strip()
    return output.strip()


def _extract_client_eval_outputs(reply):
    clients = (reply.get("report") or {}).get("clients") or []
    return [entry.get("output") for entry in clients if entry.get("ok")]


def _allocate_ports(port1, query_port1, port2, query_port2):
    """Allocate any unspecified game/query ports from free ephemeral UDP+TCP ports."""
    with ExitStack() as stack:
        p1 = port1 if port1 is not None else stack.enter_context(reserved_test_port(udp=True))
        q1 = query_port1 if query_port1 is not None else stack.enter_context(reserved_test_port(udp=True))
        p2 = port2 if port2 is not None else stack.enter_context(reserved_test_port(udp=True))
        q2 = query_port2 if query_port2 is not None else stack.enter_context(reserved_test_port(udp=True))
    return p1, q1, p2, q2


def _stage_root(server_root, target_dir):
    target_dir.mkdir(parents=True, exist_ok=True)
    _stage_engine_entries(server_root, target_dir)
    packages_dir = target_dir / "Packages"
    packages_dir.mkdir(exist_ok=True)
    shutil.copytree(
        server_root / "Packages" / "middleware",
        packages_dir / "middleware",
        ignore=shutil.ignore_patterns(".git", ".agents", "__pycache__"),
    )
    return packages_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-root", type=Path, default=None)
    parser.add_argument("--host-dir", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--pkg1", default="e2e-1")
    parser.add_argument("--pkg2", default="e2e-2")
    parser.add_argument("--port1", type=int, default=None)
    parser.add_argument("--query-port1", type=int, default=None)
    parser.add_argument("--port2", type=int, default=None)
    parser.add_argument("--query-port2", type=int, default=None)
    parser.add_argument("--context1", default="e2e-srv1")
    parser.add_argument("--context2", default="e2e-srv2")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument(
        "--keep-staged",
        action="store_true",
        help="Retain the staged server/ directory even when the run passes.",
    )
    args = parser.parse_args()

    server_root = _detect_server_root(args.server_root)
    if not (server_root / "Packages" / "middleware").is_dir():
        print(f"ABORT: middleware package missing in {server_root / 'Packages'}")
        return 2

    temp_dir = None
    if args.output is not None:
        output_dir = args.output.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        staged = output_dir / "server"
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="two-servers-e2e-")
        staged = Path(temp_dir.name) / "server"

    port1, query_port1, port2, query_port2 = _allocate_ports(
        args.port1, args.query_port1, args.port2, args.query_port2
    )
    marker1 = f"{args.pkg1}-shared-marker"
    marker2 = f"{args.pkg2}-shared-marker"
    log_line1 = f"[e2e-swap] Loaded {args.pkg1}: {marker1}"
    log_line2 = f"[e2e-swap] Loaded {args.pkg2}: {marker2}"

    checks = []

    def check(label, condition, detail=None):
        checks.append({"label": label, "ok": bool(condition), "detail": detail})
        status = "PASS" if condition else "FAIL"
        print(f"[{status}] {label}" + (f" ({detail})" if detail is not None else ""), flush=True)
        if not condition:
            raise AssertionError(f"Check failed: {label}: {detail}")

    report = {
        "server_root": str(server_root),
        "staged": str(staged),
        "packages": {"srv1": args.pkg1, "srv2": args.pkg2},
        "markers": {"srv1": marker1, "srv2": marker2},
        "ports": {
            "srv1": {"port": port1, "query_port": query_port1},
            "srv2": {"port": port2, "query_port": query_port2},
        },
        "checks": checks,
        "ok": False,
    }

    staged_ready = False
    try:
        packages_dir = _stage_root(server_root, staged)
        staged_ready = True
        config_path = staged / "Config.toml"

        # 0. Create e2e-1 and e2e-2 inside the staged server root.
        _ensure_e2e_package(packages_dir, args.pkg1, marker1, log_line1)
        _ensure_e2e_package(packages_dir, args.pkg2, marker2, log_line2)

        # 1. Write Config.toml for Server 1 (e2e-1) and start Server 1.
        cfg1 = _build_config(
            port=port1,
            query_port=query_port1,
            package_name=args.pkg1,
        )
        config_path.write_text(cfg1, encoding="utf-8", newline="\n")
        _run_cli(
            staged,
            args.host_dir,
            args.context1,
            "server",
            "start",
            "--offline",
            "--port",
            str(port1),
            "--timeout",
            str(args.timeout),
        )
        _run_cli(
            staged,
            args.host_dir,
            args.context1,
            "signals",
            "wait",
            "--server-ready",
            "--timeout",
            "60",
        )
        s1_logs = _run_cli(
            staged, args.host_dir, args.context1, "logs", "--target", "server", "--lines", "100"
        ).stdout
        check(
            "srv1 server log printed Shared output for e2e-1",
            log_line1 in s1_logs and log_line2 not in s1_logs,
            log_line1,
        )
        s1_before = json.loads(
            _run_cli(staged, args.host_dir, args.context1, "eval", "--json", SERVER_PROBE).stdout
        )
        s1_before_res = _extract_server_eval_result(s1_before)
        check(
            "srv1 loaded e2e-1 before Config.toml swap",
            s1_before.get("ok")
            and s1_before_res.startswith(f"{marker1}|")
            and args.pkg1 in s1_before_res.split("|", 1)[1].split(","),
            s1_before_res,
        )

        # 2. Swap Config.toml to point to e2e-2 & second ports (DO NOT reload packages on srv1).
        cfg2 = _build_config(
            port=port2,
            query_port=query_port2,
            package_name=args.pkg2,
        )
        config_path.write_text(cfg2, encoding="utf-8", newline="\n")

        _run_cli(
            staged,
            args.host_dir,
            args.context2,
            "server",
            "start",
            "--offline",
            "--port",
            str(port2),
            "--timeout",
            str(args.timeout),
        )
        _run_cli(
            staged,
            args.host_dir,
            args.context2,
            "signals",
            "wait",
            "--server-ready",
            "--timeout",
            "60",
        )

        s2_logs = _run_cli(
            staged, args.host_dir, args.context2, "logs", "--target", "server", "--lines", "100"
        ).stdout
        check(
            "srv2 server log printed Shared output for e2e-2",
            log_line2 in s2_logs and log_line1 not in s2_logs,
            log_line2,
        )

        s1_after = json.loads(
            _run_cli(staged, args.host_dir, args.context1, "eval", "--json", SERVER_PROBE).stdout
        )
        s1_after_res = _extract_server_eval_result(s1_after)
        check(
            "srv1 kept e2e-1 after Config.toml swap (no reload)",
            s1_after.get("ok")
            and s1_after_res.startswith(f"{marker1}|")
            and args.pkg1 in s1_after_res.split("|", 1)[1].split(","),
            s1_after_res,
        )

        s2_eval = json.loads(
            _run_cli(staged, args.host_dir, args.context2, "eval", "--json", SERVER_PROBE).stdout
        )
        s2_res = _extract_server_eval_result(s2_eval)
        check(
            "srv2 loaded e2e-2 on second port",
            s2_eval.get("ok")
            and s2_res.startswith(f"{marker2}|")
            and args.pkg2 in s2_res.split("|", 1)[1].split(","),
            s2_res,
        )

        # 3. Simultaneous 2-client join (1 light client per server).
        _run_cli(
            staged,
            args.host_dir,
            args.context1,
            "client",
            "start",
            "--light",
            "--count",
            "1",
            "--connect",
            f"127.0.0.1:{port1}",
        )
        _run_cli(
            staged,
            args.host_dir,
            args.context1,
            "signals",
            "wait",
            "--client-ready",
            "--count",
            "1",
            "--timeout",
            "90",
        )
        c1_eval = json.loads(
            _run_cli(
                staged, args.host_dir, args.context1, "eval", "--client", "--json", CLIENT_PROBE
            ).stdout
        )
        c1_outs = _extract_client_eval_outputs(c1_eval)
        check(
            "client 1 joined srv1 and sees e2e-1",
            c1_eval.get("ok") and any(o and o.startswith(f"{marker1}|pid=") for o in c1_outs),
            c1_outs,
        )

        _run_cli(
            staged,
            args.host_dir,
            args.context2,
            "client",
            "start",
            "--light",
            "--count",
            "1",
            "--connect",
            f"127.0.0.1:{port2}",
        )
        _run_cli(
            staged,
            args.host_dir,
            args.context2,
            "signals",
            "wait",
            "--client-ready",
            "--count",
            "1",
            "--timeout",
            "90",
        )
        c2_eval = json.loads(
            _run_cli(
                staged, args.host_dir, args.context2, "eval", "--client", "--json", CLIENT_PROBE
            ).stdout
        )
        c2_outs = _extract_client_eval_outputs(c2_eval)
        check(
            "client 2 joined srv2 simultaneously and sees e2e-2",
            c2_eval.get("ok") and any(o and o.startswith(f"{marker2}|pid=") for o in c2_outs),
            c2_outs,
        )

        c1_simul = json.loads(
            _run_cli(
                staged, args.host_dir, args.context1, "eval", "--client", "--json", CLIENT_PROBE
            ).stdout
        )
        c1_simul_outs = _extract_client_eval_outputs(c1_simul)
        check(
            "client 1 still sees e2e-1 while client 2 is connected",
            c1_simul.get("ok") and any(o and o.startswith(f"{marker1}|pid=") for o in c1_simul_outs),
            c1_simul_outs,
        )

        # 4. Single-client disconnect & reconnect to Server 2.
        _run_cli(
            staged,
            args.host_dir,
            args.context2,
            "client",
            "stop",
            "--wait-disconnected",
            "--wait-timeout",
            "30",
        )
        _run_cli(
            staged,
            args.host_dir,
            args.context1,
            "client",
            "stop",
            "--wait-disconnected",
            "--wait-timeout",
            "30",
        )
        _run_cli(
            staged,
            args.host_dir,
            args.context2,
            "client",
            "start",
            "--light",
            "--count",
            "1",
            "--connect",
            f"127.0.0.1:{port2}",
        )
        _run_cli(
            staged,
            args.host_dir,
            args.context2,
            "signals",
            "wait",
            "--client-ready",
            "--count",
            "1",
            "--timeout",
            "90",
        )
        c2_reconnect = json.loads(
            _run_cli(
                staged, args.host_dir, args.context2, "eval", "--client", "--json", CLIENT_PROBE
            ).stdout
        )
        c2_reconnect_outs = _extract_client_eval_outputs(c2_reconnect)
        check(
            "single client reconnected to srv2 and sees e2e-2",
            c2_reconnect.get("ok")
            and any(o and o.startswith(f"{marker2}|pid=") for o in c2_reconnect_outs),
            c2_reconnect_outs,
        )

        report["ok"] = True
    except Exception as exc:
        report["error"] = str(exc)
        print(f"\nFAIL: {exc}", file=sys.stderr, flush=True)
    finally:
        print("\n=== CLEANUP ===", flush=True)
        cleanup = {}
        if staged_ready:
            for ctx in (args.context2, args.context1):
                c_stop = _run_cli(
                    staged,
                    args.host_dir,
                    ctx,
                    "client",
                    "stop",
                    "--wait-disconnected",
                    "--wait-timeout",
                    "30",
                    check=False,
                )
                s_stop = _run_cli(
                    staged,
                    args.host_dir,
                    ctx,
                    "server",
                    "stop",
                    check=False,
                )
                cleanup[ctx] = {
                    "client_stop_rc": c_stop.returncode,
                    "server_stop_rc": s_stop.returncode,
                }
        report["cleanup"] = cleanup
        if any(
            rc != 0
            for item in cleanup.values()
            for rc in item.values()
        ):
            report["ok"] = False
        if staged_ready and args.output is not None:
            try:
                cleanup["staged"] = cleanup_staged_root(
                    staged,
                    output_dir,
                    passed=report["ok"],
                    keep_staged=args.keep_staged,
                )
            except Exception as exc:
                cleanup["staged"] = {"removed": False, "error": f"{type(exc).__name__}: {exc}"}
        if args.output is not None:
            args.output.mkdir(parents=True, exist_ok=True)
            (args.output / "report.json").write_text(
                json.dumps(report, indent=2) + "\n", encoding="utf-8"
            )
            print(f"Report written to {args.output / 'report.json'}", flush=True)
        if temp_dir is not None:
            temp_dir.cleanup()

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
