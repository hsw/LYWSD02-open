/* LYWSD02 segment e-ink driver (open re-implementation of the stock driver).
 *
 * Compatible with stock firmware 1.1.2_0097; see docs/eink-controller.md for the
 * protocol and the confidence of each claim.
 *
 * Layers:
 *   1. logical model  eink_state_t  --eink_state_to_raw()-->  30-byte stock state
 *      (same result as the stock clock face)
 *   2. raw state  --eink_raw_render()-->  17-byte segment frame (same result as stock)
 *   3. frame  --eink_job_step() / eink_update()-->  panel (UC81xx-like controller, 9-bit SPI,
 *      panel types 0 "WF" / 1 "LN" / 2 "W2" / 3 "W3"; this unit reports hw "F2_WF" = type 0;
 *      type 6 "A1" has another controller)
 *   4. eink_policy_*: stock partial/full refresh policy.
 *
 * Only hal.h and board.h are used for hardware access.
 */
#ifndef EINK_H
#define EINK_H

#include <stdint.h>
#include <stdbool.h>

#define EINK_FRAME_BYTES 17   /* 136 segment bits, segment k = bit (0x80>>(k&7)) of byte k>>3 */
#define EINK_SEGMENTS    136
#define EINK_STATE_BYTES 30   /* logical state */

/* ---- glyph values understood by the font (eink_font[]) -------------------------- */
#define EINK_GLYPH_BLANK 10
#define EINK_GLYPH_L     11
#define EINK_GLYPH_H     12
#define EINK_GLYPH_MINUS 13
#define EINK_GLYPH_C     14
#define EINK_GLYPH_F     15
#define EINK_GLYPH_S     16
#define EINK_GLYPH_T     17
/* any value >= 18 is skipped by the mapper (blank) */

/* ---- raw 30-byte state layout (index into uint8_t raw[30]) ------------------------
 * Digit cells hold a glyph value; flag bytes light their segment(s) only when == 1.
 * Screen positions are from the live segment walk (docs/eink-segment-map.md); cells 4-7 and
 * flags 05/11/12/16/17/18/1A are used only by stock's BLE overlay mode, never by the clock face.
 * "position" = what the stock clock face uses it for (see doc for confidence).
 * The segs are the WF map's (also W2, W3); LN and A1 have their own, see eink_font.c. */
enum {
    EINK_S_HOUR_TENS  = 0x00, /* cell 0  (stock: hour / 10, leading 0 shown)       */
    EINK_S_HOUR_UNITS = 0x01, /* cell 1                                            */
    EINK_S_MIN_TENS   = 0x02, /* cell 2                                            */
    EINK_S_MIN_UNITS  = 0x03, /* cell 3                                            */
    EINK_S_CELL4      = 0x04, /* cell 4  small digit right of the minutes (overlay mode only) */
    EINK_S_FLAG05     = 0x05, /* segs 5+124: leading '1' of the lower-left "1888"  */
    EINK_S_CELL5      = 0x06, /* cell 5  lower-left "888", 1st (overlay mode only)   */
    EINK_S_CELL6      = 0x07, /* cell 6  lower-left "888", 2nd (overlay mode only)   */
    EINK_S_CELL7      = 0x08, /* cell 7  lower-left "888", 3rd (overlay mode only)   */
    EINK_S_HUM_TENS   = 0x09, /* cell 8                                            */
    EINK_S_HUM_UNITS  = 0x0A, /* cell 9                                            */
    EINK_S_TEMP_100   = 0x0B, /* flag, 2 segs (39,40): leading "1" of temperature  */
    EINK_S_TEMP_TENS  = 0x0C, /* cell 10 (also '-' for negative temperatures)      */
    EINK_S_TEMP_UNITS = 0x0D, /* cell 11                                           */
    EINK_S_TEMP_TENTH = 0x0E, /* cell 12                                           */
    EINK_S_COLON_A    = 0x0F, /* seg 91, always on in clock face (colon dot)       */
    EINK_S_COLON_B    = 0x10, /* seg 79, always on in clock face (colon dot)       */
    EINK_S_FLAG11     = 0x11, /* seg 42: third colon dot, below the clock colon    */
    EINK_S_FLAG12     = 0x12, /* seg 56: small dot beside cell 4                   */
    EINK_S_TEMP_DP    = 0x13, /* seg 15, temperature decimal point                 */
    EINK_S_BATTERY    = 0x14, /* 0: seg 113 only (stock low-battery), 1: 113+107, 10: off */
    EINK_S_BLE        = 0x15, /* seg 92, stock: ctx[7] (BLE-connected icon, inferred) */
    EINK_S_FLAG16     = 0x16, /* seg 85: "TDS"                                     */
    EINK_S_FLAG17     = 0x17, /* seg 87: "PM2.5"                                   */
    EINK_S_FLAG18     = 0x18, /* seg 61: small '%' above cell 4                    */
    EINK_S_PERCENT    = 0x19, /* seg 41, always on in clock face ('%')             */
    EINK_S_FLAG1A     = 0x1A, /* seg 86: '%' before "TDS"                          */
    EINK_S_DEG_F      = 0x1B, /* seg 29, unit icon degF                            */
    EINK_S_DEG_C      = 0x1C, /* seg 19, unit icon degC                            */
    EINK_S_FACE       = 0x1D  /* comfort face 0..4, 10 = off (6 segs 20,21,24,27,30,31) */
};

