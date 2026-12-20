#!/usr/bin/env python3
"""Required isolated real-engine gate: server, Windows bridge, client and shared Lua.

Run in one retained host invocation. --output must be a new private directory;
shared Config.toml, package sources and other runtime ownership are untouched.
The operator Assets/ library is linked into the private root, never copied
recursively; --copy-assets is the explicit opt-in for a real copy. A missing
bridge is a failed gate, never a successful server-only run.
"""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = TESTS_DIR.parents[1]
for _entry in (str(REPO_ROOT), str(TESTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import support  # noqa: E402, F401
from support import TEST_CONFIG_TOML, reserved_test_port  # noqa: E402
from nanos_middleware import Runtime, RuntimeContext  # noqa: E402

STAGED_MARKER = "staged-session.json"
STAGED_ROOT_NAME = "server"
ASSET_DIRECTORY = "Assets"
JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


class StagingError(RuntimeError):
    """Isolated staging refused to continue; the message names the remedy."""


def _is_directory_link(path):
    """True when *path* is itself a symlink/junction, never its target."""
    path = Path(path)
    try:
        if path.is_symlink():
            return True
        attributes = os.lstat(path)
    except OSError:
        return False
    return (
        JUNCTION_REPARSE_TAG is not None
        and getattr(attributes, "st_reparse_tag", None) == JUNCTION_REPARSE_TAG
    )


def _remove_link(path):
    """Delete a link/junction itself; never enter the directory it names."""
    try:
        os.unlink(path)
    except (IsADirectoryError, PermissionError):
        os.rmdir(path)


def _remove_owned_tree(path):
    """Remove *path* without following any link out of the staged root."""
    path = Path(path)
    if _is_directory_link(path):
        _remove_link(path)
        return
    if path.is_dir():
        for child in path.iterdir():
            _remove_owned_tree(child)
        path.rmdir()
    elif os.path.lexists(path):
        path.unlink()


def discard_staged_root(root):
    """Remove one staged session root and return whether it existed.

    The traversal unlinks links and junctions instead of entering them, so an
    operator asset library linked into the root is never deleted or modified.
    """
    root = Path(root)
    if not root.is_absolute():
        root = root.absolute()
    if root.name in ("", ".", "..") or root == Path(root.anchor):
        raise StagingError(
            f"STAGED_ROOT_REFUSED: refusing to remove filesystem root {root}"
        )
    if not os.path.lexists(root):
        return False
    _remove_owned_tree(root)
    return True


def prune_staged_root(output):
    """Remove only the gate's staged ``server/`` root; evidence is retained.

    The marker the gate writes next to the root proves ownership. A missing,
    unreadable or unexpected marker refuses the removal instead of guessing.
    """
    output = Path(output)
    marker_path = output / STAGED_MARKER
    if not marker_path.is_file():
        raise StagingError(
            f"STAGED_ROOT_REFUSED: {output} has no {STAGED_MARKER}; refusing to "
            "remove a root this gate did not stage"
        )
    try:
        marker = json.loads(marker_path.read_text())
    except (OSError, ValueError) as error:
        raise StagingError(
            f"STAGED_ROOT_REFUSED: unreadable {marker_path}: {error}"
        ) from error
    if not isinstance(marker, dict) or marker.get("root") != STAGED_ROOT_NAME:
        raise StagingError(
            f"STAGED_ROOT_REFUSED: {marker_path} does not name the expected "
            f"{STAGED_ROOT_NAME!r} root"
        )
    root = output / STAGED_ROOT_NAME
    if _is_directory_link(root):
        raise StagingError(
            f"STAGED_ROOT_REFUSED: {root} is a link; refusing to remove a linked root"
        )
    removed = discard_staged_root(root)
    marker_path.unlink(missing_ok=True)
    return {**marker, "removed": removed, "path": str(root)}


def staging_evidence(output):
    """The staged-session marker, or None when staging produced none."""
    try:
        return json.loads((Path(output) / STAGED_MARKER).read_text())
    except (OSError, ValueError):
        return None


def cleanup_staged_root(
    staged,
    output=None,
    *,
    passed=True,
    keep_staged=False,
    preserve_logs=True,
):
    """Prune a staged server root after a passing run, keeping output artifacts.

    On failure or when ``keep_staged`` is True, the staged directory is left
    intact for post-mortem debugging. On pass, ``<staged>/.logs`` (if present
    and ``preserve_logs`` is True) is moved into ``<output>/logs`` before
    ``discard_staged_root`` removes the staged binaries and packages without
    traversing symlinks or Windows junctions.
    """
    staged = Path(staged)
    if keep_staged or not passed:
        return {
            "removed": False,
            "kept_reason": "keep_staged" if keep_staged else "failed",
            "path": str(staged),
        }
    logs_preserved = None
    if preserve_logs and output is not None:
        staged_logs = staged / ".logs"
        if staged_logs.is_dir() and not _is_directory_link(staged_logs):
            output_path = Path(output)
            dest = output_path / "logs"
            if dest.exists():
                dest = output_path / f"logs-{staged.name}"
            shutil.move(str(staged_logs), str(dest))
            logs_preserved = str(dest)
    removed = discard_staged_root(staged)
    result = {"removed": removed, "path": str(staged)}
    if logs_preserved is not None:
        result["logs_preserved"] = logs_preserved
    return result


def _create_windows_junction(source, destination):
    """Create an NTFS junction, the Windows directory link without a privilege."""
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(destination), str(source)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0 or not os.path.isdir(destination):
        if os.path.lexists(destination):
            _remove_link(destination)
        detail = " ".join((result.stderr or result.stdout or "").split())
        raise OSError(
            f"mklink /J exited {result.returncode}"
            + (f": {detail}" if detail else "")
        )
    if not os.path.samefile(source, destination):
        _remove_link(destination)
        raise OSError("created junction does not resolve to the operator directory")


def _create_directory_link(source, destination):
    if sys.platform == "win32":
        _create_windows_junction(source, destination)
    else:
        destination.symlink_to(source, target_is_directory=True)


def _asset_link_error(source, destination, error):
    if sys.platform == "win32":
        mechanism = (
            "native Windows staging uses an NTFS junction created with mklink /J, "
            "which needs a local filesystem target and no administrator privilege"
        )
        remedy = (
            "re-run with --copy-assets to stage an explicit copy, or choose an "
            "output root on a local NTFS volume"
        )
    else:
        mechanism = "POSIX staging uses a directory symlink"
        remedy = (
            "re-run with --copy-assets to stage an explicit copy, or choose an "
            "output root whose filesystem supports symlinks"
        )
    return StagingError(
        f"ASSET_LINK_FAILED: could not link {source} into the isolated server root "
        f"at {destination} ({mechanism}): {error}. The gate never falls back to a "
        f"full asset copy silently; {remedy}."
    )


def stage_assets(server_root, root, copy_assets=False):
    """Link the operator Assets/ directory into the staged root.

    Assets are shared read-only development data, so a link avoids duplicating
    the library. A real copy is only allowed through the explicit operator
    opt-in; a failed link raises an actionable error instead of copying.
    """
    source = server_root / ASSET_DIRECTORY
    if not source.exists():
        return {"mode": "absent", "source": None}
    if not source.is_dir():
        raise StagingError(
            f"ASSET_STAGING_REFUSED: {source} is not a directory; only an asset "
            "directory can be linked into an isolated session"
        )
    destination = root / ASSET_DIRECTORY
    if copy_assets:
        shutil.copytree(source, destination)
        return {"mode": "copy", "source": str(source)}
    try:
        _create_directory_link(source, destination)
        if not os.path.samefile(source, destination):
            raise OSError(
                "created directory link does not resolve to the operator asset directory"
            )
    except OSError as error:
        if os.path.lexists(destination):
            _remove_link(destination)
        raise _asset_link_error(source, destination, error) from error
    return {"mode": "link", "source": str(source)}


def _stage_engine_entries(server_root, root):
    """Stage binaries/libraries exactly as before; only Assets/ is linked."""
    for name in (
        "NanosWorldServer",
        "NanosWorldServer.sh",
        "NanosWorldServer.exe",
        "linux64",
        "steamclient.so",
        "libsteamwebrtc.so",
        "crashpad_handler",
        "crashpad_handler.exe",
    ):
        source = server_root / name
        if not source.exists():
            continue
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


def stage(server_root, output, copy_assets=False):
    root = output / STAGED_ROOT_NAME
    root.mkdir()
    try:
        _stage_engine_entries(server_root, root)
        assets = stage_assets(server_root, root, copy_assets=copy_assets)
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
        staged_comment = "-- " + ("staged live probe padding " * 400) + "\n"
        (probe / "Client/StagedLarge.lua").write_text(
            staged_comment + 'return "staged-large-' + marker + '"\n',
            encoding="utf-8",
        )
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
        (root / "Config.toml").write_text(config)
        staged = {
            "root": STAGED_ROOT_NAME,
            "platform": sys.platform,
            "assets": assets,
            "copy_assets": bool(copy_assets),
        }
        (output / STAGED_MARKER).write_text(json.dumps(staged, indent=2))
    except BaseException:
        # A partial link/copy set belongs to this session only; roll it back
        # without traversing any link into the operator's workspace.
        discard_staged_root(root)
        raise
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
        root, port, marker = stage(
            args.server_root,
            output,
            copy_assets=getattr(args, "copy_assets", False),
        )
        report["staging"] = staging_evidence(output)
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
        staged_res = runtime.execute_report(
            "client_lua_run all",
            package="live-probe",
            staged_probe="Client/StagedLarge.lua",
            timeout=30,
        )
        check(
            "staged large client probe (>8192 bytes) round trip",
            staged_res["status"] == "completed"
            and f"staged-large-{marker}" in staged_res["output"]
            and (staged_res.get("staged_source") or {}).get("bytes", 0) > 8192
            and bool((staged_res.get("staged_source") or {}).get("sha256")),
            staged_res,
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
        if getattr(args, "prune_staged", False):
            # Pruning is opt-in: the staged root carries the evidence of how
            # assets were shared, while the report and runtime logs stay.
            try:
                pruned = prune_staged_root(output)
                report["cleanup"].append(
                    {"target": "staged-root", "removed": pruned["removed"]}
                )
            except Exception as error:
                report["cleanup"].append(
                    {"target": "staged-root", "removed": False, "error": str(error)}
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
    parser.add_argument(
        "--copy-assets",
        action="store_true",
        help=(
            "Copy the operator Assets/ library into the isolated root instead of "
            "linking it. Explicit and slow; use only when a directory link is "
            "unavailable."
        ),
    )
    parser.add_argument(
        "--prune-staged",
        action="store_true",
        help=(
            "After the run, remove only the gate's staged server/ root and its "
            "marker. report.json and runtime logs are retained."
        ),
    )
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
