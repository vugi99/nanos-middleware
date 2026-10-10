"""Durable Windows client bridge using authenticated workspace file requests.

Start outside a sandbox once; clients then use it without WSL interoperability.
The host accepts client operations only, never arbitrary commands or scripts.
"""

import base64
import ctypes
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import runtime


class HostError(OSError):
    """Host unavailable or operation unconfirmed; callers must preserve state."""


def directory():
    return Path('.logs/windows-host').resolve()


def atomic(path, value):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value), encoding='utf-8')
        deadline = time.monotonic() + 2
        while True:
            try:
                temporary.replace(path)
                break
            except PermissionError:
                # Windows/UNC readers can briefly deny replacement of an open file.
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    finally:
        temporary.unlink(missing_ok=True)


def publish(value):
    root = directory()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic(root / 'host.json', value)


def endpoint(max_age=5):
    if sys.platform == 'win32':
        return None
    try:
        value = json.loads((directory() / 'host.json').read_text(encoding='utf-8'))
        if value.get('token') and (max_age is None or 0 <= time.time() - value['heartbeat'] < max_age):
            return value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def available():
    return endpoint() is not None


def request(action, payload=None, timeout=15, host=None):
    host = host or endpoint()
    if host is None:
        raise HostError('Windows host bridge unavailable; run runner.py host start outside the sandbox')
    root = directory()
    request_id = uuid.uuid4().hex
    incoming, outgoing = root / (request_id + '.request'), root / (request_id + '.reply')
    expires = time.time() + timeout
    atomic(incoming, {'id': request_id, 'token': host['token'], 'action': action,
                      'payload': payload or {}, 'expires': expires})
    try:
        while time.time() < expires:
            try:
                reply = json.loads(outgoing.read_text(encoding='utf-8'))
            except FileNotFoundError:
                time.sleep(0.05)
                continue
            if reply.get('id') != request_id or reply.get('token') != host['token']:
                raise HostError('Invalid Windows host reply')
            if not reply.get('ok'):
                raise HostError(reply.get('error', 'Windows host operation failed'))
            return reply['result']
        raise HostError(f'Windows host {action} timed out; delivery may have occurred; inspect client status before retrying')
    finally:
        incoming.unlink(missing_ok=True)
        outgoing.unlink(missing_ok=True)


