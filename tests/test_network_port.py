"""The network connection for XOR units: everything in one call, short waits, clear errors."""

import socket
import time
import unittest
from unittest.mock import patch

from custom_components.novus300bus.network_port import NetworkPort


class NetworkPortTest(unittest.TestCase):
    def setUp(self):
        self.server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.server.close)
        self.url = f"socket://127.0.0.1:{self.server.getsockname()[1]}"

    def connect(self):
        port = NetworkPort(self.url)
        self.addCleanup(port.close)
        converter, _ = self.server.accept()
        self.addCleanup(converter.close)
        return port, converter

    def check_read_and_timeout(self, port, converter):
        converter.sendall(bytes(range(200)))
        time.sleep(0.05)
        self.assertEqual(port.read(port.in_waiting or 1), bytes(range(200)))  # in one call
        started = time.monotonic()
        self.assertEqual(port.read(port.in_waiting or 1), b"")
        self.assertAlmostEqual(time.monotonic() - started, 1, delta=0.4)
        converter.sendall(b"\x01")  # still usable after a timeout
        self.assertEqual(port.read(), b"\x01")

    def test_reads_all_that_arrived_and_times_out(self):
        port, converter = self.connect()
        self.assertIsNone(port._socket.gettimeout())  # the kernel waits
        self.check_read_and_timeout(port, converter)

    def test_without_kernel_timeouts(self):
        real = socket.socket.setsockopt

        def refuse(sock, level, option, value):
            if option in (socket.SO_RCVTIMEO, socket.SO_SNDTIMEO) and level == socket.SOL_SOCKET:
                raise OSError("Invalid argument")
            return real(sock, level, option, value)

        with patch.object(socket.socket, "setsockopt", refuse):
            port, converter = self.connect()
        self.assertEqual(port._socket.gettimeout(), 1)
        self.check_read_and_timeout(port, converter)

    def test_sends_at_once_and_returns_the_count(self):
        port, converter = self.connect()
        self.assertTrue(port._socket.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        self.assertEqual(port.write(b"\x01\x03\x02\x07\x01\x00\xf8"), 7)
        self.assertEqual(converter.recv(100), b"\x01\x03\x02\x07\x01\x00\xf8")

    def test_a_blocked_connection_does_not_hang_the_reader(self):
        port, _ = self.connect()  # the converter never reads
        port._socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        started = time.monotonic()
        with self.assertRaises(OSError):
            while time.monotonic() - started < 10:
                port.write(bytes(4096))
        self.assertLess(time.monotonic() - started, 8)

    def test_closed_by_the_converter(self):
        port, converter = self.connect()
        converter.close()
        with self.assertRaisesRegex(OSError, "closed by the converter"):
            port.read()

    def test_the_context_closes_the_connection(self):
        with NetworkPort(self.url) as port:
            self.assertEqual(port.port, self.url)
        self.assertEqual(port._socket.fileno(), -1)

    def test_bad_addresses_are_connection_errors(self):
        for url in ("socket://127.0.0.1", "socket://:4196", "socket://host:99999", "tcp://a:1"):
            with self.subTest(url), self.assertRaisesRegex(OSError, "invalid address"):
                NetworkPort(url)


if __name__ == "__main__":
    unittest.main()
