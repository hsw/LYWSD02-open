/* Fuzz harness: e-ink model / renderer / job sequencer (fw/drivers/eink) with arbitrary
 * display state, raw state bytes, panel config and refresh-policy fields. Invariants:
 *   E1  rendering is deterministic and only touches the 17-byte frame;
 *   E2  clock / humidity cells hold the expected digits for in-range values, glyph
 *       values >= 18 are never produced from in-range inputs;
 *   E3  the temperature cells read back as the input (0.1 degC / degF truncated) for
 *       every value the 3.5-digit field can show (-9.9 .. 199.9), 'L' below -9.9;
 *   E4  a partial / full job sends exactly the frame (resp. its inverse) as data planes
 *       with one reset and one refresh per pass and always ends with power-off; every bus
 *       word has 9 bits; on LN all planes are inverted, a full has one pass and a job after an
 *       unfinished one is a full refresh; A1 (its own pin roles and words) sends no old plane
 *       and the image least significant bit first, only a full resets it, and a BUSY line
 *       that stays low for a while or for good only delays or ends the job;
 *   E5  the refresh policy never divides by zero and forces a full refresh at :00/:30. */
#include "fuzz_common.h"
#include "hal.h"
#include "board.h"
#include "eink.h"
#include "eink_tables.h"

/* ---- HAL stub: 9-bit bus decoder ------------------------------------------------------- */
static bool lvl[8][16];
static uint16_t words[2048];
static unsigned n_words, bitcnt, n_resets;
static unsigned reset_at[2];        /* the words sent before each reset */
static uint16_t shreg;

/* the panel's pin roles: A1's CS is WF's RST and so on */
typedef struct { hal_pin_t cs, sda, scl, rst; } roles_t;
static const roles_t roles_wf = {
    { BOARD_EINK_CS_PORT, BOARD_EINK_CS_PIN }, { BOARD_EINK_SDA_PORT, BOARD_EINK_SDA_PIN },
    { BOARD_EINK_SCL_PORT, BOARD_EINK_SCL_PIN }, { BOARD_EINK_RST_PORT, BOARD_EINK_RST_PIN } };
static const roles_t roles_a1 = {
    { BOARD_EINK_A1_CS_PORT, BOARD_EINK_A1_CS_PIN }, { BOARD_EINK_A1_SDA_PORT, BOARD_EINK_A1_SDA_PIN },
    { BOARD_EINK_A1_SCL_PORT, BOARD_EINK_A1_SCL_PIN }, { BOARD_EINK_A1_RST_PORT, BOARD_EINK_A1_RST_PIN } };
static const roles_t *bus = &roles_wf;
/* BUSY: low on reads busy_low_at .. busy_low_at + busy_low_n - 1, else its level in lvl */
static unsigned busy_reads, busy_low_at, busy_low_n;

static bool same_pin(hal_pin_t a, hal_pin_t b) { return a.port == b.port && a.pin == b.pin; }
static bool pin_level(hal_pin_t p) { return lvl[p.port & 7u][p.pin & 15u]; }

void hal_delay_us(uint32_t us) { (void)us; }
void hal_delay_ms(uint32_t ms) { (void)ms; }
static void count_reset(hal_pin_t p, bool old, bool hi)
{
    if (same_pin(p, bus->rst) && old && !hi) {
        if (n_resets < 2)
            reset_at[n_resets] = n_words;
        n_resets++;
    }
}
void hal_gpio_cfg_output(hal_pin_t p, bool hi)
{
    count_reset(p, lvl[p.port & 7u][p.pin & 15u], hi);
    lvl[p.port & 7u][p.pin & 15u] = hi;
}
void hal_gpio_cfg_input(hal_pin_t p, bool pu) { (void)p; (void)pu; }
bool hal_gpio_read(hal_pin_t p)
{
    if (p.port == BOARD_EINK_BUSY_PORT && p.pin == BOARD_EINK_BUSY_PIN) {
        unsigned k = busy_reads++;
        if (k >= busy_low_at && k - busy_low_at < busy_low_n)
            return false;
    }
    return pin_level(p);
}
int hal_i2c_write(uint8_t a, const uint8_t *b, size_t l) { (void)a; (void)b; (void)l; return -1; }
int hal_i2c_read(uint8_t a, uint8_t *b, size_t l) { (void)a; (void)b; (void)l; return -1; }
int hal_i2c_write_read(uint8_t a, const uint8_t *w, size_t wl, uint8_t *r, size_t rl)
{
    (void)a; (void)w; (void)wl; (void)r; (void)rl;
    return -1;
}

