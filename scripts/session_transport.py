"""Durable append-only session transport, restricted to the selected workspace."""

import json
import math
import os
import time
from pathlib import Path

from session_route import OwnerRoute


def run_file_session(workspace, request_file, response_file, dispatch, partial_timeout=30,
                     handoff_route=None, context="standalone"):
    root = Path(workspace).resolve()
    request_path, response_path = (Path(p).resolve() for p in (request_file, response_file))
    if any(not p.is_relative_to(root) for p in (request_path, response_path)):
        raise ValueError("Session files must be inside the workspace; sandbox /tmp may not be shared")
    if request_path == response_path:
        raise ValueError("Request and response files must differ")
    if not math.isfinite(partial_timeout) or partial_timeout <= 0:
        raise ValueError("--partial-timeout must be positive and finite")
    request_path.parent.mkdir(parents=True, exist_ok=True)
    response_path.parent.mkdir(parents=True, exist_ok=True)
    request_path.touch(exist_ok=True)
    response_path.touch(exist_ok=True)
    checkpoint = Path(str(response_path) + '.cursor')
    lock = Path(str(response_path) + '.lock')
    if request_path in (checkpoint, lock, Path(str(checkpoint) + '.tmp')):
        raise ValueError("Request file conflicts with response checkpoint/lock")
    # Exclusive lock is held across the loop; OS releases it on process death.
    with lock.open('a+b') as locked:
        if os.name == 'nt':
            import msvcrt
            locked.seek(0, os.SEEK_END)
            if locked.tell() == 0:
                locked.write(b'0')
                locked.flush()
            locked.seek(0)
            msvcrt.locking(locked.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owner_route = None
        if handoff_route:
            owner_route = OwnerRoute(handoff_route, root, context, request_path, response_path)
        try:
            _consume(root, request_path, response_path, checkpoint, dispatch, partial_timeout,
                     owner_route=owner_route)
        finally:
            if owner_route:
                owner_route.close()


def _consume(root, request_path, response_path, checkpoint, dispatch, partial_timeout,
             owner_route=None):
    def emit(reply):
        with response_path.open('a', encoding='utf-8') as output:
            output.write(json.dumps(reply, ensure_ascii=False) + '\n')
            output.flush()
            os.fsync(output.fileno())

    def save(state):
        temporary = Path(str(checkpoint) + '.tmp')
        with temporary.open('w', encoding='utf-8') as output:
            json.dump(state, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, checkpoint)

    stat = request_path.stat()
    identity = [stat.st_dev, stat.st_ino]
    state = {'request': str(request_path), 'identity': identity, 'offset': 0}
    # Repair a partially appended response left by abrupt termination.
    if response_path.exists() and response_path.stat().st_size:
        with response_path.open('rb+') as stream:
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b'\n':
                stream.seek(0, os.SEEK_END)
                stream.write(b'\n')
    if checkpoint.exists():
        state = json.loads(checkpoint.read_text(encoding='utf-8'))
        if state.get('request') != str(request_path) or state.get('identity') != identity or stat.st_size < state['offset']:
            raise ValueError("Request file replaced/truncated; use a new transport pair")
        if 'pending' in state:
            emit({'event': 'result', 'id': state.pop('pending'), 'exit_code': 1,
                  'output': 'SESSION_INTERRUPTED: previous session ended before checkpointing a result; delivery unknown. Request will not be replayed.\n'})
            save(state)
    emit({'event': 'ready', 'workspace': str(root), 'request_offset': state['offset']})
    previous_size = -1
    partial_since = time.monotonic()
    while True:
        stat = request_path.stat()
        if [stat.st_dev, stat.st_ino] != identity or stat.st_size < state['offset']:
            emit({'event': 'error', 'id': None, 'exit_code': 2, 'output': 'Request file replaced/truncated; session stopped.'})
            return
        with request_path.open('rb') as source:
            source.seek(state['offset'])
            line = source.readline()
        if line and not line.endswith(b'\n'):
            if stat.st_size != previous_size:
                previous_size, partial_since = stat.st_size, time.monotonic()
            if time.monotonic() - partial_since < partial_timeout:
                time.sleep(0.05)
                continue
            # Interrupted writers must start the next request on a new line.
            reply = {'event': 'result', 'id': None, 'exit_code': 2,
                     'output': 'PARTIAL_REQUEST: unterminated JSON line timed out; append a newline before the next request.'}
            state['offset'] += len(line)
            emit(reply)
            save(state)
            continue
        if not line:
            time.sleep(0.05)
            continue
        text = line.decode('utf-8', errors='replace')
        state['offset'] += len(line)
        if not text.strip():
            save(state)
            continue
        try:
            request = json.loads(text)
            request_id = request.get('id') if isinstance(request, dict) else None
        except ValueError:
            request_id = None
        state['pending'] = request_id
        save(state)  # Never replay a command that may already have run.
        if owner_route:
            try:
                request = json.loads(text)
                handoff = request.get("handoff") if isinstance(request, dict) else None
                if (
                    not isinstance(handoff, dict)
                    or handoff.get("token") != owner_route.value["token"]
                    or handoff.get("session_id") != owner_route.session_id
                ):
                    raise ValueError("HANDOFF_REFUSED: missing or mismatched owner route credential")
                handoff["route_owner"] = owner_route.route_owner
                handoff["route_session_id"] = owner_route.session_id
                text = json.dumps(request, ensure_ascii=False)
            except (ValueError, TypeError, AttributeError) as error:
                reply, close = ({"event": "result", "id": request_id, "exit_code": 2,
                                 "output": str(error) + "\n"}, False)
            else:
                reply, close = dispatch(text, str(root), emit=emit)
        else:
            reply, close = dispatch(text, str(root), emit=emit)
        emit(reply)
        del state['pending']
        save(state)
        if close:
            return
