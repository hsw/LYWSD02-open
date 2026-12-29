# LYWSD02 e-ink controller — wire protocol and driver notes

This document describes the e-ink controller of the LYWSD02 and how stock firmware `1.1.2_0097` drives it. The open driver is in [`fw/drivers/eink/`](../fw/drivers/eink/).

Confidence tags:

- **[C] confirmed**.
- **[live]**: seen on a real clock. All live results are from one clock with a type 0 (WF) panel.
- **[E]**: stock and the open driver give the same result in the emulator (`tools/emu/test_eink_diff.py`); not seen on a clock.
- **[I] inferred**.
- **[?] unknown**.

Timing figures assume a 16 MHz CPU running from zero-wait SysRAM **[I]**.

---

## 1. Which controller is on this unit?

**Panel type 0, "WF", is high-confidence [C+live].**

- A 9-byte hardware-config record sits in the external SPI flash at offset `0x38400`. The **high nibble of record byte 1** is the panel type, 0..10 **[C]**.
- Each type has a 2-letter vendor code:

| Type | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Code | WF | LN | W2 | W3 | W4 | W5 | A1 | A2 | A3 | A4 | W6 |

- Stock builds the hardware-revision string `"%02X_%s"`, made of record byte 0 in hex, `_`, and the code. It is readable over Bluetooth **[C]**.
- This unit's live DIS characteristic `2a27` reads **`F2_WF`** ([`ble-api.md`](ble-api.md)). So the record says byte0 = `0xF2` and panel type = **0 (WF)**.
- pvvx's unit reports `F2_LN`, which is type 1. Xiaomi's cloud ZIP ships two identical images named `…_wf.img` and `…_ln.img`, matching these codes.
- Stock drives types 0/2/3 (one sequence on a UC81xx-like controller), 1 (the same bus, with its own sequence, waveforms and segment map) and 6 ("aoyi", another controller). Types 4, 5 and 7–10 display nothing **[C]**.

**Read-back does not identify it [live].** Experiment (9) of [`tools/eink-test/README.md`](../tools/eink-test/README.md) sent every read opcode (`70` REV, `71` FLG, `40` TSC of UC81xx; `2D`/`2E`/`2F` of SSD16xx) in all three read framings (plain, dummy clock first, 9-bit words) with SDA switched to input: every answer was `00 00 00 00`. The controller does not drive SDA, so its part number is still **[?]**; the FPC marking (`DEP0192 R…`, §8) is the remaining lead.

