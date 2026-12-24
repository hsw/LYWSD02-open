/* Placeholder e-ink waveform tables for host fuzzing (the real ones are generated from
 * the stock image at build time and never stored in the tree). Content is irrelevant
 * to the harness: only the shape matters. */
#include "eink_tables.h"

const uint8_t eink_lut_panel_type[EINK_N_LUT_SETS] = { 0, 2, 3 };
const uint8_t eink_lut[EINK_N_LUT_SETS][EINK_LUT_SLICES][EINK_LUT_LEN];
const uint8_t eink_lut_ln[EINK_N_LUT_LN][EINK_LUT_LEN];
