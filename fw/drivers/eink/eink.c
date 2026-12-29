/* LYWSD02 segment e-ink driver — see eink.h and docs/eink-controller.md.
 * "stock" = the behaviour of stock firmware 1.1.2_0097. */
#include <string.h>

#include "eink.h"
#include "eink_tables.h"
#include "hal.h"
#include "board.h"

static eink_config_t g_cfg = { EINK_PANEL_WF, 3, 2500, 4000, true };

/* The last job ran to its end since eink_init(cfg), so the panel shows its frame. Used by
 * LN and A1 (panel_stays_driven): without it their next job is a full refresh. */
static bool g_panel_known;

/* A1: how often the running job has found BUSY low at its current step (step_a1) */
static uint8_t g_busy_polls;

/* ================================================================================
 * Rendering
 * ================================================================================ */

/* State byte holding the glyph of each of the 13 cells (stock copies
 * raw[0..4], raw[6..10], raw[12..14] into a 13-byte cell array). */
static const uint8_t cell_state_idx[EINK_N_CELLS] = {
    0x00, 0x01, 0x02, 0x03, 0x04, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0C, 0x0D, 0x0E
};

static void seg_on(uint8_t frame[EINK_FRAME_BYTES], uint8_t seg)
{
    if (seg < EINK_SEGMENTS)
        frame[seg >> 3] |= (uint8_t)(0x80u >> (seg & 7u));
}

void eink_map_render(const eink_map_t *map, const uint8_t raw[EINK_STATE_BYTES],
                     uint8_t frame[EINK_FRAME_BYTES])
{
    uint8_t c, k, i;

    /* Every line has one owner (LN's colon has two, both only light it), and the stock
     * mapper starts from a zeroed buffer, so "set only" reproduces it exactly. */
    memset(frame, 0, EINK_FRAME_BYTES);

    for (c = 0; c < EINK_N_CELLS; c++) {
        uint8_t g = raw[cell_state_idx[c]];
        uint8_t mask;
        if (g >= EINK_N_GLYPHS)          /* no such glyph: the cell stays blank */
            continue;
        mask = eink_font[g];
        for (k = 0; k < 7; k++)
            if (mask & (0x80u >> k))
                seg_on(frame, map->cell[c][k]);
    }

    for (i = 0; i < EINK_N_ICONS; i++) {
        uint8_t s = eink_icon_state_idx[i];
        if (raw[s] != 1)
            continue;
        if (s == EINK_S_FLAG16 && map->flag16_needs_1a && raw[EINK_S_FLAG1A] != 1)
            continue;
        seg_on(frame, map->icon[i][0]);
        seg_on(frame, map->icon[i][1]);  /* 0xFF = none: seg_on() ignores it */
    }

    /* battery, S[0x14]: 0 -> one segment, 1 -> both, anything else -> none */
    if (raw[EINK_S_BATTERY] == 0 || raw[EINK_S_BATTERY] == 1)
        seg_on(frame, map->batt_outline);
    if (raw[EINK_S_BATTERY] == 1)
        seg_on(frame, map->batt_fill);

    /* comfort face, S[0x1d]: switch with cases 0..4 and 10 (= off) */
    if (raw[EINK_S_FACE] <= 4) {
        const uint8_t *row = map->face[raw[EINK_S_FACE]];
        for (k = 0; k < 6 && row[k] != 0xFF; k++)
            seg_on(frame, row[k]);
    }
}

void eink_raw_render(const uint8_t raw[EINK_STATE_BYTES], uint8_t frame[EINK_FRAME_BYTES])
{
    eink_map_render(eink_panel_map(g_cfg.panel), raw, frame);
}

eink_face_t eink_comfort_face(int16_t temp_dc, uint8_t humidity)
{
    /* stock compares centi-degrees: 1900 <= T < 2710 and
     * 20 <= RH < 86 (0x14 / 0x56) -> 0 (comfortable), else 2. */
    int32_t t = (int32_t)temp_dc * 10;
    if (t >= 1900 && t < 2710 && humidity >= 20 && humidity < 86)
        return EINK_FACE_COMFORT;
    return EINK_FACE_UNCOMFORT;
}

/* Temperature block, as stock (input in 0.01 degC). */
static void put_temperature(uint8_t raw[EINK_STATE_BYTES], int32_t t, bool fahrenheit)
{
    raw[EINK_S_TEMP_DP] = 1;
    raw[EINK_S_DEG_F] = fahrenheit ? 1 : 0;
    raw[EINK_S_DEG_C] = fahrenheit ? 0 : 1;
    if (fahrenheit)
        t = (int16_t)(t * 18 / 10 + 3200);   /* stock: sdiv(t*0x12,10)+0xC80, int16 */

    if (t < 0) {
        if (t < -990) {                       /* below -9.9: show "L" only */
            raw[EINK_S_TEMP_TENTH] = EINK_GLYPH_L;
            raw[EINK_S_TEMP_DP] = 10;
            raw[EINK_S_DEG_F] = 10;
            raw[EINK_S_DEG_C] = 10;
        } else {
            int32_t a = -t;
            raw[EINK_S_TEMP_TENS] = EINK_GLYPH_MINUS;
            raw[EINK_S_TEMP_UNITS] = (uint8_t)((a % 1000) / 100);
            raw[EINK_S_TEMP_TENTH] = (uint8_t)((a % 100) / 10);
        }
    } else {
        uint8_t hundreds = (uint8_t)(t / 10000);  /* only ==1 lights the "1" flag */
        raw[EINK_S_TEMP_100] = hundreds;
        raw[EINK_S_TEMP_TENS] = (uint8_t)((t % 10000) / 1000);
        raw[EINK_S_TEMP_UNITS] = (uint8_t)((t % 1000) / 100);
        raw[EINK_S_TEMP_TENTH] = (uint8_t)((t % 100) / 10);
        if (hundreds != 1 && raw[EINK_S_TEMP_TENS] == 0)
            raw[EINK_S_TEMP_TENS] = EINK_GLYPH_BLANK;
    }
}