**Identified as UltraChip UC8119(C) or a compatible part [I: strong; chip marking not read].** Evidence:
- **Command map.** The open Shelly H&T Gen3 driver ([oxynatOr/esphome-uc8119](https://github.com/oxynatOr/esphome-uc8119); also `remcom/esphome-component`, `components/shelly_ht_gen3/uc8119.h`) names its controller UC8119. Its register map is ours, opcode for opcode and length for length: `00` PSR (1), `01` PWR (2), `02` POF, `03` PFS "mode: 00 clear, 06 normal", `04` PON, `07 A5` deep sleep, `12` DRF, `15` "VCOM / timing" (3), `18` new frame and `1C` "framebuffer on the panel (for a differential refresh)" (17+1 each), `20` LUT VCOM, `23` LUT W→B, `24` LUT B→B, `25` LUT extra, `26` LUT border (15 each), `30` PLL. Shelly's firmware also never reads the controller (write-only I²C at `0x50`), which fits our zero read-back. The part appears to offer both I²C and our 3-wire SPI.
- **Segment count.** UltraChip's catalogue lists UC8119C as a 132-segment, 1-common, COG e-paper controller. That fits 17 bytes with the top 4 bits unused: lines 132–135 are among our unconnected lines ([`eink-segment-map.md`](eink-segment-map.md)).
- **Polarity.** Shelly sends PSR `0F` and 0 = black; we send PSR `0B` and 1 = black. The only difference is PSR bit 2, which is the data-polarity bit (DDX) in the related Holtek HT16E07 datasheet.
- **LUT format and timing.** See §5: under the HT16E07 LUT layout, our WF LUTs give frame counts whose ratio matches the live BUSY times.
- The Xiaomi MHO-C401 (TLSR8251 MCU, [znanev/MHO-C401](https://github.com/znanev/MHO-C401)) and the early Qingping CGG1 use the same protocol.
- Ruled out: IST7134 (120 segments, bit-field opcodes); HT16E07 itself (120 segments, other frame commands); UC8151/UC8176 (dot-matrix maps).
- No public UC8119 datasheet was found; UltraChip hands it out on request.

**Conclusion:** the open driver drives the types stock drives: 0, 1, 2, 3 and 6. The type comes from the hardware record. Types 2 and 3 differ from type 0 only in the waveform set; types 1 and 6 have their own sequences (§8). **Only type 0 has been seen working on a real clock. Types 1, 2, 3 and 6 are experimental:** checked in the emulator only.

§2 to §7 describe types 0/2/3 unless they name another type.

---

## 2. Pins (types 0/2/3)

Type 1 uses the same pins in the same roles. Type 6 uses them in other roles (§8).

| Signal | Pin | Evidence |
|---|---|---|
| CS (active low, one frame per 9-bit word) | **P1_0** | **[C]** |
| SDA (D/C bit + data, MOSI only) | **P2_3** | **[C]** |
| SCL (idle low) | **P2_4** | **[C]** |
| RST (active low) | **P2_2** | **[C]** |
| P1_1 | output, driven **HIGH** at every reset and never driven low by the type-0 code | **[C]**. Its role is **[?]**: likely the BS1 strap (3-wire SPI select) or a panel enable. It is *not* DC and *not* BUSY. |
| P0_7 | input, no pull | **[C]**. Stock reads it **only for type 6** (BUSY, active low). **On this WF unit it carries BUSY too [live]:** low from DRF while the waveform runs, high when it is done (timings in §6). Stock type 0 ignores it and waits fixed times; the open firmware ends its refresh waits on it (§6, §9). On type 1 another project uses it as BUSY on a real clock (§8), and the open firmware ends its waits on it there too. On types 2 and 3 nobody has measured it **[?]**. |

**Pin configuration.** On every wake-up stock configures P1_1, P1_0, P2_3, P2_4 and P2_2 as `OUTPUT`, driven low, and P0_7 as `INPUT` with no pull. It then pulses reset **[C]**. On a wake from extended sleep the pads are still latched (`PAD_LATCH_EN = 0`) until `periph_init` ends, so the panel sees this pulse only at cold boot; between wakes the pins keep the driven levels they had before sleep **[I: strong]**. All six pins are turned into inputs only once, at boot **[C]**.

**There are no panel power-rail GPIOs [C].**

- P0_1/P0_2 belong to the sensor, not the panel. Stock drives P2_1 HIGH and muxes **P0_1 = PID 9 (I2C_SCL)** and **P0_2 = PID 10 (I2C_SDA)** right before the SHTC3 (`0x70`) measurement. It parks them as low outputs afterwards.
- So P0_1/P0_2 are the **SHTC3 I²C bus**, and P2_1 is probably sensor power **[I]**. The I²C block is re-muxed to P1_2/P1_3 for the RTC.

---

## 3. Bus framing — 3-wire, 9-bit SPI, bit-banged [C]

Types 0, 1, 2 and 3. Type 6 has 9-bit words too, with another clock polarity (§8).

One word:

```
CS=H, d5, CS=L, d5                     ; CS re-framed for EVERY 9-bit word
SDA = dc (0 = command, 1 = data)
SCL=H, d5, SCL=L, d5                   ; 1st clock = D/C bit
repeat 8x, MSB first:
    SDA = bit, d5, SCL=H, d5, SCL=L, d5
d5, CS=H
```

- **Mode:** SPI mode 0. SCL idles low and data is presented before the rising edge.
- **Delay:** `d5` ≈ 5–6 µs, which gives an SCL of roughly 60–70 kHz **[I: timing]**.
- **No read-back:** stock never reads the controller, and it cannot be read: every read opcode in every framing returns zeros **[live]** (§1). The end of a refresh is visible on P0_7 instead (§2, §6).

---

## 4. Command set used (types 0/2/3)

Opcodes are those of the UltraChip UC8119 segment controller (§1) **[I: strong, from the Shelly driver's register map; no datasheet]**. They are not UC8151's: the data opcodes `0x18`/`0x1C`, the 15-byte LUTs `0x20/0x23/0x24/0x25/0x26` and command `0x15` differ. Shelly's names: `03` PFS (refresh mode; `00` clear, `06` normal), `15` VCOM/timing, `23` W→B, `24` B→B, `25` extra, `26` border.

| Cmd | Data | Used in | Presumed meaning |
|---|---|---|---|
| `04` | — | all | PON (power on) **[C bytes / I meaning]** |
| `02` | `03` | all | POF (power off). The `03` data byte is sent by stock **[C]**. |
| `00` | `0B` | full and partial | PSR |
| `01` | `46 46` | full and partial | PWR |
| `03` | `00` (full) / `06` (partial) | | PFS |
| `30` | `02` (full) / `03` or `05` (partial) | | PLL / frame rate |
| `15` | `00 87 01` | partial only | **[?]** |
| `20` `23` `24` `25` `26` | 15 bytes each | see §5 | LUT registers (`20` = VCOM?) |
| `18` | 17 frame bytes + 1 pad byte | all | data plane 1 |
| `1C` | 17 frame bytes + 1 pad byte | full only | data plane 2 |
| `12` | — | all | DRF (display refresh) |

Notes:

- No deep-sleep command (`07 A5`) is ever sent. Between updates the panel only gets POF; the pins stay driven (the release to inputs runs only at boot) **[C]**.
  Our firmware does not send it either. Whether this controller accepts it and keeps its frame/plane RAM across DSLP plus reset is tested by experiment (8) in [`tools/eink-test/README.md`](../tools/eink-test/README.md) (test image flag `DEEP_SLEEP`).
- No BUSY poll exists for types 0/2/3. Every wait is a fixed time (§6) **[C]**.

---

## 5. Waveforms (LUTs) [C]

A waveform set is 90 bytes: 6 slices × 15 bytes. The set depends on the panel type:

| Type | Slices 0–2 (set A) | Slices 3–5 (set B / partial) |
|---|---|---|
| 0 WF | `4a 4a 01`/`8a 8a 01`/`81 81 01` single-frame phases | `86/46` phases |
| 2 W2 | groups with A ≠ B, some repeated twice | `8f/4f/4a/8a` phases |
| 3 W3 | same as W2 | `87/47` phases |

Each slice is 5 groups × 3 bytes. The format below comes from the Holtek HT16E07 datasheet, a related segment controller; UC8119 using it is **[I: strong]**. Each group is `(A, B, repeat)`: phase A, then phase B, repeated `repeat` times. In a phase byte, bits 7:6 are the level (`00` VDL, `01` VDH, `10` 0 V, `11` Hi-Z) and bits 5:0 the frame count. One slice lasts Σ (framesA + framesB) × repeat frames.

Check against the live BUSY times (§6) for our type 0 (WF): every group has A = B and repeat 1, and the levels are only VDH and 0 V. Full pass 1 (slices 0–2) is 82 frames; full pass 2 and the partial (slices 3–5) are 50 frames each. The frame ratio 82/50 = 1.64 matches the measured 2.45 s / 1.5 s = 1.63. Both full passes run at PLL `02` and both give ~30 ms per frame (~33 Hz). The partial runs at PLL `03`, 1.2 s / 50 = 24 ms (~42 Hz). HT16E07 maps PLL `03` to 50 Hz and `07` to 100 Hz. If that holds here, 50 frames take 1.0 s and BUSY adds ~0.2 s of overhead. Which reading is right is **[?]**. Types 2 and 3 total 150/102 and 150/58 frames. The LUT bytes are vendored in `fw/third_party/xiaomi-lywsd02-waveforms/eink_lut.c` (not MIT; see its `LICENSE` and `WHENCE`, and [`licensing.md`](licensing.md)). Without that directory the build extracts them from the user's stock image (`STOCK_IMG`).

Type 1 (LN) has 8 tables of 15 bytes instead, one per register: five for a partial, three for the first pass of a full refresh (§8). They are in the same file. Type 6 (A1) gets no waveform tables from the firmware.

**LUT register assignment [C]:**

| Path | `0x20` | `0x23` | `0x24` | `0x25` | `0x26` |
|---|---|---|---|---|---|
| Set A (full pass 1) | slice 0 | slice 1 | — | — | slice 2 |
| Set B (full pass 2)¹ | slice 3 | slice 4 | — | — | slice 5 |
| Partial | slice 3 | slice 3 | slice 5 | slice 4 | slice 3 |

¹ In set B each LUT is followed by a pause of about 9 ms.

---

## 6. Stock update sequences (types 0/2/3) [C]

### Partial update (the normal per-minute update)

1. `PON`, then wait 100 ms.
2. Render the state into 17 bytes (§7), then send:
   - `00[0B] 01[46 46] 03[06] 30[PLL] 15[00 87 01]`
   - `20[s3] 23[s3] 24[s5] 25[s4] 26[s3]`
3. `18[frame×17, FF]` (**plane 1 only, not inverted, pad `FF`**), then `12`. Stock keeps a copy of the frame (the "shadow").
4. Wait **2.5 s** (the overlay mode waits 0.7 s and **does not send POF**).
5. `02[03]` (POF), wait 100 ms.

`PLL` is 3 by default, otherwise 5.

The controller is not reset between minute updates; it keeps its state since cold boot **[I: strong]**. On these types the open driver resets the panel before every update instead (reset + PON first), which is not stock-equivalent: see the partial-update model below.

### Partial-update model [live]

A partial writes only the new frame (`18`). The waveform for each segment depends on the segment's *old* state as well, and that old state lives in the controller, in its plane-2 / "old data" RAM (`1C`). Experiment (6) toggled segment 41 (`%`) on and off with partials only, after a full refresh of an all-off frame:

| Run | Sequence per partial | Result |
|---|---|---|
| A | stock: no reset, pins kept driven, `18` only | correct at every step |
| B | first open-firmware production: reset + PON, `18` only, pins released after | ON works, **OFF never clears**; the segment stays black until the next full refresh |
| C | reset + PON, `18` only, pins kept driven | same as B (one brief flicker on the 2nd ON) |
| D | no reset, `1C` = previous frame, then `18` | correct (checked on the large "88:88" digits, cells 0–3) |
| E | reset + PON, **`1C` = previous frame**, then `18`, pins released | correct at every step |

Production is now E with the pins kept driven, as in C and in stock, and with one reset per update. That combination has not run on a clock yet: the test image gave two reset pulses before each update in B, C and E. Closest is the run without DSLP in experiment (8) below: reset, `1C` = previous frame, and no `--release` in its commands in [`tools/eink-test/README.md`](../tools/eink-test/README.md), but two pulses there too.

Model that fits all four:

- after each refresh the controller copies new → old **by itself** (A works without ever writing `1C`, and stock never sends `0x50`/N2OCP-style commands);
- a hardware reset **wipes the old plane to 0 (white/off)**. After it, an OFF target sees "old = off, new = off" and is not driven, while an ON target still is. Pins kept or released makes no difference (B = C);
- writing `1C` with the frame actually on the glass restores the right old state (E).

A very faint ghost of a large element ("88") can stay after it turns off. It looks the same in every correct run, so it is ordinary partial-update residue, cleared by the next full refresh.

**Controller deep sleep (`07 A5`) [live]**, experiment (8): full refresh then DSLP; partials with reset + `1C` = previous + DSLP after each, stepping "88  " → blank → "  88" → white. Every step was correct and identical to the same sequence without DSLP. A partial without reset while asleep is refused by the test image, as designed. So DSLP + reset + `1C` = previous works.

So either never reset between partials (stock), or write `1C` = the previously displayed frame before `18` after every reset. Both work on a WF clock. The open driver does the second on types 0, 1, 2 and 3 (on type 1 with the inverted frame and pad `80`), and the first on type 6 (§9).

Polarity: frame bit **1 = black (segment on)** **[live]**, experiment (5) step 1.

### Refresh time, measured on BUSY [live]

P0_7 sampled every 50 ms from DRF (experiment (9), `SAMPLE` flag; full refresh measured once, partial twice (with and without reset, both 1200 ms); 50 ms resolution), against the fixed waits stock and the open driver use:

| Update | P0_7 high (done) after DRF | Fixed wait |
|---|---|---|
| partial (with or without reset) | ~1.2 s | 2.5 s |
| full, pass 1 (LUT A) | ~2.45 s | 4.1 s |
| full, pass 2 (LUT B) | ~1.5 s | 4.1 s |

With the fixed waits the panel was powered (between PON and POF) about twice as long as the waveform needs. On types 0 and 1 the open firmware now sends POF as soon as P0_7 goes high, keeping the fixed time as the ceiling: if P0_7 reads low right after DRF, the wake-up controller is armed for it going high, so the chip sleeps and wakes once at the end of the waveform, no polling. If it already reads high, nothing is armed and POF comes after the fixed time (`docs/behaviour.md` "Refresh wait on BUSY"). Open: run-to-run spread and cold-room times; the ceiling covers a slower waveform.

### Full refresh

1. Reset + `PON`, then wait 100 ms.
2. Pass 1:
   - `00[0B] 01[46 46] 03[00] 30[02]`, then LUT set A.
   - `18`, ~7.6 ms, `[~shadow×17, FF]`
   - `1C`, ~7.6 ms, `[~shadow×17, FF]`
   - `12`
3. Wait 4.0 s + 0.1 s, then `02[03]`. Wait 100 ms.
4. Reset + `PON`, then wait 100 ms.
5. Pass 2:
   - same register block, then LUT set B.
   - `18[shadow×17, 00]`
   - `1C[shadow×17, 00]`
   - `12`
6. Wait 4.1 s, then `02[03]` and wait 100 ms.

The total is about 8.6 s. Pass 1 drives the **inverted** image with LUT A, and pass 2 drives the **true** image with LUT B.

Stock refreshes the *shadow* frame, which is the last partial image. The new content follows as a partial update. The open driver instead full-refreshes the frame it is given.

### Clear (at boot)

1. LUT A, then `18[FF×18]`, `1C[FF×18]`, `12`; wait 4 s, then POF.
2. Reset + PON.
3. LUT B, then `18[00×18]`, `1C[00×18]`, `12` (then wait 4 s and POF, as in step 1).

This is the full sequence applied to an all-zero frame. Pass 1 has no 7.6 ms gaps. → frame bit **1 = segment on** **[I: strong, from clear = all-zero]**.

### Pad byte

The 18th data byte is `FF` in the partial and inverted passes and `00` in the true pass of a full refresh. Experiment (7) **[live]**: a partial with pad `00` instead of `FF`, with and without `1C`, looked the same as with `FF`, including the faint ghost. So the pad has no visible effect on this panel; the driver keeps stock's values. On UC8119-protocol panels bit 7 of this byte is the background electrode: MHO-C401 calls it the "background" segment, and Shelly always sends `0x80` with its inverted polarity. A matching LUT, `26` "border", exists. So this is probably the background byte with bits 6:0 unused. The effect of its bit 7 may only show over many updates, or on a panel whose background is wired **[?]**.

---

## 7. Rendering [C]

**Raw state.** It is the same for every panel type; only the segment map differs. The line numbers in this section are those of types 0/2/3, the maps of types 1 and 6 are in [`eink-segment-map.md`](eink-segment-map.md). The 30-byte state is `S`; every byte starts as 10 (blank). The 13 glyph cells are `S[0..4]`, `S[6..10]` and `S[12..14]`, which become cells 0..12.

**Glyph mapping.** For each cell:

- A glyph ≥ 18 leaves the cell blank.
- Otherwise the mask comes from the font (bit7 = a … bit1 = g). For each lit segment k, take `idx = cellmap[cell][k]` and set `frame[idx>>3] |= 0x80 >> (idx&7)`.
- The frame is sent byte 0 first, MSB first, so **segment index = bit position in the serial stream**.

**Flags** light only when the byte is `== 1`:

| S | Segment(s) | Stock clock-face use |
|---|---|---|
| `0..3` | cells 0–3 | hour/10, hour%10, min/10, min%10. The leading zero **is** shown **[C]**. |
| `9,10` | cells 8, 9 | humidity tens (blank if 0) / units **[C]** |
| `0x0B` | 39, 40 | temperature "1" (hundreds), lit only when T/100.00 == 1 **[C]** |
| `0x0C..0x0E` | cells 10–12 | temperature tens / units / tenths; `0x0C` = '-' for negatives **[C]** |
| `0x0F`, `0x10` | 91, 79 | always 1 → colon dots **[I]** |
| `0x13` | 15 | always 1 except "L" → temperature decimal point **[I: strong]** |
| `0x19` | 41 | always 1 with humidity → '%' **[I]** |
| `0x1B` / `0x1C` | 29 / 19 | °F / °C **[C]** |
| `0x14` | 113 (value 0), 113+107 (value 1), none (10) | **battery**. The icon (one segment) shows **only when the battery is low**: Vbat ≤ 2570 mV over at least 6 samples **[C]**, the unit **[I]**. |
| `0x15` | 92 | link icon, lit while connected **[I]** |
| `0x1D` | value 0: 20,21,30,31 · 1: 20,21,27 · 2: 21,24,27 · 3: 20,21,31 · 4: all six · 10: none | **comfort face**: 0 if 19.00 ≤ T < 27.10 °C and 20 ≤ RH < 86, otherwise 2. Values 1 and 3 come only from the BLE overlay mode **[C]**. |
| `4`, `6..8` (cells 4–7), `5` (5, 124), `0x11` (42), `0x12` (56), `0x16` (85), `0x17` (87), `0x18` (61), `0x1A` (86) | | Written only by the BLE "overlay" mode. Screen position **[?]**. |

**Unused segments:** 0–4, 60, 62, 64, 67, 69, 71 and 127–135 are never lit by stock **[C]**.

**Temperature** is `int16` in **0.01 °C** (the SHTC3 formula: `raw·17500/65535 − 4500`) **[C]**.

- **°F:** `T·18/10 + 3200`.
- **Below −9.90:** only "L" is shown in cell 12; the decimal point and units are off.
- **Rounding:** tenths are **truncated**.

---

Panel FPC marking: **`DEP0192 R…`** on our `EINK: WF` unit and on a photographed `EINK: LN` unit. The `DEP` prefix suggests a DKE-family part, but that is unconfirmed. The same marking does not mean the same wiring: stock uses another segment map for LN (§8).

## 8. Panel types 1 (LN) and 6 (A1)

Words, resets and timer waits below are what stock puts on the pins in the emulator, and the open driver gives the same trace **[E]**, on LN with the three differences in §9. **No LN or A1 clock has run the open driver.** What a command means is **[I]**.

Common to both:

- Stock does not reset the controller between updates. As on type 0 (§2), the pulse it gives at every wake-up is hidden by the pad latch **[I: strong]**.
- So the controller has to keep the old image by itself, as in run A of §6. On A1 that is an assumption **[I]**. On LN the battery saver project reports it from a real clock, and also that the image can get lost (see below). Our driver relies on it on A1 only.

### Type 1, LN

Same pins, bus and framing as type 0 (§2, §3). Stock does not read BUSY. On the wire **0 = black [I]** and the pad byte is `80`; `~frame` is the inverted frame.

**Partial:**

1. `04` (PON), wait 100 ms.
2. The partial block:
   - `00[0F] 01[46 46] 03[06] 15[00 87 00] 30[07]` (`15` comes before `30`, the other way round than on type 0)
   - LUTs `20 23 24 25 26`, a table of its own for each
   - `18[~frame×17, 80]`, then `12`
3. Wait 1.5 s.
4. `02[03]` (POF), wait 100 ms.

**Full refresh:** two passes without a power-down between them.

1. Reset, `04`, wait 100 ms.
2. Pass 1:
   - `00[0F] 01[46 46] 03[00] 30[05] 30[07]` (`30` is written twice)
   - LUTs `20 23 26` of the full set
   - `18[~frame×17, 80]`, `1C[~frame×17, 80]`, then `12`
3. Wait 3.5 s.
4. Pass 2: the partial block again, `00` to `12`. No POF, reset or PON before it.
5. Wait **100 ms**, `02[03]`, wait 100 ms.

The total is about 3.8 s. POF follows the second `12` after 100 ms, although the same block takes about 1.2 to 1.3 s (see below). [lywsd02-dialog-battery-saver](https://github.com/Rain92/lywsd02-dialog-battery-saver) reports from a real LN clock that the busy controller ignores that POF. Stock marks the picture as changed when it starts a full refresh, so its next one-second tick draws the picture once more, and the POF of that partial comes in time **[C]**.

**Reported by the same project from an LN clock** (its `TECHNICAL.md` and `da14585/hooks.c`):

- P0_7 is BUSY here too, low = busy, and switching the panel off as soon as it goes high works. We found no measured times in it: its simulation uses 1.2 s for a partial, an estimate from the frame count in its code gives 1.3 s for stock's table, and for the full block the code starts to look at BUSY after 2.9 s.
- With stock at 2.3 V the controller made one more update, then ignored all others, also for two minutes at 3 V again, until the reset of the next full refresh. With a reset, PON and `1C[~previous frame, 80]` before every update all pictures were right down to 2.1 V.
- Once, after a gap in the supply that the clock slept through, the controller had lost the old image: then segments turn off, but none turns on until the next full refresh.
- One full block with the new frame, then POF, is enough for a full refresh.

Stock has a second set of partial tables for the faster updates it makes while connected. The open driver does not use it, and it is not in this repository.

### Type 6, A1

Another controller on the same pads, in other roles:

| Signal | Pin |
|---|---|
| CS (active low, one frame per 9-bit word) | P2_2 |
| SDA | P1_0 |
| SCL (idle **high**) | P1_1 |
| RST (active low) | P2_4 |
| BUSY (input, no pull, low = busy) | P0_7 |
| not used, held low | P2_3 |

- **Framing:** 9-bit words, D/C bit first, then 8 bits MSB first, sampled on the rising edge of SCL. No delays between the edges.
- **Parameters are command words.** Only the image is sent as data.
- **Image:** 15 bytes (120 lines), line k = bit `1 << (k & 7)` of byte `k >> 3`, **1 = black [I]**. One data byte `00` follows.

Building blocks:

| Block | Words |
|---|---|
| reset | RST, CS and SCL high, ~1 ms, RST low, ~1 ms, RST high |
| T (waveform temperature) | `7B 81 E4 E7 0E`. Stock sends the set for 25 °C, whatever the temperature |
| init | `2B`, ~10 ms, `A7`, ~10 ms, `E0`, T |
| settings, partial | `82 80 00 C0 80 80 62`, T |
| settings, full | `82 30 40 B0 C0 90 64`, T |
| transfer | BUSY high, `AC 2B`, BUSY high, `40 A9 A8`, image, `AB AA AF`, ~30 ms |
| power-down | `AE 28 AD` |

**Partial:** init, wait 100 ms, settings (partial), transfer, wait 1.5 s, power-down, wait 100 ms.

**Full refresh:** reset, init, wait 100 ms, settings (full), transfer, wait 2.0 s, power-down. Then at once, without another init: settings (partial), transfer, wait 1.5 s, power-down, wait 100 ms. The total is about 3.8 s.

Before a transfer stock polls BUSY without a limit. Before a power-down it looks once and leaves the power-down out if BUSY is low. The open driver does both differently (§9).

At boot stock also clears the panel, with the settings `82 68 50 E8 D0 A8 65`. The open driver never sends these.

---

## 9. Open driver (`fw/drivers/eink/`)

What it does on each panel type:

| | 0 WF | 2 W2, 3 W3 | 1 LN | 6 A1 |
|---|---|---|---|---|
| seen on a real clock | yes | **no** | **no** | **no** |
| segment map | WF | WF | own | own |
| waveforms | own set | own set each | own tables | none sent |
| sequence | stock's (§6), plus a reset and `1C[prev]` | as WF | stock's (§8), plus a reset and `1C[~prev]`; a full without pass 2 | stock's (§8) |
| reset | before every update | before every update | before every update | at boot and before a full refresh |
| pins between updates | driven, as stock | driven, as stock | driven, as stock | driven, as stock |
| first update after boot | what the caller asks for | what the caller asks for | always a full refresh | always a full refresh |
| refresh wait, partial | until BUSY goes high, at most 2.5 s | 2.5 s | until BUSY goes high, at most 1.5 s | 1.5 s, then BUSY must be high |
| refresh wait, full (pass 1 / 2) | until BUSY goes high, at most 4.1 s each | 4.1 s each | until BUSY goes high, at most 3.5 s (one pass) | 2.0 s / 1.5 s, then BUSY must be high |

**Early end of the refresh wait: WF and LN.** BUSY was measured on a WF clock (§6), and the battery saver uses it on an LN clock (§8). It looks at the line only near the end of the expected time, while our driver trusts it from the start of the refresh, as on WF. If BUSY already reads high right after `12`, the driver does not wait for it: the wait takes the longest time in the table. On W2 and W3 it has not been measured, so the driver does not read it there and keeps stock's fixed waits.

**A1 is not reset between updates**, because no way is known to give it its old image back. LN is, unlike in stock, because without a reset its controller gets stuck on weak cells (§8).

**On LN and A1 the driver tracks whether the last job reached its end.** After boot, or after a job that did not, the next job is a full refresh, whatever the caller asked for.

**BUSY on A1.** The driver needs BUSY high at two places before each image and before each power-down. While it is low, the driver tries again every 50 ms, 60 times at most (3 s) at each place. Then it gives the job up **without a power-down** (`eink_job_gave_up()`; DIAG counts it), and the next job is a full refresh, which starts with a reset. Stock would wait forever before an image, and would skip the power-down after one look.

Files:

| File | Role |
|---|---|
| `tools/extract_tables.py` | `python3 -I tools/extract_tables.py stock/chameleon_plus_wf.img <out_dir>`. Checks the image's SHA-256 and that no segment is claimed twice, and writes `eink_lut.c` (waveforms of types 0, 1, 2 and 3, linked into the build) and `eink_stock_ref.c` (stock font/map/icons, used only by `make eink-check` to verify the font and the WF map in the hand-authored `eink_font.c`). |
| `eink_font.c` | Font and the three segment maps (WF, LN, A1). `tools/emu/test_eink_diff.py` compares the frames of every type with stock's. |
| `eink.h/.c` | Exposes `eink_state_t` → `eink_state_to_raw()` → `eink_raw_render()`. Driver: `eink_init()`, the non-blocking `eink_job_start()/eink_job_step()`, blocking `eink_update()/eink_clear()` and `eink_power_off()`. Refresh policy: `eink_policy_*`. |
| `test/test_render.c` | Host test. It covers expected frames hand-derived from the stock tables (12:34 / 20.1 °C / 58 %, −5.2 °C, °F, 100 °C, "L", 5 %, and the all-segments pattern = 116 segments). A GPIO stub decodes the 9-bit bus and checks the exact command and data sequence and timing (waits, busy-waits, reset pulses) of partial and full updates on every panel type, and A1 with BUSY late or stuck low. It also tests the policy. |

Build check (docker `lywsd02-build`): `arm-none-eabi-gcc -mcpu=cortex-m0 -mthumb -Os -Wall -Wextra -c -I/work/fw/include` produces no warnings for `eink.c` and `eink_font.c`. Host test: `make -C fw eink-test` → `all e-ink tests passed`; stock-equality check: `make -C fw eink-check`.

**Deliberate deviations from stock:**

- Humidity is clamped to 99 (stock renders 100 as blank+'0').
- A full refresh uses the given frame, not the shadow.
- Types 0/2/3: reset + PON is done inside the partial job (stock does not reset between partials, §6).
- Types 0 and 1: the refresh wait after DRF ends when BUSY (P0_7) goes high (wake-up controller, app side), with stock's fixed waits as the ceiling (2.5 s / 4.1 s, LN 1.5 s / 3.5 s); `eink_job_wait_on_busy()` says when a wait may end early (WF and LN, BUSY low at DRF).
- Types 0/2/3: because of that reset, every partial first writes `1C[prev×17, FF]`, the frame the driver last sent to the panel, before `18[frame×17, FF]` (§6, partial-update model, variant E). `eink_job_t.prev` lives with the job in retention RAM, starts as all-off at cold boot, and is updated right after each partial's DRF and after a full refresh's second DRF.
- Type 1: a reset before every partial, with `1C[~prev×17, 80]` before `18`, and a full refresh without the second pass (§8, as in [lywsd02-dialog-battery-saver](https://github.com/Rain92/lywsd02-dialog-battery-saver)).
- Type 6: the bounded BUSY wait described above.

---

## 10. Remaining unknowns and the live test that resolves each

| Unknown | Live test |
|---|---|
| ~~Screen positions of cells 4–7 and flags 5, 0x11, 0x12, 0x16–0x18, 0x1A; battery outline vs fill~~ | **Resolved [live]:** experiment (5), table in [`eink-segment-map.md`](eink-segment-map.md). Face values too (eink-segment-map.md, comfort face). |
| ~~Polarity (bit 1 = black)~~ | **Resolved [live]:** bit 1 = black, experiment (5) step 1 (§6). |
| P1_1 role (BS1 vs enable) | Probe P1_1 with a meter during sleep, or drive it low on a dev unit and see whether the bus still works. |
| ~~Whether P0_7 carries type-0 BUSY~~ | **Resolved [live]:** yes, low during the waveform (§2, §6). Open: run-to-run spread and temperature dependence of the times. |
| Actual bus speed and delays on hardware | A logic analyser on P1_0/P2_3/P2_4 during a stock minute update. This also validates the whole command trace in §6 against `test_render.c`. |
| Whether LN, W2, W3 and A1 panels show the right picture | A clock with that panel: see [`install.md`](install.md#if-your-display-is-not-wf). Watch for segments that turn on but never off (the old image was lost; on LN the opposite: old segments go, new ones do not appear), an inverted or faint picture, and missing segments. |
| BUSY on W2 and W3, and on LN with our driver (DIAG bytes 28..33); refresh times of A1 | P0_7 sampled during a refresh on such a clock. On W2 and W3 the `SAMPLE` flag of the e-ink test image does it (as in experiment (9)); that image refuses test jobs on LN and A1. |
| ~~Exact controller part~~ (type 0) | **Mostly resolved [I: strong]:** UltraChip UC8119(C) or compatible (§1). To confirm: the COG chip marking under a microscope, or the datasheet from UltraChip. Open: the exact bits of `0x15` (VCOM/timing) and `0x03`, and the PLL → frame-rate map. |
| ~~Pad-byte meaning~~ | **Resolved [live]:** no visible effect, experiment (7) (§6, pad byte). |
| ~~How a partial knows the old state~~ | **Resolved [live]:** the controller keeps it and updates it itself; a reset wipes it (§6, partial-update model). |
