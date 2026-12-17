import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nanos_middleware.runtime import ClientPreflightError, Runtime, RuntimeContext
from nanos_middleware.versions import client_installation, compare, installation


class VersionTests(unittest.TestCase):
    def test_build_metadata_and_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / "NanosWorldServer"
            exe.write_bytes(b"\x001.158.2\x00Failed to erase Entity #{}")
            old = installation(exe, "server")
            self.assertEqual(old["version"], "1.158.2")
            replacement = exe.with_suffix(".new")
            replacement.write_bytes(b"\x001.157.1\x00Failed to erase Entity #{}")
            replacement.replace(exe)
            new = installation(exe, "server")
            self.assertNotEqual(old["identity"], new["identity"])
            self.assertEqual(new["version"], "1.157.1")
            exe.write_bytes(b"random 1.158.2 Unreal 5.7.4")
            self.assertEqual(installation(exe, "server")["status"], "unknown")
            exe.unlink()
            self.assertEqual(installation(exe, "server")["status"], "unknown")

    def test_shipping_build_and_policies(self):
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / "NanosWorld.exe"
            exe.write_bytes(b"Unreal product version 5.7.4")
            shipping = (
                exe.parent / "NanosWorld/Binaries/Win64/NanosWorld-Win64-Shipping.exe"
            )
            shipping.parent.mkdir(parents=True)
            shipping.write_bytes(b"\x001.158.2\x00Destroying Framework.\x00")
            client = client_installation(exe)
            self.assertEqual(client["version"], "1.158.2")
            self.assertEqual(client["path"], str(shipping))
            same = dict(client)
            self.assertTrue(compare(same, client)["allowed"])
            self.assertFalse(compare(dict(same, version="1.157.1"), client)["allowed"])
            unknown = dict(same, status="unknown", version=None)
            self.assertFalse(compare(unknown, client)["allowed"])
            self.assertEqual(
                compare(unknown, client, "allow_unknown")["status"], "unknown"
            )
            self.assertTrue(compare(unknown, client, "allow_unknown")["allowed"])

    def test_changed_running_server_is_unknown_and_rejected_before_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exe = root / "NanosWorldServer"
            exe.write_bytes(b"\x001.158.2\x00Failed to erase Entity #{}")
            original = installation(exe, "server")
            client = root / "NanosWorld.exe"
            client.write_bytes(b"\x001.158.2\x00Destroying Framework.\x00")
            runtime = Runtime(
                RuntimeContext(
                    root,
                    root / ".runtime",
                    client_executable=client,
                    version_policy="reject_unknown",
                )
            )
            exe.write_bytes(b"\x001.157.1\x00Failed to erase Entity #{}")
            with patch.object(
                runtime, "_record", return_value={"installation": original}
            ):
                evidence = runtime.preflight_clients()
                self.assertEqual(evidence["status"], "unknown")
                self.assertFalse(runtime.preflight_clients("allow_unknown")["allowed"])
                with self.assertRaises(ClientPreflightError):
                    runtime.start_clients(1, 7777, skip_steam_check=True)
            self.assertEqual(runtime.owned_clients(), [])

    def test_missing_client_is_explicit_and_not_launchable_under_unknown_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = Runtime(
                RuntimeContext(
                    root, root / ".runtime", client_executable=root / "absent.exe"
                )
            )
            evidence = runtime.preflight_clients("allow_unknown")
            self.assertEqual(evidence["status"], "unknown")
            self.assertFalse(evidence["allowed"])
            self.assertEqual(evidence["client"]["path"], str(root / "absent.exe"))
            self.assertEqual(runtime.owned_clients(), [])

    def test_windows_1176_pe_version_literals_and_exe_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server_exe = root / "NanosWorldServer.exe"
            server_exe.write_bytes(
                b"5.7.4\x00\x00\x001.176.0\x00\x00\x00\x00\x00'\x00\x00\x00Player\x00\x00Destroying Framework.\x00"
            )
            client_exe = root / "NanosWorld.exe"
            client_exe.write_bytes(b"launcher")
            shipping = root / "NanosWorld/Binaries/Win64/NanosWorld-Win64-Shipping.exe"
            shipping.parent.mkdir(parents=True)
            shipping.write_bytes(b"abcdefghijkl1.176.0\x00Destroying Framework.\x00")
            self.assertEqual(installation(server_exe, "server")["version"], "1.176.0")
            self.assertEqual(client_installation(client_exe)["version"], "1.176.0")
