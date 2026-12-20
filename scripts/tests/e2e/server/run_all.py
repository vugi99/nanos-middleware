#!/usr/bin/env python3
"""Run all server-only E2E suites in scripts/tests/e2e/server/."""

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _run_suite(name, cmd, cwd=None):
    print(f"\n=== [e2e/server] Running {name} ===", flush=True)
    print(f"$ {' '.join(str(part) for part in cmd)}", flush=True)
    started = time.monotonic()
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None)
    duration = round(time.monotonic() - started, 2)
    ok = proc.returncode == 0
    status = "PASS" if ok else "FAIL"
    print(
        f"=== [e2e/server] {name}: {status} (rc={proc.returncode}, {duration}s) ===",
        flush=True,
    )
    return {
        "name": name,
        "ok": ok,
        "returncode": proc.returncode,
        "duration_seconds": duration,
        "command": [str(part) for part in cmd],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--server-root",
        type=Path,
        default=Path.cwd(),
        help="Nanos World server workspace root (default: current directory)",
    )
    parser.add_argument(
        "--middleware-package",
        type=Path,
        default=None,
        help="Path to Packages/middleware source (default: <server-root>/Packages/middleware)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Directory for suite reports and artifacts",
    )
    parser.add_argument(
        "--online",
        action="store_true",
        help="Pass --online to server_e2e.py (default: --offline)",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        choices=("server_e2e", "server_package_e2e"),
        default=None,
        help="Run only the named server E2E suite(s)",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop after the first failing suite",
    )
    parser.add_argument(
        "--keep-staged",
        action="store_true",
        help="Retain staged server directories even when suites pass",
    )
    args = parser.parse_args()

    server_root = args.server_root.resolve()
    middleware_pkg = (
        args.middleware_package.resolve()
        if args.middleware_package is not None
        else server_root / "Packages" / "middleware"
    )
    output_dir = (
        args.output.resolve()
        if args.output is not None
        else Path(tempfile.mkdtemp(prefix="e2e-server-"))
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    selected = set(args.only) if args.only else {"server_e2e", "server_package_e2e"}
    suites = []
    if "server_e2e" in selected:
        mode_flag = "--online" if args.online else "--offline"
        suites.append(
            (
                "server_e2e",
                [sys.executable, str(HERE / "server_e2e.py"), mode_flag],
                server_root,
            )
        )
    if "server_package_e2e" in selected:
        cmd = [
            sys.executable,
            str(HERE / "server_package_e2e.py"),
            "--server-root",
            str(server_root),
            "--middleware-package",
            str(middleware_pkg),
            "--output",
            str(output_dir / "server_package_e2e"),
        ]
        if args.keep_staged:
            cmd.append("--keep-staged")
        suites.append(("server_package_e2e", cmd, None))

    results = []
    for name, cmd, cwd in suites:
        result = _run_suite(name, cmd, cwd=cwd)
        results.append(result)
        if not result["ok"] and args.fail_fast:
            break

    overall_ok = all(item["ok"] for item in results)
    report = {
        "runner": "e2e/server",
        "server_root": str(server_root),
        "middleware_package": str(middleware_pkg),
        "ok": overall_ok,
        "suites": results,
    }
    report_path = output_dir / "report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    passed = sum(1 for item in results if item["ok"])
    failed = len(results) - passed
    print(
        f"\n[e2e/server] Summary: passed={passed} failed={failed} report={report_path}",
        flush=True,
    )
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
