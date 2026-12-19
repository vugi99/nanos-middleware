#!/usr/bin/env python3
"""Unit tests for the operator Steam start/restart tool.

Every test uses a fake process table and a fake clock. No real Steam process
is inspected or changed, and each test runs in the shared temporary sandbox.
"""

import json
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import support  # noqa: F401  (adds scripts/ to sys.path before imports)
import steam_control
from support import SandboxTestCase

STEAM_PATH = r"C:\Fake\Steam\steam.exe"
OTHER_STEAM_PATH = r"C:\Other\Steam\steam.exe"


def steam_row(pid=123, executable=STEAM_PATH, created="2026-10-17T10:00:00Z"):
    return {
        "pid": pid,
        "name": "steam.exe",
        "executable": executable,
        "created": created,
    }


def config_document(**overrides):
    section = {
        "allowed_commands": ["start", "restart"],
        "executable_paths": [STEAM_PATH],
        "candidate_paths": [],
        "process_names": ["steam.exe"],
        "restart_cooldown_seconds": 120,
        "graceful_shutdown_timeout_seconds": 5,
        "state_file": ".logs/steam_control_state.json",
    }
    section.update(overrides)
    return {"steam_control": section}


class FakeClock:
    def __init__(self, value=1_800_000_000.0):
        self.value = value

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class FakeSteamHost:
    """Scripted Windows host: rows, actions and errors, never real processes."""

    def __init__(self, clock, rows=(), platform="win32"):
        self.clock = clock
        self.platform = platform
        self.rows = [dict(row) for row in rows]
        self.closed = []
        self.forced = []
        self.launched = []
        self.snapshots = 0
        self.snapshot_error = None
        self.memory = {"available_kb": 1024 * 1024, "total_kb": 2 * 1024 * 1024}
        self.memory_error = None
        self.close_removes = True
        self.force_removes = True
        self.launch_creates = True

    def snapshot(self):
        self.snapshots += 1
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return [dict(row) for row in self.rows]

    def memory_snapshot(self):
        if self.memory_error is not None:
            raise self.memory_error
        return dict(self.memory)

    def close(self, pid):
        self.closed.append(pid)
        if self.close_removes:
            self._remove(pid)
        return {"pid": pid, "force": False, "exit_code": 0, "output": ""}

    def force(self, pid):
        self.forced.append(pid)
        if self.force_removes:
            self._remove(pid)
        return {"pid": pid, "force": True, "exit_code": 0, "output": ""}

    def launch(self, executable):
        self.launched.append(executable)
        pid = 9000 + len(self.launched)
        if self.launch_creates:
            self.rows.append(steam_row(pid=pid, executable=executable))
        return {"pid": pid}

    def _remove(self, pid):
        self.rows = [row for row in self.rows if row["pid"] != pid]


class SteamControlTestCase(SandboxTestCase):
    def write_config(self, document=None, name="Config.json"):
        path = Path(name)
        path.write_text(
            json.dumps(document if document is not None else config_document()),
            encoding="utf-8",
        )
        return path

    def load_config(self, document=None, name="Config.json"):
        return steam_control.load_config(self.write_config(document, name))

    def dispatch(self, command, config, host, clock, *, exists=None):
        return steam_control.dispatch(
            command,
            config,
            host=host,
            clock=clock.now,
            sleep=clock.sleep,
            exists=exists or (lambda path: path == STEAM_PATH),
            base_dir=Path.cwd(),
        )

    def write_state(self, config, epoch, *, command="restart", status="completed"):
        path = config.state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "last_operation": {
                        "command": command,
                        "status": status,
                        "started_at": "2026-10-17T10:00:00Z",
                        "epoch": epoch,
                    },
                }
            ),
            encoding="utf-8",
        )
        return path


