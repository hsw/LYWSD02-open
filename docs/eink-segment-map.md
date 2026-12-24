# LYWSD02 e-ink — segment map (state → glyphs → panel lines → glass)

The panel has 136 segment lines, one bit each in a 17-byte frame (`frame[i >> 3] & (0x80 >> (i & 7))`, bit 1 = black). This file maps them to what you see on the glass. The wire protocol, waveforms and update sequences are in [`eink-controller.md`](eink-controller.md). The open driver carries the tables in [`fw/drivers/eink/eink_font.c`](../fw/drivers/eink/eink_font.c), and `make -C fw eink-check` verifies them against the stock image.

How each fact is known:

- **[C]** confirmed;
- **[L1]** lit on its own on hardware and identified by eye (experiment (5) of [`tools/eink-test/README.md`](../tools/eink-test/README.md), 2026-12-19);
- **[L]** seen on hardware as part of a group: digits shown in a cell, the clock face, or a photo with all lines on, not line by line.

Every one of the 136 lines has been seen on hardware, lit alone or as a segment of a digit cell.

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
