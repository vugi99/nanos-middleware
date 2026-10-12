"""Regression checks for issues 21, 22 and 24."""
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import support  # noqa: F401
import client
import runner
import server
import signals
from support import SandboxTestCase, write_server_log, write_state_file


class DeliveryTests(SandboxTestCase):
    def test_lost_response_reports_fresh_echo_without_replaying(self):
        path = write_server_log(self._sandbox_dir, ["CONSOLE: 'players'"])
        channel = MagicMock()
        def send(_):
            with open(path, 'a') as stream:
                stream.write("CONSOLE: 'players'\n")
        channel.sendall.side_effect = send
        channel.recv.side_effect = TimeoutError('lost response')
        output = io.StringIO()
        with patch('server.find_running_server_pids', return_value=[42]), patch('server.owned_running_pids', return_value=[42]), patch('server.get_session_token', return_value='token'), patch('server.socket.socket', return_value=channel), redirect_stdout(output):
            self.assertFalse(server.execute_command('players'))
        self.assertIn('delivered (response lost)', output.getvalue())
        self.assertNotIn('INACCESSIBLE', output.getvalue())
        channel.sendall.assert_called_once()

    def test_old_echo_cannot_prove_delivery(self):
        write_server_log(self._sandbox_dir, ["CONSOLE: 'players'"])
        channel = MagicMock()
        channel.recv.side_effect = TimeoutError('lost response')
        output = io.StringIO()
        with patch('server.find_running_server_pids', return_value=[42]), patch('server.owned_running_pids', return_value=[42]), patch('server.get_session_token', return_value='token'), patch('server.socket.socket', return_value=channel), redirect_stdout(output):
            self.assertFalse(server.execute_command('players'))
        self.assertIn('delivery unknown', output.getvalue())


class ConnectionTests(SandboxTestCase):
    def test_restart_and_connecting_and_roster_classification(self):
        write_state_file(self._sandbox_dir, {'instance_id': 'new', 'start_time': 200})
        old = {'pid': 7, 'server_instance_id': 'old', 'spawn_time': 100}
        fresh = {'pid': 8, 'server_instance_id': 'new', 'spawn_time': 210}
        self.assertEqual(client.connection_state(old, {'clients_connected': 0}), 'DISCONNECTED (server restarted)')
        self.assertEqual(client.connection_state(fresh, {'clients_connected': 0}), 'CONNECTING')
        self.assertEqual(client.connection_state(fresh, {'clients_connected': 1}, tracked_count=2), 'UNKNOWN (server has 1 connections for 2 tracked clients)')
        self.assertEqual(client.connection_state(fresh, {'clients_connected': 1}), 'CONNECTED')

    def test_restart_wait_fails_before_timeout(self):
        write_state_file(self._sandbox_dir, {'instance_id': 'new', 'start_time': 200})
        client.save_clients_state([{'pid': 7, 'server_instance_id': 'old', 'spawn_time': 100}])
        state = {'server_running': True, 'clients_connected': 0}
        output = io.StringIO()
        with patch('signals.is_server_running', return_value=True), patch('signals.collect_signals', return_value=state), patch('client.find_running_client_pids', return_value=[7]), patch('signals.time.sleep', side_effect=AssertionError('restart wait must fail before sleeping')) as sleep, redirect_stdout(output):
            self.assertEqual(signals.wait_for({'client_ready': True}, 1, 200), 1)
        sleep.assert_not_called()
        self.assertIn('CLIENT_DISCONNECTED', output.getvalue())
        self.assertIn('client stop', output.getvalue())

    def test_historical_notes_bounded_and_verbose_available(self):
        output = io.StringIO()
        with patch('client.client_processes.snapshot', return_value={}), patch('client.recent_auto_stops', return_value=['event'] * 100), redirect_stdout(output):
            client.client_status()
        self.assertLess(len(output.getvalue().splitlines()), 10)
        with patch('client.client_processes.snapshot', return_value={}), patch('client.recent_auto_stops', return_value=['event'] * 100), redirect_stdout(io.StringIO()):
            client.client_status(verbose=True)


