"""Nothing is sent on the XOR bus without write access, nor by a read-only build.

Runs the coordinator's real read loop on a fake port that records every byte written: first
a synthetic bus session that makes a joined 07 answer, then every recording (the extracts
in tests/fixtures/xor and, if present, the private ones).
"""

import asyncio
from contextlib import ExitStack
import inspect
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.exceptions import HomeAssistantError

from custom_components.novus300bus.button import async_setup_entry as setup_buttons
from custom_components.novus300bus.capture import PassiveRecording
from custom_components.novus300bus.config_flow import NovusOptionsFlow
from custom_components.novus300bus.coordinator import NovusCoordinator
from custom_components.novus300bus.xor_protocol import NovusXorParser
from custom_components.novus300bus.xor_responder import POLL_REPLY, XorResponder, build

from tests.test_controls import coordinator
from tests.test_recordings import chunks, expected_panel, recordings

MODULE = "custom_components.novus300bus"
POLL07 = build(0x07, 0x01)
# What a joined 07 reacts to: polls 1 s apart (outside the power-on scan), the 16 pages of
# the master's dump (page 00 = record a0 with EWT-Klappe ticked) and a grant.
SESSION = [
    *[POLL07] * 10,
    build(0x07, 0x04, bytes.fromhex("00 02 32 00 dc 00 05") + bytes(10)),
    *[build(0x07, 0x04, bytes((page,)) + bytes(16)) for page in range(0x10, 0x100, 0x10)],
    build(0x07, 0x03, b"\x60\x10"),
    *[POLL07] * 5,
]


class RecordingPort:
    """Feeds the given chunks 1 s apart on a fake clock, then stops the reader."""

    port = "socket://192.0.2.1:4196"
    in_waiting = 1

    def __init__(self, items, stop):
        self.items, self.stop = iter(items), stop
        self.now, self.sent, self.reads = 1000.0, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, _size):
        self.now += 1.0
        data = next(self.items, None)
        if data is None:
            self.stop.set()
            return b""
        self.reads += 1
        return data

    def write(self, data):
        self.sent.append(bytes(data))
        return len(data)


def make(config, available=True):
    """A coordinator wired as __init__ does it, for the given config."""
    co = coordinator()
    co._config = {
        "hardware_profile": "xor", "serial_port": RecordingPort.port, "parity": "none", **config,
    }
    co.hass = Mock()
    co.raw_log = []
    co.passive_recording = PassiveRecording()
    with patch(f"{MODULE}.coordinator.XOR_WRITE_AVAILABLE", available):
        co._responder = XorResponder() if co.xor_write_enabled else None
    co._parser = NovusXorParser(panel=co.xor_panel, on_frame=co._on_xor_frame)
    return co


def run(config, items, available=True):
    """Run the real read loop over the chunks; return (coordinator, port)."""
    co = make(config, available)
    port = RecordingPort(items, co._stop_event)
    with ExitStack() as stack:
        stack.enter_context(patch(f"{MODULE}.coordinator.XOR_WRITE_AVAILABLE", available))
        stack.enter_context(patch(f"{MODULE}.coordinator.monotonic", lambda: port.now))
        stack.enter_context(
            patch(f"{MODULE}.coordinator.serial.serial_for_url", return_value=port)
        )
        co._read_serial()
    return co, port


# (name, saved config, write available in this build): none of them may send.
SILENT = (
    ("TFT, write access off", {"xor_panel": "tft"}, True),
    ("LED, option saved", {"xor_panel": "led", "xor_write": True}, True),
    ("panel unknown, option saved", {"xor_write": True}, True),
    ("read-only build, TFT, option saved", {"xor_panel": "tft", "xor_write": True}, False),
)


class ReadLoopTest(unittest.TestCase):
    def test_control_with_write_access_the_session_is_answered(self):
        # Proves that the session and the fake port would show a reply.
        co, port = run({"xor_panel": "tft", "xor_write": True}, SESSION)
        self.assertTrue(co._responder.joined)
        self.assertIn(POLL_REPLY, port.sent)

    def test_session_is_never_answered(self):
        for name, config, available in SILENT:
            with self.subTest(name):
                co, port = run(config, SESSION, available)
                self.assertEqual(port.sent, [])
                self.assertEqual(port.reads, len(SESSION))
                self.assertEqual(co._parser.diagnostics()["valid_frames"], len(SESSION))

    def test_read_only_build_does_not_send_even_with_a_responder(self):
        co = make({"xor_panel": "tft", "xor_write": True})
        co._serial = port = RecordingPort([], co._stop_event)
        with patch(f"{MODULE}.coordinator.XOR_WRITE_AVAILABLE", False):
            co._write_reply(POLL_REPLY)
        self.assertEqual(port.sent, [])
        with patch(f"{MODULE}.coordinator.XOR_WRITE_AVAILABLE", True):
            co._write_reply(POLL_REPLY)
        self.assertEqual(port.sent, [POLL_REPLY])

    def test_recordings_are_never_answered(self):
        for path in recordings():
            items = [*chunks(path), *SESSION]
            panel = expected_panel(path)
            cases = [("write access off", {"xor_panel": panel}, True)]
            if panel == "led":
                cases.append(("LED, option saved", {"xor_panel": panel, "xor_write": True}, True))
            else:
                cases.append(("read-only build", {"xor_panel": panel, "xor_write": True}, False))
            for name, config, available in cases:
                with self.subTest(recording=path.name, case=name):
                    co, port = run(config, items, available)
                    self.assertEqual(port.sent, [])
                    self.assertEqual(port.reads, len(items))
                    self.assertGreater(co._parser.diagnostics()["valid_frames"], len(SESSION) - 2)