class ConfigTests(SteamControlTestCase):
    def test_committed_default_config_allows_start_and_restart(self):
        config = steam_control.load_config()
        self.assertEqual(config.allowed_commands, ("start", "restart"))
        self.assertEqual(
            config.executable_paths, (r"C:\Program Files (x86)\Steam\steam.exe",)
        )
        self.assertEqual(config.candidate_paths, (r"C:\Program Files\Steam\steam.exe",))
        self.assertEqual(config.process_names, ("steam.exe",))
        self.assertEqual(config.restart_cooldown_seconds, 120)
        self.assertEqual(config.graceful_shutdown_timeout_seconds, 20.0)
        self.assertEqual(config.state_file, ".logs/steam_control_state.json")
        self.assertEqual(config.cooldown_seconds, 120)

    def test_defaults_apply_when_section_is_empty(self):
        config = self.load_config({"steam_control": {}})
        self.assertEqual(config.allowed_commands, ("start", "restart"))
        self.assertEqual(
            config.executable_paths, steam_control.DEFAULT_EXECUTABLE_PATHS
        )
        self.assertEqual(config.candidate_paths, steam_control.DEFAULT_CANDIDATE_PATHS)
        self.assertEqual(config.process_names, ("steam.exe",))
        self.assertEqual(config.cooldown_seconds, 120)
        # mkdtemp() can return a Windows 8.3 short path (for example
        # RUNNER~1) while state_path() resolves the cwd. Compare canonical
        # paths on both sides instead of short cwd versus resolved path.
        self.assertEqual(
            config.state_path(Path.cwd()).resolve(),
            (Path.cwd() / ".logs" / "steam_control_state.json").resolve(),
        )

    def test_unknown_top_level_key_is_rejected(self):
        with self.assertRaises(steam_control.SteamError) as raised:
            self.load_config({"steam_control": {}, "extra": True})
        self.assertEqual(raised.exception.code, "config_invalid")
        self.assertIn("unknown top-level", raised.exception.message)
        self.assertIn("extra", raised.exception.message)

    def test_unknown_steam_control_key_is_rejected(self):
        with self.assertRaises(steam_control.SteamError) as raised:
            self.load_config(config_document(launch_timeout=10))
        self.assertEqual(raised.exception.code, "config_invalid")
        self.assertIn("launch_timeout", raised.exception.message)
        self.assertIn("supported keys", raised.exception.message)

    def test_invalid_values_are_rejected_with_the_key(self):
        cases = [
            ("allowed_commands", ["stop"], "allowed_commands"),
            ("allowed_commands", "start", "allowed_commands"),
            ("executable_paths", ["steam.exe"], "executable_paths[0]"),
            ("executable_paths", [], "executable_paths"),
            ("candidate_paths", "C:\\Steam\\steam.exe", "candidate_paths"),
            ("process_names", ["steam"], "process_names[0]"),
            ("process_names", ["other.exe"], "process_names[0]"),
            ("restart_cooldown_seconds", 119, "restart_cooldown_seconds"),
            ("restart_cooldown_seconds", "120", "restart_cooldown_seconds"),
            (
                "graceful_shutdown_timeout_seconds",
                0,
                "graceful_shutdown_timeout_seconds",
            ),
            (
                "graceful_shutdown_timeout_seconds",
                True,
                "graceful_shutdown_timeout_seconds",
            ),
            ("state_file", "", "state_file"),
        ]
        for key, value, expected in cases:
            with self.subTest(key=key, value=value):
                with self.assertRaises(steam_control.SteamError) as raised:
                    self.load_config(config_document(**{key: value}))
                self.assertEqual(raised.exception.code, "config_invalid")
                self.assertIn(expected, raised.exception.message)

    def test_duplicate_executable_paths_are_rejected(self):
        with self.assertRaises(steam_control.SteamError) as raised:
            self.load_config(
                config_document(
                    executable_paths=[STEAM_PATH, STEAM_PATH.replace("\\", "/")]
                )
            )
        self.assertEqual(raised.exception.code, "config_invalid")
        self.assertIn("duplicate path", raised.exception.message)

    def test_missing_config_is_actionable(self):
        with self.assertRaises(steam_control.SteamError) as raised:
            steam_control.load_config("missing-config.json")
        self.assertEqual(raised.exception.code, "config_unreadable")
        self.assertIn("--config", raised.exception.message)

    def test_invalid_json_is_rejected(self):
        Path("broken.json").write_text("{", encoding="utf-8")
        with self.assertRaises(steam_control.SteamError) as raised:
            steam_control.load_config("broken.json")
        self.assertEqual(raised.exception.code, "config_invalid")
        self.assertIn("invalid JSON", raised.exception.message)

    def test_undecodable_config_is_actionable(self):
        Path("bad-encoding.json").write_bytes(b"\xff\xfe{")
        with self.assertRaises(steam_control.SteamError) as raised:
            steam_control.load_config("bad-encoding.json")
        self.assertEqual(raised.exception.code, "config_unreadable")
        self.assertIn("cannot be read", raised.exception.message)

    def test_cooldown_floor_constant_and_configured_raise(self):
        self.assertEqual(steam_control.MIN_MUTATION_COOLDOWN_SECONDS, 120)
        raised_config = self.load_config(
            config_document(restart_cooldown_seconds=300), name="raised.json"
        )
        self.assertEqual(raised_config.cooldown_seconds, 300)


