#!/usr/bin/env python3
"""Required isolated real-engine gate: server, Windows bridge, client and shared Lua.

Run in one retained host invocation. --output must be a new private directory;
shared Config.toml, package sources and other runtime ownership are untouched.
A missing bridge is a failed gate, never a successful server-only run.
"""

import argparse
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

import support  # noqa: F401
from support import TEST_CONFIG_TOML, reserved_test_port

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from nanos_middleware import Runtime, RuntimeContext
from nanos_middleware.versions import installation


def suites_passed(output):
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    summaries = re.findall(
        r"Summary: (\d+) passes, (\d+) errors, (\d+) skips[^\n]*", output
    )
    sides = re.findall(r"(?:Server|Client \d+): (\d+)/(\d+)/(\d+)", output)
    return (
        bool(summaries)
        and all(int(p) > 0 and int(e) == 0 and int(s) == 0 for p, e, s in summaries)
        and bool(sides)
        and all(int(p) > 0 and int(e) == 0 and int(s) == 0 for p, e, s in sides)
        and "Client 1:" in output
        and "Server:" in output
    )


def stage(server_root, output):
    root = output / "server"
    root.mkdir()
    for name in (
        "NanosWorldServer",
        "NanosWorldServer.sh",
        "NanosWorldServer.exe",
        "linux64",
        "steamclient.so",
        "libsteamwebrtc.so",
        "crashpad_handler",
        "Assets",
    ):
        source = server_root / name
        if source.exists():
            destination = root / name
            if sys.platform == "win32":
                if source.is_dir():
                    shutil.copytree(source, destination)
                else:
                    shutil.copy2(source, destination)
            else:
                destination.symlink_to(source, target_is_directory=source.is_dir())
    if sys.platform == "win32":
        for source in server_root.glob("*.dll"):
            shutil.copy2(source, root / source.name)
    packages = root / "Packages"
    packages.mkdir()
    for name in ("middleware", "collider"):
        shutil.copytree(
            server_root / "Packages" / name,
            packages / name,
            ignore=shutil.ignore_patterns(".git", ".agents", "__pycache__"),
        )
    probe = packages / "live-probe"
    for side in ("Shared", "Server", "Client"):
        (probe / side).mkdir(parents=True, exist_ok=True)
    shutil.copyfile(packages / "middleware/Package.toml", probe / "Package.toml")
    (probe / "Shared/Index.lua").write_text('Package.Export("_" .. Package.GetName() .. "_ENV", _ENV)\n')
    marker = "live-shared-" + uuid.uuid4().hex
    (probe / "Shared/Probe.lua").write_text('return "' + marker + '"\n')
    for side in ("Server", "Client"):
        (probe / side / "Index.lua").write_text('Package.Require("Shared/Probe.lua")\n')
    with (
        reserved_test_port(udp=True) as game_port,
        reserved_test_port(udp=True) as query_port,
    ):
        config = TEST_CONFIG_TOML.replace("port = 7777", f"port = {game_port}").replace(
            "query_port = 7778", f"query_port = {query_port}"
        )
    config = config.replace(
        "packages = [\n    ]", 'packages = ["middleware", "collider", "live-probe"]'
    )
    exe = root / (
        "NanosWorldServer.exe" if sys.platform == "win32" else "NanosWorldServer"
    )
    version = tuple(
        map(int, (installation(exe, "server").get("version") or "0.0.0").split("."))
    )
    if version >= (1, 158, 0):
        config = config.replace("[discover]", "[server]").replace(
            "[server]", '[server]\npassword=""\nmax_players=64\nlog_level=1', 1
        )
        config += '\n[world]\nmap="default-blank-map"\ngame_mode=""\npackages=["middleware","collider","live-probe"]\nassets=[]\nloading_screen=""\n'
    (root / "Config.toml").write_text(config)
    return root, game_port, marker


def server_version_evidence(runtime):
    """Compare the actual launched binary with the independent startup version."""
    launched = runtime.owned_server() or {}
    binary = launched.get("installation", {})
    versions = set(re.findall(
        r"Starting Server at Port: \d+\. Server Version: (\d+\.\d+\.\d+)\.",
        runtime.logs(max_bytes=None),
    ))
    return {"binary": binary, "startup_versions": sorted(versions),
            "matches": binary.get("status") == "known" and versions == {binary.get("version")}}


