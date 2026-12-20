#!/usr/bin/env python3
"""Manual live E2E test for native client window listing and screenshots.

Requires a real `--full` client (light clients use -nullrhi and have no render
window). Stages an isolated offline server root under `--output`, launches a
full client, verifies `windows list` and `windows screenshot` (default framed,
`--no-frame`, and explicit `--hwnd`), validates the resulting PNG files, and
stops owned processes even on failure.

Intentionally has NO `test_` prefix so `run_all.py` / `unittest discover` never
picks it up.
"""

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
TESTS_DIR = THIS_DIR.parents[1]
SCRIPTS_DIR = TESTS_DIR.parent
REPO_ROOT = SCRIPTS_DIR.parent
RUNNER = SCRIPTS_DIR / "runner.py"
for entry in (str(REPO_ROOT), str(TESTS_DIR), str(THIS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from runtime_e2e import _stage_engine_entries, cleanup_staged_root  # noqa: E402

from support import TEST_CONFIG_TOML, reserved_test_port  # noqa: E402
from nanos_middleware.versions import installation  # noqa: E402

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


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


def _stage_root(server_root, target_dir):
    target_dir.mkdir(parents=True, exist_ok=True)
    _stage_engine_entries(server_root, target_dir)
    packages = target_dir / "Packages"
    packages.mkdir(exist_ok=True)
    middleware_src = server_root / "Packages" / "middleware"
    loaded = []
    if middleware_src.is_dir():
        shutil.copytree(
            middleware_src,
            packages / "middleware",
            ignore=shutil.ignore_patterns(".git", ".agents", "__pycache__"),
        )
        loaded.append("middleware")
    with (
        reserved_test_port(udp=True) as game_port,
        reserved_test_port(udp=True) as query_port,
    ):
        version = _write_server_config(target_dir, game_port, query_port, loaded)
    return game_port, query_port, version, loaded


def _run_runner(workspace, host_dir, argv, *, timeout=120, check=True):
    cmd = [sys.executable, str(RUNNER), "--workspace", str(workspace)]
    if host_dir is not None:
        cmd += ["--host-dir", str(host_dir)]
    cmd += list(argv)
    print(f"\n>>> {' '.join(argv)}", flush=True)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.stdout.strip():
        print(proc.stdout.strip(), flush=True)
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr, flush=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}")
    return proc


def _parse_json_stdout(proc):
    text = (proc.stdout or "").strip()
    if not text:
        raise RuntimeError(f"Expected JSON output, got empty stdout (stderr={proc.stderr!r})")
    return json.loads(text)


def _assert_valid_png(path, min_bytes=1024):
    if not path.is_file():
        raise AssertionError(f"Screenshot file missing: {path}")
    data = path.read_bytes()
    if len(data) < min_bytes:
        raise AssertionError(f"Screenshot file too small ({len(data)} bytes): {path}")
    if not data.startswith(PNG_SIGNATURE):
        raise AssertionError(f"Screenshot is not a valid PNG: {path}")
    return len(data)


def _wait_for_game_window(workspace, host_dir, timeout=60):
    deadline = time.monotonic() + timeout
    last_payload = None
    while time.monotonic() < deadline:
        proc = _run_runner(workspace, host_dir, ["windows", "list"], timeout=30, check=False)
        try:
            payload = _parse_json_stdout(proc)
        except Exception:
            payload = {"ok": False, "stdout": proc.stdout, "stderr": proc.stderr}
        last_payload = payload
        if proc.returncode == 0 and payload.get("ok"):
            windows = payload.get("result") or []
            games = [w for w in windows if w.get("kind") == "game" and w.get("hwnd")]
            if games:
                return windows, games[0]
        time.sleep(1.0)
    raise RuntimeError(f"Timed out waiting for a visible game window: {last_payload}")


def main():
    parser = argparse.ArgumentParser(
        description="Live E2E test for full-client native window listing and screenshots"
    )
    parser.add_argument("--server-root", type=Path, required=True)
    parser.add_argument("--host-dir", type=Path, default=None)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument(
        "--keep-staged",
        action="store_true",
        help="Retain the staged server/ directory even when the run passes.",
    )
    args = parser.parse_args()

    server_root = args.server_root.resolve()
    host_dir = args.host_dir.resolve() if args.host_dir else None
    output = args.output.resolve()
    if output.exists():
        raise SystemExit(f"--output must be a new directory: {output}")
    output.mkdir(parents=True, exist_ok=False)

    staged = output / "server"
    report = {
        "server_root": str(server_root),
        "staged": str(staged),
        "checks": [],
        "ok": False,
    }

    def record(label, ok, detail=None):
        report["checks"].append({"label": label, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {label}", flush=True)
        if not ok:
            raise AssertionError(f"{label}: {detail}")

    server_started = False
    client_started = False
    try:
        game_port, query_port, version, loaded = _stage_root(server_root, staged)
        report["engine_version"] = version
        report["ports"] = {"port": game_port, "query_port": query_port}
        report["packages"] = loaded

        server_started = True
        _run_runner(
            staged,
            host_dir,
            ["server", "start", "--offline", "--port", str(game_port), "--timeout", str(args.timeout)],
            timeout=max(120, args.timeout + 30),
        )
        _run_runner(staged, host_dir, ["signals", "wait", "--server-ready", "--timeout", "90"])
        record("staged server started and ready", True, {"port": game_port, "query_port": query_port})

        client_started = True
        _run_runner(
            staged,
            host_dir,
            [
                "client",
                "start",
                "--full",
                "--count",
                "1",
                "--connect",
                f"127.0.0.1:{game_port}",
                "--timeout",
                str(args.timeout),
            ],
            timeout=max(180, args.timeout + 30),
        )
        wait_flag = "--client-ready" if "middleware" in loaded else "--client-connected"
        _run_runner(staged, host_dir, ["signals", "wait", wait_flag, "--timeout", "120"], timeout=150)
        record("full client connected", True, {"wait_flag": wait_flag})

        windows, game_win = _wait_for_game_window(staged, host_dir, timeout=60)
        rect = game_win.get("rect") or [0, 0, 0, 0]
        record(
            "windows list returns visible game window",
            bool(game_win.get("hwnd"))
            and len(rect) == 4
            and (rect[2] - rect[0]) > 0
            and (rect[3] - rect[1]) > 0,
            {"count": len(windows), "game": game_win},
        )

        framed_path = output / "game_framed.png"
        proc_framed = _run_runner(
            staged,
            host_dir,
            ["windows", "screenshot", "--kind", "game", "--output", str(framed_path)],
            timeout=45,
        )
        framed_reply = _parse_json_stdout(proc_framed)
        framed_bytes = _assert_valid_png(framed_path)
        record(
            "windows screenshot --kind game (framed)",
            framed_reply.get("ok") is True and framed_bytes >= 1024,
            {"bytes": framed_bytes, "result": framed_reply.get("result")},
        )

        noframe_path = output / "game_no_frame.png"
        proc_noframe = _run_runner(
            staged,
            host_dir,
            ["windows", "screenshot", "--kind", "game", "--no-frame", "--output", str(noframe_path)],
            timeout=45,
        )
        noframe_reply = _parse_json_stdout(proc_noframe)
        noframe_bytes = _assert_valid_png(noframe_path)
        record(
            "windows screenshot --kind game --no-frame",
            noframe_reply.get("ok") is True and noframe_bytes >= 1024,
            {"bytes": noframe_bytes, "result": noframe_reply.get("result")},
        )

        hwnd_path = output / "game_by_hwnd.png"
        proc_hwnd = _run_runner(
            staged,
            host_dir,
            ["windows", "screenshot", "--hwnd", str(game_win["hwnd"]), "--output", str(hwnd_path)],
            timeout=45,
        )
        hwnd_reply = _parse_json_stdout(proc_hwnd)
        hwnd_bytes = _assert_valid_png(hwnd_path)
        record(
            "windows screenshot --hwnd explicit capture",
            hwnd_reply.get("ok") is True and hwnd_bytes >= 1024,
            {"bytes": hwnd_bytes, "hwnd": game_win["hwnd"], "result": hwnd_reply.get("result")},
        )

        report["ok"] = True
        print("\nALL SCREENSHOT E2E CHECKS PASSED", flush=True)
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        print(f"\nFAIL: {report['error']}", file=sys.stderr, flush=True)
    finally:
        cleanup = {}
        if client_started:
            try:
                p = _run_runner(
                    staged,
                    host_dir,
                    ["client", "stop", "--wait-disconnected", "--wait-timeout", "30"],
                    timeout=90,
                    check=False,
                )
                cleanup["client_stop_rc"] = p.returncode
            except Exception as exc:
                cleanup["client_stop_rc"] = -1
                cleanup["client_stop_error"] = f"{type(exc).__name__}: {exc}"
        if server_started:
            try:
                p = _run_runner(staged, host_dir, ["server", "stop"], timeout=60, check=False)
                cleanup["server_stop_rc"] = p.returncode
            except Exception as exc:
                cleanup["server_stop_rc"] = -1
                cleanup["server_stop_error"] = f"{type(exc).__name__}: {exc}"
        report["cleanup"] = cleanup
        if any(
            value != 0
            for key, value in cleanup.items()
            if key.endswith("_rc")
        ):
            report["ok"] = False
        if staged.exists():
            try:
                cleanup["staged"] = cleanup_staged_root(
                    staged,
                    output,
                    passed=report["ok"],
                    keep_staged=args.keep_staged,
                )
            except Exception as exc:
                cleanup["staged"] = {"removed": False, "error": f"{type(exc).__name__}: {exc}"}
        report_path = output / "report.json"
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Report written to {report_path} (ok={report['ok']})", flush=True)

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
