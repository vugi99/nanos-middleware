"""Framework-neutral log capture options and source limitations."""

import io
import json
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import support  # noqa: F401
import read_logs
import runner
from support import SandboxTestCase
from nanos_middleware.log_sessions import MARKER_FORMATS


class SessionCaptureCliTests(SandboxTestCase):
    def options(self, **changes):
        values = dict(
            session_id="run-a",
            session_markers=None,
            session_format="generic",
            output=None,
            target="server",
            lines=None,
            grep=None,
            since=None,
            list=False,
            clean=False,
        )
        return SimpleNamespace(**(values | changes))

    def test_incompatible_filters_are_refused_and_whole_file_is_allowed(self):
        for change in (
            dict(lines=2),
            dict(grep="x"),
            dict(since="10:00:00"),
            dict(list=True),
            dict(clean=True),
            dict(output="x", target="all"),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                read_logs.session_options(self.options(**change))
        self.assertIsNotNone(read_logs.session_options(self.options(lines=0)))
        self.assertIsNone(read_logs.session_options(self.options(session_id=None)))

    def test_custom_format_file(self):
        path = Path("markers.json")
        path.write_text(
            json.dumps(dict(start=r"begin (?P<id>\S+)", finish=r"end (?P<id>\S+)"))
        )
        markers = read_logs.session_options(self.options(session_markers=str(path)))
        self.assertEqual(markers.start, r"begin (?P<id>\S+)")

    def test_file_output_retains_id_status_and_exact_lines(self):
        source = Path("game.log")
        block = "SESSION_START id=run-a\r\nevidence\r\nSESSION_FINISH id=run-a\r\n"
        source.write_bytes(("old\n" + block + "adjacent\n").encode())
        with redirect_stderr(io.StringIO()):
            code = read_logs.read_session_file(
                source, "run-a", MARKER_FORMATS["generic"], output="capture.log"
            )
        self.assertEqual(code, 0)
        self.assertEqual(Path("capture.log").read_bytes(), block.encode())
        metadata = json.loads(Path("capture.log.metadata.json").read_text())
        self.assertEqual(metadata["session_id"], "run-a")
        self.assertEqual(metadata["status"], "complete")
        with (
            self.assertRaisesRegex(ValueError, "overwrite"),
            redirect_stderr(io.StringIO()),
        ):
            read_logs.read_session_file(
                source, "run-a", MARKER_FORMATS["generic"], output=str(source)
            )

    def test_stdout_preserves_bytes_with_windows_newline_translation(self):
        source = Path("game.log")
        block = "SESSION_START id=run-a\r\nUTF-8: caf\u00e9\t  \r\nLF line\nSESSION_FINISH id=run-a\r\n".encode("utf-8")
        source.write_bytes(block)
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="utf-8", newline="\r\n") as windows_stdout:
            with redirect_stdout(windows_stdout), redirect_stderr(io.StringIO()):
                code = read_logs.read_session_file(source, "run-a", MARKER_FORMATS["generic"])
            windows_stdout.flush()
            self.assertEqual(code, 0)
            self.assertEqual(raw.getvalue(), block)

    def test_partial_and_unavailable_client_capture_are_explicit(self):
        Path("client.log").write_text("SESSION_START id=run-a\nlive\n")
        for path, status in (
            ("client.log", "incomplete"),
            (None, "not_found"),
            ("absent.log", "unavailable"),
        ):
            output, diagnostic = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(diagnostic):
                code = read_logs.read_session_file(
                    path, "run-a", MARKER_FORMATS["generic"], target="client"
                )
            metadata = json.loads(diagnostic.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(metadata["status"], status)
            self.assertEqual(metadata["source_completeness"], "unknown")
            self.assertIn("buffers", metadata["warning"])

    def test_runner_uses_whole_owned_log_and_never_falls_back_to_tail(self):
        state = Path(".logs/standalone")
        state.mkdir(parents=True)
        log = Path("owned.log").resolve()
        block = (
            "SESSION_START id=run-a\n" + "evidence\n" * 80 + "SESSION_FINISH id=run-a\n"
        )
        log.write_bytes((block + "adjacent\n").encode())
        (state / "runtime_server.json").write_text(json.dumps(dict(log=str(log))))
        command = [
            sys.executable,
            str(Path(read_logs.__file__).with_name("runner.py")),
            "--workspace",
            self._sandbox_dir,
            "logs",
            "--session-id",
            "run-a",
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, block)
        result = subprocess.run(
            command[:-1] + ["missing"], capture_output=True, text=True, timeout=10
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(json.loads(result.stderr)["status"], "not_found")

    def test_all_targets_extract_independently_and_propagate_missing_capture(self):
        block = "SESSION_START id=run-a\nserver evidence\nSESSION_FINISH id=run-a\n"
        Path("server.log").write_bytes(block.encode())
        Path("client.log").write_text("unrelated client tail\n")
        output, diagnostic = io.StringIO(), io.StringIO()
        with (
            patch(
                "read_logs.get_server_log_path", return_value=("server.log", "active")
            ),
            patch(
                "read_logs.get_client_log_path", return_value=("client.log", "active")
            ),
            redirect_stdout(output),
            redirect_stderr(diagnostic),
            self.assertRaises(SystemExit) as exited,
        ):
            runner.main(
                [
                    "--workspace",
                    self._sandbox_dir,
                    "logs",
                    "--target",
                    "all",
                    "--session-id",
                    "run-a",
                ]
            )
        self.assertEqual(exited.exception.code, 1)
        self.assertEqual(output.getvalue(), block)
        metadata = [json.loads(line) for line in diagnostic.getvalue().splitlines()]
        self.assertEqual(
            [(item["target"], item["status"]) for item in metadata],
            [("server", "complete"), ("client", "not_found")],
        )
