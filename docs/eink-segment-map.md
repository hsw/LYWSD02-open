# LYWSD02 e-ink — segment map (state → glyphs → panel lines → glass)

The panel has 136 segment lines, one bit each in a 17-byte frame (`frame[i >> 3] & (0x80 >> (i & 7))`, bit 1 = black). This file maps them to what you see on the glass. **The line numbers in all sections but the last are those of panel type WF.** W2 and W3 use the same map; LN and A1 have their own, in the last section. The wire protocol, waveforms and update sequences are in [`eink-controller.md`](eink-controller.md). The open driver carries the tables in [`fw/drivers/eink/eink_font.c`](../fw/drivers/eink/eink_font.c), and `make -C fw eink-check` verifies the font and the WF map against the stock image. `tools/emu/test_eink_diff.py` compares whole frames with stock's for every panel type.

How each fact is known:

- **[C]** confirmed;
- **[L1]** lit on its own on hardware and identified by eye (experiment (5) of [`tools/eink-test/README.md`](../tools/eink-test/README.md), 2026-12-19);
- **[L]** seen on hardware as part of a group: digits shown in a cell, the clock face, or a photo with all lines on, not line by line;
- **[E]** the open driver and stock light the same lines in the emulator, checked for each state byte in turn. Not seen on glass.

On a WF panel every one of the 136 lines has been seen on hardware, lit alone or as a segment of a digit cell.

The glass is a generic Xiaomi segment panel. Besides the clock it carries fields this clock never shows: a lower-left "1888" field, `PM2.5`, `TDS` and a small digit with a dot and `%` beside the minutes.

## Render pipeline [C]

```
clock (h, m), temperature, humidity, battery, BLE, unit, comfort
   │  eink_state_to_raw
   ▼
30-byte state: digit cells hold a glyph value, flag bytes light their lines when == 1
   │  eink_raw_render: font + cell map + icon map
   ▼
17-byte frame (136 lines)  ──▶  controller plane 0x18 (and 0x1C), see eink-controller.md §6
```

## 30-byte state layout [C]

Names are the `EINK_S_*` constants in [`fw/drivers/eink/eink.h`](../fw/drivers/eink/eink.h). "Face" means the stock clock face uses it; "overlay" means only stock's BLE overlay mode can set it. "Ours" is what the open firmware's clock face uses it for (`docs/behaviour.md`, Display).

| Byte | Kind | Use | Lines | Glass | Known |
|---|---|---|---|---|---|
| `0x00`–`0x03` | cells 0–3 | face: clock `H H : M M` | cell table | large clock digits | [L] 12:34 → 98:76 |
| `0x04` | cell 4 | overlay; ours: boot-guard hint digit | 57 54 47 45 46 53 51 | small digit right of the minutes | [L] digit shown |
| `0x05` | flag | overlay | 5, 124 | leading `1` of the lower-left "1888" (5 lower half, 124 upper half) | [L1] |
| `0x06`–`0x08` | cells 5–7 | overlay; ours with `BATT_PCT=1`: battery %, right-aligned (100 = `100` in the cells, flag 0x05 unused) | cell table | lower-left "888", left to right | [L] digits shown |
| `0x09`–`0x0A` | cells 8–9 | face: humidity | cell table | humidity digits | [L] clock face |
| `0x0B` | flag | face: temperature ≥ 100 | 39, 40 | leading `1` of the temperature (39 lower half, 40 upper half) | [L1] |
| `0x0C`–`0x0E` | cells 10–12 | face: temperature tens (or `-`), units, tenths | cell table | temperature digits | [L] clock face |
| `0x0F`, `0x10` | flags | face: always on | 91, 79 | clock colon dots | [L] clock face |
| `0x11` | flag | overlay | 42 | third colon dot, below 91/79 | [L1] |
| `0x12` | flag | overlay | 56 | small dot beside cell 4 | [L1] |
| `0x13` | flag | face: always on | 15 | temperature decimal point | [L1] |
| `0x14` | tri-state | face: battery. 0 = outline (stock: battery ≤ 2570 mV), 1 = outline + fill, 10 = off | 113 outline, 107 fill | battery icon | [L1] |
| `0x15` | flag | face: BLE icon (inferred: connected) | 92 | BLE icon | [L1] |
| `0x16` | flag | overlay | 85 | `TDS` | [L1] |
| `0x17` | flag | overlay | 87 | `PM2.5` | [L1] |
| `0x18` | flag | overlay | 61 | small `%` above cell 4 | [L1] |
| `0x19` | flag | face: always on | 41 | humidity `%` | [L1] |
| `0x1A` | flag | overlay; ours with `BATT_PCT=1`: battery `%` | 86 | `%` before `TDS` | [L1] |
| `0x1B` / `0x1C` | flags | face: unit | 29 / 19 | °F / °C | [L1] |
| `0x1D` | 0–4, 10 = off | face: comfort | see the face table | comfort face | [L1] |

