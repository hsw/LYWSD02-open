/* LYWSD02-open application core (FULL build): clock (BM8563), measurements (SHTC3 +
 * GPADC), BTHome advertising, e-ink display scheduling. Initialised when the recovery
 * window closes (recovery.c, kernel timer; never in safe mode), with BLE already up; the
 * boot guard and its timers live in boot_guard.c / user_app.c.
 *
 * Everything runs from app_easy_timer callbacks (kernel timers, compatible with
 * extended sleep). The longest callbacks are the e-ink steps that send a frame: some tens
 * of ms of bit-banging and busy waits, on every panel type (interrupts stay on). Pure logic
 * lives in app_logic.c (host-tested). Behaviour: docs/behaviour.md. */
#include <string.h>

#include "rwip_config.h"
#include "app_easy_timer.h"
#include "app_easy_msg_utils.h"
#include "arch_api.h"
#include "arch_console.h"
#include "adc.h"

#include "hal.h"
#include "hal_da14585.h"
#include "board.h"
#include "shtc3.h"
#include "bm8563.h"
#include "eink.h"

#include "lywsd02_app.h"
#include "app_logic.h"
#include "boot_guard.h"
#include "app_diag.h"

#if (APP_MEAS_INTERVAL_S % 60u) != 0 || APP_MEAS_INTERVAL_S == 0
#error "APP_MEAS_INTERVAL_S must be a non-zero multiple of 60"
#endif
#define MEAS_EVERY_MIN   (APP_MEAS_INTERVAL_S / 60u)

#define MS_TO_TICKS(ms)  (((ms) + 9u) / 10u)   /* app_easy_timer: 10 ms units */

typedef enum { RTC_FAIL = 0, RTC_UNSET, RTC_OK } rtc_state_t;

/* ---- retained state ------------------------------------------------------------- */
static app_readings_t rd            __SECTION_ZERO("retention_mem_area0");
static app_batt_avg_t batt_avg      __SECTION_ZERO("retention_mem_area0");
static app_settings_t settings      __SECTION_ZERO("retention_mem_area0");
static uint8_t  rh_pct              __SECTION_ZERO("retention_mem_area0");
static uint8_t  batt_low            __SECTION_ZERO("retention_mem_area0");
static uint8_t  batt_pct_shown      __SECTION_ZERO("retention_mem_area0"); /* +1, 0 = none */
static uint8_t  packet_id           __SECTION_ZERO("retention_mem_area0");
static uint8_t  meas_minutes        __SECTION_ZERO("retention_mem_area0");
static uint8_t  rtc_state           __SECTION_ZERO("retention_mem_area0");
static uint8_t  rtc_inited          __SECTION_ZERO("retention_mem_area0");
static uint32_t last_utc            __SECTION_ZERO("retention_mem_area0");
static uint8_t  connected           __SECTION_ZERO("retention_mem_area0");

static timer_hnd minute_timer       __SECTION_ZERO("retention_mem_area0");
static timer_hnd eink_timer         __SECTION_ZERO("retention_mem_area0");
static timer_hnd conn_timer         __SECTION_ZERO("retention_mem_area0");
static uint8_t  periph_ready        __SECTION_ZERO("retention_mem_area0");
static uint8_t  disp_policy         __SECTION_ZERO("retention_mem_area0"); /* APP_DISP_* */

/* display. The job is retained and zeroed at boot: its prev (the frame on the panel, sent
 * as the controller's old plane by every partial) starts all off and survives between
 * updates. The first update after boot is a full refresh, except with the boot-guard hint
 * (a partial from all off, then the full at the end of the window). On panel types LN and
 * A1 the driver turns a partial into a full refresh after boot (so the hint comes with a
 * full too) and after a job that did not run to its end; A1's controller keeps the old image
 * by itself. */
#if !APP_EINK_TEST
static eink_job_t    eink_job       __SECTION_ZERO("retention_mem_area0");
#define DISP_JOB     (&eink_job)
#endif
static eink_policy_t eink_pol       __SECTION_ZERO("retention_mem_area0");
static uint8_t  eink_ok             __SECTION_ZERO("retention_mem_area0");
static uint8_t  eink_busy           __SECTION_ZERO("retention_mem_area0");
static uint8_t  eink_pending        __SECTION_ZERO("retention_mem_area0"); /* 1 = update, 2 = full */
static uint8_t  boot_screen         __SECTION_ZERO("retention_mem_area0"); /* gesture hint shown */
/* What the last frame was built with (see display_follow_rtc), also if its update was lost
 * (no free timer, A1 gave up): that one waits for the next request, at the latest the minute
 * tick, and is not tried again with every refresh of a connection. Plain .bss, see below. */
static uint8_t  frame_time;                       /* a time, not "--:--" */
static uint8_t  frame_fahrenheit;
/* refresh wait on BUSY (see eink_wake_start): the wake-up controller is armed for this
 * wait, and its interrupt came (set in interrupt context). Plain .bss: every RAM block is
 * retained in extended sleep (CFG_RETAIN_RAM_*_BLOCK), and RET_DATA is nearly full in
 * the EINK_TEST image. */
static uint8_t  eink_wake_armed;
static volatile uint8_t eink_wake_fired;
_Static_assert(APP_PANEL_WF == EINK_PANEL_WF && APP_PANEL_LN == EINK_PANEL_LN &&
               APP_PANEL_W2 == EINK_PANEL_W2 && APP_PANEL_W3 == EINK_PANEL_W3 &&
               APP_PANEL_A1 == EINK_PANEL_A1, "panel types");

#if APP_EINK_TEST
/* EINK_TEST (make EINK_TEST=1): raw test jobs; the clock face stays suspended after the
 * first request until the next reset */