def dispatch(action, payload, executable):
    if action == 'runtime_installation':
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from nanos_middleware.versions import client_installation
        return client_installation(executable)
    import client
    import client_processes

    if action in ('runtime_snapshot', 'runtime_actions', 'runtime_executable'):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from nanos_middleware.runtime import _windows_actions, _windows_snapshot
        if action == 'runtime_executable':
            return executable
        if action == 'runtime_snapshot':
            pids = payload.get('pids')
            if pids is not None and (not isinstance(pids, list) or any(type(pid) is not int or pid < 1 for pid in pids)):
                raise HostError('Invalid runtime PIDs')
            return list(_windows_snapshot(pids).values())
        nodes = payload.get('nodes')
        if not isinstance(nodes, list) or not nodes or len(nodes) > 128:
            raise HostError('Invalid runtime process nodes')
        allowed = os.path.normcase(os.path.dirname(executable)) + os.sep
        if any(not isinstance(node, dict) or type(node.get('pid')) is not int or node['pid'] < 1
               or not isinstance(node.get('identity'), str) or not node['identity']
               or not isinstance(node.get('executable'), str) or not node['executable'] for node in nodes):
            raise HostError('Runtime action requires identified process records')
        current = _windows_snapshot([node['pid'] for node in nodes])
        for node in nodes:
            actual = current.get(node['pid'])
            if actual and actual.get('identity') == node['identity'] and not actual.get('executable'):
                raise HostError(
                    'CLIENT_CHILD_EXIT_PENDING: PID ' + str(node['pid'])
                    + ' exact identity remains alive with unreadable executable (' + str(actual.get('name') or 'unknown')
                    + '); retry cleanup after child exit; state preserved'
                )
            if actual and (actual.get('identity') != node['identity'] or os.path.normcase(actual.get("executable") or "")
                != os.path.normcase(node['executable'])
            ):
                raise HostError('Runtime client identity or installation changed; state preserved')
            if actual and not os.path.normcase(actual.get('executable') or '').startswith(allowed):
                raise HostError(
                    "CLIENT_CHILD_EXIT_PENDING: PID "
                    + str(node["pid"])
                    + " exact identity remains alive outside the game installation; retry cleanup after child exit; state preserved"
                )
        # Exited system children need no termination and must not prevent cleanup.
        # The pinned action still rechecks creation identity before any operation.
        return _windows_actions(nodes, payload.get('action'))
    if action in ('runtime_monitor', 'runtime_health'):
        entry = payload.get('entry', {})
        pid = entry.get('pid')
        if type(pid) is not int or pid < 1 or not isinstance(entry.get('identity'), str):
            raise HostError('Invalid runtime client identity')
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from nanos_middleware.runtime import _windows_snapshot
        current = _windows_snapshot([pid]).get(pid)
        if not current or current.get('identity') != entry['identity']:
            if action == 'runtime_health':
                return {'code': 'CLIENT_EXITED', 'pid': pid, 'detail': 'Tracked game process exited or its PID was reused'}
            raise HostError('Runtime client identity changed; monitor was not started')
        allowed = os.path.normcase(os.path.dirname(executable)) + os.sep
        if not os.path.normcase(current.get('executable', '')).startswith(allowed):
            raise HostError('Runtime monitor requires a client-installation process')
        if action == 'runtime_monitor':
            return client.start_health_monitor(pid, entry['spawn_time'])
        try:
            health = json.loads((Path('.logs') / f'client_health_{pid}.json').read_text())
            return health if health.get('spawn_time') == entry.get('spawn_time') else {}
        except (OSError, ValueError):
            return {}
    if action == 'snapshot':
        processes = client_processes.snapshot()
        if processes is None:
            raise HostError('Windows process inspection failed on host')
        return list(processes.values())
    if action == 'steam':
        return client.steam_running(executable)
    if action == 'launch':
        argv = payload.get('argv', [])
        if (not argv or os.path.normcase(argv[0]) != os.path.normcase(executable)
                or not any(arg.startswith('-NanosMiddlewareLaunch=') or client.re.fullmatch(r'-nanos-session-[0-9a-f]{24}', arg) for arg in argv[1:])):
            raise HostError('Launch requires the configured client executable and launch marker')
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **runtime.hidden_process_options())
        return {'pid': proc.pid}
    if action in ('stop', 'monitor', 'watch'):
        entry = payload['entry']
        if client_processes.matches(entry, client_processes.snapshot()) is not True:
            raise HostError('Client identity changed or unavailable; state preserved')
        if action == 'stop':
            if payload.get('force'):
                argv = ['taskkill', '/F', '/T', '/PID', str(entry['pid'])]
                subprocess.run(argv, capture_output=True, timeout=5, **runtime.hidden_process_options())
            else:
                client.close_pid_gracefully_win32(entry['pid'])
            return True
        if action == 'monitor':
            return client.start_health_monitor(entry['pid'], entry['spawn_time'])
        context = payload.get('context', 'standalone')
        if not isinstance(context, str) or not client.re.fullmatch(r'[A-Za-z0-9_-]{1,64}', context):
            raise HostError('Invalid client context')
        timeout = entry['timeout']
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 0 < timeout <= 86400:
            raise HostError('Invalid client timeout')
        encoded = base64.b64encode(json.dumps({'entry': entry, 'context': context,
                                               'executable': executable}).encode('utf-8')).decode('ascii')
        argv = [sys.executable, str(Path(__file__).resolve()), '--watch', encoded]
        env = {**os.environ, 'NANOS_CLIENT_CONTEXT': context}
        with open(Path('.logs') / f"watcher_{entry['pid']}.log", 'a', encoding='utf-8') as log:
            subprocess.Popen(argv, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                             env=env, **runtime.hidden_process_options())
        return True
    if action == 'capture':
        roots = payload['request'].get('roots', [])
        entries = payload.get('entries', [])
        processes = client_processes.snapshot()
        if not roots or any(not any(entry.get('pid') == pid and
                client_processes.matches(entry, processes) is True for entry in entries) for pid in roots):
            raise HostError('Window client identity unavailable; state preserved')
        script = Path(__file__).with_name('windows_capture_host.py')
        result = subprocess.run([sys.executable, str(script)], input=json.dumps(payload['request']),
                                capture_output=True, text=True, timeout=payload['request'].get('timeout', 13) + 1,
                                **runtime.hidden_process_options())
        reply = json.loads(result.stdout)
        if result.returncode or not reply.get('ok'):
            raise HostError(reply.get('error', 'Capture failed'))
        return reply['result']
    raise HostError('Unsupported Windows host action')


