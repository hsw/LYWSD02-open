/* Recovery window, HOLD and crash-loop safe mode: pure logic, no SDK, no hardware.
 * Compiled into the firmware (glue: recovery.c) and into the host tests (fw/app/test).
 *
 * Why: the boot guard rolls back only boots that never reach the survived mark. A FULL
 * image that crashes AFTER that mark (first measurement, a display refresh at minute
 * 5, ...) is confirmed on every boot and would loop forever. Three layers close that:
 *
 * 1. Recovery window. For RECOVERY_WINDOW_MS after any reset only BLE, the vendor
 *    service and SUOTA run; no peripheral (e-ink, I2C, RTC, SHTC3, ADC) is touched. The
 *    advert carries a recovery Service Data AD (rc_adv_ad) and uses a fast interval.
 * 2. HOLD. A CONTROL "HOLD" write inside the window keeps the device in that state while
 *    the holding client stays connected, and for RECOVERY_DEBOUNCE_MS after it
 *    disconnects (a reconnect + HOLD within that time holds again). A connection without
 *    HOLD changes nothing: the window ends on time and the peripherals start even while
 *    a client is connected.
 * 3. Crash counter -> safe mode. Consecutive watchdog/fault resets are counted in
 *    uninitialised retained RAM (rc_crash_rec_t, magic + check value; no flash). With
 *    RC_CRASH_SAFE or more at boot the device stays in recovery mode (no peripherals)
 *    until a RESUME write (or a power-on reset, or a SUOTA upload, both of which clear
 *    the counter). The counter is also cleared when the peripherals have run for
 *    RECOVERY_CLEAN_MS. A deliberate software reset (REBOOT, ROLLBACK, SUOTA reboot)
 *    neither counts nor clears.
 *
 * The survived mark of the boot guard (FULL) waits for RC_ACT_SURVIVE_DUE: the
 * peripherals started and ran RECOVERY_SURVIVE_MS; never in window/held/safe mode. */
#ifndef RECOVERY_LOGIC_H
#define RECOVERY_LOGIC_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

/* ---- timing ---------------------------------------------------------------------------- */

#define RECOVERY_WINDOW_MS      10000u   /* recovery window after any reset */
#define RECOVERY_DEBOUNCE_MS    10000u   /* after the HOLD client disconnects */
/* survived mark: this long after the peripherals started (= BOOT_GUARD_SURVIVE_MS) */
#define RECOVERY_SURVIVE_MS     15000u
/* crash counter cleared after the peripherals ran this long without a reset. Longer than
 * the longest periodic code path (full e-ink refresh at :00 and :30, i.e. 30 min), so a
 * crash in any periodic path, including one at minute 5, is caught. */
#define RECOVERY_CLEAN_STEP_MS  (7u * 60u * 1000u)
#define RECOVERY_CLEAN_STEPS    5u
#define RECOVERY_CLEAN_MS       (RECOVERY_CLEAN_STEPS * RECOVERY_CLEAN_STEP_MS)   /* 35 min */
#define RECOVERY_ADV_FAST_MS    100u     /* advertising interval in window/held mode */

/* Longest delay for one timer, which is why the clean run is timed in steps. Before it lets
 * the chip sleep, the ROM kernel compares only 16 bits of the time (10 ms ticks) of the first
 * timer in its queue. One that is more than 655 s away can look due, and the chip then stays
 * awake (LPCBARESDK-787, in every SDK version). In MINIMAL no other timer comes first. */
#define RECOVERY_TIMER_MAX_MS   (7u * 60u * 1000u)

#if RECOVERY_WINDOW_MS > RECOVERY_TIMER_MAX_MS || RECOVERY_DEBOUNCE_MS > RECOVERY_TIMER_MAX_MS || \
    RECOVERY_SURVIVE_MS > RECOVERY_TIMER_MAX_MS || RECOVERY_CLEAN_STEP_MS > RECOVERY_TIMER_MAX_MS
