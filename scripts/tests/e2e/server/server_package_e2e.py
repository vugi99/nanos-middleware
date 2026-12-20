#!/usr/bin/env python3
"""Issue #31: cross-platform package-enabled server-only E2E suite (no client).

Stages an isolated offline Nanos World dedicated server with the checked-out
``nanos-middleware-package`` loaded as ``Packages/middleware``, exercises
public ``Runtime`` API and standalone ``runner.py`` CLI paths, records a
sanitized ``report.json``, and cleans up every owned server process on exit.

Manual/CI entry point — intentionally named without ``test_`` so unittest
discovery does not pick it up.
"""

import argparse
import json
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

E2E_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = E2E_DIR.parent
SCRIPTS_DIR = TESTS_DIR.parent
REPO_ROOT = SCRIPTS_DIR.parent
RUNNER = SCRIPTS_DIR / "runner.py"
for entry in (str(REPO_ROOT), str(TESTS_DIR), str(E2E_DIR / "all")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from runtime_e2e import _stage_engine_entries, cleanup_staged_root  # noqa: E402

from support import TEST_CONFIG_TOML, reserved_test_port  # noqa: E402
from nanos_middleware import Runtime, RuntimeContext  # noqa: E402
from nanos_middleware.versions import installation  # noqa: E402


def _git_sha(path):
    try:
        out = subprocess.check_output(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        return out.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _write_server_config(root, game_port, query_port, packages):
    config = TEST_CONFIG_TOML.replace("port = 7777", f"port = {game_port}").replace(
        "query_port = 7778", f"query_port = {query_port}"
    )
    pkg_json = json.dumps(list(packages))
    config = config.replace("packages = [\n    ]", f"packages = {pkg_json}")
    exe = root / (
        "NanosWorldServer.exe" if sys.platform == "win32" else "NanosWorldServer"
    )
    ver_str = installation(exe, "server").get("version") or "0.0.0"
    (root / "Config.toml").write_text(config, encoding="utf-8")
    return ver_str


def _stage_root(server_root, middleware_pkg, target_dir):
    target_dir.mkdir(parents=True, exist_ok=True)
    _stage_engine_entries(server_root, target_dir)
    packages = target_dir / "Packages"
    packages.mkdir(exist_ok=True)
    shutil.copytree(
        middleware_pkg,
        packages / "middleware",
        ignore=shutil.ignore_patterns(".git", ".agents", "__pycache__"),
    )
    with (
        reserved_test_port(udp=True) as game_port,
        reserved_test_port(udp=True) as query_port,
    ):
        version = _write_server_config(
            target_dir, game_port, query_port, ["middleware"]
        )
    return game_port, version


def _rejects_bad_token(record):
    transport = record.get("transport")
    channel = record.get("channel")
    payload = (json.dumps({"token": "0" * 64, "command": "players"}) + "\n").encode(
        "utf-8"
    )
    if transport == "tcp":
        if isinstance(channel, (list, tuple)) and len(channel) == 2:
            host, port = str(channel[0]), int(channel[1])
        else:
            host, port = str(channel).rsplit(":", 1)
            port = int(port)
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(payload)
            reply = sock.recv(4096)
        return b"ok" not in reply or b"false" in reply.lower() or b"error" in reply.lower() or b"auth" in reply.lower()
    if transport == "unix" and hasattr(socket, "AF_UNIX"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(channel)
            sock.sendall(payload)
            reply = sock.recv(4096)
        return b"ok" not in reply or b"false" in reply.lower() or b"error" in reply.lower() or b"auth" in reply.lower()
    return False


def _run_cli(workspace, argv, *, cwd, stdin_text=None, timeout=30):
    return subprocess.run(
        [sys.executable, str(RUNNER), "--workspace", str(workspace)] + list(argv),
        cwd=str(cwd),
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _safe_stop(runtime):
    if runtime is None:
        return True
    try:
        if runtime.owned_server() is not None:
            runtime.stop_server()
        record = runtime.owned_server()
        return record is None or runtime.process_status(record) == "dead"
    except Exception:
        return False


def run(args):
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    server_root = Path(args.server_root).resolve()
    middleware_pkg = Path(args.middleware_package).resolve()
    if not (middleware_pkg / "Package.toml").is_file():
        raise FileNotFoundError(
            f"middleware package missing Package.toml: {middleware_pkg}"
        )

    report = {
        "status": "running",
        "platform": sys.platform,
        "os": platform.platform(),
        "python": sys.version.split()[0],
        "middleware_sha": _git_sha(REPO_ROOT),
        "middleware_package_sha": _git_sha(middleware_pkg),
        "checks": [],
        "cleanup": [],
    }
    failures = []

    def check(name, condition, detail=None):
        entry = {"name": name, "ok": bool(condition)}
        if detail is not None:
            entry["detail"] = str(detail)[:400]
        report["checks"].append(entry)
        print(f"[{'PASS' if condition else 'FAIL'}] {name}", flush=True)
        if not condition:
            failures.append(name)
        return bool(condition)

    primary = None
    secondary = None
    root_a = output / "server-a"
    root_b = output / "server-b"
    try:
        port_a, version = _stage_root(server_root, middleware_pkg, root_a)
        report["engine_version"] = version
        # Use .logs/standalone so runner.py --workspace discovers the same owned server.
        primary = Runtime(RuntimeContext(root_a, root_a / ".logs" / "standalone"))

        primary.start_server(port=port_a, offline=True, timeout=300)
        primary.wait("server_ready", timeout=120)
        check("primary server start and ready", True)

        rec_a = primary.owned_server()
        check("signals report server running", primary.signals().get("server_ready"))
        check("invalid IPC auth token rejected", _rejects_bad_token(rec_a))

        # 2. Correlated diagnostics via API
        marker = f"pkg-e2e-{uuid.uuid4().hex[:10]}"
        res = primary.execute_report(f'lua_run return "{marker}"', timeout=15)
        check(
            "lua_run correlated return value",
            res["status"] == "completed" and marker in res["output"],
            res.get("output"),
        )

        multiline = 'local a = "héllo \'world\'"\nlocal b = 2 + 2\nreturn a, b'
        res = primary.execute_report("lua_run " + multiline, timeout=15)
        check(
            "lua_run multiline UTF-8 and quotes",
            res["status"] == "completed" and "4" in res["output"],
            res.get("output"),
        )

        bad_syntax = primary.execute_report("lua_run return )", timeout=15)
        check(
            "lua_run compile error classified",
            bad_syntax["status"] == "failed"
            and bad_syntax.get("report", {}).get("code") == "LUA_COMPILE_ERROR",
            bad_syntax.get("report"),
        )

        bad_runtime = primary.execute_report('lua_run error("boom-e2e")', timeout=15)
        check(
            "lua_run runtime error classified",
            bad_runtime["status"] == "failed"
            and bad_runtime.get("report", {}).get("code") == "LUA_RUNTIME_ERROR",
            bad_runtime.get("report"),
        )

        # CLI checks from unrelated cwd
        with tempfile.TemporaryDirectory() as other_cwd:
            cli_status = _run_cli(root_a, ["server", "status"], cwd=other_cwd)
            check(
                "CLI status from unrelated cwd",
                cli_status.returncode == 0 and "RUNNING" in cli_status.stdout,
                cli_status.stdout,
            )

            probe_file = Path(other_cwd) / "probe.lua"
            probe_file.write_text('return "from-file-e2e"\n', encoding="utf-8")
            cli_file = _run_cli(
                root_a, ["eval", "--file", str(probe_file), "--json"], cwd=other_cwd
            )
            check(
                "CLI eval --file returns value",
                cli_file.returncode == 0 and "from-file-e2e" in cli_file.stdout,
                cli_file.stdout,
            )

            cli_stdin = _run_cli(
                root_a,
                ["eval", "-", "--json"],
                cwd=other_cwd,
                stdin_text='return "from-stdin-e2e"\n',
            )
            check(
                "CLI eval stdin returns value",
                cli_stdin.returncode == 0 and "from-stdin-e2e" in cli_stdin.stdout,
                cli_stdin.stdout,
            )

            cli_fail = _run_cli(root_a, ["eval", "return )"], cwd=other_cwd)
            check("CLI eval compile error exits nonzero", cli_fail.returncode != 0)

            cli_outcome = _run_cli(
                root_a,
                [
                    "exec",
                    'lua_run Console.Log("E2E_MARK outcome=complete")',
                    "--wait-for",
                    "E2E_MARK",
                    "--require-outcome",
                    "complete",
                    "--timeout",
                    "15",
                ],
                cwd=other_cwd,
            )
            check(
                "CLI --require-outcome complete succeeds",
                cli_outcome.returncode == 0,
                cli_outcome.stdout + cli_outcome.stderr,
            )

            cli_wait_file = _run_cli(
                root_a,
                [
                    "exec",
                    "lua_run return 1",
                    "--wait-for-file",
                    rec_a["log"],
                    "--timeout",
                    "10",
                ],
                cwd=other_cwd,
            )
            check(
                "CLI --wait-for-file succeeds",
                cli_wait_file.returncode == 0,
                cli_wait_file.stdout,
            )

        # 3. Server diagnostics
        for diag_cmd in (
            "list_players",
            "list_entities",
            "server_stats",
            "list_packages",
            "dump_table {a=1}",
            "dump_special {b=2}",
        ):
            diag = primary.execute_report(diag_cmd, timeout=15)
            check(f"diagnostic {diag_cmd}", diag["status"] == "completed", diag.get("report"))

        # Absent client target reports error cleanly (no client coverage claimed)
        no_client = primary.execute_report("client_lua_run 999 return 1", timeout=15)
        check(
            "absent client target fails cleanly",
            no_client["status"] == "failed",
            no_client.get("report"),
        )

        # 4. Reload and fresh state
        reload_cursor = primary.checkpoint()
        primary.execute("package reload all")
        primary.wait(
            "pattern", cursor=reload_cursor, pattern="Readiness reset", timeout=60
        )
        post_marker = f"post-reload-{uuid.uuid4().hex[:8]}"
        post = primary.execute_report(f'lua_run return "{post_marker}"', timeout=15)
        check(
            "post-reload lua_run succeeds",
            post["status"] == "completed" and post_marker in post["output"],
            post.get("output"),
        )

        # 5. Missing-marker timeout
        timed_out = False
        try:
            primary.execute_report(
                "lua_run return 1",
                wait_for=f"NEVER_PRESENT_{uuid.uuid4().hex}",
                timeout=2,
            )
        except TimeoutError:
            timed_out = True
        check("missing-marker wait times out explicitly", timed_out)

        # 6. Context isolation: second offline server
        root_b = output / "server-b"
        port_b, _ = _stage_root(server_root, middleware_pkg, root_b)
        secondary = Runtime(RuntimeContext(root_b, root_b / ".logs" / "standalone"))
        secondary.start_server(port=port_b, offline=True, timeout=300)
        secondary.wait("server_ready", timeout=120)
        res_b = secondary.execute_report('lua_run return "server-b-ok"', timeout=15)
        check(
            "secondary server isolated round trip",
            res_b["status"] == "completed" and "server-b-ok" in res_b["output"],
        )
        secondary.stop_server()
        secondary = None
        still_a = primary.execute_report('lua_run return "server-a-alive"', timeout=15)
        check(
            "stopping secondary leaves primary healthy",
            still_a["status"] == "completed" and "server-a-alive" in still_a["output"],
        )

        # Restart with fresh run_id
        old_run_id = rec_a["run_id"]
        primary.stop_server()
        primary.start_server(port=port_a, offline=True, timeout=300)
        primary.wait("server_ready", timeout=120)
        new_run_id = primary.owned_server()["run_id"]
        check("restart gets fresh run_id", new_run_id != old_run_id)

        report["status"] = "passed" if not failures else "failed"
    except Exception as error:
        report["status"] = "failed"
        report["failure"] = {"type": type(error).__name__, "message": str(error)}
        print(f"ERROR: {type(error).__name__}: {error}", flush=True)
    finally:
        for label, rt in (("secondary", secondary), ("primary", primary)):
            if rt is not None:
                ok = _safe_stop(rt)
                report["cleanup"].append({"target": label, "confirmed_dead": ok})
                if not ok:
                    report["status"] = "failed"
        for label, staged_dir in (("server-b", root_b), ("server-a", root_a)):
            if staged_dir.exists():
                try:
                    pruned = cleanup_staged_root(
                        staged_dir,
                        output,
                        passed=(report["status"] == "passed"),
                        keep_staged=getattr(args, "keep_staged", False),
                    )
                    report["cleanup"].append({"target": label, **pruned})
                except Exception as exc:
                    report["cleanup"].append(
                        {"target": label, "removed": False, "error": f"{type(exc).__name__}: {exc}"}
                    )
        (output / "report.json").write_text(
            json.dumps(report, indent=2), encoding="utf-8"
        )
    print(f"Report: {output / 'report.json'} (status={report['status']})", flush=True)
    return 0 if report["status"] == "passed" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Package-enabled server-only E2E suite (no client)"
    )
    parser.add_argument("--server-root", required=True)
    parser.add_argument("--middleware-package", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument(
        "--keep-staged",
        action="store_true",
        help="Retain staged server directories even when the run passes.",
    )
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