/* ---- logical model ---------------------------------------------------------------- */
typedef enum {
    EINK_FACE_OFF = 0,
    EINK_FACE_COMFORT,     /* stock value 0 "( ^ _ ^ )": 19.0<=T<27.1 C and 20<=RH<86 */
    EINK_FACE_ALT1,        /* stock value 1 "( - _ - )": only via BLE overlay       */
    EINK_FACE_UNCOMFORT,   /* stock value 2 "( - ^ - )": used otherwise             */
    EINK_FACE_ALT3,        /* stock value 3 "( \ _ / )": only via BLE overlay       */
    EINK_FACE_ALL          /* stock value 4: all six face segments (test pattern)     */
} eink_face_t;

typedef enum {
    EINK_BATT_OFF = 0,     /* stock: battery OK -> icon hidden                         */
    EINK_BATT_LOW,         /* stock value 0 (one segment) shown when Vbat is low       */
    EINK_BATT_BOTH         /* stock value 1 (both segments), only in the test pattern  */
} eink_batt_t;

typedef struct {
    bool        show_clock;
    uint8_t     hour;           /* rendered as two digits, leading zero shown (stock)   */
    uint8_t     minute;
    bool        show_temp;
    int16_t     temp_dc;        /* temperature in 0.1 degC (stock keeps 0.01 degC)       */
    bool        fahrenheit;     /* convert and light the degF icon instead of degC       */
    bool        show_humidity;
    uint8_t     humidity;       /* %RH, clamped to 0..99                                 */
    eink_face_t face;
    eink_batt_t battery;
    bool        ble_icon;
    bool        show_batt_pct;  /* battery % in the lower-left "888" field (cells 5-7)    */
    uint8_t     batt_pct;       /* 0..100, right-aligned, plus the '%' before "TDS"       */
    uint8_t     hint;           /* 1..9: digit in cell 4 (small, right of the minutes);
                                 * 0 = off. Used for the boot-guard gesture hint.         */
} eink_state_t;

/* Stock comfort rule: 19.00 <= T < 27.10 degC and 20 <= RH < 86. */
eink_face_t eink_comfort_face(int16_t temp_dc, uint8_t humidity);

/* Logical model -> stock 30-byte raw state (as stock). */
void eink_state_to_raw(const eink_state_t *s, uint8_t raw[EINK_STATE_BYTES]);
/* Raw state -> 17-byte frame (same frames as stock), with the segment map of the panel
 * type given to eink_init() (WF before that). */
void eink_raw_render(const uint8_t raw[EINK_STATE_BYTES], uint8_t frame[EINK_FRAME_BYTES]);
/* Convenience: both steps. */
void eink_render(const eink_state_t *s, uint8_t frame[EINK_FRAME_BYTES]);

static inline void eink_frame_set_seg(uint8_t frame[EINK_FRAME_BYTES], uint8_t seg, bool on)
{
    if (seg >= EINK_SEGMENTS) return;
    if (on) frame[seg >> 3] |= (uint8_t)(0x80u >> (seg & 7u));
    else    frame[seg >> 3] &= (uint8_t)~(0x80u >> (seg & 7u));
}

/* ---- controller driver -------------------------------------------------------------- */
typedef enum {
    EINK_PANEL_WF = 0,  /* hw rev "F2_WF" (this unit) */
    EINK_PANEL_LN = 1,  /* own segment map, waveforms and sequence */
    EINK_PANEL_W2 = 2,  /* its own waveform set */
    EINK_PANEL_W3 = 3,  /* its own waveform set */
    EINK_PANEL_A1 = 6   /* another controller: own pin roles, segment map and sequence */
} eink_panel_t;

