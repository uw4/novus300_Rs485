"""Review of PR #12: cancelled and failed writes, REAL_COM at runtime, the clock sync opt-in."""

import asyncio
from contextlib import ExitStack
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import serial
from homeassistant.exceptions import HomeAssistantError

from custom_components.novus300bus.xor_responder import POLL_REPLY, build

from tests.test_xor_read_only import MODULE, SESSION, RecordingPort, make
from tests.test_xor_write import POLL07, Bus
from tests.test_xor_write import setUpModule  # noqa: F401 - write access, also in a read-only build

GRANT = build(0x07, 0x03, b"\x60\x10")
REQUEST = build(0x01, 0x02, b"\xb7\x01\x00")
MODE_2 = build(0x01, 0x04, b"\x08\x02")
PANEL_COPY = build(0x02, 0x04, b"\x00" + bytes(8) + b"\x02" + bytes(7))  # shows mode 2


class WriteCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bus = Bus()
        self.addCleanup(self.bus.stop)
        self.bus.join()
        self.responder = self.bus.co._responder

    async def start(self):
        # Bounded: on the fake clock a write that nothing ends would wait forever.
        task = asyncio.create_task(asyncio.wait_for(self.bus.co.async_write_xor(0x00, 9, b"\x02"), 5))
        await asyncio.sleep(0.01)
        return task

    async def cancel(self, task):
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def write_successfully(self):
        task = await self.start()
        self.assertEqual(self.bus.send(POLL07), [REQUEST])
        self.assertEqual(self.bus.send(GRANT, 0.005), [MODE_2])
        self.bus.send(PANEL_COPY, 0.05)
        await task


class CancelTest(WriteCase):
    async def test_cancelled_before_the_request(self):
        await self.cancel(await self.start())
        self.assertEqual(self.bus.send(POLL07), [POLL_REPLY])
        self.assertEqual(self.bus.send(GRANT, 0.005), [])
        await self.write_successfully()  # the next write is not blocked

    async def test_cancelled_between_request_and_grant(self):
        task = await self.start()
        self.assertEqual(self.bus.send(POLL07), [REQUEST])
        await self.cancel(task)
        self.assertEqual(self.bus.send(GRANT, 0.005), [])
        self.assertEqual(self.bus.send(POLL07), [POLL_REPLY])
        self.assertEqual(self.responder.job.reason, "cancelled")
        await self.write_successfully()

    async def test_timeout_of_the_caller_cancels_too(self):
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.bus.co.async_write_xor(0x00, 9, b"\x02"), 0.02)
        self.assertEqual(self.bus.send(POLL07), [POLL_REPLY])

    async def test_cancelled_while_waiting_for_another_write(self):
        first, second = await self.start(), await self.start()
        await self.cancel(second)
        self.assertEqual(self.bus.send(POLL07), [REQUEST])  # the first goes on
        self.bus.send(GRANT, 0.005)
        self.bus.send(PANEL_COPY, 0.05)
        await first
        self.assertEqual(self.bus.send(POLL07), [POLL_REPLY])

    async def test_too_late_while_the_reader_sends(self):
        """Cancelled while the reader is inside write(): sent once, and recorded as sent."""
        task = await self.start()
        self.bus.send(POLL07)
        entered, go_on, real = threading.Event(), threading.Event(), self.bus.port.write

        def write(frame):
            entered.set()
            go_on.wait(5)
            return real(frame)

        self.bus.port.write = write
        reader = threading.Thread(target=self.bus.send, args=(GRANT, 0.005))
        reader.start()
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        await self.cancel(task)
        go_on.set()
        await asyncio.to_thread(reader.join, 5)
        self.assertEqual(self.bus.port.writes.count(MODE_2), 1)
        self.assertEqual(self.responder.job.state, "sent")
        self.bus.port.write = real
        await self.write_successfully()

    async def test_race_with_the_reader_thread(self):
        """Cancel and grant at the same moment: withdrawn and unsent, or sent and recorded."""
        outcomes = {"sent": 0, "failed": 0}
        for i in range(300):
            task = await self.start()
            self.assertEqual(self.bus.send(POLL07), [REQUEST])
            before = self.bus.port.writes.count(MODE_2)
            barrier = threading.Barrier(2)

            def grant(lead=i % 3 == 0):
                barrier.wait()
                if lead:  # give the cancellation a head start in a third of the rounds
                    threading.Event().wait(0.0005)
                self.bus.send(GRANT, 0.005)

            reader = threading.Thread(target=grant)
            reader.start()
            barrier.wait()
            if i % 3 == 1:
                threading.Event().wait(0.0005)  # and the reader in another third
            await self.cancel(task)
            reader.join()
            job = self.responder.job
            sent = self.bus.port.writes.count(MODE_2) - before
            self.assertEqual(sent, 1 if job.state == "sent" else 0, job)
            self.assertIn(job.state, outcomes)
            outcomes[job.state] += 1
        self.assertGreater(min(outcomes.values()), 0, outcomes)  # both orders happened


