/* LYWSD02 segment e-ink panel: glyph encodings and segment wiring.
 *
 * Plain 7-segment encoding, plus the wiring of the panel: which of the 136 segment
 * lines drives which display segment (docs/eink-segment-map.md).  "make -C fw
 * eink-check" compares it with a stock image.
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

/* ---- digit cells: panel segment line for display segments a..g -------------------
 * Cells 0-3 are the clock digits, 8-9 the humidity digits, 10-12 the temperature
 * digits (tens, units, tenths); cells 4-7 are the remaining digit positions. */
const uint8_t eink_cell_seg[EINK_N_CELLS][7] = {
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
};

/* ---- on/off icons: state byte index (see EINK_S_* in eink.h) -> segment lines ---- */
const eink_icon_t eink_icons[EINK_N_ICONS] = {
    { EINK_S_FLAG05,     {   5, 124 } },
    { EINK_S_TEMP_100,   {  39,  40 } },
    { EINK_S_COLON_A,    {  91, 0xFF } },
    { EINK_S_COLON_B,    {  79, 0xFF } },
    { EINK_S_FLAG11,     {  42, 0xFF } },
    { EINK_S_FLAG12,     {  56, 0xFF } },
    { EINK_S_TEMP_DP,    {  15, 0xFF } },
    { EINK_S_BLE,        {  92, 0xFF } },
    { EINK_S_FLAG16,     {  85, 0xFF } },
    { EINK_S_FLAG17,     {  87, 0xFF } },
    { EINK_S_FLAG18,     {  61, 0xFF } },
    { EINK_S_PERCENT,    {  41, 0xFF } },
    { EINK_S_FLAG1A,     {  86, 0xFF } },
    { EINK_S_DEG_F,      {  29, 0xFF } },
    { EINK_S_DEG_C,      {  19, 0xFF } },
};

/* battery icon: outline segment is lit for "low", outline + fill for "both" */
const uint8_t eink_batt_seg_outline = 113;
const uint8_t eink_batt_seg_fill = 107;

/* comfort face, values 0..4; each row lists its segment lines, 0xFF-terminated */
const uint8_t eink_face_seg[5][6] = {
    {   20,   21,   30,   31, 0xFF, 0xFF },
    {   20,   21,   27, 0xFF, 0xFF, 0xFF },
    {   21,   24,   27, 0xFF, 0xFF, 0xFF },
    {   20,   21,   31, 0xFF, 0xFF, 0xFF },
    {   20,   21,   24,   27,   30,   31 },
};
