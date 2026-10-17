#!/usr/bin/env python3
"""
Convenience runner for the Nanos World middleware test suite.

Usage:
    python3 nanos-middleware/scripts/tests/run_all.py [-v] [--quiet | --json]
    python3 nanos-middleware/scripts/tests/run_all.py [--tests-dir DIR]
        [-v] [--quiet | --json]

By default this is equivalent to `python3 -m unittest discover -s
nanos-middleware/scripts/tests -p "test_*.py"` plus the top-level `tests/`
directory (unit + sandbox tests). The live suites (`server_e2e.py`,
`live_e2e.py`) are manual only and are never discovered. After all fixture and
unittest output, the runner prints a final summary with test, failure, error,
skip and skip-reason counts. Exit status 0 means the run succeeded.

Modes:
    -v, --verbose  Verbose unittest output (the same as unittest's `-v`).
    --quiet        Capture fixture stdout/stderr, including output that child
                   processes inherit on the stdout descriptor, and replay it
                   only for failing tests or failed runs. Unittest diagnostics
                   and the final summary are still printed.
    --json         Emit exactly one machine-readable JSON summary document on
                   stdout, even when a fixture spawns a child that inherits
                   stdout. All human-readable unittest and fixture output is
                   routed to stderr so stdout can be parsed directly.
    --tests-dir    Discover tests from DIR instead of the default directories.
                   Intended for runner tests and small ad-hoc suites.

JSON schema (version 1, stable):
    {
      "schema_version": 1,
      "success": true,
      "counts": {
        "tests": 0,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "expected_failures": 0,
        "unexpected_successes": 0
      },
      "skip_reasons": {"reason text": 1},
      "failures": [
        {"kind": "failure", "test": "module.Class.test", "traceback": "..."}
      ]
    }

`counts.tests` is the number of tests run (skipped tests included).
`skip_reasons` maps each distinct skip reason to its count and is sorted by
reason. `failures` contains one entry per failed test followed by one entry per
errored test, each in occurrence order; `kind` is either "failure" or "error"
and `traceback` is the formatted traceback (including captured fixture output
for buffered modes).

Capture modes redirect the underlying stdout file descriptor to a temporary
file during discovery and execution, so child processes that inherit stdout
cannot corrupt the quiet summary or the JSON document. Python-level fixture
output is captured by unittest's per-test buffer and is only replayed inside
failing tests' tracebacks. Descriptor-level output is discarded on success and,
when the run fails, replayed to stderr with a bounded "CAPTURED SUBPROCESS
OUTPUT" header. Default mode leaves stdout untouched, so fixture and child
output still stream normally.
"""

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(TESTS_DIR))
JSON_SCHEMA_VERSION = 1
CAPTURED_OUTPUT_LIMIT = 16 * 1024

if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

import support  # noqa: E402, F401  (bootstraps sys.path for the middleware modules)


def _existing_directory(value):
    if not os.path.isdir(value):
        raise argparse.ArgumentTypeError(f"not a directory: {value}")
    return os.path.abspath(value)


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Run the middleware unit/sandbox test suite and print a final "
            "structured summary."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="verbose unittest output (equivalent to unittest -v)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--quiet",
        action="store_true",
        help=(
            "suppress expected fixture stdout; failing tests still show their "
            "tracebacks and captured output"
        ),
    )
    mode.add_argument(
        "--json",
        action="store_true",
        help=(
            "write one versioned JSON summary document (schema_version 1) to "
            "stdout; human-readable output goes to stderr"
        ),
    )
    parser.add_argument(
        "--tests-dir",
        type=_existing_directory,
        metavar="DIR",
        help=(
            "discover tests from DIR instead of scripts/tests and tests "
            "(default: both repository test directories)"
        ),
    )
    return parser.parse_args(argv)


def _default_tests_dirs():
    return [TESTS_DIR, os.path.join(REPO_ROOT, "tests")]


def _normalize_tests_dirs(tests_dirs):
    if isinstance(tests_dirs, (str, os.PathLike)):
        candidates = [tests_dirs]
    else:
        candidates = list(tests_dirs)
    normalized = []
    for directory in candidates:
        path = os.path.abspath(os.fspath(directory))
        if not os.path.isdir(path):
            raise FileNotFoundError(f"Test directory does not exist: {path}")
        normalized.append(path)
    return normalized


def build_suite(tests_dirs):
    """Discover `test_*.py` modules in each directory, in order."""
    suite = unittest.TestSuite()
    loader = unittest.defaultTestLoader
    for tests_dir in tests_dirs:
        suite.addTests(
            loader.discover(tests_dir, pattern="test_*.py", top_level_dir=tests_dir)
        )
    return suite


def _skip_reasons(result):
    reasons = {}
    for _test, reason in result.skipped:
        reason = reason or "(no reason given)"
        reasons[reason] = reasons.get(reason, 0) + 1
    return dict(sorted(reasons.items()))


def _counts(result):
    return {
        "tests": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "expected_failures": len(result.expectedFailures),
        "unexpected_successes": len(result.unexpectedSuccesses),
    }


