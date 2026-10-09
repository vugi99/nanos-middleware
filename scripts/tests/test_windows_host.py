"""A durable host must recover sandbox clients without weakening ownership."""

import io
import json
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import support  # noqa: F401
import windows_host
from support import SandboxTestCase


class HostTests(SandboxTestCase):
    def test_runtime_installation_is_read_only_and_uses_configured_path(self):
        evidence = {'path': '/configured/game.exe', 'version': '1.158.2', 'status': 'known'}
        with patch('nanos_middleware.versions.client_installation', return_value=evidence) as read, \
                patch('windows_host.subprocess.run') as launch:
            self.assertEqual(windows_host.dispatch('runtime_installation', {}, '/configured/game.exe'), evidence)
        read.assert_called_once_with('/configured/game.exe')
        launch.assert_not_called()

    def test_stale_host_is_not_available(self):
        windows_host.publish({'token': 'secret', 'heartbeat': time.time() - 30})
        self.assertFalse(windows_host.available())
        with self.assertRaises(windows_host.HostError):
            windows_host.request('snapshot', timeout=0.1)

    def test_live_host_recovers_snapshot_when_interop_is_broken(self):
        import client_processes
        identity = {'pid': 7, 'created': 'today', 'command': 'marker', 'executable': 'game.exe'}
        with patch('windows_host.available', return_value=True), \
                patch('windows_host.request', return_value=[identity]) as request, \
                patch('client_processes.subprocess.run') as direct:
            self.assertEqual(client_processes.snapshot(), {7: identity})
        request.assert_called_once_with('snapshot')
        direct.assert_not_called()

    def test_stop_rejects_reused_pid_on_host(self):
        entry = {'pid': 7, 'launch_marker': 'marker', 'identity': {
            'created': 'old', 'executable': 'game.exe', 'command': 'marker'}}
        with patch('client_processes.snapshot', return_value={7: {
                'created': 'new', 'executable': 'game.exe', 'command': 'marker'}}), \
                patch('windows_host.subprocess.run') as kill:
            with self.assertRaises(windows_host.HostError):
                windows_host.dispatch('stop', {'entry': entry}, 'game.exe')
        kill.assert_not_called()

    def test_runtime_action_checks_actual_executable_not_supplied_path(self):
        node = {'pid': 42, 'identity': 'creation', 'executable': '/game/NanosWorld.exe'}
        actual = dict(node, executable='/other/unrelated.exe')
        with patch('nanos_middleware.runtime._windows_snapshot', return_value={42: actual}), \
                patch('nanos_middleware.runtime._windows_actions') as action:
            with self.assertRaises(windows_host.HostError):
                windows_host.dispatch('runtime_actions', {'nodes': [node], 'action': 'terminate'}, '/game/NanosWorld.exe')
        action.assert_not_called()

    def test_runtime_action_refuses_reused_identity(self):
        node = {'pid': 42, 'identity': 'old', 'executable': '/game/NanosWorld.exe'}
        with patch('nanos_middleware.runtime._windows_snapshot', return_value={42: dict(node, identity='new')}), \
                patch('nanos_middleware.runtime._windows_actions') as action:
            with self.assertRaises(windows_host.HostError):
                windows_host.dispatch('runtime_actions', {'nodes': [node], 'action': 'terminate'}, '/game/NanosWorld.exe')
        action.assert_not_called()

    def test_runtime_action_allows_confirmed_dead_external_child(self):
        node = {'pid': 42, 'identity': 'old', 'executable': '/windows/system32/conhost.exe'}
        with patch('nanos_middleware.runtime._windows_snapshot', return_value={}), \
                patch('nanos_middleware.runtime._windows_actions', return_value=[]) as action:
            self.assertEqual(windows_host.dispatch('runtime_actions', {'nodes': [node], 'action': 'terminate'}, '/game/NanosWorld.exe'), [])
        action.assert_called_once_with([node], 'terminate')

    def test_runtime_action_refuses_live_external_child(self):
        node = {'pid': 42, 'identity': 'old', 'executable': '/windows/system32/conhost.exe'}
        with patch('nanos_middleware.runtime._windows_snapshot', return_value={42: node}), \
                patch('nanos_middleware.runtime._windows_actions') as action:
            with self.assertRaises(windows_host.HostError):
                windows_host.dispatch('runtime_actions', {'nodes': [node], 'action': 'terminate'}, '/game/NanosWorld.exe')
        action.assert_not_called()

    def test_host_rejects_arbitrary_commands_and_other_executables(self):
        with self.assertRaises(windows_host.HostError):
            windows_host.dispatch('exec', {'argv': ['cmd.exe']}, 'game.exe')
        with self.assertRaises(windows_host.HostError):
            windows_host.dispatch('launch', {'argv': ['cmd.exe', '/c', 'exit']}, 'game.exe')

    @patch('windows_host.sys.platform', 'linux')
    def test_file_roundtrip_and_cleanup(self):
        windows_host.publish({'token': 'secret', 'heartbeat': time.time()})

        def reply():
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                for path in windows_host.directory().glob('*.request'):
                    message = json.loads(path.read_text())
                    windows_host.atomic(path.with_suffix('.reply'), {
                        'token': message['token'], 'id': message['id'], 'ok': True, 'result': []})
                    return
                time.sleep(0.01)

        thread = threading.Thread(target=reply)
        thread.start()
        try:
            self.assertEqual(windows_host.request('snapshot', timeout=2), [])
        finally:
            thread.join(timeout=3)
        self.assertEqual(list(windows_host.directory().glob('*.request')), [])
        self.assertEqual(list(windows_host.directory().glob('*.reply')), [])

    @patch('windows_host.sys.platform', 'linux')
    def test_timeout_does_not_replay_request(self):
        windows_host.publish({'token': 'secret', 'heartbeat': time.time()})
        with self.assertRaisesRegex(windows_host.HostError, 'delivery may have occurred'):
            windows_host.request('launch', timeout=0.1)
        self.assertEqual(list(windows_host.directory().glob('*.request')), [])

    def test_uncertain_launch_preserves_marker_for_reconciliation(self):
        import client
        with patch('client.resolve_client_path', return_value=__file__), \
                patch('client.steam_running', return_value=True), \
                patch('client.client_processes.snapshot', return_value={}), \
                patch('windows_host.available', return_value=True), \
                patch('window_capture._windows_path', return_value='game.exe'), \
                patch('windows_host.request', side_effect=windows_host.HostError('timeout')), \
                redirect_stdout(io.StringIO()):
            self.assertFalse(client.start_client(timeout=0))
        entry = client.load_clients_state()[0]
        self.assertEqual(entry['attribution'], 'unresolved')
        self.assertIsNone(entry['pid'])
        self.assertTrue(entry['launch_marker'].startswith('-NanosMiddlewareLaunch='))

    def test_shared_file_replace_retries_permission_error(self):
        original = windows_host.Path.replace
        attempts = []

        def replace(path, destination):
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError('UNC reader still holds file')
            return original(path, destination)

        with patch.object(windows_host.Path, 'replace', replace), patch('windows_host.time.sleep'):
            windows_host.publish({'token': 'secret', 'heartbeat': time.time()})
        self.assertEqual(len(attempts), 2)
        self.assertTrue(windows_host.directory().joinpath('host.json').exists())

    def test_native_watcher_stops_game_without_mutating_shared_tracking(self):
        import client
        entry = {'pid': 7, 'launch_marker': 'marker', 'timeout': 60}
        with patch.dict(client.os.environ, {}, clear=False), \
                patch('client.load_clients_state', return_value=[entry]), \
                patch('client_processes.snapshot', return_value={}), \
                patch('client_processes.matches', return_value=True), \
                patch('windows_host.time.monotonic', side_effect=[0, 61, 62, 67]), \
                patch('windows_host.dispatch') as dispatch, \
                patch('client.save_clients_state') as save, redirect_stdout(io.StringIO()):
            windows_host.watch(entry, 'probe', 'game.exe')
        self.assertEqual(dispatch.call_count, 2)
        dispatch.assert_called_with('stop', {'entry': entry, 'force': True}, 'game.exe')
        save.assert_not_called()


if __name__ == '__main__':
    unittest.main()