_Static_assert(APP_EINK_FRAME_LEN == EINK_FRAME_BYTES, "e-ink frame size");
_Static_assert(APP_EINK_MODE_PARTIAL == EINK_TJOB_PARTIAL && APP_EINK_MODE_FULL == EINK_TJOB_FULL &&
               APP_EINK_MODE_CLEAR == EINK_TJOB_CLEAR, "e-ink test job modes");
_Static_assert(APP_EINK_F_NO_RESET == EINK_TJOB_NO_RESET && APP_EINK_F_NO_PON == EINK_TJOB_NO_PON &&
               APP_EINK_F_PLANE2 == EINK_TJOB_PLANE2 &&
               APP_EINK_F_DEEP_SLEEP == EINK_TJOB_DEEP_SLEEP &&
               ((APP_EINK_F_RELEASE | APP_EINK_F_SAMPLE | APP_EINK_F_SAMPLE_FLG |
                 APP_EINK_F_FLG_DUMMY) & EINK_TJOB_FLAGS_ALL) == 0, "e-ink test job flags");
_Static_assert(APP_EINK_READ_MAX == EINK_READ_MAX && APP_EINK_R_DUMMY == EINK_READ_DUMMY &&
               APP_EINK_R_NINE == EINK_READ_NINE, "e-ink read framing");
_Static_assert(APP_EINK_VALUE_MAX >= APP_EINK_STATUS_LEN && APP_EINK_VALUE_MAX >= APP_EINK_PAGE_LEN &&
               APP_EINK_VALUE_MAX <= APP_EINK_REQ_MAX, "EINK_TEST read value fits the attribute");
static eink_tjob_t       tjob       __SECTION_ZERO("retention_mem_area0");
/* The clock face's job is the test job's base: one prev for the one panel, and RET_DATA
 * has no room for two. They never overlap: a test job is refused while eink_busy, and the
 * clock face stays suspended once a test request came. */
#define DISP_JOB     (&tjob.base)
static app_eink_status_t tstat      __SECTION_ZERO("retention_mem_area0");
static uint8_t  face_suspended      __SECTION_ZERO("retention_mem_area0");
static uint8_t  panel_dslp          __SECTION_ZERO("retention_mem_area0"); /* DSLP, no RST since */
static uint8_t  pins_driven         __SECTION_ZERO("retention_mem_area0"); /* by a test job */
static uint8_t  sel_page            __SECTION_ZERO("retention_mem_area0"); /* read value page */
/* BUSY/FLG sampling from DRF to POF (flag SAMPLE), its own 50 ms timer */
static app_eink_ev_t smp_ev[APP_EINK_EV_MAX] __SECTION_ZERO("retention_mem_area0");
static app_eink_ev_t smp_prev       __SECTION_ZERO("retention_mem_area0");
static uint8_t  smp_has_prev        __SECTION_ZERO("retention_mem_area0");
static uint8_t  smp_on              __SECTION_ZERO("retention_mem_area0"); /* in a refresh wait */
static uint8_t  smp_pass2           __SECTION_ZERO("retention_mem_area0");
static uint16_t smp_k               __SECTION_ZERO("retention_mem_area0"); /* 50 ms ticks */
static uint32_t smp_wait            __SECTION_ZERO("retention_mem_area0"); /* refresh wait, ms */
static timer_hnd smp_timer          __SECTION_ZERO("retention_mem_area0");
#endif

/* ---- RTC + settings ---------------------------------------------------------------- */

static bool settings_read(uint8_t regs[APP_RTC_SETTINGS_LEN])
{
    uint8_t reg = APP_RTC_SETTINGS_REG;
    return hal_i2c_write_read(BOARD_I2C_ADDR_BM8563, &reg, 1, regs, APP_RTC_SETTINGS_LEN) == 0;
}

/* Make the RTC hold *want; true if it does, or acknowledged it (a write is not read back).
 * regs: the record as just read from the chip, NULL if it could not be read. It is written
 * only if it is not good: power lost during a write loses the settings. What counts is the
 * chip, not the RAM copy: a write that failed half-way can have changed it. */
static bool settings_store(const app_settings_t *want, const uint8_t *regs)
{
    uint8_t buf[1 + APP_RTC_SETTINGS_LEN];

    if (regs && app_settings_stored(regs, want))
        return true;
    buf[0] = APP_RTC_SETTINGS_REG;
    app_settings_pack(want, &buf[1]);
    if (hal_i2c_write(BOARD_I2C_ADDR_BM8563, buf, sizeof(buf)) != 0)
        return false;
    arch_printf("rtc: settings record written\r\n");
    return true;
}

/* Boot-time RTC setup. Never writes the time registers: a valid RTC time (VL clear)
 * is kept as is, an invalid one is only flagged until a client sets the clock. */
static void rtc_init(void)
{
    uint8_t regs[APP_RTC_SETTINGS_LEN];

    if (!settings_read(regs)) {
        app_settings_default(&settings);
        rtc_state = RTC_FAIL;
        arch_printf("rtc: no response\r\n");
        return;
    }
    if (!app_settings_unpack(regs, &settings))
        arch_printf("rtc: no stored settings, defaults\r\n");
    /* control registers (STOP/TEST off, interrupts off), then the record if it is not
     * good: it also keeps the alarms, CLKOUT and the timer off */
    if (bm8563_init() != BM8563_OK || !settings_store(&settings, regs)) {
        rtc_state = RTC_FAIL;
        return;
    }
    rtc_inited = 1;
    rtc_state = RTC_UNSET;   /* refined by rtc_read() */
}

/* RTC set up, now if it did not work before. While it is not, `settings` can hold the
 * defaults, which must not replace a good record: write nothing. */
static bool rtc_ready(void)
{
    if (!rtc_inited)
        rtc_init();
    return rtc_inited != 0;
}

