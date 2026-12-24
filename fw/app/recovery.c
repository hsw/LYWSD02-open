/* Recovery window / HOLD / safe mode, DA14585 glue. Pure logic: recovery_logic.c. */
#include <stdint.h>

#include "rwip_config.h"
#include "app_easy_timer.h"
#include "arch_console.h"

#include "lywsd02_app.h"
#include "recovery.h"
#include "recovery_logic.h"
#include "boot_guard.h"

#define MS_TO_TICKS(ms)  (((ms) + 9u) / 10u)   /* app_easy_timer: 10 ms units */

#if RECOVERY_SURVIVE_MS != BOOT_GUARD_SURVIVE_MS
#error "RECOVERY_SURVIVE_MS must equal BOOT_GUARD_SURVIVE_MS"
#endif
#if MS_TO_TICKS(RECOVERY_CLEAN_MS) >= 4194300u
#error "RECOVERY_CLEAN_MS exceeds the kernel timer range (KE_TIMER_DELAY_MAX)"
#endif

/* Crash record. Uninitialised retained RAM: not in the startup zero/copy tables
 * (fw/sdk-edits/03, checked by tools/check_ram_layout.py), placed below the stack and
 * below 0x07FD4000, outside the RAM the SDK 6.0.12 secondary bootloader uses
 * (bootloader_585.sct: ER_2 0x07FD4000-0x07FD7FFF) and above our image, which the
 * bootloader copies to 0x07FC0000. Random after power-on: magic + check value. */
static rc_crash_rec_t crash_rec  __attribute__((section("retention_mem_area_uninit")));

static rc_state_t rc             __SECTION_ZERO("retention_mem_area0");
static timer_hnd  rc_timer_hnd   __SECTION_ZERO("retention_mem_area0");
static uint32_t   rc_timer_ticks __SECTION_ZERO("retention_mem_area0"); /* delay of rc_timer_hnd */
#if !APP_MINIMAL
static timer_hnd  periph_timer   __SECTION_ZERO("retention_mem_area0");
#endif
static uint8_t    crash_count    __SECTION_ZERO("retention_mem_area0");
static uint8_t    crash_boot     __SECTION_ZERO("retention_mem_area0");
static uint8_t    crash_flags    __SECTION_ZERO("retention_mem_area0"); /* RC_CB_* */

/* binds the record to this image: a record left by another build is invalid */
extern const uint8_t __etext[];

static uint32_t crash_salt(void)
{
    return (uint32_t)__etext;
}

static void rc_timer_cb(void);
static void apply(const rc_out_t *o);

static void timer_cancel(void)
{
    if (rc_timer_hnd != EASY_TIMER_INVALID_TIMER) {
        app_easy_timer_cancel(rc_timer_hnd);
        rc_timer_hnd = EASY_TIMER_INVALID_TIMER;
    }
}

#if !APP_MINIMAL
static void periph_timer_cb(void)
{
    rc_out_t o;

    periph_timer = EASY_TIMER_INVALID_TIMER;
    app_main_periph_init();
    rc_periph_started(&rc, &o);
    apply(&o);
}
#endif

static void apply(const rc_out_t *o)
{
    if (o->act & (RC_ACT_CANCEL | RC_ACT_TIMER))
        timer_cancel();
    if (o->act & RC_ACT_TIMER) {
        rc_timer_ticks = MS_TO_TICKS(o->ms);
        rc_timer_hnd = app_easy_timer(rc_timer_ticks, rc_timer_cb);
    }
    if (o->act & RC_ACT_CRASH_CLEAR)
        recovery_crash_clear();
    if (o->act & RC_ACT_ADV)
        app_adv_refresh();
    if (o->act & RC_ACT_SURVIVE_DUE)
        app_guard_survive_due();
#if !APP_MINIMAL
    /* deferred: never from inside a GATT write or a connection event */
    if ((o->act & RC_ACT_PERIPH) && periph_timer == EASY_TIMER_INVALID_TIMER)
        periph_timer = app_easy_timer(1, periph_timer_cb);
#endif
    if (o->act)
        app_gatt_update_boot_status();   /* DIAG bytes 24..27 */
}