void eink_state_to_raw(const eink_state_t *s, uint8_t raw[EINK_STATE_BYTES])
{
    memset(raw, 10, EINK_STATE_BYTES);   /* stock: memset(S, 10, 0x1e) */

    if (s->show_clock) {
        raw[EINK_S_HOUR_TENS] = (uint8_t)(s->hour / 10u);
        raw[EINK_S_HOUR_UNITS] = (uint8_t)(s->hour % 10u);
        raw[EINK_S_MIN_TENS] = (uint8_t)(s->minute / 10u);
        raw[EINK_S_MIN_UNITS] = (uint8_t)(s->minute % 10u);
        raw[EINK_S_COLON_A] = 1;
        raw[EINK_S_COLON_B] = 1;
    }
    if (s->show_humidity) {
        /* stock shows 100 as blank+'0'; clamp instead (deliberate deviation) */
        uint8_t h = s->humidity > 99u ? 99u : s->humidity;
        uint8_t tens = (uint8_t)(h / 10u);
        raw[EINK_S_HUM_TENS] = tens ? tens : EINK_GLYPH_BLANK;
        raw[EINK_S_HUM_UNITS] = (uint8_t)(h % 10u);
        raw[EINK_S_PERCENT] = 1;
    }
    if (s->show_temp)
        put_temperature(raw, (int32_t)s->temp_dc * 10, s->fahrenheit);

    switch (s->battery) {
    case EINK_BATT_LOW:  raw[EINK_S_BATTERY] = 0; break;
    case EINK_BATT_BOTH: raw[EINK_S_BATTERY] = 1; break;
    default:             break;   /* 10 = off */
    }
    if (s->ble_icon)
        raw[EINK_S_BLE] = 1;
    if (s->show_batt_pct) {
        uint8_t p = s->batt_pct > 100u ? 100u : s->batt_pct;
        uint8_t hundreds = (uint8_t)(p / 100u), tens = (uint8_t)((p / 10u) % 10u);
        raw[EINK_S_CELL5] = hundreds ? hundreds : EINK_GLYPH_BLANK;
        raw[EINK_S_CELL6] = (hundreds || tens) ? tens : EINK_GLYPH_BLANK;
        raw[EINK_S_CELL7] = (uint8_t)(p % 10u);
        raw[EINK_S_FLAG1A] = 1;
    }
    if (s->hint >= 1u && s->hint <= 9u)
        raw[EINK_S_CELL4] = s->hint;
    if (s->face >= EINK_FACE_COMFORT && s->face <= EINK_FACE_ALL)
        raw[EINK_S_FACE] = (uint8_t)(s->face - EINK_FACE_COMFORT);
}

void eink_render(const eink_state_t *s, uint8_t frame[EINK_FRAME_BYTES])
{
    uint8_t raw[EINK_STATE_BYTES];
    eink_state_to_raw(s, raw);
    eink_raw_render(raw, frame);
}

/* ================================================================================
 * Controller (panel types 0/1/2/3) — 3-wire, 9-bit SPI, bit-banged
 * ================================================================================ */

static const hal_pin_t PIN_CS  = { BOARD_EINK_CS_PORT,     BOARD_EINK_CS_PIN };     /* P1_0 */
static const hal_pin_t PIN_BS  = { BOARD_EINK_DCBUSY_PORT, BOARD_EINK_DCBUSY_PIN }; /* P1_1, held high */
static const hal_pin_t PIN_SDA = { BOARD_EINK_SDA_PORT,    BOARD_EINK_SDA_PIN };    /* P2_3 */
static const hal_pin_t PIN_SCL = { BOARD_EINK_SCL_PORT,    BOARD_EINK_SCL_PIN };    /* P2_4 */
static const hal_pin_t PIN_RST = { BOARD_EINK_RST_PORT,    BOARD_EINK_RST_PIN };    /* P2_2 */
static const hal_pin_t PIN_AUX = { BOARD_EINK_AUX_PORT,    BOARD_EINK_AUX_PIN };    /* P0_7, input */

/* Delay calibration (assumes 16 MHz, zero-wait-state SysRAM execution):
 *  stock short delay n: ~ (n+1) * 0.9 us
 *  stock long delay n:  ~ (n+1) * 0.69 ms               */
#define DLY_SHORT(n)  hal_delay_us((uint32_t)(n) + 1u)
#define DLY_LONG(n)   hal_delay_us(((uint32_t)(n) + 1u) * 690u)

