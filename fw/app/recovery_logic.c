/* Recovery window / HOLD / crash-loop safe mode: pure logic, see recovery_logic.h. */
#include "recovery_logic.h"
#include "app_logic.h"   /* APP_RESET_* */

/* ---- state machine ------------------------------------------------------------------ */

static void out_clear(rc_out_t *o)
{
    o->act = 0;
    o->ms = 0;
}

static void out_timer(rc_out_t *o, uint32_t ms)
{
    o->act |= RC_ACT_TIMER;
    o->ms = ms;
}

/* The clean run, in steps of RECOVERY_CLEAN_STEP_MS. ran_ms: how long the peripherals (or
 * MINIMAL) have run already; the first step is that much shorter. */
static void clean_start(rc_state_t *s, uint32_t ran_ms, rc_out_t *o)
{
    s->run = RC_RUN_CLEAN;
    s->clean_left = RECOVERY_CLEAN_STEPS;
    out_timer(o, RECOVERY_CLEAN_STEP_MS - ran_ms);
}

/* leave recovery mode: peripherals start (deferred by the glue) */
static void go_normal(rc_state_t *s, rc_out_t *o)
{
    s->mode = RC_MODE_NORMAL;
    s->run = RC_RUN_STARTING;
    o->act |= RC_ACT_CANCEL | RC_ACT_PERIPH | RC_ACT_ADV;
}

void rc_boot(rc_state_t *s, bool has_periph, bool safe, rc_out_t *o)
{
    out_clear(o);
    s->connected = 0;
    s->flags = 0;
    s->clean_left = 0;
    s->has_periph = has_periph ? 1u : 0u;
    if (!has_periph) {
        /* MINIMAL: nothing to keep off; only the crash-counter clean timer runs */
        s->mode = RC_MODE_NORMAL;
        clean_start(s, 0, o);
        return;
    }
    s->run = RC_RUN_STARTING;
    if (safe) {
        s->mode = RC_MODE_SAFE;     /* no timer: stays until RESUME */
        o->act |= RC_ACT_ADV;
        return;
    }
    s->mode = RC_MODE_WINDOW;
    out_timer(o, RECOVERY_WINDOW_MS);
    o->act |= RC_ACT_ADV;
}

void rc_timer(rc_state_t *s, rc_out_t *o)
{
    out_clear(o);
    switch (s->mode) {
    case RC_MODE_WINDOW:
    case RC_MODE_DEBOUNCE:
        go_normal(s, o);
        break;
    case RC_MODE_NORMAL:
        if (s->run == RC_RUN_SURVIVE) {
            s->flags |= RC_F_SURVIVE_DUE;
            o->act |= RC_ACT_SURVIVE_DUE;
            clean_start(s, RECOVERY_SURVIVE_MS, o);
        } else if (s->run == RC_RUN_CLEAN) {
            s->clean_left--;
            if (s->clean_left != 0u) {
                out_timer(o, RECOVERY_CLEAN_STEP_MS);
            } else {
                s->run = RC_RUN_DONE;
                s->flags |= RC_F_CLEAN;
                o->act |= RC_ACT_CRASH_CLEAR;
            }
        }
        break;
    default:                        /* held / safe: a stale timer, ignore */
        break;
    }
}

void rc_periph_started(rc_state_t *s, rc_out_t *o)
{
    out_clear(o);
    if (s->mode == RC_MODE_NORMAL && s->run == RC_RUN_STARTING) {
        s->run = RC_RUN_SURVIVE;
        out_timer(o, RECOVERY_SURVIVE_MS);
    }
}

void rc_connect(rc_state_t *s, rc_out_t *o)
{
    out_clear(o);
    s->connected = 1;   /* a plain connection never delays anything */
}

void rc_disconnect(rc_state_t *s, rc_out_t *o)
{
    out_clear(o);
    s->connected = 0;
    if (s->mode == RC_MODE_HELD) {
        s->mode = RC_MODE_DEBOUNCE;
        out_timer(o, RECOVERY_DEBOUNCE_MS);
        o->act |= RC_ACT_ADV;
    }
}

bool rc_hold_allowed(const rc_state_t *s)
{
    return s->has_periph && s->mode != RC_MODE_NORMAL;
}