def run(args):
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "running", "checks": [], "cleanup": []}
    runtime = None
    client_connected = False

    def check(name, condition, detail=None):
        report["checks"].append({"name": name, "ok": bool(condition), "detail": detail})
        print(f"[{'PASS' if condition else 'FAIL'}] {name}", flush=True)
        if not condition:
            raise AssertionError(name)

    try:
        # Authenticate an actual request before staging or launching any engine.
        preflight = Runtime(
            RuntimeContext(
                args.server_root, output / "preflight", windows_host_dir=args.host_dir
            )
        )
        if os.environ.get("WSL_DISTRO_NAME") and not args.host_dir:
            raise ValueError(
                "WSL live tests require --host-dir; bootstrap the bridge from the host context"
            )
        check(
            "Windows process inspection responds",
            isinstance(preflight._windows_snapshot(), dict),
        )
        evidence = preflight.preflight_clients()
        check("server build metadata recognized", evidence.get("server", {}).get("status") == "known", evidence)
        check("client installation compatible", evidence["allowed"], evidence)
        root, port, marker = stage(args.server_root, output)
        runtime = Runtime(
            RuntimeContext(root, output / "runtime", windows_host_dir=args.host_dir)
        )
        runtime.start_server(port=port, timeout=600)
        runtime.wait("server_ready", timeout=120)
        check("real server ready", True)
        version = server_version_evidence(runtime)
        check("server binary version matches live startup", version["matches"], version)
        cursor = runtime.execute("players")
        runtime.wait(
            "pattern", cursor=cursor, pattern="There is no Player connected", timeout=15
        )
        check("authenticated server IPC", True)
        runtime.start_clients(1, port, timeout=600)
        runtime.wait("client_ready", timeout=180)
        readiness = runtime.wait("client_command_ready", timeout=30)
        check("fresh correlated client command readiness",
              readiness.get("client_command_readiness", {}).get("command_ready"), readiness)
        client_connected = True
        check(
            "real client connected and ready", runtime.signals()["clients_ready"] >= 1
        )
        for command in ("lua_run", "client_lua_run all"):
            result = runtime.execute_report(
                command + ' return Package.Require("Shared/Probe.lua")',
                package="live-probe",
                timeout=30,
            )
            check(
                command + " shared source round trip",
                result["status"] == "completed" and marker in result["output"],
                result,
            )
        missing = runtime.execute_report("client_lua_run 2147483647 return 1", timeout=15)
        check("missing client target returns current roster", missing.get("report", {}).get("code") == "PLAYER_NOT_CONNECTED" and "Connected players:" in missing["output"], missing)
        deferred_marker = "deferred-live-" + uuid.uuid4().hex
        cursor = runtime.execute_report(
            'lua_run Timer.SetTimeout(function() Console.Log("' + deferred_marker + '") end, 300)',
            wait_for=deferred_marker, timeout=15,
        )
        emitted = [line for line in cursor["output"].splitlines()
                   if deferred_marker in line and "Executing:" not in line and "COMMAND_END " not in line]
        check("deferred marker waits for emitted output", bool(emitted), cursor)
        result = runtime.execute_report(
            "collider ptest middleware",
            wait_for="Testing Session Finished",
            timeout=120,
        )
        check(
            "middleware server/client suites",
            suites_passed(result["output"]),
            result,
        )
        cursor = runtime.execute("package reload all")
        runtime.wait("client_ready", cursor=cursor, timeout=120)
        check("fresh client readiness after reload", True)
        result = runtime.execute_report(
            'client_lua_run all return Package.Require("Shared/Probe.lua")',
            package="live-probe",
            timeout=30,
        )
        check(
            "post-reload shared client round trip",
            result["status"] == "completed" and marker in result["output"],
            result,
        )
        report["status"] = "passed"
    except Exception as error:
        report["status"] = "failed"
        report["failure"] = {"type": type(error).__name__, "message": str(error)}
        print("LIVE FAILURE: " + str(error), flush=True)
    finally:
        if runtime:
            for name, stop in (
                (
                    "clients",
                    lambda: runtime.stop_clients(
                        wait_disconnected=client_connected, wait_timeout=30
                    ),
                ),
                ("server", runtime.stop_server),
            ):
                try:
                    deadline = time.monotonic() + 30
                    while True:
                        try:
                            stop()
                            break
                        except Exception as error:
                            if (
                                "CLIENT_CHILD_EXIT_PENDING" not in str(error)
                                or time.monotonic() >= deadline
                            ):
                                raise
                    records = (
                        runtime.owned_clients()
                        if name == "clients"
                        else [runtime.owned_server()]
                    )
                    dead = all(
                        runtime.process_status(record) == "dead"
                        for record in records
                        if record
                    )
                    report["cleanup"].append({"target": name, "confirmed_dead": dead})
                    if not dead:
                        report["status"] = "failed"
                except Exception as error:
                    report["cleanup"].append(
                        {"target": name, "confirmed_dead": False, "error": str(error)}
                    )
                    report["status"] = "failed"
        (output / "report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False)
        )
        print(
            f"Live gate: {report['status']}; evidence: {output / 'report.json'}",
            flush=True,
        )
    return 0 if report["status"] == "passed" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-root", type=Path, required=True)
    parser.add_argument("--host-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