/* SDK app_easy_timer delays used between steps, in ms (10 ms units in stock). */
#define T_AFTER_PON_MS   100u   /* timer 10 after PON before the transfer step       */
#define T_AFTER_POF_MS   100u   /* timer 10 after POF before finalize / next pass    */
#define T_FULL_EXTRA_MS  100u   /* step-3 callback adds one more timer 10 before POF */
#define T_A1_INIT_MS     100u   /* A1: from the init words to the settings           */
#define T_A1_POF_MS      100u   /* A1: from the last power-down to the end           */

/* A1 waits for BUSY high before it goes on (step_a1). Stock polls the line without a limit
 * before a transfer and looks only once before the power-down. Here the step is retried
 * after a timer wait, 60 x 50 ms = 3 s at each place, then the job is given up. That is
 * longer than the refresh waits themselves, so a refresh may take more than twice its
 * nominal time, and a dead line costs one timer event per 50 ms for 3 s per update. */
#define A1_BUSY_POLL_MS  50u
#define A1_BUSY_POLLS    60u

#define DC_CMD  false
#define DC_DATA true

/* as stock: CS framed per 9-bit word,
 * first bit = D/C (0 command, 1 data), then 8 bits MSB first; SCL idles low and the
 * controller samples on the rising edge (SPI mode 0). */
static void bus_word(bool data, uint8_t v)
{
    uint8_t i;
    hal_gpio_write(PIN_CS, true);
    DLY_SHORT(5);
    hal_gpio_write(PIN_CS, false);
    DLY_SHORT(5);
    hal_gpio_write(PIN_SDA, data);
    hal_gpio_write(PIN_SCL, true);          /* clock the D/C bit */
    DLY_SHORT(5);
    hal_gpio_write(PIN_SCL, false);
    DLY_SHORT(5);
    for (i = 0; i < 8; i++) {
        hal_gpio_write(PIN_SDA, (v & 0x80u) != 0);
        DLY_SHORT(5);
        hal_gpio_write(PIN_SCL, true);
        v = (uint8_t)(v << 1);
        DLY_SHORT(5);
        hal_gpio_write(PIN_SCL, false);
        DLY_SHORT(5);
    }
    DLY_SHORT(5);
    hal_gpio_write(PIN_CS, true);
}

static void cmd(uint8_t c)  { bus_word(DC_CMD, c); }
static void dat(uint8_t d)  { bus_word(DC_DATA, d); }

static const uint8_t *lut_slice(uint8_t slice)
{
    uint8_t set;
    switch (g_cfg.panel) {
    case EINK_PANEL_W2: set = 1; break;
    case EINK_PANEL_W3: set = 2; break;
    default:            set = 0; break;
    }
    return eink_lut[set][slice];
}

static void send_table(uint8_t reg, const uint8_t *p)
{
    uint8_t i;
    cmd(reg);
    for (i = 0; i < EINK_LUT_LEN; i++)
        dat(p[i]);
}

static void send_lut(uint8_t reg, uint8_t slice)
{
    send_table(reg, lut_slice(slice));
}

/* P1_1 high, CS high, ~10 us, RST low ~90 us, RST high, ~90 us. */
static void hw_reset(void)
{
    hal_gpio_write(PIN_BS, true);
    hal_gpio_write(PIN_CS, true);
    DLY_SHORT(10);
    hal_gpio_write(PIN_RST, false);
    DLY_SHORT(100);
    hal_gpio_write(PIN_RST, true);
    DLY_SHORT(100);
}

static void power_on(void) { cmd(0x04); }                 /* PON */

/* ---- panel type 6 (A1): another controller on the same pads in other roles ---- */

static const hal_pin_t A1_CS   = { BOARD_EINK_A1_CS_PORT,  BOARD_EINK_A1_CS_PIN };   /* P2_2 */
static const hal_pin_t A1_SDA  = { BOARD_EINK_A1_SDA_PORT, BOARD_EINK_A1_SDA_PIN };  /* P1_0 */
static const hal_pin_t A1_SCL  = { BOARD_EINK_A1_SCL_PORT, BOARD_EINK_A1_SCL_PIN };  /* P1_1 */
static const hal_pin_t A1_RST  = { BOARD_EINK_A1_RST_PORT, BOARD_EINK_A1_RST_PIN };  /* P2_4 */
static const hal_pin_t A1_NC   = { BOARD_EINK_A1_NC_PORT,  BOARD_EINK_A1_NC_PIN };   /* P2_3, held low */

#define A1_IMAGE_BYTES 15u      /* 120 lines */

/* stock's delay n on this panel: n x 1.006 ms */
#define DLY_A1_MS(n)  hal_delay_us((uint32_t)(n) * 1006u)

/* As stock: CS framed per 9-bit word, D/C bit first, then 8 bits MSB first. SCL idles high,
 * SDA changes while it is high and is sampled on the rising edge. Stock has no delays
 * between the edges either. */
static void a1_bit(bool b)
{
    hal_gpio_write(A1_SDA, b);
    hal_gpio_write(A1_SCL, false);
    hal_gpio_write(A1_SCL, true);
}

