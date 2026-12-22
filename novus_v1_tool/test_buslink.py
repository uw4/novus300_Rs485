#!/usr/bin/env python3
"""Tests for novus_bus.BusLink and the keep-alive's reconnect, against a fake converter on localhost.

A converter restart (21.12.2026) left open connections dead without notice: no error, no close, no data.
The fake converter does the same: it stops sending on its first connection but keeps it open.

    .venv/bin/python -m unittest test_buslink -v
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from novus_bus import BusLink, build

POLL07 = build(0x07, 0x01)
REPLY07 = build(0x01, 0x02, b"\x07\x01\x00")


class FakeConverter:
    """Accepts connections; the first one goes dead after `dead_after` s, later ones get polls to 07."""

    def __init__(self, dead_after: float = 0.6, every: float = 0.1) -> None:
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.dead_after, self.every = dead_after, every
        self.accepted = 0
        self.received: list[bytes] = []
        self.stop = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        self.srv.settimeout(0.1)
        while not self.stop:
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            self.accepted += 1
            threading.Thread(target=self._client, args=(conn, self.accepted), daemon=True).start()

    def _client(self, conn: socket.socket, n: int) -> None:
        conn.settimeout(0.05)
        t0 = time.monotonic()
        while not self.stop:
            if n > 1 or time.monotonic() - t0 < self.dead_after:  # the first connection goes dead, stays open
                try:
                    conn.sendall(POLL07)
                except OSError:
                    return
            try:
                data = conn.recv(99)
                if data:
                    self.received.append(data)
            except socket.timeout:
                pass
            except OSError:
                return
            time.sleep(self.every)

    def close(self) -> None:
        self.stop = True
        self.srv.close()


class BusLinkTest(unittest.TestCase):
    def test_reconnects_when_a_connection_goes_dead(self):
        conv, events = FakeConverter(), []
        link = BusLink("127.0.0.1", conv.port, events.append, silence_s=0.5, retry_s=0.1)
        got_after = None
        t0 = time.monotonic()
        while time.monotonic() - t0 < 4:
            data = link.recv(0.05)
            if data and conv.accepted >= 2:
                got_after = time.monotonic() - t0
                break
        link.close()
        conv.close()
        self.assertIsNotNone(got_after, events)
        self.assertLess(got_after, 2.5)
        self.assertIn("no data for 0.5 s - reconnecting (converter restarted, or mains off)", events)
        self.assertTrue(any(e.startswith("reconnected to 127.0.0.1") for e in events), events)
        self.assertIn("bus data again after 1 reconnect(s)", events)

    def test_converter_unreachable_then_back(self):
        srv = socket.create_server(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.close()  # nothing listens: connection refused
        events = []
        link = BusLink("127.0.0.1", port, events.append, silence_s=0.5, retry_s=0.1)
        for _ in range(5):
            self.assertIsNone(link.recv(0.05))
        self.assertTrue(events and events[0].startswith("connection error"), events)
        srv = socket.create_server(("127.0.0.1", port))
        t0 = time.monotonic()
        while link.sock is None and time.monotonic() - t0 < 2:
            link.recv(0.05)
        self.assertIsNotNone(link.sock)
        link.close()
        srv.close()

    def test_quiet_reconnects_are_logged_sparingly(self):
        srv = socket.create_server(("127.0.0.1", 0))  # accepts, never sends (mains off)
        events = []
        link = BusLink("127.0.0.1", srv.getsockname()[1], events.append, silence_s=0.05, retry_s=0.01)
        t0 = time.monotonic()
        while link.quiet < 25 and time.monotonic() - t0 < 10:
            link.recv(0.02)
        link.close()
        srv.close()
        self.assertGreaterEqual(link.quiet, 25)
        self.assertLess(len(events), 12, events)  # first ones, then every 10th


class KeepAliveReconnectTest(unittest.TestCase):
    def test_keepalive_answers_07_again_after_a_dead_connection(self):
        """The keep-alive process itself: dead first connection -> reconnect -> answers the 07 wait."""
        conv = FakeConverter(dead_after=0.3, every=1.03)  # the master's start-up wait: poll 07 every 1.03 s
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.Popen([sys.executable, "novus_keepalive.py", "127.0.0.1", str(conv.port), "--send",
                                     "--silence", "2", "--out", os.path.join(tmp, "ka")],
                                    cwd=os.path.dirname(os.path.abspath(__file__)),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            t0 = time.monotonic()
            while REPLY07 not in b"".join(conv.received) and time.monotonic() - t0 < 12:
                time.sleep(0.1)
            proc.send_signal(signal.SIGTERM)
            out = proc.communicate(timeout=5)[0]
        conv.close()
        self.assertGreaterEqual(conv.accepted, 2, out)
        self.assertIn(REPLY07, b"".join(conv.received), out)
        self.assertIn("reconnecting (converter restarted, or mains off)", out)


if __name__ == "__main__":
    unittest.main()
