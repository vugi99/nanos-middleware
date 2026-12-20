"""A durable host must recover sandbox clients without weakening ownership."""

import io
import json
import threading
import time
import unittest
from contextlib import contextmanager, redirect_stdout
from datetime import timedelta
from unittest.mock import Mock, patch

import support  # noqa: F401
import windows_host
from support import SandboxTestCase


class HostTests(SandboxTestCase):
    def test_steam_status_is_exposed_as_authenticated_read_only_host_action(self):
        receipt = {
            "ok": True,
            "host_state": {"degraded": False, "memory_mb": {"available": 4096}},
        }
        with patch("steam_control.load_config", return_value="config") as load, patch(
            "steam_control.dispatch", return_value=receipt
        ) as dispatch:
            result = windows_host.dispatch("steam_status", {}, "game.exe")
        self.assertIs(result, receipt)
        load.assert_called_once_with()
        dispatch.assert_called_once_with(
            "status", "config", base_dir=windows_host.Path.cwd()
        )

    def test_steam_degradation_report_requires_known_exhaustion_code(self):
        with self.assertRaisesRegex(windows_host.HostError, "Invalid Steam degradation report"):
            windows_host.dispatch("steam_degradation_report", {"code": "other"}, "game.exe")

        with patch("steam_control.load_config", return_value="config"), patch(
            "steam_control.dispatch", return_value={"recorded": True}
        ) as dispatch:
            result = windows_host.dispatch(
                "steam_degradation_report",
                {"code": "CLIENT_STEAM_AUTH_EXHAUSTED"},
                "game.exe",
            )
        self.assertTrue(result["recorded"])
        dispatch.assert_called_once_with(
            "report_auth_ticket_exhaustion",
            "config",
            base_dir=windows_host.Path.cwd(),
        )

    @contextmanager
    def repair_fixture(self, *, health=None, rows=None, argv=None, result=None):
        workspace = str(windows_host.Path.cwd())
        executable = str(windows_host.Path('game.exe').resolve())
        arguments = [windows_host.sys.executable, windows_host.__file__, '--serve', workspace, executable]
        created = windows_host.datetime.fromtimestamp(time.time() - 60, windows_host.timezone.utc).isoformat()
        row = {'pid': 42, 'identity': created, 'executable': windows_host.sys.executable,
               'command': 'python windows_host.py --serve workspace game.exe'}
        with patch('windows_host.sys.platform', 'win32'), \
                patch('windows_host._read_endpoint', side_effect=health or [None, None]), \
                patch('windows_host._command_argv', return_value=argv or arguments), \
                patch('nanos_middleware.runtime._windows_snapshot', return_value=rows if rows is not None else {42: row}) as snapshot, \
                patch('nanos_middleware.runtime._windows_actions', return_value=result if result is not None else [{'pid': 42, 'status': 'terminated'}]) as action, \
                redirect_stdout(io.StringIO()):
            yield workspace, executable, row, snapshot, action

    def test_repair_stops_only_exact_stale_host_with_pinned_identity(self):
        with self.repair_fixture() as (workspace, executable, row, snapshot, action):
            windows_host.repair_stale(workspace, executable)
        action.assert_called_once_with([row], 'terminate')

    def test_repair_leaves_healthy_host_untouched(self):
        with self.repair_fixture(health=[{'pid': 42}]) as (workspace, executable, row, snapshot, action):
            windows_host.repair_stale(workspace, executable)
        snapshot.assert_not_called()
        action.assert_not_called()

    def test_repair_rechecks_health_before_stopping(self):
        with self.repair_fixture(health=[None, {'pid': 42}]) as (workspace, executable, row, snapshot, action):
            windows_host.repair_stale(workspace, executable)
        action.assert_not_called()

    def test_repair_refuses_ambiguous_hosts(self):
        with self.repair_fixture() as (workspace, executable, row, snapshot, action):
            snapshot.return_value = {42: row, 43: dict(row, pid=43)}
            with self.assertRaisesRegex(windows_host.HostError, 'Multiple matching'):
                windows_host.repair_stale(workspace, executable)
        action.assert_not_called()

    def test_repair_refuses_new_hosts_and_unknown_creation_time(self):
        for identity in [windows_host.datetime.now(windows_host.timezone.utc).isoformat(), 'unreadable', '2026-01-01T00:00:00']:
            with self.subTest(identity=identity):
                with self.repair_fixture() as (workspace, executable, row, snapshot, action):
                    row['identity'] = identity
                    with self.assertRaises(windows_host.HostError):
                        windows_host.repair_stale(workspace, executable)
                action.assert_not_called()

    @unittest.skipUnless(windows_host.sys.platform == 'win32', 'Windows command-line parser')
    def test_native_command_parser_preserves_quoted_paths(self):
        command = '"C:\\Program Files\\Python\\python.exe" "C:\\server root\\windows_host.py" --serve "C:\\server root" "C:\\game root\\NanosWorld.exe"'
        self.assertEqual(windows_host._command_argv(command), [
            r'C:\Program Files\Python\python.exe', r'C:\server root\windows_host.py',
            '--serve', r'C:\server root', r'C:\game root\NanosWorld.exe'])

    @unittest.skipUnless(windows_host.sys.platform == 'win32', 'Native pinned Windows process recovery')
    def test_native_repair_terminates_exact_host_and_preserves_other_workspace(self):
        workspace = windows_host.Path.cwd()
        script = workspace / 'windows_host.py'
        script.write_text('import time\ntime.sleep(60)\n')
        executable = str(workspace / 'game.exe')
        command = [windows_host.sys.executable, str(script), '--serve']
        owned = windows_host.subprocess.Popen(command + [str(workspace), executable])
        peer = None
        try:
            peer = windows_host.subprocess.Popen(command + [str(workspace / 'peer'), executable])
            # Advance only recovery's age guard; the real CIM creation identity
            # and pinned Windows termination remain unmodified.
            clock = Mock(wraps=windows_host.datetime)
            clock.now.return_value = windows_host.datetime.now(windows_host.timezone.utc) + timedelta(seconds=30)
            with patch('windows_host.__file__', str(script)), patch('windows_host.datetime', clock), \
                    redirect_stdout(io.StringIO()):
                windows_host.repair_stale(str(workspace), executable)
            owned.wait(timeout=5)
            self.assertIsNone(peer.poll())
        finally:
            for process in (owned, peer):
                if process is not None:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)

    def test_start_forwards_repair_flag_to_windows_bootstrap(self):
        with patch('windows_host.available', side_effect=[False, True]), \
                patch('windows_host.request', return_value=[]), \
                patch('client.resolve_client_path', return_value=__file__), \
                patch('window_capture._windows_path', side_effect=str), \
                patch('window_capture._python_command', return_value=['python.exe']), \
                patch('windows_host.subprocess.run', return_value=Mock(returncode=0)) as bootstrap, \
                redirect_stdout(io.StringIO()):
            windows_host.start(repair=True)
        self.assertEqual(bootstrap.call_args.args[0][-1], '--repair-stale')
        self.assertEqual(bootstrap.call_args.kwargs['timeout'], 30)

    @patch('windows_host.sys.platform', 'linux')
    def test_failed_launcher_accepts_authenticated_detached_host(self):
        with patch('windows_host.available', side_effect=[False, True]), \
                patch('windows_host.request', return_value=[]) as snapshot, \
                patch('client.resolve_client_path', return_value=__file__), \
                patch('window_capture._windows_path', side_effect=str), \
                patch('window_capture._python_command', return_value=['python.exe']), \
                patch('windows_host.subprocess.run', return_value=Mock(returncode=1, stderr='', stdout='')), \
                redirect_stdout(io.StringIO()):
            windows_host.start(repair=True)
        snapshot.assert_called_once_with('snapshot')

    @patch('windows_host.sys.platform', 'linux')
    def test_failed_launcher_without_host_reports_exit_code(self):
        with patch('windows_host.available', return_value=False), \
                patch('windows_host.request') as snapshot, \
                patch('client.resolve_client_path', return_value=__file__), \
                patch('window_capture._windows_path', side_effect=str), \
                patch('window_capture._python_command', return_value=['python.exe']), \
                patch('windows_host.subprocess.run', return_value=Mock(returncode=7, stderr='', stdout='')), \
                patch('windows_host.time.monotonic', side_effect=[0, 16]):
            with self.assertRaisesRegex(windows_host.HostError, 'exit code 7.*no diagnostic'):
                windows_host.start()
        snapshot.assert_not_called()

    @patch('windows_host.sys.platform', 'linux')
    def test_bootstrap_vsock_failure_explains_host_recovery_without_launch_retry(self):
        diagnostic = '<3>WSL ERROR: UtilBindVsockAnyPort:317: socket failed 1'
        with patch('windows_host.available', return_value=False), \
                patch('client.resolve_client_path', return_value=__file__), \
                patch('window_capture._windows_path', side_effect=str), \
                patch('window_capture._python_command', return_value=['python.exe']), \
                patch('windows_host.subprocess.run', return_value=Mock(returncode=1, stderr=diagnostic)) as bootstrap:
            with self.assertRaisesRegex(windows_host.HostError, 'WSL_INTEROP_UNAVAILABLE.*allowed host context') as failure:
                windows_host.start(repair=True)
        self.assertIn(diagnostic, str(failure.exception))
        self.assertIn('--host-dir', str(failure.exception))
        bootstrap.assert_called_once()

    def test_repair_refuses_incomplete_identity_and_wrong_interpreter(self):
        for field, value in [('identity', None), ('executable', None), ('executable', '/other/python.exe')]:
            with self.subTest(field=field, value=value):
                with self.repair_fixture() as (workspace, executable, row, snapshot, action):
                    row[field] = value
                    with self.assertRaisesRegex(windows_host.HostError, 'uncertain'):
                        windows_host.repair_stale(workspace, executable)
                action.assert_not_called()

    def test_repair_does_not_stop_foreign_workspace_script_or_game(self):
        workspace = str(windows_host.Path.cwd())
        executable = str(windows_host.Path('game.exe').resolve())
        original = [windows_host.sys.executable, windows_host.__file__, '--serve', workspace, executable]
        for index, value in [(1, '/other/windows_host.py'), (2, '--watch'), (3, '/other/workspace')]:
            argv = original.copy()
            argv[index] = value
            with self.subTest(index=index):
                with self.repair_fixture(argv=argv) as (workspace, executable, row, snapshot, action):
                    windows_host.repair_stale(workspace, executable)
                action.assert_not_called()
        with self.repair_fixture(rows={9: {'pid': 9, 'command': 'NanosWorld.exe +connect localhost'}}) as (workspace, executable, row, snapshot, action):
            windows_host.repair_stale(workspace, executable)
        action.assert_not_called()

    def test_repair_refuses_changed_client_installation(self):
        with self.repair_fixture() as (workspace, executable, row, snapshot, action):
            with self.assertRaisesRegex(windows_host.HostError, 'uncertain'):
                windows_host.repair_stale(workspace, executable + '.other')
        action.assert_not_called()

    def test_repair_refuses_unconfirmed_stop_or_reused_pid(self):
        for result in [[], [{'pid': 42, 'status': 'mismatch'}], [{'pid': 99, 'status': 'terminated'}]]:
            with self.subTest(result=result):
                with self.repair_fixture(result=result) as (workspace, executable, row, snapshot, action):
                    with self.assertRaisesRegex(windows_host.HostError, 'exit unconfirmed'):
                        windows_host.repair_stale(workspace, executable)

    def test_initial_heartbeat_failure_releases_mutex(self):
        kernel = Mock()
        kernel.CreateMutexW.return_value = 123
        with patch('windows_host.sys.platform', 'win32'), \
                patch('windows_host.ctypes.WinDLL', return_value=kernel, create=True), \
                patch('windows_host.ctypes.get_last_error', return_value=0, create=True), \
                patch('windows_host.publish', side_effect=PermissionError('UNC access denied')):
            with self.assertRaisesRegex(PermissionError, 'UNC access denied'):
                windows_host.serve(str(windows_host.Path.cwd()), 'game.exe')
        kernel.CloseHandle.assert_called_once_with(123)

    def test_later_heartbeat_failure_stops_host_and_releases_mutex(self):
        kernel = Mock()
        kernel.CreateMutexW.return_value = 123
        with patch('windows_host.sys.platform', 'win32'), \
                patch('windows_host.ctypes.WinDLL', return_value=kernel, create=True), \
                patch('windows_host.ctypes.get_last_error', return_value=0, create=True), \
                patch('windows_host.HEARTBEAT_INTERVAL_SECONDS', 0.01), \
                patch('windows_host.HEARTBEAT_BACKOFF_MAX_SECONDS', 0.02), \
                patch('windows_host.HEARTBEAT_MAX_CONSECUTIVE_FAILURES', 3), \
                patch(
                    'windows_host.publish',
                    side_effect=[
                        None,
                        PermissionError('UNC access denied'),
                        PermissionError('UNC access denied'),
                        PermissionError('UNC access denied'),
                    ],
                ), \
                redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(windows_host.HostError, 'heartbeat publication failed'):
                windows_host.serve(str(windows_host.Path.cwd()), 'game.exe')
        kernel.CloseHandle.assert_called_once_with(123)
        error_file = windows_host.directory() / windows_host.HEARTBEAT_ERROR_FILE
        self.assertTrue(error_file.is_file())
        recorded = json.loads(error_file.read_text(encoding='utf-8'))
        self.assertIn('UNC access denied', recorded['error'])
        self.assertEqual(recorded['consecutive_failures'], 3)

    def test_transient_heartbeat_failures_recover_without_stopping_host(self):
        kernel = Mock()
        kernel.CreateMutexW.return_value = 456
        calls = {'n': 0}

        def publish_side_effect(value):
            calls['n'] += 1
            if calls['n'] in (2, 3):
                raise PermissionError('transient UNC lock')
            # Write host.json on call 1 and 4; send shutdown on call 4.
            windows_host.directory().mkdir(parents=True, exist_ok=True)
            (windows_host.directory() / 'host.json').write_text(json.dumps(value), encoding='utf-8')
            if calls['n'] == 4:
                req = windows_host.directory() / 'stop.request'
                req.write_text(json.dumps({
                    'id': 'stop', 'token': value['token'], 'action': 'shutdown',
                    'payload': {}, 'expires': time.time() + 10,
                }), encoding='utf-8')

        with patch('windows_host.sys.platform', 'win32'), \
                patch('windows_host.ctypes.WinDLL', return_value=kernel, create=True), \
                patch('windows_host.ctypes.get_last_error', return_value=0, create=True), \
                patch('windows_host.HEARTBEAT_INTERVAL_SECONDS', 0.01), \
                patch('windows_host.HEARTBEAT_BACKOFF_MAX_SECONDS', 0.02), \
                patch('windows_host.HEARTBEAT_MAX_CONSECUTIVE_FAILURES', 4), \
                patch('windows_host.publish', side_effect=publish_side_effect), \
                redirect_stdout(io.StringIO()):
            windows_host.serve(str(windows_host.Path.cwd()), 'game.exe')
        kernel.CloseHandle.assert_called_once_with(456)
        self.assertGreaterEqual(calls['n'], 4)
        self.assertFalse((windows_host.directory() / windows_host.HEARTBEAT_ERROR_FILE).exists())

    def test_publish_fallback_heartbeat_and_bridge_error_surfacing(self):
        from nanos_middleware.windows_bridge import WindowsBridge

        payload = {'pid': 1, 'token': 'tok', 'heartbeat': time.time(), 'executable': 'game.exe'}
        with patch('windows_host.atomic', side_effect=PermissionError('sharing violation')):
            windows_host.publish(payload)
        bridge = WindowsBridge(windows_host.directory())
        health = bridge.health_status()
        self.assertTrue(health['available'])
        self.assertEqual(health['source'], 'fallback_heartbeat')
        self.assertIn('sharing violation', health['last_error']['error'])

    def test_bootstrap_timeout_includes_new_host_log_diagnostics(self):
        def bootstrap(*args, **kwargs):
            (windows_host.directory() / 'host.log').write_text('Windows host mutex is held by another bridge process.')
            return Mock(returncode=0)

        with patch('windows_host.available', return_value=False), \
                patch('client.resolve_client_path', return_value=__file__), \
                patch('window_capture._windows_path', side_effect=str), \
                patch('window_capture._python_command', return_value=['python.exe']), \
                patch('windows_host.subprocess.run', side_effect=bootstrap), \
                patch('windows_host.time.monotonic', side_effect=[0, 16]):
            with self.assertRaisesRegex(windows_host.HostError, 'mutex is held by another bridge process'):
                windows_host.start()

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

    @patch('windows_host.sys.platform', 'linux')
    def test_heartbeat_tolerates_small_wsl_clock_skew_and_transient_read_error(self):
        from nanos_middleware.windows_bridge import WindowsBridge

        future_slightly = time.time() + 0.25
        windows_host.publish({'pid': 1, 'token': 'tok', 'heartbeat': future_slightly, 'executable': 'game.exe'})
        bridge = WindowsBridge(windows_host.directory())
        self.assertTrue(bridge.health_status()['available'])
        self.assertTrue(windows_host.available())
        self.assertEqual(bridge._read_fresh_host()['token'], 'tok')

        # Transient read error during atomic replacement retries and succeeds.
        original_read = bridge._read_host
        calls = {'n': 0}

        def flaky_read():
            calls['n'] += 1
            if calls['n'] == 1:
                raise FileNotFoundError('transient replace race')
            return original_read()

        with patch.object(bridge, '_read_host', side_effect=flaky_read), \
                patch('nanos_middleware.windows_bridge.time.sleep'):
            self.assertEqual(bridge._read_fresh_host()['token'], 'tok')
        self.assertEqual(calls['n'], 2)

        # Far-future heartbeat is still rejected.
        windows_host.publish({'pid': 1, 'token': 'tok', 'heartbeat': time.time() + 10.0, 'executable': 'game.exe'})
        self.assertFalse(bridge.health_status()['available'])
        self.assertFalse(windows_host.available())


if __name__ == '__main__':
    unittest.main()
