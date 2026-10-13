"""Retained owner route handoff and identity checks."""

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import runner
import session_handoff
import session_route
from support import IS_WINDOWS, SandboxTestCase


class HandoffValidationTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.state_dir = Path(self._sandbox_dir) / ".logs/standalone"
        self.state_dir.mkdir(parents=True)
        self.request_file = Path(self._sandbox_dir) / "owner.requests.jsonl"
        self.response_file = Path(self._sandbox_dir) / "owner.responses.jsonl"
        self.request_file.touch()
        self.response_file.touch()
        self.route_path = self.state_dir / "session_route.json"
        self.owner = {
            "launcher_pid": 123,
            "pid_namespace": "pid:[owner]",
            "network_namespace": "net:[owner]",
            "boot_id": "boot-a",
        }
        self.record = {
            "kind": "server",
            "run_id": "run-a",
            "owner": self.owner,
            "context": str(self.state_dir.resolve()),
            "root": self._sandbox_dir,
        }
        (self.state_dir / "runtime_server.json").write_text(json.dumps(self.record))

    def test_missing_expired_and_mismatched_route_refuse_without_changing_record(self):
        before = (self.state_dir / "runtime_server.json").read_bytes()
        with self.assertRaisesRegex(RuntimeError, "No retained owner route"):
            session_handoff.request(self._sandbox_dir, "standalone", ["server", "stop"])
        self.assertEqual((self.state_dir / "runtime_server.json").read_bytes(), before)

        route = session_route.OwnerRoute(
            self.route_path,
            self._sandbox_dir,
            "standalone",
            self.request_file,
            self.response_file,
        )
        try:
            if os.name != "nt":
                self.assertEqual(self.request_file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(self.response_file.stat().st_mode & 0o777, 0o600)
            route.stopped.set()
            route.thread.join(timeout=2)
            route.value["owner"] = self.owner
            route.value["heartbeat"] = time.time() - session_route.ROUTE_TTL - 1
            session_route._atomic_json(self.route_path, route.value)
            with self.assertRaisesRegex(RuntimeError, "expired"):
                session_handoff.request(
                    self._sandbox_dir, "standalone", ["server", "stop"]
                )
            route.value["heartbeat"] = time.time()
            route.value["owner"]["pid_namespace"] = "pid:[other]"
            route._write()
            with self.assertRaisesRegex(
                RuntimeError, "does not match the recorded PID namespace"
            ):
                session_handoff.request(
                    self._sandbox_dir, "standalone", ["server", "stop"]
                )
            self.assertEqual(
                (self.state_dir / "runtime_server.json").read_bytes(), before
            )
            self.assertEqual(self.request_file.read_bytes(), b"")
        finally:
            route.close()

    def test_owner_route_refuses_a_different_run_before_dispatch(self):
        snapshot = {
            "server": {"state": "RUNNING", "owner": self.owner},
            "session": {"id": "run-other", "recorded_id": "run-other"},
        }
        completed = subprocess.CompletedProcess([], 0, json.dumps(snapshot), "")
        request = {
            "id": "request-a",
            "argv": ["server", "stop"],
            "handoff": {
                "run_id": "run-a",
                "owner": self.owner,
                "route_owner": self.owner,
                "route_session_id": "session-a",
            },
        }
        with patch("runner.subprocess.run", return_value=completed) as run:
            reply, close = runner.dispatch_session_request(
                json.dumps(request), self._sandbox_dir
            )
        self.assertFalse(close)
        self.assertEqual(reply["exit_code"], 2)
        self.assertIn("HANDOFF_REFUSED", reply["output"])
        run.assert_called_once()


@unittest.skipIf(IS_WINDOWS, "Linux PID namespace handoff")
class NamespaceHandoffTests(SandboxTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        unshare = shutil.which("unshare")
        if not unshare:
            raise unittest.SkipTest("unshare is unavailable")
        probe = subprocess.run(
            [
                unshare,
                "--user",
                "--map-root-user",
                "--pid",
                "--fork",
                "--mount-proc",
                sys.executable,
                "-c",
                "pass",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if probe.returncode:
            raise unittest.SkipTest(
                "user and PID namespaces are unavailable: " + probe.stderr.strip()
            )
        cls.unshare = unshare

    def setUp(self):
        super().setUp()
        stub = Path(self._sandbox_dir) / "NanosWorldServer.sh"
        stub.write_text(
            "#!/usr/bin/python3\n"
            "import sys\n"
            "import time\n"
            "print('SUCCESS  Server started!', flush=True)\n"
            "print('SUCCESS  Server successfully connected to Steam!', flush=True)\n"
            "for line in sys.stdin:\n"
            "    if line.strip():\n"
            "        print('[stub-echo] ' + line.rstrip(), flush=True)\n"
            "time.sleep(300)\n"
        )
        stub.chmod(0o755)
        (Path(self._sandbox_dir) / "NanosWorldServer").symlink_to(stub.name)
        self.request_file = Path(self._sandbox_dir) / "owner.requests.jsonl"
        self.response_file = Path(self._sandbox_dir) / "owner.responses.jsonl"
        command = [
            self.unshare,
            "--user",
            "--map-root-user",
            "--pid",
            "--fork",
            "--mount-proc",
            sys.executable,
            str(Path(runner.__file__).resolve()),
            "--workspace",
            self._sandbox_dir,
            "session",
            "--request-file",
            str(self.request_file),
            "--response-file",
            str(self.response_file),
            "--handoff",
        ]
        self.owner_session = subprocess.Popen(
            command,
            cwd=self._sandbox_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        route_path = Path(self._sandbox_dir) / ".logs/standalone/session_route.json"
        deadline = time.monotonic() + 10
        while not route_path.exists() and time.monotonic() < deadline:
            if self.owner_session.poll() is not None:
                self.fail(
                    "owner session exited before publishing its route: "
                    + self.owner_session.stderr.read()
                )
            time.sleep(0.02)
        self.assertTrue(route_path.exists(), "owner route was not published")

    def tearDown(self):
        if self.owner_session.poll() is None:
            try:
                record = (
                    Path(self._sandbox_dir) / ".logs/standalone/runtime_server.json"
                )
                if record.exists():
                    self.handoff("server", "stop")
                if Path(
                    self._sandbox_dir, ".logs/standalone/session_route.json"
                ).exists():
                    self.handoff("session-close")
                self.owner_session.wait(timeout=5)
            except (OSError, subprocess.SubprocessError, RuntimeError):
                # PID 1 in a namespace may ignore SIGTERM; SIGKILL tears down
                # that isolated namespace and its children if route recovery fails.
                self.owner_session.kill()
                self.owner_session.wait(timeout=5)
        if self.owner_session.stderr:
            self.owner_session.stderr.close()
        super().tearDown()

    def handoff(self, *argv):
        command = [
            self.unshare,
            "--user",
            "--map-root-user",
            "--pid",
            "--fork",
            "--mount-proc",
            sys.executable,
            str(Path(runner.__file__).resolve()),
            "--workspace",
            self._sandbox_dir,
            "handoff",
            "--",
            *argv,
        ]
        return subprocess.run(
            command, cwd=self._sandbox_dir, capture_output=True, text=True, timeout=25
        )

    def test_separate_pid_namespace_queries_executes_and_stops_same_server(self):
        started = self.handoff("server", "start", "--offline", "--timeout", "60")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        record_path = Path(self._sandbox_dir) / ".logs/standalone/runtime_server.json"
        first_record = json.loads(record_path.read_text())

        direct = subprocess.run(
            [
                sys.executable,
                str(Path(runner.__file__).resolve()),
                "--workspace",
                self._sandbox_dir,
                "server",
                "status",
            ],
            cwd=self._sandbox_dir,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertIn("INACCESSIBLE", direct.stdout)
        direct_stop = subprocess.run(
            [
                sys.executable,
                str(Path(runner.__file__).resolve()),
                "--workspace",
                self._sandbox_dir,
                "server",
                "stop",
            ],
            cwd=self._sandbox_dir,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(direct_stop.returncode, 0)
        self.assertEqual(
            json.loads(record_path.read_text())["run_id"], first_record["run_id"]
        )

        status = self.handoff("status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        snapshot = json.loads(status.stdout)
        self.assertEqual(snapshot["session"]["id"], first_record["run_id"])
        self.assertEqual(snapshot["server"]["owner"], first_record["owner"])

        duplicate_start = self.handoff(
            "server", "start", "--offline", "--timeout", "60"
        )
        self.assertNotEqual(duplicate_start.returncode, 0)
        self.assertIn("already running", duplicate_start.stdout)
        self.assertEqual(
            json.loads(record_path.read_text())["run_id"], first_record["run_id"]
        )

        executed = self.handoff(
            "exec", "players", "--wait-for", "[stub-echo] players", "--timeout", "10"
        )
        self.assertEqual(executed.returncode, 0, executed.stdout + executed.stderr)
        self.assertIn("[stub-echo] players", executed.stdout)
        current_record = json.loads(record_path.read_text())
        self.assertEqual(current_record["run_id"], first_record["run_id"])
        self.assertEqual(current_record["pid"], first_record["pid"])

        stopped = self.handoff("server", "stop")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertFalse(record_path.exists())
        archived = list(record_path.parent.glob("stopped/*/runtime_server.json"))
        self.assertEqual(len(archived), 1)
        stopped_record = json.loads(archived[0].read_text())
        self.assertEqual(stopped_record["run_id"], first_record["run_id"])
        final_status = self.handoff("status")
        self.assertEqual(
            final_status.returncode, 0, final_status.stdout + final_status.stderr
        )
        self.assertEqual(json.loads(final_status.stdout)["server"]["state"], "STOPPED")
        closed = self.handoff("session-close")
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.owner_session.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