#error "a recovery timer is longer than RECOVERY_TIMER_MAX_MS: split it into steps"
#endif
#if RECOVERY_CLEAN_STEP_MS <= RECOVERY_SURVIVE_MS
#error "the first clean step is RECOVERY_SURVIVE_MS shorter: RECOVERY_CLEAN_STEP_MS is too small"
#endif
#if RECOVERY_CLEAN_STEPS < 1 || RECOVERY_CLEAN_STEPS > 255
#error "RECOVERY_CLEAN_STEPS must fit rc_state_t.clean_left"
#endif

/* safe mode at boot when this many consecutive watchdog/fault resets were counted */
#define RC_CRASH_SAFE           3u

/* ATT application error for HOLD outside the window (ATT_ERR_APP_ERROR is 0x80) */
#define RC_ATT_ERR_WINDOW_CLOSED 0x81u

/* ---- mode (DIAG byte 24, advert recovery byte 0) ------------------------------------- */

enum {
    RC_MODE_NORMAL   = 0,   /* peripherals started (or MINIMAL: none to start) */
    RC_MODE_WINDOW   = 1,   /* recovery window open, HOLD accepted */
    RC_MODE_HELD     = 2,   /* HOLD active, the holding client is connected */
    RC_MODE_DEBOUNCE = 3,   /* HOLD client gone, RECOVERY_DEBOUNCE_MS running, HOLD accepted */
    RC_MODE_SAFE     = 4,   /* crash loop detected: recovery mode until RESUME */
};

/* in RC_MODE_NORMAL: what the recovery timer waits for */
enum {
    RC_RUN_STARTING = 0,    /* peripheral start requested, not done yet */
    RC_RUN_SURVIVE  = 1,    /* RECOVERY_SURVIVE_MS after the peripheral start */
    RC_RUN_CLEAN    = 2,    /* until RECOVERY_CLEAN_MS after the peripheral start */
    RC_RUN_DONE     = 3,
};

/* rc_state_t.flags (DIAG byte 26 bits 2..5) */
#define RC_F_HOLD_SEEN     0x04u   /* a HOLD was accepted in this boot */
#define RC_F_RESUMED       0x08u   /* a RESUME was received in this boot */
#define RC_F_CLEAN         0x10u   /* crash counter cleared after the clean run */
#define RC_F_SURVIVE_DUE   0x20u   /* peripherals ran RECOVERY_SURVIVE_MS */

typedef struct {
    uint8_t mode;          /* RC_MODE_* */
    uint8_t run;           /* RC_RUN_* (mode NORMAL) */
    uint8_t connected;
    uint8_t has_periph;    /* FULL build */
    uint8_t flags;         /* RC_F_* */
    uint8_t clean_left;    /* RC_RUN_CLEAN: steps left, the running one included */
} rc_state_t;

/* actions for the glue, OR-ed */
#define RC_ACT_TIMER        0x01u   /* (re)start the recovery timer with out->ms */
#define RC_ACT_CANCEL       0x02u   /* cancel the recovery timer */
#define RC_ACT_PERIPH       0x04u   /* start the peripherals (deferred), then rc_periph_started() */
#define RC_ACT_SURVIVE_DUE  0x08u   /* the boot guard may mark survived now */
#define RC_ACT_CRASH_CLEAR  0x10u   /* clear the crash counter */
#define RC_ACT_ADV          0x20u   /* advert content / interval changed */

typedef struct {
    uint8_t  act;          /* RC_ACT_* */
    uint32_t ms;           /* delay for RC_ACT_TIMER */
} rc_out_t;

/* Boot (user_app_init). safe = crash counter >= RC_CRASH_SAFE (ignored without
 * peripherals: the MINIMAL image has nothing to keep off). */
