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
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.dirname(TESTS_DIR)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)
for _e2e_dir in (
    os.path.join(TESTS_DIR, "e2e", "server"),
    os.path.join(TESTS_DIR, "e2e", "all"),
):
    if _e2e_dir not in sys.path:
        sys.path.append(_e2e_dir)

IS_WINDOWS = sys.platform.startswith("win")
if not hasattr(signal, "SIGKILL"):
    signal.SIGKILL = 9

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

TEST_CONFIG_TOML = """\
# Test configuration written by the live e2e suites (server_e2e.py /
# live_e2e.py). Zero packages are loaded on purpose so the middleware is
# tested against the built-in console commands only (no agent-tools / lua_run).
[discover]
    name = "nanos world server (e2e test)"
    description = ""
    language = "global"
    announce = false

[network]
    ip = "0.0.0.0"
    port = 7777
    query_port = 7778
    steam_relay = false

[general]
    max_players = 64
    max_held_connections = 0
    password = ""

[game]
    map = "default-blank-map"
    game_mode = ""
    packages = [
    ]
    assets = [
    ]
    loading_screen = ""

[vault]
    download = "none"
    full_assets = false

[debug]
    log_level = 1
    async_log = false
    profiling = false

[optimization]
    max_tick_rate = 30
    max_sync_rate = 30
    max_send_rate = 1024
    max_file_transfer_rate = 1024
    max_http_transfer_rate = 0
    distance_optimization = 4

[secrets]
    token = ""
    tebex_secret = ""

[custom_settings]
"""


@contextmanager
def zero_packages_config_toml():
    """Context manager: swaps the workspace root Config.toml for a 0-package
    test configuration and restores the original file on exit.

    The live e2e suites must pass with zero packages loaded (the built-in
    console commands must not depend on any custom package, e.g. agent-tools'
    lua_run), so they control Config.toml themselves instead of inheriting the
    user's packages. The original content is always restored, even on failure.
    """
    path = os.path.join(os.getcwd(), "Config.toml")
    original = None
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            original = f.read()
    with open(path, "w", encoding="utf-8") as f:
        f.write(TEST_CONFIG_TOML)
    try:
        yield
    finally:
        if original is None:
            if os.path.exists(path):
                os.remove(path)
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(original)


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


@contextmanager
def reserved_test_port(*, udp=False):
    """Select a port usable by every protocol the fixture will probe."""
    last_error = None
    # An automatic UDP allocation can repeatedly land in a TCP exclusion
    # range on Windows. Explicit, distinct candidates avoid repeating it.
    for candidate in (0, *random.sample(range(1024, 65536), 127)):
        sockets = []
        try:
            # Windows TCP and UDP excluded ranges can differ. Let UDP choose
            # an eligible port first, then check TCP at that same number.
            first = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
            sockets.append(first)
            first.bind(('127.0.0.1', candidate))
            port = first.getsockname()[1]
            if udp:
                tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sockets.append(tcp)
                tcp.bind(('127.0.0.1', port))
        except OSError as exc:
            last_error = exc
            for listener in sockets:
                listener.close()
            continue
        try:
            yield port
        finally:
            for listener in sockets:
                listener.close()
        return
    raise OSError("Cannot allocate a test port usable by the required protocols") from last_error


class SandboxTestCase(unittest.TestCase):
    """Base class: every test runs in a fresh temporary working directory."""

    def setUp(self):
        self._previous_cwd = os.getcwd()
        self._sandbox_dir = tempfile.mkdtemp(prefix="mw-test-")
        os.chdir(self._sandbox_dir)
        # Unit fixtures must not inspect or share live installation ports.
        import server
        self._previous_cmd_port = server.CMD_PORT
        self._previous_ipc_env = os.environ.get("NANOS_MIDDLEWARE_IPC_PORT")
        with ExitStack() as ports:
            game = ports.enter_context(reserved_test_port(udp=True))
            query = ports.enter_context(reserved_test_port(udp=True))
            command = ports.enter_context(reserved_test_port())
            server.CMD_PORT = command
            os.environ["NANOS_MIDDLEWARE_IPC_PORT"] = str(command)
            with open('Config.toml', 'w', encoding='utf-8') as stream:
                stream.write(f'[network]\nport={game}\nquery_port={query}\n')

    def tearDown(self):
        import server
        server.CMD_PORT = self._previous_cmd_port
        if self._previous_ipc_env is None:
            os.environ.pop("NANOS_MIDDLEWARE_IPC_PORT", None)
        else:
            os.environ["NANOS_MIDDLEWARE_IPC_PORT"] = self._previous_ipc_env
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
