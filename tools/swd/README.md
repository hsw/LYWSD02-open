# SWD recovery for the LYWSD02 (DA14585)

Full procedure, pad map and protocol: `../../docs/debug-access.md`.

Hardware recovery path, for when no BLE path back to the stock image is left.

## Why SWD works on this unit
- The OTP is blank (dump: app flags 0, SWD flag at 0xFFF8 = 0x00), so the boot ROM runs
  in development mode and leaves SWD enabled on P1_4/SWCLK and P1_5/SWDIO.
- Our firmware never clears `SYS_CTRL_REG[DEBUGGER_ENABLE]`. The SDK does that only in
  `arch_set_deep_sleep`, which we don't use, and with a debugger attached it keeps the
  system awake.

## Wiring (Raspberry Pi GPIO, OpenOCD `linuxgpiod`)

| RPi header | Signal | Clock side |
|---|---|---|
| pin 22, GPIO25 | SWCLK | DA14585 P1_4 (QFN40 pin 26) |
| pin 18, GPIO24 | SWDIO | DA14585 P1_5 (QFN40 pin 25) |
| pin 20 | GND | GND |
| pin 1, 3V3 | VBAT | only with the coin cells removed |

- **Level limit.** A DA14585 pin may not exceed `VBAT + 0.2 V`, and the RPi drives 3.3 V.
  Either power the clock from the RPi's 3V3 with both CR2032 removed (VBAT = 3.3 V,
  within the 3.5 V operating maximum), or put a level shifter
  supplied from the clock's rail in between. A series resistor (330 Ω–1 kΩ) limits the current into
  the pin but doesn't bring the level within the limit.
- **Pads.** The five round pads on the back of the PCB, under the SoC, are the likely
  programming header. Confirm with a continuity meter against QFN40 pins 25/26 before
  connecting anything.

## Procedure

```sh
sudo apt install openocd gpiod
sudo openocd -f rpi-gpio.cfg -f da14585_spiflash.tcl -c init \
     -c da_attach -c da_jedec -c "da_read 0x4000 16" -c "da_read 0x1F000 16" -c shutdown
```

Expected: JEDEC `a1 28 13`; `0x4000: 70 51 aa 05 …` (MINIMAL, id 5); `0x1F000: 70 51 aa 04 …`
(stock). Only then, as a separate run:

```sh
sudo openocd -f rpi-gpio.cfg -f da14585_spiflash.tcl -c init \
     -c da_attach -c "da_clear 0x4003 0x01" -c da_poweroff_note -c shutdown
```

Then power-cycle the clock.

**Which byte, and why.** How the bootloader picks a bank (`../../docs/behaviour.md`, "Secondary bootloader"):

- It reads the bank offsets only from the product header at 0x38000. A bad header means a
  permanent hang, so never touch it.
- A bank is "present" iff its header starts `70 51 AA`.
- With both banks present it boots the higher image id, and **a tie goes to bank 1**.
- It checks the CRC after loading. If the chosen bank fails and the other bank is
  present, it tries that one.

Options, best first:
- **B (recommended): id 0x05 → 0x01 at 0x4003.** Stock (id 4) wins, and our bank stays
  present as an automatic fallback if the stock CRC ever failed. 0x05 → 0x04 is not
  enough, because a tie boots bank 1.
- A: valid flag 0xAA → 0x00 at 0x4002. Bank 1 becomes absent and stock boots, but there
  is no fallback: with one bank present the bootloader runs it even with a bad CRC.
- Never touch 0x38000 or bank 2's header.

`da_clear` refuses anything other than 1→0 bit clears inside 0x4000–0x403F.

## Alternative probe without a Raspberry Pi or a network: ATOM Lite over USB

`atom-swd-bridge/` is a small Arduino/PlatformIO firmware for an M5Stack ATOM Lite. It
bit-bangs SWD on the Grove port and takes line-based commands over the USB serial port.
`atom_swd.py` is the host side; it uses the same flash bit-bang procedure and the same
guards as `da14585_spiflash.tcl`.

| ATOM Lite Grove wire | Clock |
|---|---|
| black, GND | GND: the centre pad on the back of the PCB (continuity with the cell minus) |
| yellow, G26 | SWCLK (P1_4): the lower pad of the pair next to the `P2` silkscreen |
| white, G32 | SWDIO (P1_5): the upper pad of that pair, next to `P2` |
| red, 5 V | **not connected** |

Pad map from the gary-hobson.github.io teardown (2022-09-04, "小米温湿度计拆解"; its
photo is mirrored relative to ours): VDD, P2_0, RST, SWDIO, SWCLK. P2_0 is the boot
strap: never touch it.

**Verified on the real clock (2026-12-19):** SW-DP `0x0bb11477`, ROM words match the dump,
JEDEC `a1 28 13`, all three headers read through SWD. The stock rollback
`clear 0x4003 0x01` was done this way, and stock 1.1.2_0097 booted after a battery pull.

Things that make SWD on this board hard, all handled by the bridge and `atom_swd.py`:
- **Extended sleep.** PD_SYS, which holds the debug port, is off except for a few ms
  every advert interval (stock 1 s; ours 5 s, MINIMAL 1.5 s). The bridge command `A <seconds>` retries attach in a
  tight loop on the ESP32, then halts the core and freezes the watchdog in the same
  wake window. A halted core does not sleep again.
- **Pad latches.** The core gets halted early in the wake path, before `periph_init()`
  sets `SYS_CTRL_REG.PAD_LATCH_EN`. Until then, GPIO writes do not reach the pins, and
  JEDEC reads as `00 00 00`. `Flash.attach()` sets the bit; `detach()` puts it back.
- **Hand-held wires.** The pins are hi-Z between command lines, and stray SWCLK edges
  desynchronise the DP. Every memory access starts with a line reset and a DPIDR read,
  and idempotent ops are retried.
- **Power.** A bare board with the coin cells held by a clip browns out and resets. Tape
  both CR2032 in place.

Voice-led modes, for when your hands are busy holding the probes:
- `contact`: what each wire touches;
- `guided`: a pad survey with one wire;
- `pairtry`: a read-only SWD attempt on two pads;
- `recover --dry`: JEDEC and headers only;
- `recover --yes`: the same checks, then the one-byte clear.

```sh
cd tools/swd/atom-swd-bridge && pio run -t upload
uv run --with pyserial python -I tools/swd/atom_swd.py --port /dev/cu.usbserial-XXXX probe
uv run --with pyserial python -I tools/swd/atom_swd.py --port ... flash-info
uv run --with pyserial python -I tools/swd/atom_swd.py --port ... clear 0x4003 0x01 --yes
```

`probe` is read-only and doesn't stop the CPU. It checks three things:
- the SW-DP IDCODE (`0x0bb11477`);
- six ROM words (by their hash, no ROM dump needed);
- 16-bit access lanes against a word read of CHIP_ID.

Only when all of them match does it make sense to go on. `flash-info` halts the core,
reads JEDEC and the headers, then restores the pins and resumes the core.