class WindowsHostSnapshotTests(unittest.TestCase):
    def test_memory_snapshot_reads_native_physical_memory_counters(self):
        host = steam_control.WindowsSteamHost(["steam.exe"], platform="win32")
        completed = CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"available_kb": 1048576, "total_kb": 2097152}',
            stderr="",
        )
        with patch("steam_control.subprocess.run", return_value=completed) as run:
            self.assertEqual(
                host.memory_snapshot(),
                {"available_kb": 1048576, "total_kb": 2097152},
            )
        self.assertEqual(run.call_args.kwargs["timeout"], 10)

    def test_memory_snapshot_rejects_invalid_native_counters(self):
        host = steam_control.WindowsSteamHost(["steam.exe"], platform="win32")
        completed = CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"available_kb": 300, "total_kb": 200}',
            stderr="",
        )
        with patch("steam_control.subprocess.run", return_value=completed):
            with self.assertRaises(steam_control.SteamError) as raised:
                host.memory_snapshot()
        self.assertEqual(raised.exception.code, "memory_inspection_failed")


class CommandTests(SteamControlTestCase):
    def test_status_reports_process_and_cooldown_without_mutation(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])
        result = self.dispatch("status", config, host, clock)
        self.assertTrue(result["ok"])
        self.assertTrue(result["read_only"])
        self.assertEqual(result["process"]["state"], "running")
        self.assertEqual(result["process"]["matched"][0]["pid"], 123)
        self.assertFalse(result["cooldown"]["active"])
        self.assertIsNone(result["cooldown"]["last_operation"])
        self.assertEqual(result["host_state"]["status"], "healthy")
        self.assertFalse(result["host_state"]["degraded"])
        self.assertEqual(result["host_state"]["auth_tickets"]["state"], "unknown")
        self.assertIsNone(result["host_state"]["auth_tickets"]["pending"])
        self.assertEqual(result["host_state"]["memory_mb"]["available"], 1024)
        self.assertEqual(result["host_state"]["memory_mb"]["total"], 2048)
        self.assertEqual(
            result["host_state"]["memory_mb"]["observed_at"], "2027-01-15T08:00:00Z"
        )
        self.assertIsNone(result["host_state"]["memory_mb"]["reason"])
        self.assertFalse(config.state_path().exists())
        self.assertEqual(host.closed, [])
        self.assertEqual(host.launched, [])

    def test_status_reports_last_operation_and_remaining_cooldown(self):
        config = self.load_config()
        clock = FakeClock()
        self.write_state(config, clock.now() - 60)
        host = FakeSteamHost(clock)
        result = self.dispatch("status", config, host, clock)
        self.assertTrue(result["ok"])
        self.assertEqual(result["cooldown"]["remaining_seconds"], 60)
        self.assertTrue(result["cooldown"]["active"])
        self.assertEqual(result["cooldown"]["last_operation"]["command"], "restart")

    def test_auth_ticket_exhaustion_is_shared_until_verified_steam_identity_changes(
        self,
    ):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])

        report = self.dispatch("report_auth_ticket_exhaustion", config, host, clock)
        self.assertTrue(report["recorded"])
        self.assertEqual(report["host_state"]["status"], "degraded")
        self.assertTrue(report["host_state"]["degraded"])

        status = self.dispatch("status", config, host, clock)
        self.assertEqual(status["host_state"]["auth_tickets"]["state"], "exhausted")
        self.assertTrue(status["host_state"]["degraded"])
        self.assertIn(
            "steam_degradation.json",
            status["host_state"]["recovery"]["degradation_state_file"],
        )

        host.rows[0]["created"] = "2026-10-18T10:00:00Z"
        recovered = self.dispatch("status", config, host, clock)
        self.assertFalse(recovered["host_state"]["degraded"])
        self.assertTrue(recovered["host_state"]["degradation_recovered"])
        self.assertEqual(recovered["host_state"]["auth_tickets"]["state"], "unknown")

    def test_exhaustion_without_verified_identity_does_not_leave_stale_marker(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock)

        report = self.dispatch("report_auth_ticket_exhaustion", config, host, clock)

        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "steam_identity_unavailable")
        self.assertFalse(report["recorded"])
        self.assertIn("No degradation marker was written", report["message"])
        marker = Path(".logs/windows-host/steam_degradation.json")
        self.assertFalse(marker.exists())

        host.rows = [steam_row(created="2026-10-18T10:00:00Z")]
        status = self.dispatch("status", config, host, clock)
        self.assertEqual(status["host_state"]["status"], "healthy")
        self.assertFalse(status["host_state"]["degraded"])
        self.assertFalse(status["host_state"]["degradation_recovered"])
        self.assertEqual(status["host_state"]["auth_tickets"]["state"], "unknown")

    def test_status_reports_unknown_host_memory_with_reason(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])
        host.memory_error = steam_control.SteamError(
            "memory_inspection_failed", "CIM unavailable"
        )

        result = self.dispatch("status", config, host, clock)

        memory = result["host_state"]["memory_mb"]
        self.assertIsNone(memory["available"])
        self.assertIsNone(memory["total"])
        self.assertIsNone(memory["observed_at"])
        self.assertIn("CIM unavailable", memory["reason"])

    def test_disabled_command_refused_without_process_or_state_change(self):
        config = self.load_config(config_document(allowed_commands=["start"]))
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])
        result = self.dispatch("restart", config, host, clock)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "command_disabled")
        self.assertFalse(result["changed"])
        self.assertEqual(host.snapshots, 0)
        self.assertEqual(host.closed, [])
        self.assertEqual(host.launched, [])
        self.assertFalse(config.state_path().exists())

    def test_disabled_start_is_refused(self):
        config = self.load_config(config_document(allowed_commands=["restart"]))
        clock = FakeClock()
        host = FakeSteamHost(clock)
        result = self.dispatch("start", config, host, clock)
        self.assertEqual(result["code"], "command_disabled")
        self.assertEqual(host.launched, [])

    def test_start_already_running_is_a_noop(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])
        result = self.dispatch("start", config, host, clock)
        self.assertTrue(result["ok"])
        self.assertFalse(result["changed"])
        self.assertTrue(result["no_op"])
        self.assertEqual(result["reason"], "already_running")
        self.assertEqual(result["before"]["state"], "running")
        self.assertEqual(result["after"]["state"], "running")
        self.assertEqual(host.launched, [])
        self.assertEqual(host.closed, [])
        self.assertFalse(config.state_path().exists())

    def test_start_noop_ignores_cooldown(self):
        config = self.load_config()
        clock = FakeClock()
        self.write_state(config, clock.now() - 10)
        host = FakeSteamHost(clock, [steam_row()])
        result = self.dispatch("start", config, host, clock)
        self.assertTrue(result["ok"])
        self.assertTrue(result["no_op"])
        self.assertEqual(host.launched, [])

    def test_start_launches_verified_steam(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock)
        result = self.dispatch("start", config, host, clock)
        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual(result["before"]["state"], "stopped")
        self.assertEqual(result["after"]["state"], "running")
        self.assertEqual(host.launched, [STEAM_PATH])
        self.assertEqual(result["process_exit_codes"], {"shutdown": None, "start": 0})
        self.assertEqual(result["cooldown"]["remaining_seconds"], 120)
        state = json.loads(config.state_path().read_text(encoding="utf-8"))
        self.assertEqual(state["last_operation"]["command"], "start")
        self.assertEqual(state["last_operation"]["status"], "completed")

    def test_start_missing_executable_refuses_without_state(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock)
        result = self.dispatch("start", config, host, clock, exists=lambda path: False)
        self.assertEqual(result["code"], "steam_executable_not_found")
        self.assertEqual(host.launched, [])
        self.assertFalse(config.state_path().exists())

    def test_restart_sequence(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])
        result = self.dispatch("restart", config, host, clock)
        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual(result["before"]["state"], "running")
        self.assertEqual(result["after"]["state"], "running")
        self.assertEqual(host.closed, [123])
        self.assertEqual(host.forced, [])
        self.assertEqual(host.launched, [STEAM_PATH])
        self.assertEqual(
            [(step["action"], step.get("mode")) for step in result["steps"]],
            [("shutdown", "graceful"), ("start", None)],
        )
        self.assertEqual(result["process_exit_codes"], {"shutdown": 0, "start": 0})
        self.assertEqual(result["cooldown"]["remaining_seconds"], 120)
        state = json.loads(config.state_path().read_text(encoding="utf-8"))
        self.assertEqual(state["last_operation"]["command"], "restart")
        self.assertEqual(state["last_operation"]["status"], "completed")

    def test_restart_force_fallback_when_graceful_shutdown_stalls(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])
        host.close_removes = False
        result = self.dispatch("restart", config, host, clock)
        self.assertTrue(result["ok"])
        self.assertEqual(host.closed, [123])
        self.assertEqual(host.forced, [123])
        self.assertEqual(
            [(step["action"], step.get("mode")) for step in result["steps"]],
            [("shutdown", "graceful"), ("shutdown", "force"), ("start", None)],
        )
        self.assertEqual(result["process_exit_codes"]["shutdown"], 0)

    def test_restart_requires_running_steam(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock)
        result = self.dispatch("restart", config, host, clock)
        self.assertEqual(result["code"], "steam_not_running")
        self.assertEqual(host.launched, [])
        self.assertFalse(config.state_path().exists())

    def test_restart_refuses_process_identity_mismatch(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row(executable=OTHER_STEAM_PATH)])
        result = self.dispatch("restart", config, host, clock)
        self.assertEqual(result["code"], "process_identity_mismatch")
        self.assertEqual(result["before"]["state"], "running_unverified")
        self.assertIn(STEAM_PATH, result["expected_paths"])
        self.assertEqual(host.closed, [])
        self.assertEqual(host.launched, [])
        self.assertFalse(config.state_path().exists())

    def test_restart_refuses_a_missing_creation_identity(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row(created="")])
        result = self.dispatch("restart", config, host, clock)
        self.assertEqual(result["code"], "process_identity_mismatch")
        self.assertEqual(result["before"]["state"], "running_unverified")
        self.assertEqual(host.closed, [])
        self.assertEqual(host.launched, [])

    def test_restart_refuses_when_identity_changes_before_shutdown(self):
        config = self.load_config()
        clock = FakeClock()

        class ChangingHost(FakeSteamHost):
            def snapshot(self):
                # First inspection sees the verified row, the revalidation sees
                # the same PID with a different creation identity.
                if self.snapshots == 0:
                    self.snapshots += 1
                    return [steam_row()]
                self.snapshots += 1
                return [steam_row(created="2026-10-17T12:00:00Z")]

        host = ChangingHost(clock)
        result = self.dispatch("restart", config, host, clock)
        self.assertEqual(result["code"], "process_identity_changed")
        self.assertEqual(host.closed, [])
        self.assertEqual(host.launched, [])
        state = json.loads(config.state_path().read_text(encoding="utf-8"))
        self.assertEqual(state["last_operation"]["status"], "failed")

    def test_restart_aborts_when_steam_survives_force(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])
        host.close_removes = False
        host.force_removes = False
        result = self.dispatch("restart", config, host, clock)
        self.assertEqual(result["code"], "steam_shutdown_failed")
        self.assertEqual(host.launched, [])
        self.assertEqual(result["process_exit_codes"]["shutdown"], 1)
        # The fake clock advanced through the 5 s graceful and 10 s force waits.
        self.assertEqual(result["cooldown"]["remaining_seconds"], 105)
        state = json.loads(config.state_path().read_text(encoding="utf-8"))
        self.assertEqual(state["last_operation"]["status"], "failed")

    def test_start_reports_unconfirmed_launch_without_faking_success(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock)
        host.launch_creates = False
        result = self.dispatch("start", config, host, clock)
        self.assertEqual(result["code"], "steam_start_unconfirmed")
        self.assertFalse(result["ok"])
        self.assertEqual(host.launched, [STEAM_PATH])
        self.assertEqual(result["process_exit_codes"]["start"], 1)
        state = json.loads(config.state_path().read_text(encoding="utf-8"))
        self.assertEqual(state["last_operation"]["status"], "failed")

    def test_refused_cooldown_does_not_mutate_state(self):
        config = self.load_config()
        clock = FakeClock()
        state_path = self.write_state(config, clock.now() - 30)
        before = state_path.read_bytes()
        host = FakeSteamHost(clock, [steam_row()])
        result = self.dispatch("restart", config, host, clock)
        self.assertEqual(result["code"], "cooldown_active")
        self.assertEqual(result["cooldown"]["remaining_seconds"], 90)
        self.assertFalse(result["changed"])
        self.assertEqual(state_path.read_bytes(), before)
        self.assertEqual(host.snapshots, 0)
        self.assertEqual(host.closed, [])
        self.assertEqual(host.launched, [])

    def test_second_restart_observes_the_persisted_cooldown(self):
        config = self.load_config()
        clock = FakeClock()
        host = FakeSteamHost(clock, [steam_row()])
        first = self.dispatch("restart", config, host, clock)
        self.assertTrue(first["ok"])
        state_before = config.state_path().read_bytes()
        second = self.dispatch("restart", config, host, clock)
        self.assertEqual(second["code"], "cooldown_active")
        self.assertEqual(second["cooldown"]["remaining_seconds"], 120)
        self.assertEqual(host.closed, [123])
        self.assertEqual(host.launched, [STEAM_PATH])
        self.assertEqual(config.state_path().read_bytes(), state_before)

    def test_configured_cooldown_raises_the_window(self):
        config = self.load_config(config_document(restart_cooldown_seconds=300))
        clock = FakeClock()
        self.write_state(config, clock.now() - 30)
        host = FakeSteamHost(clock, [steam_row()])
        result = self.dispatch("restart", config, host, clock)
        self.assertEqual(result["code"], "cooldown_active")
        self.assertEqual(result["cooldown"]["remaining_seconds"], 270)

    def test_in_progress_operation_is_observed_by_another_invocation(self):
        config = self.load_config()
        clock = FakeClock()
        state_path = self.write_state(config, clock.now() - 10, status="in_progress")
        before = state_path.read_bytes()
        host = FakeSteamHost(clock)
        result = self.dispatch("start", config, host, clock)
        self.assertEqual(result["code"], "cooldown_active")
        self.assertEqual(result["cooldown"]["remaining_seconds"], 110)
        self.assertEqual(host.launched, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_corrupt_cooldown_state_fails_closed(self):
        config = self.load_config()
        clock = FakeClock()
        state_path = config.state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text("{not-json", encoding="utf-8")
        before = state_path.read_bytes()
        host = FakeSteamHost(clock, [steam_row()])
        result = self.dispatch("restart", config, host, clock)
        self.assertEqual(result["code"], "cooldown_state_unreadable")
        self.assertEqual(host.snapshots, 0)
        self.assertEqual(state_path.read_bytes(), before)

    def test_unsupported_platform_refuses_every_command(self):
        config = self.load_config()
        for command in ("status", "start", "restart"):
            with self.subTest(command=command):
                clock = FakeClock()
                host = FakeSteamHost(clock, [steam_row()], platform="linux")
                result = self.dispatch(command, config, host, clock)
                self.assertFalse(result["ok"])
                self.assertEqual(result["code"], "unsupported_platform")
                self.assertEqual(result["exit_code"], 2)
                self.assertFalse(result["changed"])
                self.assertEqual(host.snapshots, 0)
                self.assertFalse(config.state_path().exists())

    def test_status_returns_partial_receipt_when_inspection_fails(self):
        config = self.load_config()
        clock = FakeClock()
        self.write_state(config, clock.now() - 60)
        host = FakeSteamHost(clock)
        host.snapshot_error = steam_control.SteamError(
            "process_inspection_failed", "PowerShell unavailable"
        )
        result = self.dispatch("status", config, host, clock)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "process_inspection_failed")
        self.assertTrue(result["read_only"])
        self.assertEqual(result["process"]["state"], "unavailable")
        self.assertEqual(result["cooldown"]["remaining_seconds"], 60)
        self.assertIsNone(result["host_state"]["degraded"])
        self.assertIn("inspection is unavailable", result["host_state"]["reason"])


if __name__ == "__main__":
    unittest.main()
