/* Host unit test for the LYWSD02 e-ink driver.
 *
 *   make -C fw eink-test    (generates the waveform tables from STOCK_IMG first;
 *                            builds test_render.c + eink.c + eink_font.c + eink_lut.c)
 *   make -C fw eink-check   (font and WF map in eink_font.c == tables extracted from the stock image)
 *
 * Expected segment lists below were derived by hand from the panel wiring and
 * 7-segment encoding (eink_font.c) and the stock algorithms
 * stock, independently of the driver code.
 * The HAL stub also decodes the bit-banged 9-bit bus so the command
 * sequence of a partial and a full update can be checked. */
#include <stdio.h>
#include <string.h>
#include "hal.h"
#include "board.h"
#include "eink.h"
#include "eink_tables.h"

static int failures;
#define CHECK(c, ...) do { if (!(c)) { failures++; printf("FAIL %s:%d: ", __FILE__, __LINE__); \
    printf(__VA_ARGS__); printf("\n"); } } while (0)

/* ---------------- HAL stub with 9-bit bus decoder ---------------- */
static bool lvl[5][16];
static bool is_out[5][16];          /* a level written to an input does not reach the panel */
static uint16_t words[4096];
static int n_words;
static int bitcnt;
static uint16_t shreg;
static uint32_t total_ms;
/* words plus reset markers (RST low -> high = one complete reset pulse) */
#define T_RESET 0x400
static uint16_t trace[4096];
static int n_trace;
static int rst_falls;

/* Only while trace_delays is set: T_RST_LOW at the start of a reset pulse, and T_DELAY + ms
 * for the busy-waits between two entries, added up (below 0.5 ms: none). */
#define T_RST_LOW 0x401
#define T_DELAY   0x2000
#define T_MS      0x4000            /* + the ms a step returned, put by keep_update() */
static bool trace_delays;
static uint32_t delay_us_sum;

static void trace_put(uint16_t w)
{
    uint32_t ms = (delay_us_sum + 500u) / 1000u;
    delay_us_sum = 0;
    if (trace_delays && ms != 0 && n_trace < 4096) trace[n_trace++] = (uint16_t)(T_DELAY + ms);
    if (n_trace < 4096) trace[n_trace++] = w;
}

/* The panel's pin roles: WF's, or A1's, whose CS is WF's RST and so on. */
typedef struct { hal_pin_t cs, sda, scl, rst; } roles_t;
static const roles_t roles_wf = {
    { BOARD_EINK_CS_PORT, BOARD_EINK_CS_PIN }, { BOARD_EINK_SDA_PORT, BOARD_EINK_SDA_PIN },
    { BOARD_EINK_SCL_PORT, BOARD_EINK_SCL_PIN }, { BOARD_EINK_RST_PORT, BOARD_EINK_RST_PIN } };
static const roles_t roles_a1 = {          /* numbers on purpose, not board.h's names */
    { 2, 2 }, { 1, 0 }, { 1, 1 }, { 2, 4 } };
static const roles_t *bus = &roles_wf;
static int stray_scl;               /* SCL rising while selected, by a pin configuration */

/* The shortest reset pulse, and the shortest time from its end to the next word or pulse,
 * since reset_times_clear() */
static uint32_t now_us, rst_edge_us, rst_low_us, rst_settle_us;
static bool rst_settling;

static void reset_times_clear(void)
{
    rst_settling = false;
    rst_low_us = rst_settle_us = UINT32_MAX;
}

static void rst_settled(void)
{
    if (rst_settling && now_us - rst_edge_us < rst_settle_us) rst_settle_us = now_us - rst_edge_us;
    rst_settling = false;
}

static bool pin_out(hal_pin_t p) { return is_out[p.port][p.pin]; }

static void rst_level(bool old, bool hi)
{
    CHECK(old == hi || pin_out(bus->rst), "RST moved while it is an input");
    if (old && !hi) {
        rst_falls++;
        rst_settled();
        rst_edge_us = now_us;
        if (trace_delays) trace_put(T_RST_LOW);
    }
    if (!old && hi) {
        if (now_us - rst_edge_us < rst_low_us) rst_low_us = now_us - rst_edge_us;
        rst_edge_us = now_us;
        rst_settling = true;
        trace_put(T_RESET);
    }
}

void hal_delay_us(uint32_t us) { delay_us_sum += us; now_us += us; }
void hal_delay_ms(uint32_t ms) { total_ms += ms; }
/* Read-back model: while SDA is an input the "controller" drives it, the first bit
 * right after the MCU releases SDA, the next on every SCL falling edge. */
static bool sda_in;                 /* SDA configured as input */
static int sda_in_mode;             /* 1 plain input, 2 pull-down */
static int sda_in_at;               /* SCL clocks since CS fell when SDA was released */
static int rd_clocks;               /* SCL rising edges while SDA is an input */
static int sda_drive_while_in;      /* hal_gpio_write(SDA) while it is an input */
static int cs_falls;
static int n_inputs;                /* pins but BUSY that became plain inputs: check_inputs() */
static uint8_t rd_resp[16];
static int rd_bit;                  /* next response bit */
static int clk_since_cs;

static bool is_pin(hal_pin_t p, int port, int pin) { return p.port == port && p.pin == pin; }
static bool same_pin(hal_pin_t a, hal_pin_t b) { return a.port == b.port && a.pin == b.pin; }
static bool pin_level(hal_pin_t p) { return lvl[p.port][p.pin]; }
static void resp_drive(void)
{
    lvl[bus->sda.port][bus->sda.pin] =
        rd_bit < 128 && (rd_resp[rd_bit >> 3] & (0x80 >> (rd_bit & 7))) != 0;
    rd_bit++;
}

void hal_gpio_cfg_output(hal_pin_t p, bool hi)
{
    bool old = lvl[p.port][p.pin];
    lvl[p.port][p.pin] = hi;
    is_out[p.port][p.pin] = true;
    if (same_pin(p, bus->rst)) rst_level(old, hi);
    if (same_pin(p, bus->scl) && !old && hi && !pin_level(bus->cs)) stray_scl++;
    if (same_pin(p, bus->sda)) sda_in = false;
}
static void sda_release(int mode)
{
    sda_in = true;
    sda_in_mode = mode;
    sda_in_at = clk_since_cs;
    rd_bit = 0;
    resp_drive();
}
void hal_gpio_cfg_input(hal_pin_t p, bool pu)
{
    (void)pu;
    is_out[p.port][p.pin] = false;
    if (!is_pin(p, BOARD_EINK_BUSY_PORT, BOARD_EINK_BUSY_PIN)) n_inputs++;
    if (same_pin(p, bus->sda)) sda_release(1);
}
#if defined (APP_EINK_TEST) && APP_EINK_TEST
void hal_gpio_cfg_input_pulldown(hal_pin_t p)
{
    is_out[p.port][p.pin] = false;
    if (same_pin(p, bus->sda)) sda_release(2);
}
#endif
/* BUSY reads its level in lvl[]; reads busy_low_at .. busy_low_at + busy_low_n - 1, counted
 * by busy_reads, find it low instead (a controller that is still busy). */
static int busy_reads, busy_low_at, busy_low_n;
bool hal_gpio_read(hal_pin_t p)
{
    if (is_pin(p, BOARD_EINK_BUSY_PORT, BOARD_EINK_BUSY_PIN)) {
        int k = busy_reads++ - busy_low_at;
        if (k >= 0 && k < busy_low_n) return false;
    }
    return lvl[p.port][p.pin];
}
int hal_i2c_write(uint8_t a, const uint8_t *b, size_t l) { (void)a; (void)b; (void)l; return -1; }
int hal_i2c_read(uint8_t a, uint8_t *b, size_t l) { (void)a; (void)b; (void)l; return -1; }
int hal_i2c_write_read(uint8_t a, const uint8_t *w, size_t wl, uint8_t *r, size_t rl)
{ (void)a; (void)w; (void)wl; (void)r; (void)rl; return -1; }

void hal_gpio_write(hal_pin_t p, bool hi)
{
    bool old = lvl[p.port][p.pin];
    if (sda_in && same_pin(p, bus->sda)) {
        sda_drive_while_in++;       /* would fight the controller: never allowed */
        return;
    }
    if (sda_in && same_pin(p, bus->scl)) {
        lvl[p.port][p.pin] = hi;
        if (!old && hi) { rd_clocks++; clk_since_cs++; }
        if (old && !hi) resp_drive();
        return;
    }
    if (sda_in && same_pin(p, bus->cs) && !old && hi) {
        lvl[p.port][p.pin] = hi;    /* end of a read transaction: the command word only */
        if (bitcnt == 9) trace_put((uint16_t)(0x800 | shreg));
        bitcnt = 0;
        return;
    }
    lvl[p.port][p.pin] = hi;
    if (same_pin(p, bus->scl) && !old && hi)
        clk_since_cs++;
    if (same_pin(p, bus->cs) && old && !hi) {
        rst_settled();
        cs_falls++;
        clk_since_cs = 0;
    }
    if (same_pin(p, bus->cs)) {
        if (!old && hi) {                    /* CS rising: end of word */
            if (bitcnt == 9 && n_words < 4096) words[n_words++] = shreg;
            if (bitcnt == 9) trace_put(shreg);
            CHECK(bitcnt == 9 || bitcnt == 0, "word with %d bits", bitcnt);
            CHECK(bitcnt == 0 || (pin_out(bus->cs) && pin_out(bus->sda) && pin_out(bus->scl) &&
                                  pin_out(bus->rst)), "word sent while a bus pin is an input");
            bitcnt = 0;
        }
        if (old && !hi) { bitcnt = 0; shreg = 0; }
    } else if (same_pin(p, bus->rst)) {
        rst_level(old, hi);
    } else if (same_pin(p, bus->scl)) {
        if (!old && hi && !pin_level(bus->cs)) {
            shreg = (uint16_t)((shreg << 1) | (pin_level(bus->sda) ? 1 : 0));
            bitcnt++;
        }
    }
}

#define C(x) (0x000 | (x))    /* command word: D/C bit 0 */
#define D(x) (0x100 | (x))    /* data word: D/C bit 1 */

/* ---------------- helpers ---------------- */
static void frame_from_segs(uint8_t f[EINK_FRAME_BYTES], const int *segs)
{
    memset(f, 0, EINK_FRAME_BYTES);
    for (; *segs >= 0; segs++) f[*segs >> 3] |= (uint8_t)(0x80 >> (*segs & 7));
}

static void cmp_frame(const char *name, const uint8_t *got, const int *segs)
{
    uint8_t exp[EINK_FRAME_BYTES];
    int i;
    frame_from_segs(exp, segs);
    for (i = 0; i < EINK_FRAME_BYTES; i++)
        CHECK(got[i] == exp[i], "%s: byte %d got %02X exp %02X", name, i, got[i], exp[i]);
}

static int lit_lines(const uint8_t *f)
{
    int i, n = 0;
    for (i = 0; i < EINK_SEGMENTS; i++) n += (f[i >> 3] >> (7 - (i & 7))) & 1;
    return n;
}

/* 12:34, 20.1 C, 58 %, comfortable face, no battery / BLE icon.
 *   cell0 '1'(0x60 b,c)        99 88
 *   cell1 '2'(0xDA a,b,d,e,g)  109 97 83 84 82
 *   cell2 '3'(0xF2 a,b,c,d,g)  110 95 74 43 80
 *   cell3 '4'(0x66 b,c,f,g)    93 63 94 81
 *   colon S[0x0f],S[0x10]      91 79
 *   cell8 '5'(0xB6 a,c,d,f,g)  70 65 68 76 72
 *   cell9 '8'(0xFE a..g)       52 49 48 55 58 59 50
 *   '%' S[0x19]                41
 *   cell10 '2'                 37 36 10 9 25
 *   cell11 '0'(0xFC a..f)      34 33 14 13 12 35
 *   cell12 '1'                 26 18
 *   DP S[0x13] 15, degC S[0x1c] 19, "1" flag off (20.1 < 100)
 *   face value 0               20 21 30 31                                  */
static const int exp_1234[] = {
    99, 88, 109, 97, 83, 84, 82, 110, 95, 74, 43, 80, 93, 63, 94, 81, 91, 79,
    70, 65, 68, 76, 72, 52, 49, 48, 55, 58, 59, 50, 41,
    37, 36, 10, 9, 25, 34, 33, 14, 13, 12, 35, 26, 18, 15, 19,
    20, 21, 30, 31, -1 };

