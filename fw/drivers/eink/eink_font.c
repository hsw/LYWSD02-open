/* LYWSD02 segment e-ink panel: glyph encodings and segment wiring.
 *
 * Plain 7-segment encoding, plus the wiring of each panel layout: which of the 136
 * segment lines drives which display segment (docs/eink-segment-map.md).  "make -C fw
 * eink-check" compares the font and the WF map with a stock image;
 * tools/emu/test_eink_diff.py compares rendered frames with stock's, per panel type.
 *
 * Panel frame: segment k is bit (0x80 >> (k & 7)) of frame byte (k >> 3). */
#include "eink.h"
#include "eink_tables.h"

/* ---- 7-segment glyphs --------------------------------------------------------
 *        aaa
 *       f   b       one byte per glyph, bit 7 = a ... bit 1 = g, bit 0 unused
 *        ggg
 *       e   c
 *        ddd
 */
#define SEG_A 0x80
#define SEG_B 0x40
#define SEG_C 0x20
#define SEG_D 0x10
#define SEG_E 0x08
#define SEG_F 0x04
#define SEG_G 0x02

const uint8_t eink_font[EINK_N_GLYPHS] = {
    SEG_A | SEG_B | SEG_C | SEG_D | SEG_E | SEG_F,           /*  0 '0' */
    SEG_B | SEG_C,                                           /*  1 '1' */
    SEG_A | SEG_B | SEG_D | SEG_E | SEG_G,                   /*  2 '2' */
    SEG_A | SEG_B | SEG_C | SEG_D | SEG_G,                   /*  3 '3' */
    SEG_B | SEG_C | SEG_F | SEG_G,                           /*  4 '4' */
    SEG_A | SEG_C | SEG_D | SEG_F | SEG_G,                   /*  5 '5' */
    SEG_A | SEG_C | SEG_D | SEG_E | SEG_F | SEG_G,           /*  6 '6' */
    SEG_A | SEG_B | SEG_C,                                   /*  7 '7' */
    SEG_A | SEG_B | SEG_C | SEG_D | SEG_E | SEG_F | SEG_G,   /*  8 '8' */
    SEG_A | SEG_B | SEG_C | SEG_D | SEG_F | SEG_G,           /*  9 '9' */
    0,                                                       /* 10 blank */
    SEG_D | SEG_E | SEG_F,                                   /* 11 'L' */
    SEG_B | SEG_C | SEG_E | SEG_F | SEG_G,                   /* 12 'H' */
    SEG_G,                                                   /* 13 '-' */
    SEG_A | SEG_D | SEG_E | SEG_F,                           /* 14 'C' */
    SEG_A | SEG_E | SEG_F | SEG_G,                           /* 15 'F' */
    SEG_A | SEG_C | SEG_D | SEG_F | SEG_G,                   /* 16 'S' (same shape as '5') */
    SEG_D | SEG_E | SEG_F | SEG_G,                           /* 17 't' */
};

/* ---- segment maps ----------------------------------------------------------------
 * Cells 0-3 are the clock digits, 8-9 the humidity digits, 10-12 the temperature
 * digits (tens, units, tenths); cells 4-7 are the remaining digit positions.
 * Icons: segment lines, in the order of eink_icon_state_idx[]. */
const uint8_t eink_icon_state_idx[EINK_N_ICONS] = {
    EINK_S_FLAG05,
    EINK_S_TEMP_100,
    EINK_S_COLON_A,
    EINK_S_COLON_B,
    EINK_S_FLAG11,
    EINK_S_FLAG12,
    EINK_S_TEMP_DP,
    EINK_S_BLE,
    EINK_S_FLAG16,
    EINK_S_FLAG17,
    EINK_S_FLAG18,
    EINK_S_PERCENT,
    EINK_S_FLAG1A,
    EINK_S_DEG_F,
    EINK_S_DEG_C,
};

