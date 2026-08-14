#!/usr/bin/env python3
"""
Shared helpers for the Nanos World middleware test suite.

Bootstrap:
  Inserts the middleware `scripts/` directory into sys.path so the middleware
  modules (`server`, `client`, `signals`, `read_logs`, `runner`) can be
  imported as top-level modules regardless of the current working directory.

Sandboxing:
  The middleware resolves `.logs/` relative to the current directory, so every
  test MUST run from a fresh temporary directory (see SandboxTestCase). The
  real workspace `.logs/` is never touched by the unit/sandbox tiers.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

IS_WINDOWS = sys.platform.startswith("win")

STUB_SERVER_SCRIPT = """#!/usr/bin/env bash
# Nanos World server stub used by the middleware test suite.
# Emits the milestone log lines that signals.py watches for, and echoes any
# console command received on stdin back to stdout, so the IPC `exec` round
# trip is fully testable without a real server binary.
echo "SUCCESS  Server started!"
echo "SUCCESS  Server successfully connected to Steam!"
while IFS= read -r line; do
    if [ -n "$line" ]; then
        echo "[stub-echo] $line"
    fi
done
sleep 300
"""


@contextmanager
def without_env(*names):
    """Temporarily removes the given environment variables.

    Unlike `patch.dict(os.environ, {name: None})`, this works on Python 3.13,
    where os._Environ rejects None values.
    """
    saved = {name: os.environ.get(name) for name in names}
    for name in names:
        os.environ.pop(name, None)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class SandboxTestCase(unittest.TestCase):
    """Base class: every test runs in a fresh temporary working directory."""

    def setUp(self):
        self._previous_cwd = os.getcwd()
        self._sandbox_dir = tempfile.mkdtemp(prefix="mw-test-")
        os.chdir(self._sandbox_dir)

    def tearDown(self):
        os.chdir(self._previous_cwd)
        shutil.rmtree(self._sandbox_dir, ignore_errors=True)


def make_stub_server(directory):
    """Installs the bash server stub as `NanosWorldServer.sh` (plus a
    `NanosWorldServer` symlink) into `directory`.

    Both names match the process-name tokens that
    `server.find_running_server_pids()` detects in /proc. Returns the path to
    the script.
    """
    stub_path = os.path.join(directory, "NanosWorldServer.sh")
    with open(stub_path, "w", encoding="utf-8") as f:
        f.write(STUB_SERVER_SCRIPT)
    os.chmod(stub_path, 0o755)
    link_path = os.path.join(directory, "NanosWorldServer")
    if not os.path.lexists(link_path):
        os.symlink("NanosWorldServer.sh", link_path)
    return stub_path


def spawn_stub_process(directory):
    """Spawns the stub server script as a detached background process.

    Returns the PID. The caller must terminate it (e.g. os.kill(pid, 9)).
    POSIX-only: this is guarded by skipIf in the tests that use it.
    """
    stub_path = make_stub_server(directory)
    proc = subprocess.Popen(
        [stub_path],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    time.sleep(0.4)  # let /proc reflect the new process
    return proc.pid


def write_state_file(directory, data):
    """Writes .logs/server_state.json (used by signals.is_offline_mode)."""
    logs_dir = os.path.join(directory, ".logs")
    os.makedirs(logs_dir, exist_ok=True)
    with open(os.path.join(logs_dir, "server_state.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def sample_log_lines():
    """A realistic server log session: started, Steam, two players (one left)."""
    return [
        "2026-08-13 10:00:01 [Info] SUCCESS  Server started!",
        "2026-08-13 10:00:02 [Info] SUCCESS  Server successfully connected to Steam!",
        "2026-08-13 10:00:10 [Info] Player 'Alice' has connected!",
        "2026-08-13 10:00:11 [Info] Player 'Bob' has connected!",
        "2026-08-13 10:00:12 [Info] Player 'Alice' has disconnected.",
    ]


def write_server_log(directory, lines):
    """Writes the given lines into .logs/server_stdout.log in `directory`."""
    logs_dir = os.path.join(directory, ".logs")
    os.makedirs(logs_dir, exist_ok=True)
    path = os.path.join(logs_dir, "server_stdout.log")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path
