"""Regression coverage for issue #6 and unavailable WSL host inspection."""

import base64
import io
import json
import os
import subprocess
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import support  # noqa: F401
import client
import client_processes
import runner
import signals
from support import SandboxTestCase

MARKER = '-NanosMiddlewareLaunch=owned'
IDENTITY = {'pid': 7, 'created': '2026-10-07T10:00:00Z',
            'executable': r'C:\Games\NanosWorld-Win64-Shipping.exe', 'command': MARKER}
ENTRY = {'pid': 7, 'identity': IDENTITY, 'launch_marker': MARKER}


class WindowsSnapshotTests(SandboxTestCase):
    def test_terminated_cim_record_is_removed_but_unknown_identity_is_preserved(self):
        missing = {'pid': 7, 'created': IDENTITY['created'], 'executable': None, 'command': None}
        result = SimpleNamespace(returncode=0, stdout=json.dumps([missing]))
        for dead, expected in ((True, {}), (False, {7: missing})):
            with patch('client_processes.subprocess.run', return_value=result), \
                    patch('client_processes.exited', return_value=dead):
                self.assertEqual(client_processes.snapshot(), expected)

    def test_success_and_empty_are_distinct_from_unavailable(self):
        for output, expected in ((json.dumps([IDENTITY]), {7: IDENTITY}), ('[]', {})):
            with patch('client_processes.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=output)) as run:
                self.assertEqual(client_processes.snapshot(), expected)
                self.assertEqual(run.call_args.kwargs['timeout'], 5)
                script = base64.b64decode(run.call_args.args[0][-1]).decode('utf-16-le')
                self.assertTrue(script.startswith("$ErrorActionPreference = 'Stop'"))

    def test_failed_socket_query_is_unknown(self):
        result = SimpleNamespace(returncode=1, stdout='', stderr='UtilBindVsockAnyPort: socket failed 1')
        with patch('client_processes.subprocess.run', return_value=result):
            self.assertIsNone(client_processes.snapshot())
        for error in (FileNotFoundError(), subprocess.TimeoutExpired('powershell.exe', 5)):
            with patch('client_processes.subprocess.run', side_effect=error):
                self.assertIsNone(client_processes.snapshot())

    def test_identity_mismatch_and_missing_fields(self):
        self.assertTrue(client_processes.matches(ENTRY, {7: IDENTITY}))
        for field, value in (('created', 'reused'), ('executable', 'other.exe'), ('command', 'other launch')):
            self.assertFalse(client_processes.matches(ENTRY, {7: {**IDENTITY, field: value}}))
        self.assertIsNone(client_processes.matches(ENTRY, {7: {**IDENTITY, 'executable': None}}))
        self.assertIsNone(client_processes.matches(ENTRY, None))
        self.assertFalse(client_processes.matches(ENTRY, {}))


class ClientOwnershipTests(SandboxTestCase):
    def test_legacy_launcher_record_recovers_tagged_shipping_game(self):
        launcher = {**IDENTITY, 'pid': 42, 'executable': r'C:\Games\NanosWorld.exe'}
        entry = {**ENTRY, 'pid': 42, 'identity': launcher, 'local_server': True}
        client.save_clients_state([entry])
        recovered = client.reconcile_attribution([entry], {7: IDENTITY})
        self.assertEqual(recovered[0]['pid'], 7)
        self.assertEqual(recovered[0]['identity'], IDENTITY)
        self.assertTrue(recovered[0]['local_server'])

    def test_context_stop_leaves_other_context_and_untracked_clients(self):
        with patch.dict(os.environ, {'NANOS_CLIENT_CONTEXT': 'other'}):
            client.save_clients_state([ENTRY])
        with patch.dict(os.environ, {'NANOS_CLIENT_CONTEXT': 'mine'}):
            own = {**ENTRY, 'pid': 8, 'identity': {**IDENTITY, 'pid': 8}}
            client.save_clients_state([own])
            with patch('client.client_processes.snapshot', side_effect=[{7: IDENTITY, 8: own['identity'], 9: IDENTITY}, {7: IDENTITY}, {7: IDENTITY}]), \
                    patch('client.subprocess.run') as run, patch('client.sys.platform', 'linux'):
                self.assertTrue(client.stop_clients())
                self.assertEqual(run.call_args.args[0], ['taskkill.exe', '/PID', '8'])
            self.assertEqual(client.load_clients_state(), [])
        with patch.dict(os.environ, {'NANOS_CLIENT_CONTEXT': 'other'}):
            self.assertEqual(client.load_clients_state(), [ENTRY])

    def test_standalone_compatibility_and_context_validation(self):
        with patch.dict(os.environ, {'NANOS_CLIENT_CONTEXT': 'standalone'}):
            self.assertEqual(client.clients_state_path(), os.path.join('.logs', 'clients.json'))
        with patch.dict(os.environ, {'NANOS_CLIENT_CONTEXT': '../escape'}):
            with self.assertRaises(ValueError):
                client.clients_state_path()

    def test_runner_context_is_inherited_by_session_workers(self):
        with patch.dict(os.environ, {}, clear=False), patch('runner.run_session') as session:
            runner.main(['--workspace', self._sandbox_dir, '--client-context', 'probe', 'session'])
            self.assertEqual(os.environ['NANOS_CLIENT_CONTEXT'], 'probe')
            session.assert_called_once()

    def test_host_unavailable_launch_does_not_spawn_or_erase_records(self):
        client.save_clients_state([ENTRY])
        with patch('client.resolve_client_path', return_value=__file__), \
                patch('client.resolve_connect_address', return_value='127.0.0.1:7777'), \
                patch('client.steam_running', return_value=None), \
                patch('client.client_processes.snapshot', return_value=None), \
                patch('client.subprocess.Popen') as spawn, redirect_stdout(io.StringIO()) as output:
            self.assertFalse(client.start_client())
        spawn.assert_not_called()
        self.assertEqual(client.load_clients_state(), [ENTRY])
        self.assertIn('CLIENT_HOST_UNAVAILABLE', output.getvalue())
        self.assertNotIn('STEAM_NOT_RUNNING', output.getvalue())

    def test_unresolved_launch_keeps_wrapper_diagnostic_only(self):
        with patch('client.resolve_client_path', return_value=__file__), \
                patch('client.resolve_connect_address', return_value='127.0.0.1:7777'), \
                patch('client.steam_running', return_value=True), \
                patch('client.client_processes.snapshot', return_value={}), \
                patch('client.resolve_real_client_pid', return_value=None), \
                patch('client.subprocess.Popen', return_value=SimpleNamespace(pid=42)) as spawn, \
                patch('client.start_health_monitor') as monitor, redirect_stdout(io.StringIO()):
            self.assertFalse(client.start_client(timeout=60))
        spawn.assert_called_once()
        monitor.assert_not_called()
        entry = client.load_clients_state()[0]
        self.assertIsNone(entry['pid'])
        self.assertEqual(entry['wrapper_pid'], 42)
        self.assertEqual(signals.client_failures({})[0]['code'], 'CLIENT_PID_UNRESOLVED')

    def test_status_and_wait_do_not_claim_exit_on_query_failure(self):
        client.save_clients_state([ENTRY])
        with patch('client.client_processes.snapshot', return_value=None), redirect_stdout(io.StringIO()) as output:
            self.assertFalse(client.client_status())
            failures = signals.client_failures({})
        self.assertIn('INACCESSIBLE', output.getvalue())
        self.assertEqual(failures[0]['code'], 'CLIENT_HEALTH_UNAVAILABLE')
        self.assertEqual(failures[0]['process_status'], 'unknown')
        self.assertEqual(failures[1]['code'], 'CLIENT_HOST_UNAVAILABLE')
        self.assertEqual(client.load_clients_state(), [ENTRY])

    def test_timeout_refuses_reused_pid_and_previous_launch(self):
        client.save_clients_state([ENTRY])
        with patch('client.client_processes.snapshot', return_value={7: {**IDENTITY, 'created': 'reused'}}), \
                patch('client.stop_clients') as stop:
            client.run_timeout_watcher(7, 60, MARKER)
            client.run_timeout_watcher(7, 60, 'old-launch')
        stop.assert_not_called()

    def test_unresolved_launch_recovers_only_a_unique_marked_identity(self):
        entry = {'pid': None, 'wrapper_pid': 42, 'launch_marker': MARKER, 'attribution': 'unresolved'}
        client.save_clients_state([entry])
        with patch('client.client_processes.snapshot', side_effect=[{7: IDENTITY}, {}, {}]), \
                patch('client.subprocess.run') as run, patch('client.sys.platform', 'linux'):
            self.assertTrue(client.stop_clients())
        self.assertEqual(run.call_args.args[0], ['taskkill.exe', '/PID', '7'])
        self.assertEqual(client.load_clients_state(), [])

    def test_timeout_stops_exact_launch(self):
        client.save_clients_state([ENTRY])
        with patch('client.client_processes.snapshot', return_value={7: IDENTITY}), \
                patch('client.time.monotonic', side_effect=[0, 61]), patch('client.stop_clients') as stop:
            client.run_timeout_watcher(7, 60, MARKER)
        stop.assert_called_once_with(target_pid=7, launch_marker=MARKER)