def format_summary(result):
    """Format the final human-readable summary block."""
    counts = _counts(result)
    lines = [
        "===== TEST SUMMARY =====",
        "tests={tests} failures={failures} errors={errors} skipped={skipped}".format(
            **counts
        ),
        "skip reasons:",
    ]
    reasons = _skip_reasons(result)
    if reasons:
        lines.extend(f"  {reason}: {count}" for reason, count in reasons.items())
    else:
        lines.append("  none")
    lines.append("result=" + ("PASS" if result.wasSuccessful() else "FAIL"))
    return "\n".join(lines)


def build_json_summary(result):
    """Build the versioned machine-readable summary document."""
    failures = []
    for kind, entries in (("failure", result.failures), ("error", result.errors)):
        for test, traceback_text in entries:
            failures.append(
                {
                    "kind": kind,
                    "test": test.id(),
                    "traceback": traceback_text,
                }
            )
    return {
        "schema_version": JSON_SCHEMA_VERSION,
        "success": result.wasSuccessful(),
        "counts": _counts(result),
        "skip_reasons": _skip_reasons(result),
        "failures": failures,
    }


def run_suite(suite, *, verbosity, capture):
    """Run `suite`, using unittest's per-test output buffering when requested.

    Buffering suppresses passing fixtures' stdout/stderr and includes them in
    failing tests' tracebacks. It also mirrors buffered output back to the
    original stdout for failures, so the caller must keep stdout redirected
    while running a captured suite (see `main`).
    """
    return unittest.TextTestRunner(
        stream=sys.stderr, verbosity=verbosity, buffer=capture
    ).run(suite)


def _stdout_descriptor():
    try:
        return sys.stdout.fileno()
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return None


def _sync_windows_stdout_handle(descriptor):
    """Point the Win32 stdout handle at `descriptor` on Windows.

    CPython's `os.dup2` updates the CRT descriptor but not the Win32 standard
    handle that `subprocess` reads via `GetStdHandle` when stdout is inherited.
    This is best-effort and a no-op outside Windows.
    """
    if os.name != "nt" or descriptor != 1:
        return
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32")
        set_std_handle = kernel32.SetStdHandle
        set_std_handle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
        set_std_handle.restype = wintypes.BOOL
        handle = msvcrt.get_osfhandle(descriptor)
        if handle != -1:
            set_std_handle(wintypes.DWORD(-11 & 0xFFFFFFFF), wintypes.HANDLE(handle))
    except (ImportError, AttributeError, OSError, ValueError):
        pass


@contextlib.contextmanager
def _capture_stdout():
    """Capture Python stdout and writes to the inherited stdout descriptor.

    `redirect_stdout` replaces only the Python object, so a child process that
    inherits stdout keeps writing to the original descriptor. Capture modes
    redirect that descriptor to a temporary file during discovery and execution
    and restore it before the summary is printed. Yields a dict whose `text`
    entry holds the captured descriptor output after the context exits.

    When stdout has no usable descriptor (for example a StringIO in an
    in-process test), descriptor capture is skipped and only Python-level
    output is redirected.
    """
    captured = {"text": ""}
    descriptor = _stdout_descriptor()
    saved_descriptor = None
    temporary = None
    try:
        if descriptor is not None:
            sys.stdout.flush()
            saved_descriptor = os.dup(descriptor)
            temporary = tempfile.TemporaryFile(mode="w+b")
            os.dup2(temporary.fileno(), descriptor)
            _sync_windows_stdout_handle(descriptor)
        with contextlib.redirect_stdout(io.StringIO()):
            yield captured
    finally:
        try:
            if descriptor is not None and temporary is not None:
                try:
                    sys.stdout.flush()
                finally:
                    os.dup2(saved_descriptor, descriptor)
                    _sync_windows_stdout_handle(descriptor)
        finally:
            if saved_descriptor is not None:
                os.close(saved_descriptor)
            if temporary is not None:
                temporary.seek(0)
                captured["text"] = temporary.read(CAPTURED_OUTPUT_LIMIT + 1).decode(
                    "utf-8", errors="replace"
                )
                temporary.close()


def _replay_captured_output(text):
    """Replay bounded descriptor-level fixture output to stderr."""
    text = text.rstrip()
    if not text:
        return
    if len(text) > CAPTURED_OUTPUT_LIMIT:
        text = (
            text[:CAPTURED_OUTPUT_LIMIT]
            + "\n[... captured subprocess output truncated ...]"
        )
    print("===== CAPTURED SUBPROCESS OUTPUT =====", file=sys.stderr)
    print(text, file=sys.stderr)
    sys.stderr.flush()


def main(argv=None, tests_dirs=None):
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    if tests_dirs is None:
        tests_dirs = [args.tests_dir] if args.tests_dir else _default_tests_dirs()
    else:
        tests_dirs = _normalize_tests_dirs(tests_dirs)

    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)

    capture = args.quiet or args.json
    verbosity = 2 if args.verbose else 1
    if capture:
        # Discovery imports test modules, so keep the capture around it as well:
        # import-time fixture and child-process output must not reach stdout.
        with _capture_stdout() as captured:
            result = run_suite(
                build_suite(tests_dirs), verbosity=verbosity, capture=True
            )
        if not result.wasSuccessful():
            _replay_captured_output(captured["text"])
    else:
        result = run_suite(build_suite(tests_dirs), verbosity=verbosity, capture=False)

    sys.stderr.flush()
    if args.json:
        json.dump(build_json_summary(result), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        print(format_summary(result), file=sys.stdout)
    sys.stdout.flush()
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
