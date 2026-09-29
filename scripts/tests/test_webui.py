"""WebUI transport tests; no game process required."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401 (adds scripts/ to sys.path)
import webui


class WebUITests(unittest.TestCase):
    def test_command_uses_only_hex_payload(self):
        command = webui.encode_request('a'*32, 'eval', 2, 4, '\"\npackage reload all\n💡')
        prefix, payload = command.split(' ')
        self.assertEqual(prefix, 'middleware_webui')
        obj = json.loads(bytes.fromhex(payload))
        self.assertEqual(obj['expression'], '\"\npackage reload all\n💡')
        self.assertEqual(obj['player'], 2)

    def test_request_limits(self):
        for player, ui, expression in [(0, 1, ''), (1, -1, ''), (1, 1, 'x'*8193)]:
            with self.assertRaises(ValueError):
                webui.encode_request('a'*32, 'eval', player, ui, expression)

    def test_reply_is_exactly_correlated(self):
        rid = 'a'*32
        self.assertIsNone(webui.parse_reply('[middleware] RESPONSE '+ 'b'*32 + ' {}', rid))
        self.assertEqual(webui.parse_reply('2026-09-29 23:00:00 SCRIPT [middleware] RESPONSE '+rid+' {"ok":true,"result":2}', rid)['result'], 2)
        self.assertIsNone(webui.parse_reply('echo [middleware] RESPONSE '+rid+' invalid',rid))

    def test_malformed_correlated_reply_fails(self):
        with self.assertRaises(ValueError):
            webui.parse_reply('[middleware] RESPONSE '+ 'a'*32 + ' {"ok":3}', 'a'*32)

    def test_transport_returns_only_new_reply(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder)/'session.log'
            log.write_text('[middleware] RESPONSE '+ 'a'*32 + ' {"ok":true,"result":"stale"}\n')
            def issue(command, ipc_timeout=5.0):
                request = json.loads(bytes.fromhex(command.split()[1]))
                with log.open('a') as output:
                    output.write('[middleware] RESPONSE '+request['id']+' {"ok":true,"result":"fresh"}\n')
                return True
            with patch('webui.server.find_running_server_pids', return_value=[1]), patch('webui.current_log', return_value=log), patch('webui.server.execute_command', side_effect=issue):
                self.assertEqual(webui.request('eval',1,ui=1,timeout=1)['result'], 'fresh')

    def test_cli_webui_dispatch_and_error_exit(self):
        import runner
        with patch('runner.webui.request', return_value={'ok': True, 'result': []}) as call, patch('builtins.print'):
            runner.main(['webui','list','--player','7'])
            call.assert_called_once_with('list',7,None,'',15)
        with patch('runner.webui.request', return_value={'ok': False, 'error': 'missing'}), patch('builtins.print'):
            with self.assertRaises(SystemExit) as err:
                runner.main(['webui','inspect','--player','7','--ui','2147483648'])
            self.assertEqual(err.exception.code, 1)

    def test_timeout_validation(self):
        for value in (0, -1, float('nan'), float('inf'), 121):
            with self.assertRaises(ValueError):
                webui.request('list',1,timeout=value)

    def test_reply_requires_result_or_error(self):
        for encoded in ('{"ok":true}', '{"ok":false}', '{"ok":false,"error":5}'):
            with self.assertRaises(ValueError):
                webui.parse_reply('[middleware] RESPONSE '+ 'a'*32 +' '+encoded, 'a'*32)
        self.assertIsNone(webui.parse_reply('[middleware] RESPONSE '+ 'a'*32 +' {"ok":true,"result":null}', 'a'*32)['result'])

    def test_list_schema(self):
        with self.assertRaises(ValueError):
            webui.validate_result({'ok':True,'result':{}}, 'list')

    def test_metadata_schema(self):
        with self.assertRaises(ValueError):
            webui.validate_result({'ok':True,'result':[{'id':-1,'name':'UI','ready':True}]}, 'list')
        with self.assertRaises(ValueError):
            webui.validate_result({'ok':True,'result':{'title':'UI','url':'file://UI','readyState':'complete','html':''}}, 'inspect')

    def test_reply_rejects_non_json_nan(self):
        with self.assertRaises(ValueError):
            webui.parse_reply('[middleware] RESPONSE '+ 'a'*32 +' {"ok":true,"result":NaN}', 'a'*32)
