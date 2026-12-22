#!/usr/bin/env python3
"""Tests for the panel role (this tool answers as 02 in place of the original TFT panel).

Nothing is sent. The replay tests need the local recordings in captures/ and are skipped without them.

    .venv/bin/python -m unittest test_panel -v
"""
from __future__ import annotations

import os
import unittest

from novus_bus import CAPTURES, PAGE_ACK, Frames, Session, build, mode_record, read_recording

POLL = build(0x02, 0x01)
IDLE = build(0x01, 0x02, b"\x02\x10")  # 01 02 02 02 10 ed
REQUEST = build(0x01, 0x02, b"\x82\x10")  # write request for record 00
GRANT = build(0x02, 0x03, b"\x00\x10")
RUNNING = bytes.fromhex("00 38 15 18 02 16 12 26 02 01")  # clock: 18:15:38, mode 2, run 1
STANDBY = RUNNING[:8] + b"\x08\x00"


def page00(mode: int, run: int = 1, flag: int = 0x02) -> bytes:
    """Page 00 as the master sends it to the panel (forwarded record 00)."""
    return build(0x02, 0x04, bytes((0x00, flag, 0x26, 0x0F, 0x12, 0x02, 0x10, 0x0C, 0x1A, mode, run)) + bytes(6))


class Bus:
    def __init__(self, resume: bool = True, clock: bytes = RUNNING) -> None:
        self.events: list[str] = []
        self.s = Session([0x02], True, self.events.append, panel=True, resume=resume)
        self.t = 0.0
        self(build(0x00, 0x00, clock))

    def __call__(self, frame: bytes, dt: float = 50.0) -> list[bytes]:
        self.t += dt
        return [r for r, _ in self.s.feed(frame, self.t, self.t)]

    def poll(self, dt: float = 50.0) -> bytes | None:
        out = self(POLL, dt)
        self(build(0x04, 0x01), 10)  # the master goes on with the next device: the poll is over
        return out[0] if out else None

    def write(self) -> bytes:
        """Answer a pending request like the master: grant, return the data frame we send."""
        self.assertion = self.poll()
        assert self.assertion == REQUEST, self.assertion
        out = self(GRANT, 20)
        assert len(out) == 1
        return out[0]