static void base_state(eink_state_t *s)
{
    memset(s, 0, sizeof(*s));
    s->show_clock = true; s->hour = 12; s->minute = 34;
    s->show_temp = true; s->temp_dc = 201;
    s->show_humidity = true; s->humidity = 58;
    s->face = eink_comfort_face(s->temp_dc, s->humidity);
}

static void test_render(void)
{
    eink_state_t s;
    uint8_t f[EINK_FRAME_BYTES], raw[EINK_STATE_BYTES];

    base_state(&s);
    CHECK(s.face == EINK_FACE_COMFORT, "comfort face");
    eink_render(&s, f);
    cmp_frame("12:34/20.1C/58%", f, exp_1234);

    /* raw state as built by stock */
    eink_state_to_raw(&s, raw);
    {
        static const uint8_t exp_raw[EINK_STATE_BYTES] = {
            1, 2, 3, 4, 10, 10, 10, 10, 10, 5, 8, 0, 2, 0, 1,
            1, 1, 10, 10, 1, 10, 10, 10, 10, 10, 1, 10, 0, 1, 0 };
        CHECK(memcmp(raw, exp_raw, sizeof exp_raw) == 0, "raw state of 12:34 face");
    }

    /* uncomfortable (RH 90) + low battery (seg 113) + BLE icon (seg 92), 09:05 */
    base_state(&s);
    s.humidity = 90; s.hour = 9; s.minute = 5;
    s.face = eink_comfort_face(s.temp_dc, s.humidity);
    s.battery = EINK_BATT_LOW; s.ble_icon = true;
    CHECK(s.face == EINK_FACE_UNCOMFORT, "uncomfortable face");
    eink_render(&s, f);
    {
        /* cell0 '0' 112 99 88 106 125 126; cell1 '9'(0xF6 a,b,c,d,f,g) 109 97 77 83 98 82;
         * cell2 '0' 110 95 74 43 78 96; cell3 '5' 111 63 44 94 81; colon 91 79;
         * cell8 '9' 70 66 65 68 76 72; cell9 '0' 52 49 48 55 58 59; % 41;
         * temp as above; face value 2 -> 21 24 27; battery 113; BLE 92 */
        static const int e[] = {
            112, 99, 88, 106, 125, 126, 109, 97, 77, 83, 98, 82, 110, 95, 74, 43, 78, 96,
            111, 63, 44, 94, 81, 91, 79, 70, 66, 65, 68, 76, 72, 52, 49, 48, 55, 58, 59, 41,
            37, 36, 10, 9, 25, 34, 33, 14, 13, 12, 35, 26, 18, 15, 19,
            21, 24, 27, 113, 92, -1 };
        cmp_frame("09:05/uncomf/batt/ble", f, e);
    }

    /* negative: -5.2 C -> cell10 '-' (g=25), cell11 '5', cell12 '2', no "1" flag */
    memset(&s, 0, sizeof s);
    s.show_temp = true; s.temp_dc = -52;
    eink_render(&s, f);
    {
        static const int e[] = { 25, 34, 14, 13, 35, 22, 28, 26, 17, 16, 23, 15, 19, -1 };
        cmp_frame("-5.2C", f, e);
    }

    /* Fahrenheit: 20.1 C = 2010 -> 2010*18/10+3200 = 6818 -> "68.1" + degF (seg 29) */
    memset(&s, 0, sizeof s);
    s.show_temp = true; s.temp_dc = 201; s.fahrenheit = true;
    eink_render(&s, f);
    {
        /* cell10 '6'(0xBE a,c,d,e,f,g) 37 11 10 9 38 25; cell11 '8' 34 33 14 13 12 35 22;
         * cell12 '1' 26 18; DP 15; degF 29 */
        static const int e[] = { 37, 11, 10, 9, 38, 25, 34, 33, 14, 13, 12, 35, 22, 26, 18,
                                 15, 29, -1 };
        cmp_frame("68.1F", f, e);
    }

    /* 100.0 C -> "1" flag (39,40), "00.0" */
    memset(&s, 0, sizeof s);
    s.show_temp = true; s.temp_dc = 1000;
    eink_render(&s, f);
    {
        static const int e[] = { 39, 40, 37, 36, 11, 10, 9, 38, 34, 33, 14, 13, 12, 35,
                                 28, 26, 18, 17, 16, 32, 15, 19, -1 };
        cmp_frame("100.0C", f, e);
    }

    /* below -9.9: "L" in cell12 (0x1C d,e,f -> 17 16 32), no DP, no unit */
    memset(&s, 0, sizeof s);
    s.show_temp = true; s.temp_dc = -100;
    eink_render(&s, f);
    {
        static const int e[] = { 17, 16, 32, -1 };
        cmp_frame("Lo", f, e);
    }

    /* humidity 5 -> tens blank; 7.0 C -> tens blank */
    memset(&s, 0, sizeof s);
    s.show_humidity = true; s.humidity = 5;
    eink_render(&s, f);
    {
        static const int e[] = { 52, 48, 55, 59, 50, 41, -1 };
        cmp_frame("5%", f, e);
    }

    /* battery % in the lower-left field (cells 5-7, right-aligned) + '%' before TDS (86) */
    memset(&s, 0, sizeof s);
    s.show_batt_pct = true; s.batt_pct = 77;
    eink_render(&s, f);
    {
        static const int e[] = { 108, 104, 105, 89, 90, 101, 86, -1 };
        cmp_frame("batt 77%", f, e);
    }
    s.batt_pct = 100;
    eink_render(&s, f);
    {
        static const int e[] = { 118, 119, 108, 104, 105, 7, 117, 115,
                                 89, 90, 101, 8, 103, 102, 86, -1 };
        cmp_frame("batt 100%", f, e);
    }
    s.batt_pct = 5;
    eink_render(&s, f);
    {
        static const int e[] = { 89, 101, 8, 102, 100, 86, -1 };
        cmp_frame("batt 5%", f, e);
    }
    s.batt_pct = 250;   /* clamped to 100 */
    eink_render(&s, f);
    {
        static const int e[] = { 118, 119, 108, 104, 105, 7, 117, 115,
                                 89, 90, 101, 8, 103, 102, 86, -1 };
        cmp_frame("batt clamp", f, e);
    }

    /* boot-guard hint: digit in cell 4 only; 0 and >9 show nothing */
    memset(&s, 0, sizeof s);
    s.hint = 3;
    eink_render(&s, f);
    {
        static const int e[] = { 57, 54, 47, 45, 51, -1 };
        cmp_frame("hint 3", f, e);
    }
    s.hint = 10;
    eink_render(&s, f);
    {
        static const int e[] = { -1 };
        cmp_frame("hint 10 off", f, e);
    }

    /* test pattern of stock: all cells '8', all flags 1, battery 1, face 4
     * -> every segment the mapper knows (136 - 20 unused) */
    {
        uint8_t r[EINK_STATE_BYTES];
        int i;
        memset(r, 8, sizeof r);
        r[5] = 1; r[0x0b] = 1;
        for (i = 0x0f; i <= 0x1c; i++) r[i] = 1;
        r[0x1d] = 4;
        eink_raw_render(r, f);
        CHECK(lit_lines(f) == 116, "all-on pattern lights %d segments (exp 116)", lit_lines(f));
    }
}

/* ---------------- segment maps of the other panels ---------------- */
/* Every line of a map belongs to one element, except `shared` (LN's colon, two flags);
 * returns how many lines the map uses. */
static int check_owners(const char *name, const eink_map_t *m, int shared)
{
    uint8_t seen[256] = { 0 };
    int i, k, n = 0;

    for (i = 0; i < EINK_N_CELLS; i++)
        for (k = 0; k < 7; k++) seen[m->cell[i][k]]++;
    for (i = 0; i < EINK_N_ICONS; i++) {
        CHECK(m->icon[i][0] != 0xFF, "%s: icon %d has no line", name, i);
        seen[m->icon[i][0]]++;
        if (m->icon[i][1] != 0xFF) seen[m->icon[i][1]]++;
    }
    seen[m->batt_outline]++;
    seen[m->batt_fill]++;
    for (k = 0; k < 6; k++) seen[m->face[4][k]]++;       /* value 4 = all six */
    for (i = 0; i < 256; i++) {
        CHECK(seen[i] <= (i == shared ? 2 : 1), "%s: line %d claimed %d times", name, i, seen[i]);
        CHECK(i < EINK_SEGMENTS || seen[i] == 0, "%s: no line %d", name, i);
        n += seen[i] != 0;
    }
    /* the other face values use lines of value 4 only */
    for (i = 0; i < 4; i++)
        for (k = 0; k < 6 && m->face[i][k] != 0xFF; k++)
            CHECK(memchr(m->face[4], m->face[i][k], 6) != NULL, "%s: face %d", name, i);
    return n;
}

static void test_maps(void)
{
    static const eink_panel_t wf_like[] = { EINK_PANEL_WF, EINK_PANEL_W2, EINK_PANEL_W3 };
    const eink_map_t *wf = eink_panel_map(EINK_PANEL_WF), *ln = eink_panel_map(EINK_PANEL_LN),
                     *a1 = eink_panel_map(EINK_PANEL_A1);
    eink_state_t s;
    uint8_t raw[EINK_STATE_BYTES], f[EINK_FRAME_BYTES], f2[EINK_FRAME_BYTES];
    int i;

    CHECK(ln != wf && a1 != wf && ln != a1, "LN and A1 have their own maps");
    for (i = 0; i < 3; i++)
        CHECK(eink_panel_map(wf_like[i]) == wf, "type %d uses the WF map", (int)wf_like[i]);
    CHECK(check_owners("WF", wf, -1) == 116, "WF lines");
    CHECK(check_owners("LN", ln, 103) == 113, "LN lines");
    CHECK(check_owners("A1", a1, -1) == 114, "A1 lines");

    /* the reference face of exp_1234 */
    base_state(&s);
    eink_state_to_raw(&s, raw);
    eink_map_render(wf, raw, f);
    eink_raw_render(raw, f2);
    CHECK(memcmp(f, f2, sizeof f) == 0, "eink_raw_render uses the WF map by default");
    eink_map_render(ln, raw, f);
    {
        static const int e[] = {
            111, 110,                       /* cell 0 '1': b c */
            107, 105, 84, 108, 106,         /* cell 1 '2': a b d e g */
            100, 98, 97, 48, 99,            /* cell 2 '3': a b c d g */
            92, 88, 95, 93,                 /* cell 3 '4': b c f g */
            103,                            /* colon, one line */
            55, 11, 10, 56, 54,             /* cell 8 '5': a c d f g */
            51, 49, 14, 13, 12, 52, 50,     /* cell 9 '8' */
            15,                             /* '%' */
            45, 43, 18, 17, 44,             /* cell 10 '2': a b d e g */
            41, 39, 22, 21, 20, 42,         /* cell 11 '0': a..f */
            35, 26,                         /* cell 12 '1': b c */
            23, 27,                         /* decimal point, degC */
            28, 29, 32, 33, -1 };           /* face value 0 */
        cmp_frame("LN 12:34/20.1C/58%", f, e);
    }
    eink_map_render(a1, raw, f);
    {
        static const int e[] = {
            51, 52,                         /* cell 0 '1' */
            55, 58, 57, 54, 56,             /* cell 1 '2' */
            65, 68, 69, 67, 66,             /* cell 2 '3' */
            75, 76, 70, 73,                 /* cell 3 '4' */
            60, 61,                         /* colon dots */
            2, 6, 4, 0, 3,                  /* cell 8 '5' */
            9, 12, 13, 11, 8, 7, 10,        /* cell 9 '8' */
            14,                             /* '%' */
            18, 21, 20, 17, 19,             /* cell 10 '2' */
            25, 28, 29, 27, 24, 23,         /* cell 11 '0' */
            36, 37,                         /* cell 12 '1' */
            30, 38,                         /* decimal point, degC */
            40, 41, 44, 45, -1 };           /* face value 0 */
        cmp_frame("A1 12:34/20.1C/58%", f, e);
    }

    /* everything on */
    memset(raw, 8, sizeof raw);
    raw[EINK_S_FLAG05] = 1; raw[EINK_S_TEMP_100] = 1;
    memset(&raw[EINK_S_COLON_A], 1, EINK_S_FACE - EINK_S_COLON_A);
    raw[EINK_S_FACE] = 4;
    eink_map_render(ln, raw, f);
    CHECK(lit_lines(f) == 113, "LN all-on pattern lights %d lines", lit_lines(f));
    eink_map_render(a1, raw, f);
    CHECK(lit_lines(f) == 114, "A1 all-on pattern lights %d lines", lit_lines(f));

    /* flags 16 and 1A: on LN 16 shows only together with 1A */
    memset(raw, 10, sizeof raw);
    raw[EINK_S_FLAG16] = 1;
    {
        static const int none[] = { -1 }, wf16[] = { 85, -1 }, a16[] = { 113, -1 };
        eink_map_render(ln, raw, f); cmp_frame("LN flag 16 alone", f, none);
        eink_map_render(wf, raw, f); cmp_frame("WF flag 16 alone", f, wf16);
        eink_map_render(a1, raw, f); cmp_frame("A1 flag 16 alone", f, a16);
    }
    raw[EINK_S_FLAG1A] = 1;
    {
        static const int both[] = { 57, 58, -1 };
        eink_map_render(ln, raw, f); cmp_frame("LN flags 16 + 1A", f, both);
    }
    raw[EINK_S_FLAG16] = 10;
    {
        static const int only[] = { 58, -1 };
        eink_map_render(ln, raw, f); cmp_frame("LN flag 1A alone", f, only);
    }

    /* LN's colon line: either flag lights it */
    for (i = EINK_S_COLON_A; i <= EINK_S_COLON_B; i++) {
        static const int colon[] = { 103, -1 };
        memset(raw, 10, sizeof raw);
        raw[i] = 1;
        eink_map_render(ln, raw, f); cmp_frame("LN colon", f, colon);
    }
}