static void a1_word(bool data, uint8_t v)
{
    uint8_t i;
    hal_gpio_write(A1_CS, false);
    a1_bit(data);
    for (i = 0; i < 8; i++) {
        a1_bit((v & 0x80u) != 0);
        v = (uint8_t)(v << 1);
    }
    hal_gpio_write(A1_CS, true);
}

/* Parameters are command words too on this controller, only the image is data. */
static void a1_cmds(const uint8_t *c, uint8_t n)
{
    while (n-- > 0)
        a1_word(DC_CMD, *c++);
}

static void a1_reset(void)
{
    hal_gpio_write(A1_RST, true);
    hal_gpio_write(A1_CS, true);
    hal_gpio_write(A1_SCL, true);
    DLY_A1_MS(1);
    hal_gpio_write(A1_RST, false);
    DLY_A1_MS(1);
    hal_gpio_write(A1_RST, true);
}

static void a1_power_off(void)
{
    static const uint8_t c[] = { 0xAE, 0x28, 0xAD };
    a1_cmds(c, sizeof c);
}

void eink_power_off(void)
{
    if (g_cfg.panel == EINK_PANEL_A1) {
        a1_power_off();
        return;
    }
    cmd(0x02); dat(0x03);               /* POF + 0x03 */
}

/* register block used by both full-refresh passes. */
static void init_full_regs(void)
{
    cmd(0x00); dat(0x0B);              /* PSR */
    cmd(0x01); dat(0x46); dat(0x46);   /* PWR */
    cmd(0x03); dat(0x00);              /* PFS */
    cmd(0x30); dat(0x02);              /* PLL / frame rate */
}

/* register block + 5 LUTs used by the partial path. */
static void init_partial_regs(void)
{
    cmd(0x00); dat(0x0B);
    cmd(0x01); dat(0x46); dat(0x46);
    cmd(0x03); dat(0x06);
    cmd(0x30); dat(g_cfg.partial_pll ? g_cfg.partial_pll : 3);
    cmd(0x15); dat(0x00); dat(0x87); dat(0x01);   /* meaning unknown */
    send_lut(0x20, 3);
    send_lut(0x23, 3);
    send_lut(0x24, 5);
    send_lut(0x25, 4);
    send_lut(0x26, 3);
}

/* LUT set A (used with the inverted image). */
static void lut_set_a(void)
{
    send_lut(0x20, 0);
    send_lut(0x23, 1);
    send_lut(0x26, 2);
}

/* LUT set B, each table followed by a pause, as stock. */
static void lut_set_b(void)
{
    static const uint8_t reg[3] = { 0x20, 0x23, 0x26 };
    uint8_t i;
    for (i = 0; i < 3; i++) {
        send_lut(reg[i], (uint8_t)(3u + i));
        DLY_LONG(10);
        DLY_LONG(2);
    }
}

/* One data plane: cmd, [delay], 17 bytes (optionally inverted), 1 pad byte. */
static void send_plane(uint8_t c, const uint8_t *frame, bool invert, uint8_t pad, bool pre_delay)
{
    uint8_t i;
    cmd(c);
    if (pre_delay)
        DLY_LONG(10);
    for (i = 0; i < EINK_FRAME_BYTES; i++)
        dat(invert ? (uint8_t)~frame[i] : frame[i]);
    dat(pad);
}

static void refresh(void) { cmd(0x12); }                  /* DRF */

void eink_default_config(eink_config_t *cfg, eink_panel_t panel)
{
    cfg->panel = panel;
    cfg->partial_pll = 3;
    cfg->busy_wait = true;
    switch (panel) {
    case EINK_PANEL_LN:
        cfg->partial_wait_ms = 1500;
        cfg->full_wait_ms = 3500;
        break;
    case EINK_PANEL_A1:
        cfg->partial_wait_ms = 1500;
        cfg->full_wait_ms = 2000;
        break;
    default:                            /* WF, W2, W3 */
        cfg->partial_wait_ms = 2500;
        cfg->full_wait_ms = 4000;
        break;
    }
}

/* LN, A1: as stock, the pins stay driven between updates, and eink_init(NULL) does nothing.
 * A job is a full refresh if the last one did not reach its end (g_panel_known).
 * A1 is not reset between updates either and keeps the old image by itself, as stock. All
 * others are reset before every update and get the old image again (eink_job_step). */
static bool panel_stays_driven(void)
{
    return g_cfg.panel == EINK_PANEL_LN || g_cfg.panel == EINK_PANEL_A1;
}

static bool panel_supported(eink_panel_t panel)
{
    switch (panel) {
    case EINK_PANEL_WF:
    case EINK_PANEL_LN:
    case EINK_PANEL_W2:
    case EINK_PANEL_W3:
    case EINK_PANEL_A1:
        return true;
    default:
        return false;
    }
}

