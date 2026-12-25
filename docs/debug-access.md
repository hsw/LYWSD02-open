# Debug access: SWD on the LYWSD02 board

How to connect a debugger to the DA14585 in the LYWSD02, read memory and the external
flash, and write the one byte that rolls the unit back to stock. Everything here was
done on the real unit on 2026-12-19, with no soldering: Grove-to-Dupont wires held on
the pads by hand.

Tool sources: `tools/swd/atom-swd-bridge/` (bridge firmware) and `tools/swd/atom_swd.py`
(host side). The OpenOCD path over Raspberry Pi GPIO (`tools/swd/rpi-gpio.cfg`,
`da14585_spiflash.tcl`) is the untested alternative, described in `tools/swd/README.md`.

## 1. Board test pads (back side)

![Back of the board with the pads numbered 1 to 10](images/pcb-back-pads.jpg)

Pad numbers are ours, as in the photo of our unit. The functions come from the
gary-hobson.github.io teardown (2022-09-04, "小米温湿度计拆解"); the photo there is mirrored
relative to the board. Every row was checked against our own measurements with a multimeter and
the ATOM ADC; ground is pad ⑨. The wire colours are those of the Grove cable in §2.

| Pad | Signal | Wire | Measured (clock running) | Notes |
|---|---|---|---|---|
| ① | VDD (core LDO) | – | 0.9 V | output, do not load |
| ② | **P2_0** | – | hard low | boot strap. **Never touch it.** |
| ③ | test point | – | floating | not used |
| ④ | GND | – | 0 V | |
| ⑤ | test point | – | floating | not used |
| ⑥ | **RST** | – | hard low | reset is active **high**: touching it with 3 V resets the chip |
| ⑦ | **SWDIO** (P1_5, QFN40 pin 25) | white | ~2.98 V | the upper pad of the pair next to the `P2` silkscreen |
| ⑧ | **SWCLK** (P1_4, QFN40 pin 26) | yellow | ~0 V | the lower pad of that pair |
| ⑨ | GND | black | 0 V | the centre pad; continuity with the cell minus |
| ⑩ | +3V0 | – | ~2.98 V | main rail after D8/D9 |

A pad map built only from voltages is misleading. While the chip sleeps, its pads are
latched: ⑦ reads as a strong 3 V and ⑧ as a strong 0 V, not the 25 kΩ pull-up and
pull-down the datasheet gives for SWDIO and SWCLK. An unpowered chip also makes every
signal pad read as ground. Confirm a pad pair only by getting a SW-DP IDCODE out of it.

### Power

Power path (gary-hobson schematic; confirmed live):
- B1 and B2 (CR2032) are diode-ORed through D8 and D9 (Schottky, marking `S12`) into +3V0.
- B3 (a small cell) backs up only the RTC, through D5 and D6 on +BATT.
- The minus terminals are common.

On a bare board, tape both CR2032 into their holders. A cell held by a clip loses
contact under probe pressure. The SoC then browns out and resets every 10–50 s. On BLE
that looks like adverts appearing and disappearing, and every SWD attempt fails.

**Level.** A DA14585 pin may not exceed `VBAT + 0.2 V`. With a rail of 2.98 V that is about 3.18 V, so
the ESP32's 3.3 V GPIO is slightly **over the limit**. On our unit it did no harm, with the weakest
drive strength and short contacts, but that is not a guarantee. To stay within the limit, use a
debugger that takes its level from the target (VTref on pad ⑩), or a level shifter supplied from pad ⑩.
**Never connect the red Grove wire (5 V).**

## 2. Hardware

- An M5Stack ATOM Lite (ESP32-PICO-D4). It shows up as `/dev/cu.usbserial-…` on macOS.
- A Grove-to-Dupont cable with male pins.

| Grove wire | ATOM GPIO | Pad | Signal |
|---|---|---|---|
| black | GND | ⑨ | GND |
| white | G32 | ⑦ | SWDIO |
| yellow | G26 | ⑧ | SWCLK |
| red | 5 V | — | **not connected** |

Back up the ATOM's own flash first if you want it back later:
`esptool --port … --baud 115200 read-flash 0 0x400000 atom-backup.bin`.

## 3. Bridge firmware: line protocol

Build and flash it:

```sh
cd tools/swd/atom-swd-bridge && pio run -t upload
```

It runs on USB serial at 115200. Each command line ends in `\n`, and `;` separates
commands inside a line. The reply is one line with one `;`-separated result per command.
An error result is `E<code>`:
- `E1`: no ACK;
- `E2`: WAIT;
- `E4`: FAULT;
- `E8`: parity;
- `E9`: timeout;
- `E?`: unknown command.