/* eink_default_config() for every type code of the hardware record: stock's waits */
static void test_default_config(void)
{
    int t;
    for (t = 0; t < 16; t++) {
        unsigned part = 2500, full = 4000;
        eink_config_t cfg;
        memset(&cfg, 0xA5, sizeof cfg);
        eink_default_config(&cfg, (eink_panel_t)t);
        if (t == EINK_PANEL_LN) { part = 1500; full = 3500; }
        if (t == EINK_PANEL_A1) { part = 1500; full = 2000; }
        CHECK(cfg.panel == (eink_panel_t)t, "type %d: panel %d", t, (int)cfg.panel);
        CHECK(cfg.partial_wait_ms == part && cfg.full_wait_ms == full, "type %d: waits %u / %u",
              t, cfg.partial_wait_ms, cfg.full_wait_ms);
        CHECK(cfg.partial_pll == 3 && cfg.busy_wait, "type %d: pll %u, busy_wait %d", t,
              cfg.partial_pll, cfg.busy_wait);
    }
}

/* ---------------- bus protocol ----------------
 * A FAIL line names the word, not its value: it may be a byte of a waveform table, and
 * CI logs are public. */
static int expect_seq(int pos, const uint16_t *seq, int n, const char *what)
{
    int i;
    for (i = 0; i < n; i++) {
        if (pos + i >= n_words || words[pos + i] != seq[i]) {
            CHECK(0, "%s: word %d of %d %s", what, i + 1, n,
                  pos + i < n_words ? "differs" : "is missing");
            return pos + n;
        }
    }
    return pos + n;
}

/* set: index into eink_lut[] (0 WF, 1 W2, 2 W3) */
static int expect_lut(int pos, int set, uint8_t reg, uint8_t slice, const char *what)
{
    uint16_t seq[16];
    int i;
    seq[0] = C(reg);
    for (i = 0; i < 15; i++) seq[1 + i] = D(eink_lut[set][slice][i]);
    return expect_seq(pos, seq, 16, what);
}

static int expect_plane(int pos, uint8_t reg, const uint8_t *f, bool inv, uint8_t pad)
{
    uint16_t seq[19];
    int i;
    seq[0] = C(reg);
    for (i = 0; i < 17; i++) seq[1 + i] = D(inv ? (uint8_t)~f[i] : f[i]);
    seq[18] = D(pad);
    return expect_seq(pos, seq, 19, "plane");
}

/* The busy-waits of 1 ms or more in the trace: exp[k] = the word before it, its ms. */
static void check_delays(const char *what, const uint16_t (*exp)[2], int n)
{
    int i, k = 0;
    for (i = 0; i < n_trace; i++) {
        if (trace[i] < T_DELAY || trace[i] >= T_MS) continue;
        CHECK(k < n && i > 0 && trace[i - 1] == exp[k][0] && trace[i] == T_DELAY + exp[k][1],
              "%s: busy-wait %d of %d ms at entry %d", what, k, trace[i] - T_DELAY, i);
        k++;
    }
    CHECK(k == n, "%s: %d busy-waits, expected %d", what, k, n);
    CHECK(delay_us_sum < 500, "%s: busy-wait of %u us at the end", what, (unsigned)delay_us_sum);
}

/* RST low and the pause after it: about 90 us each in stock */
static void check_reset_times(const char *what)
{
    CHECK(rst_low_us >= 90 && rst_low_us < 1000, "%s: RST low for %u us", what, (unsigned)rst_low_us);
    CHECK(rst_settle_us >= 90 && rst_settle_us < 1000, "%s: %u us after RST", what,
          (unsigned)rst_settle_us);
}

/* No pin but BUSY became an input since the last call: the count starts again, so that the next
 * panel type's checks do not report it as well. */
static void check_inputs(const char *what)
{
    CHECK(n_inputs == 0, "%s: %d pins became inputs", what, n_inputs);
    n_inputs = 0;
}

/* Between updates of WF, LN, W2 and W3 the pins stay driven, as in stock: BS, CS and RST high,
 * SCL low, SDA at the last bit of the power-off's 03. */
static void check_rest(const char *what)
{
    static const struct { hal_pin_t pin; bool level; } rest[] = {
        { { BOARD_EINK_DCBUSY_PORT, BOARD_EINK_DCBUSY_PIN }, true },
        { { BOARD_EINK_CS_PORT, BOARD_EINK_CS_PIN }, true },
        { { BOARD_EINK_RST_PORT, BOARD_EINK_RST_PIN }, true },
        { { BOARD_EINK_SDA_PORT, BOARD_EINK_SDA_PIN }, true },
        { { BOARD_EINK_SCL_PORT, BOARD_EINK_SCL_PIN }, false } };
    int i;
    for (i = 0; i < (int)(sizeof rest / sizeof rest[0]); i++)
        CHECK(pin_out(rest[i].pin) && pin_level(rest[i].pin) == rest[i].level,
              "%s: P%d_%d after it: output %d, level %d", what, rest[i].pin.port, rest[i].pin.pin,
              pin_out(rest[i].pin), pin_level(rest[i].pin));
    check_inputs(what);
}

/* One sequence for WF, W2 and W3: only the waveform set differs. */
static void test_bus(eink_panel_t panel, int set)
{
    eink_config_t cfg;
    eink_state_t s;
    uint8_t f[EINK_FRAME_BYTES];
    int p, before = failures;

    CHECK(eink_lut_panel_type[set] == panel, "waveform set %d is of type %d", set,
          eink_lut_panel_type[set]);
    eink_default_config(&cfg, panel);
    reset_times_clear();
    trace_delays = true;
    CHECK(eink_init(&cfg) == 0, "init");
    CHECK(lvl[BOARD_EINK_DCBUSY_PORT][BOARD_EINK_DCBUSY_PIN], "P1_1 held high after reset");
    CHECK(lvl[BOARD_EINK_RST_PORT][BOARD_EINK_RST_PIN], "RST released");
    base_state(&s);
    eink_render(&s, f);
    cmp_frame("bus test frame", f, exp_1234);          /* W2 and W3 use WF's map */

    /* The production partial = stock's partial plus one plane:
     * 1C[prev, FF] right before 18 (eink_job_step: the reset wipes the controller's old
     * plane, docs/eink-controller.md §6), plus the reset pulse, which the word stream does
     * not show. The blocking wrappers' job is all off here, so prev = 0. */
    n_words = 0; total_ms = 0; rst_falls = 0; n_trace = 0; delay_us_sum = 0;
    eink_update(f, false);
    CHECK(rst_falls == 1, "partial: %d resets", rst_falls);
    check_rest("partial");
    {
        static const uint8_t off[EINK_FRAME_BYTES];
        static const uint16_t head[] = { C(0x04), C(0x00), D(0x0B), C(0x01), D(0x46), D(0x46),
            C(0x03), D(0x06), C(0x30), D(0x03), C(0x15), D(0x00), D(0x87), D(0x01) };
        p = expect_seq(0, head, (int)(sizeof head / sizeof head[0]), "partial head");
        p = expect_lut(p, set, 0x20, 3, "lut20");
        p = expect_lut(p, set, 0x23, 3, "lut23");
        p = expect_lut(p, set, 0x24, 5, "lut24");
        p = expect_lut(p, set, 0x25, 4, "lut25");
        p = expect_lut(p, set, 0x26, 3, "lut26");
        p = expect_plane(p, 0x1C, off, false, 0xFF);   /* not in stock */
        p = expect_plane(p, 0x18, f, false, 0xFF);
        {
            static const uint16_t tail[] = { C(0x12), C(0x02), D(0x03) };
            p = expect_seq(p, tail, 3, "partial tail");
        }
        CHECK(p == n_words, "partial: %d words, expected %d", n_words, p);
        CHECK(total_ms == 100 + 2500 + 100, "partial timing %u ms", (unsigned)total_ms);
        check_delays("partial", NULL, 0);
    }

    n_words = 0; total_ms = 0; rst_falls = 0; n_trace = 0;
    eink_update(f, true);
    CHECK(rst_falls == 2, "full: %d resets", rst_falls);
    check_rest("full");
    {
        static const uint16_t init[] = { C(0x04), C(0x00), D(0x0B), C(0x01), D(0x46), D(0x46),
            C(0x03), D(0x00), C(0x30), D(0x02) };
        static const uint16_t drf_pof[] = { C(0x12), C(0x02), D(0x03) };
        p = expect_seq(0, init, 10, "full pass1 init");
        p = expect_lut(p, set, 0x20, 0, "A20");
        p = expect_lut(p, set, 0x23, 1, "A23");
        p = expect_lut(p, set, 0x26, 2, "A26");
        p = expect_plane(p, 0x18, f, true, 0xFF);
        p = expect_plane(p, 0x1C, f, true, 0xFF);
        p = expect_seq(p, drf_pof, 3, "pass1 drf/pof");
        p = expect_seq(p, init, 10, "full pass2 init");
        p = expect_lut(p, set, 0x20, 3, "B20");
        p = expect_lut(p, set, 0x23, 4, "B23");
        p = expect_lut(p, set, 0x26, 5, "B26");
        p = expect_plane(p, 0x18, f, false, 0x00);
        p = expect_plane(p, 0x1C, f, false, 0x00);
        p = expect_seq(p, drf_pof, 3, "pass2 drf/pof");
        CHECK(p == n_words, "full: %d words, expected %d", n_words, p);
        CHECK(total_ms == 2 * (100 + 4100 + 100), "full timing %u ms", (unsigned)total_ms);
    }
    {   /* before the image bytes of pass 1, after each waveform table of pass 2 */
        const uint16_t waits[][2] = { { C(0x18), 8 }, { C(0x1C), 8 },
            { D(eink_lut[set][3][14]), 10 }, { D(eink_lut[set][4][14]), 10 },
            { D(eink_lut[set][5][14]), 10 } };
        check_delays("full", waits, 5);
    }
    eink_clear();                       /* leave the wrappers' prev all off */
    check_inputs("bus test");
    check_reset_times("bus");
    trace_delays = false;
    if (failures != before)
        printf("  ^ bus test of type %d\n", (int)panel);
}

/* ---- LN and A1: stock's own words; LN with a reset and the old image before every partial
 * and one pass in a full, A1 with no reset between updates ---- */
/* Expected trace of a job: words, both edges of a reset pulse, busy-waits (T_DELAY) and,
 * after each step, its wait (T_MS). */