int eink_init(const eink_config_t *cfg)
{
    if (cfg) {
        if (!panel_supported(cfg->panel))
            return -1;
        g_cfg = *cfg;
        g_panel_known = false;
    } else if (panel_stays_driven()) {
        return 0;                       /* the pins are still driven; LN's reset: step_ln() */
    }
    if (g_cfg.panel == EINK_PANEL_A1) {
        /* CS goes to its idle level first, and SCL straight to high: the controller never
         * sees a clock edge while it is selected */
        hal_gpio_cfg_output(A1_CS, true);
        hal_gpio_cfg_output(A1_SCL, true);
        hal_gpio_cfg_output(A1_SDA, false);
        hal_gpio_cfg_output(A1_NC, false);
        hal_gpio_cfg_output(A1_RST, true);
        hal_gpio_cfg_input(PIN_AUX, false);
        a1_reset();
        return 0;
    }
    /* outputs driven low, P0_7 input without pull */
    hal_gpio_cfg_output(PIN_BS, false);
    hal_gpio_cfg_output(PIN_CS, false);
    hal_gpio_cfg_output(PIN_SDA, false);
    hal_gpio_cfg_output(PIN_SCL, false);
    hal_gpio_cfg_output(PIN_RST, false);
    hal_gpio_cfg_input(PIN_AUX, false);
    hw_reset();
    return 0;
}

void eink_release_pins(void)
{
    if (panel_stays_driven())
        return;
    hal_gpio_cfg_input(PIN_BS, false);
    hal_gpio_cfg_input(PIN_CS, false);
    hal_gpio_cfg_input(PIN_SDA, false);
    hal_gpio_cfg_input(PIN_SCL, false);
    hal_gpio_cfg_input(PIN_RST, false);
    hal_gpio_cfg_input(PIN_AUX, false);
}

void eink_job_start(eink_job_t *job, const uint8_t frame[EINK_FRAME_BYTES], bool full)
{
    memcpy(job->frame, frame, EINK_FRAME_BYTES);
    job->full = (full || (panel_stays_driven() && !g_panel_known)) ? 1u : 0u;
    job->step = 0;
    g_panel_known = false;              /* until this job has ended */
    g_busy_polls = 0;
}

/* LN: register block, LUTs, old and new image and DRF of a partial.
 * On the wire 0 = black, so both go out inverted. */
static void ln_partial_block(const uint8_t *prev, const uint8_t *frame)
{
    static const uint8_t reg[5] = { 0x20, 0x23, 0x24, 0x25, 0x26 };
    uint8_t i;

    cmd(0x00); dat(0x0F);
    cmd(0x01); dat(0x46); dat(0x46);
    cmd(0x03); dat(0x06);
    cmd(0x15); dat(0x00); dat(0x87); dat(0x00);
    cmd(0x30); dat(0x07);
    for (i = 0; i < 5; i++)
        send_table(reg[i], eink_lut_ln[i]);
    send_plane(0x1C, prev, true, 0x80, false);      /* not in stock, see step_ln() */
    send_plane(0x18, frame, true, 0x80, false);
    refresh();
}

static void ln_full_block(const uint8_t *frame)
{
    static const uint8_t reg[3] = { 0x20, 0x23, 0x26 };
    uint8_t i;

    cmd(0x00); dat(0x0F);
    cmd(0x01); dat(0x46); dat(0x46);
    cmd(0x03); dat(0x00);
    cmd(0x30); dat(0x05);               /* stock writes this register twice */
    cmd(0x30); dat(0x07);
    for (i = 0; i < 3; i++)
        send_table(reg[i], eink_lut_ln[5 + i]);
    send_plane(0x18, frame, true, 0x80, false);
    send_plane(0x1C, frame, true, 0x80, false);
    refresh();
}

/* LN: 0 reset, PON | 1 partial or full block | 2 POF | 3 end
 * The blocks are stock's. Deliberate departures from stock, all three as in
 * https://github.com/Rain92/lywsd02-dialog-battery-saver (MIT), which runs on an LN clock:
 *  - a reset before a partial too. On weak cells (2.3 V) the controller gets stuck after an
 *    update or two and ignores everything until a reset, also when the voltage is back;
 *  - so the partial sends the old image, which a reset wipes, as on WF (eink_job_step);
 *  - a full is the full block alone. Stock adds the partial block and sends POF 100 ms later,
 *    which the busy panel ignores. Stock draws the picture once more a second later and
 *    switches off then; we would leave the panel powered until the next minute. */
static uint32_t step_ln(eink_job_t *job)
{
    switch (job->step++) {
    case 0:
        hw_reset();
        power_on();
        return T_AFTER_PON_MS;
    case 1:
        if (job->full)
            ln_full_block(job->frame);
        else
            ln_partial_block(job->prev, job->frame);
        memcpy(job->prev, job->frame, EINK_FRAME_BYTES);
        return job->full ? g_cfg.full_wait_ms : g_cfg.partial_wait_ms;
    case 2:
        eink_power_off();
        return T_AFTER_POF_MS;
    case 3:
        g_panel_known = true;
        break;
    default:                            /* stepped again after the end */
        break;
    }
    job->step = 0xFF;
    return 0;
}

/* The waveform temperature: stock's value for 25 degC, which it never changes. */
static void a1_temperature(void)
{
    static const uint8_t t[] = { 0x7B, 0x81, 0xE4, 0xE7, 0x0E };
    a1_cmds(t, sizeof t);
}

static void a1_init_words(void)
{
    static const uint8_t c[] = { 0x2B, 0xA7, 0xE0 };
    a1_cmds(&c[0], 1);
    DLY_A1_MS(10);
    a1_cmds(&c[1], 1);
    DLY_A1_MS(10);
    a1_cmds(&c[2], 1);
    a1_temperature();
}

