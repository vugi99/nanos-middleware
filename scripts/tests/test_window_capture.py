"""Pure validation and host protocol tests; never captures the desktop."""

import json
import os
import struct
import subprocess
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import window_capture as capture
import windows_capture_host as host
from support import SandboxTestCase


class WindowCaptureTests(SandboxTestCase):
    def test_runtime_records_use_shipping_identity_for_capture(self):
        record = {'pid': 42, 'identity': 'creation', 'run_id': 'abc', 'verified_tree': True,
                  'processes': [{'pid': 41, 'identity': 'launcher', 'executable': 'launcher.exe'},
                                {'pid': 42, 'identity': 'creation', 'executable': 'shipping.exe'}]}
        with patch('client.load_clients_state', return_value=[record]):
            converted = capture._tracked_clients()[0]
        self.assertEqual(converted['identity'], {'created': 'creation', 'executable': 'shipping.exe'})
        self.assertEqual(converted['launch_marker'], '-nanos-session-abc')
        self.assertEqual(record['identity'], 'creation')
        with patch('client.load_clients_state', return_value=[dict(record, tree_uncertain=True)]):
            with self.assertRaises(capture.CaptureError):
                capture._tracked_clients()

    def test_native_capture_refuses_reused_runtime_pid(self):
        entry = {'pid': 42, 'identity': {'created': 'old', 'executable': 'shipping.exe'},
                 'launch_marker': '-nanos-session-abc'}
        current = {'pid': 42, 'created': 'new', 'executable': 'shipping.exe', 'command': '-nanos-session-abc'}
        with patch('client_processes.snapshot', return_value={42: current}), \
                patch.object(host, 'scoped_windows') as windows:
            with self.assertRaisesRegex(ValueError, 'identity'):
                host.handle_request({'action': 'list', 'roots': [42], 'identities': [entry]})
        windows.assert_not_called()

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


class CaptureWindowSelectionTests(SandboxTestCase):
    """capture_window() argument handling, isolated from the host platform.

    These reach the real `_windows_path` (which shells out to `wslpath`, absent
    on native-Linux CI) and the real filesystem, so the platform seam is mocked
    and outputs land in the sandbox directory instead of a fixed path.
    """

    @patch.object(capture, "_windows_path", return_value=r"C:\out.png")
    @patch.object(capture, "_call_host", return_value={"width": 1, "height": 1})
    @patch.object(capture.client, "load_clients_state")
    def test_light_clients_are_refused_before_capture(self, state, call_host, _path):
        state.return_value = [{"pid": 8, "light": False}, {"pid": 9, "light": True}]
        with self.assertRaisesRegex(capture.CaptureError, "light mode"):
            capture.capture_window("out.png", client_pid=9)
        # A tracked full client is still allowed while a light one exists.
        self.assertEqual(capture.capture_window("out.png", client_pid=8)["width"], 1)
        # Untargeted capture is refused too, naming the offending PID.
        with self.assertRaisesRegex(capture.CaptureError, "9"):
            capture.capture_window("out.png")
        call_host.assert_called_once()

    @patch.object(capture, "_windows_path", return_value=r"C:\out.png")
    @patch.object(capture, "_call_host", return_value={"width": 1, "height": 1})
    @patch.object(capture.client, "load_clients_state", return_value=[{"pid": 8, "light": False}])
    def test_frame_option_reaches_the_host(self, _state, call_host, windows_path):
        capture.capture_window("out.png", client_pid=8, frame=False)
        self.assertIs(call_host.call_args.args[0]["frame"], False)
        # The output path still goes through the host-platform translation.
        windows_path.assert_called_once_with(Path("out.png").resolve())
        capture.capture_window("out.png", client_pid=8)
        self.assertIs(call_host.call_args.args[0]["frame"], True)
        for bad in (0, 1, "yes", None):
            with self.assertRaises(capture.CaptureError):
                capture.capture_window("out.png", client_pid=8, frame=bad)

    @patch.object(capture, "_windows_path", return_value=r"C:\out.png")
    @patch.object(capture, "_call_host", return_value={"width": 1, "height": 1})
    @patch.object(capture.client, "load_clients_state", return_value=[{"pid": 8, "light": False}])
    def test_output_must_be_png_and_parent_is_created(self, _state, _host, _path):
        with self.assertRaisesRegex(capture.CaptureError, "png"):
            capture.capture_window("out.jpg", client_pid=8)
        result = capture.capture_window("nested/deeper/shot.png", client_pid=8)
        self.assertTrue(os.path.isdir("nested/deeper"))
        self.assertEqual(result["output"], str(Path("nested/deeper/shot.png").resolve()))


