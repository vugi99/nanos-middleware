"""Regression coverage for workspace discovery, hidden instances and port safety."""
import os
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import runtime
import server
from support import SandboxTestCase


class RuntimeTests(SandboxTestCase):
    def test_server_e2e_waits_for_response_after_command_echo(self):
        import server_e2e

        def execute(command, **options):
            print("CONSOLE: 'players'.")
            if options.get('wait_for') == 'There is no Player connected':
                print('There is no Player connected.')
            return True

        with patch('server.execute_command', side_effect=execute):
            ok, output = server_e2e.exec_command('players', wait_for='There is no Player connected')
        self.assertTrue(ok)
        self.assertIn('There is no Player connected', output)

    def test_server_e2e_chat_uses_a_response_barrier(self):
        import server_e2e

        with patch('server.execute_command', return_value=True) as execute:
            ok, _ = server_e2e.exec_chat('unique-marker')
        self.assertTrue(ok)
        self.assertEqual(execute.call_args_list[0].args, ('chat unique-marker',))
        self.assertIsNone(execute.call_args_list[0].kwargs['wait_for'])
        self.assertEqual(execute.call_args_list[1].args, ('players',))
        self.assertEqual(execute.call_args_list[1].kwargs['wait_for'], 'There is no Player connected')

    def test_server_e2e_chat_preserves_delivery_failure(self):
        import server_e2e

        with patch('server.execute_command', side_effect=[False, True]):
            ok, _ = server_e2e.exec_chat('unique-marker')
        self.assertFalse(ok)

    def test_native_console_helpers_are_hidden(self):
        with patch('runtime.os.name', 'nt'):
            self.assertEqual(runtime.hidden_process_options(), {'creationflags': 0x08000000})
        with patch('runtime.os.name', 'posix'):
            self.assertEqual(runtime.hidden_process_options(), {})

    def test_workspace_resolves_from_nested_directory(self):
        Path('NanosWorldServer.sh').touch()
        root = Path.cwd()
        nested = root / 'Packages' / 'fixture'
        nested.mkdir(parents=True)
        os.chdir(nested)
        self.assertEqual(runtime.workspace(), root)

    def test_occupied_port_has_owner_without_optional_tools(self):
        with socket.socket() as listener:
            listener.bind(('0.0.0.0', 0))
            listener.listen()
            number = listener.getsockname()[1]
            with patch('runtime.configured_ports', return_value=[('tcp', number)]):
                conflicts = runtime.port_conflicts()
            self.assertEqual(conflicts[0]['port'], number)
            if Path('/proc/net/tcp').exists():
                self.assertIn(os.getpid(), conflicts[0]['pids'])

    def test_status_preserves_state_when_pid_hidden(self):
        Path('.logs').mkdir()
        Path(server.STATE_FILE).write_text('{"pid":42,"instance_id":"fixture"}')
        Path(server.TOKEN_FILE).write_text('secret')
        with patch('server.find_running_server_pids', return_value=[]), patch('runtime.port_conflicts', return_value=[]):
            server.server_status()
        self.assertTrue(Path(server.STATE_FILE).exists())
        self.assertTrue(Path(server.TOKEN_FILE).exists())

    def test_force_stop_refuses_unrelated_pid(self):
        with patch('server.find_running_server_pids', return_value=[]), patch('server.os.kill') as kill:
            self.assertFalse(server.stop_server(force=True, target_pid=os.getpid()))
        kill.assert_not_called()

    @unittest.skipIf(sys.platform == "win32", "POSIX process fixture")
    def test_separate_shells_share_state_from_nested_and_explicit_workspace(self):
        import subprocess
        import sys

        from support import SCRIPTS_DIR, make_stub_server
        make_stub_server(self._sandbox_dir)
        runner = str(Path(SCRIPTS_DIR, 'runner.py'))
        root = Path.cwd()
        nested = root / 'nested'
        nested.mkdir()
        def command(*args, cwd=root):
            return subprocess.run([sys.executable, runner, *args], cwd=cwd,
                                  capture_output=True, text=True, timeout=12)
        try:
            start = command('server', 'start', '--timeout', '0')
            self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
            import json
            state = json.loads((root / '.logs/standalone/runtime_server.json').read_text())
            self.assertTrue(state['run_id'])
            self.assertEqual(state['root'], str(root))
            status = command('server', 'status', cwd=nested)
            self.assertIn(str(state['pid']), status.stdout)
            result = command('--workspace', str(root), 'exec', 'cross-invocation-fixture', cwd='/tmp')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('[stub-echo] cross-invocation-fixture', result.stdout)
        finally:
            command('server', 'stop')

    def test_force_port_recovery_excludes_unrelated_listener(self):
        import io
        from contextlib import redirect_stdout
        with socket.socket() as listener:
            listener.bind(('0.0.0.0', 0))
            listener.listen()
            port = listener.getsockname()[1]
            with patch('runtime.configured_ports', return_value=[('tcp', port)]), \
                    patch('server.find_running_server_pids', return_value=[]), \
                    patch('server.os.kill') as kill, redirect_stdout(io.StringIO()):
                self.assertFalse(server.stop_server(force=True))
                self.assertFalse(server.start_server(timeout=0))
            kill.assert_not_called()

    def test_shell_command_arguments_are_not_a_server(self):
        self.assertFalse(server.is_server_cmdline('bash -c "echo NanosWorldServer"'))
        self.assertFalse(server.is_server_cmdline('pkill -f NanosWorldServer'))

    def test_old_timeout_watcher_cannot_stop_new_generation(self):
        Path('.logs').mkdir()
        Path(server.STATE_FILE).write_text('{"pid":42,"instance_id":"new"}')
        with patch('server.time.sleep'), patch('server.stop_server') as stop:
            server.start_timeout_watcher(42, 1, 'old')
        stop.assert_not_called()

    def test_reused_tracked_pid_is_not_signalled(self):
        Path('.logs').mkdir()
        Path(server.STATE_FILE).write_text('{"pid":42,"process_identity":"old"}')
        with patch('server.find_running_server_pids', return_value=[42]), \
                patch('runtime.identity', return_value='new'), patch('server.os.kill') as kill:
            self.assertFalse(server.stop_server())
        kill.assert_not_called()

    def test_hidden_pid_can_execute_over_authenticated_ipc(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import MagicMock
        Path('.logs').mkdir()
        Path(server.STATE_FILE).write_text('{"pid":42,"instance_id":"fixture"}')
        Path(server.TOKEN_FILE).write_text('session-secret')
        channel = MagicMock()
        channel.recv.side_effect = [b'command completed', b'']
        with patch('server.find_running_server_pids', return_value=[]), \
                patch('server.socket.socket', return_value=channel), redirect_stdout(io.StringIO()):
            self.assertTrue(server.execute_command('players'))
        channel.sendall.assert_called_once_with(b'session-secret\nplayers')

    @unittest.skipIf(sys.platform == "win32", "POSIX process fixture")
    def test_force_recovery_targets_only_verified_port_owner(self):
        conflict = {'protocol':'udp', 'port':7777, 'pids':[42, 99]}
        with patch('runtime.port_conflicts', return_value=[conflict]), \
                patch('server.find_running_server_pids', side_effect=[[42], []]), \
                patch('server.os.kill') as kill:
            self.assertTrue(server.stop_server(force=True))
        kill.assert_called_once_with(42, server.signal.SIGTERM)

    @unittest.skipIf(sys.platform == "win32", "POSIX process fixture")
    def test_file_wait_cli_observes_real_command_output(self):
        import subprocess
        import sys

        from support import SCRIPTS_DIR, make_stub_server
        make_stub_server(self._sandbox_dir)
        script = Path('NanosWorldServer.sh')
        script.write_text(script.read_text().replace('echo "[stub-echo] $line"', 'echo "[stub-echo] $line"\n        if [ "$line" = "write-report" ]; then echo "done" > completion.json; fi'))
        try:
            start = subprocess.run([sys.executable, str(Path(SCRIPTS_DIR, 'runner.py')),
                '--workspace', str(Path.cwd()), 'server', 'start', '--timeout', '0'],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
            result = subprocess.run([sys.executable, str(Path(SCRIPTS_DIR, 'runner.py')),
                '--workspace', str(Path.cwd()), 'exec', 'write-report', '--wait-for-file', 'completion.json',
                '--timeout', '2'], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('[wait-for-file] File created/updated', result.stdout)
            self.assertEqual(Path('completion.json').read_text(), 'done\n')
            result = subprocess.run([sys.executable, str(Path(SCRIPTS_DIR, 'runner.py')),
                '--workspace', str(Path.cwd()), 'exec', 'no-report', '--wait-for-file', 'completion.json',
                '--timeout', '1'], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn('Log output after command issue:', result.stdout)
            self.assertIn('[stub-echo] no-report', result.stdout)
            self.assertNotIn('[stub-echo] write-report', result.stdout)
        finally:
            subprocess.run([sys.executable, str(Path(SCRIPTS_DIR, 'runner.py')),
                '--workspace', str(Path.cwd()), 'server', 'stop'], capture_output=True, timeout=10)

    @unittest.skipIf(sys.platform == "win32", "POSIX process fixture")
    def test_timeout_watcher_survives_starting_shell(self):
        import subprocess
        import sys
        import time

        from support import SCRIPTS_DIR, make_stub_server
        make_stub_server(self._sandbox_dir)
        try:
            result = subprocess.run([sys.executable, str(Path(SCRIPTS_DIR, 'runner.py')),
                'server', 'start', '--timeout', '1'], capture_output=True, text=True, timeout=12)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            deadline = time.monotonic() + 8
            while Path(server.STATE_FILE).exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(Path(server.STATE_FILE).exists(), 'Detached auto-stop watcher never removed its instance')
            self.assertFalse(server.find_running_server_pids())
        finally:
            if runtime.read_state():
                server.stop_server()

    def test_configured_ports_reads_network_section_and_extra_args(self):
        Path('Config.toml').write_text(
            '[discover]\nport=7000\nquery_port=7001\n[network]\nport=7787\nquery_port=7788\n',
            encoding='utf-8',
        )
        self.assertEqual(
            runtime.configured_ports(),
            [('tcp', 7787), ('udp', 7787), ('udp', 7788)],
        )
        self.assertEqual(
            runtime.configured_ports(port=7797),
            [('tcp', 7797), ('udp', 7797), ('udp', 7788)],
        )
        self.assertEqual(
            runtime.configured_ports(port=7797, extra_args='--query_port 7798'),
            [('tcp', 7797), ('udp', 7797), ('udp', 7798)],
        )
        self.assertEqual(
            runtime.configured_ports(extra_args=['--port=7807', '--query_port=7808']),
            [('tcp', 7807), ('udp', 7807), ('udp', 7808)],
        )

    def test_configured_ports_ignores_legacy_discover_and_server_sections(self):
        Path('Config.toml').write_text(
            '[discover]\nport=7000\nquery_port=7001\n[server]\nport=7100\nquery_port=7101\n',
            encoding='utf-8',
        )
        self.assertEqual(
            runtime.configured_ports(),
            [('tcp', 7777), ('udp', 7777), ('udp', 7778)],
        )