void hal_gpio_write(hal_pin_t p, bool hi)
{
    bool old = lvl[p.port & 7u][p.pin & 15u];
    lvl[p.port & 7u][p.pin & 15u] = hi;
    count_reset(p, old, hi);
    if (same_pin(p, bus->cs)) {
        if (!old && hi) {
            QA_CHECK(bitcnt == 9 || bitcnt == 0, "bus word with %u bits", bitcnt);
            if (bitcnt == 9 && n_words < sizeof(words) / sizeof(words[0]))
                words[n_words++] = shreg;
        }
        if (old && !hi) {
            bitcnt = 0;
            shreg = 0;
        }
    } else if (same_pin(p, bus->scl)) {
        if (!old && hi && !pin_level(bus->cs)) {
            shreg = (uint16_t)((shreg << 1) | (pin_level(bus->sda) ? 1 : 0));
            bitcnt++;
        }
    }
}

/* Data bytes following command `c` (occurrence `nth`), or -1. */
static int plane_after(uint8_t c, unsigned nth, uint8_t out[EINK_FRAME_BYTES])
{
    unsigned i, j, seen = 0;
    for (i = 0; i < n_words; i++) {
        if (words[i] != c)
            continue;
        if (seen++ != nth)
            continue;
        for (j = 0; j < EINK_FRAME_BYTES; j++) {
            if (i + 1 + j >= n_words || !(words[i + 1 + j] & 0x100u))
                return -1;
            out[j] = (uint8_t)words[i + 1 + j];
        }
        return 0;
    }
    return -1;
}

/* The words of a WF, LN, W2 or W3 job that has ended; prev: the frame before it. */
static void check_uc_words(const uint8_t frame[EINK_FRAME_BYTES], const uint8_t prev[EINK_FRAME_BYTES],
                           bool full, bool ln)
{
    static const uint16_t order[] = { 0x004, 0x012, 0x002 };    /* PON, DRF, POF */
    const unsigned passes = full && !ln ? 2u : 1u;
    uint8_t plane[EINK_FRAME_BYTES];
    unsigned j, k, seen = 0;

    for (j = 0; j < n_words; j++) {     /* each pass: a reset, then these three */
        for (k = 0; k < 3u; k++) {
            if (words[j] != order[k])
                continue;
            QA_CHECK(seen < 3u * passes && seen % 3u == k, "word %u: %02X out of order", j, words[j]);
            QA_CHECK(k != 0 || (seen / 3u < n_resets && reset_at[seen / 3u] == j),
                     "no reset right before pass %u", seen / 3u + 1);
            seen++;
        }
    }
    QA_CHECK(seen == 3u * passes && n_resets == passes, "%u of %u words, %u resets",
             seen, 3u * passes, n_resets);
    if (ln || !full) {
        uint8_t old[EINK_FRAME_BYTES];
        const uint8_t *want = full ? frame : prev;
        QA_CHECK(plane_after(0x1C, 0, old) == 0, "no 0x1C plane");
        for (j = 0; j < EINK_FRAME_BYTES; j++)
            QA_CHECK(old[j] == (uint8_t)(ln ? ~want[j] : want[j]), "0x1C plane byte %u", j);
    }
    QA_CHECK(n_words >= 2 && words[n_words - 2] == 0x002 && words[n_words - 1] == 0x103,
             "job does not end with POF");
    QA_CHECK(plane_after(0x18, 0, plane) == 0, "no 0x18 plane");
    for (j = 0; j < EINK_FRAME_BYTES; j++)
        QA_CHECK(plane[j] == (uint8_t)(full || ln ? ~frame[j] : frame[j]), "plane byte %u", j);
    if (ln) {
        QA_CHECK(plane_after(0x18, 1, plane) != 0, "LN: a second pass");
    } else if (full) {
        QA_CHECK(plane_after(0x18, 1, plane) == 0, "no second pass plane");
        for (j = 0; j < EINK_FRAME_BYTES; j++)
            QA_CHECK(plane[j] == frame[j], "second pass byte %u", j);
    }
}

