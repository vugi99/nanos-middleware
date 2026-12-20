"""Test port allocation must account for independent TCP/UDP exclusions."""

import socket
import unittest
from unittest.mock import MagicMock, patch

import support


class PortReservationTests(unittest.TestCase):
    def test_retries_do_not_repeat_automatic_udp_selection_in_tcp_exclusion(self):
        listeners = []

        def socket_factory(_family, protocol):
            listener = MagicMock()
            listeners.append(listener)

            def bind(address):
                port = address[1] or 59184
                if protocol == socket.SOCK_STREAM and port == 59184:
                    raise PermissionError('Windows TCP excluded port')
                listener.getsockname.return_value = ('127.0.0.1', port)

            listener.bind.side_effect = bind
            return listener

        with (
            patch('support.socket.socket', side_effect=socket_factory),
            patch('support.random.sample', return_value=list(range(60000, 60127))),
        ):
            with support.reserved_test_port(udp=True) as port:
                self.assertEqual(port, 60000)
                listeners[0].bind.assert_called_once_with(('127.0.0.1', 0))
                listeners[2].bind.assert_called_once_with(('127.0.0.1', 60000))
        self.assertEqual(len(listeners), 4)
        for listener in listeners:
            listener.close.assert_called_once()

    def test_retries_excluded_protocol_pair_and_closes_every_socket(self):
        denied_udp, denied_tcp, usable_udp, usable_tcp = [MagicMock() for _ in range(4)]
        denied_udp.getsockname.return_value = ('127.0.0.1', 59184)
        denied_tcp.bind.side_effect = PermissionError('Windows excluded port')
        usable_udp.getsockname.return_value = ('127.0.0.1', 60000)
        listeners = [denied_udp, denied_tcp, usable_udp, usable_tcp]
        with patch('support.socket.socket', side_effect=listeners) as factory:
            with support.reserved_test_port(udp=True) as port:
                self.assertEqual(port, 60000)
                denied_udp.close.assert_called_once()
                denied_tcp.close.assert_called_once()
                usable_udp.close.assert_not_called()
                usable_tcp.close.assert_not_called()
                usable_tcp.bind.assert_called_once_with(('127.0.0.1', 60000))
            self.assertEqual(factory.call_args_list[0].args, (socket.AF_INET, socket.SOCK_DGRAM))
        for listener in listeners:
            listener.close.assert_called_once()

    def test_real_game_port_reserves_tcp_and_udp_until_context_exit(self):
        with support.reserved_test_port(udp=True) as port:
            for protocol in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
                with self.subTest(protocol=protocol), socket.socket(socket.AF_INET, protocol) as contender:
                    with self.assertRaises(OSError):
                        contender.bind(('127.0.0.1', port))

    def test_allocation_failure_has_bounded_retries(self):
        listener = MagicMock()
        listener.bind.side_effect = PermissionError('All ports unavailable')
        with patch('support.socket.socket', return_value=listener) as factory:
            with self.assertRaisesRegex(OSError, 'Cannot allocate a test port'):
                with support.reserved_test_port(udp=True):
                    self.fail('Unavailable port was yielded')
        self.assertEqual(factory.call_count, 128)
        self.assertEqual(listener.close.call_count, 128)
