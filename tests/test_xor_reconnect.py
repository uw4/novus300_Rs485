"""The read loop on a connection that goes dead without notice (converter restart)."""

from contextlib import ExitStack
import socket
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from custom_components.novus300bus.const import XOR_SILENCE_RECONNECT
from custom_components.novus300bus.xor_responder import POLL_REPLY, build

from tests.test_recordings import recordings, timed_chunks
from tests.test_xor_read_only import MODULE, make
from tests.test_xor_write_safety import REALCOM
from tests.test_xor_write import setUpModule  # noqa: F401 - write access, also in a read-only build

POLL07 = build(0x07, 0x01)
WRITING = {"xor_panel": "tft", "xor_write": True}


class FakeConverter:
    """Sends polls to 07; the first connection goes dead but stays open."""

    def __init__(self, dead_after=0.8, every=0.1):
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"socket://127.0.0.1:{self.server.getsockname()[1]}"
        self.dead_after, self.every = dead_after, every
        self.connections, self.received = [], {}
        self.stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.connections.append(conn)
            number = len(self.connections)
            threading.Thread(target=self._client, args=(conn, number), daemon=True).start()

    def _client(self, conn, number):
        conn.settimeout(self.every)
        self.received[number] = b""
        started = time.monotonic()
        while not self.stop.is_set():
            try:
                if number > 1 or time.monotonic() - started < self.dead_after:
                    conn.sendall(POLL07)
                self.received[number] += conn.recv(100)
            except TimeoutError:
                continue
            except OSError:
                return

    def close(self):
        self.stop.set()
        self.server.close()
        for conn in self.connections:
            conn.close()


class DeadConnectionTest(unittest.TestCase):
    def test_reconnects_and_answers_07_again(self):
        converter = FakeConverter()
        self.addCleanup(converter.close)
        co = make({**WRITING, "serial_port": converter.url})
        reader = threading.Thread(target=co._read_serial, daemon=True)
        with patch(f"{MODULE}.coordinator.XOR_SILENCE_RECONNECT", 1.0):
            reader.start()
            end = time.monotonic() + 15
            while POLL_REPLY not in converter.received.get(2, b"") and time.monotonic() < end:
                time.sleep(0.05)
            co._stop_event.set()
            reader.join(5)
        self.assertFalse(reader.is_alive())
        self.assertIn(POLL_REPLY, converter.received.get(1, b""))
        self.assertIn(POLL_REPLY, converter.received.get(2, b""))
        self.assertEqual(co.protocol_diagnostics()["silence_reconnects"], 1)


class Port:
    """Delivers (pause, data) items on a shared fake clock; then silence, 1 s per read."""

    port = "socket://192.0.2.1:4196"
    in_waiting = 1

    def __init__(self, clock, stop, items=(), stop_at=None):
        self.clock, self.stop, self.items, self.stop_at = clock, stop, list(items), stop_at
        self.dtr = self.rts = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, _size):
        if self.items and self.items[0][0] <= 1:
            pause, data = self.items.pop(0)
            self.clock.t += pause
            return data
        if self.items:
            self.items[0] = (self.items[0][0] - 1, self.items[0][1])
        self.clock.t += 1
        if self.clock.t >= self.stop_at:
            self.stop.set()
        return b""

    def write(self, frame):
        return len(frame)


class SilenceTest(unittest.TestCase):
    def run_loop(self, config, make_items, seconds, serial_name="serial_for_url"):
        """Run the read loop; make_items(n) gives the n-th connection's items or an exception."""
        co = make({**config})
        clock, opened, waits = SimpleNamespace(t=0.0), [], []

        def open_port(*_args, **_kwargs):
            opened.append(clock.t)
            items = make_items(len(opened))
            if isinstance(items, Exception):
                raise items
            return Port(clock, co._stop_event, items, seconds)

        def wait(delay):
            waits.append(delay)
            clock.t += delay
            if clock.t >= seconds:
                co._stop_event.set()

        with ExitStack() as stack:
            stack.enter_context(patch(f"{MODULE}.coordinator.monotonic", lambda: clock.t))
            stack.enter_context(
                patch(f"{MODULE}.coordinator.serial.{serial_name}", side_effect=open_port)
            )
            stack.enter_context(patch.object(co._stop_event, "wait", wait))
            co._read_serial()
        return co, opened, waits

    def test_the_pause_after_switching_on_does_not_reconnect(self):
        items = [(0.1, POLL07), (5.04, POLL07), (0.1, POLL07)]
        _, opened, _ = self.run_loop(WRITING, lambda n: list(items), 8)
        self.assertEqual(len(opened), 1)

    def test_mains_off_retries_quietly_and_recovers(self):
        with self.assertLogs("custom_components.novus300bus", "INFO") as log:
            co, opened, waits = self.run_loop(
                WRITING, lambda n: [(0.1, POLL07)] if n in (1, 30) else [], 300)
        warnings = [r.getMessage() for r in log.records if r.levelname == "WARNING"]
        self.assertGreater(len(opened), 30)
        self.assertLess(opened[1] - opened[0], 9)
        self.assertEqual(waits[0], 2)  # none before the second connection
        # 29 silent connections: 1st, 10th, 20th; then data, and the next series starts at 1.
        self.assertEqual([w.split("(")[-1] for w in warnings[:4]], [
            f"{n} in a row without bus data)" for n in (1, 10, 20, 1)])
        self.assertTrue(any("data again after 29 attempts" in line for line in log.output))

    def test_realcom_registration_is_no_bus_data(self):
        with self.assertLogs("custom_components.novus300bus", "WARNING") as log:
            _, opened, _ = self.run_loop(WRITING, lambda n: [(0.1, REALCOM)], 80)
        self.assertGreater(len(opened), 5)
        self.assertEqual(len(log.output), 1)

    def test_unreachable_converter_is_logged_sparingly_too(self):
        with self.assertLogs("custom_components.novus300bus", "WARNING") as log:
            _, opened, _ = self.run_loop(WRITING, lambda n: OSError("no route to host"), 100)
        self.assertEqual(len(opened), 20)
        self.assertEqual(len(log.output), 3)  # 1st, 10th, 20th

    def test_crc16_and_usb_never_reconnect_for_silence(self):
        for config, name in (
            ({"hardware_profile": "crc16"}, "serial_for_url"),
            ({**WRITING, "serial_port": "/dev/ttyUSB0", "baudrate": 9600}, "Serial"),
        ):
            with self.subTest(config):
                _, opened, _ = self.run_loop(config, lambda n: [(0.1, POLL07)], 100, name)
                self.assertEqual(len(opened), 1)


class RecordedPauseTest(unittest.TestCase):
    def test_the_limit_is_above_the_recorded_pause(self):
        """The unit's own pause from standby to its scan is 5.0 s: never mistaken for a dead link."""
        path = next(p for p in recordings() if p.name == "tft_modes_and_restart.txt")
        times = [t for t, data in timed_chunks(path) if data]
        longest = max(b - a for a, b in zip(times, times[1:]))
        self.assertGreater(longest, 5.0)
        self.assertGreater(XOR_SILENCE_RECONNECT, longest + 0.5)

    def test_the_keep_alive_uses_the_same_limit(self):
        import tests.test_xor_responder  # noqa: F401 - adds novus_v1_tool to the path
        from novus_bus import RECONNECT_SILENCE_S

        self.assertEqual(RECONNECT_SILENCE_S, XOR_SILENCE_RECONNECT)


if __name__ == "__main__":
    unittest.main()
