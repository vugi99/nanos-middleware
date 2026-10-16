#!/usr/bin/env python3
"""Unit tests for read_logs.py (log discovery, fallbacks, filtering, cleanup)."""

import io
import os
import posixpath
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import support  # noqa: F401  (adds scripts/ to sys.path)
import read_logs
from support import SandboxTestCase, without_env


def _touch(path, content="x"):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _empty(path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("")


class ServerLogPathTests(SandboxTestCase):
    def test_active_stdout_log(self):
        _touch(".logs/server_stdout.log", "hello")
        path, status = read_logs.get_server_log_path()
        self.assertEqual(status, "active output")
        self.assertTrue(path.endswith("server_stdout.log"))

    def test_core_log_fallback_when_stdout_empty(self):
        _empty(".logs/server_stdout.log")
        _touch(".logs/NanosWorldCore.log", "core")
        path, status = read_logs.get_server_log_path()
        self.assertEqual(status, "active core log")

    def test_root_core_log_fallback(self):
        _empty(".logs/server_stdout.log")
        _touch("NanosWorldCore.log", "root")
        path, status = read_logs.get_server_log_path()
        self.assertEqual(status, "root core log")

    def test_archived_fallback_newest_non_empty(self):
        _empty(".logs/server_stdout.log")
        _touch(".logs/NanosWorldCore_2026.08.13_10.00.00.log", "old")
        _touch(".logs/NanosWorldCore_2026.08.13_10.00.01.log", "newer")
        path, status = read_logs.get_server_log_path()
        self.assertEqual(status, "archived (NanosWorldCore_2026.08.13_10.00.01.log)")

    def test_nothing_found(self):
        path, status = read_logs.get_server_log_path()
        self.assertIsNone(path)
        self.assertIn("No server log files found", status)


class ClientLogPathTests(SandboxTestCase):
    def test_active_log_preferred(self):
        log_dir = os.path.join(self._sandbox_dir, "Logs")
        _touch(os.path.join(log_dir, "NanosWorldCore.log"), "active")
        _touch(os.path.join(log_dir, "NanosWorldCore_2026.08.13_10.00.01.log"), "archive")
        with patch("read_logs.resolve_client_log_dir", return_value=log_dir):
            path, status = read_logs.get_client_log_path()
        self.assertEqual(status, "active")
        self.assertTrue(path.endswith("NanosWorldCore.log"))

    def test_archived_fallback_when_active_empty(self):
        log_dir = os.path.join(self._sandbox_dir, "Logs")
        _empty(os.path.join(log_dir, "NanosWorldCore.log"))
        _touch(os.path.join(log_dir, "NanosWorldCore_2026.08.13_10.00.01.log"), "archive")
        with patch("read_logs.resolve_client_log_dir", return_value=log_dir):
            path, status = read_logs.get_client_log_path()
        self.assertEqual(status, "archived (NanosWorldCore_2026.08.13_10.00.01.log)")

    def test_missing_directory(self):
        with patch("read_logs.resolve_client_log_dir", return_value=os.path.join(self._sandbox_dir, "Nope")):
            path, status = read_logs.get_client_log_path()
        self.assertIsNone(path)
        self.assertIn("does not exist", status)


class ResolveClientLogDirTests(SandboxTestCase):
    def test_localappdata_env(self):
        base = os.path.join(self._sandbox_dir, "AppData", "Local")
        os.makedirs(base, exist_ok=True)
        with patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\tester\AppData\Local"}, clear=False):
            with patch("read_logs.to_wsl_path", return_value=base):
                result = read_logs.resolve_client_log_dir()
        self.assertEqual(result, os.path.join(base, "NanosWorld", "Saved", "Logs"))

    def test_wslvar_fallback(self):
        base = os.path.join(self._sandbox_dir, "AppData", "Local")
        target = os.path.join(base, "NanosWorld", "Saved", "Logs")
        os.makedirs(target, exist_ok=True)
        res = SimpleNamespace(returncode=0, stdout=b"C:\\Users\\tester\\AppData\\Local")
        with without_env("LOCALAPPDATA"):
            with patch("read_logs.sys.platform", "linux"):
                with patch("read_logs.to_wsl_path", return_value=base):
                    with patch("read_logs.subprocess.run", return_value=res):
                        self.assertEqual(read_logs.resolve_client_log_dir(), target)

    def test_cmd_exe_echo_fallback(self):
        base = os.path.join(self._sandbox_dir, "AppData", "Local")
        target = os.path.join(base, "NanosWorld", "Saved", "Logs")
        os.makedirs(target, exist_ok=True)
        results = [
            SimpleNamespace(returncode=1, stdout=b""),
            SimpleNamespace(returncode=0, stdout=b"C:\\Users\\tester\\AppData\\Local"),
        ]
        with without_env("LOCALAPPDATA"):
            with patch("read_logs.sys.platform", "linux"):
                with patch("read_logs.to_wsl_path", return_value=base):
                    with patch("read_logs.subprocess.run", side_effect=results):
                        self.assertEqual(read_logs.resolve_client_log_dir(), target)

    def test_users_scan_fallback(self):
        with without_env('LOCALAPPDATA'), patch("read_logs.os.path.join", posixpath.join):
            with patch("read_logs.sys.platform", "linux"):
                with patch("read_logs.os.path.exists", side_effect=self._fake_users_exists):
                    with patch("read_logs.os.listdir", return_value=["alexa", "other"]):
                        with patch("read_logs.subprocess.run", side_effect=FileNotFoundError):
                            result = read_logs.resolve_client_log_dir()
        self.assertEqual(result, "/mnt/c/Users/alexa/AppData/Local/NanosWorld/Saved/Logs")

    def _fake_users_exists(self, path):
        if path == "/mnt/c/Users":
            return True
        return path.endswith("alexa/AppData/Local/NanosWorld/Saved/Logs")

    def test_expanduser_fallback(self):
        # The fallback path keeps backslashes as-is (native Windows form).
        with without_env("LOCALAPPDATA"):
            with patch("read_logs.sys.platform", "win32"):
                result = read_logs.resolve_client_log_dir()
        self.assertTrue(result.endswith(r"AppData\Local\NanosWorld\Saved\Logs"))


class ResolveClientSavedDirTests(unittest.TestCase):
    def test_returns_parent_of_log_dir(self):
        with patch("read_logs.resolve_client_log_dir", return_value="/mnt/c/Users/u/AppData/Local/NanosWorld/Saved/Logs"):
            self.assertEqual(
                read_logs.resolve_client_saved_dir(),
                "/mnt/c/Users/u/AppData/Local/NanosWorld/Saved",
            )


class ReadLogFileTests(SandboxTestCase):
    def _write(self, lines):
        path = os.path.join(self._sandbox_dir, "x.log")
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        return path

    def test_line_limit_tails_only(self):
        path = self._write([f"line-{i}" for i in range(50)])
        buf = io.StringIO()
        with redirect_stdout(buf):
            read_logs.read_log_file(path, lines=5)
        self.assertIn("line-45", buf.getvalue())
        self.assertNotIn("line-0", buf.getvalue())

    def test_grep_case_insensitive(self):
        path = self._write(["Alpha line", "beta line", "GAMMA line"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            read_logs.read_log_file(path, lines=0, grep_pattern="gamma")
        self.assertIn("GAMMA line", buf.getvalue())
        self.assertNotIn("Alpha", buf.getvalue())

    def test_missing_file(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            read_logs.read_log_file(os.path.join(self._sandbox_dir, "nope.log"))
        self.assertIn("File not found", buf.getvalue())


class SinceKeyTests(unittest.TestCase):
    def test_empty_and_none_return_none(self):
        self.assertIsNone(read_logs._since_key(None))
        self.assertIsNone(read_logs._since_key(""))
        self.assertIsNone(read_logs._since_key("   "))

    def test_time_only(self):
        self.assertEqual(read_logs._since_key("10:00:05"), ("time", "10:00:05"))

    def test_full_timestamp(self):
        self.assertEqual(
            read_logs._since_key("2026-08-13 10:00:05"),
            ("full", "2026-08-13 10:00:05"),
        )


class LineMatchesSinceTests(unittest.TestCase):
    def test_no_key_matches_everything(self):
        self.assertTrue(read_logs._line_matches_since("anything", None))

    def test_full_timestamp_filter(self):
        key = ("full", "2026-08-13 10:00:05")
        self.assertFalse(read_logs._line_matches_since("2026-08-13 10:00:00 INFO x", key))
        self.assertTrue(read_logs._line_matches_since("2026-08-13 10:00:05 INFO y", key))
        self.assertTrue(read_logs._line_matches_since("2026-08-13 10:00:10 INFO z", key))

    def test_time_only_filter(self):
        key = ("time", "10:00:05")
        self.assertFalse(read_logs._line_matches_since("2026-08-13 10:00:00 INFO x", key))
        self.assertTrue(read_logs._line_matches_since("2026-08-13 10:00:05 INFO y", key))

    def test_continuation_lines_without_timestamp_are_kept(self):
        key = ("full", "2026-08-13 10:00:05")
        self.assertTrue(read_logs._line_matches_since("\tcontinued stack trace", key))


class ReadLogFileSinceTests(SandboxTestCase):
    def test_since_filters_full_timestamp(self):
        path = os.path.join(self._sandbox_dir, "x.log")
        lines = [
            "2026-08-13 10:00:00 INFO first",
            "2026-08-13 10:00:05 INFO second",
            "2026-08-13 10:00:10 INFO third",
        ]
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            read_logs.read_log_file(path, lines=0, since="2026-08-13 10:00:05")
        text = buf.getvalue()
        self.assertNotIn("first", text)
        self.assertIn("second", text)
        self.assertIn("third", text)

    def test_since_filters_time_only(self):
        path = os.path.join(self._sandbox_dir, "x.log")
        lines = [
            "2026-08-13 10:00:00 INFO first",
            "2026-08-13 10:00:05 INFO second",
        ]
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            read_logs.read_log_file(path, lines=0, since="10:00:05")
        text = buf.getvalue()
        self.assertNotIn("first", text)
        self.assertIn("second", text)


class WaitForPatternTests(SandboxTestCase):
    def _write(self, content):
        path = os.path.join(self._sandbox_dir, "x.log")
        with open(path, "wb") as f:
            f.write(content.encode("utf-8"))
        return path

    def test_matches_existing_line_from_offset_zero(self):
        path = self._write("2026-08-15 10:00:00 Summary: 1 passes, 0 errors.\n")
        matched, line = read_logs.wait_for_pattern("Summary:", 5, log_path=path, start_offset=0)
        self.assertTrue(matched)
        self.assertIn("Summary:", line)

    def test_case_insensitive_match(self):
        path = self._write("INFO the END marker\n")
        matched, line = read_logs.wait_for_pattern("end marker", 5, log_path=path, start_offset=0)
        self.assertTrue(matched)

    def test_ignores_lines_before_start_offset(self):
        path = self._write("pre-existing Summary: old\n")
        offset = os.path.getsize(path)
        with open(path, "ab") as f:
            f.write(b"new line without keyword\n")
        with patch("read_logs.time.time", side_effect=[100.0, 101.0]):
            matched, line = read_logs.wait_for_pattern("Summary:", 1, log_path=path, start_offset=offset)
        self.assertFalse(matched)
        self.assertIsNone(line)

    def test_timeout_returns_false(self):
        path = self._write("nothing to see here\n")
        with patch("read_logs.time.time", side_effect=[100.0, 101.0]):
            matched, line = read_logs.wait_for_pattern("missing pattern", 1, log_path=path, start_offset=0)
        self.assertFalse(matched)
        self.assertIsNone(line)

    def test_empty_pattern_returns_false(self):
        path = self._write("anything\n")
        matched, line = read_logs.wait_for_pattern("", 1, log_path=path, start_offset=0)
        self.assertFalse(matched)
        self.assertIsNone(line)

    def test_missing_log_returns_false(self):
        with patch("read_logs.time.time", side_effect=[100.0, 101.0]):
            with patch("read_logs.time.sleep", lambda s: None):
                matched, line = read_logs.wait_for_pattern(
                    "x", 1, log_path=os.path.join(self._sandbox_dir, "nope.log"), start_offset=0
                )
        self.assertFalse(matched)
        self.assertIsNone(line)


class CleanLogsTests(SandboxTestCase):
    def test_removes_watcher_and_rotated_logs(self):
        os.makedirs(".logs", exist_ok=True)
        _empty(".logs/watcher_123.log")
        _touch(".logs/watcher_456.log", "data")
        _touch(".logs/server_stdout_1711111111.log", "rotated")
        _touch(".logs/keep_me.log", "keep")
        buf = io.StringIO()
        with redirect_stdout(buf):
            read_logs.clean_logs()
        self.assertIn("Cleaned up 3", buf.getvalue())
        self.assertFalse(os.path.exists(".logs/watcher_123.log"))
        self.assertFalse(os.path.exists(".logs/watcher_456.log"))
        self.assertFalse(os.path.exists(".logs/server_stdout_1711111111.log"))
        self.assertTrue(os.path.exists(".logs/keep_me.log"))

    def test_no_logs_dir(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            read_logs.clean_logs()
        self.assertIn("No .logs directory", buf.getvalue())


class ListClientLogsTests(SandboxTestCase):
    def test_lists_newest_first(self):
        log_dir = os.path.join(self._sandbox_dir, "Logs")
        old = os.path.join(log_dir, "NanosWorldCore_2026.08.12_10.00.00.log")
        new = os.path.join(log_dir, "NanosWorldCore_2026.08.13_10.00.00.log")
        _touch(old, "old")
        _touch(new, "new")
        os.utime(old, (1000000, 1000000))
        os.utime(new, (2000000, 2000000))
        buf = io.StringIO()
        with patch("read_logs.resolve_client_log_dir", return_value=log_dir):
            with redirect_stdout(buf):
                read_logs.list_client_logs()
        text = buf.getvalue()
        self.assertIn("NanosWorldCore_2026.08.13_10.00.00.log", text)
        self.assertIn("NanosWorldCore_2026.08.12_10.00.00.log", text)
        self.assertLess(text.index("2026.08.13"), text.index("2026.08.12"))


if __name__ == "__main__":
    unittest.main()

class CompletionFileTests(SandboxTestCase):
    def test_existing_file_does_not_satisfy_wait(self):
        from pathlib import Path
        path = Path('report.json')
        path.write_text('old')
        before = read_logs.file_stamp(path)
        self.assertFalse(read_logs.wait_for_file(path, 0, before)[0])

    def test_new_file_and_updated_file_satisfy_wait(self):
        from pathlib import Path
        path = Path('report.json')
        before = read_logs.file_stamp(path)
        path.write_text('new')
        self.assertTrue(read_logs.wait_for_file(path, 0, before)[0])
        before = read_logs.file_stamp(path)
        os.utime(path, ns=(before + 1_000_000, before + 1_000_000))
        self.assertTrue(read_logs.wait_for_file(path, 0, before)[0])

    def test_max_age_rejects_stale_changed_file(self):
        from pathlib import Path
        path = Path('report.json')
        path.write_text('old')
        os.utime(path, (1, 1))
        self.assertFalse(read_logs.wait_for_file(path, 0, None, max_age=1)[0])

    def test_timeout_tail_excludes_pre_command_output(self):
        from pathlib import Path
        path = Path('log.txt')
        path.write_text('old summary\n')
        offset = path.stat().st_size
        with path.open('a', newline='') as stream:
            stream.write('new report path\n')
        self.assertEqual(read_logs.command_tail(path, offset), 'new report path\n')


class ClientLogAttributionTests(SandboxTestCase):
    """Client-target host logs are machine-global and never per-client evidence."""

    def _client_log(self, content):
        path = os.path.join(self._sandbox_dir, "client.log")
        with open(path, "wb") as stream:
            stream.write(content)
        return path

    def test_client_target_is_labelled_unqualified_global(self):
        attribution = read_logs.client_log_attribution("client")
        self.assertEqual(attribution["attribution"], "unqualified_global")
        self.assertFalse(attribution["per_client_evidence"])
        self.assertIn("not attributed", attribution["detail"])
        server = read_logs.client_log_attribution("server")
        self.assertEqual(server["attribution"], "owned_server_log")
        self.assertFalse(server["per_client_evidence"])

    def test_client_read_labels_attribution_and_strips_nul_padding(self):
        path = self._client_log(b"line one\x00\x00\nline two\n")
        output = io.StringIO()
        with redirect_stdout(output):
            read_logs.read_log_file(path, lines=0, target="client")
        text = output.getvalue()
        self.assertIn("unqualified global host log", text)
        self.assertIn("removed 2 NUL padding bytes", text)
        self.assertIn("line two", text)
        self.assertNotIn("\x00", text)

    def test_server_read_does_not_claim_client_attribution(self):
        path = self._client_log(b"server line\n")
        output = io.StringIO()
        with redirect_stdout(output):
            read_logs.read_log_file(path, lines=0, target="server")
        self.assertNotIn("unqualified global host log", output.getvalue())

    def test_missing_client_file_reports_unavailable_without_output(self):
        output = io.StringIO()
        with redirect_stdout(output):
            read_logs.read_log_file(
                os.path.join(self._sandbox_dir, "absent.log"), target="client"
            )
        self.assertIn("File not found", output.getvalue())

    def test_client_session_capture_metadata_is_unqualified_and_bounded(self):
        import json
        from pathlib import Path

        from nanos_middleware.log_sessions import MARKER_FORMATS

        path = self._client_log(
            b"SESSION_START id=abc\npayload\x00\x00\nSESSION_FINISH id=abc\n"
        )
        destination = os.path.join(self._sandbox_dir, "capture.txt")
        output = io.StringIO()
        with redirect_stdout(output):
            code = read_logs.read_session_file(
                path,
                "abc",
                MARKER_FORMATS["generic"],
                target="client",
                output=destination,
            )
        self.assertEqual(code, 0)
        metadata = json.loads(
            Path(destination + ".metadata.json").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["attribution"], "unqualified_global")
        self.assertFalse(metadata["per_client_evidence"])
        self.assertIn("Unreal buffers writes", metadata["warning"])
        self.assertEqual(metadata["nul_padding_removed"], 2)
        self.assertNotIn("\x00", Path(destination).read_text(encoding="utf-8"))

    def test_inaccessible_client_session_source_is_unavailable_not_empty(self):
        import json
        from pathlib import Path

        from nanos_middleware.log_sessions import MARKER_FORMATS

        directory = os.path.join(self._sandbox_dir, "unreadable")
        os.makedirs(directory)
        destination = os.path.join(self._sandbox_dir, "capture.txt")
        output = io.StringIO()
        with redirect_stdout(output):
            code = read_logs.read_session_file(
                directory,
                "abc",
                MARKER_FORMATS["generic"],
                target="client",
                output=destination,
            )
        self.assertEqual(code, 1)
        metadata = json.loads(
            Path(destination + ".metadata.json").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["status"], "unavailable")
        self.assertFalse(metadata["per_client_evidence"])
        self.assertTrue(metadata["error"])
        self.assertEqual(Path(destination).read_text(encoding="utf-8"), "")
