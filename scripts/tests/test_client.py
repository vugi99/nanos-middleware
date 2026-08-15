#!/usr/bin/env python3
"""Unit tests for client.py (pure logic, no real Nanos binaries)."""

import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from support import SandboxTestCase

import client


class ResolveClientPathTests(unittest.TestCase):
    def test_explicit_existing_path(self):
        with patch("client.os.path.exists", return_value=True):
            self.assertEqual(client.resolve_client_path("/tmp/NanosWorld.exe"), "/tmp/NanosWorld.exe")

    def test_explicit_missing_path_returned_as_is(self):
        with patch("client.os.path.exists", return_value=False):
            self.assertEqual(
                client.resolve_client_path("C:\\Missing\\NanosWorld.exe"),
                "C:\\Missing\\NanosWorld.exe",
            )

    def test_default_linux_path_used(self):
        with patch("client.sys.platform", "linux"):
            with patch("client.os.path.exists", return_value=True):
                self.assertEqual(client.resolve_client_path(), client.DEFAULT_CLIENT_PATH_WSL)

    def test_default_drive_fallback(self):
        expected = "/mnt/d/Program Files (x86)/Steam/steamapps/common/nanos-world/NanosWorld.exe"
        with patch("client.sys.platform", "linux"):
            with patch("client.os.path.exists", side_effect=lambda p: p == expected):
                self.assertEqual(client.resolve_client_path(), expected)

    def test_default_windows_path(self):
        with patch("client.sys.platform", "win32"):
            self.assertEqual(client.resolve_client_path(), client.DEFAULT_CLIENT_PATH_WIN)


class ResolveConnectAddressTests(unittest.TestCase):
    def test_win32_returns_unchanged(self):
        with patch("client.sys.platform", "win32"):
            self.assertEqual(client.resolve_connect_address("127.0.0.1:7777"), "127.0.0.1:7777")

    def test_non_loopback_unchanged(self):
        with patch("client.sys.platform", "linux"):
            self.assertEqual(client.resolve_connect_address("192.168.1.5:7777"), "192.168.1.5:7777")

    def test_loopback_rewritten_to_wsl_ip(self):
        with patch("client.sys.platform", "linux"):
            with patch("client.get_wsl_ip", return_value="172.20.1.2"):
                self.assertEqual(client.resolve_connect_address("127.0.0.1:7777"), "172.20.1.2:7777")
                self.assertEqual(client.resolve_connect_address("localhost:7777"), "172.20.1.2:7777")
                self.assertEqual(client.resolve_connect_address("::1:7777"), "172.20.1.2:7777")

    def test_loopback_without_wsl_ip_unchanged(self):
        with patch("client.sys.platform", "linux"):
            with patch("client.get_wsl_ip", return_value=None):
                self.assertEqual(client.resolve_connect_address("127.0.0.1:7777"), "127.0.0.1:7777")

    def test_empty_connect_unchanged(self):
        with patch("client.sys.platform", "linux"):
            self.assertEqual(client.resolve_connect_address(""), "")