class SendFailureTest(WriteCase):
    FAILURES = {
        "nothing sent": lambda frame: 0,
        "no count": lambda frame: None,
        "partly sent": lambda frame: len(frame) - 1,
        "write timeout": serial.SerialTimeoutException("Write timeout"),
        "connection lost": OSError("Broken pipe"),
    }

    def failing(self, how):
        def write(frame):
            if isinstance(how, Exception):
                raise how
            return how(frame)
        return write

    async def test_data_not_sent_is_an_error_even_if_the_panel_matches(self):
        for name, how in self.FAILURES.items():
            with self.subTest(name):
                task = await self.start()
                self.assertEqual(self.bus.send(POLL07), [REQUEST])
                with patch.object(self.bus.port, "write", self.failing(how)):
                    self.bus.send(GRANT, 0.005)
                self.bus.send(PANEL_COPY, 0.05)
                with self.assertRaisesRegex(HomeAssistantError, "data could not be sent"):
                    await task
                self.assertEqual(self.responder.job.state, "failed")
                self.assertEqual(self.responder.stats["writes"], 0)
        self.assertEqual(self.bus.port.writes.count(MODE_2), 0)
        await self.write_successfully()

    async def test_connection_gone_at_the_grant(self):
        task = await self.start()
        self.bus.send(POLL07)
        self.bus.co._serial = None
        self.bus.send(GRANT, 0.005)
        with self.assertRaisesRegex(HomeAssistantError, "not connected"):
            await task

    async def test_unsent_request_is_repeated_and_never_answers_a_grant(self):
        task = await self.start()
        with patch.object(self.bus.port, "write", self.failing(lambda frame: 3)):
            self.bus.send(POLL07)
        self.assertEqual(self.bus.send(GRANT, 0.005), [])  # not granted to us
        self.assertEqual(self.bus.send(POLL07), [REQUEST])
        self.assertEqual(self.bus.send(GRANT, 0.005), [MODE_2])
        self.bus.send(PANEL_COPY, 0.05)
        await task

    async def test_request_that_never_goes_out_names_the_cause(self):
        task = await self.start()
        with patch.object(self.bus.port, "write", self.failing(OSError("Broken pipe"))):
            for _ in range(9):
                self.bus.send(POLL07, 1.0)
        with self.assertRaisesRegex(HomeAssistantError, "request could not be sent: Broken pipe"):
            await task

    async def test_a_blocked_connection_does_not_block_the_caller(self):
        task = await self.start()
        self.bus.send(POLL07)
        with self.bus.co._responder_lock:  # the reader is stuck inside write()
            self.responder.feed(GRANT, self.bus.clock.t)
        self.bus.clock.t += 2.1
        with self.assertRaisesRegex(HomeAssistantError, "may still go out"):
            await task

    async def test_unsent_reply_is_not_taken_for_an_echo(self):
        with patch.object(self.bus.port, "write", self.failing(lambda frame: 0)):
            self.responder.last_sent = None
            self.bus.send(POLL07)
        self.assertIsNone(self.responder.last_sent)


REALCOM = b"\xfa\x07\x13\x02\xfa\x02" + bytes.fromhex("020000000001") + b"\xfa\xff"


def realcom(items):
    """The same frames as a REAL_COM converter delivers them."""
    return [REALCOM, *(b"\xfa\x01\x01" + i.replace(b"\xfa", b"\xfa\x00") for i in items)]


class Connection(RecordingPort):
    """One of several connections on a shared clock; ends with an error, the last one stops."""

    def __init__(self, items, clock, stop=None):
        super().__init__(items, stop)
        self.clock = clock

    def read(self, _size):
        self.clock.t += 1.0
        data = next(self.items, None)
        if data is not None:
            return data
        if self.stop is None:
            raise OSError("connection reset")
        self.stop.set()
        return b""


