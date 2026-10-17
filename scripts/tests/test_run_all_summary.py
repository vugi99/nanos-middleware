#!/usr/bin/env python3
"""Tests for the final summary, JSON and quiet modes of run_all.py."""

import io
import itertools
import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import run_all

import support  # noqa: F401  (adds scripts/ to sys.path before imports)

RUNNER = Path(run_all.__file__).resolve()
_fixture_serial = itertools.count()


def write_fixture(directory, source):
    """Write one uniquely named fixture module into `directory`."""
    name = f"test_mw_runner_summary_{next(_fixture_serial)}"
    (Path(directory) / f"{name}.py").write_text(
        textwrap.dedent(source), encoding="utf-8"
    )
    return name


def run_main(argv):
    """Run the runner in-process and capture its stdout/stderr separately."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = run_all.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def run_cli(argv, cwd, *, merge_streams=False):
    kwargs = {
        "cwd": cwd,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if merge_streams:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.STDOUT
    else:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    return subprocess.run([sys.executable, str(RUNNER), *argv], **kwargs)


PASS_AND_SKIP = """
import unittest


class FixtureTests(unittest.TestCase):
    def test_passes(self):
        print("FIXTURE-PASS-NOISE")

    @unittest.skip("fixture skip reason")
    def test_skipped(self):
        self.fail("skipped test must not run")
"""

SKIP_REASON_SET = """
import unittest

print("FIXTURE-IMPORT-NOISE")


class SkipReasonTests(unittest.TestCase):
    def test_passes(self):
        print("FIXTURE-PASS-NOISE")

    @unittest.skip("fixture skip reason")
    def test_skipped_one(self):
        pass

    @unittest.skip("fixture skip reason")
    def test_skipped_two(self):
        pass

    @unittest.skip("other skip reason")
    def test_skipped_three(self):
        pass
"""

FAILURE_AND_ERROR = """
import unittest


class FailureAndErrorTests(unittest.TestCase):
    def test_fails(self):
        print("FIXTURE-FAILURE-CONTEXT")
        self.fail("deliberate failure")

    def test_errors(self):
        print("FIXTURE-ERROR-CONTEXT")
        raise RuntimeError("deliberate error")
"""

QUIET_FIXTURES = """
import unittest


class QuietPassTests(unittest.TestCase):
    def test_passes(self):
        print("QUIET-PASS-NOISE")


class QuietFailureTests(unittest.TestCase):
    def test_fails(self):
        print("QUIET-FAILURE-CONTEXT")
        self.fail("deliberate failure")
"""

# These write to the inherited stdout descriptor through a child process, which
# unittest's StringIO buffering cannot capture on its own.
INHERITED_CHILD_OUTPUT = """
import subprocess
import sys
import unittest

subprocess.run([sys.executable, "-c", "print('CHILD-IMPORT-NOISE')"], check=True)


class InheritedChildTests(unittest.TestCase):
    def test_passes(self):
        subprocess.run(
            [sys.executable, "-c", "print('CHILD-TEST-NOISE')"], check=True
        )
"""

FAILING_INHERITED_CHILD_OUTPUT = """
import subprocess
import sys
import unittest


class InheritedChildFailureTests(unittest.TestCase):
    def test_fails(self):
        subprocess.run(
            [sys.executable, "-c", "print('CHILD-FAILURE-NOISE')"], check=True
        )
        self.fail("deliberate failure")
