"""Pure validation and host protocol tests; never captures the desktop."""

import json
import struct
import subprocess
import unittest
import zlib
from unittest.mock import patch

import support  # noqa: F401
import window_capture as capture
import windows_capture_host as host


class WindowCaptureTests(unittest.TestCase):
    def test_descendants_are_scoped_and_root_must_be_launcher(self):
        processes = [{"pid": 1, "parent": 0, "name": "NanosWorld.exe"},
                     {"pid": 2, "parent": 1, "name": "NanosWorld-Win64-Shipping.exe"},
                     {"pid": 3, "parent": 2, "name": "cef.exe"},
                     {"pid": 4, "parent": 0, "name": "other.exe"},
                     {"pid": 5, "parent": 4, "name": "NanosWorld.exe"}]
        self.assertEqual(host.descendant_pids(processes, [1]), {1, 2, 3})
        self.assertEqual(host.descendant_pids(processes, [4]), set())
        self.assertEqual(host.descendant_pids(processes, [99]), set())

    def test_selection_refuses_other_windows_and_ambiguity(self):
        windows = [{"hwnd": 10, "kind": "game", "minimized": False},
                   {"hwnd": 11, "kind": "devtools", "minimized": False},
                   {"hwnd": 12, "kind": "other", "minimized": False}]
        self.assertEqual(host.select_window(windows)["hwnd"], 10)
        self.assertEqual(host.select_window(windows, kind="devtools")["hwnd"], 11)
        with self.assertRaisesRegex(ValueError, "No matching"):
            host.select_window(windows, hwnd=99)
        with self.assertRaisesRegex(ValueError, "Multiple"):
            host.select_window(windows, kind="any")
        windows[0]["minimized"] = True
        with self.assertRaisesRegex(ValueError, "minimized"):
            host.select_window(windows)

    def test_png_rgb_channels_and_chunks(self):
        png = host.encode_png(1, 1, bytes([3, 2, 1, 255]))
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        chunks = {}
        offset = 8
        while offset < len(png):
            size = struct.unpack("!I", png[offset:offset + 4])[0]
            kind = png[offset + 4:offset + 8]
            payload = png[offset + 8:offset + 8 + size]
            crc = struct.unpack("!I", png[offset + 8 + size:offset + 12 + size])[0]
            self.assertEqual(crc, zlib.crc32(kind + payload))
            chunks[kind] = payload
            offset += size + 12
        self.assertEqual(zlib.decompress(chunks[b"IDAT"]), bytes([0, 1, 2, 3]))
        for dimensions in [(0, 1), (1, 0), (100000, 100000)]:
            with self.assertRaises(ValueError):
                host.encode_png(*dimensions, b"")
        with self.assertRaises(ValueError):
            host.encode_png(1, 1, b"bad")

    @patch.object(capture.client, "load_clients_state")
    def test_requires_tracked_client_pid(self, state):
        state.return_value = [{"pid": 8}, {"pid": 9}, {"pid": True}]
        self.assertEqual(capture._tracked_pids(None), [8, 9])
        self.assertEqual(capture._tracked_pids(9), [9])
        for pid in (1, True, -1, "8"):
            with self.assertRaises(capture.CaptureError):
                capture._tracked_pids(pid)
        state.return_value = []
        with self.assertRaisesRegex(capture.CaptureError, "No tracked"):
            capture._tracked_pids(None)

    @patch.object(capture, "_python_command", return_value=["python.exe"])
    @patch.object(capture, "_windows_path", return_value="host.py")
    @patch.object(capture.subprocess, "run")
    def test_host_success_and_error_and_timeout(self, run, _path, _python):
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "result": []}), "")
        self.assertEqual(capture._call_host({"action": "list"}, 10, None), [])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), {"action": "list", "timeout": 8})
        run.return_value = subprocess.CompletedProcess([], 1, '{"ok":false,"error":"closed"}', "")
        with self.assertRaisesRegex(capture.CaptureError, "closed"):
            capture._call_host({}, 10, None)
        run.return_value = subprocess.CompletedProcess([], 1, "not JSON", "broken")
        with self.assertRaisesRegex(capture.CaptureError, "broken"):
            capture._call_host({}, 10, None)
        run.side_effect = subprocess.TimeoutExpired("host", 10)
        with self.assertRaisesRegex(capture.CaptureError, "timed out"):
            capture._call_host({}, 10, None)
        for timeout in (True, 0, -1, 121):
            with self.assertRaises(capture.CaptureError):
                capture._call_host({}, timeout, None)

    def test_host_request_validation_before_os_calls(self):
        for roots in ([], [True], [-1], "1", list(range(1, 66))):
            with self.assertRaises(ValueError):
                host.handle_request({"roots": roots, "action": "list"})
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            host.handle_request({"roots": [1], "action": "audio"})
        with patch.object(host, "scoped_windows", return_value=[]):
            for output in (None, "file.jpg", ""):
                with self.assertRaises(ValueError):
                    host.handle_request({"roots": [1], "action": "capture", "output": output})


if __name__ == "__main__":
    unittest.main()
