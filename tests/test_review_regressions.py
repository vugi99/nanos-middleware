"""Recovery failures do not strand healthy owned runtimes."""

import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import test_runtime_contexts

from nanos_middleware import RuntimeError
from nanos_middleware.recovery import abandon_client
from nanos_middleware.runtime import _read, _write


@unittest.skipIf(
    os.name == "nt",
    "POSIX runtime fixtures; native Windows scripts are tested separately",
)
class ReviewRegressionTests(unittest.TestCase):
    setUp = test_runtime_contexts.RuntimeTests.setUp
    tearDown = test_runtime_contexts.RuntimeTests.tearDown

    def test_dead_helper_can_stop_verified_engine_without_touching_other_context(self):
        a, b = self.runtimes
        exe = a.context.root / "NanosWorldServer"
        exe.write_text(exe.read_text() + "\nimport time\nwhile True: time.sleep(1)\n")
        ra, rb = a.start_server(), b.start_server()
        a.wait("server_ready", timeout=3)
        os.kill(ra["host"]["pid"], signal.SIGKILL)
        try:
            a.stop_server(ra)
            self.assertEqual(a.process_status(ra), "dead")
            self.assertEqual(b.process_status(rb), "alive")
        finally:
            if a.process_status(ra) == "alive":
                os.kill(ra["pid"], signal.SIGKILL)

    def test_helper_exit_during_pidfd_open_recovers_only_after_confirmed_death(self):
        a = self.runtimes[0]
        host = {
            "kind": "server_host",
            "pid": 123,
            "identity": "host",
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
        }
        record = dict(host, kind="server", pid=124, platform="linux", host=host)
        for observed in ("dead", "alive", "unknown"):
            with (
                self.subTest(observed=observed),
                patch.object(a, "process_status", return_value="alive"),
                patch.object(
                    a, "_single_process_status", side_effect=["alive", observed]
                ),
                patch(
                    "nanos_middleware.runtime.os.pidfd_open",
                    side_effect=ProcessLookupError,
                ),
                patch.object(a, "_stop_orphaned_server", return_value=True) as recover,
                patch("nanos_middleware.runtime.signal.pidfd_send_signal") as send,
            ):
                if observed == "dead":
                    self.assertTrue(a.stop_server(record))
                    recover.assert_called_once_with(record, host)
                else:
                    with self.assertRaisesRegex(
                        RuntimeError, "exit cannot be verified"
                    ):
                        a.stop_server(record)
                    recover.assert_not_called()
                send.assert_not_called()

    def test_helper_exit_during_pinned_signal_closes_handle_and_recovers(self):
        a = self.runtimes[0]
        host = {
            "kind": "server_host",
            "pid": 123,
            "identity": "host",
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
        }
        record = dict(host, kind="server", pid=124, platform="linux", host=host)
        with (
            patch.object(a, "process_status", return_value="alive"),
            patch.object(
                a, "_single_process_status", side_effect=["alive", "alive", "dead"]
            ),
            patch("nanos_middleware.runtime.os.pidfd_open", return_value=7),
            patch("nanos_middleware.runtime.os.close") as close,
            patch(
                "nanos_middleware.runtime.signal.pidfd_send_signal",
                side_effect=ProcessLookupError,
            ),
            patch.object(a, "_stop_orphaned_server", return_value=True) as recover,
        ):
            self.assertTrue(a.stop_server(record))
        close.assert_called_once_with(7)
        recover.assert_called_once_with(record, host)

    def test_missing_client_store_persists_uncertain_record(self):
        a = self.runtimes[0]
        record = {"run_id": "missing", "tree_uncertain": True}
        a._persist_client(record)
        self.assertEqual(_read(a.clients_path), [record])

    def test_dead_engine_and_helper_with_live_group_retains_ownership(self):
        a = self.runtimes[0]
        host = {
            "kind": "server_host",
            "pid": 123,
            "identity": "host",
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
        }
        record = dict(host, kind="server", pid=124, platform="linux", host=host)
        with (
            patch.object(a, "_single_process_status", return_value="dead"),
            patch("nanos_middleware.runtime._linux_group_members", return_value=[host]),
        ):
            self.assertEqual(a.process_status(record), "unknown")
            with self.assertRaisesRegex(RuntimeError, "refusing termination"):
                a.stop_server(record)
        with (
            patch.object(a, "_single_process_status", side_effect=["dead", "alive"]),
            patch("nanos_middleware.runtime._linux_identity", return_value=None),
        ):
            self.assertEqual(a.process_status(record), "alive")

    def test_batch_launch_preserves_error_when_cleanup_also_fails(self):
        a = self.runtimes[0]
        launch_error = ValueError("second launch failed")

        def verified(record, **kwargs):
            record["verified_tree"] = True

        with (
            patch("nanos_middleware.runtime.sys.platform", "win32"),
            patch.object(a, "_client_path", return_value=Path("NanosWorld.exe")),
            patch.object(
                a,
                "preflight_clients",
                return_value={"allowed": True, "status": "unknown"},
            ),
            patch(
                "nanos_middleware.runtime._powershell",
                side_effect=["123", launch_error],
            ),
            patch("nanos_middleware.runtime._windows_identity", return_value=None),
            patch.object(a, "_refresh_client_tree", side_effect=verified),
            patch.object(a, "stop_clients", side_effect=RuntimeError("cleanup failed")),
        ):
            with self.assertRaises(ValueError) as error:
                a.start_clients(2, 7001, skip_steam_check=True)
        self.assertIs(error.exception, launch_error)
        self.assertIn("cleanup failed", launch_error.__notes__[0])
        self.assertEqual(len(_read(a.clients_path)), 2)

    def test_operator_abandon_preserves_evidence_and_blocks_delayed_watchers(self):
        a = self.runtimes[0]
        record = {
            "run_id": "missing",
            "kind": "client",
            "context": str(a.context.state_dir),
            "root": str(a.context.root),
            "ownership_uncertain": True,
        }
        _write(a.clients_path, [record])
        with self.assertRaises(ValueError):
            abandon_client(a.context, "missing", "checked")
        abandon_client(
            a.context, "missing", "manually verified absent", processes_checked=True
        )
        self.assertEqual(a.owned_clients(), [])
        self.assertEqual(_read(a.client_history_path)[0]["stop_status"], "abandoned")
        with self.assertRaisesRegex(RuntimeError, "abandoned"):
            a._persist_client(record)
        with self.assertRaisesRegex(RuntimeError, "abandoned"):
            a.stop_clients([record])

    def test_stop_clients_continues_after_uncertain_record(self):
        a = self.runtimes[0]
        records = [
            {
                "run_id": name,
                "kind": "client",
                "context": str(a.context.state_dir),
                "root": str(a.context.root),
                "pid": index,
                "processes": [],
                "verified_tree": name == "healthy",
            }
            for index, name in enumerate(("uncertain", "healthy"))
        ]
        _write(a.clients_path, records)
        with (
            patch.object(
                a, "_refresh_client_tree", side_effect=lambda record, **kw: record
            ),
            patch.object(a, "process_status", return_value="dead"),
            patch("nanos_middleware.runtime._windows_actions", return_value=[]),
        ):
            with self.assertRaisesRegex(RuntimeError, "uncertain"):
                a.stop_clients(records)
        self.assertEqual([r["run_id"] for r in _read(a.clients_path)], ["uncertain"])
        self.assertEqual(_read(a.client_history_path)[0]["run_id"], "healthy")

    def test_cursor_logs_preserve_earliest_post_command_output(self):
        a = self.runtimes[0]
        record = a.start_server()
        a.wait("server_ready", timeout=3)
        cursor = a.checkpoint()
        with Path(record["log"]).open("ab") as log:
            log.write(b"FIRST-LAST")
        self.assertEqual(a.logs(cursor, max_bytes=5), "FIRST")
        self.assertEqual(a.logs(max_bytes=4), "LAST")

    def test_cli_help_does_not_create_state(self):
        root = self.base / "help-only"
        root.mkdir()
        runner = Path(__file__).resolve().parents[1] / "scripts/runner.py"
        result = subprocess.run(
            [sys.executable, str(runner), "--help"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((root / ".logs").exists())

    def test_standalone_webui_uses_owned_log_and_signal_schema(self):
        a = self.runtimes[0]
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            import standalone

            import signals
            import webui

            with patch("standalone.Path.cwd", return_value=a.context.root):
                runtime = standalone.install()
        self.runtimes.append(runtime)
        record = runtime.start_server()
        runtime.wait("server_ready", timeout=3)
        self.assertEqual(webui.current_log(), Path(record["log"]))
        snapshot = signals.collect_signals()
        self.assertEqual(snapshot["log_path"], record["log"])
        self.assertIn("clients_ready_total", snapshot)
        self.assertIn("server_started_at", snapshot)

    def test_cache_detector_preserves_unknown_host_inspection(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            import client
        cache = self.base / "saved/Packages"
        cache.mkdir(parents=True)
        with (
            patch("read_logs.resolve_client_saved_dir", return_value=str(cache.parent)),
            patch("client.client_processes.snapshot", return_value=None),
        ):
            self.assertIsNone(client.find_running_client_pids())
            self.assertFalse(client.clear_client_cache(all_packages=True))
        with (
            patch("read_logs.resolve_client_saved_dir", return_value=str(cache.parent)),
            patch("client.client_processes.snapshot", return_value={123: {}}),
        ):
            self.assertEqual(client.find_running_client_pids(), [123])
            self.assertFalse(client.clear_client_cache(all_packages=True))

    def test_native_compile_failure_and_passing_syntax_text(self):
        from nanos_middleware.commands import compilation_failure

        failure = "[lua_run] Failed: Required Lua file could not compile: middleware/Shared/NATInvalid.lua"
        self.assertEqual(compilation_failure(failure), failure)
        self.assertIsNone(
            compilation_failure(
                "SCRIPT [collider] PASS Syntax Error: unexpected symbol near ')' expected"
            )
        )
        self.assertIsNone(
            compilation_failure("ok Syntax Error: unexpected symbol near ')' expected")
        )

    def test_build_failure_pattern_fails_before_success_timeout(self):
        runtime = self.runtimes[0]
        runtime.start_server()
        cursor = runtime.execute("build-check")
        with patch.object(
            runtime,
            "logs",
            return_value="[middleware] Build verification failed: own-nonce cohort mismatch",
        ):
            with self.assertRaisesRegex(RuntimeError, "cohort mismatch"):
                runtime.wait(
                    "pattern",
                    pattern="Builds verified: own-nonce",
                    failure_pattern="Build verification failed: own-nonce",
                    cursor=cursor,
                    timeout=30,
                )

    def test_unproven_orphan_group_member_is_never_signaled(self):
        runtime = self.runtimes[0]
        record = {"pid": 100, "identity": "engine"}
        host = {"pid": 99, "process_group": 99}
        with (
            patch("nanos_middleware.runtime.os.pidfd_open", return_value=7),
            patch("nanos_middleware.runtime.os.close"),
            patch.object(runtime, "_single_process_status", return_value="alive"),
            patch("nanos_middleware.runtime.os.getpgid", return_value=99),
            patch("nanos_middleware.runtime.os.getsid", return_value=99),
            patch(
                "nanos_middleware.runtime.Path.iterdir",
                return_value=[Path("/proc/101")],
            ),
            patch("nanos_middleware.runtime._linux_identity", return_value="foreign"),
            patch("nanos_middleware.runtime._linux_descends_from", return_value=False),
            patch("nanos_middleware.runtime.signal.pidfd_send_signal") as send,
        ):
            with self.assertRaisesRegex(
                RuntimeError, "Unproven orphaned process ancestry"
            ):
                runtime._stop_orphaned_server(record, host)
            send.assert_not_called()