/* A client's settings: store them, and use them only if the RTC has them. */
static bool settings_change(const app_settings_t *want)
{
    uint8_t regs[APP_RTC_SETTINGS_LEN];

    if (!settings_store(want, settings_read(regs) ? regs : NULL))
        return false;
    settings = *want;
    return true;
}

/* Read the RTC; updates rtc_state and last_utc. Returns true if last_utc is a time that was
 * read now (not trusted if rtc_state is RTC_UNSET). */
static bool rtc_read(void)
{
    bm8563_time_t t;
    bool lost = false;
    uint32_t utc;
    int rc;

    if (!rtc_ready())
        return false;
    rc = bm8563_get(&t, &lost);
    if (rc == BM8563_ERR_I2C) {
        rtc_state = RTC_FAIL;
        return false;
    }
    if (rc != BM8563_OK || bm8563_to_epoch(&t, &utc) != BM8563_OK) {
        rtc_state = RTC_UNSET;     /* registers hold no valid time (power loss) */
        return false;
    }
    last_utc = utc;
    rtc_state = lost ? RTC_UNSET : RTC_OK;
    return true;
}

/* ---- measurement ------------------------------------------------------------------- */

static uint16_t vbat_measure_mv(void)
{
    uint32_t sample;
    /* same sequence as stock / SDK battery_get_lvl(): offset calibration, then the
     * VBAT3V channel (sum of two conversions with opposite sign settings) */
    adc_offset_calibrate(ADC_INPUT_MODE_SINGLE_ENDED);
    sample = adc_get_vbat_sample(false);
    return app_vbat_sample_to_mv(sample);
}

/* The measurement is split around the e-ink power-up, with no busy wait (the SHTC3 needs
 * up to 12.1 ms). measure_begin() reads the battery ADC (panel off, unless a job still runs)
 * and sends the SHTC3 measure command; measure_end(), at least 20 ms later, reads the sensor
 * and publishes every reading at once (advert, GATT, the next frame). If the display job
 * starts right after measure_begin() (the minute tick, the first update), measure_end()
 * runs in the job's step 1, 100 ms after PON while the chip slept, and the frame is
 * rendered there, so the measurement costs no extra wake. Otherwise (display busy, not
 * driven, suspended) a 20 ms kernel timer ends it. Until measure_end() every reader sees
 * the previous complete readings, never a half-updated set. State in .bss (all RAM
 * blocks are retained; RET_DATA is nearly full in the EINK_TEST image). */
#define MEAS_TIMER_MS    20u   /* > SHTC3_MEAS_MS */
_Static_assert(MEAS_TIMER_MS > SHTC3_MEAS_MS, "SHTC3 measurement time");

static uint8_t   meas_pending;     /* measure_begin() ran, measure_end() not yet */
static uint8_t   meas_in_job;      /* measure_end() runs in the display job's step 1 */
static uint8_t   meas_sht_ok;      /* the measure command was accepted */
static uint16_t  meas_vbat_mv;
static timer_hnd meas_timer;

static void measure_end(void);

static void meas_timer_cb(void)
{
    meas_timer = EASY_TIMER_INVALID_TIMER;
    if (meas_pending)
        measure_end();
}

static void measure_begin(void)
{
    if (meas_pending)
        measure_end();      /* the last one never ended (no free timer): long ready by now */
    meas_vbat_mv = vbat_measure_mv();     /* panel and sensor idle */
    meas_sht_ok = (shtc3_start() == SHTC3_OK) ? 1u : 0u;
    meas_pending = 1;
    meas_in_job = 0;
}

/* After the display request: job_started = a display job was started by that request, so
 * its step 1 comes T_AFTER_PON (100 ms) later and ends the measurement; else a timer. */
static void measure_follow(bool job_started)
{
    if (!meas_pending)
        return;
    if (job_started) {
        meas_in_job = 1;
        return;
    }
    meas_timer = app_easy_timer(MS_TO_TICKS(MEAS_TIMER_MS), meas_timer_cb);
    /* no free timer: the next measure_begin() ends it */
}

static void measure_end(void)
{
    int16_t t;
    uint16_t rh;
    uint8_t svc[APP_ADV_SVC_DATA_MAX];
    size_t n;

    meas_pending = 0;
    meas_in_job = 0;
    if (meas_timer != EASY_TIMER_INVALID_TIMER) {
        app_easy_timer_cancel(meas_timer);
        meas_timer = EASY_TIMER_INVALID_TIMER;
    }
    if (meas_sht_ok && shtc3_fetch(&t, &rh) == SHTC3_OK) {
        rd.th_valid = true;
        rd.t_centi_c = t;
        rd.rh_centi = rh;
        rh_pct = app_rh_centi_to_pct(rh);
    } else {
        rd.th_valid = false;
        arch_printf("shtc3: read failed\r\n");
    }

    rd.batt_mv = meas_vbat_mv;
    app_diag_set_batt_mv(rd.batt_mv);
    {
        uint16_t avg_mv = app_batt_avg_push(&batt_avg, rd.batt_mv);
        uint8_t shown = batt_pct_shown ? (uint8_t)(batt_pct_shown - 1u) : APP_BATT_PCT_NONE;
        batt_pct_shown = (uint8_t)(app_batt_pct_hyst(shown, app_battery_percent(avg_mv)) + 1u);
    }
    rd.batt_pct = app_battery_percent(rd.batt_mv);
    rd.batt_valid = true;
    batt_low = app_batt_is_low(&batt_avg) ? 1u : 0u;

    packet_id++;
    n = app_build_bthome_svc_data(&rd, packet_id, svc, sizeof(svc));
    if (n)
        app_adv_set_payload(svc, (uint8_t)n);
    app_gatt_update_readings();
}

