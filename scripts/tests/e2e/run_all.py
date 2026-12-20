#!/usr/bin/env python3
"""Top-level E2E runner: runs e2e/server/ and e2e/all/ runners."""

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUBGROUPS = ("server", "all")


def _run_group(group, cmd):
    print(f"\n================ [e2e] Group: {group} ================", flush=True)
    print(f"$ {' '.join(str(part) for part in cmd)}", flush=True)
    started = time.monotonic()
    proc = subprocess.run(cmd)
    duration = round(time.monotonic() - started, 2)
    ok = proc.returncode == 0
    status = "PASS" if ok else "FAIL"
    print(
        f"================ [e2e] Group {group}: {status} (rc={proc.returncode}, {duration}s) ================",
        flush=True,
    )
    return {
        "group": group,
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
        help="Optional middleware package path",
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
        help="Directory for combined reports and artifacts",
    )
    parser.add_argument(
        "--light",
        action="store_true",
        help="Forward --light to e2e/all/run_all.py",
    )
    parser.add_argument(
        "--include-wsl",
        action="store_true",
        help="Forward --include-wsl to e2e/all/run_all.py",
    )
    parser.add_argument("--middleware-source", type=Path, default=None)
    parser.add_argument("--collider-source", type=Path, default=None)
    parser.add_argument(
        "--only",
        nargs="+",
        choices=SUBGROUPS,
        default=None,
        help="Run only the selected E2E subgroup(s)",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop after the first failing subgroup",
    )
    parser.add_argument(
        "--keep-staged",
        action="store_true",
        help="Forward --keep-staged to subgroup runners",
    )
    args = parser.parse_args()

    server_root = args.server_root.resolve()
    output_dir = (
        args.output.resolve()
        if args.output is not None
        else Path(tempfile.mkdtemp(prefix="e2e-all-groups-"))
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    selected = list(args.only) if args.only else list(SUBGROUPS)
    results = []
    for group in selected:
        runner = HERE / group / "run_all.py"
        cmd = [
            sys.executable,
            str(runner),
            "--server-root",
            str(server_root),
            "--output",
            str(output_dir / group),
        ]
        if args.fail_fast:
            cmd.append("--fail-fast")
        if args.keep_staged:
            cmd.append("--keep-staged")
        if group in ("server", "all") and args.middleware_package is not None:
            cmd.extend(["--middleware-package", str(args.middleware_package.resolve())])
        if group == "all" and args.host_dir is not None:
            cmd.extend(["--host-dir", str(args.host_dir.resolve())])
        if group == "all":
            if args.light:
                cmd.append("--light")
            if args.include_wsl:
                cmd.append("--include-wsl")
            if args.middleware_source is not None:
                cmd.extend(["--middleware-source", str(args.middleware_source.resolve())])
            if args.collider_source is not None:
                cmd.extend(["--collider-source", str(args.collider_source.resolve())])

        result = _run_group(group, cmd)
        results.append(result)
        if not result["ok"] and args.fail_fast:
            break

    overall_ok = all(item["ok"] for item in results)
    report = {
        "runner": "e2e",
        "server_root": str(server_root),
        "ok": overall_ok,
        "groups": results,
    }
    report_path = output_dir / "report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    passed = sum(1 for item in results if item["ok"])
    failed = len(results) - passed
    print(
        f"\n[e2e] Overall summary: passed={passed} failed={failed} report={report_path}",
        flush=True,
    )
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
