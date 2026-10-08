#!/usr/bin/env python3
"""End-to-end middleware tests against a stub server binary (POSIX only).

These tests drive the real server.py / signals.py / read_logs.py flow inside a
sandbox directory with a fake `NanosWorldServer.sh` that emits the milestone
log lines and echoes console commands, so the full start -> signals -> exec ->
stop lifecycle is covered without a real Nanos World installation.

On native Windows this tier is skipped (no way to spawn a stub `*.exe`); the
live suites (`server_e2e.py` / `live_e2e.py`) cover the lifecycle there
instead.
"""

import io
import json
import os
import time
import unittest
import warnings
from contextlib import redirect_stdout

import support  # noqa: F401  (adds scripts/ to sys.path)
import server
import signals
from support import IS_WINDOWS, SandboxTestCase, make_stub_server

# start_server() intentionally leaves the server stdout file and the detached
# IPC daemon subprocess handles unclosed (the daemon keeps writing to the log
# after the spawning Python process exits - see server.start_server). Silence
# the resulting interpreter-level ResourceWarnings in this tier.
warnings.filterwarnings("ignore", category=ResourceWarning)


def wait_for_detection(pid, attempts=50, delay=0.1):
    """Waits until find_running_server_pids() detects the given PID.

    A freshly spawned process may not be visible to the /proc cmdline scan
    until its exec chain completes (POSIX spawn can return before the final
    exec lands), so detection is polled instead of asserted once."""
    for _ in range(attempts):
        if pid in server.find_running_server_pids():
            return True
        time.sleep(delay)
    return False


def exec_until_ok(command, attempts=15, delay=0.3):
    """Runs server.execute_command, retrying until the IPC daemon is ready.

    Returns (ok, captured_output)."""
    for _ in range(attempts):
        buf = io.StringIO()
        with redirect_stdout(buf):
            ok = server.execute_command(command)
        if ok:
            return ok, buf.getvalue()
        time.sleep(delay)
    return ok, buf.getvalue()


def exec_until_output_contains(command, needle, attempts=40, delay=0.3):
    """Retries until the command output contains `needle` (or gives up).

    A previous session's IPC daemon can keep port 28888 for up to ~2s after a
    stop; this helper deterministically waits for the current session's daemon
    (recognizable by its echo) instead of assuming the port is free."""
    last_output = ""
    for _ in range(attempts):
        ok, output = exec_until_ok(command, attempts=1)
        if ok and needle in output:
            return True, output
        time.sleep(delay)
    return False, last_output


