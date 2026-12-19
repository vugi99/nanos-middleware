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
from datetime import datetime, timezone
from pathlib import Path

import runtime


class HostError(OSError):
    """Host unavailable or operation unconfirmed; callers must preserve state."""


HEARTBEAT_INTERVAL_SECONDS = 1.0
HEARTBEAT_MAX_CONSECUTIVE_FAILURES = 5
HEARTBEAT_BACKOFF_MAX_SECONDS = 4.0
HEARTBEAT_FALLBACK_RETAIN = 3
HEARTBEAT_FALLBACK_PREFIX = 'host.heartbeat.'
HEARTBEAT_FUTURE_SKEW_SECONDS = 2.0
HEARTBEAT_ERROR_FILE = 'host.error.json'


def directory():
    return Path('.logs/windows-host').resolve()


def atomic(path, value):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value), encoding='utf-8')
        deadline = time.monotonic() + 2
        delay = 0.02
        while True:
            try:
                temporary.replace(path)
                break
            except PermissionError:
                # Windows/UNC readers can briefly deny replacement of an open file.
                if time.monotonic() >= deadline:
                    raise
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
                delay = min(delay * 2, 0.25)
    finally:
        temporary.unlink(missing_ok=True)


def _record_heartbeat_error(root, error_text, consecutive_failures, *, degraded=False):
    payload = {
        'error': str(error_text)[:512],
        'at': time.time(),
        'consecutive_failures': int(consecutive_failures),
        'pid': os.getpid(),
        'degraded': bool(degraded),
    }
    try:
        (root / HEARTBEAT_ERROR_FILE).write_text(json.dumps(payload), encoding='utf-8')
    except OSError:
        pass