class GetWslIpTests(unittest.TestCase):
    def test_hostname_i_first_non_loopback(self):
        res = SimpleNamespace(returncode=0, stdout="127.0.0.1 172.20.1.2 172.20.1.3\n")
        with patch("client.sys.platform", "linux"):
            with patch("client.subprocess.run", return_value=res):
                self.assertEqual(client.get_wsl_ip(), "172.20.1.2")

    def test_ip_addr_fallback(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == "hostname":
                return SimpleNamespace(returncode=1, stdout="")
            return SimpleNamespace(
                returncode=0,
                stdout="2: eth0: <BROADCAST,MULTICAST,UP>\n    inet 127.0.0.1/8 scope host lo\n    inet 172.20.1.2/16 brd 172.20.255.255\n",
            )

        with patch("client.sys.platform", "linux"):
            with patch("client.subprocess.run", side_effect=fake_run):
                self.assertEqual(client.get_wsl_ip(), "172.20.1.2")

    def test_windows_returns_none(self):
        with patch("client.sys.platform", "win32"):
            self.assertIsNone(client.get_wsl_ip())


class ClientsStateTests(SandboxTestCase):
    def test_roundtrip(self):
        self.assertEqual(client.load_clients_state(), [])
        client.save_clients_state([{"pid": 1, "light": True}])
        self.assertEqual(client.load_clients_state(), [{"pid": 1, "light": True}])

    def test_corrupt_file_returns_empty_list(self):
        os.makedirs(".logs", exist_ok=True)
        with open(client.CLIENTS_STATE_FILE, "w") as f:
            f.write("{not json")
        self.assertEqual(client.load_clients_state(), [])


class StopClientsTests(SandboxTestCase):
    def test_no_targets_prints_and_resets_state(self):
        client.save_clients_state([{"pid": 1}])
        with patch("client.find_running_client_pids", return_value=[]):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertTrue(client.stop_clients())
        self.assertIn("No running target", out.getvalue())
        self.assertEqual(client.load_clients_state(), [])

    def test_graceful_shutdown_path(self):
        client.save_clients_state([{"pid": 5}])
        with patch("client.find_running_client_pids", side_effect=[[5], [], []]):
            with patch("client.subprocess.run") as run:
                with patch("client.time.sleep", lambda s: None):
                    with patch("client.time.time", side_effect=[100.0, 100.5, 104.0]):
                        out = io.StringIO()
                        with redirect_stdout(out):
                            self.assertTrue(client.stop_clients())
        run.assert_called_once()
        self.assertIn("exited gracefully", out.getvalue())
        self.assertNotIn("Forcing taskkill", out.getvalue())
        self.assertEqual(client.load_clients_state(), [])

    def test_force_termination_path(self):
        client.save_clients_state([{"pid": 5}])
        with patch("client.find_running_client_pids", side_effect=[[5], [5], [5]]):
            with patch("client.subprocess.run") as run:
                with patch("client.time.sleep", lambda s: None):
                    with patch("client.time.time", side_effect=[100.0, 100.5, 104.0]):
                        out = io.StringIO()
                        with redirect_stdout(out):
                            self.assertTrue(client.stop_clients())
        self.assertEqual(run.call_count, 2)
        self.assertIn("Forcing taskkill", out.getvalue())


class ResolveRealClientPidTests(unittest.TestCase):
    def test_returns_new_pid(self):
        with patch("client.find_running_client_pids", side_effect=[[], [123]]):
            with patch("client.time.sleep", lambda s: None):
                with patch("client.time.time", side_effect=[100.0, 100.1, 100.2]):
                    self.assertEqual(client.resolve_real_client_pid(prev_pids=[]), 123)

    def test_timeout_returns_none(self):
        with patch("client.find_running_client_pids", return_value=[]):
            with patch("client.time.sleep", lambda s: None):
                with patch("client.time.time", side_effect=[100.0, 111.0]):
                    self.assertIsNone(client.resolve_real_client_pid(prev_pids=[9]))


class ClientStatusTests(SandboxTestCase):
    def test_stopped(self):
        with patch("client.find_running_client_pids", return_value=[]):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertFalse(client.client_status())
        self.assertIn("STOPPED", out.getvalue())

    def test_running(self):
        client.save_clients_state(
            [{"pid": 7, "spawn_time": 1000, "timeout": 300, "light": True, "connect": "127.0.0.1:7777"}]
        )
        with patch("client.find_running_client_pids", return_value=[7]):
            with patch("client.time.time", return_value=1060):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(client.client_status())
        text = out.getvalue()
        self.assertIn("RUNNING", text)
        self.assertIn("light (-nullrhi -log)", text)
        self.assertIn("uptime: 60s", text)
        self.assertIn("auto-stop in 240s", text)

    def test_running_auto_stop_clamped_at_zero(self):
        client.save_clients_state(
            [{"pid": 7, "spawn_time": 1000, "timeout": 30, "light": True, "connect": "127.0.0.1:7777"}]
        )
        with patch("client.find_running_client_pids", return_value=[7]):
            with patch("client.time.time", return_value=2000):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertTrue(client.client_status())
        self.assertIn("auto-stop in 0s", out.getvalue())


if __name__ == "__main__":
    unittest.main()