/* ---- display ----------------------------------------------------------------------- */

static void build_frame(uint8_t frame[EINK_FRAME_BYTES])
{
    eink_state_t s;
    uint8_t raw[EINK_STATE_BYTES];
    uint8_t h = 0, m = 0, sec = 0, left;

    memset(&s, 0, sizeof(s));
    s.show_clock = true;
    if (rtc_state == RTC_OK) {
        app_local_hms(last_utc, settings.tz_hours, &h, &m, &sec);
        s.hour = h;
        s.minute = m;
    }
    if (rd.th_valid) {
        s.show_temp = true;
        s.temp_dc = app_centi_to_deci(rd.t_centi_c);
        s.fahrenheit = settings.fahrenheit;
        s.show_humidity = true;
        s.humidity = rh_pct;
        s.face = app_is_comfortable(rd.t_centi_c, rh_pct) ? EINK_FACE_COMFORT
                                                          : EINK_FACE_UNCOMFORT;
    }
    s.battery = batt_low ? EINK_BATT_LOW : EINK_BATT_OFF;
    s.ble_icon = (APP_SHOW_BLE_ICON && connected);
    if (APP_SHOW_BATT_PCT && batt_pct_shown) {   /* averaged and with hysteresis, see app_batt_pct_hyst() */
        s.show_batt_pct = true;
        s.batt_pct = (uint8_t)(batt_pct_shown - 1u);
    }
    left = boot_screen ? boot_guard_cycles_left() : 0u;
    /* boot-guard hint in the small digit right of the minutes: 3 / 2 / 1 = quick power
     * cycles (this one included) still needed for a rollback to the other bank */
    s.hint = left > 9u ? 9u : left;

    eink_state_to_raw(&s, raw);
    if (rtc_state != RTC_OK) {
        /* time unset / RTC unreadable: "--:--" */
        raw[EINK_S_HOUR_TENS] = EINK_GLYPH_MINUS;
        raw[EINK_S_HOUR_UNITS] = EINK_GLYPH_MINUS;
        raw[EINK_S_MIN_TENS] = EINK_GLYPH_MINUS;
        raw[EINK_S_MIN_UNITS] = EINK_GLYPH_MINUS;
    }
    frame_time = (rtc_state == RTC_OK) ? 1u : 0u;
    frame_fahrenheit = settings.fahrenheit ? 1u : 0u;
    eink_raw_render(raw, frame);
}

static void eink_timer_cb(void);
static void eink_advance(void);

/* ---- refresh wait on BUSY (panel types WF and LN) ----------------------------------------
 * After DRF the job step returns the old fixed wait (WF 2.5 s partial, 4.1 s per full pass;
 * LN 1.5 s, 3.5 s) and the e-ink timer is set to it, as before: that stays the ceiling. If
 * BUSY (P0_7) reads low then, the controller is running the waveform, and the wake-up
 * controller is armed for BUSY going high as well. The chip stays in extended sleep and wakes
 * once, when the waveform ends (measured on WF: ~1.2 s partial, ~2.45 s / ~1.5 s full passes),
 * and the next step (POF) runs at once; the timer is cancelled. If the timer comes first
 * (BUSY stuck low, no BUSY), the wake source is disarmed and the step runs as before.
 * One wake per refresh wait either way, and one more per glitch that re-arms; no polling.
 * DIAG counts how each such wait ends (app_diag_eink_wait_end): by the BUSY wake, by the
 * timer after arming, or as a fixed wait because BUSY already read high at DRF. A glitch
 * re-arm is part of the same wait; waits BUSY never applies to are not counted.
 * The interrupt reaches kernel context through the SDK message utility: app_easy_wakeup()
 * posts a message to TASK_APP, which app_msg_utils_api_process_handler() hands to the
 * callback set by app_easy_wakeup_set(). That handler is in the app's process chain only
 * with EXCLUDE_DLG_MSG (0) (user_modules_config.h), and the callback slot is one-shot:
 * the SDK clears it before calling it. So eink_wake_start (kernel context) sets it again
 * for every arm, the glitch re-arm included. A stale message of the race empties the slot
 * too, but it is handled before the next arm: it was queued before the timer message of
 * the POF step that comes first. */
static const hal_pin_t PIN_BUSY = { BOARD_EINK_BUSY_PORT, BOARD_EINK_BUSY_PIN };

static void eink_busy_isr(void)        /* WKUPCT interrupt: BUSY went high */
{
    eink_wake_fired = 1;
    arch_ble_force_wakeup();           /* the kernel runs eink_busy_msg() once BLE is up */
    app_easy_wakeup();
}

static void eink_busy_msg(void);

static void eink_wake_start(void)
{
    app_easy_wakeup_set(eink_busy_msg); /* one-shot SDK slot: set before every arm */
    eink_wake_fired = 0;
    eink_wake_armed = hal_da14585_wake_arm(PIN_BUSY, true, eink_busy_isr) ? 1u : 0u;
}

static void eink_wake_stop(void)
{
    if (eink_wake_armed) {
        eink_wake_armed = 0;
        hal_da14585_wake_disarm();
    }
    eink_wake_fired = 0;
}

/* Kernel context (app_easy_wakeup_set), posted by eink_busy_isr(). */
static void eink_busy_msg(void)
{
    if (!eink_wake_armed || !eink_wake_fired)
        return;                        /* stale: the timer ended this wait first */
    if (!eink_busy_released()) {
        eink_wake_start();             /* a glitch, BUSY is low again: keep waiting */
        return;
    }
    eink_wake_stop();
    app_diag_eink_wait_end(APP_EINK_WAIT_BUSY);
    if (eink_timer != EASY_TIMER_INVALID_TIMER) {
        app_easy_timer_cancel(eink_timer);
        eink_timer = EASY_TIMER_INVALID_TIMER;
    }
    eink_advance();
}