| Command | Reply | Meaning |
|---|---|---|
| `I` | `0bb11477` | line reset, JTAG-to-SWD, DPIDR, debug power-up request |
| `A <s>` | `0bb11477 t<n>` / `E9 t<n>` | for up to `s` seconds, retry `I`, halt (DHCSR) and freeze the watchdog in a tight loop on the ESP32. `n` is the number of tries |
| `R32 <addr>` / `R16 <addr>` | hex value | memory read through AHB-AP (CSW size 32 or 16) |
| `W32 <addr> <val>` / `W16 …` | `OK` | memory write; it then reads RDBUFF so the write has completed |
| `P <clk> <dio>` | `OK` | pick the ESP32 GPIOs (default 32/26; the host tool sets 26/32) |
| `D <us>` | `OK` | SWCLK half period, default 2 µs (~250 kHz) |
| `M <pin>` | `n,u,d` mV | pad voltage with no pull, ESP pull-up and ESP pull-down, for pad identification |
| `U <pin> <s> [baud]` | `U:<text>` | listen as a UART receiver |

Electrical behaviour:
- Weakest drive strength (`GPIO_DRIVE_CAP_0`), which limits current into a wrong pad.
- Both pins hi-Z between command lines.
- Before every memory access: DIO is driven low first, then SWCLK high, then a line
  reset and a DPIDR read, and sticky errors are cleared (§5).

## 4. Host tool

```sh
P=/dev/cu.usbserial-XXXX
T="uv run --with pyserial python -I tools/swd/atom_swd.py --port $P"
$T measure            # both wires: none / pull-up / pull-down voltages
$T probe              # catch + halt, IDCODE, six ROM words by hash, CHIP_ID halfwords, resume
$T flash-info         # catch + halt, flash pins to GPIO, JEDEC + bank/product headers, restore
$T clear 0x4003 0x01 --yes      # one bit-clear inside 0x4000..0x403F only
```

Voice-led modes (macOS `say`) for when both hands hold probes:
- `contact [--only white|yellow]`: what each wire touches;
- `guided`: a one-wire pad survey;
- `pairtry --white N --yellow M`: a read-only SWD attempt;
- `recover --dry` / `recover --yes`: the stock rollback below;
- `watch`, `survey`: older hands-free variants.

Guards in `Flash.clear`:
- the address must be in `0x4000–0x403F` (the bank 1 image header);
- only 1→0 bit changes are allowed, never an erase;
- write enable, then page program, then a WIP poll, then write disable, then read back
  and verify.

`recover` additionally requires all of the following before it writes:
- JEDEC `a1 28 13`;
- `0x4000` = `70 51 aa 05`;
- `0x1F000` = `70 51 aa 04`;
- `0x38000` = `70 52`.

## 5. DA14585 specifics that break naive SWD

