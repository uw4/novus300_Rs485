#!/usr/bin/env python3
"""Tests for the accessory addresses 07 (EWT-Klappe) and 06 (Heizregister) in novus_bus.Session.

Nothing is sent. The replay tests need the local recordings in captures/ and are skipped without them.

    .venv/bin/python -m unittest test_accessory -v
"""
from __future__ import annotations

import os
import unittest

from novus_bus import (ACCESSORIES, CAPTURES, PAGE_ACK, RECORD_MASK, Frames, Session, build, own_page, read_recording,
                       request_flag, untick_record)


def session(addr: int, resume: bool = True) -> Session:
    return Session([addr], False, lambda _: None, ack_only=True, poll_reply=bytes((addr, 1, 0)), resume=resume)


class Bus:
    def __init__(self, s: Session) -> None:
        self.s, self.t = s, 0.0

    def __call__(self, frame: bytes, dt: float = 150.0) -> list[str]:
        self.t += dt
        return [r.hex(" ") for r, _ in self.s.feed(frame, self.t, self.t)]


def grant(addr: int, page: int) -> bytes:
    return build(addr, 0x03, bytes((page, 0x10)))


class AccessoryTest(unittest.TestCase):
    def test_numbering(self):
        for addr, acc in ACCESSORIES.items():
            self.assertEqual(own_page(addr, acc.record), 0x00)
        self.assertEqual([own_page(0x06, r) for r in (0x00, 0x20, 0x90, 0xE0)], [0x70, 0x90, 0x00, 0x50])
        self.assertEqual([own_page(0x07, r) for r in (0x00, 0x20, 0xA0, 0xE0)], [0x60, 0x80, 0x00, 0x40])
        self.assertEqual(request_flag(0x02, 0x90), 0xCA)  # as the panel does it
        self.assertEqual((request_flag(0x07, 0x60), request_flag(0x07, 0x00)), (0xB7, 0x87))
        self.assertEqual((request_flag(0x06, 0x70), request_flag(0x06, 0x00)), (0xBE, 0x86))

    def test_untick_keeps_other_settings(self):
        ticked = bytes.fromhex("02 0e 0a f4 01 32 00 05 00 28") + bytes(6)
        self.assertEqual(untick_record(0x06, ticked).hex(" "), "00 00 0a f4 01 32 00 05 00 28 00 00 00 00 00 00")
        self.assertEqual(untick_record(0x06, None), untick_record(0x06, ticked))
        self.assertEqual(untick_record(0x07, None).hex(" "), "00 32 00 dc 00 05 00 00 00 00 00 00 00 00 00 00")

    def test_leave_and_mode_write(self):
        expect = {  # addr: (leave request, leave data, mode request)
            0x06: ("01 03 02 86 01 00 79", "01 11 04 90 00 00 0a f4 01 32 00 05 00 28 00 00 00 00 00 00 9a",
                   "01 03 02 be 01 00 41"),
            0x07: ("01 03 02 87 01 00 78", "01 11 04 a0 00 32 00 dc 00 05 00 00 00 00 00 00 00 00 00 00 a1",
                   "01 03 02 b7 01 00 48"),
        }
        for addr, (leave, data, mode) in expect.items():
            with self.subTest(addr=f"{addr:02x}"):
                s = session(addr)
                bus, acc = Bus(s), ACCESSORIES[addr]
                page = own_page(addr, acc.record)
                s.request_write(addr, page, 0x01, acc.record, untick_record(addr, None), bus.t)
                self.assertEqual(bus(build(addr, 0x01)), [leave])
                self.assertEqual(bus(grant(addr, page)), [data])
                page = own_page(addr, 0x00)
                s.request_write(addr, page, 0x01, 0x08, b"\x02", bus.t)
                self.assertEqual(bus(build(addr, 0x01)), [mode])
                self.assertEqual(bus(grant(addr, page)), ["01 02 04 08 02 f3"])

    def test_power_on_mode_uses_own_numbering(self):
        for addr, flag in ((0x06, 0xBE), (0x07, 0xB7)):
            with self.subTest(addr=f"{addr:02x}"):
                s = session(addr)
                bus, poll = Bus(s), build(addr, 0x01)
                bus(poll)
                s.power_on_mode = 2
                for dt in (20000, 20, 20):  # silence, then the fast scan: never answered
                    self.assertEqual(bus(poll, dt), [])
                self.assertEqual(bus(poll, 1000), [build(0x01, 0x02, bytes((flag, 1, 0))).hex(" ")])
                self.assertEqual(bus(grant(addr, own_page(addr, 0x00))), ["01 02 04 08 00 f1"])

    def test_ewt_tick_at_power_on_only_as_07(self):
        for addr, answered in ((0x06, False), (0x07, True)):
            s = session(addr)
            bus, poll = Bus(s), build(addr, 0x01)
            bus(poll)
            s.power_on_tick = True
            self.assertEqual(bool(bus(poll, 20000)), answered)


