"""Host broker routing without requiring systemd in CI."""

import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import durable_session
from support import SandboxTestCase, make_stub_server


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux host broker")
class DurableSessionTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.session = durable_session.DurableSession(self._sandbox_dir)

    def test_bootstrap_uses_user_manager_and_never_falls_back(self):
        with (
            patch.object(self.session, "active", side_effect=[False, True]),
            patch.object(self.session, "request", return_value={"exit_code": 0}),
            patch(
                "durable_session.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as launch,
        ):
            self.session.start()
        command = launch.call_args.args[0]
        self.assertEqual(command[:2], ["systemd-run", "--user"])
        self.assertIn("--property=KillMode=process", command)
        self.assertEqual(command[-1], "serve")
        with (
            patch.object(self.session, "active", return_value=False),
            patch(
                "durable_session.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, "", "no host manager"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "no sandbox fallback"):
                self.session.start()

    def test_restart_requires_exact_owned_unit_configuration(self):
        command = " ".join(
            [
                sys.executable,
                str(Path(durable_session.__file__).resolve()),
                "--workspace",
                str(self.session.root),
                "serve",
            ]
        )
        properties = (
            "LoadState=loaded\nTransient=yes\nKillMode=process\n"
            f"WorkingDirectory={self.session.root}\nExecStart={{ argv[]={command} ; }}\n"
        )
        with patch(
            "durable_session.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess([], 0, properties, ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ],
        ) as execute:
            self.session.restart_owned_unit()
        self.assertEqual(
            execute.call_args.args[0],
            ["systemctl", "--user", "start", self.session.unit],
        )
        for foreign in [
            properties.replace("Transient=yes", "Transient=no"),
            properties.replace("KillMode=process", "KillMode=control-group"),
            properties.replace(command, "/foreign/executable"),
        ]:
            with patch(
                "durable_session.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, foreign, ""),
            ) as execute:
                with self.assertRaisesRegex(
                    RuntimeError, "identity could not be verified"
                ):
                    self.session.restart_owned_unit()
                self.assertEqual(execute.call_count, 1)

    def test_unavailable_host_and_insecure_directory_refused(self):
        with self.assertRaisesRegex(RuntimeError, "not active"):
            self.session.request(["status"])
        self.session.directory.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "0700"):
            self.session.prepare()

    def test_invalid_deadlines_refused(self):
        for value in [0, -1, float("nan"), float("inf")]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.session.request(["status"], timeout=value)

    def test_uncertain_request_is_not_replayed(self):
        with patch.object(self.session, "active", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "delivery/completion unknown"):
                self.session.request(["exec", "one-side-effect"], timeout=0.05)
        requests = self.session.requests.read_text().splitlines()
        self.assertEqual(len(requests), 1)
        self.assertEqual(json.loads(requests[0])["argv"], ["exec", "one-side-effect"])
        with self.assertRaisesRegex(RuntimeError, "not active"):
            self.session.request(["status"])
        self.assertEqual(self.session.requests.read_text().splitlines(), requests)

    def test_request_waits_for_result_after_acceptance(self):
        def respond(_):
            request = json.loads(self.session.requests.read_text().splitlines()[-1])
            with self.session.responses.open("a", encoding="utf-8") as stream:
                for event in (
                    {"event": "accepted", "id": request["id"]},
                    {"event": "result", "id": request["id"], "exit_code": 0, "output": "done"},
                ):
                    stream.write(json.dumps(event) + "\n")

        with (
            patch.object(self.session, "active", return_value=True),
            patch("durable_session.time.sleep", side_effect=respond),
        ):
            reply = self.session.request(["status"], timeout=2)
        self.assertEqual(reply["event"], "result")
        self.assertEqual(reply["output"], "done")

    def test_stale_or_foreign_health_is_not_running(self):
        self.session.prepare()
        for health in [
            {},
            [],
            {
                "unit": self.session.unit,
                "workspace": str(self.session.root),
                "updated": 0,
            },
            {
                "unit": "foreign",
                "workspace": str(self.session.root),
                "updated": time.time(),
            },
        ]:
            self.session.health.write_text(json.dumps(health))
            self.assertFalse(self.session.active())

    def test_broker_survives_controller_exit_and_preserves_peer(self):
        make_stub_server(self._sandbox_dir)
        broker = subprocess.Popen(
            [
                sys.executable,
                durable_session.__file__,
                "--workspace",
                self._sandbox_dir,
                "serve",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        peer = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        controller = None
        try:
            deadline = time.monotonic() + 10
            while not self.session.active() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.session.active())
            controller = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import sys,json,time; sys.path.insert(0,sys.argv[1]); "
                    "from durable_session import DurableSession; "
                    "print(json.dumps(DurableSession(sys.argv[2]).request(['server','start','--offline','--timeout','60'])),flush=True); "
                    "time.sleep(60)",
                    str(Path(durable_session.__file__).parent),
                    self._sandbox_dir,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            reply = json.loads(controller.stdout.readline())
            self.assertEqual(reply["exit_code"], 0, reply)
            controller.terminate()
            controller.wait(timeout=5)
            fresh = durable_session.DurableSession(self._sandbox_dir)
            status = fresh.request(["server", "status"])
            self.assertIn("RUNNING", status["output"])
            mismatch = fresh.request(["exec", "should-not-run"], expected_server_port=1)
            self.assertNotEqual(mismatch["exit_code"], 0)
            self.assertIn("SERVER_REATTACH_REFUSED", mismatch["output"])
            state = (
                Path(self._sandbox_dir) / ".logs" / "standalone" / "runtime_server.json"
            )
            record = json.loads(state.read_text())
            host_pid = record["host"]["pid"]
            # The host periodically rewrites memory metrics. Pause only this
            # owned stub host so it cannot overwrite the forged fixture.
            os.kill(host_pid, signal.SIGSTOP)
            original = None
            try:
                deadline = time.monotonic() + 2
                while "State:\tT" not in Path(f"/proc/{host_pid}/status").read_text():
                    if time.monotonic() >= deadline:
                        self.fail("Owned stub host did not stop")
                    time.sleep(0.01)
                original = state.read_text()
                record = json.loads(original)
                record["identity"] = "foreign-process"
                state.write_text(json.dumps(record))
                refused = fresh.request(["exec", "should-not-run"])
                self.assertNotEqual(refused["exit_code"], 0)
                self.assertIn("identity", refused["output"])
            finally:
                if original is not None:
                    state.write_text(original)
                os.kill(host_pid, signal.SIGCONT)

            echo = fresh.request(
                [
                    "exec",
                    "players",
                    "--wait-for",
                    "[stub-echo] players",
                    "--timeout",
                    "10",
                ]
            )
            self.assertEqual(echo["exit_code"], 0, echo)
            self.assertIn("[stub-echo] players", echo["output"])
            self.assertEqual(fresh.request(["server", "stop"])["exit_code"], 0)
            self.assertIsNone(peer.poll())
        finally:
            if self.session.active():
                self.session.request(["server", "stop"])
                self.session.request(["session-close"])
            if broker.poll() is None:
                broker.terminate()
            broker.communicate(timeout=10)
            for process in (controller, peer):
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            if controller is not None:
                controller.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