static void eink_schedule(uint32_t ms)
{
    eink_timer = app_easy_timer(MS_TO_TICKS(ms ? ms : 10u), eink_timer_cb);
    if (eink_timer == EASY_TIMER_INVALID_TIMER) {
        /* no free timer: abandon this update, retry at the next request (LN, A1: that one
         * will be a full refresh, the driver sees that this job did not end). A request
         * already waiting in eink_pending goes out with it, see display_start(); so does
         * the full refresh this job itself was, however many updates in a row are lost. */
        if (DISP_JOB->full)
            eink_pending = 2u;
        eink_busy = 0;
#if APP_EINK_RELEASE_PINS
        eink_release_pins();
#endif
        return;
    }
    if (!eink_job_busy_applies(DISP_JOB))
        return;
    if (!eink_busy_released())
        eink_wake_start();
    else
        app_diag_eink_wait_end(APP_EINK_WAIT_NOT_ARMED);   /* no or stuck-high BUSY */
}

/* Start a job; true if it runs (its step 1, which sends the frame, is scheduled). */
static bool display_start(bool force_full)
{
    uint8_t frame[EINK_FRAME_BYTES];
    bool full;

    if (!eink_ok)
        return false;
#if APP_EINK_TEST
    if (face_suspended)
        return false;           /* an EINK_TEST job owns the panel until the next reset */
#endif
    if (eink_pending == 2u)     /* left behind by an update that got no timer: this one */
        force_full = true;      /* serves it too */
    eink_pending = 0;
    build_frame(frame);
    full = eink_policy_begin_update(&eink_pol) || force_full;
    eink_init(NULL);          /* pins -> outputs (driver levels), reset; LN, A1: nothing */
    eink_job_start(DISP_JOB, frame, full);   /* LN, A1: may turn a partial into a full */
    eink_busy = 1;
    eink_schedule(eink_job_step(DISP_JOB));
    return eink_busy != 0;
}

/* Request a display update. Non-blocking; coalesces requests while a job runs. Returns
 * true if this call started a job (false: coalesced, not driven, or abandoned). */
static bool display_request(bool force_full)
{
    if (eink_busy) {
        if (force_full)
            eink_pending = 2u;
        else if (eink_pending == 0u)
            eink_pending = 1u;
        return false;
    }
    return display_start(force_full);
}

static void eink_timer_cb(void)
{
    eink_timer = EASY_TIMER_INVALID_TIMER;
    if (eink_wake_armed)               /* the ceiling came first (BUSY stuck low or late) */
        app_diag_eink_wait_end(APP_EINK_WAIT_CAP);
    eink_wake_stop();                  /* ... or there was no BUSY wait */
    eink_advance();
}

/* Run the next job step and schedule the one after it, or end the job. */
static void eink_advance(void)
{
    uint32_t ms;

    if (meas_in_job && eink_job_frame_unsent(DISP_JOB)) {
        /* 100 ms after the first step: the SHTC3 result is ready; publish the readings and
         * render the frame with them (late render, see measure_begin) */
        uint8_t frame[EINK_FRAME_BYTES];
        measure_end();
        build_frame(frame);
        (void)eink_job_set_frame(DISP_JOB, frame);
        if (eink_pending == 1u)
            eink_pending = 0;              /* this frame has what that update would show */
    }
    ms = eink_job_step(DISP_JOB);
    if (ms) {
        eink_schedule(ms);
        return;
    }
    /* done; or A1 gave up on a BUSY line that stays low (3 s): DIAG counts it, the panel is
     * left as it is and the next request, at the latest the minute tick, tries a full refresh */
    if (eink_job_gave_up(DISP_JOB))
        app_diag_eink_wait_end(APP_EINK_WAIT_CAP);
    eink_busy = 0;
#if APP_EINK_RELEASE_PINS
    eink_release_pins();
#endif
    app_gatt_update_diag();            /* this job's refresh-wait counters */
#if APP_EINK_TEST
    if (face_suspended)
        app_gatt_update_eink_test();   /* the clock-face job that was running has ended */
#endif
    if (eink_pending) {
        bool full = (eink_pending == 2u);
        eink_pending = 0;
        (void)display_start(full);
    }
}

#if APP_EINK_TEST
/* ---- EINK_TEST jobs ----------------------------------------------------------------- */

static void eink_test_timer_cb(void);
static void smp_timer_cb(void);

/* One sample: P0_7, and FLG through the read path if asked for. */
static void smp_take(uint16_t t_ms, uint8_t mark)
{
    app_eink_ev_t e;

    e.t_ms = t_ms;
    e.info = (uint8_t)(mark | (smp_pass2 ? APP_EINK_EV_PASS2 : 0u) |
                       (eink_aux_level() ? APP_EINK_EV_P07 : 0u));
    e.flg = 0;
    if (tstat.flags & APP_EINK_F_SAMPLE_FLG) {
        eink_read(APP_EINK_FLG_CMD, 1u,
                  (tstat.flags & APP_EINK_F_FLG_DUMMY) ? EINK_READ_DUMMY : 0u, &e.flg);
        e.info |= APP_EINK_EV_FLG;
    }
    if (tstat.smp_taken != 0xFFFFu)
        tstat.smp_taken++;
    tstat.ev_count = app_eink_ev_add(smp_ev, tstat.ev_count, &e, smp_has_prev != 0, &smp_prev,
                                     &tstat.smp_flags);
    smp_prev = e;
    smp_has_prev = 1;
}

static void smp_stop(void)
{
    smp_on = 0;
    if (smp_timer != EASY_TIMER_INVALID_TIMER) {
        app_easy_timer_cancel(smp_timer);
        smp_timer = EASY_TIMER_INVALID_TIMER;
    }
}