"""


class RunnerSummaryTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="mw-runner-summary-")
        self.addCleanup(self._temporary.cleanup)
        self.tests_dir = self._temporary.name

    def test_default_summary_is_the_last_output_block(self):
        write_fixture(self.tests_dir, PASS_AND_SKIP)

        completed = run_cli(
            ["--tests-dir", self.tests_dir], self.tests_dir, merge_streams=True
        )

        self.assertEqual(completed.returncode, 0, completed.stdout)
        output = completed.stdout
        self.assertIn("FIXTURE-PASS-NOISE", output)
        self.assertIn("Ran 2 tests", output)
        summary_index = output.index("===== TEST SUMMARY =====")
        self.assertLess(output.index("FIXTURE-PASS-NOISE"), summary_index)
        self.assertLess(output.index("Ran 2 tests"), summary_index)
        self.assertIn("tests=2 failures=0 errors=0 skipped=1", output)
        self.assertIn("fixture skip reason: 1", output)
        self.assertEqual(output.rstrip().splitlines()[-1], "result=PASS")

    def test_default_summary_counts_failures_and_errors(self):
        write_fixture(self.tests_dir, FAILURE_AND_ERROR)

        code, stdout, _stderr = run_main(["--tests-dir", self.tests_dir])

        self.assertEqual(code, 1)
        self.assertIn("FIXTURE-FAILURE-CONTEXT", stdout)
        self.assertIn("FIXTURE-ERROR-CONTEXT", stdout)
        self.assertIn("tests=2 failures=1 errors=1 skipped=0", stdout)
        self.assertIn("skip reasons:\n  none", stdout)
        self.assertEqual(stdout.rstrip().splitlines()[-1], "result=FAIL")

    def test_json_summary_schema_and_skip_reasons(self):
        write_fixture(self.tests_dir, SKIP_REASON_SET)

        code, stdout, stderr = run_main(["--json", "--tests-dir", self.tests_dir])

        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            json.loads(stdout),
            {
                "schema_version": 1,
                "success": True,
                "counts": {
                    "tests": 4,
                    "failures": 0,
                    "errors": 0,
                    "skipped": 3,
                    "expected_failures": 0,
                    "unexpected_successes": 0,
                },
                "skip_reasons": {
                    "fixture skip reason": 2,
                    "other skip reason": 1,
                },
                "failures": [],
            },
        )
        self.assertNotIn("FIXTURE-PASS-NOISE", stdout)
        self.assertNotIn("FIXTURE-PASS-NOISE", stderr)
        self.assertNotIn("FIXTURE-IMPORT-NOISE", stdout)
        self.assertNotIn("FIXTURE-IMPORT-NOISE", stderr)

    def test_json_summary_reports_failure_details_and_exit_status(self):
        write_fixture(self.tests_dir, FAILURE_AND_ERROR)

        code, stdout, stderr = run_main(["--json", "--tests-dir", self.tests_dir])

        self.assertEqual(code, 1)
        summary = json.loads(stdout)
        self.assertFalse(summary["success"])
        self.assertEqual(summary["counts"]["tests"], 2)
        self.assertEqual(summary["counts"]["failures"], 1)
        self.assertEqual(summary["counts"]["errors"], 1)
        self.assertEqual(summary["counts"]["skipped"], 0)
        self.assertEqual(summary["skip_reasons"], {})
        self.assertEqual(
            [entry["kind"] for entry in summary["failures"]], ["failure", "error"]
        )
        self.assertTrue(summary["failures"][0]["test"].endswith(".test_fails"))
        self.assertTrue(summary["failures"][1]["test"].endswith(".test_errors"))
        self.assertIn("deliberate failure", summary["failures"][0]["traceback"])
        self.assertIn("deliberate error", summary["failures"][1]["traceback"])
        # Captured failure output belongs inside the structured traceback; it
        # must never be emitted as loose text around the JSON document.
        self.assertIn("FIXTURE-FAILURE-CONTEXT", summary["failures"][0]["traceback"])
        self.assertIn("FIXTURE-ERROR-CONTEXT", summary["failures"][1]["traceback"])
        self.assertTrue(stdout.lstrip().startswith("{"))
        self.assertTrue(stdout.rstrip().endswith("}"))
        self.assertIn("Traceback (most recent call last)", stderr)

    def test_quiet_suppresses_expected_stdout_but_keeps_failure_diagnostics(self):
        write_fixture(self.tests_dir, QUIET_FIXTURES)

        code, stdout, stderr = run_main(["--quiet", "--tests-dir", self.tests_dir])

        self.assertEqual(code, 1)
        self.assertNotIn("QUIET-PASS-NOISE", stdout)
        self.assertNotIn("QUIET-PASS-NOISE", stderr)
        self.assertIn("QUIET-FAILURE-CONTEXT", stderr)
        self.assertIn("Traceback (most recent call last)", stderr)
        self.assertIn("AssertionError: deliberate failure", stderr)
        self.assertIn("===== TEST SUMMARY =====", stdout)
        self.assertIn("tests=2 failures=1 errors=0 skipped=0", stdout)
        self.assertEqual(stdout.rstrip().splitlines()[-1], "result=FAIL")

    def test_json_ignores_inherited_child_descriptor_output(self):
        write_fixture(self.tests_dir, INHERITED_CHILD_OUTPUT)

        completed = run_cli(["--json", "--tests-dir", self.tests_dir], self.tests_dir)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        summary = json.loads(completed.stdout)
        self.assertTrue(summary["success"])
        self.assertEqual(summary["counts"]["tests"], 1)
        self.assertNotIn("CHILD-IMPORT-NOISE", completed.stdout)
        self.assertNotIn("CHILD-TEST-NOISE", completed.stdout)
        self.assertNotIn("CHILD-IMPORT-NOISE", completed.stderr)
        self.assertNotIn("CHILD-TEST-NOISE", completed.stderr)

    def test_quiet_suppresses_inherited_child_descriptor_output(self):
        write_fixture(self.tests_dir, INHERITED_CHILD_OUTPUT)

        completed = run_cli(["--quiet", "--tests-dir", self.tests_dir], self.tests_dir)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            completed.stdout.splitlines(),
            [
                "===== TEST SUMMARY =====",
                "tests=1 failures=0 errors=0 skipped=0",
                "skip reasons:",
                "  none",
                "result=PASS",
            ],
        )
        self.assertNotIn("CHILD-IMPORT-NOISE", completed.stdout + completed.stderr)
        self.assertNotIn("CHILD-TEST-NOISE", completed.stdout + completed.stderr)

    def test_default_mode_still_streams_inherited_child_output(self):
        write_fixture(self.tests_dir, INHERITED_CHILD_OUTPUT)

        completed = run_cli(["--tests-dir", self.tests_dir], self.tests_dir)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("CHILD-IMPORT-NOISE", completed.stdout)
        self.assertIn("CHILD-TEST-NOISE", completed.stdout)
        self.assertEqual(completed.stdout.rstrip().splitlines()[-1], "result=PASS")

    def test_capture_modes_keep_failing_child_output_off_stdout(self):
        write_fixture(self.tests_dir, FAILING_INHERITED_CHILD_OUTPUT)

        for mode in ("--json", "--quiet"):
            with self.subTest(mode=mode):
                completed = run_cli(
                    [mode, "--tests-dir", self.tests_dir], self.tests_dir
                )
                self.assertEqual(completed.returncode, 1)
                if mode == "--json":
                    self.assertFalse(json.loads(completed.stdout)["success"])
                else:
                    self.assertTrue(completed.stdout.rstrip().endswith("result=FAIL"))
                self.assertNotIn("CHILD-FAILURE-NOISE", completed.stdout)
                self.assertIn("CAPTURED SUBPROCESS OUTPUT", completed.stderr)
                self.assertIn("CHILD-FAILURE-NOISE", completed.stderr)

    def test_verbose_mode_remains_compatible(self):
        write_fixture(self.tests_dir, PASS_AND_SKIP)

        code, stdout, stderr = run_main(["-v", "--tests-dir", self.tests_dir])

        self.assertEqual(code, 0)
        self.assertIn("test_passes", stderr)
        self.assertIn("ok", stderr)
        self.assertEqual(stdout.rstrip().splitlines()[-1], "result=PASS")

    def test_unknown_flag_exits_two(self):
        completed = run_cli(["--not-a-runner-flag"], self.tests_dir)

        self.assertEqual(completed.returncode, 2)
        self.assertIn("unrecognized arguments", completed.stderr)


if __name__ == "__main__":
    unittest.main()