typedef struct {
    eink_panel_t panel;
    uint8_t  partial_pll;      /* cmd 0x30 data on partial updates: stock 3 (default) or 5;
                                * not used by LN and A1 */
    uint16_t partial_wait_ms;  /* refresh wait of a partial, see eink_default_config() */
    uint16_t full_wait_ms;     /* refresh wait of a full (WF, W2, W3: of each pass; LN: of
                                * the only one; A1: of the first, the second gets
                                * partial_wait_ms) */
    bool     busy_wait;        /* WF, LN: a refresh wait may end when BUSY (P0_7) goes high;
                                * the fixed wait above stays the ceiling. Default true. */
} eink_config_t;

/* Defaults of one panel type, with stock's refresh waits (partial / full, ms):
 * WF, W2, W3 2500 / 4000 (stock partial in overlay mode: 700), LN 1500 / 3500,
 * A1 1500 / 2000. Any other type gets WF's values; eink_init() is what refuses a type. */
void eink_default_config(eink_config_t *cfg, eink_panel_t panel);
/* Configure pins and pulse reset. Returns 0, or -1 for an
 * unsupported panel type. With a configuration: once at the start; later only while no job
 * runs; a job that was running must not be stepped any further. With NULL (configuration
 * kept): right before each eink_job_start(). Not after every wake-up: the HAL restores the
 * pins then (hal_da14585_restore_pads()), and a job sleeps through its waits, so the reset
 * pulse would cut off a running refresh.
 * LN and A1 keep their pins driven between updates, as stock: there eink_init(NULL) does
 * nothing (LN's job gives the reset itself; A1 gets none, its controller keeps the old image,
 * which a partial needs), and eink_release_pins() leaves the pins driven (the HAL restores
 * their levels after a wake-up). */
int  eink_init(const eink_config_t *cfg);
/* Send POF (0x02 + data 0x03; A1: AE 28 AD). The jobs below already end with it. */
void eink_power_off(void);
/* Turn all e-ink pins into inputs before long sleep / shutdown (LN, A1: does nothing). */
void eink_release_pins(void);

/* Non-blocking update: start a job, then call eink_job_step() after the returned delay
 * (milliseconds) until it returns 0. Each call sends its words with
 * busy waits in between, some tens of ms at most.
 *   partial (stock step 2): reset+PON, 100 ms, partial init+LUT, 1C[prev], 18[frame], DRF,
 *                           wait, POF. The 1C write is not in stock (see eink_job_step).
 *   full    (stock step 3): two passes, LUT set A with ~frame then LUT set B with frame,
 *                           each pass reset+PON ... DRF, 4.1 s, POF. Total ~8.6 s.
 * The wait after DRF (2.5 s / 4.1 s) is a ceiling: the caller may run the POF step as
 * soon as BUSY goes high (eink_job_wait_on_busy below), ~1.2 s / ~2.45 s + ~1.5 s.
 * prev is what the panel shows, as far as the driver knows. A partial sends it as the
 * controller's "old" plane 0x1C, because the reset before every update wipes that plane
 * (docs/eink-controller.md §6, partial-update model). eink_job_start() never touches it:
 * keep the job in memory that lives across updates and zero it once before the first use
 * (all off). eink_job_step() sets prev = frame right after the DRF that shows the frame
 * (the partial's DRF, pass 2's DRF of a full).
 *
 * LN, stock's blocks with a reset and 1C[~prev] added and one pass in a full (step_ln):
 *   partial: reset+PON, 100 ms, partial init+LUT, 1C[~prev], 18[~frame], DRF, 1.5 s, POF, 100 ms.
 *   full:    reset+PON, 100 ms, full init+LUT, 18[~frame], 1C[~frame], DRF, 3.5 s, POF, 100 ms.
 * Its waits after DRF are ceilings too. If no job has run to its end since eink_init(cfg), or
 * the last one was abandoned, eink_job_start() turns a partial into a full: see job->full.
 *
 * A1 has stock's own sequence and LN's rule for a first or abandoned job. Its controller
 * holds the old image, so prev is kept up to date but not sent:
 *   partial: init, 100 ms, settings, image, refresh, 1.5 s, power-down, 100 ms.
 *   full:    reset, then the same with the full's settings and 2.0 s, and right after its
 *            power-down once more from the partial's settings on. Total ~3.8 s.
 * The call that sends the image also busy-waits 30 ms after it, as stock.
 * It needs BUSY high at two places before each image and before each power-down. While
 * BUSY is low the step goes no further and returns 50 ms: call it again as usual, it goes
 * on from there. After 60 such waits in a row (3 s) and BUSY still low it gives up:
 * the job ends (returns 0) without a power-down and without
 * touching prev, and the next one is a full refresh. prev is set at the power-down here. */
