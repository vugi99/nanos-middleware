#!/usr/bin/env python3
"""Opt-in WSL matrix using two private manager-owned runtimes and Windows clients.

Requires nanos-session-manager and an already running durable Windows host.
No shared Config.toml, standalone state, global cache clearing or name-based kills.
All runtime roots, checkpoints and cleanup evidence are retained under --output.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
TESTS_DIR = THIS_DIR.parents[1]
REPO_ROOT = TESTS_DIR.parents[1]
for _entry in (str(REPO_ROOT), str(TESTS_DIR), str(THIS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from runtime_e2e import cleanup_staged_root  # noqa: E402

from support import TEST_CONFIG_TOML  # noqa: E402
from nanos_middleware import Runtime, RuntimeContext  # noqa: E402


def run(args):
    from nanos_session_manager.adapter import MiddlewareAdapter
    from nanos_session_manager.core import Manager
    from nanos_session_manager.errors import SessionError
    from nanos_session_manager.staging import digest

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    report = {"checks": [], "cleanup": [], "status": "running"}
    manager = None
    sessions = []
    session_roots = []
    runtimes = []
    sources = {
        "middleware": args.middleware_source.resolve(),
        "collider": args.collider_source.resolve(),
    }
    original = {name: digest(path) for name, path in sources.items()}
    report["sources"] = {}
    for name, path in sources.items():
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=False)
        report["sources"][name] = {"path": str(path), "content": original[name],
                                   "revision": revision.stdout.strip() if revision.returncode == 0 else None}
    runtime_root = REPO_ROOT
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=runtime_root, capture_output=True, text=True, check=False)
    report["middleware_runtime"] = {"path": str(runtime_root), "content": digest(runtime_root),
                                    "revision": revision.stdout.strip() if revision.returncode == 0 else None}
    config = args.server_root / "Config.toml"
    config_digest = hashlib.sha256(config.read_bytes()).hexdigest()

    def check(name, condition, detail=None):
        report["checks"].append({"name": name, "ok": bool(condition), "detail": detail})
        print(f"[{'PASS' if condition else 'FAIL'}] {name}", flush=True)
        if not condition:
            raise AssertionError(name)

    def factory(root):
        runtime = Runtime(
            RuntimeContext(root, root / ".runtime", windows_host_dir=args.host_dir)
        )
        runtimes.append(runtime)
        return MiddlewareAdapter(runtime, __import__("nanos_middleware").RuntimeError)

    try:
        preflight = Runtime(
            RuntimeContext(
                args.server_root, output / "preflight", windows_host_dir=args.host_dir
            )
        )
        snapshot = preflight._windows_snapshot()
        check("Windows host inspection available", isinstance(snapshot, dict))
        report["existing_windows_game_processes"] = [
            {"pid": p["pid"], "identity": p.get("identity")}
            for p in snapshot.values()
            if "nanosworld" in (p.get("executable") or "").lower()
            or "nanosworld" in (p.get("name") or "").lower()
        ]
        if args.require_blocked_interop:
            try:
                direct = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-Command", "exit 0"],
                    capture_output=True,
                    timeout=10,
                )
                blocked = direct.returncode != 0
            except (OSError, subprocess.TimeoutExpired):
                blocked = True
            check("direct interop blocked; bridge remains usable", blocked)
        private_config = output / "Config.toml"
        template = TEST_CONFIG_TOML.replace(
            "packages = [\n    ]", 'packages = ["middleware", "collider"]'
        )
        private_config.write_text(template)
        manager = Manager(
            output / "manager",
            args.server_root,
            [output, *sources.values()],
            runtime_factory=factory,
            max_servers=2,
            max_clients=2,
        )
        selections = {
            name: {"path": str(path), "mode": "snapshot"}
            for name, path in sources.items()
        }
        for label in ("a", "b"):
            session = manager.create(
                label, str(private_config), selections, workspace_id="wsl-live-" + label
            )
            sessions.append((label, session["id"]))
            session_roots.append((label, Path(session["root"])))
            required_fixture = Path(session["root"]) / "Packages/middleware/Shared/NATInvalid.lua"
            required_fixture.write_text("return )\n")
            manager.start(
                label,
                session["id"],
                timeout=60,
                max_memory_mb=256 if label == "a" else None,
            )
            runtime = manager._runtime(manager.store.get(session["id"], label)).runtime
            check(
                label + " memory budget active",
                runtime.owned_server()["max_memory_mb"]
                == (256 if label == "a" else 1024),
                runtime.owned_server()["memory"],
            )
            manager.clients_start(label, session["id"], timeout=90)
            check(label + " ready client retained", len(runtime.owned_clients()) == 1)
            for command in (
                'lua_run return "quoted value", "é", 7',
                'lua_run local x = "first\\nsecond"\nreturn x',
                'client_lua_run all return "client-' + label + '"',
                'lua_run return Package.LoadFile("middleware/Shared/ManagerBuild.lua")()',
                'lua_run return Package.Require("middleware/Shared/ManagerBuild.lua")',
                'client_lua_run all return Package.Require("middleware/Shared/ManagerBuild.lua")',
            ):
                result = manager.execute(label, session["id"], command, timeout=15)
                check(
                    label + " correlated Lua success",
                    result["status"] == "completed",
                    result["report"],
                )
            for command in (
                "lua_run return )",
                "lua_run error('owned failure')",
                "client_lua_run all return )",
                'lua_run return Package.Require("middleware/Shared/NATInvalid.lua")',
                'client_lua_run all return Package.Require("middleware/Shared/NATInvalid.lua")',
            ):
                started = time.monotonic()
                result = manager.execute(
                    label, session["id"], command, wait_for="never-success", timeout=15
                )
                elapsed = time.monotonic() - started
                check(
                    label + " failed evaluation skips success wait",
                    result["status"] == "failed" and elapsed < 5,
                    {"elapsed": elapsed, "report": result["report"]},
                )
            required_fixture.unlink()
            suite = manager.execute(
                label,
                session["id"],
                "collider ptest middleware",
                wait_for="Testing Session Finished",
                timeout=60,
            )
            check(
                label + " middleware server/client suites",
                "0 errors" in suite["output"] and "Summary:" in suite["output"],
                suite["output"][-6000:],
            )
            reloaded = manager.reload(label, session["id"], timeout=60)
            check(
                label + " fresh reload verification",
                reloaded.get("server_reload") == "observed"
                and reloaded.get("client_readiness") == "observed"
                and reloaded.get("player_builds") == "observed"
                and reloaded.get("build_verification") == "unattributed",
                reloaded,
            )
            result = manager.execute(
                label,
                session["id"],
                'client_lua_run all return "after-reload-' + label + '"',
                timeout=15,
            )
            check(
                label + " post-reload client round trip",
                result["status"] == "completed",
                result["report"],
            )
        check(
            "independent server identities",
            runtimes[0].owned_server()["run_id"]
            != runtimes[1].owned_server()["run_id"],
        )
        label, sid = sessions[0]
        manager.clients_stop(label, sid)
        check(
            "first client tree dead without affecting peer",
            not runtimes[0].owned_clients()
            and runtimes[1].process_status(runtimes[1].owned_clients()[0]) == "alive",
        )
        # Allocation is deliberately bounded to 320 MiB, below a global OOM stress.
        try:
            manager.execute(
                label,
                sid,
                "lua_run _MemoryProbe = {}; for i=1,40 do _MemoryProbe[i]=string.rep('x',8*1024*1024) end",
                timeout=15,
            )
            raise AssertionError("memory guard did not fire")
        except SessionError as error:
            check(
                "runaway returns memory-specific failure",
                error.code == "server_memory_limit_exceeded",
                error.as_dict(),
            )
        peer_label, peer_id = sessions[1]
        result = manager.execute(
            peer_label, peer_id, 'lua_run return "peer-survived"', timeout=15
        )
        check("peer survives memory termination", result["status"] == "completed")
        report["status"] = "passed"
    except Exception as error:
        report["status"] = "failed"
        report["failure"] = {"type": type(error).__name__, "message": str(error)}
        print("LIVE FAILURE: " + str(error), flush=True)
    finally:
        if manager:
            for label, sid in reversed(sessions):
                try:
                    cleanup_deadline = time.monotonic() + 15
                    while True:
                        try:
                            manager.close(label, sid)
                            break
                        except SessionError as error:
                            if "CLIENT_CHILD_EXIT_PENDING" not in str(error) or time.monotonic() >= cleanup_deadline:
                                raise
                            # Retry only the exact saved live identity; stop_clients
                            # waits for its exit and never force-kills a system child.
                    record = manager.store.get(sid, label)
                    dead = (
                        record["state"] == "closed"
                        and not record["clients"]
                        and not record.get("client_reservations")
                        and record["server"] is None
                    )
                    report["cleanup"].append({"session": sid, "closed": dead})
                    if not dead:
                        report["status"] = "failed"
                except Exception as error:
                    report["cleanup"].append(
                        {"session": sid, "closed": False, "error": str(error)}
                    )
                    report["status"] = "failed"
        immutable = hashlib.sha256(
            config.read_bytes()
        ).hexdigest() == config_digest and all(
            digest(path) == original[name] for name, path in sources.items()
        )
        report["shared_sources_unchanged"] = immutable
        if not immutable:
            report["status"] = "failed"
        for label, staged_root in reversed(session_roots):
            if staged_root.exists():
                try:
                    pruned = cleanup_staged_root(
                        staged_root,
                        output,
                        passed=(report["status"] == "passed"),
                        keep_staged=getattr(args, "keep_staged", False),
                    )
                    report["cleanup"].append({"target": f"session-{label}", **pruned})
                except Exception as error:
                    report["cleanup"].append(
                        {
                            "target": f"session-{label}",
                            "removed": False,
                            "error": f"{type(error).__name__}: {error}",
                        }
                    )
        (output / "report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False)
        )
        print(
            "WSL live result: "
            + report["status"]
            + "; evidence: "
            + str(output / "report.json"),
            flush=True,
        )
    return 0 if report["status"] == "passed" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-root", type=Path, required=True)
    parser.add_argument("--middleware-source", type=Path, required=True)
    parser.add_argument("--collider-source", type=Path, required=True)
    parser.add_argument("--host-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--require-blocked-interop", action="store_true")
    parser.add_argument(
        "--keep-staged",
        action="store_true",
        help="Retain staged session server directories even when the run passes.",
    )
    args = parser.parse_args()
    if sys.platform != "linux" or not os.environ.get("WSL_DISTRO_NAME"):
        parser.error("Run Linux Python inside WSL")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