class PanelRoleTest(unittest.TestCase):
    def test_listens_first_then_answers(self):
        bus = Bus(resume=False)
        self.assertEqual([bus.poll(), bus.poll()], [None, None])
        self.assertEqual(bus.s.panel_state, "active")
        self.assertEqual(bus.poll(), IDLE)
        self.assertEqual(bus(page00(2)), [PAGE_ACK])
        self.assertIn("PANEL 02: two polls to 02 went unanswered - we are the panel now", bus.events)

    def test_falls_silent_when_another_panel_answers(self):
        bus = Bus(resume=False)
        self.assertIsNone(bus.poll())
        bus(IDLE, 3)  # the original panel is still connected
        self.assertEqual(bus.s.panel_state, "silent")
        for _ in range(5):
            self.assertIsNone(bus.poll())
        self.assertEqual(bus(page00(2)), [])
        bus.s.panel_take_over()
        self.assertEqual([bus.poll(), bus.poll(), bus.poll()], [None, None, IDLE])

    def test_foreign_answer_while_active_stops_a_write(self):
        bus = Bus()
        bus.s.request_write(0x02, 0x00, 0x01, 0x00, mode_record(RUNNING, 3), bus.t)
        bus(POLL)
        bus(REQUEST, 3)  # someone else answered too
        self.assertEqual(bus.s.panel_state, "silent")
        self.assertEqual(bus.s.write_job["state"], "failed")
        self.assertEqual(bus(GRANT), [])

    def test_resume_answers_at_once(self):
        self.assertEqual(Bus(resume=True).poll(), IDLE)

    def test_mode_standby_and_on_as_the_panel_writes_them(self):
        bus = Bus()
        bus.s.request_write(0x02, 0x00, 0x01, 0x00, mode_record(RUNNING, 8), bus.t)
        # the original panel's standby, e.g. join03_send 19.31 s: 02 <time> 08 01
        expect = build(0x01, 0x04, bytes.fromhex("00 02 26 0f 12 02 10 0c 1a 08 01") + bytes(6))
        self.assertEqual(bus.write(), expect)
        bus(build(0x00, 0x00, STANDBY))
        bus.s.request_write(0x02, 0x00, 0x01, 0x00, mode_record(STANDBY, 0), bus.t)
        # the panel's own "on" from standby, e.g. join03_send 62.64 s: 02 <time> 00 00
        self.assertEqual(bus.write()[4:-1][8:10], b"\x00\x00")
        self.assertIsNone(bus.s.echo)

    def test_echoes_a_mode_set_by_another_device(self):
        bus = Bus()
        bus(page00(2))
        bus(page00(1))  # e.g. HA at 07 set stage 1 (gui_20261217-124031, 161.43 s)
        self.assertEqual(bus.poll(), IDLE)  # not at once
        bus.t += 1500
        data = bus.write()[4:-1]
        self.assertEqual((data[0], data[8], data[9]), (0x02, 1, 1))

    def test_no_echo_of_our_own_write_standby_or_start(self):
        bus = Bus()
        bus(page00(2))
        bus.s.request_write(0x02, 0x00, 0x01, 0x00, mode_record(RUNNING, 3), bus.t)
        bus.write()
        bus(page00(3))  # the master's copy of our write
        bus(page00(8))  # standby set by someone else: the panel does not write it back
        bus(page00(1, run=0))  # starting
        bus.t += 10000
        self.assertEqual(bus.poll(), IDLE)

    def test_echoes_a_clock_setting_byte_for_byte(self):
        bus = Bus()
        page = page00(1, flag=0x01)  # HA's clock sync from 07 (gui_20261217-185909, 507.10 s)
        bus(page)
        bus.t += 1100
        self.assertEqual(bus.write()[4:-1], page[4:-1])

    def test_counts_polls_to_02_nobody_answers_in_listen_only_mode(self):
        events = []
        s = Session([], False, events.append)
        for i in range(3):
            s.feed(POLL, i * 1000, i * 1000)
            s.feed(build(0x00, 0x00, RUNNING), i * 1000 + 30, i * 1000 + 30)
        s.feed(POLL, 3000, 3000)
        s.feed(IDLE, 3005, 3005)
        s.feed(build(0x04, 0x01), 3020, 3020)
        self.assertEqual(s.p02_missed, 3)
        self.assertEqual(events[-1], "poll 02 not answered by anyone (#3, 1.00 s after the last one)")