if __name__ == "__main__":
    unittest.main()

class CrashHealthTests(unittest.TestCase):
    def test_fatal_body_is_reported_before_crash_reporter_and_bounded(self):
        processes = [
            {'pid': 1, 'parent': 0, 'name': 'NanosWorld.exe'},
            {'pid': 2, 'parent': 1, 'name': 'NanosWorld-Win64-Shipping.exe'},
            {'pid': 4, 'parent': 2, 'name': 'CrashReportClient.exe'},
            {'pid': 9, 'parent': 0, 'name': 'Other.exe'},
        ]
        dialog = {'pid': 2, 'hwnd': 100, 'title': 'UE', 'class': 'Other',
                  'text': 'Fatal error! Unhandled Exception: EXCEPTION_ACCESS_VIOLATION\n' + 'stack\n' * 3000}
        detail = host.crash_diagnostic(processes, [dialog], [1])
        self.assertIn('EXCEPTION_ACCESS_VIOLATION', detail)
        self.assertIn('PID 2 HWND 100', detail)
        self.assertLessEqual(len(detail), 8192)
        self.assertEqual(host.crash_diagnostic(processes, [{**dialog, 'pid': 9}], [1]),
                         'Crash reporter PID 4 (CrashReportClient.exe)')

    def test_monitor_recovers_from_status_publication_failure(self):
        import tempfile
        from unittest.mock import MagicMock

        kernel = MagicMock()
        kernel.OpenProcess.return_value = 123
        kernel.WaitForSingleObject.side_effect = [258, 0]
        processes = [{'pid': 42, 'parent': 0, 'name': 'NanosWorld.exe'}]
        publish = host.atomic
        attempts = []

        def flaky_publish(output, state):
            attempts.append(dict(state))
            if len(attempts) == 1:
                raise PermissionError('UNC reader holds status file')
            publish(output, state)

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(host.ct, 'WinDLL', return_value=kernel, create=True), \
                patch.object(host, 'disable_quick_edit', return_value=True) as guard, \
                patch.object(host, 'process_snapshot', return_value=processes), \
                patch.object(host, 'scoped_windows', return_value=[]), \
                patch.object(host, 'atomic', side_effect=flaky_publish), \
                patch.object(host.time, 'sleep'), patch('builtins.print'):
            output = Path(directory, 'health.json')
            host.monitor_client(42, 100, output)
            state = json.loads(output.read_text())

        self.assertEqual(len(attempts), 2)
        self.assertEqual(state['code'], 'CLIENT_EXITED')
        self.assertEqual(guard.call_count, 2)
        kernel.CloseHandle.assert_called_once_with(123)

    def test_monitor_retains_steam_dialog_as_readiness_failure(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        import windows_capture_host as host

        kernel = MagicMock()
        kernel.OpenProcess.return_value = 123
        kernel.WaitForSingleObject.return_value = 258
        processes = [{'pid': 42, 'parent': 0, 'name': 'NanosWorld.exe'}]
        windows = [{'pid': 42, 'hwnd': 100, 'title': 'nanos world',
                    'class': '#32770', 'text': 'Please launch Steam first.'}]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(host.ct, 'WinDLL', return_value=kernel, create=True), \
                patch.object(host, 'disable_quick_edit', return_value=True), \
                patch.object(host, 'process_snapshot', return_value=processes), \
                patch.object(host, 'scoped_windows', return_value=windows):
            output = Path(directory, 'health.json')
            host.monitor_client(42, 100, output)
            state = json.loads(output.read_text())
        self.assertEqual(state['code'], 'STEAM_NOT_RUNNING')
        self.assertIn('Start Steam', state['detail'])
        kernel.CloseHandle.assert_called_once_with(123)

    def test_steam_launch_dialog_checks_body_and_client_scope(self):
        from windows_capture_host import steam_diagnostic
        processes = [
            {'pid': 1, 'parent': 0, 'name': 'NanosWorld.exe'},
            {'pid': 2, 'parent': 1, 'name': 'NanosWorld-Win64-Shipping.exe'},
            {'pid': 3, 'parent': 0, 'name': 'Other.exe'},
        ]
        dialog = {'pid': 2, 'hwnd': 100, 'title': 'nanos world',
                  'class': '#32770', 'text': 'Please launch Steam first.'}
        self.assertIn('Please launch Steam first', steam_diagnostic(processes, [dialog], [1]))
        self.assertIsNone(steam_diagnostic(processes, [{**dialog, 'pid': 3}], [1]))
        self.assertIsNone(steam_diagnostic(processes, [{**dialog, 'text': 'Connected to Steam'}], [1]))

    def test_modal_and_crash_reporter_are_scoped(self):
        from windows_capture_host import crash_diagnostic
        processes = [
            {'pid': 1, 'parent': 0, 'name': 'NanosWorld.exe'},
            {'pid': 2, 'parent': 1, 'name': 'NanosWorld-Win64-Shipping.exe'},
            {'pid': 3, 'parent': 0, 'name': 'Other.exe'},
        ]
        for title, cls in [('Fatal error!', 'Other'), ('Warning', '#32770'), ('Game has crashed', 'Other')]:
            window = {'pid': 2, 'hwnd': 100, 'title': title, 'class': cls}
            self.assertIsNotNone(crash_diagnostic(processes, [window], [1]))
            self.assertIsNone(crash_diagnostic(processes, [{**window, 'pid': 3}], [1]))
        self.assertIsNotNone(crash_diagnostic(processes + [
            {'pid': 4, 'parent': 2, 'name': 'CrashReportClient.exe'}], [], [1]))
        self.assertIsNone(crash_diagnostic(processes + [
            {'pid': 4, 'parent': 3, 'name': 'CrashReportClient.exe'}], [], [1]))

    def test_quick_edit_guard_preserves_other_console_flags(self):
        from unittest.mock import MagicMock

        import windows_capture_host as host
        kernel = MagicMock()
        kernel.CreateFileW.return_value = 123
        def read_mode(handle, mode):
            mode._obj.value = 0x47
            return True
        kernel.GetConsoleMode.side_effect = read_mode
        self.assertTrue(host.disable_quick_edit(kernel, 42))
        kernel.SetConsoleMode.assert_called_once_with(123, 0x87)
        kernel.CloseHandle.assert_called_once_with(123)
        self.assertEqual(kernel.FreeConsole.call_count, 2)

    def test_monitor_retains_access_violation_exit_code(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        import windows_capture_host as host
        kernel = MagicMock()
        kernel.OpenProcess.return_value = 123
        kernel.WaitForSingleObject.return_value = 0
        def exit_code(handle, code):
            code._obj.value = 0xC0000005
            return True
        kernel.GetExitCodeProcess.side_effect = exit_code
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(host.ct, 'WinDLL', return_value=kernel, create=True), \
                patch.object(host, 'disable_quick_edit', return_value=True), \
                patch.object(host, 'process_snapshot', return_value=[
                    {'pid': 42, 'parent': 0, 'name': 'NanosWorld.exe'}]):
            output = Path(directory, 'health.json')
            host.monitor_client(42, 100, output)
            state = json.loads(output.read_text())
        self.assertEqual(state['code'], 'CLIENT_EXITED')
        self.assertEqual(state['exit_code'], '0xC0000005')
        self.assertEqual(state['quick_edit_disabled_pids'], [42])
        kernel.CloseHandle.assert_called_once_with(123)