/* WF, W2, W3 */
static const eink_map_t map_wf = {
    .cell = {
        /*        a    b    c    d    e    f    g */
        /*  0 */ { 112,  99,  88, 106, 125, 126, 114 },
        /*  1 */ { 109,  97,  77,  83,  84,  98,  82 },
        /*  2 */ { 110,  95,  74,  43,  78,  96,  80 },
        /*  3 */ { 111,  93,  63,  44,  73,  94,  81 },
        /*  4 */ {  57,  54,  47,  45,  46,  53,  51 },
        /*  5 */ { 120, 118, 119,   6, 123, 122, 121 },
        /*  6 */ { 108, 104, 105,   7, 117, 115, 116 },
        /*  7 */ {  89,  90, 101,   8, 103, 102, 100 },
        /*  8 */ {  70,  66,  65,  68,  75,  76,  72 },
        /*  9 */ {  52,  49,  48,  55,  58,  59,  50 },
        /* 10 */ {  37,  36,  11,  10,   9,  38,  25 },
        /* 11 */ {  34,  33,  14,  13,  12,  35,  22 },
        /* 12 */ {  28,  26,  18,  17,  16,  32,  23 },
    },
    .icon = {
        {   5, 124 }, /* FLAG05 */
        {  39,  40 }, /* TEMP_100 */
        {  91, 0xFF }, /* COLON_A */
        {  79, 0xFF }, /* COLON_B */
        {  42, 0xFF }, /* FLAG11 */
        {  56, 0xFF }, /* FLAG12 */
        {  15, 0xFF }, /* TEMP_DP */
        {  92, 0xFF }, /* BLE */
        {  85, 0xFF }, /* FLAG16 */
        {  87, 0xFF }, /* FLAG17 */
        {  61, 0xFF }, /* FLAG18 */
        {  41, 0xFF }, /* PERCENT */
        {  86, 0xFF }, /* FLAG1A */
        {  29, 0xFF }, /* DEG_F */
        {  19, 0xFF }, /* DEG_C */
    },
    .batt_outline = 113,
    .batt_fill = 107,
    .face = {
        {   20,   21,   30,   31, 0xFF, 0xFF },
        {   20,   21,   27, 0xFF, 0xFF, 0xFF },
        {   21,   24,   27, 0xFF, 0xFF, 0xFF },
        {   20,   21,   31, 0xFF, 0xFF, 0xFF },
        {   20,   21,   24,   27,   30,   31 },
    },
    .flag16_needs_1a = false,
};

/* LN: both colon flags drive one line */
static const eink_map_t map_ln = {
    .cell = {
        /*        a    b    c    d    e    f    g */
        /*  0 */ { 113, 111, 110,  85,  86, 114, 112 },
        /*  1 */ { 107, 105, 104,  84, 108, 109, 106 },
        /*  2 */ { 100,  98,  97,  48, 102, 101,  99 },
        /*  3 */ {  94,  92,  88,  47,  96,  95,  93 },
        /*  4 */ {  69,  68,  65,  64,  66,  70,  67 },
        /*  5 */ {  78,  76,   0,  82,  81,  79,  77 },
        /*  6 */ {  74,  63,   3,   2,   1,  75,  73 },
        /*  7 */ {  61,  59,   6,   5,   4,  62,  60 },
        /*  8 */ {  55,  53,  11,  10,   9,  56,  54 },
        /*  9 */ {  51,  49,  14,  13,  12,  52,  50 },
        /* 10 */ {  45,  43,  19,  18,  17,  46,  44 },
        /* 11 */ {  41,  39,  22,  21,  20,  42,  40 },
        /* 12 */ {  37,  35,  26,  25,  24,  38,  36 },
    },
    .icon = {
        {  80, 0xFF }, /* FLAG05 */
        {  16, 0xFF }, /* TEMP_100 */
        { 103, 0xFF }, /* COLON_A */
        { 103, 0xFF }, /* COLON_B */
        {  83, 0xFF }, /* FLAG11 */
        {  71, 0xFF }, /* FLAG12 */
        {  23, 0xFF }, /* TEMP_DP */
        {  89, 0xFF }, /* BLE */
        {  57, 0xFF }, /* FLAG16 */
        {   7, 0xFF }, /* FLAG17 */
        {  72, 0xFF }, /* FLAG18 */
        {  15, 0xFF }, /* PERCENT */
        {  58, 0xFF }, /* FLAG1A */
        {  34, 0xFF }, /* DEG_F */
        {  27, 0xFF }, /* DEG_C */
    },
    .batt_outline = 91,
    .batt_fill = 90,
    .face = {
        {   28,   29,   32,   33, 0xFF, 0xFF },
        {   28,   29,   31, 0xFF, 0xFF, 0xFF },
        {   28,   30,   31, 0xFF, 0xFF, 0xFF },
        {   28,   29,   32, 0xFF, 0xFF, 0xFF },
        {   28,   29,   30,   31,   32,   33 },
    },
    .flag16_needs_1a = true,
};