static uint16_t exp_tr[512];
static int n_exp;
static bool exp_lost;               /* the job gives up on BUSY (A1): nothing after that */
static uint8_t exp_prev[EINK_FRAME_BYTES];      /* the frame shown before the job */

/* What the keep_*() helpers (LN and A1: the first job is a full refresh) have to know about
 * the panel. */
typedef struct {
    void (*expect)(const uint8_t *f, bool full);        /* fills exp_tr, n_exp, exp_lost */
    int partial_resets;             /* a full has one on both */
    int full_steps;                 /* a partial has 4 on both */
    bool busy_ends_wait;            /* BUSY may end the refresh wait, see test_busy_gate() */
} keep_t;

static int a1_busy_at = -1, a1_busy_n;   /* BUSY low at check a1_busy_at (0-based), n times */

static void exp_put(const uint16_t *seq, int n)
{
    while (n-- > 0) exp_tr[n_exp++] = *seq++;
}
#define EXP_PUT(...) do { static const uint16_t q_[] = { __VA_ARGS__ }; \
    exp_put(q_, (int)(sizeof q_ / sizeof q_[0])); } while (0)

static void ln_put_table(uint8_t reg, int idx)
{
    int i;
    exp_tr[n_exp++] = C(reg);
    for (i = 0; i < 15; i++) exp_tr[n_exp++] = D(eink_lut_ln[idx][i]);
}

static void ln_put_plane(uint8_t reg, const uint8_t *f)      /* 0 = black, pad 80 */
{
    int i;
    exp_tr[n_exp++] = C(reg);
    for (i = 0; i < 17; i++) exp_tr[n_exp++] = D((uint8_t)~f[i]);
    exp_tr[n_exp++] = D(0x80);
}

static void ln_expect(const uint8_t *f, bool full)
{
    n_exp = 0;
    exp_lost = false;
    EXP_PUT(T_RST_LOW, T_RESET, C(0x04), T_MS + 100, C(0x00), D(0x0F), C(0x01), D(0x46), D(0x46));
    if (full) {
        EXP_PUT(C(0x03), D(0x00), C(0x30), D(0x05), C(0x30), D(0x07));
        ln_put_table(0x20, 5);
        ln_put_table(0x23, 6);
        ln_put_table(0x26, 7);
        ln_put_plane(0x18, f);
        ln_put_plane(0x1C, f);
        EXP_PUT(C(0x12), T_MS + 3500);
    } else {
        EXP_PUT(C(0x03), D(0x06), C(0x15), D(0x00), D(0x87), D(0x00), C(0x30), D(0x07));
        ln_put_table(0x20, 0);
        ln_put_table(0x23, 1);
        ln_put_table(0x24, 2);
        ln_put_table(0x25, 3);
        ln_put_table(0x26, 4);
        ln_put_plane(0x1C, exp_prev);
        ln_put_plane(0x18, f);
        EXP_PUT(C(0x12), T_MS + 1500);
    }
    EXP_PUT(C(0x02), D(0x03), T_MS + 100);
}

static const keep_t keep_ln = { ln_expect, 1, 4, true };

/* One update as the app does it: start, at most max_steps steps. Returns the last step's
 * wait (0 = the job has ended). BUSY is low as a1_busy_at / a1_busy_n say. Each check that
 * finds BUSY high reads it once, so check number and read number agree up to the first low
 * one. */
static uint32_t keep_update(eink_job_t *j, const uint8_t *f, bool full, int max_steps)
{
    uint32_t ms = 1;
    memcpy(exp_prev, j->prev, sizeof exp_prev);
    n_trace = 0; rst_falls = 0; delay_us_sum = 0;
    busy_reads = 0; busy_low_at = a1_busy_at; busy_low_n = a1_busy_n;
    eink_job_start(j, f, full);
    while (max_steps-- > 0 && (ms = eink_job_step(j)) != 0) trace_put((uint16_t)(T_MS + ms));
    return ms;
}

static void keep_check(const char *what, const eink_job_t *j, const uint8_t *f, bool full,
                       const keep_t *panel)
{
    int i;
    panel->expect(f, full);
    CHECK((j->full != 0) == full, "%s: full %d", what, j->full);
    CHECK(eink_job_gave_up(j) == exp_lost, "%s: gave up %d", what, eink_job_gave_up(j));
    CHECK(rst_falls == (full ? 1 : panel->partial_resets), "%s: %d RST falling edges", what, rst_falls);
    CHECK(n_trace == n_exp, "%s: %d trace entries, expected %d", what, n_trace, n_exp);
    for (i = 0; i < n_trace && i < n_exp; i++)
        if (trace[i] != exp_tr[i]) {
            CHECK(0, "%s: entry %d differs", what, i);
            break;
        }
    CHECK(delay_us_sum < 500, "%s: busy-wait of %u us after the last step", what,
          (unsigned)delay_us_sum);
    if (!exp_lost) CHECK(memcmp(j->prev, f, EINK_FRAME_BYTES) == 0, "%s: prev = frame", what);
}

/* A job that has to end, checked. */
static void keep_run(const char *what, eink_job_t *j, const uint8_t *f, bool ask_full, bool full,
                     const keep_t *panel)
{
    CHECK(keep_update(j, f, ask_full, 16) == 0, "%s: does not end", what);
    keep_check(what, j, f, full, panel);
}

/* A job lost after k steps: the next one is a full refresh, whatever was asked for; once
 * that one has ended, partials are possible again. */
static void keep_lost_jobs(eink_job_t *j, const uint8_t *f1, const uint8_t *f2, const uint8_t *f3,
                           const keep_t *panel)
{
    int full, k;
    for (full = 0; full < 2; full++)
        for (k = 0; k < (full ? panel->full_steps : 4); k++) {
            CHECK(keep_update(j, f1, full != 0, k) != 0, "a job of %d steps ended", k);
            CHECK(!eink_job_gave_up(j), "a lost job is not one given up");
            keep_run("job after a lost one", j, f2, false, true, panel);
            keep_run("partial after the repair", j, f3, false, false, panel);
        }
}

/* 12:34 and 12:35 with the configured panel's map, and a pattern that uses every byte. */
static void keep_frames(const char *name, uint8_t *f1, uint8_t *f2, uint8_t *f3)
{
    eink_state_t s;
    int i;
    base_state(&s);
    eink_render(&s, f1);
    s.minute = 35;
    eink_render(&s, f2);
    for (i = 0; i < EINK_FRAME_BYTES; i++) f3[i] = (uint8_t)(0x3C + 11 * i);
    CHECK(memcmp(f1, f2, EINK_FRAME_BYTES) != 0, "%s: 12:34 and 12:35 differ", name);
}

/* One job step by step: a late render is taken until the frame's first write (step 1), the
 * step prev_step (0-based) sets prev, BUSY shortens no wait of A1 (LN: test_busy_gate()), and
 * stepping the ended job sends nothing. The frame shown is f2; the job's words are left in trace[]. */
static void keep_late_render(const char *name, eink_job_t *j, const uint8_t *f1, const uint8_t *f2,
                             const uint8_t *f3, bool full, int prev_step, const keep_t *panel)
{
    uint8_t old[EINK_FRAME_BYTES];
    int k, n = full ? panel->full_steps : 4;

    memcpy(old, j->prev, sizeof old);
    n_trace = 0;
    eink_job_start(j, f3, full);
    CHECK(eink_job_set_frame(j, f1), "%s: late render before step 0", name);
    for (k = 0; k < n; k++) {
        uint32_t ms = eink_job_step(j);
        CHECK((ms == 0) == (k == n - 1), "%s: %d steps, ended at %d", name, n, k);
        if (!panel->busy_ends_wait)
            CHECK(!eink_job_wait_on_busy(j) && !eink_job_busy_applies(j), "%s: BUSY used, step %d", name, k);
        CHECK(eink_job_frame_unsent(j) == (k == 0), "%s: frame unsent after step %d", name, k);
        CHECK(eink_job_set_frame(j, k == 0 ? f2 : f3) == (k == 0), "%s: late render, step %d", name, k);
        CHECK(memcmp(j->prev, k < prev_step ? old : f2, sizeof old) == 0, "%s: prev after step %d",
              name, k);
    }
    k = n_trace;
    CHECK(eink_job_step(j) == 0 && eink_job_step(j) == 0 && n_trace == k,
          "%s: nothing after the end", name);
}

/* The blocking wrappers take the same path: a full first, then a partial. */
static void keep_wrappers(const char *name, const eink_config_t *cfg, const uint8_t *f1,
                          const uint8_t *f2, uint32_t full_ms, uint32_t partial_ms,
                          const keep_t *panel)
{
    CHECK(eink_init(cfg) == 0, "%s: init, wrappers", name);
    n_trace = 0; total_ms = 0;
    eink_update(f1, false);
    CHECK(total_ms == full_ms, "%s: first blocking update %u ms", name, (unsigned)total_ms);
    n_trace = 0; total_ms = 0; rst_falls = 0;
    eink_update(f2, false);
    CHECK(total_ms == partial_ms && rst_falls == panel->partial_resets,
          "%s: blocking partial %u ms, %d resets", name, (unsigned)total_ms, rst_falls);
}

static void test_ln(void)
{
    eink_config_t cfg;
    eink_job_t j;
    uint8_t f1[EINK_FRAME_BYTES], f2[EINK_FRAME_BYTES], f3[EINK_FRAME_BYTES];
    int i, full;

    eink_default_config(&cfg, EINK_PANEL_LN);
    reset_times_clear();
    trace_delays = true;
    n_trace = 0; rst_falls = 0; n_words = 0;
    CHECK(eink_init(&cfg) == 0, "LN: init");
    CHECK(rst_falls == 1 && n_words == 0 && trace[n_trace - 1] == T_RESET,
          "LN: init pulses reset once");
    keep_frames("LN", f1, f2, f3);

    /* the first job is a full refresh although a partial is asked for, then partials */
    memset(&j, 0, sizeof j);
    keep_run("LN first job", &j, f1, false, true, &keep_ln);
    CHECK(busy_reads == 0, "LN full: BUSY read %d times", busy_reads);
    keep_run("LN partial", &j, f2, false, false, &keep_ln);
    CHECK(busy_reads == 0, "LN partial: BUSY read %d times", busy_reads);
    keep_run("LN second partial", &j, f1, false, false, &keep_ln);
    keep_run("LN full", &j, f3, true, true, &keep_ln);
    keep_run("LN partial after a full", &j, f2, false, false, &keep_ln);

    check_rest("LN partial");

    keep_lost_jobs(&j, f1, f2, f3, &keep_ln);
    /* a new configuration also starts with a full */
    CHECK(eink_init(&cfg) == 0, "LN: init again");
    keep_run("LN first job after init", &j, f1, false, true, &keep_ln);

    for (full = 0; full < 2; full++) {
        keep_late_render("LN", &j, f1, f2, f3, full != 0, 1, &keep_ln);
        for (i = 0; i < n_trace && trace[i] != C(0x18); i++) { }    /* the late frame is what it sends */
        CHECK(i + 18 < n_trace && trace[i + 1] == D((uint8_t)~f2[0]) &&
              trace[i + 17] == D((uint8_t)~f2[16]), "LN: late frame");
        while (++i < n_trace) CHECK(trace[i] != C(0x18), "LN: the frame is sent twice");
    }
    /* stepping an ended job does not vouch for one started and lost meanwhile */
    {
        eink_job_t lost;
        memset(&lost, 0, sizeof lost);
        eink_job_start(&lost, f1, false);
        CHECK(eink_job_step(&j) == 0, "LN: an ended job stepped again");
        keep_run("LN after an ended job was stepped", &j, f2, false, true, &keep_ln);
    }

    keep_wrappers("LN", &cfg, f1, f2, 100 + 3500 + 100, 100 + 1500 + 100, &keep_ln);

    check_inputs("LN");
    check_reset_times("LN");
    trace_delays = false;

    /* back to WF: partials stay partials */
    eink_default_config(&cfg, EINK_PANEL_WF);
    CHECK(eink_init(&cfg) == 0, "back to WF");
    eink_job_start(&j, f1, false);
    CHECK(!j.full, "WF: a first partial stays a partial");
    eink_clear();                       /* leave the wrappers' prev all off */
}