**Not connected [L1]:** lines 0–4, 60, 62, 64, 67, 69, 71 and 127–135 (20 lines) light nothing. That leaves 116 lines used.

## Font: glyph value → 7-segment mask [C]

Bit 7 = a … bit 1 = g, bit 0 unused (a top, b upper right, c lower right, d bottom, e lower left, f upper left, g middle).

| Value | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 11 | 12 | 13 | 14 | 15 | 16 | 17 |
|--|--|--|--|--|--|--|--|--|--|--|--|--|--|--|--|--|--|--|
| Hex | fc | 60 | da | f2 | 66 | b6 | be | e0 | fe | f6 | 00 | 1c | 6e | 02 | 9c | 8e | b6 | 1e |
| Glyph | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | blank | L | H | − | C | F | S | t |

The clock face uses 0–9, blank, `−` (negative temperatures) and `L` (written to the tenths cell, `eink.c:88`). °C/°F are icons (`0x1B`/`0x1C`), not the `C`/`F` glyphs.

## Cell map: cell × segment → line [C]

| Cell | a | b | c | d | e | f | g | Glass |
|--|--|--|--|--|--|--|--|--|
| 0 | 112 | 99 | 88 | 106 | 125 | 126 | 114 | hour tens |
| 1 | 109 | 97 | 77 | 83 | 84 | 98 | 82 | hour units |
| 2 | 110 | 95 | 74 | 43 | 78 | 96 | 80 | minute tens |
| 3 | 111 | 93 | 63 | 44 | 73 | 94 | 81 | minute units |
| 4 | 57 | 54 | 47 | 45 | 46 | 53 | 51 | small digit right of the minutes |
| 5 | 120 | 118 | 119 | 6 | 123 | 122 | 121 | lower-left "888", 1st |
| 6 | 108 | 104 | 105 | 7 | 117 | 115 | 116 | lower-left "888", 2nd |
| 7 | 89 | 90 | 101 | 8 | 103 | 102 | 100 | lower-left "888", 3rd |
| 8 | 70 | 66 | 65 | 68 | 75 | 76 | 72 | humidity tens |
| 9 | 52 | 49 | 48 | 55 | 58 | 59 | 50 | humidity units |
| 10 | 37 | 36 | 11 | 10 | 9 | 38 | 25 | temperature tens (or `−`) |
| 11 | 34 | 33 | 14 | 13 | 12 | 35 | 22 | temperature units |
| 12 | 28 | 26 | 18 | 17 | 16 | 32 | 23 | temperature tenths |

The cell positions are [L]: cells 0–3 from 12:34 → 98:76, cells 4–7 by showing the digits 4/5/6/7, cells 8–12 from the clock face. The lines inside a cell were not lit one by one.

## Comfort face (`0x1D`) [C] [L1]

Lines: 20 = mouth `_` under the nose, 21 = brackets `( )`, 24 = nose `^`, 27 = eyes `- -`, 30 = eyes `/ \`, 31 = eyes `\ /` (30 and 31 together form `^ ^`).

| Value | Lines | Glass |
|---|---|---|
| 0 | 20, 21, 30, 31 | `( ^ _ ^ )` comfortable |
| 1 | 20, 21, 27 | `( - _ - )` |
| 2 | 21, 24, 27 | `( - ^ - )` uncomfortable |
| 3 | 20, 21, 31 | `( \ _ / )` |
| 4 | 20, 21, 24, 27, 30, 31 | all six |
| 10 | — | off |


## Screen layout

From this photo with all lines on:

![The panel with all segment lines on](images/panel-all-segments.jpg)

```
 ┌──────────────────────────────────────────────────────────┐
 │   8 8   ⁝   8 8          battery                           │
 │   (cells 0-1, three dots, cells 2-3)   BLE                │
 │                                         %   (0x18)         │
 │                                         .   (0x12)         │
 │                                         8   (cell 4)       │
 │  1888 %TDS     88 %      188.8 °F    ( face )              │
 │       PM2.5                    °C                          │
 └──────────────────────────────────────────────────────────┘