static void smp_arm(void)
{
    smp_timer = app_easy_timer(MS_TO_TICKS(APP_EINK_SAMPLE_MS), smp_timer_cb);
    if (smp_timer == EASY_TIMER_INVALID_TIMER)
        tstat.smp_flags |= APP_EINK_SMP_NO_TIMER;   /* the POF sample still comes */
}

/* The step just sent DRF and the job waits refresh_ms for POF: sample now and every 50 ms
 * on a separate timer; the job's own timer is untouched. */
static void smp_start(uint8_t pass, uint32_t refresh_ms)
{
    smp_stop();
    smp_on = 1;
    smp_pass2 = pass == 2u ? 1u : 0u;
    smp_k = 0;
    smp_wait = refresh_ms;
    smp_take(0, APP_EINK_EV_FIRST);
    smp_arm();
}

static void smp_timer_cb(void)
{
    uint32_t t;

    smp_timer = EASY_TIMER_INVALID_TIMER;
    if (!smp_on)
        return;
    smp_k++;
    t = (uint32_t)smp_k * APP_EINK_SAMPLE_MS;
    if (t >= smp_wait)
        return;                  /* the POF step takes the last sample */
    smp_take((uint16_t)t, 0);
    smp_arm();
}

/* Run the next job step, with the samples around the refresh wait. */
static uint32_t eink_test_step(void)
{
    uint32_t ms;
    uint8_t pass;

    if (smp_on) {                /* this step is POF: the last sample of the pass first */
        smp_take((uint16_t)(smp_wait > 0xFFFFu ? 0xFFFFu : smp_wait), APP_EINK_EV_LAST);
        smp_stop();
    }
    ms = eink_tjob_step(&tjob);
    pass = eink_tjob_in_refresh(&tjob);
    if (pass != 0u && (tstat.flags & APP_EINK_F_SAMPLE))
        smp_start(pass, ms);
    return ms;
}

static void eink_test_end(uint8_t result)
{
    smp_stop();
    eink_busy = 0;
    eink_pending = 0;            /* the clock face stays suspended */
    /* By default the pins stay at the driver's idle levels (RST/CS/BS high, SDA/SCL low)
     * as in stock, which never releases them after boot; flag RELEASE makes them inputs
     * like our production firmware (APP_EINK_RELEASE_PINS). */
    if (tjob.dslp_sent)
        panel_dslp = 1;          /* only a reset pulse wakes the controller now */
    if (tstat.flags & APP_EINK_F_RELEASE) {
        eink_release_pins();
        pins_driven = 0;
    }
    tstat.result = result;
    if (result == APP_EINK_RES_DONE && tstat.completed != 0xFFu)
        tstat.completed++;
    app_gatt_update_eink_test();
}

static void eink_test_schedule(uint32_t ms)
{
    if (ms == 0) {
        eink_test_end(APP_EINK_RES_DONE);
        return;
    }
    eink_timer = app_easy_timer(MS_TO_TICKS(ms), eink_test_timer_cb);
    if (eink_timer == EASY_TIMER_INVALID_TIMER)
        eink_test_end(APP_EINK_RES_ABORTED);
}

static void eink_test_timer_cb(void)
{
    eink_timer = EASY_TIMER_INVALID_TIMER;
    eink_test_schedule(eink_test_step());
}

static uint8_t eink_test_reject(uint8_t w, uint8_t result)
{
    if (tstat.rejected != 0xFFu)
        tstat.rejected++;
    tstat.result = result;
    app_gatt_update_eink_test();
    return w;
}

uint8_t app_main_eink_test_write(const uint8_t *buf, uint16_t len)
{
    app_eink_req_t r;
    uint8_t rc;

    /* periph_ready is set only by app_main_periph_init(), which recovery.c starts when the
     * window closes (later after a HOLD, never in safe mode) */
    sel_page = 0;                 /* every write but a select shows the status again */
    if (!periph_ready || !eink_ok || !eink_tjob_supported())
        return eink_test_reject(APP_EINK_W_NOT_READY, APP_EINK_RES_REJ_NOT_READY);
    rc = app_eink_req_decode(buf, len, &r);
    if (rc != APP_EINK_OK)
        return eink_test_reject(rc == APP_EINK_ERR_LEN ? APP_EINK_W_LEN : APP_EINK_W_PARAM,
                                APP_EINK_RES_REJ_BAD);
    if (r.mode == APP_EINK_MODE_SELECT) {   /* not a job: no hardware, no counters */
        sel_page = r.flags;
        app_gatt_update_eink_test();
        return APP_EINK_W_OK;
    }
    rc = app_eink_req_check_panel(&r, panel_dslp != 0, pins_driven != 0);
    if (rc != APP_EINK_OK)
        return eink_test_reject(APP_EINK_W_PARAM, rc == APP_EINK_ERR_DSLP ? APP_EINK_RES_REJ_DSLP
                                                                          : APP_EINK_RES_REJ_PANEL);
    if (!face_suspended) {
        face_suspended = 1;
        eink_pending = 0;
        arch_printf("eink test: clock face suspended until reset\r\n");
    }
    if (eink_busy)
        return eink_test_reject(APP_EINK_W_BUSY, APP_EINK_RES_REJ_BUSY);

    if (r.mode == APP_EINK_MODE_READ) {     /* synchronous, < 2 ms, pins stay driven */
        memset(tstat.rdata, 0, sizeof(tstat.rdata));
        eink_read(r.pad, r.rn, r.flags, tstat.rdata);
        tstat.rcmd = r.pad;
        tstat.rflags = r.flags;
        tstat.rn = r.rn;
        if (tstat.accepted != 0xFFu)
            tstat.accepted++;
        if (tstat.completed != 0xFFu)
            tstat.completed++;
        tstat.mode = r.mode;
        tstat.flags = r.flags;
        tstat.pad = r.pad;
        tstat.result = APP_EINK_RES_DONE;
        app_gatt_update_eink_test();
        return APP_EINK_W_OK;
    }

    /* a new refresh job: fresh sample buffer */
    smp_stop();
    smp_has_prev = 0;
    tstat.ev_count = 0;
    tstat.smp_flags = 0;
    tstat.smp_taken = 0;
    eink_tjob_start(&tjob, r.mode, r.flags, r.pad, r.frame,
                    (r.flags & APP_EINK_F_PLANE2) ? r.plane2 : NULL);
    if (!app_eink_req_resets(&r)) {
        eink_pins_idle();         /* stock: pins to idle levels, no reset edge */
    } else {
        eink_init(NULL);          /* production display_start(): outputs, reset pulse */
        panel_dslp = 0;           /* the reset pulse wakes the controller */
    }
    pins_driven = 1;
    eink_busy = 1;
    tstat.result = APP_EINK_RES_RUNNING;
    if (tstat.accepted != 0xFFu)
        tstat.accepted++;
    tstat.mode = r.mode;
    tstat.flags = r.flags;
    tstat.pad = r.pad;
    app_gatt_update_eink_test();
    eink_test_schedule(eink_test_step());
    return APP_EINK_W_OK;
}