class PanelProbeTest(unittest.TestCase):
    """The standby probe against a simulated master (poll + clock once a second) and panel."""
    CLOCK = bytes.fromhex("00 38 15 18 02 16 12 26 08 00")
    ON = "02 26 0f 12 02 10 0c 1a 00 00 00 00 00 00 00 00"

    def run_probe(self, set_clock=False, write_at=None, mode=8, seconds=9):
        """write_at: time (ms) from which the panel has a write pending (it returns the faked page)."""
        s = Session([], False, lambda _: None)
        s.feed(build(0, 0, self.CLOCK), 0, 0)
        s.start_probe(set_clock)
        sent, inbox, page, real = [], [], None, False
        for t in range(1, seconds * 1000):
            pending = write_at is not None and page is not None and t >= write_at
            reply = build(1, 2, b"\x82\x10" if pending else b"\x02\x10")
            if t % 1000 == 960:  # the real master polls; on a request it grants
                inbox += [(t, build(2, 1)), (t + 8, reply)]
                if pending:
                    inbox += [(t + 16, build(2, 3, b"\x00\x10")), (t + 41, build(1, 4, b"\x00" + page))]
                    write_at, real = None, True
            if t % 1000 == 0:
                inbox.append((t, build(0, 0, self.CLOCK[:8] + bytes((mode, 0)))))
            for item in [i for i in inbox if i[0] <= t]:
                inbox.remove(item)
                s.feed(item[1], t, t)
            frame = s.probe.due(t)
            if frame:
                sent.append((t, frame))
                if frame[2] == 4:
                    page = frame[4:-1]
                    inbox.append((t + 32, PAGE_ACK))
                elif frame[2] == 1:
                    inbox.append((t + 15, reply))
                elif frame[2] == 3:
                    inbox.append((t + 35, build(1, 4, b"\x00" + page)))
                    write_at = None
        return s.probe, sent, real

    def test_no_request(self):
        probe, sent, _ = self.run_probe()
        self.assertEqual((probe.active, probe.acked, probe.gaps), (False, True, probe.GAPS))
        self.assertEqual(probe.result, "no write request from the panel")
        self.assertEqual(sent[0][1].hex(" "), f"02 11 04 00 {self.ON} d4")
        self.assertEqual({f for _, f in sent[1:]}, {build(2, 1)})
        self.assertEqual(probe.replies, probe.polls)
        self.assertTrue(all(t % 1000 <= 800 for t, _ in sent))  # clear of the real poll at 960

    def test_request_is_read_with_a_fake_grant(self):
        for set_clock in (False, True):
            probe, sent, real = self.run_probe(set_clock, write_at=2300)
            self.assertEqual(sent[-1][1].hex(" "), "02 02 03 00 10 ed")
            self.assertIn("fetched with a fake grant; this is the 'on' record", probe.result)
            self.assertIn("panel wrote 00 01" if set_clock else "panel wrote 00 02", probe.result)
            self.assertFalse(real)

    def test_real_master_catches_the_request(self):
        probe, sent, real = self.run_probe(write_at=2900)
        self.assertTrue(real)
        self.assertIn("REAL write", probe.result)
        self.assertNotIn(0x03, {f[2] for _, f in sent})

    def test_stops_outside_standby(self):
        probe, sent, _ = self.run_probe(mode=1)
        self.assertEqual((probe.active, sent), (False, []))

    def test_late_clock_frame_does_not_shift_the_gap(self):
        s = Session([], False, lambda _: None)
        clock = build(0, 0, self.CLOCK)
        s.feed(clock, 0, 0)
        s.start_probe(False)
        s.feed(clock, 1000, 1000)
        s.feed(clock, 2400, 2400)  # 400 ms network delay
        self.assertIsNone(s.probe.due(2850))

    def test_refused_while_running_and_ended_by_silence(self):
        s = Session([], False, lambda _: None)
        self.assertRaises(ValueError, s.start_probe, False)
        s.feed(build(0, 0, self.CLOCK[:8] + b"\x01\x01"), 0, 0)
        self.assertRaises(ValueError, s.start_probe, False)
        s.feed(build(0, 0, self.CLOCK), 1000, 1000)
        s.start_probe(False)
        self.assertRaises(ValueError, s.start_probe, False)
        s.tick(5000, False)
        self.assertFalse(s.probe.active)


