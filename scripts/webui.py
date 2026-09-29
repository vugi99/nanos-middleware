"""Correlated development requests to the middleware Nanos package."""
import contextlib
import io
import json
import math
import re
import secrets
import time
from pathlib import Path

import server

ACTIONS = {'list', 'inspect', 'eval', 'open-devtools', 'close-devtools'}
MAX_EXPRESSION = 8192
MAX_REPLY = 16384


def encode_request(request_id, action, player, ui=None, expression=''):
    if action not in ACTIONS or not re.fullmatch(r'[a-f0-9]{32}', request_id):
        raise ValueError('Invalid WebUI action or request ID')
    if type(player) is not int or not 1 <= player <= 4294967295:
        raise ValueError('Player ID must be a positive integer')
    if action != 'list' and (type(ui) is not int or not 0 <= ui <= 4294967295):
        raise ValueError('UI ID must be an unsigned 32-bit integer')
    if not isinstance(expression, str) or len(expression.encode('utf-8')) > MAX_EXPRESSION:
        raise ValueError('Expression exceeds 8192 UTF-8 bytes')
    data = {'id': request_id, 'action': action, 'player': player, 'ui': ui, 'expression': expression}
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()
    if len(payload) > 9000:
        raise ValueError('Encoded WebUI request exceeds 9000-byte transport limit')
    return 'middleware_webui ' + payload.hex()


def _invalid_json_constant(value):
    raise ValueError('Invalid JSON constant: ' + value)


def parse_reply(line, request_id):
    marker = '[middleware] RESPONSE ' + request_id + ' '
    if not re.match(r'^(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+SCRIPT\s+)?' + re.escape(marker), line):
        return None
    raw = line.split(marker, 1)[1].strip()
    if len(raw.encode()) > MAX_REPLY:
        raise ValueError('WebUI reply exceeds transport limit')
    try:
        data = json.loads(raw, parse_constant=_invalid_json_constant)
    except (ValueError, TypeError) as exc:
        raise ValueError('Malformed WebUI reply') from exc
    if not isinstance(data, dict) or type(data.get('ok')) is not bool:
        raise ValueError('Malformed WebUI reply envelope')
    if data['ok']:
        if 'result' not in data:
            raise ValueError('Malformed WebUI success reply: missing result')
    elif not isinstance(data.get('error'), str):
        raise ValueError('Malformed WebUI error reply')
    return data


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_result(reply, action):
    if not reply['ok'] or action == 'eval':
        return
    value = reply['result']
    if action == 'list':
        if not isinstance(value, list) or len(value) > 128:
            raise ValueError('Malformed WebUI list result')
        entries = value
    elif action in ('open-devtools', 'close-devtools'):
        entries = [value]
    else:
        if (not isinstance(value, dict)
                or any(not isinstance(value.get(key), str)
                       for key in ('title', 'url', 'readyState', 'html'))
                or any(not _number(value.get(key)) or value[key] < 0
                       for key in ('width', 'height', 'devicePixelRatio'))):
            raise ValueError('Malformed WebUI inspection result')
        return
    for entry in entries:
        if (not isinstance(entry, dict)
                or type(entry.get('id')) is not int
                or not 0 <= entry['id'] <= 4294967295
                or not isinstance(entry.get('name'), str)
                or type(entry.get('ready')) is not bool
                or type(entry.get('frozen')) is not bool
                or type(entry.get('visibility')) is not int
                or any(not _number(entry.get(key)) or entry[key] < 0
                       for key in ('width', 'height'))):
            raise ValueError('Malformed WebUI metadata')


def current_log():
    # Historical/root logs must not satisfy a request to the running session.
    path = Path('.logs/server_stdout.log')
    if not path.is_file():
        raise RuntimeError('No current-session server output; start server with runner.py')
    return path


def request(action, player, ui=None, expression='', timeout=15):
    if not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise ValueError('Timeout must be greater than zero and at most 120 seconds')
    request_id = secrets.token_hex(16)
    command = encode_request(request_id, action, player, ui, expression)
    if not server.find_running_server_pids():
        raise RuntimeError('Server is not running')
    path = current_log()
    deadline = time.monotonic() + timeout
    with path.open('rb') as log:
        log.seek(0, 2)
        # The console echo contains the complete hex request. Keep CLI output JSON-only.
        with contextlib.redirect_stdout(io.StringIO()):
            sent = server.execute_command(command, ipc_timeout=min(5.0, timeout))
        if not sent:
            raise RuntimeError('Could not send WebUI request through server IPC')
        pending = b''
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError('WebUI request timed out; ensure middleware is loaded and client/UI is ready')
            chunk = log.read(65536)
            if chunk:
                pending += chunk
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    reply = parse_reply(line.decode('utf-8', errors='replace'), request_id)
                    if reply is not None:
                        validate_result(reply, action)
                        return reply
                if len(pending) > 65536:
                    pending = b''
            if time.monotonic() >= deadline:
                raise TimeoutError('WebUI request timed out; ensure middleware is loaded and client/UI is ready')
            time.sleep(min(0.05, max(0, deadline-time.monotonic())))