static void a1_settings(bool full)
{
    static const uint8_t c[2][7] = {
        { 0x82, 0x80, 0x00, 0xC0, 0x80, 0x80, 0x62 },       /* partial */
        { 0x82, 0x30, 0x40, 0xB0, 0xC0, 0x90, 0x64 },       /* full */
    };
    a1_cmds(c[full ? 1 : 0], sizeof c[0]);
    a1_temperature();
}

/* The image, 1 = black, line k = bit k & 7 of byte k >> 3 (the frame has it from the other
 * end of the byte), one more data byte, and the start of the refresh. */
static void a1_image(const uint8_t *frame)
{
    static const uint8_t head[] = { 0x40, 0xA9, 0xA8 }, tail[] = { 0xAB, 0xAA, 0xAF };
    uint8_t i, k;

    a1_cmds(head, sizeof head);
    for (i = 0; i < A1_IMAGE_BYTES; i++) {
        uint8_t v = 0;
        for (k = 0; k < 8; k++)
            if (frame[i] & (0x80u >> k))
                v |= (uint8_t)(1u << k);
        a1_word(DC_DATA, v);
    }
    a1_word(DC_DATA, 0x00);
    a1_cmds(tail, sizeof tail);
    DLY_A1_MS(20);                      /* two delays, as stock */
    DLY_A1_MS(10);
}

/* A1, word for word as stock while BUSY is high:
 *   partial  0 init | 1 settings, 2 AC 2B, 3 image and refresh | 4 power-down | 5 end
 *   full     0 reset, init | 1 2 3 as above with the full's settings | 4 power-down,
 *            5 6 7 = 1 2 3 of a partial | 8 power-down | 9 end
 * One call runs from one | to the next. Steps 2, 3, 4 (6, 7, 8) first need BUSY high; if it
 * is low the call returns and the next one goes on from the same step, so nothing is sent
 * twice. A job given up there ends at once: no power-down (stock sends none either while
 * BUSY is low), prev stays, and the next job is a full refresh, which starts with a reset.
 * prev is updated at the power-down: BUSY has shown by then that the refresh is over. */
static uint32_t step_a1(eink_job_t *job)
{
    static const uint8_t transfer[] = { 0xAC, 0x2B };

    for (;; job->step++) {
        bool pass1 = job->full && job->step < 5u;           /* of a full */
        uint8_t phase = (job->full && !pass1) ? (uint8_t)(job->step - 4u) : job->step;

        if (phase >= 2u && phase <= 4u && !eink_busy_released()) {
            if (g_busy_polls++ < A1_BUSY_POLLS)
                return A1_BUSY_POLL_MS;
            break;                      /* given up */
        }
        g_busy_polls = 0;
        switch (phase) {
        case 0:
            if (job->full)
                a1_reset();
            a1_init_words();
            job->step++;
            return T_A1_INIT_MS;
        case 1:
            a1_settings(pass1);
            continue;
        case 2:
            a1_cmds(transfer, sizeof transfer);
            continue;
        case 3:
            a1_image(job->frame);
            job->step++;
            return pass1 ? g_cfg.full_wait_ms : g_cfg.partial_wait_ms;
        case 4:
            a1_power_off();
            if (pass1)
                continue;               /* the second pass follows at once */
            memcpy(job->prev, job->frame, EINK_FRAME_BYTES);
            job->step++;
            return T_A1_POF_MS;
        case 5:
            g_panel_known = true;
            break;
        default:                        /* stepped again after the end */
            break;
        }
        break;
    }
    job->step = 0xFF;
    return 0;
}

bool eink_job_gave_up(const eink_job_t *job)
{
    /* the normal end of a job is what sets g_panel_known */
    return g_cfg.panel == EINK_PANEL_A1 && job->step == 0xFFu && !g_panel_known;
}

