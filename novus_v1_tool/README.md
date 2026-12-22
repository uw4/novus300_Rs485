# Novus 300 v1 – XOR bus test tools

Test and analysis tools for the internal RS-485 bus ("XOR bus") of the **Paul Novus 300, first generation (v1)**: units up to serial number about 15000, built until about 2015, with the TFT panel. Later units (v2) are different. These tools are separate from the Home Assistant integration in `custom_components/`.

What is known about the bus is in [docs/novus_panel_settings_reference.md](docs/novus_panel_settings_reference.md).

## Contents

| Path | What |
|---|---|
| `novus_bus.py` | bus logic used by the GUI and the keep-alive (framing, parser, recording, replay; until 17.12.2026 `novus_join03.py`), and a CLI: dry runs (passive recording), joining a scan address, accessory ack mode (`--ack-only`, `--poll-reply`), replay of recordings (`--replay`) |
| `novus_gui.py` | Browser GUI (NiceGUI): live status, fault code, polls per address, the 16 panel records, one accessory (07 EWT-Klappe, or 06 Heizregister as a test) or the panel role 02, writing one record |
| `novus_keepalive.py` | keep-alive for `07`: runs next to the GUI / Home Assistant on its own converter connection and answers `07` only while nobody else does (takes over after 2 missed polls; while active it stays silent on one poll every 5 s to find out whether the real client is back). `--replay` for recordings |
| `test_keepalive.py` | its tests against a simulated master (`.venv/bin/python -m unittest test_keepalive`) |
| `test_accessory.py` | tests for the accessory addresses `07` and `06`, with replay of the local recordings |
| `test_buslink.py` | reconnect tests against a fake converter, including the keep-alive process itself |
| `test_panel.py` | tests for the panel role `02` against a simulated master, and replays that compare our answers with the original panel's |
| `novus_realcom.py` | REAL_COM decoder (copy of `custom_components/novus300bus/realcom.py`, keep both equal) |
| `novus_timing.py`, `novus_probe.py`, `novus_realcom_probe.py` | earlier timing, protocol and converter probes |
| `docs/` | protocol reference and the issue draft |
| `captures/` | recordings (`.log` raw chunks, `.txt` events, `.pages`, `.bin`) – local only, not in Git |
| `screenshots/` | panel screenshots used for matching values – local only, not in Git |

New logs from `novus_bus.py` and the GUI go to `captures/` when the log name has no folder. `--replay NAME` also finds files in `captures/`.

## Setup

The converter (Waveshare RS485 TO POE ETH) must use Transfer Protocol = None, TCP server.

```bash
cd novus_v1_tool
python3 -m venv .venv && .venv/bin/pip install nicegui   # once, only for the GUI
.venv/bin/python novus_gui.py                             # http://localhost:8085
.venv/bin/python novus_gui.py --debug                     # also the failed experiments (or NOVUS_GUI_DEBUG=1)
python3 novus_bus.py 192.168.178.15 4196               # dry run until Ctrl+C
python3 novus_bus.py --replay tick_ewt.log             # offline analysis
python3 novus_keepalive.py 192.168.178.15 4196 --send     # keep-alive for 07 (dry run without --send)
```

### Keep-alive as a service on a Raspberry Pi

Needs only Python 3.8+ (standard library). Copy the folder, then on the Pi:

```bash
scp -r novus_keepalive.py novus_bus.py novus_realcom.py deploy commander@pi1:novus_v1_tool/   # from the Mac (mkdir novus_v1_tool on the Pi first)
sh ~/novus_v1_tool/deploy/install_keepalive.sh          # dry run
journalctl -u novus-keepalive -f                        # after 10 s: "frames received, ... polls to 07"
sh ~/novus_v1_tool/deploy/install_keepalive.sh --send   # then for real
```

Only one keep-alive may run: stop the one on the Mac first.

After an update of `novus_keepalive.py` or `novus_bus.py`, copy both again and restart the service (`sudo systemctl restart novus-keepalive`).

### Reconnect after a converter restart

The converter can restart with the unit's mains (21.12.2026). Open connections then stay dead without any notice, and a keep-alive on such a connection never answers `07` again: after the power cut the unit hung in start-up until the keep-alive was restarted by hand. The keep-alive, the GUI and `novus_bus.py` therefore reconnect when no byte arrived for 6 s (keep-alive: `--silence`, 0 = never). While the unit is powered the bus is never quiet that long (5.0 s at most, from switching on in standby to the device scan); while the mains is off they keep reconnecting quietly (logged every 10th time).