/* ---- A1: stock's own sequence, other pin roles, BUSY ---- */
#define A1_T C(0x7B), C(0x81), C(0xE4), C(0xE7), C(0x0E)
#define A1_POLL_MS  50              /* the driver's wait while BUSY is low ... */
#define A1_POLL_MAX 60              /* ... and how many of them it takes in a row */

static int a1_checks;               /* checks put so far */

/* A place where the driver needs BUSY high. */
static void a1_put_check(void)
{
    int i;
    if (a1_checks++ != a1_busy_at) return;
    for (i = 0; i < a1_busy_n && i < A1_POLL_MAX; i++) exp_tr[n_exp++] = T_MS + A1_POLL_MS;
    exp_lost = a1_busy_n > A1_POLL_MAX;
}

static void a1_put_transfer(const uint8_t *f)
{
    int i, k;
    a1_put_check();
    if (exp_lost) return;
    EXP_PUT(C(0xAC), C(0x2B));
    a1_put_check();
    if (exp_lost) return;
    EXP_PUT(C(0x40), C(0xA9), C(0xA8));
    for (i = 0; i < 15; i++) {      /* line i * 8 + k = bit k */
        uint8_t v = 0;
        for (k = 0; k < 8; k++)
            if ((f[i] << k) & 0x80) v = (uint8_t)(v + (1 << k));
        exp_tr[n_exp++] = D(v);
    }
    EXP_PUT(D(0x00), C(0xAB), C(0xAA), C(0xAF), T_DELAY + 30);
}

static void a1_put_power_off(void)
{
    a1_put_check();
    if (!exp_lost) EXP_PUT(C(0xAE), C(0x28), C(0xAD));
}

static void a1_expect(const uint8_t *f, bool full)
{
    n_exp = 0;
    a1_checks = 0;
    exp_lost = false;
    if (full) EXP_PUT(T_DELAY + 1, T_RST_LOW, T_DELAY + 1, T_RESET);
    EXP_PUT(C(0x2B), T_DELAY + 10, C(0xA7), T_DELAY + 10, C(0xE0), A1_T, T_MS + 100);
    if (full) {
        EXP_PUT(C(0x82), C(0x30), C(0x40), C(0xB0), C(0xC0), C(0x90), C(0x64), A1_T);
        a1_put_transfer(f);
        if (exp_lost) return;
        EXP_PUT(T_MS + 2000);
        a1_put_power_off();         /* the second pass follows without a wait */
        if (exp_lost) return;
    }
    EXP_PUT(C(0x82), C(0x80), C(0x00), C(0xC0), C(0x80), C(0x80), C(0x62), A1_T);
    a1_put_transfer(f);
    if (exp_lost) return;
    EXP_PUT(T_MS + 1500);
    a1_put_power_off();
    if (exp_lost) return;
    EXP_PUT(T_MS + 100);
}

static const keep_t keep_a1 = { a1_expect, 0, 5, false };

/* BUSY low at one check of a job, n times */
static void a1_busy_case(eink_job_t *j, const uint8_t *shown, const uint8_t *f, const uint8_t *next,
                         bool full, int at, int n)
{
    char what[64];
    uint8_t old[EINK_FRAME_BYTES];

    a1_busy_at = -1; a1_busy_n = 0;
    CHECK(keep_update(j, shown, false, 16) == 0, "A1: job before the BUSY case ends");
    memcpy(old, j->prev, sizeof old);
    a1_busy_at = at; a1_busy_n = n;
    snprintf(what, sizeof what, "A1 %s, BUSY low %d x at check %d", full ? "full" : "partial", n, at);
    CHECK(keep_update(j, f, full, 200) == 0, "%s: does not end", what);
    keep_check(what, j, f, full, &keep_a1);
    CHECK(exp_lost == (n > A1_POLL_MAX), "%s: the case does not reach the check", what);
    if (exp_lost) CHECK(memcmp(j->prev, old, sizeof old) == 0, "%s: prev changed", what);
    CHECK(!eink_job_frame_unsent(j), "%s: phase after the end", what);
    n_trace = 0;
    CHECK(eink_job_step(j) == 0 && n_trace == 0, "%s: stepped after the end", what);
    a1_busy_at = -1; a1_busy_n = 0;
    keep_run(n > A1_POLL_MAX ? "A1 job after one given up" : "A1 partial after a late BUSY", j, next,
             false, n > A1_POLL_MAX, &keep_a1);
}

/* The stub on A1's pins, BUSY high, and the panel configured (its reset pulse in trace[]). */
static void a1_enter(eink_config_t *cfg)
{
    bus = &roles_a1;
    trace_delays = true;
    lvl[BOARD_EINK_BUSY_PORT][BOARD_EINK_BUSY_PIN] = true;
    a1_busy_at = -1; a1_busy_n = 0; busy_low_n = 0;
    eink_default_config(cfg, EINK_PANEL_A1);
    n_trace = 0; n_words = 0; rst_falls = 0; stray_scl = 0; cs_falls = 0; delay_us_sum = 0;
    CHECK(eink_init(cfg) == 0, "A1: init");
}

/* Back to WF, for the tests that follow. */
static void a1_leave(void)
{
    eink_config_t cfg;
    bus = &roles_wf;
    trace_delays = false;
    lvl[BOARD_EINK_BUSY_PORT][BOARD_EINK_BUSY_PIN] = false;
    eink_default_config(&cfg, EINK_PANEL_WF);
    CHECK(eink_init(&cfg) == 0, "back to WF");
    eink_clear();                       /* leave the wrappers' prev all off */
}

static void test_a1(void)
{
    eink_config_t cfg;
    eink_job_t j;
    uint8_t f1[EINK_FRAME_BYTES], f2[EINK_FRAME_BYTES], f3[EINK_FRAME_BYTES];
    int i, full;

    memset(lvl, 0, sizeof lvl);     /* as after power-on: no pin driven yet */
    memset(is_out, 0, sizeof is_out);
    lvl[2][3] = true;               /* the unused pin floats high: init must drive it low */
    a1_enter(&cfg);
    CHECK(rst_falls == 1 && n_trace >= 3 && trace[n_trace - 1] == T_RESET &&
          trace[n_trace - 2] == T_DELAY + 1 && trace[n_trace - 3] == T_RST_LOW,
          "A1: init pulses reset once, 1 ms");
    CHECK(stray_scl == 0 && cs_falls == 0 && n_words == 0 && bitcnt == 0,
          "A1: init clocks nothing (%d stray edges)", stray_scl);
    keep_frames("A1", f1, f2, f3);

    /* the first job is a full refresh although a partial is asked for, then partials */
    memset(&j, 0, sizeof j);
    keep_run("A1 first job", &j, f1, false, true, &keep_a1);
    CHECK(busy_reads == 6, "A1 full: BUSY read %d times", busy_reads);
    keep_run("A1 partial", &j, f2, false, false, &keep_a1);
    CHECK(busy_reads == 3, "A1 partial: BUSY read %d times", busy_reads);
    keep_run("A1 full", &j, f3, true, true, &keep_a1);
    keep_run("A1 partial after a full", &j, f1, false, false, &keep_a1);
    {   /* the image bytes of 12:34 / 20.1 C / 58 % once more, written out */
        static const uint16_t img[] = { C(0xA8), D(0xDD), D(0x7F), D(0xBE), D(0x7B), D(0x70),
            D(0x33), D(0xD8), D(0x37), D(0x7E), D(0x1A), D(0), D(0), D(0), D(0), D(0), D(0), C(0xAB) };
        for (i = 0; i < n_trace && trace[i] != img[0]; i++) {}
        CHECK(i + 18 <= n_trace && memcmp(&trace[i], img, sizeof img) == 0, "A1: image of 12:34");
    }

    /* between updates the pins stay driven, SDA at the last bit of AD */
    CHECK(pin_level(bus->rst) && pin_level(bus->cs) && pin_level(bus->scl) && pin_level(bus->sda),
          "A1: idle levels high");
    CHECK(!lvl[2][3], "A1: P2_3 low");
    CHECK(pin_out(bus->rst) && pin_out(bus->cs) && pin_out(bus->scl) && pin_out(bus->sda) &&
          is_out[2][3] && n_inputs == 0, "A1: every pin stays an output");
    n_trace = 0;
    eink_power_off();
    CHECK(n_trace == 3 && trace[0] == C(0xAE) && trace[1] == C(0x28) && trace[2] == C(0xAD),
          "A1: eink_power_off");

    keep_lost_jobs(&j, f1, f2, f3, &keep_a1);

    for (full = 0; full < 2; full++)
        keep_late_render("A1", &j, f1, f2, f3, full != 0, full ? 3 : 2, &keep_a1);

    keep_wrappers("A1", &cfg, f1, f2, 100 + 2000 + 1500 + 100, 100 + 1500 + 100, &keep_a1);
    a1_leave();
}

/* Late render while the job waits for BUSY: before AC (k = 0) and after 2B (k = 1) the frame
 * has not gone out, the newest one is sent, once per pass. */
static void a1_busy_late_render(eink_job_t *j, const uint8_t *f1, const uint8_t *f2, const uint8_t *f3)
{
    int i, k, full;

    for (full = 0; full < 2; full++)
        for (k = 0; k < 2; k++) {
            CHECK(keep_update(j, f3, false, 16) == 0, "A1: job before a late render");
            busy_reads = 0; busy_low_at = k; busy_low_n = 3;
            n_trace = 0; delay_us_sum = 0;
            eink_job_start(j, f3, full != 0);
            trace_put((uint16_t)(T_MS + eink_job_step(j)));
            for (i = 0; i < 3; i++) {
                uint32_t ms = eink_job_step(j);
                CHECK(ms == A1_POLL_MS, "A1: late render, poll %d", i);
                trace_put((uint16_t)(T_MS + ms));
                CHECK(eink_job_frame_unsent(j) && eink_job_set_frame(j, i == 2 ? f2 : f1),
                      "A1: late render refused at poll %d", i);
            }
            CHECK(eink_job_step(j) == (full ? 2000u : 1500u), "A1: frame sent after the polls");
            trace_put((uint16_t)(T_MS + (full ? 2000 : 1500)));
            CHECK(!eink_job_set_frame(j, f3), "A1: late render after the image");
            {
                uint32_t ms;
                while ((ms = eink_job_step(j)) != 0) trace_put((uint16_t)(T_MS + ms));
            }
            rst_falls = full ? 1 : 0;
            a1_busy_at = k; a1_busy_n = 3;
            keep_check("A1 late render during a BUSY wait", j, f2, full != 0, &keep_a1);
            a1_busy_at = -1; a1_busy_n = 0;
        }
    /* prev waits for the power-down, too */
    busy_reads = 0; busy_low_at = 2; busy_low_n = 2;
    eink_job_start(j, f1, false);
    (void)eink_job_step(j);
    (void)eink_job_step(j);
    for (i = 0; i < 2; i++) {
        CHECK(eink_job_step(j) == A1_POLL_MS, "A1: power-down waits");
        CHECK(memcmp(j->prev, f2, EINK_FRAME_BYTES) == 0, "A1: prev before the refresh is over");
    }
    CHECK(eink_job_step(j) == 100, "A1: power-down");
    CHECK(eink_job_step(j) == 0, "A1: end");
    busy_low_n = 0;
}

