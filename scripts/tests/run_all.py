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
    --quiet        Capture fixture stdout/stderr and replay them only as part
                   of a failing test's traceback. Unittest diagnostics and the
                   final summary are still printed.
    --json         Emit exactly one machine-readable JSON summary document on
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
"""

import argparse
import contextlib
import io
import json
import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(TESTS_DIR))
JSON_SCHEMA_VERSION = 1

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


def main(argv=None, tests_dirs=None):
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    if tests_dirs is None:
        tests_dirs = [args.tests_dir] if args.tests_dir else _default_tests_dirs()
    else:
        tests_dirs = _normalize_tests_dirs(tests_dirs)

    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)

    capture = args.quiet or args.json
    suppress_stdout = (
        contextlib.redirect_stdout(io.StringIO())
        if capture
        else contextlib.nullcontext()
    )
    # Discovery imports test modules, so keep the redirect around it as well:
    # import-time fixture output must not pollute quiet or JSON output.
    with suppress_stdout:
        suite = build_suite(tests_dirs)
        result = run_suite(
            suite,
            verbosity=2 if args.verbose else 1,
            capture=capture,
        )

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
