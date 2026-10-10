"""Delegated root setup and fail-closed server launch configuration."""

import builtins
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_runtime_contexts

from nanos_middleware import Runtime, RuntimeContext, RuntimeError
from nanos_middleware.commands import diagnostic_request
from nanos_middleware.memory import memory_snapshot, prepare_cgroup


class CgroupSetupTests(unittest.TestCase):
    def test_delegated_fixture_sets_limits_and_exposes_peak(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cgroup.controllers").touch()
            mkdir = Path.mkdir

            def create(path, *args, **kwargs):
                mkdir(path, *args, **kwargs)
                for name in (
                    "memory.max",
                    "memory.swap.max",
                    "memory.oom.group",
                    "cgroup.procs",
                ):
                    (path / name).touch()
                (path / "memory.current").write_text("123")
                (path / "memory.peak").write_text("456")

            with (
                patch("nanos_middleware.memory.sys.platform", "linux"),
                patch.object(Path, "mkdir", create),
                patch("nanos_middleware.memory.verify_cgroup_migration") as migration,
            ):
                group = prepare_cgroup("fixture", 64, root, required=True)
            migration.assert_called_once_with(group)
            self.assertEqual((group / "memory.max").read_text(), str(64 * 1024 * 1024))
            self.assertEqual((group / "memory.swap.max").read_text(), "0")
            self.assertEqual((group / "memory.oom.group").read_text(), "1")
            sample = memory_snapshot(64, 100, "cgroup-v2", "fixture", group)
            self.assertEqual(sample["cgroup_bytes"], 123)
            self.assertEqual(sample["cgroup_peak_bytes"], 456)

    def test_missing_and_unwritable_roots_are_explicit(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("nanos_middleware.memory.sys.platform", "linux"),
        ):
            root = Path(directory)
            with self.assertWarnsRegex(RuntimeWarning, "CGROUP_UNAVAILABLE"):
                self.assertIsNone(prepare_cgroup("missing", 64, root))
            with self.assertRaisesRegex(builtins.RuntimeError, "CGROUP_UNAVAILABLE"):
                prepare_cgroup("missing", 64, root, required=True)
            (root / "cgroup.controllers").touch()
            with patch.object(Path, "mkdir", side_effect=PermissionError("read-only")):
                with self.assertRaisesRegex(builtins.RuntimeError, "read-only"):
                    prepare_cgroup("denied", 64, root, required=True)
                with self.assertWarnsRegex(RuntimeWarning, "read-only"):
                    self.assertIsNone(prepare_cgroup("denied", 64, root))

    def test_migration_failure_cleans_up_and_refuses_containment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cgroup.controllers").touch()
            mkdir = Path.mkdir

            def create(path, *args, **kwargs):
                mkdir(path, *args, **kwargs)
                # Emulate kernel control files without leaving real child files.

            with (
                patch("nanos_middleware.memory.sys.platform", "linux"),
                patch.object(Path, "mkdir", create),
                patch.object(Path, "is_file", return_value=True),
                patch.object(Path, "write_text"),
                patch("nanos_middleware.memory.os.access", return_value=True),
                patch(
                    "nanos_middleware.memory.verify_cgroup_migration",
                    side_effect=OSError("migration denied"),
                ),
            ):
                with self.assertRaisesRegex(builtins.RuntimeError, "migration denied"):
                    prepare_cgroup("migration", 64, root, required=True)
            self.assertFalse((root / "nanos-migration").exists())

    def test_diagnostic_package_payload_and_validation(self):
        request = diagnostic_request(
            "lua_run return Package.GetName()", package="collider"
        )
        self.assertEqual(request["package"], "collider")
        self.assertEqual(request["args"], ["return Package.GetName()"])
        self.assertNotIn("package", diagnostic_request("lua_run return 1"))
        self.assertEqual(
            diagnostic_request("client_lua_run 7 return 1", package="collider")[
                "package"
            ],
            "collider",
        )
        for command, name in (
            ("lua_run return 1", ""),
            ("status", "collider"),
            ("lua_run return 1", "é" * 129),
        ):
            with self.assertRaises(ValueError):
                diagnostic_request(command, package=name)


@unittest.skipIf(os.name == "nt", "POSIX runtime fixture")
class CgroupLaunchTests(unittest.TestCase):
    setUp = test_runtime_contexts.RuntimeTests.setUp
    tearDown = test_runtime_contexts.RuntimeTests.tearDown

    def test_api_override_fails_before_game_launch_and_persists_error(self):
        runtime = self.runtimes[0]
        with self.assertRaisesRegex(RuntimeError, "CGROUP_UNAVAILABLE"):
            runtime.start_server(
                memory_cgroup_root=self.base / "missing", require_cgroup=True
            )
        record = runtime.owned_server()
        self.assertEqual(record["kind"], "server_host")
        self.assertTrue(record["pending_launch"])
        self.assertIn("CGROUP_UNAVAILABLE", record["error"])
        launch = json.loads(
            (
                runtime.context.state_dir / ("ipc-" + record["run_id"]) / "launch.json"
            ).read_text()
        )
        self.assertEqual(launch["memory_cgroup_root"], str(self.base / "missing"))
        self.assertIs(launch["require_cgroup"], True)
        self.assertEqual(Path(record["log"]).read_text(), "")

    def test_context_settings_fallback_and_reject_unlimited_strict(self):
        original = self.runtimes[0]
        runtime = Runtime(
            RuntimeContext(
                original.context.root,
                original.context.state_dir,
                memory_cgroup_root=self.base / "missing",
            )
        )
        self.runtimes[0] = runtime
        record = runtime.start_server()
        self.assertEqual(record["memory"]["backend"], "rss-watchdog")
        self.assertIn("CGROUP_UNAVAILABLE", record["memory_diagnostic"])
        with self.assertRaisesRegex(ValueError, "positive memory limit"):
            runtime.start_server(max_memory_mb=0, require_cgroup=True)