void app_main_eink_test_status(uint8_t *out)
{
    app_eink_status_t s = tstat;
    /* busy also covers a clock-face job still running when the first request came */
    s.state = !face_suspended ? APP_EINK_ST_NONE
                              : (eink_busy ? APP_EINK_ST_BUSY : APP_EINK_ST_IDLE);
    s.panel = (uint8_t)((panel_dslp ? APP_EINK_PANEL_DSLP : 0u) |
                        (pins_driven ? APP_EINK_PANEL_DRIVEN : 0u));
    app_eink_status_encode(&s, out);
}

uint16_t app_main_eink_test_value(uint8_t *out)
{
    if (sel_page == 0u) {
        app_main_eink_test_status(out);
        return APP_EINK_STATUS_LEN;
    }
    app_eink_page_encode(sel_page, smp_ev, tstat.ev_count, out);
    return APP_EINK_PAGE_LEN;
}
#endif

/* ---- minute tick ------------------------------------------------------------------- */

static void minute_timer_cb(void);

/* aligned: last_utc was read now; else its second says nothing, try again in a minute */
static void minute_schedule(bool aligned)
{
    uint32_t ms = 60000u;
    if (aligned) {
        uint8_t h, m, s;
        app_local_hms(last_utc, 0, &h, &m, &s);   /* seconds are offset-independent */
        ms = app_ms_to_next_minute(s);
    }
    minute_timer = app_easy_timer(MS_TO_TICKS(ms), minute_timer_cb);
}

/* Align the tick to last_utc, read just now. In the seconds 0 and 1 a running tick stays:
 * the one for this minute comes up to 1.05 s after the full minute, and any other comes
 * within a minute too. So calls that repeat (a client that writes the right time again and
 * again) do not put it off while the clock runs. */
static void minute_align(void)
{
    if (minute_timer != EASY_TIMER_INVALID_TIMER) {
        if (last_utc % 60u <= 1u)
            return;
        app_easy_timer_cancel(minute_timer);
    }
    minute_schedule(true);
}

/* After an RTC read outside the minute tick: if the display shows "--:--" but there is a
 * time now, or the other unit (the settings were read late, or changed), update it now
 * and not with the next tick, which is not aligned yet if the last one had no time. */
static void display_follow_rtc(void)
{
    bool time_back = rtc_state == RTC_OK && !frame_time;

    if (!eink_ok)
        return;                 /* no frame is ever built: do not set the tick every second */
    if (time_back)
        minute_align();
    if (time_back || settings.fahrenheit != (frame_fahrenheit != 0))
        (void)display_request(false);
}

static void minute_timer_cb(void)
{
    minute_timer = EASY_TIMER_INVALID_TIMER;

    minute_schedule(rtc_read()); /* re-aligned to the RTC second every minute */

    if (rtc_state == RTC_OK) {
        uint8_t h, m, s;
        app_local_hms(last_utc, settings.tz_hours, &h, &m, &s);
        eink_policy_on_minute(&eink_pol, m);   /* full refresh at :00 / :30 */
    }
    if (++meas_minutes >= MEAS_EVERY_MIN) {
        meas_minutes = 0;
        measure_begin();        /* battery ADC + SHTC3 command, before the panel powers up */
        measure_follow(display_request(false));
    } else {
        (void)display_request(false);
    }
}

/* ---- boot guard window ---------------------------------------------------------------- */

void app_main_guard_window_end(void)
{
    if (boot_screen) {
        /* end of the gesture window: normal screen, full refresh (= boot clear) */
        boot_screen = 0;
        (void)display_request(true);
    }
}

/* ---- connection tick ----------------------------------------------------------------- */

static void conn_timer_cb(void)
{
    conn_timer = EASY_TIMER_INVALID_TIMER;
    if (!connected)
        return;
    app_gatt_conn_tick();
    conn_timer = app_easy_timer(MS_TO_TICKS(APP_CONN_TICK_MS), conn_timer_cb);
}

/* ---- public -------------------------------------------------------------------------- */

void app_main_set_display_policy(uint8_t disp)
{
    disp_policy = disp;
}

bool app_main_ready(void)
{
    return periph_ready != 0;
}

