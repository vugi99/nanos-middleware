"""Issue #64: fail fast when Steam control state_file points at a UNC/network path."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import steam_control  # noqa: E402


class SteamUncStateFileTests(unittest.TestCase):
    """UNC/network state files refuse immediately instead of timing out."""

    def test_is_unc_path_detects_network_and_extended_unc_only(self):
        for unc in (
            r"\\wsl.localhost\Ubuntu\home\user\.logs\steam.json",
            r"\\server\share\steam.json",
            "//wsl.localhost/Ubuntu/home/user/.logs/steam.json",
            r"\\?\UNC\server\share\steam.json",
            r"\\.\UNC\server\share\steam.json",
        ):
            self.assertTrue(steam_control._is_unc_path(unc), msg=unc)

        for local in (
            r"C:\tools\nanos-middleware\.logs\steam.json",
            r"\\?\C:\tools\nanos-middleware\.logs\steam.json",
            r"\\.\C:\tools\nanos-middleware\.logs\steam.json",
            "/home/user/.logs/steam.json",
            ".logs/steam.json",
        ):
            self.assertFalse(steam_control._is_unc_path(local), msg=local)

    def test_state_lock_fails_fast_on_unc_path_on_windows(self):
        unc_state = r"\\wsl.localhost\Ubuntu\repo\.logs\steam_control_state.json"
        unc_lock = unc_state + ".lock"
        started = time.monotonic()
        with patch.object(steam_control.os, "name", "nt"):
            with self.assertRaises(steam_control.SteamError) as ctx:
                with steam_control._state_lock(unc_lock, state_path=unc_state):
                    pass
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(ctx.exception.code, "state_fs_unsupported")
        self.assertIn("msvcrt", ctx.exception.message)
        self.assertIn("wsl.localhost", ctx.exception.message)
        self.assertEqual(ctx.exception.details["state_file"], unc_state)

    @unittest.skipUnless(os.name == "nt", "msvcrt.locking is Windows-only")
    def test_state_lock_fails_fast_on_winerror_not_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "steam.json"
            lock = Path(tmp) / "steam.json.lock"
            err = OSError("not supported")
            err.winerror = 50
            fake_msvcrt = SimpleNamespace(
                LK_NBLCK=1, LK_UNLCK=2, locking=Mock(side_effect=err)
            )
            with (
                patch.object(steam_control.os, "name", "nt"),
                patch.dict(sys.modules, {"msvcrt": fake_msvcrt}),
            ):
                started = time.monotonic()
                with self.assertRaises(steam_control.SteamError) as ctx:
                    with steam_control._state_lock(lock, state_path=state):
                        pass
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertEqual(ctx.exception.code, "state_fs_unsupported")

    def test_local_state_lock_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "steam.json.lock"
            with steam_control._state_lock(lock, state_path=Path(tmp) / "steam.json"):
                self.assertTrue(lock.is_file())


if __name__ == "__main__":
    unittest.main()