class WriteCallsTest(unittest.IsolatedAsyncioTestCase):
    # Every coordinator method that writes, with arguments it accepts on a writable unit.
    CALLS = {
        "async_write_xor": (0x00, 9, b"\x02"),
        "async_untick_ewt": (),
        "async_set_ventilation_mode": ("level_2",),
        "async_set_power": (False,),
        "async_set_temporary_setting": ("fan_level_1_percentage", 30),
        "async_restore_settings": (),
        "async_write_settings": ({"fan_level_1_percentage": 30},),
        "async_write_parameters": ({0x21: 0},),
        "async_set_summer_ventilation": (True,),
        "async_set_filter_interval": (90,),
        "async_reset_filter": (),
        "async_request_dump": (),
        "async_sync_clock": (),
    }

    def test_the_list_is_complete(self):
        public = {
            name for name, item in vars(NovusCoordinator).items()
            if name.startswith("async_") and inspect.iscoroutinefunction(item)
        }
        self.assertEqual(public - {"async_start", "async_stop"}, set(self.CALLS))

    async def test_every_write_is_refused_and_sends_nothing(self):
        for case, config, available in SILENT:
            for name, args in self.CALLS.items():
                with self.subTest(case, call=name):
                    co = make(config, available)
                    del co._async_send  # the real one, not the helper's mock
                    co.hass.async_add_executor_job = AsyncMock(side_effect=lambda f, *a: f(*a))
                    co._serial = port = RecordingPort([], co._stop_event)
                    with patch(f"{MODULE}.coordinator.XOR_WRITE_AVAILABLE", available):
                        with self.assertRaises(HomeAssistantError):
                            await asyncio.wait_for(getattr(co, name)(*args), 5)
                    self.assertEqual(port.sent, [])


class ReadOnlyBuildTest(unittest.IsolatedAsyncioTestCase):
    CONFIG = {"xor_panel": "tft", "xor_write": True}

    def setUp(self):
        for module in ("coordinator", "config_flow"):
            patcher = patch(f"{MODULE}.{module}.XOR_WRITE_AVAILABLE", False)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.co = make(self.CONFIG, available=False)

    def flow(self):
        flow = NovusOptionsFlow(SimpleNamespace(
            data={}, options={"hardware_profile": "xor", **self.CONFIG}, runtime_data=self.co,
        ))
        flow.async_show_menu = lambda **kwargs: kwargs
        flow.async_abort = lambda **kwargs: kwargs
        return flow

    async def test_dialog_is_hidden_and_refused(self):
        self.assertEqual(list((await self.flow().async_step_init())["menu_options"]), ["general"])
        for user_input in (None, {"xor_write": True, "xor_write_force": True}):
            result = await self.flow().async_step_xor_write(user_input)
            self.assertEqual(result, {"reason": "read_only"})

    async def test_only_the_recording_button_is_created(self):
        added = []
        entry = SimpleNamespace(data={}, options={}, runtime_data=self.co)
        await setup_buttons(Mock(), entry, added.extend)
        self.assertEqual([type(b).__name__ for b in added], ["NovusPassiveRecordingButton"])

    async def test_message_and_diagnostics_name_the_read_only_build(self):
        with self.assertRaisesRegex(HomeAssistantError, "This build is read-only"):
            await self.co.async_set_ventilation_mode("level_2")
        info = self.co.protocol_diagnostics()
        self.assertFalse(info["write_available"])
        self.assertFalse(info["write_enabled"])

    async def test_no_daily_clock_sync(self):
        self.co._async_restore_counters = AsyncMock()
        with patch(f"{MODULE}.coordinator.threading.Thread"), patch(
            f"{MODULE}.coordinator.async_track_time_change"
        ) as track:
            await self.co.async_start()
        track.assert_not_called()


if __name__ == "__main__":
    unittest.main()
