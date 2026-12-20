#!/usr/bin/env python3
"""Run all full server+client E2E suites in scripts/tests/e2e/all/."""

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

DEFAULT_SUITES = (
    "live_e2e",
    "runtime_e2e",
    "two_servers_e2e",
    "screenshot_e2e",
    "webui_e2e",
)


def _run_suite(name, cmd, cwd=None):
    print(f"\n=== [e2e/all] Running {name} ===", flush=True)
    print(f"$ {' '.join(str(part) for part in cmd)}", flush=True)
    started = time.monotonic()
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None)
    duration = round(time.monotonic() - started, 2)
    ok = proc.returncode == 0
    status = "PASS" if ok else "FAIL"
    print(
        f"=== [e2e/all] {name}: {status} (rc={proc.returncode}, {duration}s) ===",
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
        help="Optional middleware package path forwarded to webui_e2e.py",
    )
    parser.add_argument(
        "--host-dir",
        type=Path,
        default=None,
        help="Operator Windows bridge directory (required in sandboxed WSL)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Directory for suite reports and artifacts",
    )
    parser.add_argument(
        "--light",
        action="store_true",
        help="Forward --light to webui_e2e.py",
    )
    parser.add_argument(
        "--include-wsl",
        action="store_true",
        help="Also run wsl_e2e.py (requires --middleware-source and --collider-source)",
    )
    parser.add_argument("--middleware-source", type=Path, default=None)
    parser.add_argument("--collider-source", type=Path, default=None)
    parser.add_argument(
        "--only",
        nargs="+",
        choices=(*DEFAULT_SUITES, "wsl_e2e"),
        default=None,
        help="Run only the named E2E suite(s)",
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
    host_dir = args.host_dir.resolve() if args.host_dir is not None else None
    output_dir = (
        args.output.resolve()
        if args.output is not None
        else Path(tempfile.mkdtemp(prefix="e2e-all-"))
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    selected = list(args.only) if args.only else list(DEFAULT_SUITES)
    if args.include_wsl and "wsl_e2e" not in selected:
        selected.append("wsl_e2e")

    host_args = ["--host-dir", str(host_dir)] if host_dir is not None else []
    keep_args = ["--keep-staged"] if args.keep_staged else []
    suites = []
    for name in selected:
        if name == "live_e2e":
            suites.append(
                (
                    name,
                    [sys.executable, str(HERE / "live_e2e.py"), "--offline", *host_args],
                    server_root,
                )
            )
        elif name == "runtime_e2e":
            cmd = [
                sys.executable,
                str(HERE / "runtime_e2e.py"),
                "--server-root",
                str(server_root),
                "--output",
                str(output_dir / "runtime_e2e"),
                *host_args,
            ]
            if not args.keep_staged:
                cmd.append("--prune-staged")
            suites.append((name, cmd, None))
        elif name == "two_servers_e2e":
            suites.append(
                (
                    name,
                    [
                        sys.executable,
                        str(HERE / "two_servers_e2e.py"),
                        "--server-root",
                        str(server_root),
                        "--output",
                        str(output_dir / "two_servers_e2e"),
                        *host_args,
                        *keep_args,
                    ],
                    None,
                )
            )
        elif name == "screenshot_e2e":
            suites.append(
                (
                    name,
                    [
                        sys.executable,
                        str(HERE / "screenshot_e2e.py"),
                        "--server-root",
                        str(server_root),
                        "--output",
                        str(output_dir / "screenshot_e2e"),
                        *host_args,
                        *keep_args,
                    ],
                    None,
                )
            )
        elif name == "webui_e2e":
            cmd = [
                sys.executable,
                str(HERE / "webui_e2e.py"),
                "--server-root",
                str(server_root),
                "--output",
                str(output_dir / "webui_e2e"),
                *host_args,
                *keep_args,
            ]
            if args.middleware_package is not None:
                cmd.extend(["--middleware-package", str(args.middleware_package.resolve())])
            if args.light:
                cmd.append("--light")
            suites.append((name, cmd, None))
        elif name == "wsl_e2e":
            if args.middleware_source is None or args.collider_source is None:
                parser.error("wsl_e2e requires --middleware-source and --collider-source")
            suites.append(
                (
                    name,
                    [
                        sys.executable,
                        str(HERE / "wsl_e2e.py"),
                        "--server-root",
                        str(server_root),
                        "--middleware-source",
                        str(args.middleware_source.resolve()),
                        "--collider-source",
                        str(args.collider_source.resolve()),
                        "--output",
                        str(output_dir / "wsl_e2e"),
                        *host_args,
                        *keep_args,
                    ],
                    None,
                )
            )

    results = []
    for name, cmd, cwd in suites:
        result = _run_suite(name, cmd, cwd=cwd)
        results.append(result)
        if not result["ok"] and args.fail_fast:
            break

    overall_ok = all(item["ok"] for item in results)
    report = {
        "runner": "e2e/all",
        "server_root": str(server_root),
        "ok": overall_ok,
        "suites": results,
    }
    report_path = output_dir / "report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    passed = sum(1 for item in results if item["ok"])
    failed = len(results) - passed
    print(
        f"\n[e2e/all] Summary: passed={passed} failed={failed} report={report_path}",
        flush=True,
    )
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