uint32_t eink_job_step(eink_job_t *job)
{
    if (g_cfg.panel == EINK_PANEL_LN)
        return step_ln(job);
    if (g_cfg.panel == EINK_PANEL_A1)
        return step_a1(job);

    if (!job->full) {
        switch (job->step++) {
        case 0:                         /* PON (plus a reset, unlike stock) */
            hw_reset();
            power_on();
            return T_AFTER_PON_MS;
        case 1:                         /* partial write */
            init_partial_regs();
            /* Deliberate departure from stock, which writes 0x18 only. The controller
             * builds a partial's transitions from its "old" plane 0x1C and updates that
             * plane itself after each refresh; stock never resets the controller between
             * partials, so it keeps that plane. We pulse RST before every update (step 0),
             * and the reset wipes 0x1C to white: segments then turn on but never off.
             * So restore 0x1C with the frame on the panel first (docs/eink-controller.md
             * §6, partial-update model: variant E, correct on hardware). */
            send_plane(0x1C, job->prev, false, 0xFF, false);
            send_plane(0x18, job->frame, false, 0xFF, false);
            refresh();
            /* from DRF on the controller runs the waveform by itself, even if the job is
             * abandoned later: the panel now shows frame */
            memcpy(job->prev, job->frame, EINK_FRAME_BYTES);
            return g_cfg.partial_wait_ms;
        case 2:                         /* POF */
            eink_power_off();
            return T_AFTER_POF_MS;
        default:
            job->step = 0xFF;
            return 0;
        }
    }

    switch (job->step++) {
    case 0:                             /* reset + PON */
    case 3:                             /* reset + PON for pass 2 */
        hw_reset();
        power_on();
        return T_AFTER_PON_MS;
    case 1:                             /* LUT A, inverted image, pad 0xFF */
        init_full_regs();
        lut_set_a();
        send_plane(0x18, job->frame, true, 0xFF, true);
        send_plane(0x1C, job->frame, true, 0xFF, true);
        refresh();
        return (uint32_t)g_cfg.full_wait_ms + T_FULL_EXTRA_MS;
    case 4:                             /* LUT B, true image, pad 0x00 */
        init_full_regs();
        lut_set_b();
        send_plane(0x18, job->frame, false, 0x00, false);
        send_plane(0x1C, job->frame, false, 0x00, false);
        refresh();
        /* The panel shows frame once this waveform runs. Pass 1 showed ~frame and prev is
         * not updated for it: if the job dies between the passes, prev is stale until the
         * next full refresh (accepted; the app's policy forces one at :00 and :30 while
         * the clock is set). */
        memcpy(job->prev, job->frame, EINK_FRAME_BYTES);
        return (uint32_t)g_cfg.full_wait_ms + T_FULL_EXTRA_MS;
    case 2:
    case 5:                             /* POF */
        eink_power_off();
        return T_AFTER_POF_MS;
    default:
        job->step = 0xFF;
        return 0;
    }
}

bool eink_job_frame_unsent(const eink_job_t *job)
{
    /* step 1 writes the frame (partial and full pass 1); A1: step 3, which may be waiting
     * for BUSY */
    return job->step <= (g_cfg.panel == EINK_PANEL_A1 ? 3u : 1u);
}

bool eink_job_set_frame(eink_job_t *job, const uint8_t frame[EINK_FRAME_BYTES])
{
    if (!eink_job_frame_unsent(job))
        return false;
    memcpy(job->frame, frame, EINK_FRAME_BYTES);
    return true;
}

uint8_t eink_job_in_refresh(const eink_job_t *job)
{
    if (g_cfg.panel == EINK_PANEL_A1)
        return 0;                                /* other steps, nobody asks */
    if (!job->full)
        return job->step == 2u ? 1u : 0u;        /* after case 1 (DRF), before case 2 (POF) */
    return job->step == 2u ? 1u : (job->step == 5u ? 2u : 0u);   /* LN has no step 5 */
}

bool eink_busy_released(void)
{
    return hal_gpio_read(PIN_AUX);
}

bool eink_job_busy_applies(const eink_job_t *job)
{
    /* W2, W3: nobody has looked at BUSY on those panels, keep stock's fixed waits. A1 has its
     * own checks (step_a1) */
    return g_cfg.busy_wait && (g_cfg.panel == EINK_PANEL_WF || g_cfg.panel == EINK_PANEL_LN) &&
           eink_job_in_refresh(job) != 0u;
}

bool eink_job_wait_on_busy(const eink_job_t *job)
{
    return eink_job_busy_applies(job) && !eink_busy_released();
}

/* The blocking wrappers' job: static, so prev chains across calls (zero = all off at
 * start). Our firmware does not call the wrappers, so the linker drops it there. */
static eink_job_t blk_job;

void eink_update(const uint8_t frame[EINK_FRAME_BYTES], bool full)
{
    uint32_t ms;
    eink_job_start(&blk_job, frame, full);
    while ((ms = eink_job_step(&blk_job)) != 0)
        hal_delay_ms(ms);
}

void eink_clear(void)
{
    /* Stock boot clear = the full sequence with an
     * all-zero frame (LUT A + 0xFF planes, then LUT B + 0x00 planes). */
    static const uint8_t blank[EINK_FRAME_BYTES];
    eink_update(blank, true);
}

#if defined (APP_EINK_TEST) && APP_EINK_TEST
/* ================================================================================
 * Test jobs (make EINK_TEST=1 only), see eink.h
 * ================================================================================ */

void eink_pins_idle(void)
{
    /* RST is configured high directly, never low: no reset edge reaches the controller */
    hal_gpio_cfg_output(PIN_RST, true);
    hal_gpio_cfg_output(PIN_BS, true);
    hal_gpio_cfg_output(PIN_CS, true);
    hal_gpio_cfg_output(PIN_SDA, false);
    hal_gpio_cfg_output(PIN_SCL, false);
    hal_gpio_cfg_input(PIN_AUX, false);
}

bool eink_tjob_supported(void)
{
    return g_cfg.panel == EINK_PANEL_WF || g_cfg.panel == EINK_PANEL_W2 ||
           g_cfg.panel == EINK_PANEL_W3;
}