class RealComTest(unittest.IsolatedAsyncioTestCase):
    def connections(self, *streams):
        """Run the real read loop with write access on over these connections, one after another."""
        co = make({"xor_panel": "tft", "xor_write": True})
        clock = SimpleNamespace(t=1000.0)
        ports = [
            Connection(items, clock, co._stop_event if i == len(streams) - 1 else None)
            for i, items in enumerate(streams)
        ]
        with ExitStack() as stack:
            stack.enter_context(patch(f"{MODULE}.coordinator.monotonic", lambda: clock.t))
            stack.enter_context(
                patch(f"{MODULE}.coordinator.serial.serial_for_url", side_effect=ports)
            )
            stack.enter_context(patch.object(co._stop_event, "wait"))  # 5 s between connections
            co._read_serial()
        return co, ports

    def test_enabled_write_access_sends_nothing_on_realcom(self):
        with self.assertLogs("custom_components.novus300bus", "ERROR") as log:
            co, (port,) = self.connections(realcom(SESSION))
        self.assertGreater(co._parser.diagnostics()["valid_frames"], len(SESSION) - 2)
        self.assertEqual(port.sent, [])
        self.assertFalse(co._responder.joined)
        self.assertEqual(len([m for m in log.output if "REAL_COM" in m]), 1)  # once, not per frame

    def test_checked_anew_on_every_connection(self):
        co, (first, second, third) = self.connections(SESSION, realcom(SESSION), SESSION)
        self.assertIn(POLL_REPLY, first.sent)
        self.assertEqual(second.sent, [])
        self.assertIn(POLL_REPLY, third.sent)

    def test_nothing_is_sent_before_the_transport_is_known(self):
        co = make({"xor_panel": "tft", "xor_write": True})
        co._serial = port = RecordingPort([], co._stop_event)
        for realcom_state, sent in ((None, []), (True, []), (False, [POLL_REPLY])):
            co._transport = SimpleNamespace(realcom=realcom_state)
            self.assertEqual(co._write_reply(POLL_REPLY) == "", bool(sent))
            self.assertEqual(port.sent, sent)

    async def test_pending_write_fails_and_status_says_why(self):
        bus = Bus()
        self.addCleanup(bus.stop)
        bus.join()
        task = asyncio.create_task(asyncio.wait_for(bus.co.async_write_xor(0x00, 9, b"\x02"), 5))
        await asyncio.sleep(0.01)
        self.assertEqual(bus.send(POLL07), [REQUEST])
        bus.co._transport = SimpleNamespace(realcom=True)
        self.assertEqual(bus.send(GRANT, 0.005), [])
        with self.assertRaisesRegex(HomeAssistantError, "REAL_COM"):
            await task
        self.assertIn("REAL_COM", bus.co.xor_write_status(False))
        self.assertTrue(bus.co.protocol_diagnostics()["write_blocked_realcom"])
        with self.assertRaisesRegex(HomeAssistantError, "REAL_COM"):
            await bus.co.async_untick_ewt()


class ClockSyncOptInTest(unittest.IsolatedAsyncioTestCase):
    async def scheduled(self, **config):
        co = make(config)
        co._async_restore_counters = AsyncMock()
        with patch(f"{MODULE}.coordinator.threading.Thread"), patch(
            f"{MODULE}.coordinator.async_track_time_change"
        ) as track:
            await co.async_start()
        return track.called

    async def test_xor_needs_its_own_opt_in(self):
        tft = {"xor_panel": "tft", "xor_write": True}
        for config, expected in (
            (tft, False),
            ({**tft, "daily_time_sync": True}, False),  # saved for CRC16
            ({**tft, "xor_daily_time_sync": False}, False),
            ({**tft, "xor_daily_time_sync": True}, True),
            ({**tft, "xor_daily_time_sync": True, "daily_time_sync": False}, True),
            ({"xor_panel": "tft", "xor_daily_time_sync": True}, False),  # write access off
            ({"xor_panel": "led", "xor_write": True, "xor_daily_time_sync": True}, False),
        ):
            with self.subTest(config):
                self.assertEqual(await self.scheduled(**config), expected)

    async def test_crc16_is_unchanged(self):
        for config, expected in (
            ({}, True), ({"daily_time_sync": False}, False),
            ({"daily_time_sync": False, "xor_daily_time_sync": True}, False),
        ):
            with self.subTest(config):
                self.assertEqual(
                    await self.scheduled(hardware_profile="crc16", **config), expected
                )


class DialogTextTest(unittest.TestCase):
    def test_risks_come_first(self):
        folder = Path(__file__).resolve().parents[1] / "custom_components/novus300bus"
        for name, enable in (("strings.json", "1. Enable"), ("translations/en.json", "1. Enable"),
                             ("translations/de.json", "1. Hier einschalten")):
            with self.subTest(name):
                step = json.loads((folder / name).read_text("utf-8"))["options"]["step"]
                self.assertEqual(list(step["xor_write"]["data"]), ["xor_write"])
                text = step["xor_write"]["description"]
                self.assertIn("097", text[:text.index(enable)])
                self.assertIn("REAL_COM", text[:text.index(enable)])
                self.assertIn("{status}", text)
                self.assertIn("xor_daily_time_sync", step["general"]["data"])


if __name__ == "__main__":
    unittest.main()