static uint8_t bits_reversed(uint8_t v)
{
    uint8_t out = 0;
    unsigned k;
    for (k = 0; k < 8; k++)
        out = (uint8_t)((out << 1) | ((v >> k) & 1u));
    return out;
}

/* A1 needs BUSY high before the image (twice) and before the power-down, per pass, and
 * waits for it at most A1_POLLS steps each time. */
#define A1_POLLS 60u

/* The words of an A1 job that has ended; `lost`: it was given up on BUSY. */
static void check_a1_words(const uint8_t frame[EINK_FRAME_BYTES], bool full, bool lost)
{
    unsigned i, j, images = 0;
    QA_CHECK(n_resets == (full ? 1u : 0u), "A1: %u resets", n_resets);
    QA_CHECK(!full || reset_at[0] == 0, "A1: a reset after %u words", reset_at[0]);
    for (i = 0; i < n_words; i++) {
        if (words[i] != 0x0A8) {
            QA_CHECK(!(words[i] & 0x100u), "A1: data word %u outside an image", i);
            continue;
        }
        QA_CHECK(i + 19 < n_words, "A1: short image");
        for (j = 0; j < 15; j++)
            QA_CHECK(words[i + 1 + j] == (0x100u | bits_reversed(frame[j])), "A1: image byte %u", j);
        QA_CHECK(words[i + 16] == 0x100 && words[i + 17] == 0x0AB && words[i + 18] == 0x0AA &&
                 words[i + 19] == 0x0AF, "A1: end of the image");
        images++;
        i += 19;
    }
    if (lost) {
        QA_CHECK(images <= (full ? 2u : 1u), "A1: %u images", images);
        QA_CHECK(n_words > 0 && words[n_words - 1] != 0x0AD, "A1: power-down while BUSY is low");
        return;
    }
    QA_CHECK(images == (full ? 2u : 1u), "A1: %u images", images);
    /* init 8; per pass settings 12, AC 2B, 40 A9, the image from A8 on 20, power-down 3 */
    QA_CHECK(n_words == (full ? 86u : 47u), "A1: %u words", n_words);
    QA_CHECK(n_words >= 3 && words[n_words - 3] == 0x0AE && words[n_words - 2] == 0x028 &&
             words[n_words - 1] == 0x0AD, "A1: job does not end with the power-down");
}

static int digit(uint8_t g) { return g <= 9 ? g : (g == EINK_GLYPH_BLANK ? 0 : -1000); }

static void check_temp(const eink_state_t *s, const uint8_t raw[EINK_STATE_BYTES])
{
    int32_t t = (int32_t)s->temp_dc * 10, shown;
    if (s->fahrenheit)
        t = (int32_t)(int16_t)(t * 18 / 10 + 3200);   /* expected F value, as the stock code */
    if (t < -990) {
        QA_CHECK(raw[EINK_S_TEMP_TENTH] == EINK_GLYPH_L, "below -9.9 must show L");
        return;
    }
    if (t >= 20000)
        return;   /* not representable: see README (>= 200.0 shown wrongly) */
    if (t < 0) {
        QA_CHECK(raw[EINK_S_TEMP_TENS] == EINK_GLYPH_MINUS, "minus sign");
        shown = -(digit(raw[EINK_S_TEMP_UNITS]) * 10 + digit(raw[EINK_S_TEMP_TENTH]));
        QA_CHECK(shown == -((-t) / 10), "temp %d shown %d", (int)t, (int)shown);
    } else {
        shown = (raw[EINK_S_TEMP_100] == 1 ? 1000 : 0) + digit(raw[EINK_S_TEMP_TENS]) * 100 +
                digit(raw[EINK_S_TEMP_UNITS]) * 10 + digit(raw[EINK_S_TEMP_TENTH]);
        QA_CHECK(shown == t / 10, "temp %d shown %d", (int)t, (int)shown);
    }
}