void eink_tjob_start(eink_tjob_t *job, uint8_t mode, uint8_t flags, uint8_t pad,
                     const uint8_t frame[EINK_FRAME_BYTES],
                     const uint8_t plane2[EINK_FRAME_BYTES])
{
    static const uint8_t blank[EINK_FRAME_BYTES];

    if (mode == EINK_TJOB_CLEAR)
        frame = blank;
    eink_job_start(&job->base, frame, mode != EINK_TJOB_PARTIAL);
    job->flags = (uint8_t)(flags & ((mode == EINK_TJOB_PARTIAL) ? EINK_TJOB_FLAGS_ALL
                                                                 : EINK_TJOB_DEEP_SLEEP));
    job->dslp_sent = 0;
    if (!plane2)
        job->flags &= (uint8_t)~EINK_TJOB_PLANE2;
    job->pad = (mode == EINK_TJOB_PARTIAL) ? pad : 0xFFu;
    if (job->flags & EINK_TJOB_PLANE2)
        memcpy(job->plane2, plane2, EINK_FRAME_BYTES);
    else
        memset(job->plane2, 0, EINK_FRAME_BYTES);
}

uint8_t eink_tjob_in_refresh(const eink_tjob_t *job)
{
    return eink_job_in_refresh(&job->base);
}

static void rd_clock(void)
{
    hal_gpio_write(PIN_SCL, true);
    DLY_SHORT(5);
    hal_gpio_write(PIN_SCL, false);
    DLY_SHORT(5);
}

void eink_read(uint8_t c, uint8_t n, uint8_t rflags, uint8_t *out)
{
    uint8_t i, k, v;

    if (n > EINK_READ_MAX)
        n = EINK_READ_MAX;
    /* the command word, as bus_word() but CS stays low */
    hal_gpio_write(PIN_CS, true);
    DLY_SHORT(5);
    hal_gpio_write(PIN_CS, false);
    DLY_SHORT(5);
    hal_gpio_write(PIN_SDA, DC_CMD);
    rd_clock();
    for (i = 0; i < 8; i++) {
        hal_gpio_write(PIN_SDA, (c & 0x80u) != 0);
        DLY_SHORT(5);
        c = (uint8_t)(c << 1);
        rd_clock();
    }
    /* release SDA before the first read clock */
    hal_gpio_cfg_input_pulldown(PIN_SDA);
    DLY_SHORT(5);
    if (rflags & EINK_READ_DUMMY)
        rd_clock();
    for (i = 0; i < n; i++) {
        if (rflags & EINK_READ_NINE)
            rd_clock();
        v = 0;
        for (k = 0; k < 8; k++) {
            v = (uint8_t)((v << 1) | (hal_gpio_read(PIN_SDA) ? 1u : 0u));
            rd_clock();
        }
        out[i] = v;
    }
    DLY_SHORT(5);
    hal_gpio_write(PIN_CS, true);
    hal_gpio_cfg_output(PIN_SDA, false);
}

bool eink_aux_level(void)
{
    return eink_busy_released();
}

static uint32_t tjob_step_seq(eink_tjob_t *job);

uint32_t eink_tjob_step(eink_tjob_t *job)
{
    uint32_t ms = tjob_step_seq(job);

    /* the sequence has ended (its last step was POF + the 100 ms wait): DSLP, then end */
    if (ms == 0 && (job->flags & EINK_TJOB_DEEP_SLEEP) && !job->dslp_sent) {
        cmd(0x07);
        dat(0xA5);
        job->dslp_sent = 1;
    }
    return ms;
}

static uint32_t tjob_step_seq(eink_tjob_t *job)
{
    eink_job_t *b = &job->base;

    if (b->full)
        return eink_job_step(b);        /* stock full sequence, unchanged */

    /* eink_job_step()'s partial, with the knobs (no automatic 1C, see eink.h) */
    switch (b->step++) {
    case 0:
        if (!(job->flags & EINK_TJOB_NO_RESET))
            hw_reset();
        if (!(job->flags & EINK_TJOB_NO_PON))
            power_on();
        return T_AFTER_PON_MS;
    case 1:
        init_partial_regs();
        if (job->flags & EINK_TJOB_PLANE2)  /* never from base.prev by itself, see eink.h */
            send_plane(0x1C, job->plane2, false, job->pad, false);
        send_plane(0x18, b->frame, false, job->pad, false);
        refresh();
        memcpy(b->prev, b->frame, EINK_FRAME_BYTES);
        return g_cfg.partial_wait_ms;
    case 2:
        eink_power_off();
        return T_AFTER_POF_MS;
    default:
        b->step = 0xFF;
        return 0;
    }
}
#endif

/* ================================================================================
 * Refresh policy
 * ================================================================================ */

void eink_policy_init(eink_policy_t *p)
{
    p->max_partials = 0xFF;    /* as stock */
    p->full_per_hour = 2;      /* ctx[1] = 2 */
    p->partial_count = 0;
    p->force_full = false;
}

void eink_policy_on_minute(eink_policy_t *p, uint8_t minute)
{
    if (minute == 0 || minute == 30) {
        p->force_full = true;
        return;
    }
    if (minute != 60 && p->full_per_hour != 0 && p->full_per_hour <= 60 &&
        (minute % (60u / p->full_per_hour)) == 0)
        p->force_full = true;
}

bool eink_policy_begin_update(eink_policy_t *p)
{
    if (p->force_full) {
        p->force_full = false;
        p->partial_count = 0;
        return true;
    }
    if (p->partial_count != 0xFF)
        p->partial_count++;
    if (p->partial_count > p->max_partials)
        p->force_full = true;  /* applies to the next update, as in stock */
    return false;
}