def _clear_heartbeat_error(root):
    try:
        (root / HEARTBEAT_ERROR_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def _publish_fallback_heartbeat(root, value):
    """Write a versioned heartbeat file when atomic replacement of host.json is denied."""
    stamp_ms = int(time.time() * 1000)
    target = root / f'{HEARTBEAT_FALLBACK_PREFIX}{stamp_ms}.{uuid.uuid4().hex[:8]}.json'
    target.write_text(json.dumps(value), encoding='utf-8')
    try:
        existing = sorted(root.glob(f'{HEARTBEAT_FALLBACK_PREFIX}*.json'))
        for stale in existing[:-HEARTBEAT_FALLBACK_RETAIN]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass
    return target


def _cleanup_fallback_heartbeats(root):
    try:
        for path in root.glob(f'{HEARTBEAT_FALLBACK_PREFIX}*.json'):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def publish(value):
    root = directory()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        atomic(root / 'host.json', value)
        _clear_heartbeat_error(root)
    except PermissionError as exc:
        # On WSL/UNC shares, a concurrent reader can deny os.replace on host.json.
        # Fall back to a fresh versioned heartbeat file so the bridge stays healthy
        # while exposing the replacement error for diagnosis.
        _publish_fallback_heartbeat(root, value)
        _record_heartbeat_error(root, exc, 0, degraded=True)


def endpoint(max_age=5):
    if sys.platform == 'win32':
        return None
    return _read_endpoint(max_age)


def _read_endpoint_from(root, max_age=5):
    """Read the newest valid bridge endpoint from host.json or versioned fallbacks."""
    best = None
    best_ts = None
    candidates = [root / 'host.json']
    try:
        candidates.extend(sorted(root.glob(f'{HEARTBEAT_FALLBACK_PREFIX}*.json')))
    except OSError:
        pass
    now = time.time()
    for candidate in candidates:
        try:
            value = json.loads(candidate.read_text(encoding='utf-8'))
            if isinstance(value, dict) and value.get('token') and isinstance(value.get('heartbeat'), (int, float)):
                ts = float(value['heartbeat'])
                if max_age is None or -HEARTBEAT_FUTURE_SKEW_SECONDS <= now - ts < max_age:
                    if best_ts is None or ts >= best_ts:
                        best = value
                        best_ts = ts
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return best


def _read_endpoint(max_age=5):
    """Read bridge health on either OS, including operator-side recovery."""
    return _read_endpoint_from(directory(), max_age=max_age)


def available():
    return endpoint() is not None


def _command_argv(command):
    """Use Windows' parser so quoted paths cannot select a different host."""
    from ctypes import wintypes
    shell = ctypes.WinDLL('shell32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    count = ctypes.c_int()
    values = shell.CommandLineToArgvW(command, ctypes.byref(count))
    if not values:
        raise HostError('Cannot parse Windows host command line; recovery refused')
    try:
        return [values[index] for index in range(count.value)]
    finally:
        kernel.LocalFree(values)


def repair_stale(workspace, executable):
    """Stop one exact stale bridge using pinned identity actions, never its clients."""
    if sys.platform != 'win32':
        raise HostError('Stale host recovery requires an allowed Windows host context')
    os.chdir(workspace)
    if _read_endpoint() is not None:
        return
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from nanos_middleware.runtime import _windows_actions, _windows_snapshot

    def normalized(path):
        return os.path.normcase(os.path.abspath(path))

    script = normalized(__file__)
    candidates = []
    for row in _windows_snapshot().values():
        command = row.get('command')
        if not command:
            continue
        # Limit parsing to processes naming this script; final matching uses
        # complete argv paths and an exact --serve invocation.
        if 'windows_host.py' not in command.casefold():
            continue
        argv = _command_argv(command)
        if (len(argv) != 5 or normalized(argv[1]) != script or argv[2] != '--serve'
                or normalized(argv[3]) != normalized(workspace)):
            continue
        if (not row.get('identity') or not row.get('executable')
                or normalized(row['executable']) != normalized(sys.executable)
                or normalized(argv[0]) != normalized(sys.executable)
                or normalized(argv[4]) != normalized(executable)):
            raise HostError('Stale host identity or executable is uncertain; recovery refused')
        try:
            created = datetime.fromisoformat(row['identity'])
            if created.tzinfo is None:
                raise ValueError('Missing creation time zone')
            age = (datetime.now(timezone.utc) - created).total_seconds()
        except (ValueError, TypeError, OverflowError) as exc:
            raise HostError('Stale host creation time is uncertain; recovery refused') from exc
        if age < 15:
            raise HostError('Windows host is still within its startup window; recovery refused')
        candidates.append(row)
    if len(candidates) > 1:
        raise HostError('Multiple matching Windows hosts; recovery refused')
    if not candidates:
        return
    # A host may have recovered during inspection. Never repair a fresh bridge.
    if _read_endpoint() is not None:
        return
    results = _windows_actions(candidates, 'terminate')
    if (len(results) != 1 or results[0].get('pid') != candidates[0]['pid']
            or results[0].get('status') not in ('dead', 'terminated')):
        raise HostError('Stale Windows host exit unconfirmed; recovery refused')
    print(f"Repaired stale Windows host PID {candidates[0]['pid']}; client ownership preserved.", flush=True)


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
    if action in ('steam_status', 'steam_degradation_report'):
        if action == 'steam_degradation_report' and payload != {
            'code': 'CLIENT_STEAM_AUTH_EXHAUSTED'
        }:
            raise HostError('Invalid Steam degradation report')
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import steam_control

        config = steam_control.load_config()
        command = 'status' if action == 'steam_status' else 'report_auth_ticket_exhaustion'
        return steam_control.dispatch(command, config, base_dir=Path.cwd())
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
        from native_health import read_health
        return {**read_health(entry), 'process_status': 'alive'}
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
        proc = subprocess.Popen(argv, cwd=os.path.dirname(executable) or None,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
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
        print('Windows host mutex is held by another bridge process. If its heartbeat is missing or stale, '
              'inspect that process from Windows and stop only the verified middleware host before restarting.',
              flush=True)
        return
    try:
        token = secrets.token_hex(32)
        finished = threading.Event()
        heartbeat_errors = []

        def publish_heartbeat():
            publish({'pid': os.getpid(), 'token': token, 'heartbeat': time.time(), 'executable': executable})

        # Fail startup synchronously so a failed first write cannot leave a
        # host holding the mutex without ever advertising an endpoint.
        publish_heartbeat()

        def heartbeat():
            consecutive_failures = 0
            wait_seconds = HEARTBEAT_INTERVAL_SECONDS
            while not finished.wait(wait_seconds):
                try:
                    publish_heartbeat()
                except OSError as exc:
                    consecutive_failures += 1
                    _record_heartbeat_error(root, exc, consecutive_failures)
                    if consecutive_failures >= HEARTBEAT_MAX_CONSECUTIVE_FAILURES:
                        # Release the host mutex on sustained failure so operators
                        # can restart the bridge instead of accumulating silent exits.
                        heartbeat_errors.append(exc)
                        print(
                            f'Windows host heartbeat failed {consecutive_failures} consecutive times; '
                            f'shutting down bridge: {exc}',
                            flush=True,
                        )
                        finished.set()
                        break
                    print(
                        f'Windows host heartbeat failed ({consecutive_failures}/'
                        f'{HEARTBEAT_MAX_CONSECUTIVE_FAILURES}); retrying: {exc}',
                        flush=True,
                    )
                    wait_seconds = min(
                        HEARTBEAT_INTERVAL_SECONDS * (2 ** (consecutive_failures - 1)),
                        HEARTBEAT_BACKOFF_MAX_SECONDS,
                    )
                else:
                    if consecutive_failures > 0:
                        print(
                            f'Windows host heartbeat recovered after {consecutive_failures} failure(s).',
                            flush=True,
                        )
                        consecutive_failures = 0
                        wait_seconds = HEARTBEAT_INTERVAL_SECONDS
                        _clear_heartbeat_error(root)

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
                        if (not isinstance(message, dict) or message.get('token') != token or message.get('id') != path.stem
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
            _cleanup_fallback_heartbeats(root)
            if not heartbeat_errors:
                _clear_heartbeat_error(root)
        if heartbeat_errors:
            raise HostError(f'Windows host heartbeat publication failed: {heartbeat_errors[0]}')

    finally:
        kernel.CloseHandle(handle)


def start(python_exe=None, client_exe=None, repair=False):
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
    if repair:
        command.append('--repair-stale')
    log_path = directory() / 'host.log'
    log_offset = log_path.stat().st_size if log_path.exists() else 0
    result = subprocess.run(command, capture_output=True, text=True, timeout=30 if repair else 15)
    diagnostic = ''
    if result.returncode:
        diagnostic = ' '.join((result.stderr or result.stdout or '').split())[:1000]
        if sys.platform != 'win32' and 'UtilBindVsockAnyPort' in diagnostic:
            raise HostError(
                'WSL_INTEROP_UNAVAILABLE: Windows host bootstrap requires an allowed host context; '
                'this sandbox cannot create the Windows interoperability socket. '
                'Run runner.py host start --repair-stale from the operator host, then use '
                '--host-dir <operator-workspace>/.logs/windows-host for client/session commands. '
                'A Linux server host does not provide Windows interoperability. Original diagnostic: '
                + diagnostic)
        # The detached host can survive a failed WSL launcher. Confirm its
        # authenticated endpoint before treating the launcher exit as failure.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if available():
            request('snapshot')
            print('Windows host bridge ready; sandbox clients use it automatically.')
            return
        time.sleep(0.1)
    try:
        with log_path.open('rb') as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(log_offset, log.tell() - 4000))
            diagnostics = log.read(4000).decode('utf-8', errors='replace').strip()
    except OSError:
        diagnostics = ''
    detail = f' Host log: {diagnostics}' if diagnostics else f' Inspect {log_path} for startup failures.'
    if result.returncode:
        raise HostError(f'Windows host bootstrap failed (exit code {result.returncode}): '
                        + (diagnostic or 'launcher returned no diagnostic.') + detail)
    raise HostError('Windows host bootstrap timed out; no healthy heartbeat was published.' + detail
                    + ' From an allowed Windows/WSL host context, retry host start --repair-stale.')


if __name__ == '__main__':
    if (sys.argv[1:2] == ['--bootstrap'] and sys.platform == 'win32'
            and (len(sys.argv) == 4 or (len(sys.argv) == 5 and sys.argv[4] == '--repair-stale'))):
        if len(sys.argv) == 5:
            repair_stale(sys.argv[2], sys.argv[3])
        log_path = Path(sys.argv[2]) / '.logs/windows-host/host.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, 'a', encoding='utf-8') as log:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--serve', *sys.argv[2:4]],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW)
    elif len(sys.argv) == 4 and sys.argv[1] == '--serve':
        serve(*sys.argv[2:])
    elif len(sys.argv) == 3 and sys.argv[1] == '--watch' and sys.platform == 'win32':
        watch(**json.loads(base64.b64decode(sys.argv[2]).decode('utf-8')))
    else:
        sys.exit('Use runner.py host start')