```

- Top: the large clock with three dots between hours and minutes; the clock face lights the upper two (91, 79), the lowest (42) is overlay only. On the right edge, top to bottom: battery, BLE, then the overlay-only small `%`, dot and digit.
- Bottom, left to right: the overlay-only "1888" with `%TDS` and `PM2.5`; humidity `88%`; temperature `188.8` with °F above °C; the comfort face in parentheses.

## Panel types LN and A1 [E]

**Nobody has seen these two maps on glass.** They give the same frames as stock in the emulator, so a line number is as good as stock's. What a line shows on the glass is an assumption: the state bytes have the same meaning on every panel type, and we assume that W2, W3, LN and A1 clocks have the same glass as WF. If you have such a clock, [`install.md`](install.md#if-your-display-is-not-wf) says what to look for.

A frame in the driver has the same format for every type (line k = `0x80 >> (k & 7)` of byte `k >> 3`, 1 = black). On the wire LN gets it inverted, and A1 gets 15 bytes with the bits of each byte in reverse order ([`eink-controller.md`](eink-controller.md) §8). The state layout and the font are those above. One difference: for glyph 17 stock shows `H` on A1, the open driver `t`. The clock face never uses it.

### Cells, LN

| Cell | a | b | c | d | e | f | g | Element |
|--|--|--|--|--|--|--|--|--|
| 0 | 113 | 111 | 110 | 85 | 86 | 114 | 112 | hour tens |
| 1 | 107 | 105 | 104 | 84 | 108 | 109 | 106 | hour units |
| 2 | 100 | 98 | 97 | 48 | 102 | 101 | 99 | minute tens |
| 3 | 94 | 92 | 88 | 47 | 96 | 95 | 93 | minute units |
| 4 | 69 | 68 | 65 | 64 | 66 | 70 | 67 | small digit right of the minutes |
| 5 | 78 | 76 | 0 | 82 | 81 | 79 | 77 | lower-left "888", 1st |
| 6 | 74 | 63 | 3 | 2 | 1 | 75 | 73 | lower-left "888", 2nd |
| 7 | 61 | 59 | 6 | 5 | 4 | 62 | 60 | lower-left "888", 3rd |
| 8 | 55 | 53 | 11 | 10 | 9 | 56 | 54 | humidity tens |
| 9 | 51 | 49 | 14 | 13 | 12 | 52 | 50 | humidity units |
| 10 | 45 | 43 | 19 | 18 | 17 | 46 | 44 | temperature tens (or `−`) |
| 11 | 41 | 39 | 22 | 21 | 20 | 42 | 40 | temperature units |
| 12 | 37 | 35 | 26 | 25 | 24 | 38 | 36 | temperature tenths |

### Cells, A1

| Cell | a | b | c | d | e | f | g | Element |
|--|--|--|--|--|--|--|--|--|
| 0 | 48 | 51 | 52 | 50 | 47 | 46 | 49 | hour tens |
| 1 | 55 | 58 | 59 | 57 | 54 | 53 | 56 | hour units |
| 2 | 65 | 68 | 69 | 67 | 64 | 63 | 66 | minute tens |
| 3 | 72 | 75 | 76 | 74 | 71 | 70 | 73 | minute units |
| 4 | 79 | 82 | 83 | 81 | 78 | 77 | 80 | small digit right of the minutes |
| 5 | 92 | 95 | 96 | 94 | 91 | 90 | 93 | lower-left "888", 1st |
| 6 | 99 | 102 | 103 | 101 | 98 | 97 | 100 | lower-left "888", 2nd |
| 7 | 106 | 109 | 110 | 108 | 105 | 104 | 107 | lower-left "888", 3rd |
| 8 | 2 | 5 | 6 | 4 | 1 | 0 | 3 | humidity tens |
| 9 | 9 | 12 | 13 | 11 | 8 | 7 | 10 | humidity units |
| 10 | 18 | 21 | 22 | 20 | 17 | 16 | 19 | temperature tens (or `−`) |
| 11 | 25 | 28 | 29 | 27 | 24 | 23 | 26 | temperature units |
| 12 | 33 | 36 | 37 | 35 | 32 | 31 | 34 | temperature tenths |

### Flags and icons

| Byte | LN | A1 | Element |
|---|---|---|---|
| `0x05` | 80 | 89 | leading `1` of the lower-left "1888" |
| `0x0B` | 16 | 15 | leading `1` of the temperature |
| `0x0F` | 103 (one line for both) | 60 | clock colon |
| `0x10` | 103 (one line for both) | 61 | clock colon |
| `0x11` | 83 | 62 | third colon dot |
| `0x12` | 71 | 85 | small dot beside cell 4 |
| `0x13` | 23 | 30 | temperature decimal point |
| `0x14` | 91 outline, 90 fill | 86 outline, 87 fill | battery icon |
| `0x15` | 89 | 88 | BLE icon |
| `0x16` | 57, only while `0x1A` is 1 too | 113 | `TDS` |
| `0x17` | 7 | 112 | `PM2.5` |
| `0x18` | 72 | 84 | small `%` above cell 4 |
| `0x19` | 15 | 14 | humidity `%` |
| `0x1A` | 58 | 111 | `%` before `TDS` |
| `0x1B` | 34 | 39 | °F |
| `0x1C` | 27 | 38 | °C |

### Comfort face (`0x1D`)

| Value | LN | A1 |
|---|---|---|
| 0 | 28, 29, 32, 33 | 40, 41, 44, 45 |
| 1 | 28, 29, 31 | 40, 41, 43 |
| 2 | 28, 30, 31 | 40, 42, 43 |
| 3 | 28, 29, 32 | 40, 41, 44 |
| 4 | 28, 29, 30, 31, 32, 33 | 40, 41, 42, 43, 44, 45 |

Lines that stock never lights: LN 8, 87 and 115–135; A1 114–135 (it has 120 lines).