static void test_a1_busy(void)
{
    eink_config_t cfg;
    eink_job_t j;
    uint8_t f1[EINK_FRAME_BYTES], f2[EINK_FRAME_BYTES], f3[EINK_FRAME_BYTES];
    int i, k, full;

    a1_enter(&cfg);
    keep_frames("A1", f1, f2, f3);
    memset(&j, 0, sizeof j);
    a1_busy_late_render(&j, f1, f2, f3);

    /* BUSY low at each check: once, as long as the driver waits, and longer */
    for (full = 0; full < 2; full++)
        for (k = 0; k < (full ? 6 : 3); k++) {
            a1_busy_case(&j, f1, f2, f3, full != 0, k, 1);
            a1_busy_case(&j, f1, f2, f3, full != 0, k, A1_POLL_MAX);
            a1_busy_case(&j, f1, f2, f3, full != 0, k, A1_POLL_MAX + 1);
        }
    /* every check has the whole bound for itself, also in the job after one given up */
    a1_busy_case(&j, f1, f2, f3, false, 0, A1_POLL_MAX + 1);
    busy_reads = 0; busy_low_at = 0; busy_low_n = A1_POLL_MAX;
    eink_job_start(&j, f1, false);
    (void)eink_job_step(&j);                            /* init */
    for (i = 0; i < A1_POLL_MAX; i++) CHECK(eink_job_step(&j) == A1_POLL_MS, "A1: poll %d", i);
    busy_low_at = busy_reads + 1;                       /* after AC 2B */
    for (i = 0; i < A1_POLL_MAX; i++) CHECK(eink_job_step(&j) == A1_POLL_MS, "A1: 2nd poll %d", i);
    CHECK(eink_job_step(&j) == 1500, "A1: sent after two long waits");
    while (eink_job_step(&j) != 0) {}
    /* the line dead from the start, first job after init */
    CHECK(eink_init(&cfg) == 0, "A1: init, BUSY dead");
    lvl[BOARD_EINK_BUSY_PORT][BOARD_EINK_BUSY_PIN] = false;
    for (i = 0; i < 2; i++) {
        uint32_t ms, total = 0;
        busy_low_n = 0;
        eink_job_start(&j, f1, false);
        CHECK(j.full, "A1: BUSY dead: a full each time");
        while ((ms = eink_job_step(&j)) != 0 && total < 60000) total += ms;
        CHECK(total == 100 + 3000 && eink_job_gave_up(&j), "A1: BUSY dead: job ends after %u ms",
              (unsigned)total);
    }
    a1_leave();
}

/* Only types with a sequence are accepted, and NULL is not. A refusal changes nothing: no reset,
 * and the panel configured before (W2 here, with waits of its own) stays in use. */
static void test_init_types(void)
{
    eink_state_t s;
    eink_config_t cfg;
    eink_job_t j;
    uint8_t f[EINK_FRAME_BYTES];
    int t;

    base_state(&s);
    memset(&j, 0, sizeof j);
    for (t = 0; t < 16; t++) {
        bool ok = t == EINK_PANEL_WF || t == EINK_PANEL_W2 || t == EINK_PANEL_W3;
        if (t == EINK_PANEL_LN || t == EINK_PANEL_A1)
            continue;                   /* accepted too, see test_ln() and test_a1() */
        eink_default_config(&cfg, EINK_PANEL_W2);
        cfg.partial_wait_ms = 1234;
        CHECK(eink_init(&cfg) == 0, "init W2");
        n_trace = 0;
        eink_default_config(&cfg, (eink_panel_t)t);
        CHECK(eink_init(&cfg) == (ok ? 0 : -1), "type %d %s", t, ok ? "refused" : "accepted");
        CHECK(n_trace == (ok ? 1 : 0), "type %d: %d resets", t, n_trace);
        eink_render(&s, f);
        cmp_frame("WF map, also after a refused type", f, exp_1234);
        eink_job_start(&j, f, false);
        (void)eink_job_step(&j);
        n_words = 0;
        CHECK(eink_job_step(&j) == (ok ? 2500u : 1234u), "type %d: whose waits", t);
        if (!ok)
            (void)expect_lut(13, 1, 0x20, 3, "still W2's waveforms");   /* after the registers */
    }
    eink_default_config(&cfg, EINK_PANEL_WF);
    CHECK(eink_init(&cfg) == 0, "back to WF");
    n_trace = 0;
    CHECK(eink_init(NULL) == -1 && n_trace == 0, "NULL refused, no reset");
}

/* ---------------- prev: the old plane 1C of a partial ---------------- */
/* Data of the nth (0-based) plane `reg` in words[]: 17 bytes and the pad. */
static bool plane_at(uint8_t reg, int nth, uint8_t out[EINK_FRAME_BYTES], uint8_t *pad)
{
    int i, k;
    for (i = 0; i + 18 < n_words; i++) {
        if (words[i] != C(reg) || nth-- > 0)
            continue;
        for (k = 0; k < EINK_FRAME_BYTES; k++) {
            if ((words[i + 1 + k] & 0x100) == 0) return false;
            out[k] = (uint8_t)words[i + 1 + k];
        }
        if ((words[i + 18] & 0x100) == 0) return false;
        *pad = (uint8_t)words[i + 18];
        return true;
    }
    return false;
}

static int count_cmd(uint8_t reg)
{
    int i, n = 0;
    for (i = 0; i < n_words; i++) n += words[i] == C(reg);
    return n;
}

static void run_job(eink_job_t *j, const uint8_t *f, bool full)
{
    int guard = 0;
    n_words = 0;
    eink_job_start(j, f, full);
    while (eink_job_step(j) != 0 && guard++ < 16) {}
    CHECK(guard < 16 && !eink_job_gave_up(j), "job does not end");
}

/* the partial wrote 1C[exp, FF] and then 18[f, FF], in that order, right before DRF */
static void check_old_plane(const char *what, const uint8_t *exp, const uint8_t *f)
{
    uint8_t got[EINK_FRAME_BYTES], pad = 0;
    int i, i1c = -1, i18 = -1;
    CHECK(plane_at(0x1C, 0, got, &pad), "%s: no 1C plane", what);
    CHECK(memcmp(got, exp, EINK_FRAME_BYTES) == 0 && pad == 0xFF, "%s: 1C plane / pad %02X",
          what, pad);
    CHECK(plane_at(0x18, 0, got, &pad) && memcmp(got, f, EINK_FRAME_BYTES) == 0 && pad == 0xFF,
          "%s: 18 plane", what);
    CHECK(count_cmd(0x1C) == 1 && count_cmd(0x18) == 1, "%s: one 1C and one 18", what);
    for (i = 0; i < n_words; i++) {
        if (words[i] == C(0x1C)) i1c = i;
        if (words[i] == C(0x18)) i18 = i;
    }
    CHECK(i1c >= 0 && i18 == i1c + 19 && i18 + 19 < n_words && words[i18 + 19] == C(0x12),
          "%s: 1C, then 18, then DRF", what);
}

static void test_prev(void)
{
    eink_job_t j;
    uint8_t f1[EINK_FRAME_BYTES], f2[EINK_FRAME_BYTES], f3[EINK_FRAME_BYTES];
    uint8_t f4[EINK_FRAME_BYTES], pat[EINK_FRAME_BYTES];
    static const uint8_t off[EINK_FRAME_BYTES];
    int i;
    uint32_t ms;

    for (i = 0; i < EINK_FRAME_BYTES; i++) {
        f1[i] = (uint8_t)(0x11 * (i + 1));
        f2[i] = (uint8_t)(0xC3 ^ i);
        f3[i] = (uint8_t)(0x5A + 7 * i);
        f4[i] = (uint8_t)~f1[i];
        pat[i] = (uint8_t)(0xE7 - i);
    }

    /* after boot: the app's job is retained and zeroed -> 1C = all off */
    memset(&j, 0, sizeof j);
    run_job(&j, f1, false);
    check_old_plane("first partial after boot", off, f1);
    CHECK(memcmp(j.prev, f1, sizeof f1) == 0, "prev = frame after a partial");

    /* partial after partial: 1C = the first partial's frame */
    run_job(&j, f2, false);
    check_old_plane("partial after partial", f1, f2);
    CHECK(memcmp(j.prev, f2, sizeof f2) == 0, "prev = second frame");

    /* full, then partial: 1C = the full's frame; the full itself is unchanged (no extra
     * plane: 18 and 1C once per pass) */
    run_job(&j, f3, true);
    CHECK(count_cmd(0x1C) == 2 && count_cmd(0x18) == 2, "full: one 18 and one 1C per pass");
    CHECK(memcmp(j.prev, f3, sizeof f3) == 0, "prev = frame after a full");
    run_job(&j, f4, false);
    check_old_plane("partial after full", f3, f4);

    /* eink_job_start never touches prev */
    memcpy(j.prev, pat, sizeof pat);
    eink_job_start(&j, f1, false);
    CHECK(memcmp(j.prev, pat, sizeof pat) == 0, "eink_job_start keeps prev (partial)");
    eink_job_start(&j, f1, true);
    CHECK(memcmp(j.prev, pat, sizeof pat) == 0, "eink_job_start keeps prev (full)");

    /* partial abandoned before DRF: prev unchanged; after DRF: prev = frame */
    eink_job_start(&j, f1, false);
    ms = eink_job_step(&j);                       /* reset + PON */
    CHECK(ms == 100 && memcmp(j.prev, pat, sizeof pat) == 0, "before DRF: prev unchanged");
    ms = eink_job_step(&j);                       /* planes + DRF, then abandoned */
    CHECK(ms == 2500 && memcmp(j.prev, f1, sizeof f1) == 0, "right after DRF: prev = frame");

    /* full abandoned between the passes: prev stays at the old frame (documented) */
    memcpy(j.prev, pat, sizeof pat);
    eink_job_start(&j, f2, true);
    for (i = 0; i < 3; i++) eink_job_step(&j);    /* pass 1: reset+PON, DRF, POF */
    CHECK(memcmp(j.prev, pat, sizeof pat) == 0, "full: prev not set by pass 1");
    eink_job_step(&j);                            /* pass 2 reset + PON */
    CHECK(memcmp(j.prev, pat, sizeof pat) == 0, "full: prev not set before pass 2's DRF");
    eink_job_step(&j);                            /* pass 2 DRF */
    CHECK(memcmp(j.prev, f2, sizeof f2) == 0, "full: prev = frame right after pass 2's DRF");

    /* the blocking wrappers share one job: partials chain */
    eink_clear();
    n_words = 0;
    eink_update(f1, false);
    check_old_plane("blocking partial after eink_clear", off, f1);
    n_words = 0;
    eink_update(f2, false);
    check_old_plane("blocking partial after a blocking partial", f1, f2);
    eink_update(f3, true);
    n_words = 0;
    eink_update(f4, false);
    check_old_plane("blocking partial after a blocking full", f3, f4);
    eink_clear();                                 /* leave the wrappers' prev all off */
}

#if defined (APP_EINK_TEST) && APP_EINK_TEST
/* ---------------- test jobs (make EINK_TEST=1) ---------------- */
static uint16_t ref_trace[4096];
static int n_ref;
static uint32_t ref_ms;

static void trace_reset(void) { n_trace = 0; n_words = 0; total_ms = 0; rst_falls = 0; }

static void save_ref(void)
{
    memcpy(ref_trace, trace, sizeof(uint16_t) * (size_t)n_trace);
    n_ref = n_trace;
    ref_ms = total_ms;
}

static bool same_as_ref(void)
{
    return n_trace == n_ref && total_ms == ref_ms &&
           memcmp(trace, ref_trace, sizeof(uint16_t) * (size_t)n_trace) == 0;
}

/* one zero-initialised job for all runs, as the app's retained tjob: base.prev carries over */
static eink_tjob_t tj;

static void run_tjob(uint8_t mode, uint8_t flags, uint8_t pad, const uint8_t *f, const uint8_t *p2)
{
    uint32_t ms;
    int guard = 0;
    eink_tjob_start(&tj, mode, flags, pad, f, p2);
    while ((ms = eink_tjob_step(&tj)) != 0 && guard++ < 16)
        total_ms += ms;
    CHECK(guard < 16, "test job does not end");
}

/* expected partial: [RESET] [PON] regs+LUTs [1C p2 pad] 18 f pad, DRF, POF */
static void check_partial(const char *what, bool reset, bool pon, const uint8_t *f,
                          const uint8_t *p2, uint8_t pad)
{
    static const uint16_t regs[] = { C(0x00), D(0x0B), C(0x01), D(0x46), D(0x46),
        C(0x03), D(0x06), C(0x30), D(0x03), C(0x15), D(0x00), D(0x87), D(0x01) };
    static const uint16_t tail[] = { C(0x12), C(0x02), D(0x03) };
    uint16_t exp[512];
    int n = 0, i, k;
    static const uint8_t lut_reg[5] = { 0x20, 0x23, 0x24, 0x25, 0x26 };
    static const uint8_t lut_slice[5] = { 3, 3, 5, 4, 3 };

    if (reset) exp[n++] = T_RESET;
    if (pon) exp[n++] = C(0x04);
    for (i = 0; i < (int)(sizeof regs / sizeof regs[0]); i++) exp[n++] = regs[i];
    for (k = 0; k < 5; k++) {
        exp[n++] = C(lut_reg[k]);
        for (i = 0; i < 15; i++) exp[n++] = D(eink_lut[0][lut_slice[k]][i]);
    }
    if (p2) {
        exp[n++] = C(0x1C);
        for (i = 0; i < 17; i++) exp[n++] = D(p2[i]);
        exp[n++] = D(pad);
    }
    exp[n++] = C(0x18);
    for (i = 0; i < 17; i++) exp[n++] = D(f[i]);
    exp[n++] = D(pad);
    for (i = 0; i < 3; i++) exp[n++] = tail[i];

    CHECK(n_trace == n, "%s: %d trace entries, expected %d", what, n_trace, n);
    for (i = 0; i < n && i < n_trace; i++)
        if (trace[i] != exp[i]) {
            CHECK(0, "%s: entry %d differs", what, i);
            break;
        }
    CHECK(rst_falls == (reset ? 1 : 0), "%s: %d RST falling edges", what, rst_falls);
    CHECK(total_ms == 100 + 2500 + 100, "%s: timing %u ms", what, (unsigned)total_ms);
}

