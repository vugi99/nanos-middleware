"""Issue #14: fresh invocation diagnostics must preserve uncertain ownership."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import standalone

import support  # noqa: F401
from support import SandboxTestCase, reserved_test_port
from nanos_middleware import Runtime, RuntimeContext, RuntimeError
from nanos_middleware.runtime import _write
from nanos_middleware.server_diagnostics import configured_ports, server_diagnostics


class ServerDiagnosticsTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self._sandbox_dir)
        self.runtime = Runtime(RuntimeContext(self.root, self.root / "state"))

    def test_free_ports_and_no_record_are_stopped(self):
        result = server_diagnostics(self.root, None, "dead")
        self.assertEqual(result, {"state": "STOPPED", "port_conflicts": []})

    def test_occupied_ports_are_untracked_in_json_and_prevent_spawn(self):
        with reserved_test_port(udp=True) as port:
            (self.root / "Config.toml").write_text(
                f"[discover]\nport={port}\nquery_port={port}\n"
            )
            # An executable exists, but no subprocess may be launched.
            name = (
                "NanosWorldServer.exe"
                if sys.platform == "win32"
                else "NanosWorldServer"
            )
            (self.root / name).write_text("fixture")
            with patch("windows_host.endpoint", return_value=None):
                result = standalone.runtime_status_snapshot(
                    self.runtime, self.root, "standalone"
                )
            self.assertEqual(result["server"]["state"], "UNTRACKED")
            self.assertTrue(result["server"]["port_conflicts"])
            self.assertEqual(
                result["session"]["state_dir"], str(self.root / ".logs/standalone")
            )
            self.assertIn("execution_context", result["session"])
            status = subprocess.run(
                [
                    sys.executable,
                    str(Path(standalone.__file__).with_name("runner.py")),
                    "--workspace",
                    str(self.root),
                    "server",
                    "status",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertIn("Status: UNTRACKED", status.stdout)
            self.assertIn("Context:", status.stdout)
            self.assertIn("Execution:", status.stdout)
            with patch("nanos_middleware.runtime.subprocess.Popen") as spawn:
                with self.assertRaisesRegex(RuntimeError, "another execution context"):
                    self.runtime.start_server()
                spawn.assert_not_called()
            self.assertFalse(self.runtime.state_path.exists())

    def test_foreign_namespace_is_inaccessible_and_stop_preserves_record(self):
        record = {
            "kind": "server",
            "platform": "linux",
            "pid": 123,
            "identity": "foreign",
            "context": str(self.runtime.context.state_dir),
            "root": str(self.root),
            "run_id": "retained-session",
            "owner": {"pid_namespace": "pid:[foreign]"},
        }
        _write(self.runtime.state_path, record)
        with patch(
            "nanos_middleware.server_diagnostics.execution_context",
            return_value={"pid_namespace": "pid:[current]"},
        ):
            self.assertEqual(self.runtime.process_status(record), "unknown")
            result = server_diagnostics(self.root, record, "unknown")
            self.assertEqual(result["state"], "INACCESSIBLE")
            with self.assertRaisesRegex(RuntimeError, "refusing termination"):
                self.runtime.stop_server(kill=True)
        self.assertEqual(json.loads(self.runtime.state_path.read_text()), record)

    def test_occupied_ports_with_dead_record_are_inaccessible(self):
        with reserved_test_port(udp=True) as port:
            record = {"ports": [["udp", port]], "run_id": "retained-session"}
            result = server_diagnostics(self.root, record, "dead")
        self.assertEqual(result["state"], "INACCESSIBLE")

    def test_effective_port_overrides_and_query_port(self):
        (self.root / "Config.toml").write_text(
            "[discover]\nport=7000\nquery_port=7001\n"
        )
        self.assertEqual(
            configured_ports(self.root, 7010, ["--port", "7020"]),
            [("tcp", 7020), ("udp", 7020), ("udp", 7001)],
        )

    def test_network_section_ports_and_query_port_cli_overrides(self):
        (self.root / "Config.toml").write_text(
            "[discover]\nname='srv'\nport=7000\nquery_port=7001\n"
            "[network]\nport=7787\nquery_port=7788\n"
        )
        # [network] (1.173.0+) takes precedence over legacy [discover].
        self.assertEqual(
            configured_ports(self.root),
            [("tcp", 7787), ("udp", 7787), ("udp", 7788)],
        )
        # --query_port and --query_port= in extra_args override Config.toml.
        self.assertEqual(
            configured_ports(
                self.root, 7797, ["--query_port", "7798"]
            ),
            [("tcp", 7797), ("udp", 7797), ("udp", 7798)],
        )
        self.assertEqual(
            configured_ports(
                self.root, None, ["--port=7807", "--query_port=7808"]
            ),
            [("tcp", 7807), ("udp", 7807), ("udp", 7808)],
        )

    def test_server_section_fallback_ports(self):
        (self.root / "Config.toml").write_text(
            "[server]\nport=7100\nquery_port=7101\n"
        )
        self.assertEqual(
            configured_ports(self.root),
            [("tcp", 7100), ("udp", 7100), ("udp", 7101)],
        )
