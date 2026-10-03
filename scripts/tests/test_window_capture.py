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
        # The shipping process is also a valid root: it owns the render window,
        # so a client whose tracked PID resolved to it must still be scoped in.
        self.assertEqual(host.descendant_pids(processes, [2]), {2, 3})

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

    def test_game_window_class_names_cover_real_client(self):
        # The shipped client reports its own executable name, not UnrealWindow.
        for class_name in ("UnrealWindow", "NanosWorld-Win64-Shipping", "nanosworld"):
            self.assertIn(class_name.lower(), host.GAME_WINDOW_CLASSES)
        self.assertNotIn("chrome_widgetwin_1", host.GAME_WINDOW_CLASSES)

    def test_client_area_splice_replaces_only_the_client_region(self):
        # 4x3 window (16-byte rows); client columns 1..2 in row 1, row 2 is past
        # the bottom. Row 1 spans frame[16:32], so the client part is [20:28].
        frame = bytearray([1] * (4 * 3 * 4))
        content = bytearray([2] * (4 * 3 * 4))
        self.assertEqual(host.copy_client_area(frame, content, 4, 3, 1, 1, 3, 2), 1)
        self.assertEqual(bytes(frame[16:20]), bytes([1] * 4))        # left border kept
        self.assertEqual(bytes(frame[20:28]), bytes([2] * 8))        # client columns spliced
        self.assertEqual(bytes(frame[28:32]), bytes([1] * 4))        # right border kept
        self.assertEqual(bytes(frame[0:16]) + bytes(frame[32:]), bytes([1] * 32))  # other rows kept

    def test_client_area_splice_clamps_and_rejects_bad_buffers(self):
        # Entirely off-window client rectangle contributes nothing.
        self.assertEqual(host.copy_client_area(bytearray(4), bytearray(4), 1, 1, 5, 5, 9, 9), 0)
        self.assertEqual(host.copy_client_area(bytearray(4), bytearray(4), 1, 1, 0, 0, 0, 0), 0)
        # A client rectangle larger than the window is clamped, not an error.
        self.assertEqual(host.copy_client_area(bytearray(4), bytearray(4), 1, 1, 0, 0, 9, 9), 1)
        for bad in (b"short", bytearray(4 * 4 + 4)):
            with self.assertRaises(ValueError):
                host.copy_client_area(bytearray(4 * 4), bytearray(bad), 1, 1, 0, 0, 1, 1)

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

    @patch.object(capture.client, "load_clients_state")
    @patch.object(capture, "_call_host", return_value={"width": 1, "height": 1})
    def test_light_clients_are_refused_before_capture(self, call_host, state):
        state.return_value = [{"pid": 8, "light": False}, {"pid": 9, "light": True}]
        with self.assertRaisesRegex(capture.CaptureError, "light mode"):
            capture.capture_window("/tmp/out.png", client_pid=9)
        # A tracked full client is still allowed while a light one exists.
        self.assertEqual(capture.capture_window("/tmp/out.png", client_pid=8)["width"], 1)
        # Untargeted capture is refused too, naming the offending PID.
        with self.assertRaisesRegex(capture.CaptureError, "9"):
            capture.capture_window("/tmp/out.png")
        call_host.assert_called_once()

    @patch.object(capture.client, "load_clients_state", return_value=[{"pid": 8, "light": False}])
    @patch.object(capture, "_call_host", return_value={"width": 1, "height": 1})
    def test_frame_option_reaches_the_host(self, call_host, _state):
        capture.capture_window("/tmp/out.png", client_pid=8, frame=False)
        self.assertIs(call_host.call_args.args[0]["frame"], False)
        capture.capture_window("/tmp/out.png", client_pid=8)
        self.assertIs(call_host.call_args.args[0]["frame"], True)
        for bad in (0, 1, "yes", None):
            with self.assertRaises(capture.CaptureError):
                capture.capture_window("/tmp/out.png", client_pid=8, frame=bad)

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

    def test_host_rejects_non_boolean_frame(self):
        window = {"hwnd": 10, "pid": 5, "kind": "game", "minimized": False}
        with patch.object(host, "scoped_windows", return_value=[window]):
            for frame in (0, 1, "true", [], None):
                with self.assertRaisesRegex(ValueError, "frame"):
                    host.handle_request({"roots": [5], "action": "capture", "hwnd": 10,
                                         "output": "shot.png", "frame": frame})
            with patch.object(host, "screenshot", return_value={}) as shot:
                host.handle_request({"roots": [5], "action": "capture", "hwnd": 10,
                                     "output": "shot.png", "frame": False})
                self.assertIs(shot.call_args.args[2], False)
                host.handle_request({"roots": [5], "action": "capture", "hwnd": 10,
                                     "output": "shot.png"})
                self.assertIs(shot.call_args.args[2], True)


if __name__ == "__main__":
    unittest.main()