/* A1 */
static const eink_map_t map_a1 = {
    .cell = {
        /*        a    b    c    d    e    f    g */
        /*  0 */ {  48,  51,  52,  50,  47,  46,  49 },
        /*  1 */ {  55,  58,  59,  57,  54,  53,  56 },
        /*  2 */ {  65,  68,  69,  67,  64,  63,  66 },
        /*  3 */ {  72,  75,  76,  74,  71,  70,  73 },
        /*  4 */ {  79,  82,  83,  81,  78,  77,  80 },
        /*  5 */ {  92,  95,  96,  94,  91,  90,  93 },
        /*  6 */ {  99, 102, 103, 101,  98,  97, 100 },
        /*  7 */ { 106, 109, 110, 108, 105, 104, 107 },
        /*  8 */ {   2,   5,   6,   4,   1,   0,   3 },
        /*  9 */ {   9,  12,  13,  11,   8,   7,  10 },
        /* 10 */ {  18,  21,  22,  20,  17,  16,  19 },
        /* 11 */ {  25,  28,  29,  27,  24,  23,  26 },
        /* 12 */ {  33,  36,  37,  35,  32,  31,  34 },
    },
    .icon = {
        {  89, 0xFF }, /* FLAG05 */
        {  15, 0xFF }, /* TEMP_100 */
        {  60, 0xFF }, /* COLON_A */
        {  61, 0xFF }, /* COLON_B */
        {  62, 0xFF }, /* FLAG11 */
        {  85, 0xFF }, /* FLAG12 */
        {  30, 0xFF }, /* TEMP_DP */
        {  88, 0xFF }, /* BLE */
        { 113, 0xFF }, /* FLAG16 */
        { 112, 0xFF }, /* FLAG17 */
        {  84, 0xFF }, /* FLAG18 */
        {  14, 0xFF }, /* PERCENT */
        { 111, 0xFF }, /* FLAG1A */
        {  39, 0xFF }, /* DEG_F */
        {  38, 0xFF }, /* DEG_C */
    },
    .batt_outline = 86,
    .batt_fill = 87,
    .face = {
        {   40,   41,   44,   45, 0xFF, 0xFF },
        {   40,   41,   43, 0xFF, 0xFF, 0xFF },
        {   40,   42,   43, 0xFF, 0xFF, 0xFF },
        {   40,   41,   44, 0xFF, 0xFF, 0xFF },
        {   40,   41,   42,   43,   44,   45 },
    },
    .flag16_needs_1a = false,
};

const eink_map_t *eink_panel_map(eink_panel_t panel)
{
    switch (panel) {
    case EINK_PANEL_LN: return &map_ln;
    case EINK_PANEL_A1: return &map_a1;
    default:            return &map_wf;
    }
}