class RecordingTest(unittest.TestCase):
    def replay(self, name: str, addr: int) -> tuple[Session, list[tuple[bytes, bytes]]]:
        path = os.path.join(CAPTURES, name)
        if not os.path.exists(path):
            self.skipTest(f"{name} not available")
        s = session(addr, resume=False)
        frames, out = Frames(), []
        for t, chunk in read_recording(path):
            for frame in frames.feed(chunk):
                out += [(frame, r) for r, _ in s.feed(frame, t, t)]
        return s, out

    def check(self, name: str, addr: int, polls: int, pages: int) -> Session:
        s, out = self.replay(name, addr)
        reply = build(0x01, 0x02, bytes((addr, 1, 0)))
        self.assertEqual({(f[2], r) for f, r in out}, {(0x01, reply), (0x04, PAGE_ACK)})
        self.assertEqual((sum(f[2] == 0x01 for f, _ in out), sum(f[2] == 0x04 for f, _ in out)), (polls, pages))
        self.assertEqual(s.tracker.offset[addr], own_page(addr, 0x00))
        self.assertEqual(s.tracker.pages[addr][own_page(addr, RECORD_MASK)][2] & 0x36, 0x36)
        self.assertEqual(s.fault, 0)
        return s

    def test_heizregister_06(self):
        self.check("ack06.log", 0x06, 351, 768)  # every poll answered, three 16 x 16 page dumps acked

    def test_heizregister_06_with_writes(self):
        s = self.check("gui_20261219-153706.log", 0x06, 900, 256)  # GUI: mode 2, then untick, both from 06
        self.assertEqual(s.state, (2, 1))

    def test_panel_acked_the_faked_page_in_standby(self):
        path = os.path.join(CAPTURES, "gui_20261216-181427.log")
        if not os.path.exists(path):
            self.skipTest("recording not available")
        frames, acks, page_t = Frames(), [], -1e9
        for t, chunk in read_recording(path):
            for frame in frames.feed(chunk):
                page_t = t if frame[2] == 0x04 else page_t
                if frame == PAGE_ACK and t - page_t > 200:
                    acks.append(round(t / 1000, 2))
        self.assertEqual(acks, [34.07])

    def test_ewt_07(self):
        self.check("ack07_0100.log", 0x07, 496, 512)


if __name__ == "__main__":
    unittest.main()