def watch(entry, context, executable):
    """Windows watcher stops the game; Linux state owners retire dead records.

    Windows byte locks and Linux flock do not coordinate over WSL UNC shares.
    Avoid modifying the shared client state from a native watcher.
    """
    import client
    import client_processes

    os.environ['NANOS_CLIENT_CONTEXT'] = context
    deadline = time.monotonic() + entry['timeout']
    while True:
        tracked = any(row.get('launch_marker') == entry['launch_marker']
                      for row in client.load_clients_state())
        verified = client_processes.matches(entry, client_processes.snapshot())
        if not tracked or verified is False:
            return
        if time.monotonic() >= deadline:
            print(f"[Auto-Stop] Client PID {entry['pid']} exceeded timeout of {entry['timeout']}s.", flush=True)
            try:
                dispatch('stop', {'entry': entry}, executable)
                grace_deadline = time.monotonic() + 4
                while time.monotonic() < grace_deadline:
                    if client_processes.matches(entry, client_processes.snapshot()) is False:
                        return
                    time.sleep(0.25)
                dispatch('stop', {'entry': entry, 'force': True}, executable)
            except HostError as exc:
                print(f'CLIENT_STOP_UNCONFIRMED: {exc}; state preserved.', flush=True)
            return
        time.sleep(1)


def serve(workspace, executable):
    if sys.platform != 'win32':
        raise HostError('Host bridge requires Windows Python')
    from ctypes import wintypes

    os.chdir(workspace)
    root = directory()
    root.mkdir(parents=True, exist_ok=True)
    # UNC WSL shares do not support msvcrt byte locks. A Windows mutex does.
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    name = 'Local\\NanosMiddlewareHost-' + hashlib.sha256(
        os.path.normcase(str(root)).encode('utf-8')).hexdigest()
    handle = kernel.CreateMutexW(None, True, name)
    if not handle:
        raise HostError('Cannot create Windows host mutex')
    if ctypes.get_last_error() == 183:
        kernel.CloseHandle(handle)
        return
    try:
        token = secrets.token_hex(32)
        finished = threading.Event()

        def heartbeat():
            while not finished.is_set():
                try:
                    publish({'pid': os.getpid(), 'token': token, 'heartbeat': time.time(), 'executable': executable})
                except OSError as exc:
                    print(f'Heartbeat retry: {exc}', flush=True)
                finished.wait(1)

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            while not finished.is_set():
                for path in root.glob('*.request'):
                    # Claim before dispatch. A host crash never replays a claimed launch.
                    claimed = path.with_suffix('.working')
                    try:
                        path.replace(claimed)
                    except FileNotFoundError:
                        continue
                    try:
                        message = json.loads(claimed.read_text(encoding='utf-8'))
                        if (message.get('token') != token or message.get('id') != path.stem
                                or message.get('expires', 0) <= time.time()):
                            continue
                        try:
                            if message['action'] == 'shutdown':
                                result = True
                                finished.set()
                            else:
                                result = dispatch(message['action'], message.get('payload', {}), executable)
                            reply = {'ok': True, 'result': result}
                        except Exception as exc:
                            reply = {'ok': False, 'error': str(exc)}
                        # The caller may have timed out. Do not accumulate orphan replies.
                        if message['expires'] > time.time():
                            atomic(path.with_suffix('.reply'), {**reply, 'id': path.stem, 'token': token})
                    except (OSError, ValueError, TypeError):
                        pass
                    finally:
                        claimed.unlink(missing_ok=True)
                time.sleep(0.05)
        finally:
            finished.set()
            thread.join()
            (root / 'host.json').unlink(missing_ok=True)

    finally:
        kernel.CloseHandle(handle)


def start(python_exe=None, client_exe=None):
    if available():
        request('snapshot')
        print('Windows host bridge already ready.')
        return
    import client
    import window_capture

    directory().mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform != 'win32':
        directory().chmod(0o700)
    executable = window_capture._windows_path(Path(client.resolve_client_path(client_exe)).resolve())
    command = window_capture._python_command(python_exe) + [
        window_capture._windows_path(Path(__file__).resolve()), '--bootstrap',
        window_capture._windows_path(Path.cwd()), executable]
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise HostError('Windows host bootstrap failed: ' + result.stderr.strip()[:1000])
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if available():
            request('snapshot')
            print('Windows host bridge ready; sandbox clients use it automatically.')
            return
        time.sleep(0.1)
    raise HostError('Windows host bootstrap timed out; run host start outside the sandbox')


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--bootstrap' and sys.platform == 'win32':
        log_path = Path(sys.argv[2]) / '.logs/windows-host/host.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, 'a', encoding='utf-8') as log:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--serve', *sys.argv[2:]],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW)
    elif len(sys.argv) == 4 and sys.argv[1] == '--serve':
        serve(*sys.argv[2:])
    elif len(sys.argv) == 3 and sys.argv[1] == '--watch' and sys.platform == 'win32':
        watch(**json.loads(base64.b64decode(sys.argv[2]).decode('utf-8')))
    else:
        sys.exit('Use runner.py host start')