typedef struct {
    uint8_t frame[EINK_FRAME_BYTES];
    uint8_t full;
    uint8_t step;
    uint8_t prev[EINK_FRAME_BYTES];   /* displayed frame; not touched by eink_job_start() */
} eink_job_t;

void     eink_job_start(eink_job_t *job, const uint8_t frame[EINK_FRAME_BYTES], bool full);
uint32_t eink_job_step(eink_job_t *job);
/* After eink_job_step() returned 0 and before the next job: A1 gave this job up because BUSY
 * stayed low (never on the other types). */
bool     eink_job_gave_up(const eink_job_t *job);

/* Replace the job's frame before it is sent (late render): allowed until the step that
 * writes it, i.e. while eink_job_frame_unsent() (the second call sends it for both kinds,
 * on A1 a later one if BUSY was low; a full sends the same frame again in pass 2, except on
 * LN, which has one pass). Returns false, frame unchanged, after that. */
bool     eink_job_frame_unsent(const eink_job_t *job);
bool     eink_job_set_frame(eink_job_t *job, const uint8_t frame[EINK_FRAME_BYTES]);

/* 1 or 2 while the job is inside the refresh wait of pass 1 or 2 (a full has two, on LN one;
 * a partial one): the last step sent DRF (0x12) and the next one sends POF; 0 otherwise.
 * A1: always 0. */
uint8_t  eink_job_in_refresh(const eink_job_t *job);

/* BUSY (P0_7, input without pull): the controller pulls it low from DRF while the
 * waveform runs and drives it high when done (WF unit, docs/eink-controller.md §6;
 * stock type 0 never reads it). Call right after an eink_job_step() that returned a
 * refresh wait: true if that wait may end early, as soon as BUSY goes high, i.e.
 * busy_wait is on, the panel is type WF or LN, and BUSY reads low now (the controller has
 * taken the refresh). False means wait the returned time as before: no BUSY line, BUSY
 * stuck high, or another panel type. Either way the returned time stays the ceiling, so
 * a BUSY stuck low only costs the old fixed wait. */
bool     eink_job_wait_on_busy(const eink_job_t *job);
/* The BUSY part of the test above alone: busy_wait on, panel WF or LN, in a refresh wait (no
 * pin read). eink_job_wait_on_busy() = this && BUSY low. With this true and BUSY high
 * at DRF the wait is a fixed one although BUSY would apply (no or stuck-high BUSY line):
 * the firmware counts those (DIAG). */
bool     eink_job_busy_applies(const eink_job_t *job);
/* BUSY reads high (no refresh running). */
bool     eink_busy_released(void);

/* Blocking wrappers (use hal_delay_ms between steps). They share one file-static job, so
 * prev chains from one blocking call to the next (all off before the first one). Do not
 * mix them with your own eink_job_t on the same panel: each job tracks its own prev. */
void eink_update(const uint8_t frame[EINK_FRAME_BYTES], bool full);
void eink_clear(void);  /* full refresh of an all-off frame (stock step 0) */

#if defined (APP_EINK_TEST) && APP_EINK_TEST
/* ---- test jobs (make EINK_TEST=1 only; never in a production image) -----------------
 * Raw-frame jobs for the live experiments of docs/eink-controller.md §10: segment map,
 * partial-update model, pad byte. Full and clear are eink_job_step()'s full sequence
 * unchanged; partial is eink_job_step()'s partial sequence with these knobs:
 *   EINK_TJOB_NO_RESET  step 0 skips the hardware reset pulse
 *   EINK_TJOB_NO_PON    step 0 skips PON (0x04)
 *   EINK_TJOB_PLANE2    write plane 0x1C [plane2 x17, pad] right before 0x18
 *   EINK_TJOB_DEEP_SLEEP (any mode) after the final POF and its 100 ms wait, send DSLP
 *                       0x07 + check byte 0xA5 (UC81xx deep sleep; neither stock nor our
 *                       production firmware sends it); only a hardware reset wakes it
 *   pad                 18th byte of every plane written (stock partial: 0xFF)
 * The test partial never writes 1C on its own: the host names plane 2 explicitly, so every
 * variant of the experiments in docs/eink-controller.md §6 sends the same bytes as when it
 * was run. Hence:
 *   flags PLANE2, pad 0xFF, plane2 = base.prev  word for word eink_job_step()'s partial
 *                       (variant E, production since 2026-12-19);
 *   flags 0, pad 0xFF   the production partial before that: reset, 18 only, no 1C
 *                       (variant B, which loses OFF transitions; kept for comparison);
 *   flags NO_RESET      stock's minute update (variant A).
 * Every test job keeps base.prev up to date as eink_job_step() does (a partial sets it
 * after its DRF whatever the flags), but the test partial does not read it. */