1. **Extended sleep.** Between BLE events (adverts every 1 s in stock, 5 s in our FULL image, 1.5 s in MINIMAL), the SDK enters extended
   sleep. Power domain PD_SYS, which holds the debug port, is then off. SWD answers only
   for a few ms per wake-up (`arch_main.c`: "PD_SYS is automatically OFF … if the
   debugger is attached the watchdog timer remains enabled"). A host-driven retry loop
   over USB serial almost always misses that window.
   - Fix: the bridge's `A` command catches the window on the ESP32 and halts at once.
   - A halted core cannot sleep, so from then on everything is ordinary.
2. **Pad latches.** Before sleeping, the firmware clears `SYS_CTRL_REG.PAD_LATCH_EN`
   (0x50000012, bit 0x0020). It sets the bit again in `periph_init()` after waking. A
   core halted early in the wake path still has latched pads: GPIO mode and data writes
   do not reach the pins, and the flash JEDEC reads `00 00 00`.
   - Fix: `Flash.attach()` sets the bit if it is clear; `detach()` clears it again.
   - Observed: `SYS_CTRL 0x008a -> 0x00aa`.
3. **Hand-held wires.** While the pins are hi-Z, stray SWCLK edges desynchronise the DP,
   and the next transfer gets no ACK.
   - Fix: the bridge does a line reset and a DPIDR read before every access.
   - The host retries idempotent ops: every R/W and every flash bit-bang step is idempotent.
4. **16-bit peripheral bus.** Registers at `0x5000_xxxx` must be read with `R16`
   (CSW halfword). A 32-bit read returns zeros in one half.
5. **Watchdog.** Freeze it on halt: `SET_FREEZE_REG` 0x50003300, bit `FRZ_WDOG` 0x0008.
   Unfreeze it before resuming: `RESET_FREEZE_REG` 0x50003302. Halt and resume go
   through `DHCSR` 0xE000EDF0 (`A05F0003` to halt, `A05F0000` to resume with debug off).

## 6. External flash through SWD

The core is halted and the SPI controller is idle. The four flash pins get switched to
GPIO and bit-banged through `P0_SET/RESET/DATA` (0x50003002/4/0). Pins (stock firmware,
also SUOTA GPIO_MAP `00 03 06 05`):

| Pin | Function | Saved mode (stock) | Mode while attached |
|---|---|---|---|
| P0_0 (0x50003006) | SPI_CLK | `0307` | `0300` GPIO out |
| P0_3 (0x5000300C) | CS | `0308` | `0300` GPIO out |
| P0_5 (0x50003010) | MISO | `0005` | `0100` input pull-up |
| P0_6 (0x50003012) | MOSI | `0306` | `0300` GPIO out |

The saved modes are restored on detach.

SPI NOR commands used:
- `AB`: release from deep power-down;
- `9F`: JEDEC;
- `03`: read;
- `06`/`04`: write enable/disable;
- `05`: status (WIP/WEL);
- `02`: page program.

The flash is a Fudan part, JEDEC `a1 28 13`, 4 Mbit. The flash layout is in [`hardware.md`](hardware.md).

## 7. Stock rollback (done 2026-12-19)

The Xiaomi secondary bootloader picks the bank with the higher image id. If both are
equal, it picks bank 1. It falls back to the other bank on a CRC failure. Bank 1
(`0x4000`) held our MINIMAL with id 5, and stock was in bank 2 (`0x1F000`) with id 4.
Clearing bits of `0x4003`, 05 → 01, makes stock win, and our image stays a valid fallback.
Do **not** use 05 → 04: a tie boots bank 1.

The steps, each one a voice-led run:
1. `contact --only white` on ⑦ → "three volts". `contact --only yellow` on ⑧ → "ground".
2. `recover --dry`: catch, then JEDEC and the three headers. Nothing is written.
3. `recover --yes`: the same checks, then the program step. Log:
   `0x004003: 0x05 -> 0x01 OK`, then `after: 0x4000: 70 51 aa 01`.
4. Pull the cells for 5 s and reinsert them. The clock advertises as `LYWSD02` with
   services `181a`/`fef5`, the stock 1.1.2_0097, and the display shows the time again.

To install an image of ours over SWD later, the same path works for a full image write.
That needs sector erase, which `Flash.clear` deliberately does not allow; it would be a
separate, reviewed command.

## 8. Troubleshooting

| Symptom | Cause |
|---|---|
| BLE adverts come and go, voice says "no clock power" | cell contact on a bare board: tape the cells |
| `I` always `E1`, the pads look right | target asleep: use `A` (catch), not `I` |
| catch OK, then the next command `E1` | link desync on hand-held wires (fixed in the bridge); re-hold |
| JEDEC `00 00 00` | pad latches still active (`PAD_LATCH_EN` = 0) |
| JEDEC `ff ff ff` | flash in deep power-down, or wrong MISO pin |
| CHIP_ID word read mismatches | a 32-bit read of a 16-bit register: use `R16` |
| every pad reads "ground" | the clock has no power |

## 9. Other board connections (for reference)

From the gary-hobson interface schematic. It agrees with the pin map in
[`hardware.md`](hardware.md):
- U2 SHTC3 on P0_1/P0_2 (SCL/SDA).
- U3 RTC (PCF8563-compatible BM8563) on P1_2/P1_3, powered from +BATT.
- P1, the 10-pin e-ink FPC:
  - pins 1–3: charge-pump capacitors;
  - 4: +3V0;
  - 5: P2_3 (data);
  - 6: P2_4 (clock);
  - 7: P1_0 (CS);
  - 8: P1_1 (the schematic says P1_0, which is likely a typo);
  - 9: P2_2 (RST);
  - 10: P0_7 (BUSY).
- The schematic powers SHTC3 VDD from +3V0. Our P2_1 "sensor power" inference
  is therefore unconfirmed.

The MCU sheet in that article copies the Dialog reference design: WLCSP ball names, not
the QFN40 pin numbers. Do not use it for pin numbers.

## Sources

- gary-hobson.github.io, "小米温湿度计拆解", 2022-09-04: pad functions, schematics.
- Renesas DA14585 datasheet, QFN40 pin assignment: pin 25 = SWDIO/P1_5, pin 26 =
  SW_CLK/P1_4. SWDIO is I-PU, SWCLK is I-PD.
- SDK 6.0.24: `platform/arch/main/arch_main.c` (sleep vs debugger),
  `platform/arch/main/arch_sleep.c` and `driver/gpio/gpio.h` (PAD_LATCH_EN).