class PanelReplayTest(unittest.TestCase):
    """Replay a recording without the original panel's own frames and compare our answers with them."""

    def replay(self, name: str) -> tuple[Session, list[tuple[float, bytes, bytes, list[bytes]]]]:
        path = os.path.join(CAPTURES, name)
        if not os.path.exists(path):
            self.skipTest(f"{name} not available")
        s = Session([0x02], True, lambda _: None, panel=True, resume=True)
        frames, rows, last, granted = Frames(), [], None, None
        for t, chunk in read_recording(path):
            for frame in frames.feed(chunk):
                dest, _, kind = frame[:3]
                if kind == 0x03:
                    granted = dest
                from_panel = dest == 0x01 and (kind == 0x02 and frame[3] & 0x07 == 0x02 or kind == 0x0F
                                               and last is not None and last[1][0] == 0x02
                                               or kind == 0x04 and granted == 0x02)
                if from_panel:
                    if last is not None:
                        rows.append((t, last[1], frame, last[2]))
                        last = None
                    if kind == 0x04:
                        granted = None
                    continue
                ours = [r for r, _ in s.feed(frame, t, t)]
                last = (t, frame, ours) if dest == 0x02 else None
        return s, rows

    def check(self, name: str) -> list[tuple[float, bytes, bytes, list[bytes]]]:
        s, rows = self.replay(name)
        polls = [r for r in rows if r[1][2] == 0x01]
        pages = [r for r in rows if r[1][2] == 0x04]
        self.assertGreater(len(polls), 100)
        for t, frame, real, ours in pages:
            self.assertEqual(ours, [PAGE_ACK], f"{t / 1000:.2f} s: page {frame.hex(' ')}")
        same = sum(ours == [real] for _, _, real, ours in polls)
        # the original panel asks to write after a press; we only do so for write-backs
        differ = [(round(t / 1000, 2), real.hex(" "), [o.hex(" ") for o in ours])
                  for t, _, real, ours in polls if ours != [real] and not (real[3] & 0x80 and ours == [IDLE])]
        self.assertEqual(s.panel_state, "active")
        self.assertGreater(same, len(polls) * 0.99)
        return differ

    def test_never_sends_while_the_original_panel_is_connected(self):
        path = os.path.join(CAPTURES, "join03_send_20261216-120141.log")
        if not os.path.exists(path):
            self.skipTest("recording not available")
        s, frames, sent = Session([0x02], True, lambda _: None, panel=True), Frames(), 0
        for t, chunk in read_recording(path):
            for frame in frames.feed(chunk):
                sent += len(s.feed(frame, t, t))
        self.assertEqual((s.panel_state, sent), ("silent", 0))

    def test_overnight(self):
        self.assertEqual(self.check("gui_20261217-011500.log"), [])  # 8 h, 114 frost stops

    def test_running_and_standby_on(self):
        self.assertEqual(self.check("join03_send_20261216-120141.log"), [])  # standby -> on with dump, boost

    def test_mains_power_on_with_07_answering(self):
        differ = self.check("gui_20261217-131203.log")  # 07 wrote on, then stage 2 (314.11 s)
        self.assertTrue(all(d[2] == ["01 02 02 82 10 6d"] for d in differ), differ)  # only write-backs

    def test_write_back_like_the_original_panel(self):
        # 161.43 s: HA at 07 set stage 1, the original panel wrote it back at 163.98 s
        differ = self.check("gui_20261217-124031.log")
        ours = [d for d in differ if d[2] == ["01 02 02 82 10 6d"]]
        self.assertTrue(ours and 162.5 < ours[0][0] < 164.0, differ)


class FansWatchdogTest(unittest.TestCase):
    """21.12.2026: 02 (the GUI) paused 15 s while running -> fault 92, clock frames only, fans uncontrolled;
    a mains cycle with 02 answering brought it back."""

    def test_pause_15s_recording(self):
        path = os.path.join(CAPTURES, "gui_as_panel_20261221.log")
        if not os.path.exists(path):
            self.skipTest("recording not here")
        events, flips = [], []
        s = Session([], False, events.append)
        next_tick, lost = 1000.0, False
        for t, data in read_recording(path):
            while t >= next_tick:
                s.tick(next_tick, False)
                if s.fans_lost != lost:
                    lost = s.fans_lost
                    flips.append((lost, next_tick / 1000))
                next_tick += 1000
            s.feed(data, t, t)
        # Pause started at 1937.7 s, fault 92 at 1948.1 s, mains off ~2111 s, fans polled again ~2130 s.
        self.assertEqual(len(flips), 2, flips)
        self.assertTrue(flips[0][0])
        self.assertTrue(1948 <= flips[0][1] <= 1962, flips)
        self.assertFalse(flips[1][0])
        self.assertTrue(2128 <= flips[1][1] <= 2135, flips)
        self.assertTrue(any("WARNING: fan modules 04/05 not polled" in e and "= 92 (" in e for e in events),
                        [e for e in events if "fan modules" in e])
        self.assertTrue(any(e.startswith("fan modules 04/05 polled again after") for e in events))

    def test_not_in_standby_or_mains_off(self):
        """Standby (no fan polls, clock says mode 8) and a dead bus never trip it."""
        for name in ("panel_back_20261221.log",):
            path = os.path.join(CAPTURES, name)
            if not os.path.exists(path):
                continue
            s = Session([], False, lambda _: None)
            next_tick = 1000.0
            for t, data in read_recording(path):
                while t >= next_tick:
                    s.tick(next_tick, False)
                    self.assertFalse(s.fans_lost, (name, next_tick))
                    next_tick += 1000
                s.feed(data, t, t)


if __name__ == "__main__":
    unittest.main()