#define EINK_TJOB_PARTIAL   1u
#define EINK_TJOB_FULL      2u
#define EINK_TJOB_CLEAR     3u   /* full two-pass refresh of an all-off frame (= eink_clear) */

#define EINK_TJOB_NO_RESET  0x01u
#define EINK_TJOB_NO_PON    0x02u
#define EINK_TJOB_PLANE2    0x04u
#define EINK_TJOB_DEEP_SLEEP 0x10u
#define EINK_TJOB_FLAGS_ALL 0x17u

typedef struct {
    eink_job_t base;                    /* frame / full / step / prev, as for eink_job_step() */
    uint8_t    flags;                   /* EINK_TJOB_* (full/clear: DEEP_SLEEP only)    */
    uint8_t    dslp_sent;               /* DSLP went out at the end of this job         */
    uint8_t    pad;
    uint8_t    plane2[EINK_FRAME_BYTES];
} eink_tjob_t;

/* The configured panel takes test jobs: their words are those of WF, W2 and W3. */
bool     eink_tjob_supported(void);
/* mode EINK_TJOB_*; flags/pad/plane2 apply to partial only (ignored for full/clear),
 * except EINK_TJOB_DEEP_SLEEP (any mode); plane2 may be NULL unless EINK_TJOB_PLANE2. */
void     eink_tjob_start(eink_tjob_t *job, uint8_t mode, uint8_t flags, uint8_t pad,
                         const uint8_t frame[EINK_FRAME_BYTES],
                         const uint8_t plane2[EINK_FRAME_BYTES]);
uint32_t eink_tjob_step(eink_tjob_t *job);
/* Pins to outputs at their idle levels (BS, CS, RST high; SDA, SCL low) WITHOUT the
 * reset pulse that eink_init() gives (eink_init drives RST low first). */
void     eink_pins_idle(void);
/* eink_job_in_refresh() of the test job's base */
uint8_t  eink_tjob_in_refresh(const eink_tjob_t *job);

/* ---- controller read-back (test image only; stock never reads the controller) -------
 * One command word as usual (CS low, D/C bit 0, 8 bits), then with CS still low SDA
 * (P2_3) becomes an input with pull-down BEFORE the first read clock, so the MCU never
 * drives against the controller; then n x 8 clocks on SCL. Each bit is sampled while
 * SCL is low, just before its rising edge (the controller is expected to shift out on
 * the falling edge, the first bit after the command's last falling edge). Then CS high
 * and SDA back to an output at its idle level (low). Framing variants, since 3-wire
 * read framing varies between controllers:
 *   EINK_READ_DUMMY   one extra clock before the first data bit (dummy bit)
 *   EINK_READ_NINE    one extra clock before every data byte (9-bit read words)
 * With the pull-down a controller that does not answer reads as 0x00, and the clocks it
 * sees as a write are command words 0x00 without parameters. Takes < 2 ms. */
#define EINK_READ_MAX       8u
#define EINK_READ_DUMMY     0x01u
#define EINK_READ_NINE      0x02u
#define EINK_READ_FLAGS_ALL 0x03u
void     eink_read(uint8_t c, uint8_t n, uint8_t rflags, uint8_t *out);
/* Level of P0_7 (input, no pull; BUSY on the panel types that use it, low = busy). */
bool     eink_aux_level(void);
#endif

/* ---- refresh policy (as stock) -------------- */
typedef struct {
    uint8_t max_partials;   /* full after more than this many partials; 255 = never (stock default) */
    uint8_t full_per_hour;  /* extra full refreshes per hour, stock default 2 (=> :00 and :30) */
    uint8_t partial_count;
    bool    force_full;
} eink_policy_t;

void eink_policy_init(eink_policy_t *p);
/* Call when the displayed minute changes. Requests a full refresh at :00 and :30 and when
 * minute % (60 / full_per_hour) == 0 (as stock). */
void eink_policy_on_minute(eink_policy_t *p, uint8_t minute);
/* Call before every update; returns true if this update must be a full refresh
 * (as stock). */
bool eink_policy_begin_update(eink_policy_t *p);

#endif