static void test_tjob(void)
{
    static const struct { eink_panel_t panel; bool ok; } types[] = {
        { EINK_PANEL_LN, false }, { EINK_PANEL_W2, true }, { EINK_PANEL_W3, true },
        { EINK_PANEL_A1, false }, { EINK_PANEL_WF, true } };
    eink_config_t cfg;
    uint8_t f[EINK_FRAME_BYTES], p2[EINK_FRAME_BYTES];
    static const uint8_t blank[EINK_FRAME_BYTES];
    int i;

    for (i = 0; i < (int)(sizeof types / sizeof types[0]); i++) {
        bus = types[i].panel == EINK_PANEL_A1 ? &roles_a1 : &roles_wf;
        eink_default_config(&cfg, types[i].panel);
        CHECK(eink_init(&cfg) == 0 && eink_tjob_supported() == types[i].ok,
              "test jobs on type %d", (int)types[i].panel);
    }
    eink_default_config(&cfg, EINK_PANEL_WF);
    CHECK(eink_init(&cfg) == 0, "init");
    memset(f, 0, sizeof f);
    eink_frame_set_seg(f, 12, true);
    eink_frame_set_seg(f, 40, true);
    eink_frame_set_seg(f, 135, true);
    for (i = 0; i < EINK_FRAME_BYTES; i++) p2[i] = (uint8_t)(0xA5 ^ i);

    /* PLANE2, pad 0xFF, plane2 = prev: word for word the production partial, incl. the
     * reset (variant E). A full first, so that prev is not all off. */
    eink_update(p2, true);
    trace_reset();
    eink_update(f, false);
    save_ref();
    check_partial("production partial: 1C[prev] 18[frame]", true, true, f, p2, 0xFF);
    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, EINK_TJOB_PLANE2, 0xFF, f, p2);
    CHECK(same_as_ref(), "tjob partial (PLANE2 = prev, pad FF) == eink_job partial");
    CHECK(memcmp(tj.base.prev, f, sizeof f) == 0, "tjob partial sets base.prev");

    /* flags 0, pad 0xFF: the production partial before the 1C fix (variant B): the same
     * words without the 1C plane; it never reads base.prev */
    memset(tj.base.prev, 0x5A, sizeof tj.base.prev);
    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, 0, 0xFF, f, NULL);
    check_partial("partial flags 0 (old production, no 1C)", true, true, f, NULL, 0xFF);
    CHECK(memcmp(tj.base.prev, f, sizeof f) == 0, "flags 0 partial sets base.prev too");

    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, EINK_TJOB_NO_RESET, 0xFF, f, NULL);
    check_partial("partial no reset", false, true, f, NULL, 0xFF);

    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, EINK_TJOB_NO_RESET | EINK_TJOB_NO_PON, 0xFF, f, NULL);
    check_partial("partial no reset, no PON", false, false, f, NULL, 0xFF);

    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, EINK_TJOB_PLANE2, 0xFF, f, p2);
    check_partial("partial + plane 2", true, true, f, p2, 0xFF);

    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, EINK_TJOB_NO_RESET | EINK_TJOB_PLANE2, 0x00, f, p2);
    check_partial("partial no reset + plane 2, pad 00", false, true, f, p2, 0x00);

    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, 0, 0x00, f, NULL);
    check_partial("partial pad 00", true, true, f, NULL, 0x00);

    /* PLANE2 without a plane-2 frame is dropped (the app layer never sends that) */
    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, EINK_TJOB_PLANE2, 0xFF, f, NULL);
    check_partial("partial PLANE2 flag without frame", true, true, f, NULL, 0xFF);

    /* full: the production two-pass sequence; partial knobs ignored */
    trace_reset();
    eink_update(f, true);
    save_ref();
    trace_reset();
    run_tjob(EINK_TJOB_FULL, 0, 0xFF, f, NULL);
    CHECK(same_as_ref(), "tjob full == eink_job full");
    CHECK(memcmp(tj.base.prev, f, sizeof f) == 0, "tjob full sets base.prev");
    trace_reset();
    run_tjob(EINK_TJOB_FULL, EINK_TJOB_FLAGS_ALL & ~EINK_TJOB_DEEP_SLEEP, 0x00, f, p2);
    CHECK(same_as_ref(), "tjob full ignores partial flags / pad / plane 2");

    /* clear: full refresh of the all-off frame = eink_clear() */
    trace_reset();
    eink_clear();
    save_ref();
    trace_reset();
    run_tjob(EINK_TJOB_CLEAR, 0, 0xFF, f, NULL);
    CHECK(same_as_ref(), "tjob clear == eink_clear");
    CHECK(memcmp(tj.base.prev, blank, sizeof blank) == 0, "tjob clear: base.prev all off");
    trace_reset();
    eink_update(blank, true);
    CHECK(same_as_ref(), "eink_clear == full of a blank frame");

    /* deep sleep: production sequence, then 07 A5 and nothing after it */
    {
        static const uint16_t dslp[2] = { C(0x07), D(0xA5) };
        eink_tjob_t j;
        int k;

        memset(&j, 0, sizeof j);
        trace_reset();
        run_tjob(EINK_TJOB_PARTIAL, EINK_TJOB_NO_RESET, 0xFF, f, NULL);
        save_ref();
        for (k = 0; k < n_ref; k++)
            CHECK(ref_trace[k] != C(0x07), "no DSLP without the flag (entry %d)", k);
        trace_reset();
        run_tjob(EINK_TJOB_PARTIAL, EINK_TJOB_NO_RESET | EINK_TJOB_DEEP_SLEEP, 0xFF, f, NULL);
        CHECK(n_trace == n_ref + 2 && memcmp(trace, ref_trace, sizeof(uint16_t) * (size_t)n_ref) == 0 &&
              trace[n_ref] == dslp[0] && trace[n_ref + 1] == dslp[1],
              "partial + DSLP: the partial, then 07 A5 last (%d vs %d entries)", n_trace, n_ref);
        CHECK(n_trace >= 5 && trace[n_trace - 5] == C(0x12) && trace[n_trace - 4] == C(0x02) &&
              trace[n_trace - 3] == D(0x03), "partial + DSLP: DRF, POF 03, then DSLP");
        CHECK(total_ms == ref_ms, "DSLP adds no wait (%u vs %u ms)", (unsigned)total_ms,
              (unsigned)ref_ms);

        /* the job is over: further steps send nothing */
        trace_reset();
        eink_tjob_start(&j, EINK_TJOB_PARTIAL, EINK_TJOB_DEEP_SLEEP, 0xFF, f, NULL);
        while (eink_tjob_step(&j) != 0) {}
        CHECK(j.dslp_sent == 1, "dslp_sent set");
        k = n_trace;
        CHECK(eink_tjob_step(&j) == 0 && eink_tjob_step(&j) == 0 && n_trace == k,
              "after DSLP: nothing more on the bus");

        trace_reset();
        eink_update(f, true);
        save_ref();
        trace_reset();
        run_tjob(EINK_TJOB_FULL, EINK_TJOB_DEEP_SLEEP | EINK_TJOB_NO_RESET, 0xFF, f, NULL);
        CHECK(n_trace == n_ref + 2 && memcmp(trace, ref_trace, sizeof(uint16_t) * (size_t)n_ref) == 0 &&
              trace[n_ref] == dslp[0] && trace[n_ref + 1] == dslp[1],
              "full + DSLP: the production full, then 07 A5 (NO_RESET ignored)");

        trace_reset();
        eink_clear();
        save_ref();
        trace_reset();
        run_tjob(EINK_TJOB_CLEAR, EINK_TJOB_DEEP_SLEEP, 0xFF, f, NULL);
        CHECK(n_trace == n_ref + 2 && trace[n_ref] == dslp[0] && trace[n_ref + 1] == dslp[1],
              "clear + DSLP: eink_clear, then 07 A5");
    }

    /* idle pins: outputs at idle levels without a reset edge */
    trace_reset();
    eink_pins_idle();
    CHECK(rst_falls == 0 && n_trace == 0, "eink_pins_idle: no reset edge, no bus words");
    CHECK(lvl[BOARD_EINK_RST_PORT][BOARD_EINK_RST_PIN], "idle: RST high");
    CHECK(lvl[BOARD_EINK_DCBUSY_PORT][BOARD_EINK_DCBUSY_PIN], "idle: BS high");
    CHECK(lvl[BOARD_EINK_CS_PORT][BOARD_EINK_CS_PIN], "idle: CS high");
    CHECK(!lvl[BOARD_EINK_SCL_PORT][BOARD_EINK_SCL_PIN], "idle: SCL low");

    /* flag RELEASE: inputs after the job, which the next one drives again */
    n_inputs = 0;
    eink_release_pins();
    CHECK(n_inputs == 5 && !pin_out(bus->rst) && sda_in, "eink_release_pins: %d inputs", n_inputs);
    n_inputs = 0;
    eink_pins_idle();
    trace_reset();
    run_tjob(EINK_TJOB_PARTIAL, 0, 0xFF, f, NULL);
    check_partial("partial after a release", true, true, f, NULL, 0xFF);
    check_rest("partial after a release");

    /* eink_init gives a reset (RST low, then the pulse) */
    trace_reset();
    CHECK(eink_init(&cfg) == 0, "re-init");
    CHECK(rst_falls == 1 && n_trace == 1 && trace[0] == T_RESET, "eink_init: one reset pulse (falls %d, trace %d)", rst_falls, n_trace);

    /* refresh-wait phase: after the DRF step, before the POF step */
    {
        eink_tjob_t j;
        static const uint8_t part_exp[] = { 0, 1, 0, 0 }, full_exp[] = { 0, 1, 0, 0, 2, 0, 0 };
        int k;
        uint32_t ms;
        memset(&j, 0, sizeof j);
        eink_tjob_start(&j, EINK_TJOB_PARTIAL, 0, 0xFF, f, NULL);
        CHECK(eink_tjob_in_refresh(&j) == 0, "partial: not in refresh before step 0");
        for (k = 0; k < 4; k++) {
            ms = eink_tjob_step(&j);
            CHECK(eink_tjob_in_refresh(&j) == part_exp[k], "partial in_refresh after step %d", k);
            if (part_exp[k]) CHECK(ms == 2500, "partial refresh wait %u", (unsigned)ms);
            if (ms == 0) break;
        }
        CHECK(k == 3, "partial: 4 steps");
        eink_tjob_start(&j, EINK_TJOB_FULL, 0, 0xFF, f, NULL);
        for (k = 0; k < 7; k++) {
            ms = eink_tjob_step(&j);
            CHECK(eink_tjob_in_refresh(&j) == full_exp[k], "full in_refresh after step %d", k);
            if (full_exp[k]) CHECK(ms == 4100, "full refresh wait %u", (unsigned)ms);
            if (ms == 0) break;
        }
        CHECK(k == 6, "full: 7 steps");
    }
}

