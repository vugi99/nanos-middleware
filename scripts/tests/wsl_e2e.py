#!/usr/bin/env python3
"""Manual live WSL regression: Linux server, durable Windows clients.

Bootstrap `runner.py host start` outside the sandbox, then run this suite inside
the sandbox. With --require-blocked-interop, direct Windows execution must fail.
Uses middleware for real client readiness. Restores Config.toml and stops only
the clients in this run's two ownership contexts. Never auto-discovered.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: E402, F401
import client
import client_processes
import runtime
import server
import signals
import windows_host
from support import zero_packages_config_toml


def require(name, value):
    print(f"[{'PASS' if value else 'FAIL'}] {name}", flush=True)
    if not value:
        raise RuntimeError(name)


def worker(context, *argv):
    result = subprocess.run([sys.executable, str(Path(client.__file__).with_name('runner.py')),
                             '--workspace', str(Path.cwd()), '--client-context', context, *argv],
                            capture_output=True, text=True, timeout=60)
    print(result.stdout, end='', flush=True)
    require('short lived runner: ' + ' '.join(argv), result.returncode == 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--require-blocked-interop', action='store_true')
    args = parser.parse_args()
    if sys.platform != 'linux' or not os.environ.get('WSL_DISTRO_NAME'):
        parser.error('Run with Linux Python inside WSL')
    require('durable Windows host ready', windows_host.available())
    try:
        direct = subprocess.run(['powershell.exe', '-NoProfile', '-Command', 'exit 0'],
                                capture_output=True, text=True, timeout=10)
        blocked = direct.returncode != 0
    except (OSError, subprocess.TimeoutExpired):
        blocked = True
    if args.require_blocked_interop:
        require('direct WSL interop unavailable (regression reproduced)', blocked)
    print(f'Direct Windows execution blocked: {blocked}', flush=True)
    processes = client_processes.snapshot()
    if processes is None or processes or server.find_running_server_pids() or runtime.read_state():
        print('ABORT: Active/inaccessible runtime or saved server state; inspect ownership first.')
        return 2
    prefix = 'wsl-live-' + uuid.uuid4().hex[:10]
    contexts = [prefix + '-a', prefix + '-b']
    original_context = os.environ.get('NANOS_CLIENT_CONTEXT')
    original_config = Path('Config.toml').read_bytes()
    try:
        with zero_packages_config_toml():
            config = Path('Config.toml')
            config.write_text(config.read_text().replace('packages = [\n    ]', 'packages = ["middleware"]'), encoding='utf-8')
            require('Linux offline server start', server.start_server(offline=True, timeout=300))
            require('server ready', signals.wait_for({'server_ready': True}, 1, 60) == 0)
            os.environ['NANOS_CLIENT_CONTEXT'] = contexts[0]
            worker(contexts[0], 'client', 'start', '--light', '--timeout', '240')
            first = client.load_clients_state()[0]
            require('client ready after Linux launcher exited', signals.wait_for({'client_ready': True}, 1, 90) == 0)
            require('Shipping PID verified', client_processes.matches(first, client_processes.snapshot()) is True)
            require('health monitor active', first['health_monitor'])
            require('local server generation recorded', first['server_instance_id'] == runtime.read_state()['instance_id'])
            worker(contexts[0], 'client', 'status')
            worker(contexts[0], 'windows', 'list', '--pid', str(first['pid']))
            os.environ['NANOS_CLIENT_CONTEXT'] = contexts[1]
            worker(contexts[1], 'client', 'start', '--light', '--timeout', '60')
            second = client.load_clients_state()[0]
            require('two clients ready', signals.wait_for({'client_ready': True}, 2, 90) == 0)
            require('contexts own different clients', first['pid'] != second['pid'])
            os.environ['NANOS_CLIENT_CONTEXT'] = contexts[0]
            worker(contexts[0], 'client', 'stop')
            require('first client exited', client_processes.matches(first, client_processes.snapshot()) is False)
            require('second context still alive', client_processes.matches(second, client_processes.snapshot()) is True)
            os.environ['NANOS_CLIENT_CONTEXT'] = contexts[1]
            require('durable watcher disconnects client', signals.wait_for({'client_disconnected': True}, 1, 90) == 0)
            require('second client exited', client_processes.matches(second, client_processes.snapshot()) is False)
            worker(contexts[1], 'client', 'stop')
            require('Linux owner retired dead watcher client state', client.load_clients_state() == [])
            health = Path('.logs', f"client_health_{second['pid']}.json")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if health.exists() and json.loads(health.read_text()).get('code') == 'CLIENT_EXITED':
                    break
                time.sleep(0.1)
            require('durable monitor recorded exit', health.exists() and json.loads(health.read_text()).get('code') == 'CLIENT_EXITED')
            require('host survives all Linux launchers', windows_host.available())
        require('Config.toml restored', Path('Config.toml').read_bytes() == original_config)
        print('ALL WSL LIVE CHECKS PASSED', flush=True)
        return 0
    finally:
        for context in contexts:
            os.environ['NANOS_CLIENT_CONTEXT'] = context
            client.stop_clients()
        server.stop_server()
        if original_context is None:
            os.environ.pop('NANOS_CLIENT_CONTEXT', None)
        else:
            os.environ['NANOS_CLIENT_CONTEXT'] = original_context


if __name__ == '__main__':
    sys.exit(main())
