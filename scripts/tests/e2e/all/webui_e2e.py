#!/usr/bin/env python3
"""Manual live E2E test for WebUI inspection, JS eval, and DevTools controls.

Stages an isolated offline server root under `--output` with `Packages/middleware`
and a minimal `Packages/webui-e2e-probe` package that creates a local WebUI,
starts a client (`--full` by default so DevTools creates a real native window),
and verifies:
  1. `webui list` discovers the probe WebUI as ready.
  2. `webui inspect` returns title, URL, readyState, dimensions, and HTML.
  3. `webui eval` evaluates sync JS expressions, awaits Promises, and reports JS errors.
  4. `webui open-devtools` opens DevTools (and, in `--full` mode, verifies a
     `kind == "devtools"` window appears in `windows list` and can be captured).
  5. `webui close-devtools` closes DevTools (and, in `--full` mode, verifies the
     DevTools window disappears from `windows list`).
  6. Invalid UI IDs fail cleanly with `WebUI not found`.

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

PROBE_PACKAGE_TOML = """\
[meta]
    title = "webui-e2e-probe"
    author = "nanos-middleware-e2e"
    version = "0.1.0"

[script]
    force_no_map_package = false
    auto_cleanup = true
    load_level_entities = false
    compatibility_version = "1.174"
    packages_requirements = []
    assets_requirements = []
    compatible_game_modes = []
"""

PROBE_CLIENT_LUA = """\
local probe_ui = WebUI("webui-e2e-probe", "file://UI/index.html", WidgetVisibility.Visible)
_G.E2E_PROBE_UI = probe_ui
"""

PROBE_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>WebUI E2E Probe</title>
</head>
<body style="background:#18202c;color:#e6edf3;font-family:sans-serif;padding:24px;">
  <h1 id="probe-heading">hello-webui-e2e</h1>
  <script>
    window.__e2eValue = 42;
    window.__e2eAsync = () => new Promise((resolve) => setTimeout(() => resolve("async-ok"), 25));
  </script>
</body>
</html>
"""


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
    probe_dir = packages / "webui-e2e-probe"
    (probe_dir / "Client" / "UI").mkdir(parents=True, exist_ok=True)
    (probe_dir / "Package.toml").write_text(PROBE_PACKAGE_TOML, encoding="utf-8")
    (probe_dir / "Client" / "Index.lua").write_text(PROBE_CLIENT_LUA, encoding="utf-8")
    (probe_dir / "Client" / "UI" / "index.html").write_text(PROBE_HTML, encoding="utf-8")

    with (
        reserved_test_port(udp=True) as game_port,
        reserved_test_port(udp=True) as query_port,
    ):
        version = _write_server_config(
            target_dir, game_port, query_port, ["middleware", "webui-e2e-probe"]
        )
    return game_port, query_port, version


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


def _discover_player_id(workspace, host_dir):
    proc = _run_runner(
        workspace,
        host_dir,
        [
            "eval",
            "--json",
            "local ids = {}; for _, p in pairs(Player.GetPairs()) do ids[#ids+1] = p:GetID() end; return table.concat(ids, ',')",
        ],
        timeout=30,
    )
    payload = _parse_json_stdout(proc)
    output = str(payload.get("output") or "")
    for line in reversed(output.splitlines()):
        if "[lua_run] Result:" in line:
            val = line.split("[lua_run] Result:", 1)[1].strip()
            first = val.split(",")[0].strip()
            if first.isdigit():
                return int(first)
    raise RuntimeError(f"Could not determine connected player ID from eval output: {payload}")


def _wait_for_probe_webui(workspace, host_dir, player_id, timeout=30):
    deadline = time.monotonic() + timeout
    last_reply = None
    while time.monotonic() < deadline:
        proc = _run_runner(
            workspace,
            host_dir,
            ["webui", "list", "--player", str(player_id), "--timeout", "15"],
            timeout=30,
            check=False,
        )
        try:
            reply = _parse_json_stdout(proc)
        except Exception:
            reply = {"ok": False, "stdout": proc.stdout, "stderr": proc.stderr}
        last_reply = reply
        if proc.returncode == 0 and reply.get("ok"):
            for item in reply.get("result") or []:
                if item.get("name") == "webui-e2e-probe" and item.get("ready") is True:
                    return reply, item
        time.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for ready webui-e2e-probe: {last_reply}")