/* LN, A1: the first job is a full refresh and ends; the next one is a partial, abandoned after
 * `steps` steps (it has 4). Returns true if it did not end: the next job must be a full then. */
static bool lose_a_job(eink_job_t *job, const uint8_t shown[EINK_FRAME_BYTES], unsigned steps)
{
    unsigned n = 0;
    uint32_t ms = 1;

    eink_job_start(job, shown, false);
    QA_CHECK(job->full, "LN, A1: first job is a partial");
    while (eink_job_step(job) != 0)
        QA_CHECK(++n < 16, "LN, A1: first job does not terminate");
    eink_job_start(job, shown, false);
    QA_CHECK(!job->full, "LN, A1: second job is a full");
    while (steps-- > 0 && ms != 0)
        ms = eink_job_step(job);
    return ms != 0;
}

/* The job sequencer with a fuzzed config and the frame of an arbitrary raw state. The order in
 * which it reads the input is part of the corpus: do not change it. */
static void fuzz_job(qa_rd_t *r, const uint8_t raw[EINK_STATE_BYTES])
{
    eink_config_t cfg;
    eink_job_t job;
    uint8_t frame[EINK_FRAME_BYTES], shown[EINK_FRAME_BYTES];
    unsigned steps = 0;
    bool asked = qa_bool(r), full = asked, driven, ln, a1, lost_job = false;

    /* any 4-bit type code; the types without a sequence must be refused */
    eink_default_config(&cfg, (eink_panel_t)(qa_u8(r) % 16u));
    cfg.partial_pll = qa_u8(r);
    driven = cfg.panel == EINK_PANEL_WF || cfg.panel == EINK_PANEL_LN ||
             cfg.panel == EINK_PANEL_W2 || cfg.panel == EINK_PANEL_W3 ||
             cfg.panel == EINK_PANEL_A1;
    a1 = cfg.panel == EINK_PANEL_A1;
    bus = a1 ? &roles_a1 : &roles_wf;
    lvl[BOARD_EINK_BUSY_PORT][BOARD_EINK_BUSY_PIN] = a1;
    busy_low_n = 0;
    QA_CHECK((eink_init(&cfg) == 0) == driven, "type %d %s", (int)cfg.panel,
             driven ? "refused" : "accepted");
    if (!driven) {
        eink_default_config(&cfg, EINK_PANEL_WF);
        QA_CHECK(eink_init(&cfg) == 0, "WF refused");
    }
    ln = cfg.panel == EINK_PANEL_LN;
    eink_raw_render(raw, frame);                    /* with this panel's map */
    if (a1)
        QA_CHECK(frame[15] == 0 && frame[16] == 0, "A1: a line above 119");
    /* prev: what the panel shows; a partial sends it as plane 0x1C before 0x18 */
    memset(&job, 0, sizeof job);
    qa_bytes(r, job.prev, sizeof(job.prev));
    memcpy(shown, job.prev, sizeof(shown));

    if (ln || a1)
        full = lose_a_job(&job, shown, qa_u8(r) % 5u) || asked;
    if (a1) {                                       /* BUSY low at one of the checks */
        busy_low_at = qa_u8(r) % 8u;
        busy_low_n = qa_u8(r) % (A1_POLLS + 8u);
        lost_job = busy_low_n > A1_POLLS && busy_low_at < (full ? 6u : 3u);
    }
    n_words = 0;
    n_resets = 0;
    busy_reads = 0;
    eink_job_start(&job, frame, asked);
    QA_CHECK((job.full != 0) == full, "type %d: full %d, expected %d", (int)cfg.panel,
             job.full, full);
    QA_CHECK(memcmp(job.prev, shown, sizeof(shown)) == 0, "eink_job_start touched prev");
    while (eink_job_step(&job) != 0) {
        QA_CHECK(++steps < (a1 ? 16u + A1_POLLS : 16u), "job does not terminate");
        /* BUSY is low here on every type but A1: it may end the waits after a DRF, no other */
        QA_CHECK(eink_job_wait_on_busy(&job) == ((cfg.panel == EINK_PANEL_WF || ln) &&
                 (job.step == 2u || (full && !ln && job.step == 5u))),
                 "type %d: BUSY wait, step %d", (int)cfg.panel, job.step);
    }
    QA_CHECK(memcmp(job.prev, lost_job ? shown : frame, sizeof(job.prev)) == 0,
             "prev after the job");
    QA_CHECK(eink_job_gave_up(&job) == lost_job, "type %d: gave up", (int)cfg.panel);
    if (a1) {
        check_a1_words(frame, full, lost_job);
        n_words = 0;
        QA_CHECK(eink_job_step(&job) == 0 && n_words == 0, "A1: words after the end");
        eink_job_start(&job, frame, false);
        QA_CHECK((job.full != 0) == lost_job, "A1: job after one %s", lost_job ? "given up" : "done");
    } else {
        check_uc_words(frame, shown, full, ln);
    }
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size)
{
    qa_rd_t r = { data, size };
    eink_state_t s;
    uint8_t raw[EINK_STATE_BYTES], frame[EINK_FRAME_BYTES + 1], frame2[EINK_FRAME_BYTES];

    memset(&s, 0, sizeof(s));
    s.show_clock = qa_bool(&r);
    s.hour = qa_u8(&r);
    s.minute = qa_u8(&r);
    s.show_temp = qa_bool(&r);
    s.temp_dc = (int16_t)qa_u16(&r);
    s.fahrenheit = qa_bool(&r);
    s.show_humidity = qa_bool(&r);
    s.humidity = qa_u8(&r);
    s.face = (eink_face_t)(qa_u8(&r) % 8u);
    s.battery = (eink_batt_t)(qa_u8(&r) % 4u);
    s.ble_icon = qa_bool(&r);

    eink_state_to_raw(&s, raw);
    if (s.show_clock && s.hour < 24 && s.minute < 60) {
        QA_CHECK(raw[EINK_S_HOUR_TENS] * 10 + raw[EINK_S_HOUR_UNITS] == s.hour, "hour");
        QA_CHECK(raw[EINK_S_MIN_TENS] * 10 + raw[EINK_S_MIN_UNITS] == s.minute, "minute");
    }
    if (s.show_humidity) {
        uint8_t h = s.humidity > 99 ? 99 : s.humidity;
        QA_CHECK(digit(raw[EINK_S_HUM_TENS]) * 10 + digit(raw[EINK_S_HUM_UNITS]) == h, "humidity");
    }
    if (s.show_temp)
        check_temp(&s, raw);

    frame[EINK_FRAME_BYTES] = 0x5A;
    eink_render(&s, frame);
    eink_render(&s, frame2);
    QA_CHECK(frame[EINK_FRAME_BYTES] == 0x5A, "frame overrun");
    QA_CHECK(memcmp(frame, frame2, EINK_FRAME_BYTES) == 0, "render not deterministic");

    /* arbitrary raw state (the stock BLE overlay mode writes raw bytes) */
    qa_bytes(&r, raw, sizeof(raw));
    eink_raw_render(raw, frame2);

    fuzz_job(&r, raw);

    /* refresh policy with arbitrary fields */
    {
        eink_policy_t p;
        uint8_t m = qa_u8(&r);
        eink_policy_init(&p);
        p.max_partials = qa_u8(&r);
        p.full_per_hour = qa_u8(&r);
        p.partial_count = qa_u8(&r);
        p.force_full = false;
        eink_policy_on_minute(&p, m);
        if (m == 0 || m == 30)
            QA_CHECK(eink_policy_begin_update(&p), "no full refresh at :%02u", m);
        else
            (void)eink_policy_begin_update(&p);
    }
    return 0;
}
