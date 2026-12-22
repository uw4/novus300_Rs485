# XOR bus recordings for the tests

Short extracts of real recordings from one first-generation Novus 300 with a TFT panel and
a defroster (master `SWZ.0015.B.2.9G`). The replay tests and the test that nothing is sent
without write access use them, so both also run without the private full recordings.

| File | Shows |
|---|---|
| `tft_modes_and_restart.txt` | every mode, standby, power-on scan, restart (300 s) |
| `tft_ewt_fault_97.txt` | EWT-Klappe ticked, `07` polled but silent, fault 97, unticked, cleared |
| `tft_write_from_07.txt` | `07` polled, one write granted to `07`, level 1 to 2 |
| `tft_frost_stop.txt` | frost stop with message 05, then restart |
| `tft_realcom.txt` | the start of a connection through a converter in REAL_COM mode |

**Format:** one received chunk per line, `<seconds> <hex>`; `#` starts a comment. The
converter does not return what we send, so our own replies at `07` are missing.

**Changed for privacy** by [`tools/export_xor_fixture.py`](../../../tools/export_xor_fixture.py):
all dates and times on the bus are moved by a constant offset per file (each starts on
2026-01-05 at 12:00:00) with new checksums, and the converter's MAC address is replaced.
Everything else is as received, including damaged bytes, the unit's settings and its
operating hours.

New files: `tft_*.txt` or `led_*.txt`; the prefix tells the tests which panel to expect.
Only add recordings of other people's units with their permission.