void rc_boot(rc_state_t *s, bool has_periph, bool safe, rc_out_t *o);
/* The recovery timer fired. */
void rc_timer(rc_state_t *s, rc_out_t *o);
/* The peripherals were started (after RC_ACT_PERIPH). */
void rc_periph_started(rc_state_t *s, rc_out_t *o);
void rc_connect(rc_state_t *s, rc_out_t *o);
void rc_disconnect(rc_state_t *s, rc_out_t *o);
/* HOLD is accepted in window, held, debounce and safe mode. */
bool rc_hold_allowed(const rc_state_t *s);
/* CONTROL "HOLD": 0 = accepted, RC_ATT_ERR_WINDOW_CLOSED otherwise (nothing changes). */
uint8_t rc_hold(rc_state_t *s, rc_out_t *o);
/* CONTROL "RESUME": always accepted. Clears the crash counter; in window, held,
 * debounce or safe mode it ends recovery mode and starts the peripherals now. */
void rc_resume(rc_state_t *s, rc_out_t *o);

/* Fast advertising interval in this mode (window, held, debounce). */
bool rc_adv_fast(const rc_state_t *s);
/* The advert carries the recovery AD in this mode (every mode except NORMAL). */
bool rc_adv_flag(const rc_state_t *s);

/* Recovery advert AD structure (put in the advertising data next to the SUOTA service
 * list; the BTHome Service Data 0xFCD2 replaces both once the peripherals run):
 *   [0] 0x13 AD length, [1] 0x21 Service Data - 128-bit UUID,
 *   [2..17] 6e440001-572f-4b2f-aa76-156672495999 (our vendor service, little endian),
 *   [18] mode (RC_MODE_*), [19] crash counter.
 * Returns RC_ADV_AD_LEN, or 0 if cap is too small. */
#define RC_ADV_AD_LEN        20u
#define RC_ADV_AD_TYPE       0x21u
size_t rc_adv_ad(uint8_t mode, uint8_t crash_count, uint8_t *out, size_t cap);

/* ---- crash counter (uninitialised retained RAM) ------------------------------------- */

typedef struct {
    uint32_t magic;        /* RC_CRASH_MAGIC */
    uint32_t data;         /* byte 0: consecutive watchdog/fault resets (saturating) */
    uint32_t check;        /* rc_crash_check(magic, data, salt) */
} rc_crash_rec_t;

#define RC_CRASH_MAGIC     0x43525348u   /* "CRSH" */

/* rc_crash_boot() result flags (DIAG byte 26 bits 0..1) */
#define RC_CB_VALID        0x01u   /* the record was valid at boot (else: POR or garbage) */
#define RC_CB_SAFE         0x02u   /* safe mode at this boot */

uint32_t rc_crash_check(uint32_t magic, uint32_t data, uint32_t salt);
bool     rc_crash_valid(const rc_crash_rec_t *r, uint32_t salt);
void     rc_crash_set(rc_crash_rec_t *r, uint8_t count, uint32_t salt);

/* At boot, before anything else overwrites the record. reset_cause = APP_RESET_*
 * (app_logic.h: 0 unknown, 1 power-on, 2 watchdog/fault, 3 deliberate software reset).
 * Rule: power-on or an invalid record -> 0; watchdog/fault -> +1 (saturating at 255);
 * software or unknown -> unchanged. salt binds the record to this image (the glue
 * passes the address of the end of .text). Rewrites the record; returns the new count
 * and the RC_CB_* flags in *flags (may be NULL). */
uint8_t  rc_crash_boot(rc_crash_rec_t *r, uint8_t reset_cause, uint32_t salt, uint8_t *flags);

/* ---- boot-guard survived gating (guard timer, phase "survive") ---------------------- */

enum {
    RC_G_SURVIVE = 0,      /* mark survived now */
    RC_G_RESET   = 1,      /* BLE never came up within the deadline: reset (counts as failed) */
    RC_G_RETRY   = 2,      /* re-check after retry_ms (BLE not up yet) */
    RC_G_WAIT    = 3,      /* BLE up, waiting for RC_ACT_SURVIVE_DUE (no timer) */
};
/* ble_up: database + advertising; survive_ok: MINIMAL true, FULL RC_F_SURVIVE_DUE;
 * wait_ms: uptime counted by the guard timer; counting: the guard counts this boot. */
uint8_t rc_guard_step(bool ble_up, bool survive_ok, uint32_t wait_ms, uint32_t deadline_ms,
                      bool counting);

#endif