static void rc_timer_cb(void)
{
    rc_out_t o;

    rc_timer_hnd = EASY_TIMER_INVALID_TIMER;
    rc_timer(&rc, &o);
    apply(&o);
}

/* ---- public ------------------------------------------------------------------------ */

void recovery_crash_boot(uint8_t reset_cause)
{
    uint8_t f = 0;

    crash_count = rc_crash_boot(&crash_rec, reset_cause, crash_salt(), &f);
#if APP_MINIMAL
    f &= (uint8_t)~RC_CB_SAFE;     /* nothing to keep off in the recovery image */
#endif
    crash_flags = f;
    crash_boot = crash_count;
}

void recovery_start(void)
{
    rc_out_t o;

    rc_timer_hnd = EASY_TIMER_INVALID_TIMER;
#if !APP_MINIMAL
    periph_timer = EASY_TIMER_INVALID_TIMER;
#endif
    rc_boot(&rc, !APP_MINIMAL, (crash_flags & RC_CB_SAFE) != 0, &o);
    if (rc.mode == RC_MODE_SAFE) {
        arch_printf("recovery: SAFE MODE, %d watchdog/fault resets in a row; "
                    "peripherals off until RESUME\r\n", crash_count);
    } else {
        arch_printf("recovery: mode %d, crash counter %d\r\n", rc.mode, crash_count);
    }
    apply(&o);
}

/* Same mechanism as user_app.c timer_rearm(): the handle and its callback survive the
 * kernel flush, only the kernel timer is set again. */
static timer_hnd rearm(timer_hnd h, uint32_t ticks, timer_callback cb)
{
    timer_hnd n;

    if (h == EASY_TIMER_INVALID_TIMER)
        return h;
    n = app_easy_timer_modify(h, ticks);
    if (n == EASY_TIMER_INVALID_TIMER)
        n = app_easy_timer(ticks, cb);
    return n;
}

void recovery_after_stack_reset(void)
{
    /* the full delay again: the stack reset follows user_app_init() within milliseconds */
    rc_timer_hnd = rearm(rc_timer_hnd, rc_timer_ticks, rc_timer_cb);
#if !APP_MINIMAL
    periph_timer = rearm(periph_timer, 1, periph_timer_cb);
#endif
}

void recovery_on_connect(void)
{
    rc_out_t o;
    rc_connect(&rc, &o);
    apply(&o);
}

void recovery_on_disconnect(void)
{
    rc_out_t o;
    rc_disconnect(&rc, &o);
    apply(&o);
}

uint8_t recovery_hold(void)
{
    rc_out_t o;
    uint8_t err = rc_hold(&rc, &o);

    arch_printf("recovery: HOLD %s (mode %d)\r\n", err ? "refused" : "accepted", rc.mode);
    apply(&o);
    return err;
}

uint8_t recovery_resume(void)
{
    rc_out_t o;

    rc_resume(&rc, &o);
    arch_printf("recovery: RESUME (mode %d)\r\n", rc.mode);
    apply(&o);
    return 0;
}

void recovery_crash_clear(void)
{
    crash_count = 0;
    rc_crash_set(&crash_rec, 0, crash_salt());
}

bool recovery_survive_ok(void)
{
    return !rc.has_periph || (rc.flags & RC_F_SURVIVE_DUE) != 0;
}

uint8_t recovery_mode(void)
{
    return rc.mode;
}

bool recovery_adv_fast(void)
{
    return rc_adv_fast(&rc);
}

bool recovery_adv_flag(void)
{
    return rc_adv_flag(&rc);
}

uint8_t recovery_crash_count(void)
{
    return crash_count;
}

uint8_t recovery_crash_at_boot(void)
{
    return crash_boot;
}

uint8_t recovery_flags(void)
{
    return (uint8_t)(crash_flags | rc.flags);
}

uint8_t recovery_adv_ad(uint8_t *out, uint8_t cap)
{
    if (!rc_adv_flag(&rc))
        return 0;
    return (uint8_t)rc_adv_ad(rc.mode, crash_count, out, cap);
}