class SessionTransportTests(SandboxTestCase):
    def test_watchdog_then_status_recovers(self):
        first = subprocess.TimeoutExpired('runner', 0.1, output=b'partial output')
        second = subprocess.CompletedProcess([], 0, 'Status: STOPPED\n')
        requests = io.StringIO(json.dumps({'id': 1, 'argv': ['exec', 'players'], 'timeout': 0.1}) + '\n' + json.dumps({'id': 2, 'argv': ['server', 'status']}) + '\n')
        output = io.StringIO()
        with patch('runner.subprocess.run', side_effect=[first, second]), redirect_stdout(output):
            runner.run_session(os.getcwd(), requests)
        replies = [reply for line in output.getvalue().splitlines() if (reply := json.loads(line))['event'] == 'result']
        self.assertIn('WATCHDOG', replies[0]['output'])
        self.assertEqual(replies[1]['exit_code'], 0)

    def test_file_partial_and_restart_does_not_replay(self):
        request = Path('requests.jsonl')
        response = Path('responses.jsonl')
        request.write_text('{"id":"a","argv":["--help"]}\n{"id":"close","argv":["session-close"]}\n')
        cmd = [sys.executable, runner.__file__, '--workspace', os.getcwd(), 'session', '--request-file', str(request.resolve()), '--response-file', str(response.resolve())]
        subprocess.run(cmd, check=True, capture_output=True, timeout=10)
        replies = [json.loads(line) for line in response.read_text().splitlines()]
        self.assertEqual([r['id'] for r in replies if r['event'] == 'result'], ['a', 'close'])
        with request.open('a') as stream:
            stream.write('{"id":"b","argv":["--help"]}\n{"id":"close2","argv":["session-close"]}\n')
        subprocess.run(cmd, check=True, capture_output=True, timeout=10)
        replies = [json.loads(line) for line in response.read_text().splitlines()]
        self.assertEqual([r['id'] for r in replies if r['event'] == 'result'], ['a', 'close', 'b', 'close2'])

class RetryProtocolTests(SandboxTestCase):
    def test_single_retry_reuses_request_id(self):
        write_state_file(self._sandbox_dir, {'ipc_protocol': 2})
        lost, retry = MagicMock(), MagicMock()
        lost.recv.side_effect = TimeoutError('lost reply')
        retry.recv.side_effect = [b'recovered result', b'']
        output = io.StringIO()
        with patch('server.find_running_server_pids', return_value=[42]), patch('server.get_session_token', return_value='token'), patch('server.socket.socket', side_effect=[lost, retry]), patch('server.time.sleep'), redirect_stdout(output):
            self.assertTrue(server.execute_command('players', verbose=True))
        self.assertEqual(lost.sendall.call_args, retry.sendall.call_args)
        self.assertIn('__NAT_REQUEST__', lost.sendall.call_args.args[0].decode())
        self.assertIn('Retrying once', output.getvalue())

    def test_repeated_response_failure_is_bounded_to_two_sends(self):
        write_state_file(self._sandbox_dir, {'ipc_protocol': 2})
        channel = MagicMock()
        channel.recv.side_effect = TimeoutError('lost reply')
        with patch('server.find_running_server_pids', return_value=[42]), patch('server.get_session_token', return_value='token'), patch('server.socket.socket', return_value=channel), patch('server.time.sleep'), redirect_stdout(io.StringIO()):
            self.assertFalse(server.execute_command('players'))
        self.assertEqual(channel.sendall.call_count, 2)


