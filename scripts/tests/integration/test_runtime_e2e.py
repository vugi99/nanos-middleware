"""Live gate and isolated-staging regressions; never the operator workspace."""

import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import live_e2e
import runtime_e2e

import support  # noqa: F401
from support import SandboxTestCase


class StagedAssetTests(unittest.TestCase):
    """Temporary trees exercise the real staging, linking and pruning code."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mw-staged-")
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.operator = base / "operator"
        self.output = base / "evidence"
        self.output.mkdir()
        assets = self.operator / "Assets"
        (assets / "passage-assets").mkdir(parents=True)
        (assets / "passage-assets" / "deep.txt").write_text("operator asset data")
        (assets / ".cache").mkdir()
        (self.operator / "linux64").mkdir()
        (self.operator / "linux64" / "libengine.so").write_text("engine library")
        (self.operator / "NanosWorldServer").write_text("server binary")
        (self.operator / "steamclient.so").write_text("steam client library")
        for name in ("middleware", "collider"):
            package = self.operator / "Packages" / name
            package.mkdir(parents=True)
            (package / "Package.toml").write_text(f"[package]\nname='{name}'\n")

    def assets(self):
        return self.operator / "Assets"

    def marker(self):
        return json.loads((self.output / runtime_e2e.STAGED_MARKER).read_text())

    def test_assets_are_linked_not_copied(self):
        with patch.object(
            runtime_e2e.shutil, "copytree", wraps=shutil.copytree
        ) as copytree:
            root, _, _ = runtime_e2e.stage(self.operator, self.output)
        staged = root / "Assets"
        self.assertTrue(os.path.samefile(staged, self.assets()))
        self.assertEqual(
            (staged / "passage-assets" / "deep.txt").read_text(),
            "operator asset data",
        )
        destinations = {Path(call.args[1]) for call in copytree.call_args_list}
        self.assertFalse(
            [path for path in destinations if path.name == "Assets"],
            "default staging recursively copied Assets/",
        )
        marker = self.marker()
        self.assertEqual(marker["root"], "server")
        self.assertEqual(marker["assets"]["mode"], "link")
        self.assertFalse(marker["copy_assets"])
        self.assertEqual(marker["assets"]["source"], str(self.assets()))

    def test_platform_link_mechanism_is_symlink_or_junction(self):
        root, _, _ = runtime_e2e.stage(self.operator, self.output)
        staged = root / "Assets"
        self.assertTrue(runtime_e2e._is_directory_link(staged))
        if sys.platform == "win32":
            isjunction = getattr(os.path, "isjunction", None)
            if isjunction is not None:
                self.assertTrue(isjunction(staged))
        else:
            self.assertTrue(staged.is_symlink())

    def test_engine_entries_and_packages_still_stage(self):
        root, _, _ = runtime_e2e.stage(self.operator, self.output)
        self.assertTrue((root / "linux64" / "libengine.so").is_file())
        self.assertTrue((root / "NanosWorldServer").exists())
        self.assertTrue((root / "steamclient.so").exists())
        self.assertTrue((root / "Packages/middleware/Package.toml").is_file())
        self.assertTrue((root / "Packages/collider/Package.toml").is_file())
        self.assertTrue((root / "Packages/live-probe/Shared/Probe.lua").is_file())

    def test_link_failure_is_actionable_and_never_copies(self):
        with (
            patch.object(
                runtime_e2e,
                "_create_directory_link",
                side_effect=OSError("junction is not supported on this volume"),
            ),
            patch.object(
                runtime_e2e.shutil, "copytree", wraps=shutil.copytree
            ) as copytree,
        ):
            with self.assertRaises(runtime_e2e.StagingError) as caught:
                runtime_e2e.stage(self.operator, self.output)
        message = str(caught.exception)
        self.assertIn("ASSET_LINK_FAILED", message)
        self.assertIn("--copy-assets", message)
        self.assertIn("junction is not supported", message)
        destinations = {Path(call.args[1]) for call in copytree.call_args_list}
        self.assertFalse([path for path in destinations if path.name == "Assets"])
        self.assertFalse((self.output / "server").exists(), "failed staging was not rolled back")
        self.assertIsNone(runtime_e2e.staging_evidence(self.output))
        self.assertEqual(
            (self.assets() / "passage-assets" / "deep.txt").read_text(),
            "operator asset data",
        )

    def test_staging_rollback_after_a_later_failure_unlinks_assets(self):
        original = shutil.copytree

        def fail_on_middleware(source, destination, **kwargs):
            if Path(source).name == "middleware":
                raise OSError("staging disk full")
            return original(source, destination, **kwargs)

        with patch.object(
            runtime_e2e.shutil, "copytree", side_effect=fail_on_middleware
        ):
            with self.assertRaises(OSError):
                runtime_e2e.stage(self.operator, self.output)
        self.assertFalse((self.output / "server").exists())
        self.assertFalse((self.output / runtime_e2e.STAGED_MARKER).exists())
        self.assertEqual(
            (self.assets() / "passage-assets" / "deep.txt").read_text(),
            "operator asset data",
        )
        self.assertTrue((self.operator / "NanosWorldServer").is_file())

    def test_asset_path_that_is_not_a_directory_is_refused(self):
        shutil.rmtree(self.assets())
        (self.operator / "Assets").write_text("not a directory")
        with self.assertRaises(runtime_e2e.StagingError) as caught:
            runtime_e2e.stage(self.operator, self.output)
        self.assertIn("ASSET_STAGING_REFUSED", str(caught.exception))
        self.assertFalse((self.output / "server").exists())
        self.assertEqual(
            (self.operator / "Assets").read_text(), "not a directory"
        )

    def test_link_that_resolves_somewhere_else_is_refused(self):
        other = Path(self.temporary.name) / "other-assets"
        other.mkdir()
        (other / "wrong.txt").write_text("wrong target")

        def wrong_link(source, destination):
            if sys.platform == "win32":
                runtime_e2e._create_windows_junction(other, destination)
            else:
                destination.symlink_to(other, target_is_directory=True)

        with patch.object(
            runtime_e2e, "_create_directory_link", side_effect=wrong_link
        ):
            with self.assertRaises(runtime_e2e.StagingError) as caught:
                runtime_e2e.stage(self.operator, self.output)
        self.assertIn("ASSET_LINK_FAILED", str(caught.exception))
        self.assertIn("does not resolve", str(caught.exception))
        self.assertFalse((self.output / "server").exists())
        self.assertTrue((other / "wrong.txt").is_file())
        self.assertTrue(
            (self.assets() / "passage-assets" / "deep.txt").is_file()
        )

    def test_explicit_copy_opt_in_stages_a_real_copy(self):
        root, _, _ = runtime_e2e.stage(
            self.operator, self.output, copy_assets=True
        )
        staged = root / "Assets"
        self.assertFalse(os.path.samefile(staged, self.assets()))
        self.assertEqual(
            (staged / "passage-assets" / "deep.txt").read_text(),
            "operator asset data",
        )
        self.assertEqual(self.marker()["assets"]["mode"], "copy")
        self.assertTrue(self.marker()["copy_assets"])
        self.assertEqual(
            (self.assets() / "passage-assets" / "deep.txt").read_text(),
            "operator asset data",
        )

    def test_asset_free_session_stages_no_asset_entry(self):
        shutil.rmtree(self.assets())
        root, _, _ = runtime_e2e.stage(self.operator, self.output)
        self.assertFalse(os.path.lexists(root / "Assets"))
        self.assertEqual(self.marker()["assets"], {"mode": "absent", "source": None})

    def test_prune_removes_only_the_staged_root(self):
        root, _, _ = runtime_e2e.stage(self.operator, self.output)
        (self.output / "report.json").write_text("{}")
        (self.output / "runtime").mkdir()
        (self.output / "runtime" / "run.log").write_text("evidence")
        pruned = runtime_e2e.prune_staged_root(self.output)
        self.assertTrue(pruned["removed"])
        self.assertFalse((self.output / "server").exists())
        self.assertTrue((self.output / "report.json").is_file())
        self.assertTrue((self.output / "runtime" / "run.log").is_file())
        self.assertFalse((self.output / runtime_e2e.STAGED_MARKER).exists())
        self.assertTrue((self.assets() / "passage-assets" / "deep.txt").is_file())
        self.assertTrue((self.assets() / ".cache").is_dir())
        self.assertTrue((self.operator / "NanosWorldServer").is_file())
        self.assertFalse(os.path.lexists(root))

    def test_prune_refuses_a_root_the_gate_did_not_stage(self):
        (self.output / "server").mkdir()
        (self.output / "server" / "keep.txt").write_text("not ours")
        with self.assertRaises(runtime_e2e.StagingError) as caught:
            runtime_e2e.prune_staged_root(self.output)
        self.assertIn("STAGED_ROOT_REFUSED", str(caught.exception))
        self.assertTrue((self.output / "server" / "keep.txt").is_file())

    def test_prune_refuses_a_tampered_marker(self):
        (self.output / runtime_e2e.STAGED_MARKER).write_text(
            json.dumps({"root": "../../operator/Assets"})
        )
        with self.assertRaises(runtime_e2e.StagingError) as caught:
            runtime_e2e.prune_staged_root(self.output)
        self.assertIn("STAGED_ROOT_REFUSED", str(caught.exception))
        self.assertTrue((self.assets() / "passage-assets" / "deep.txt").is_file())

    def test_cleanup_unlinks_a_replaced_asset_link_without_traversing_it(self):
        root, _, _ = runtime_e2e.stage(self.operator, self.output)
        victim = Path(self.temporary.name) / "victim-assets"
        victim.mkdir()
        (victim / "keep.txt").write_text("must survive cleanup")
        staged = root / "Assets"
        runtime_e2e._remove_link(staged)
        try:
            runtime_e2e._create_directory_link(victim, staged)
        except OSError as error:
            self.skipTest(f"directory links unavailable for adversarial cleanup: {error}")
        self.assertTrue(runtime_e2e.discard_staged_root(root))
        self.assertTrue((victim / "keep.txt").is_file())
        self.assertFalse(os.path.lexists(root))
        self.assertTrue((self.assets() / "passage-assets" / "deep.txt").is_file())

    def test_windows_junction_creation_uses_mklink_without_privilege(self):
        completed = Mock(returncode=0, stdout="Junction created", stderr="")
        with (
            patch.object(runtime_e2e.sys, "platform", "win32"),
            patch.object(runtime_e2e.subprocess, "run", return_value=completed) as run,
            patch.object(runtime_e2e.os.path, "isdir", return_value=True),
            patch.object(runtime_e2e.os.path, "samefile", return_value=True),
        ):
            runtime_e2e._create_windows_junction(
                Path("C:/operator/Assets"), Path("C:/session/server/Assets")
            )
        command = run.call_args.args[0]
        self.assertEqual(command[:5], ["cmd.exe", "/d", "/c", "mklink", "/J"])
        # WindowsPath renders with backslashes; derive the expected argv the
        # same way the production helper does instead of hardcoding POSIX-style
        # separators.
        self.assertEqual(
            command[5:],
            [str(Path("C:/session/server/Assets")), str(Path("C:/operator/Assets"))],
        )

    def test_windows_junction_failure_reports_mklink_diagnostic(self):
        completed = Mock(
            returncode=1,
            stdout="",
            stderr="The system cannot find the path specified.",
        )
        with patch.object(runtime_e2e.subprocess, "run", return_value=completed):
            with self.assertRaises(OSError) as caught:
                runtime_e2e._create_windows_junction(
                    Path("C:/operator/Assets"), Path("C:/session/server/Assets")
                )
        self.assertIn("mklink /J exited 1", str(caught.exception))
        self.assertIn("The system cannot find the path specified.", str(caught.exception))

    def test_windows_junction_is_created_instead_of_a_symlink(self):
        with (
            patch.object(runtime_e2e.sys, "platform", "win32"),
            patch.object(runtime_e2e, "_create_windows_junction") as junction,
            patch.object(runtime_e2e.Path, "symlink_to") as symlink,
        ):
            runtime_e2e._create_directory_link(
                Path("C:/operator/Assets"), Path("C:/session/server/Assets")
            )
        junction.assert_called_once()
        symlink.assert_not_called()


class LiveGateTests(SandboxTestCase):
    def args(self):
        return argparse.Namespace(
            server_root=Path.cwd(),
            host_dir=Path.cwd() / "bridge",
            output=Path.cwd() / "evidence",
            copy_assets=False,
            prune_staged=False,
        )

    def run_gate(self, args):
        with redirect_stdout(io.StringIO()):
            code = runtime_e2e.run(args)
        return code, json.loads((args.output / "report.json").read_text())

    def test_missing_bridge_fails_before_staging_or_server_launch(self):
        preflight = Mock()
        preflight._windows_snapshot.side_effect = RuntimeError(
            "CLIENT_HOST_UNAVAILABLE: UtilBindVsockAnyPort socket failed"
        )
        with (
            patch.object(runtime_e2e, "Runtime", return_value=preflight),
            patch.object(runtime_e2e, "stage") as stage,
        ):
            code, report = self.run_gate(self.args())
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "failed")
        self.assertIn("CLIENT_HOST_UNAVAILABLE", report["failure"]["message"])
        stage.assert_not_called()
        preflight.start_server.assert_not_called()
        preflight.stop_server.assert_not_called()

    def test_legacy_harness_reports_bridge_failure_before_starting_server(self):
        preflight = Mock()
        preflight._windows_snapshot.side_effect = RuntimeError(
            "CLIENT_HOST_UNAVAILABLE: socket failed"
        )
        with (
            patch.object(live_e2e.sys, "argv", ["live_e2e.py"]),
            patch("standalone.Runtime", return_value=preflight),
            patch.object(live_e2e.server, "find_running_server_pids") as inspect,
            patch.object(live_e2e.server, "start_server") as start,
            redirect_stdout(io.StringIO()) as output,
        ):
            code = live_e2e.main()
        self.assertEqual(code, 1)
        self.assertIn("CLIENT_HOST_UNAVAILABLE: socket failed", output.getvalue())
        inspect.assert_not_called()
        start.assert_not_called()

    def test_wsl_requires_explicit_bridge_even_if_direct_interop_works(self):
        args = self.args()
        args.host_dir = None
        with (
            patch.dict(runtime_e2e.os.environ, {"WSL_DISTRO_NAME": "test"}),
            patch.object(runtime_e2e, "Runtime") as runtime,
        ):
            code, report = self.run_gate(args)
        self.assertEqual(code, 1)
        self.assertIn("require --host-dir", report["failure"]["message"])
        runtime.return_value._windows_snapshot.assert_not_called()

    def fixture(self):
        preflight = Mock()
        preflight._windows_snapshot.return_value = {}
        preflight.preflight_clients.return_value = {"allowed": True, "server": {"status": "known", "version": "1.160.0"}}
        runtime = Mock()
        runtime.signals.return_value = {"clients_ready": 1}
        runtime.wait.return_value = {"client_command_readiness": {"command_ready": True}}
        def execute_report(command, **kwargs):
            if command == "client_lua_run 2147483647 return 1":
                return {"status": "failed", "output": "Connected players: 1: fixture",
                        "report": {"code": "PLAYER_NOT_CONNECTED"}}
            if kwargs.get("staged_probe"):
                return {
                    "status": "completed",
                    "output": "staged-large-marker",
                    "staged_source": {
                        "path": "Packages/live-probe/" + kwargs["staged_probe"],
                        "bytes": 10400,
                        "sha256": "a" * 64,
                    },
                }
            return {"status": "completed",
                    "output": kwargs.get("wait_for", "marker") + "\nSummary: 2 passes, 0 errors, 0 skips (Server: 1/0/0 - Client 1: 1/0/0)"}

        runtime.execute_report.side_effect = execute_report
        runtime.owned_clients.return_value = []
        runtime.owned_server.return_value = {"pid": 123, "installation": {"status": "known", "version": "1.160.0"}}
        runtime.logs.return_value = "Starting Server at Port: 7777. Server Version: 1.160.0. Unreal Version: 5.7.4."
        runtime.process_status.return_value = "dead"
        return preflight, runtime

    def test_client_failure_cannot_be_masked_by_successful_server_or_cleanup(self):
        preflight, runtime = self.fixture()
        runtime.start_clients.side_effect = RuntimeError(
            "CLIENT_HOST_UNAVAILABLE: heartbeat died"
        )
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ),
        ):
            code, report = self.run_gate(self.args())
        self.assertEqual(code, 1)
        self.assertIn(
            "real server ready", [check["name"] for check in report["checks"]]
        )
        runtime.stop_clients.assert_called_once()
        runtime.stop_server.assert_called_once()
        self.assertEqual(report["status"], "failed")

    def test_uncertain_client_cleanup_fails_gate_and_still_stops_owned_server(self):
        preflight, runtime = self.fixture()
        runtime.stop_clients.side_effect = RuntimeError("identity uncertain")
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ),
        ):
            code, report = self.run_gate(self.args())
        self.assertEqual(code, 1)
        self.assertFalse(report["cleanup"][0]["confirmed_dead"])
        runtime.stop_server.assert_called_once()

    def test_success_requires_fresh_reload_checkpoint_and_both_cleanups(self):
        preflight, runtime = self.fixture()
        runtime.execute.side_effect = ["players-cursor", "reload-cursor"]
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ),
        ):
            code, report = self.run_gate(self.args())
        self.assertEqual(code, 0)
        runtime.wait.assert_any_call(
            "client_ready", cursor="reload-cursor", timeout=120
        )
        runtime.stop_clients.assert_called_once_with(
            wait_disconnected=True, wait_timeout=30
        )
        self.assertTrue(all(entry["confirmed_dead"] for entry in report["cleanup"]))

    def test_live_version_gate_refuses_unknown_ambiguous_and_mismatched_versions(self):
        _, runtime = self.fixture()
        self.assertTrue(runtime_e2e.server_version_evidence(runtime)['matches'])
        for text in ('', 'Starting Server at Port: 7777. Server Version: 1.159.0.',
                     'Starting Server at Port: 7777. Server Version: 1.160.0.\nStarting Server at Port: 7777. Server Version: 1.159.0.'):
            runtime.logs.return_value = text
            self.assertFalse(runtime_e2e.server_version_evidence(runtime)['matches'])
        runtime.logs.return_value = 'Starting Server at Port: 7777. Server Version: 1.160.0.'
        runtime.owned_server.return_value = {'installation': {'status': 'unknown', 'version': None}}
        self.assertFalse(runtime_e2e.server_version_evidence(runtime)['matches'])

    def test_suite_requires_actual_server_and_client_passes_without_errors_or_skips(
        self,
    ):
        self.assertTrue(
            runtime_e2e.suites_passed(
                "Summary: 2 passes, 0 errors, 0 skips (Server: 1/0/0 - Client 1: 1/0/0)"
            )
        )
        for output in (
            "Summary: 1 passes, 0 errors, 0 skips (Server: 1/0/0)",
            "Summary: 0 passes, 0 errors, 0 skips (Server: 0/0/0 - Client 1: 0/0/0)",
            "Summary: 2 passes, 10 errors, 0 skips (Server: 1/0/0 - Client 1: 1/10/0)",
            "Summary: 2 passes, 0 errors, 1 skips (Server: 1/0/0 - Client 1: 1/0/1)",
        ):
            with self.subTest(output=output):
                self.assertFalse(runtime_e2e.suites_passed(output))

    def test_gate_passes_the_explicit_copy_opt_in_to_staging(self):
        preflight, runtime = self.fixture()
        runtime.execute.side_effect = ["players-cursor", "reload-cursor"]
        args = self.args()
        args.copy_assets = True
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ) as stage,
        ):
            code, _ = self.run_gate(args)
        self.assertEqual(code, 0)
        stage.assert_called_once_with(
            args.server_root, args.output.resolve(), copy_assets=True
        )

    def test_prune_staged_records_cleanup_and_keeps_the_report(self):
        preflight, runtime = self.fixture()
        runtime.execute.side_effect = ["players-cursor", "reload-cursor"]
        args = self.args()
        args.prune_staged = True
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ),
            patch.object(
                runtime_e2e,
                "prune_staged_root",
                return_value={"removed": True},
            ) as prune,
        ):
            code, report = self.run_gate(args)
        self.assertEqual(code, 0)
        prune.assert_called_once_with(args.output.resolve())
        self.assertIn(
            {"target": "staged-root", "removed": True}, report["cleanup"]
        )
        self.assertTrue((args.output / "report.json").is_file())

    def test_refused_prune_fails_the_gate(self):
        preflight, runtime = self.fixture()
        runtime.execute.side_effect = ["players-cursor", "reload-cursor"]
        args = self.args()
        args.prune_staged = True
        with (
            patch.object(runtime_e2e, "Runtime", side_effect=[preflight, runtime]),
            patch.object(
                runtime_e2e, "stage", return_value=(Path.cwd(), 7777, "marker")
            ),
            patch.object(
                runtime_e2e,
                "prune_staged_root",
                side_effect=runtime_e2e.StagingError(
                    "STAGED_ROOT_REFUSED: no marker"
                ),
            ),
        ):
            code, report = self.run_gate(args)
        self.assertEqual(code, 1)
        entry = next(
            entry
            for entry in report["cleanup"]
            if entry["target"] == "staged-root"
        )
        self.assertFalse(entry["removed"])
        self.assertIn("STAGED_ROOT_REFUSED", entry["error"])


class CleanupStagedRootTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = Path(self.temp.name) / "out"
        self.output.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def _make_staged(self, name="server"):
        staged = self.output / name
        (staged / ".logs" / "standalone").mkdir(parents=True)
        (staged / ".logs" / "standalone" / "server.log").write_text("ok\n", encoding="utf-8")
        (staged / "NanosWorldServer.exe").write_text("bin", encoding="utf-8")
        return staged

    def test_pass_prunes_staged_and_preserves_logs_for_multiple_roots(self):
        staged_a = self._make_staged("server-a")
        staged_b = self._make_staged("server-b")
        (self.output / "report.json").write_text("{}", encoding="utf-8")

        res_a = runtime_e2e.cleanup_staged_root(staged_a, self.output, passed=True)
        self.assertTrue(res_a["removed"])
        self.assertFalse(staged_a.exists())
        self.assertTrue((self.output / "logs" / "standalone" / "server.log").is_file())
        self.assertTrue((self.output / "report.json").is_file())

        res_b = runtime_e2e.cleanup_staged_root(staged_b, self.output, passed=True)
        self.assertTrue(res_b["removed"])
        self.assertFalse(staged_b.exists())
        self.assertTrue(
            (self.output / "logs-server-b" / "standalone" / "server.log").is_file()
        )

    def test_failed_run_keeps_staged_directory(self):
        staged = self._make_staged()
        res = runtime_e2e.cleanup_staged_root(staged, self.output, passed=False)
        self.assertFalse(res["removed"])
        self.assertEqual(res["kept_reason"], "failed")
        self.assertTrue(staged.is_dir())
        self.assertTrue((staged / "NanosWorldServer.exe").is_file())

    def test_keep_staged_flag_keeps_directory_on_pass(self):
        staged = self._make_staged()
        res = runtime_e2e.cleanup_staged_root(
            staged, self.output, passed=True, keep_staged=True
        )
        self.assertFalse(res["removed"])
        self.assertEqual(res["kept_reason"], "keep_staged")
        self.assertTrue(staged.is_dir())