/* ---------------- controller read-back ---------------- */
static void read_case(const char *what, uint8_t c, uint8_t n, uint8_t rflags,
                      const uint8_t *exp, int exp_clocks)
{
    uint8_t out[16];
    int k;

    memset(out, 0xEE, sizeof out);
    eink_pins_idle();
    trace_reset();
    sda_in = false; sda_in_mode = 0; sda_in_at = -1; rd_clocks = 0; sda_drive_while_in = 0;
    cs_falls = 0;
    eink_read(c, n, rflags, out);
    CHECK(n_trace == 1 && trace[0] == (0x800 | c),
          "%s: one command word %02X with CS held for the read (trace %d: %03X)", what, c,
          n_trace, n_trace ? trace[0] : 0);
    CHECK(cs_falls == 1, "%s: CS low once for the whole transaction (%d)", what, cs_falls);
    CHECK(sda_in_mode == 2, "%s: SDA released with pull-down (%d)", what, sda_in_mode);
    CHECK(sda_in_at == 9, "%s: SDA released after the 9 command clocks, before the first "
          "read clock (at %d)", what, sda_in_at);
    CHECK(rd_clocks == exp_clocks, "%s: %d read clocks (got %d)", what, exp_clocks, rd_clocks);
    CHECK(sda_drive_while_in == 0, "%s: SDA never written while an input", what);
    CHECK(!sda_in && !lvl[BOARD_EINK_SDA_PORT][BOARD_EINK_SDA_PIN],
          "%s: SDA back to an output, low", what);
    CHECK(lvl[BOARD_EINK_CS_PORT][BOARD_EINK_CS_PIN] && !lvl[BOARD_EINK_SCL_PORT][BOARD_EINK_SCL_PIN],
          "%s: CS high, SCL low at the end", what);
    CHECK(rst_falls == 0, "%s: no reset", what);
    for (k = 0; k < (int)(n > EINK_READ_MAX ? EINK_READ_MAX : n); k++)
        CHECK(out[k] == exp[k], "%s: byte %d got %02X exp %02X", what, k, out[k], exp[k]);
    CHECK(out[k] == 0xEE, "%s: nothing written past n", what);
}

static void test_read(void)
{
    static const uint8_t resp[] = { 0xA5, 0x3C, 0x81, 0x7E, 0x01, 0x80, 0xFF, 0x00, 0x55 };
    uint8_t shift1[8], nine[8];
    int i;

    memcpy(rd_resp, resp, sizeof resp);
    for (i = 0; i < 8; i++) shift1[i] = (uint8_t)((resp[i] << 1) | (resp[i + 1] >> 7));
    /* 9-bit words: one skipped bit before each byte of the bit stream */
    for (i = 0; i < 8; i++) {
        int b, base = i * 9 + 1;
        uint8_t v = 0;
        for (b = 0; b < 8; b++) {
            int bit = base + b;
            v = (uint8_t)((v << 1) | ((resp[bit >> 3] >> (7 - (bit & 7))) & 1));
        }
        nine[i] = v;
    }
    read_case("REV, 2 bytes", 0x70, 2, 0, resp, 16);
    read_case("FLG, 1 byte", 0x71, 1, 0, resp, 8);
    read_case("8 bytes", 0x40, 8, 0, resp, 64);
    read_case("n clamped to 8", 0x40, 12, 0, resp, 64);
    read_case("dummy bit", 0x70, 2, EINK_READ_DUMMY, shift1, 17);
    read_case("9-bit words", 0x2E, 3, EINK_READ_NINE, nine, 27);
    {
        uint8_t both[2];
        /* dummy + 9-bit: 1 + 1 skipped before byte 0, 1 before byte 1 */
        both[0] = (uint8_t)((resp[0] << 2) | (resp[1] >> 6));
        both[1] = (uint8_t)((resp[1] << 3) | (resp[2] >> 5));
        read_case("dummy + 9-bit", 0x2F, 2, EINK_READ_DUMMY | EINK_READ_NINE, both, 19);
    }
    /* a controller that does not answer: SDA stays at the pull-down level */
    memset(rd_resp, 0, sizeof rd_resp);
    {
        static const uint8_t zero[8];
        read_case("silent controller reads 0", 0x71, 4, 0, zero, 32);
    }
    /* the write path is untouched afterwards: a normal word decodes */
    trace_reset();
    eink_power_off();
    CHECK(n_trace == 2 && trace[0] == C(0x02) && trace[1] == D(0x03), "bus words after a read");
    /* P0_7 */
    lvl[BOARD_EINK_AUX_PORT][BOARD_EINK_AUX_PIN] = true;
    CHECK(eink_aux_level(), "aux high");
    lvl[BOARD_EINK_AUX_PORT][BOARD_EINK_AUX_PIN] = false;
    CHECK(!eink_aux_level(), "aux low");
}
#endif

static void test_policy(void)
{
    eink_policy_t p;
    int i;
    eink_policy_init(&p);
    CHECK(!eink_policy_begin_update(&p), "first update partial");
    eink_policy_on_minute(&p, 29);
    CHECK(!eink_policy_begin_update(&p), "29 -> partial");
    eink_policy_on_minute(&p, 30);
    CHECK(eink_policy_begin_update(&p), ":30 -> full");
    CHECK(!eink_policy_begin_update(&p), "after full -> partial");
    eink_policy_on_minute(&p, 0);
    CHECK(eink_policy_begin_update(&p), ":00 -> full");
    p.max_partials = 3;
    for (i = 0; i < 4; i++) CHECK(!eink_policy_begin_update(&p), "partial %d", i);
    CHECK(eink_policy_begin_update(&p), "full after > max_partials");
    p.full_per_hour = 4;
    eink_policy_on_minute(&p, 15);
    CHECK(eink_policy_begin_update(&p), ":15 with 4/hour -> full");
}

/* BUSY wait gate: eink_job_wait_on_busy() only right after a DRF step, only with BUSY low,
 * busy_wait on and panel WF or LN; eink_job_busy_applies() the same without the BUSY level; the
 * returned waits (the ceilings) are unchanged. */
static void test_busy_gate(void)
{
    eink_config_t cfg;
    eink_job_t j;
    uint8_t f[EINK_FRAME_BYTES];
    static const uint8_t part_exp[] = { 0, 1, 0, 0 }, full_exp[] = { 0, 1, 0, 0, 2, 0, 0 };
    bool *busy = &lvl[BOARD_EINK_BUSY_PORT][BOARD_EINK_BUSY_PIN];
    uint32_t ms;
    int k;

    memset(f, 0x5A, sizeof f);
    memset(&j, 0, sizeof j);
    eink_default_config(&cfg, EINK_PANEL_WF);
    CHECK(cfg.busy_wait, "busy_wait on by default");
    CHECK(eink_init(&cfg) == 0, "init");
    *busy = false;
    eink_job_start(&j, f, false);
    CHECK(!eink_job_wait_on_busy(&j) && !eink_job_busy_applies(&j) && eink_job_in_refresh(&j) == 0,
          "partial: not before step 0");
    for (k = 0; k < 4; k++) {
        ms = eink_job_step(&j);
        CHECK(eink_job_in_refresh(&j) == part_exp[k], "partial in_refresh after step %d", k);
        CHECK(eink_job_wait_on_busy(&j) == (part_exp[k] != 0), "partial: BUSY wait only after DRF (step %d)", k);
        CHECK(eink_job_busy_applies(&j) == (part_exp[k] != 0), "partial: BUSY applies only after DRF (step %d)", k);
        if (part_exp[k]) {
            CHECK(ms == 2500, "partial ceiling %u", (unsigned)ms);
            *busy = true;
            CHECK(!eink_job_wait_on_busy(&j) && eink_busy_released(), "partial: BUSY high at DRF -> fixed wait");
            CHECK(eink_job_busy_applies(&j), "partial: BUSY high at DRF still applies (DIAG not_armed)");
            *busy = false;
        }
        if (ms == 0) break;
    }
    CHECK(k == 3, "partial: 4 steps");
    eink_job_start(&j, f, true);
    for (k = 0; k < 7; k++) {
        ms = eink_job_step(&j);
        CHECK(eink_job_in_refresh(&j) == full_exp[k], "full in_refresh after step %d", k);
        CHECK(eink_job_wait_on_busy(&j) == (full_exp[k] != 0), "full: BUSY wait only after DRF (step %d)", k);
        CHECK(eink_job_busy_applies(&j) == (full_exp[k] != 0), "full: BUSY applies only after DRF (step %d)", k);
        if (full_exp[k]) CHECK(ms == 4100, "full ceiling %u", (unsigned)ms);
        if (ms == 0) break;
    }
    CHECK(k == 6, "full: 7 steps");

    cfg.busy_wait = false;
    CHECK(eink_init(&cfg) == 0, "init, busy_wait off");
    eink_job_start(&j, f, false);
    (void)eink_job_step(&j);
    (void)eink_job_step(&j);
    CHECK(eink_job_in_refresh(&j) == 1 && !eink_job_wait_on_busy(&j) && !eink_job_busy_applies(&j),
          "busy_wait off -> fixed wait, not counted");
    /* W2 and W3: the same steps and waits, but BUSY never shortens one and is not even
     * read, whatever its level */
    for (k = 0; k < 8; k++) {
        eink_panel_t panel = (k & 1) ? EINK_PANEL_W3 : EINK_PANEL_W2;
        bool full = (k & 2) != 0;
        const uint8_t *exp = full ? full_exp : part_exp;
        int n = 0;
        *busy = (k & 4) != 0;
        eink_default_config(&cfg, panel);
        CHECK(cfg.busy_wait && eink_init(&cfg) == 0, "init type %d", (int)panel);
        busy_reads = 0;
        eink_job_start(&j, f, full);
        do {
            ms = eink_job_step(&j);
            CHECK(eink_job_in_refresh(&j) == exp[n], "type %d: in_refresh after step %d", (int)panel, n);
            CHECK(!eink_job_wait_on_busy(&j) && !eink_job_busy_applies(&j),
                  "type %d: BUSY used after step %d", (int)panel, n);
            if (exp[n]) CHECK(ms == (full ? 4100u : 2500u), "type %d: refresh wait %u", (int)panel, (unsigned)ms);
            n++;
        } while (ms != 0 && n < 7);
        CHECK(ms == 0 && n == (full ? 7 : 4), "type %d: %d steps", (int)panel, n);
        CHECK(busy_reads == 0, "type %d: BUSY read %d times", (int)panel, busy_reads);
    }
    /* LN: one refresh wait in a partial and in a full, with its own ceilings; k & 2: busy_wait off */
    for (k = 0; k < 4; k++) {
        bool full = (k & 1) != 0, on = (k & 2) == 0;
        int n;
        eink_default_config(&cfg, EINK_PANEL_LN);
        cfg.busy_wait = on;
        CHECK(eink_init(&cfg) == 0, "init LN");
        if (!full) run_job(&j, f, true);    /* the first job is a full: let it end */
        eink_job_start(&j, f, full);
        for (n = 0; n < 4; n++) {
            *busy = false;
            ms = eink_job_step(&j);
            CHECK(eink_job_in_refresh(&j) == (n == 1) && eink_job_wait_on_busy(&j) == (on && n == 1),
                  "LN full %d, busy_wait %d: BUSY wait only after DRF (step %d)", full, on, n);
            CHECK(eink_job_busy_applies(&j) == (on && n == 1),
                  "LN full %d, busy_wait %d: BUSY applies only after DRF (step %d)", full, on, n);
            if (n == 1) {
                CHECK(ms == (full ? 3500u : 1500u), "LN full %d: ceiling %u", full, (unsigned)ms);
                *busy = true;
                CHECK(!eink_job_wait_on_busy(&j) && eink_job_busy_applies(&j) == on,
                      "LN full %d, busy_wait %d: BUSY high at DRF: fixed wait, counted if on", full, on);
            }
        }
        CHECK(ms == 0, "LN full %d: 4 steps", full);
    }
    eink_default_config(&cfg, EINK_PANEL_WF);
    CHECK(eink_init(&cfg) == 0, "re-init WF");
}

int main(void)
{
    test_render();
    test_maps();
    test_default_config();
    test_bus(EINK_PANEL_WF, 0);
    test_bus(EINK_PANEL_W2, 1);
    test_bus(EINK_PANEL_W3, 2);
    test_init_types();
    test_ln();
    test_a1();
    test_a1_busy();
    test_prev();
    test_busy_gate();
#if defined (APP_EINK_TEST) && APP_EINK_TEST
    test_tjob();
    test_read();
    printf("e-ink test jobs and read-back checked (APP_EINK_TEST)\n");
#endif
    test_policy();
    if (failures) { printf("%d FAILURE(S)\n", failures); return 1; }
    printf("all e-ink tests passed\n");
    return 0;
}