class DurableStreamTests(SandboxTestCase):
    def launch(self, partial_timeout='0.2'):
        return subprocess.Popen([sys.executable, runner.__file__, '--workspace', os.getcwd(), 'session', '--request-file', 'requests.jsonl', '--response-file', 'responses.jsonl', '--partial-timeout', partial_timeout], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def wait_result(self, request_id, process):
        import time
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if Path('responses.jsonl').exists():
                for line in Path('responses.jsonl').read_text().splitlines():
                    try:
                        reply = json.loads(line)
                    except ValueError:
                        continue
                    if reply.get('event') == 'result' and reply.get('id') == request_id:
                        return reply
            if process.poll() is not None:
                self.fail('session exited before result: ' + process.stderr.read().decode())
            time.sleep(0.01)
        self.fail('no correlated response')

    def finish(self, process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stderr.close()

    def test_partial_line_completion_and_malformed_recovery(self):
        request = Path('requests.jsonl')
        request.write_text('{"id":"a","argv":')
        process = self.launch('5')
        try:
            # Wait for the ready event before completing the same trailing line.
            import time
            deadline = time.monotonic() + 5
            while not Path('responses.jsonl').exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            with request.open('a') as stream:
                stream.write('["--help"]}\nbad-json\n{"id":"b","argv":["--help"]}\n')
            self.assertEqual(self.wait_result('a', process)['exit_code'], 0)
            self.assertEqual(self.wait_result('b', process)['exit_code'], 0)
            replies = [json.loads(line) for line in Path('responses.jsonl').read_text().splitlines()]
            self.assertTrue(any(r.get('exit_code') == 2 for r in replies))
        finally:
            self.finish(process)

    def test_unterminated_line_timeout_then_recovery(self):
        Path('requests.jsonl').write_text('{"id":"incomplete"')
        process = self.launch()
        try:
            reply = self.wait_result(None, process)
            self.assertIn('PARTIAL_REQUEST', reply['output'])
            with Path('requests.jsonl').open('a') as stream:
                stream.write('\n{"id":"next","argv":["--help"]}\n')
            self.assertEqual(self.wait_result('next', process)['exit_code'], 0)
        finally:
            self.finish(process)

    def test_pending_request_after_crash_is_reported_without_replay(self):
        request = Path('requests.jsonl')
        request.write_text('{"id":"a","argv":["--help"]}\n{"id":"close","argv":["session-close"]}\n')
        stat = request.stat()
        Path('responses.jsonl.cursor').write_text(json.dumps({'request': str(request.resolve()), 'identity': [stat.st_dev, stat.st_ino], 'offset': len(request.read_bytes().splitlines(keepends=True)[0]), 'pending': 'a'}))
        process = self.launch()
        try:
            reply = self.wait_result('a', process)
            self.assertIn('SESSION_INTERRUPTED', reply['output'])
            process.wait(timeout=5)
            replies = [json.loads(line) for line in Path('responses.jsonl').read_text().splitlines()]
            self.assertEqual(sum(r.get('id') == 'a' for r in replies), 1)
        finally:
            self.finish(process)

    @unittest.skipIf(os.name == 'nt', 'POSIX FIFO test')
    def test_real_blocked_worker_watchdog_and_next_status(self):
        os.mkfifo('blocked.txt')
        requests = io.StringIO(json.dumps({'id': 'blocked', 'argv': ['exec', '--file', 'blocked.txt'], 'timeout': 0.2}) + '\n' + json.dumps({'id': 'status', 'argv': ['server', 'status']}) + '\n')
        output = io.StringIO()
        with redirect_stdout(output):
            runner.run_session(os.getcwd(), requests)
        replies = [reply for line in output.getvalue().splitlines() if (reply := json.loads(line))['event'] == 'result']
        self.assertIn('WATCHDOG', replies[0]['output'])
        self.assertEqual(replies[1]['exit_code'], 0)

    def test_remote_client_not_disconnected_by_local_restart(self):
        write_state_file(self._sandbox_dir, {'instance_id': 'new', 'start_time': 200})
        self.assertEqual(client.connection_state({'local_server': False, 'spawn_time': 100}, {'clients_connected': 0}), 'UNKNOWN (remote server connection not observed)')

@unittest.skipIf(os.name == 'nt', 'POSIX stub lifecycle')
class ProtocolLifecycleTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        if server.find_running_server_pids():
            self.skipTest('Refusing to run stub lifecycle alongside an existing server')
        support.make_stub_server(self._sandbox_dir)

    def tearDown(self):
        try:
            with redirect_stdout(io.StringIO()):
                server.stop_server()
        finally:
            super().tearDown()

    def test_lost_response_then_duplicate_id_delivers_console_once(self):
        import socket

        import read_logs

        with redirect_stdout(io.StringIO()):
            self.assertTrue(server.start_server(timeout=0))
        token = server.get_session_token()
        command = 'side_effect_once'
        payload = (token + '\n__NAT_REQUEST__' + json.dumps({'id': 'same-id', 'command': command})).encode()
        with socket.create_connection(('127.0.0.1', server.CMD_PORT), timeout=5) as channel:
            channel.sendall(payload)
            channel.shutdown(socket.SHUT_WR)
            # Close without receiving: only the reply is lost.
        matched, _ = read_logs.wait_for_pattern('[stub-echo] ' + command, 5, log_path='.logs/server_stdout.log')
        self.assertTrue(matched)
        with socket.create_connection(('127.0.0.1', server.CMD_PORT), timeout=5) as channel:
            channel.sendall(payload)
            channel.shutdown(socket.SHUT_WR)
            output = bytearray()
            while len(output) < 1048576:
                chunk = channel.recv(4096)
                if not chunk:
                    break
                output.extend(chunk)
        self.assertIn(command, output.decode())
        self.assertEqual(Path('.logs/server_stdout.log').read_text().count('[stub-echo] ' + command), 1)

    def test_file_transport_start_ready_exec_stop_from_separate_processes(self):
        request_path = Path('requests.jsonl')
        response_path = Path('responses.jsonl')
        process = subprocess.Popen([sys.executable, runner.__file__, '--workspace', os.getcwd(), 'session', '--request-file', str(request_path), '--response-file', str(response_path)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            commands = [
                ['server', 'start', '--offline', '--timeout', '60'],
                ['signals', 'wait', '--server-ready', '--timeout', '10'],
                ['exec', 'players', '--wait-for', '[stub-echo] players', '--timeout', '10'],
                ['server', 'stop'],
                ['session-close'],
            ]
            for request_id, argv in enumerate(commands):
                # Each writer/reader is a separate invocation, with no stdin
                # connection to the session. The OS namespace is shared here.
                script = '''import json, pathlib, sys, time
request_path, response_path, request = sys.argv[1:]
request = json.loads(request)
with pathlib.Path(request_path).open('a') as stream:
    stream.write(json.dumps(request) + '\\n')
deadline = time.monotonic() + 15
while time.monotonic() < deadline:
    if pathlib.Path(response_path).exists():
        for line in pathlib.Path(response_path).read_text().splitlines():
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if reply.get('event') == 'result' and reply.get('id') == request['id']:
                print(json.dumps(reply))
                sys.exit(reply['exit_code'])
    time.sleep(0.02)
sys.exit(2)
'''
                reply = subprocess.run([sys.executable, '-c', script, str(request_path), str(response_path), json.dumps({'id': request_id, 'argv': argv})], capture_output=True, text=True, timeout=20)
                self.assertEqual(reply.returncode, 0, reply.stdout + reply.stderr)
            process.wait(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            process.stderr.close()