def _wait_for_devtools_window(workspace, host_dir, expect_present, timeout=20):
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
            devtools = [w for w in windows if w.get("kind") == "devtools"]
            if expect_present and devtools:
                return devtools[0]
            if not expect_present and not devtools:
                return None
        time.sleep(0.5)
    raise RuntimeError(
        f"Timed out waiting for devtools window present={expect_present}: {last_payload}"
    )


def main():
    parser = argparse.ArgumentParser(
        description="Live E2E test for WebUI inspection, JS eval, and DevTools controls"
    )
    parser.add_argument("--server-root", type=Path, required=True)
    parser.add_argument("--middleware-package", type=Path, default=None)
    parser.add_argument("--host-dir", type=Path, default=None)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--light",
        action="store_true",
        help="Use a --light client instead of --full (skips native DevTools window verification)",
    )
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument(
        "--keep-staged",
        action="store_true",
        help="Retain the staged server/ directory even when the run passes.",
    )
    args = parser.parse_args()

    server_root = args.server_root.resolve()
    middleware_pkg = (
        args.middleware_package.resolve()
        if args.middleware_package
        else (server_root / "Packages" / "middleware").resolve()
    )
    if not middleware_pkg.is_dir():
        raise SystemExit(f"middleware package not found: {middleware_pkg}")
    host_dir = args.host_dir.resolve() if args.host_dir else None
    output = args.output.resolve()
    if output.exists():
        raise SystemExit(f"--output must be a new directory: {output}")
    output.mkdir(parents=True, exist_ok=False)

    staged = output / "server"
    report = {
        "server_root": str(server_root),
        "middleware_package": str(middleware_pkg),
        "staged": str(staged),
        "client_mode": "light" if args.light else "full",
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
        game_port, query_port, version = _stage_root(server_root, middleware_pkg, staged)
        report["engine_version"] = version
        report["ports"] = {"port": game_port, "query_port": query_port}

        server_started = True
        _run_runner(
            staged,
            host_dir,
            ["server", "start", "--offline", "--port", str(game_port), "--timeout", str(args.timeout)],
            timeout=max(120, args.timeout + 30),
        )
        _run_runner(staged, host_dir, ["signals", "wait", "--server-ready", "--timeout", "90"])
        record("staged server started with middleware + webui-e2e-probe", True)

        mode_flag = "--light" if args.light else "--full"
        client_started = True
        _run_runner(
            staged,
            host_dir,
            [
                "client",
                "start",
                mode_flag,
                "--count",
                "1",
                "--connect",
                f"127.0.0.1:{game_port}",
                "--timeout",
                str(args.timeout),
            ],
            timeout=max(180, args.timeout + 30),
        )
        _run_runner(staged, host_dir, ["signals", "wait", "--client-ready", "--timeout", "120"], timeout=150)
        player_id = _discover_player_id(staged, host_dir)
        record("client ready and player discovered", True, {"player_id": player_id, "mode": mode_flag})

        # 1. webui list
        list_reply, probe_ui = _wait_for_probe_webui(staged, host_dir, player_id, timeout=30)
        ui_id = probe_ui["id"]
        record("webui list finds ready probe WebUI", True, probe_ui)

        # 2. webui inspect
        proc_inspect = _run_runner(
            staged,
            host_dir,
            ["webui", "inspect", "--player", str(player_id), "--ui", str(ui_id)],
            timeout=30,
        )
        inspect_reply = _parse_json_stdout(proc_inspect)
        inspected = inspect_reply.get("result") or {}
        record(
            "webui inspect returns DOM, title, and dimensions",
            inspect_reply.get("ok") is True
            and inspected.get("title") == "WebUI E2E Probe"
            and inspected.get("readyState") == "complete"
            and "hello-webui-e2e" in (inspected.get("html") or "")
            and (inspected.get("width") or 0) > 0
            and (inspected.get("height") or 0) > 0,
            inspected,
        )

        # 3. webui eval (sync)
        proc_sync = _run_runner(
            staged,
            host_dir,
            [
                "webui",
                "eval",
                "--player",
                str(player_id),
                "--ui",
                str(ui_id),
                "--expression",
                "window.__e2eValue + 8",
            ],
            timeout=30,
        )
        sync_reply = _parse_json_stdout(proc_sync)
        record(
            "webui eval sync expression returns 50",
            sync_reply.get("ok") is True and sync_reply.get("result") == 50,
            sync_reply,
        )

        # 4. webui eval (async Promise)
        proc_async = _run_runner(
            staged,
            host_dir,
            [
                "webui",
                "eval",
                "--player",
                str(player_id),
                "--ui",
                str(ui_id),
                "--expression",
                "window.__e2eAsync()",
            ],
            timeout=30,
        )
        async_reply = _parse_json_stdout(proc_async)
        record(
            "webui eval awaits Promise",
            async_reply.get("ok") is True and async_reply.get("result") == "async-ok",
            async_reply,
        )

        # 5. webui eval (thrown JS error)
        proc_err = _run_runner(
            staged,
            host_dir,
            [
                "webui",
                "eval",
                "--player",
                str(player_id),
                "--ui",
                str(ui_id),
                "--expression",
                "(() => { throw new Error('expected-js-error'); })()",
            ],
            timeout=30,
            check=False,
        )
        err_reply = _parse_json_stdout(proc_err)
        record(
            "webui eval reports thrown JS error cleanly",
            proc_err.returncode != 0
            and err_reply.get("ok") is False
            and "expected-js-error" in (err_reply.get("error") or ""),
            err_reply,
        )

        # 6. webui open-devtools
        proc_open = _run_runner(
            staged,
            host_dir,
            ["webui", "open-devtools", "--player", str(player_id), "--ui", str(ui_id)],
            timeout=30,
        )
        open_reply = _parse_json_stdout(proc_open)
        record(
            "webui open-devtools succeeds",
            open_reply.get("ok") is True and (open_reply.get("result") or {}).get("id") == ui_id,
            open_reply,
        )

        if not args.light:
            devtools_win = _wait_for_devtools_window(staged, host_dir, expect_present=True, timeout=20)
            record("DevTools native window appeared in windows list", True, devtools_win)

            devtools_png = output / "devtools.png"
            proc_dt_shot = _run_runner(
                staged,
                host_dir,
                ["windows", "screenshot", "--kind", "devtools", "--output", str(devtools_png)],
                timeout=45,
            )
            dt_shot_reply = _parse_json_stdout(proc_dt_shot)
            dt_bytes = devtools_png.read_bytes() if devtools_png.is_file() else b""
            record(
                "windows screenshot --kind devtools captures valid PNG",
                dt_shot_reply.get("ok") is True
                and len(dt_bytes) >= 1024
                and dt_bytes.startswith(PNG_SIGNATURE),
                {"bytes": len(dt_bytes), "result": dt_shot_reply.get("result")},
            )

        # 7. webui close-devtools
        proc_close = _run_runner(
            staged,
            host_dir,
            ["webui", "close-devtools", "--player", str(player_id), "--ui", str(ui_id)],
            timeout=30,
        )
        close_reply = _parse_json_stdout(proc_close)
        record(
            "webui close-devtools succeeds",
            close_reply.get("ok") is True and (close_reply.get("result") or {}).get("id") == ui_id,
            close_reply,
        )

        if not args.light:
            _wait_for_devtools_window(staged, host_dir, expect_present=False, timeout=20)
            record("DevTools native window closed and removed from windows list", True)

        # 8. Negative check: missing UI ID
        proc_missing = _run_runner(
            staged,
            host_dir,
            ["webui", "inspect", "--player", str(player_id), "--ui", "999999"],
            timeout=30,
            check=False,
        )
        missing_reply = _parse_json_stdout(proc_missing)
        record(
            "webui inspect with unknown UI ID returns clean error",
            proc_missing.returncode != 0
            and missing_reply.get("ok") is False
            and "WebUI not found" in (missing_reply.get("error") or ""),
            missing_reply,
        )

        report["ok"] = True
        print("\nALL WEBUI E2E CHECKS PASSED", flush=True)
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
