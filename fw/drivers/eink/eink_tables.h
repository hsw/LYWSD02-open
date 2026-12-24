/* Segment tables of the LYWSD02 segment e-ink panel (declarations only).
 *
 *   eink_font.c   hand-authored: 7-segment glyphs, panel wiring, icon segments
 *   eink_lut.c    waveform sets, vendored in fw/third_party/xiaomi-lywsd02-waveforms
 *                 (not MIT, see its LICENSE/WHENCE), or extracted from the stock image
 *                 by tools/extract_tables.py (see fw/README.md "Publishing") */
#ifndef EINK_TABLES_H
#define EINK_TABLES_H

#include <stdint.h>

#define EINK_N_GLYPHS      18
#define EINK_N_CELLS       13
#define EINK_N_ICONS       15
#define EINK_LUT_LEN       15
#define EINK_LUT_SLICES    6
#define EINK_N_LUT_SETS    3

/* simple on/off icon: state byte index -> 1 or 2 segment indices (0xFF = none) */
typedef struct { uint8_t state_idx; uint8_t seg[2]; } eink_icon_t;

extern const uint8_t eink_font[EINK_N_GLYPHS];
extern const uint8_t eink_cell_seg[EINK_N_CELLS][7];
extern const eink_icon_t eink_icons[EINK_N_ICONS];
extern const uint8_t eink_batt_seg_outline;
extern const uint8_t eink_batt_seg_fill;
extern const uint8_t eink_face_seg[5][6]; /* 0xFF-terminated per row */
extern const uint8_t eink_lut_panel_type[EINK_N_LUT_SETS];
extern const uint8_t eink_lut[EINK_N_LUT_SETS][EINK_LUT_SLICES][EINK_LUT_LEN];

#endif
