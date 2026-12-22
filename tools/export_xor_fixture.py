"""Cut and anonymize an XOR bus recording into a small text file for tests/fixtures/xor.

Only received bus bytes are written: no addresses, settings or decoded values. Every date
and time on the bus is moved by one constant offset, so that the extract starts on Monday
2026-01-05 at 12:00:00, and the frame checksums are recalculated. The MAC address in a
REAL_COM registration is replaced. Everything else, including damaged bytes and the split
into chunks, stays as received. The export fails if an original date is left.

Input: `.log` (<d time><H length><bytes>) or a Home Assistant diagnostics `.json` with a
passive recording. Output: `<seconds> <hex>` per received chunk, `#` starts a comment.

    python tools/export_xor_fixture.py capture.log out.txt --start 40 --end 105 --note "..."
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from functools import reduce
import json
from operator import xor
from pathlib import Path
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.novus300bus.realcom import (  # noqa: E402
    REG_LEN, REG_PREFIX, RealComDecoder, looks_like_realcom,
)
from custom_components.novus300bus.xor_protocol import NovusXorParser  # noqa: E402

START = datetime(2026, 1, 5, 12, 0, 0)  # a Monday
DUMMY_MAC = bytes.fromhex("020000000001")  # locally administered, not a real device
RECORD = struct.Struct("<dH")


def read_chunks(path: Path) -> list[tuple[float, bytes]]:
    """Return (seconds since the first chunk, bytes)."""
    items: list[tuple[float, bytes]] = []
    if path.suffix == ".json":
        for chunk in json.loads(path.read_text())["data"]["passive_recording"]["chunks"]:
            items.append((datetime.fromisoformat(chunk["time"]).timestamp(), bytes.fromhex(chunk["hex"])))
    else:
        raw, pos = path.read_bytes(), 0
        while pos + RECORD.size <= len(raw):
            t, size = RECORD.unpack_from(raw, pos)
            pos += RECORD.size
            items.append((t, raw[pos : pos + size]))
            pos += size
    return [(t - items[0][0], data) for t, data in items]


def decode(raw: bytes) -> tuple[bytes, list[int]]:
    """Return the bus bytes and the position of each in the received stream."""
    if not looks_like_realcom(raw):
        return raw, list(range(len(raw)))
    decoder, data, positions = RealComDecoder(drop_heartbeats=False), bytearray(), []
    for index, value in enumerate(raw):
        out = decoder.feed(bytes((value,)))
        if len(out) > 1:
            raise ValueError(f"unexpected REAL_COM sequence at byte {index}")
        data += out
        positions += [index] * len(out)
    return bytes(data), positions


def frames_of(data: bytes) -> list[bytes]:
    found: list[bytes] = []
    NovusXorParser(on_frame=found.append).feed(data)
    return found


def date_field(frame: bytes) -> tuple[int, bool] | None:
    """Return (offset of the seconds byte, BCD?) of a frame that carries date and time.

    Second, minute, hour, weekday (Monday = 0), day, month, year: BCD in the master's clock
    frame, binary in record 00 (page 60 of the dump to 07).
    """
    if frame[0] == 0x00 and frame[2] == 0x00:
        return 4, True
    if frame[2] == 0x04 and len(frame) == 21 and (
        (frame[0] in (0x01, 0x02) and frame[3] == 0x00) or (frame[0] == 0x07 and frame[3] == 0x60)
    ):
        return 5, False
    return None


def read_date(frame: bytes) -> datetime | None:
    if (field := date_field(frame)) is None:
        return None
    at, bcd = field
    second, minute, hour, _, day, month, year = (
        (v >> 4) * 10 + (v & 0x0F) if bcd else v for v in frame[at : at + 7]
    )
    try:
        return datetime(2000 + year, month, day, hour, minute, second)
    except ValueError:
        return None


def move_date(frame: bytes, offset: timedelta) -> bytes:
    moment = read_date(frame)
    if moment is None:
        return frame
    at, bcd = date_field(frame)
    moment += offset
    values = (
        moment.second, moment.minute, moment.hour, moment.weekday(),
        moment.day, moment.month, moment.year - 2000,
    )
    body = bytearray(frame[:-1])
    body[at : at + 7] = bytes((v // 10 << 4) | v % 10 if bcd else v for v in values)
    return bytes(body) + bytes((reduce(xor, body, 0xFE),))


def anonymize(chunks: list[tuple[float, bytes]]) -> list[tuple[float, bytes]]:
    raw = bytearray(b"".join(data for _, data in chunks))
    at = raw.find(REG_PREFIX)
    while at >= 0:
        raw[at + len(REG_PREFIX) : at + REG_LEN - 2] = DUMMY_MAC
        at = raw.find(REG_PREFIX, at + REG_LEN)
    data, positions = decode(bytes(raw))
    realcom = looks_like_realcom(bytes(raw))
    before = frames_of(data)
    dates = [d for d in map(read_date, before) if d is not None]
    if not dates:
        raise ValueError("no clock frame in this extract")
    offset = START - dates[0]
    expected, pos = [], 0
    for frame in before:
        pos = data.index(frame, pos)
        new = move_date(frame, offset)
        expected.append(new)
        for index, (old_byte, new_byte) in enumerate(zip(frame, new)):
            if old_byte != new_byte:
                if realcom and 0xFA in (old_byte, new_byte):
                    raise ValueError("a REAL_COM escape would change; choose another extract")
                raw[positions[pos + index]] = new_byte
        pos += len(frame)
    result, start = [], 0
    for t, chunk in chunks:
        result.append((t, bytes(raw[start : start + len(chunk)])))
        start += len(chunk)
    # Nothing but the dates changed, and no original date is left (also not in damaged bytes).
    changed, _ = decode(bytes(raw))
    if frames_of(changed) != expected:
        raise ValueError("the anonymized stream does not decode to the same frames")
    for day in {d.date() + timedelta(days=n) for d in dates for n in (-1, 0, 1)}:
        parts = (day.day, day.month, day.year - 2000)
        for pattern in (bytes(parts), bytes((v // 10 << 4) | v % 10 for v in parts)):
            if pattern in changed:
                raise ValueError("an original date is left in the extract")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--start", type=float, default=0, help="seconds into the recording")
    parser.add_argument("--end", type=float, default=float("inf"))
    parser.add_argument("--note", required=True, help="what the extract shows")
    args = parser.parse_args()
    selected = [(t, d) for t, d in read_chunks(args.source) if args.start <= t <= args.end]
    if not selected:
        parser.error("no data between --start and --end")
    first = selected[0][0]
    lines = [f"# {args.note}", "# Anonymized by tools/export_xor_fixture.py: dates moved, see README.md"]
    lines += [f"{t - first:.3f} {data.hex()}" for t, data in anonymize(selected)]
    args.target.write_text("\n".join(lines) + "\n")
    print(f"{args.target}: {len(selected)} chunks, {args.target.stat().st_size / 1024:.0f} KB")


if __name__ == "__main__":
    main()
