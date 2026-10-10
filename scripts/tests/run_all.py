#!/usr/bin/env python3
"""
Convenience runner for the Nanos World middleware test suite.

Usage:
    python3 nanos-middleware/scripts/tests/run_all.py [-v]

Equivalent to `python3 -m unittest discover -s nanos-middleware/scripts/tests
-p "test_*.py"` (unit + sandbox tests). The live suites (`server_e2e.py`,
`live_e2e.py`) are manual only and are never discovered. Returns exit code 0
on success.
"""

import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

import support  # noqa: E402, F401  (bootstraps sys.path for the middleware modules)


def main():
    verbosity = 2 if "-v" in sys.argv else 1
    suite = unittest.defaultTestLoader.discover(TESTS_DIR, pattern="test_*.py")
    repo_root = os.path.dirname(os.path.dirname(TESTS_DIR))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    suite.addTests(unittest.defaultTestLoader.discover(os.path.join(repo_root, "tests"), pattern="test_*.py", top_level_dir=os.path.join(repo_root, "tests")))
    result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