@unittest.skipIf(IS_WINDOWS, "Sandbox stub server requires a POSIX shell; Windows runs the live suite instead")
class SandboxE2ETests(SandboxTestCase):

    def setUp(self):
        super().setUp()
        make_stub_server(self._sandbox_dir)
        if server.find_running_server_pids():
            self.skipTest(
                "A real NanosWorldServer process is running in this workspace; "
                "refusing to run sandbox tests alongside it."
            )

    def tearDown(self):
        # Make sure no stub server survives a failed test.
        try:
            if os.path.exists(server.PID_FILE):
                with open(server.PID_FILE) as f:
                    pid = int(f.read().strip())
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
                for f in (server.PID_FILE, server.STATE_FILE, server.TOKEN_FILE):
                    if os.path.exists(f):
                        try:
                            os.remove(f)
                        except OSError:
                            pass
        finally:
            super().tearDown()

    def test_full_lifecycle(self):
        with redirect_stdout(io.StringIO()):
            self.assertTrue(server.start_server(timeout=0))
        self.assertTrue(os.path.exists(server.PID_FILE))
        with open(server.PID_FILE) as f:
            pid = int(f.read().strip())

        # The stub server process is detected as the running server.
        self.assertTrue(
            wait_for_detection(pid),
            f"stub server PID {pid} was never detected as running",
        )

        # Signals: server_ready becomes satisfied (started + Steam lines).
        with redirect_stdout(io.StringIO()):
            self.assertEqual(signals.wait_for({"server_ready": True}, 1, 30), 0)
        with open(signals.SIGNALS_FILE) as f:
            state = json.load(f)
        self.assertTrue(state["server_started"])
        self.assertTrue(state["steam_connected"])
        self.assertTrue(state["server_ready"])

        # Console command round trip through the authenticated IPC daemon.
        ok, output = exec_until_output_contains("lua_run print(42)", "[stub-echo]")
        self.assertTrue(ok, "current-session IPC daemon never became ready")
        self.assertIn("[stub-echo] lua_run print(42)", output)

        # Status reports RUNNING with state metadata.
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertTrue(server.server_status())
        self.assertIn("RUNNING", buf.getvalue())

        # Clean shutdown removes the process and the state files.
        with redirect_stdout(io.StringIO()):
            self.assertTrue(server.stop_server())
        self.assertNotIn(pid, server.find_running_server_pids())
        self.assertFalse(os.path.exists(server.PID_FILE))
        self.assertFalse(os.path.exists(server.STATE_FILE))
        self.assertFalse(os.path.exists(server.TOKEN_FILE))

    def test_single_instance_enforcement(self):
        with redirect_stdout(io.StringIO()):
            self.assertTrue(server.start_server(timeout=0))
        with open(server.PID_FILE) as f:
            first_pid = int(f.read().strip())

        # Starting again must stop the previous instance first.
        with redirect_stdout(io.StringIO()):
            self.assertTrue(server.start_server(timeout=0))
        with open(server.PID_FILE) as f:
            second_pid = int(f.read().strip())

        self.assertNotEqual(first_pid, second_pid)
        self.assertNotIn(first_pid, server.find_running_server_pids())
        self.assertTrue(
            wait_for_detection(second_pid),
            f"second stub server PID {second_pid} was never detected as running",
        )

        with redirect_stdout(io.StringIO()):
            server.stop_server()

    def test_ipc_auth_rejects_wrong_token(self):
        with redirect_stdout(io.StringIO()):
            self.assertTrue(server.start_server(timeout=0))

        # Warm up: make sure the CURRENT session's IPC daemon is bound and
        # serving (a stale daemon from a previous test may briefly hold the
        # port). Its stored token is read at startup, before any tampering.
        ok, output = exec_until_output_contains("lua_run print(0)", "[stub-echo]")
        self.assertTrue(ok, "current-session IPC daemon never became ready")

        with open(server.TOKEN_FILE, "w") as f:
            f.write("tampered-token")
        ok, output = exec_until_ok("lua_run print(1)", attempts=1)
        self.assertFalse(ok)
        self.assertIn("Authentication failed", output)

        # Restore the correct token and the command goes through.
        with open(server.STATE_FILE) as f:
            correct_token = json.load(f)["token"]
        with open(server.TOKEN_FILE, "w") as f:
            f.write(correct_token)
        ok, output = exec_until_output_contains("lua_run print(1)", "[stub-echo]")
        self.assertTrue(ok, "exec with restored token never succeeded")

        with redirect_stdout(io.StringIO()):
            server.stop_server()

    def test_offline_mode_signal_state(self):
        with redirect_stdout(io.StringIO()):
            self.assertTrue(server.start_server(timeout=0, offline=True))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(signals.wait_for({"server_ready": True}, 1, 30), 0)
        with open(signals.SIGNALS_FILE) as f:
            state = json.load(f)
        self.assertTrue(state["offline_mode"])
        self.assertTrue(state["server_ready"])
        with redirect_stdout(io.StringIO()):
            server.stop_server()

    def test_wait_for_anchors_to_post_command_lines(self):
        with redirect_stdout(io.StringIO()):
            self.assertTrue(server.start_server(timeout=0))
        with open(server.PID_FILE) as f:
            pid = int(f.read().strip())
        self.assertTrue(wait_for_detection(pid))

        with redirect_stdout(io.StringIO()):
            self.assertEqual(signals.wait_for({"server_ready": True}, 1, 30), 0)

        # Warm up: ensure the current session's IPC daemon is bound and serving
        # (a fresh daemon may take a moment; without this the exec below would
        # fail with "Connection refused" instead of reaching the wait-for path).
        warm_ok, _ = exec_until_output_contains("lua_run print(0)", "[stub-echo]")
        self.assertTrue(warm_ok, "current-session IPC daemon never became ready")

        # A marker that already exists in the log MUST NOT satisfy --wait-for:
        # the wait is anchored to lines logged after the command is issued.
        log_path = os.path.abspath(os.path.join(".logs", "server_stdout.log"))
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("Summary: stale-from-previous-run\n")

        buf = io.StringIO()
        with redirect_stdout(buf):
            ok = server.execute_command(
                "lua_run print(1)",
                wait_for="Summary: stale-from-previous-run",
                wait_timeout=2,
            )
        self.assertFalse(ok)
        self.assertIn("Timed out", buf.getvalue())

        with redirect_stdout(io.StringIO()):
            server.stop_server()

    def test_extra_args_and_custom_settings_and_port(self):
        with redirect_stdout(io.StringIO()):
            self.assertTrue(
                server.start_server(
                    timeout=0,
                    port=7020,
                    custom_settings="dev_mode=true",
                    extra_args="--enable_unsafe_libs --map 'test map'",
                )
            )
        with open(server.PID_FILE) as f:
            pid = int(f.read().strip())
        self.assertTrue(wait_for_detection(pid))

        # Check server_state.json persistence
        with open(server.STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(state.get("port"), 7020)
        self.assertEqual(state.get("custom_settings"), "dev_mode=true")
        self.assertEqual(state.get("extra_args"), "--enable_unsafe_libs --map 'test map'")
        self.assertIn("--port", state.get("cmd", []))
        self.assertIn("7020", state.get("cmd", []))
        self.assertIn("--custom_settings", state.get("cmd", []))
        self.assertIn("dev_mode=true", state.get("cmd", []))
        self.assertIn("--enable_unsafe_libs", state.get("cmd", []))
        self.assertIn("--map", state.get("cmd", []))
        self.assertIn("test map", state.get("cmd", []))

        # Status output includes port, custom settings, and extra args
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertTrue(server.server_status())
        status_text = buf.getvalue()
        self.assertIn("Port: 7020", status_text)
        self.assertIn("Custom Settings: 'dev_mode=true'", status_text)
        self.assertIn("Extra Args: '--enable_unsafe_libs --map 'test map''", status_text)

        with redirect_stdout(io.StringIO()):
            server.stop_server()


if __name__ == "__main__":
    unittest.main()