void app_main_periph_init(void)
{
    eink_config_t cfg;
    bool have_time;

    if (periph_ready)
        return;
    minute_timer = EASY_TIMER_INVALID_TIMER;
    eink_timer = EASY_TIMER_INVALID_TIMER;

    /* 1. clock + settings */
    rtc_init();
    have_time = rtc_read();
    app_diag_set_rtc_vl(rtc_state == RTC_FAIL ? APP_DIAG_RTC_NO_ANSWER :
                        (rtc_state == RTC_UNSET ? 1u : 0u));
    arch_printf("rtc: %s, utc %lu, tz %d, %s\r\n",
                rtc_state == RTC_OK ? "ok" : (rtc_state == RTC_UNSET ? "UNSET" : "FAIL"),
                (unsigned long)last_utc, settings.tz_hours, settings.fahrenheit ? "F" : "C");

    /* 2. sensors */
    app_batt_avg_reset(&batt_avg);
    batt_pct_shown = 0;
    if (shtc3_init() != SHTC3_OK)
        arch_printf("shtc3: not found\r\n");
    meas_minutes = 0;
    meas_pending = 0;
    meas_in_job = 0;
    meas_timer = EASY_TIMER_INVALID_TIMER;
    periph_ready = 1;           /* before measure_end(): it pushes readings to GATT */
    measure_begin();            /* ended by the first display job's step 1, or a timer */

    /* 3. display, only for the panel types our driver has (type read from the hardware
     *    record at 0x38400 before any display pin is driven). The first frame comes
     *    immediately. With the boot-guard gesture armed it is a fast partial update showing
     *    the hint (LN, A1: a full refresh, see eink_job), and the full refresh (which also
     *    clears the panel) follows at the end of the window; otherwise it is a full refresh
     *    right away. */
    eink_policy_init(&eink_pol);
    eink_busy = 0;
    eink_pending = 0;
    eink_wake_armed = 0;
    eink_wake_fired = 0;
    if (disp_policy == APP_DISP_DRIVEN) {
        eink_default_config(&cfg, (eink_panel_t)app_diag_panel_type());
        eink_ok = (eink_init(&cfg) == 0) ? 1u : 0u;
        boot_screen = boot_guard_cycles_left() ? 1u : 0u;
        measure_follow(display_request(!boot_screen));
    } else {
        eink_ok = 0;
        boot_screen = 0;
        arch_printf("display: not driven (state %d)\r\n", disp_policy);
        measure_follow(false);
    }
    app_diag_set_display(disp_policy);
    app_diag_progress(APP_PROG_PERIPH);

    /* 4. minute tick aligned to the RTC */
    minute_schedule(have_time);
}

void app_main_connected(void)
{
    connected = 1;
    /* the database still holds the time of the last connection, and a client can read it
     * before the first tick */
    if (periph_ready)
        app_gatt_update_time();
    if (conn_timer == EASY_TIMER_INVALID_TIMER)
        conn_timer = app_easy_timer(MS_TO_TICKS(APP_CONN_TICK_MS), conn_timer_cb);
}

void app_main_disconnected(void)
{
    connected = 0;
    if (conn_timer != EASY_TIMER_INVALID_TIMER) {
        app_easy_timer_cancel(conn_timer);
        conn_timer = EASY_TIMER_INVALID_TIMER;
    }
}

void app_main_snapshot(app_snapshot_t *s)
{
    if (!periph_ready) {
        /* before app_main_periph_init: no I2C traffic, nothing valid yet */
        memset(s, 0, sizeof(*s));
        s->tz_hours = settings.tz_hours;
        s->fahrenheit = settings.fahrenheit;
        return;
    }
    (void)rtc_read();
    display_follow_rtc();
    s->rtc_ok = (rtc_state != RTC_FAIL);
    s->time_valid = (rtc_state == RTC_OK);
    s->utc = last_utc;
    s->tz_hours = settings.tz_hours;
    s->fahrenheit = settings.fahrenheit;
    s->th_valid = rd.th_valid;
    s->t_centi_c = rd.t_centi_c;
    s->rh_pct = rh_pct;
    s->batt_pct = rd.batt_pct;
}

/* The client is answered with the result, so success is what the RTC holds afterwards
 * (time: read back; settings: see settings_store()), not what was sent to it. */
int app_main_set_time(uint32_t utc, bool tz_present, int8_t tz_hours)
{
    app_settings_t want;
    bm8563_time_t t;
    bool have_time, ok;

    if (bm8563_from_epoch(utc, &t) != BM8563_OK)
        return -1;
    if (!rtc_ready())
        return -2;
    (void)bm8563_set(&t);                  /* also clears VL; the read-back is the check */
    /* + 1: the second can roll over in between */
    have_time = rtc_read();
    ok = have_time && rtc_state == RTC_OK && last_utc - utc <= 1u;
    if (ok) {
        want = settings;
        if (tz_present)
            want.tz_hours = tz_hours;
        ok = settings_change(&want);       /* also repairs a record that a failed write left */
    }
    arch_printf("time set: utc %lu tz %d: %s\r\n", (unsigned long)utc, settings.tz_hours,
                ok ? "ok" : "FAILED");

    /* Show the time now, after a failure too: the time in the RTC may have changed. But a
     * refused write leaves a running tick alone: a client that tries again and again must
     * not put it off, and it aligns itself when it comes. */
    if (ok)
        minute_align();
    else if (minute_timer == EASY_TIMER_INVALID_TIMER)
        minute_schedule(have_time);
    (void)display_request(false);
    return ok ? 0 : -2;
}

int app_main_set_units(bool fahrenheit)
{
    app_settings_t want;

    if (!rtc_ready())
        return -2;
    want = settings;
    want.fahrenheit = fahrenheit;
    if (!settings_change(&want)) {
        arch_printf("rtc: settings store failed\r\n");
        return -2;
    }
    (void)rtc_read();                      /* after rtc_init() no time is known yet */
    display_follow_rtc();
    return 0;
}