uint8_t rc_hold(rc_state_t *s, rc_out_t *o)
{
    out_clear(o);
    if (!rc_hold_allowed(s))
        return RC_ATT_ERR_WINDOW_CLOSED;
    s->flags |= RC_F_HOLD_SEEN;
    if (s->mode == RC_MODE_WINDOW || s->mode == RC_MODE_DEBOUNCE) {
        s->mode = RC_MODE_HELD;
        o->act |= RC_ACT_CANCEL | RC_ACT_ADV;
    }
    /* HELD: already held; SAFE: stays safe (held anyway, without a timer) */
    return 0;
}

void rc_resume(rc_state_t *s, rc_out_t *o)
{
    out_clear(o);
    s->flags |= RC_F_RESUMED;
    o->act |= RC_ACT_CRASH_CLEAR;
    if (s->has_periph && s->mode != RC_MODE_NORMAL)
        go_normal(s, o);
}

bool rc_adv_fast(const rc_state_t *s)
{
    return s->mode == RC_MODE_WINDOW || s->mode == RC_MODE_HELD || s->mode == RC_MODE_DEBOUNCE;
}

bool rc_adv_flag(const rc_state_t *s)
{
    return s->mode != RC_MODE_NORMAL;
}

size_t rc_adv_ad(uint8_t mode, uint8_t crash_count, uint8_t *out, size_t cap)
{
    /* 6e440001-572f-4b2f-aa76-156672495999, little endian (user_custs1_def.h) */
    static const uint8_t uuid[16] = { 0x99, 0x59, 0x49, 0x72, 0x66, 0x15, 0x76, 0xaa,
                                      0x2f, 0x4b, 0x2f, 0x57, 0x01, 0x00, 0x44, 0x6e };
    size_t i;

    if (out == NULL || cap < RC_ADV_AD_LEN)
        return 0;
    out[0] = (uint8_t)(RC_ADV_AD_LEN - 1u);
    out[1] = RC_ADV_AD_TYPE;
    for (i = 0; i < sizeof(uuid); i++)
        out[2 + i] = uuid[i];
    out[18] = mode;
    out[19] = crash_count;
    return RC_ADV_AD_LEN;
}

/* ---- crash counter ------------------------------------------------------------------ */

uint32_t rc_crash_check(uint32_t magic, uint32_t data, uint32_t salt)
{
    uint32_t x = (data ^ salt) * 0x9E3779B1u;
    x ^= x >> 15;
    return ~(x ^ magic);
}

bool rc_crash_valid(const rc_crash_rec_t *r, uint32_t salt)
{
    return r->magic == RC_CRASH_MAGIC && (r->data & 0xFFFFFF00u) == 0u &&
           r->check == rc_crash_check(r->magic, r->data, salt);
}

void rc_crash_set(rc_crash_rec_t *r, uint8_t count, uint32_t salt)
{
    r->magic = RC_CRASH_MAGIC;
    r->data = count;
    r->check = rc_crash_check(r->magic, r->data, salt);
}

uint8_t rc_crash_boot(rc_crash_rec_t *r, uint8_t reset_cause, uint32_t salt, uint8_t *flags)
{
    uint8_t f = 0, count = 0;

    if (reset_cause != APP_RESET_POR && rc_crash_valid(r, salt)) {
        f |= RC_CB_VALID;
        count = (uint8_t)r->data;
        if (reset_cause == APP_RESET_WDOG && count < 0xFFu)
            count++;
    }
    rc_crash_set(r, count, salt);
    if (count >= RC_CRASH_SAFE)
        f |= RC_CB_SAFE;
    if (flags != NULL)
        *flags = f;
    return count;
}

/* ---- boot-guard survived gating ------------------------------------------------------ */

uint8_t rc_guard_step(bool ble_up, bool survive_ok, uint32_t wait_ms, uint32_t deadline_ms,
                      bool counting)
{
    if (ble_up)
        return survive_ok ? RC_G_SURVIVE : RC_G_WAIT;
    if (wait_ms >= deadline_ms && counting)
        return RC_G_RESET;
    return RC_G_RETRY;
}
