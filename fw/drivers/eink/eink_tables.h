/* Segment tables of the LYWSD02 segment e-ink panel (declarations only).
 *
 *   eink_font.c   hand-authored: 7-segment glyphs, segment map of each panel layout
 *   eink_lut.c    waveform sets, vendored in fw/third_party/xiaomi-lywsd02-waveforms
 *                 (not MIT, see its LICENSE/WHENCE), or extracted from the stock image
 *                 by tools/extract_tables.py (see fw/README.md "Vendor material") */
#ifndef EINK_TABLES_H
#define EINK_TABLES_H

#include <stdint.h>

#include "eink.h"

#define EINK_N_GLYPHS      18
#define EINK_N_CELLS       13
#define EINK_N_ICONS       15
#define EINK_LUT_LEN       15
#define EINK_LUT_SLICES    6
#define EINK_N_LUT_SETS    3
#define EINK_N_LUT_LN      8

/* Segment map of one panel layout: which line drives which element of the glass. */
typedef struct {
    uint8_t     cell[EINK_N_CELLS][7];   /* display segments a..g of each digit cell */
    uint8_t     icon[EINK_N_ICONS][2];   /* on/off icons, 1 or 2 segments (0xFF = none) */
    uint8_t     batt_outline;            /* lit for "low" and for "both" */
    uint8_t     batt_fill;               /* lit for "both" only */
    uint8_t     face[5][6];              /* comfort face 0..4, 0xFF-terminated per row */
    bool        flag16_needs_1a;         /* EINK_S_FLAG16 shows only while EINK_S_FLAG1A is 1 */
} eink_map_t;

extern const uint8_t eink_font[EINK_N_GLYPHS];
extern const uint8_t eink_icon_state_idx[EINK_N_ICONS];   /* state byte of icon[i], every map */
/* The map of a panel type: LN and A1 have their own, all others get the WF map (W2 and W3
 * share it). Also works for types that eink_init() rejects. */
const eink_map_t *eink_panel_map(eink_panel_t panel);
/* eink_raw_render() with an explicit map */
void eink_map_render(const eink_map_t *map, const uint8_t raw[EINK_STATE_BYTES],
                     uint8_t frame[EINK_FRAME_BYTES]);

extern const uint8_t eink_lut_panel_type[EINK_N_LUT_SETS];
extern const uint8_t eink_lut[EINK_N_LUT_SETS][EINK_LUT_SLICES][EINK_LUT_LEN];
/* LN: 0..4 = registers 20 23 24 25 26 of a partial, 5..7 = 20 23 26 of a full's first pass */
extern const uint8_t eink_lut_ln[EINK_N_LUT_LN][EINK_LUT_LEN];

#endif