## Test drive as the panel (`02`) – done 21.12.2026

The GUI can take the place of the original TFT panel: Accessory **"02 panel (original unplugged!)"**. In this role it:

- **listens first:** it answers only after 2 polls to `02` went unanswered (Resume skips this, only for a restart with the panel already unplugged);
- **does the panel's job:** answers every poll (`02 10`), acks every page (also the 16-page dump at power-on), and writes record 00 exactly as the panel does: levels 1–3, boost, away, automatic, standby, and **on from standby** (`00 00`, possible because the master polls `02` in standby). Stages need run 1; in standby only "on" is offered;
- **writes back like the panel:** a clock setting (byte 1 = `01`, e.g. Home Assistant's time sync from `07`) after about 1 s byte for byte, and a mode 1–6 that another device set after about 1.5 s;
- **falls silent** at the first answer at `02` that is not ours (the converter does not echo our own frames) and stays silent until "Answer as 02 again". The status line shows the state and how many polls to `02` nobody answered.

Replays of five recordings (one of 8 h) give the same answers as the original panel; the only differences are our write-backs, about 1 s earlier than the panel's. Not supported: the time program (record 10), the panel's menus for other settings (use "Write one record").

**Result 21.12.2026** (EWT-Klappe unticked, panel unplugged; `captures/gui_as_panel_20261221.*`, `captures/panel_only02_20261221.*`):

- **Nobody at `02`:** at mains-on the master polls `02` three times (~20 ms apart), scans, then the bus goes silent indefinitely. It never tries `02` again: whatever replaces the panel must be connected, Send on and not "silent", before the mains comes on.
- **GUI as `02`:** answering the 3rd of those polls is enough. The master sent all 16 pages, started at level 1 by itself after ~15 s, and granted every write (levels 2/3/1, standby, on) within ~30 ms; the clock frame followed ~0.4 s later.
- **Pause as `02` while running:** 3 s and 8 s are harmless (the master retries `02` once a second instead of ~9/s and holds its pages back). 15 s: after ~10 s fault 92 (missing device `02`); the master then sends only clock frames, polls neither `02` nor the fan modules, and the **fans keep their last level, uncontrolled**, until a mains cycle (with the GUI still answering as `02`). So never restart the GUI while it is the panel and the mains is on.
- **Fan-module watchdog:** the GUI shows a red "FANS UNCONTROLLED" banner (and the log a WARNING) when `04`/`05` have not been polled for 10 s while the clock frame says the unit is not in standby. It stays through a mains-off and clears when the fan modules are polled again.

Steps, each with a fresh log name:

1. **Panel connected, Accessory off:** short dry run as a reference.
2. **Mains off, unplug the panel, mains on, Accessory off (listen only):** record what the master does when `02` is silent: the "poll 02 not answered by anyone" lines (repeat times), the fault code, which devices are still polled. Never recorded so far. Also note how the unit behaves without its panel.
3. **Accessory 02, Send on, Connect:** "we are the panel now", unanswered polls stop rising, fault `00`.
4. **Modes:** a level, then standby, then on (mode 0), with a few minutes in between.
5. **Mains off/on with the GUI running:** the power-on dump is acked and the unit starts as before.

If EWT-Klappe is ticked, `07` must stay answered the whole time (keep-alive or Home Assistant; the GUI answers only `02` in this role). If the GUI stops while it is the panel, nothing answers `02`: mains off, plug the panel back in, mains on. Plug the panel in or out only with the mains off, and never with the GUI answering as `02`.

## Safety rules (learned the hard way)

- Nothing is sent without `--send` (CLI) or the Send switch (GUI). Dry runs and replays are always safe.
- A device the master expects that does not answer stalls the master: fault code in clock byte 0 = 0x5a + address (93 = `03`, 95 = defroster, 96 = Heizregister `06`, 97 = EWT-Klappe `07`), and `04`/`05` are no longer polled.
- Never answer at `12`–`17` (blocked in the script).
- At most one extra address per `--send` test. An address that has joined must keep answering until the next mains reset; standby → on does not clear it.
- Accessory tests at `07` (EWT-Klappe) or `06` (Heizregister): tick it only while the tool answers, untick it **before** stopping the tool and wait until the pages after unticking have ended (about 12 s). Unticking clears a fault at once. The keep-alive does not cover `06`.
- After every test with sending: mains reset (30 s), then a dry run to check that `04:01`/`05:01` are polled and the fault code is `00`.
