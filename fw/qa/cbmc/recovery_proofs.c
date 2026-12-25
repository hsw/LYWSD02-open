/* CBMC proof harness for the recovery state machine fw/app/recovery_logic.c: any order of
 * up to RC_EVENTS events after a boot, FULL or MINIMAL, normal or safe mode.
 *
 *   make -C fw/qa cbmc      (QA image)
 *
 * The harness stands for recovery.c: it keeps the one timer and the deferred start of the
 * peripherals, and delivers an event only when it can happen (HOLD and RESUME need a
 * connection).
 *
 *   R1  the recovery window and the debounce time always have a running timer, so they end.
 *   R2  HELD lasts only as long as the connection.
 *   R3  RESUME always leads to normal mode.
 *   R4  the peripherals start exactly once, and never in recovery mode.
 *   R5  "survived" is reported at most once, in normal mode, after the peripherals ran.
 *   R6  in normal mode the timer that clears the crash counter keeps running until it did. */
#include <stdint.h>
#include <stdbool.h>
#include "recovery_logic.h"

#define RC_EVENTS 16

uint8_t nondet_u8(void);
bool nondet_bool(void);

void proof_recovery(void)
{
    enum { EV_TIMER, EV_STARTED, EV_CONNECT, EV_DISCONNECT, EV_HOLD, EV_RESUME };
    bool has_periph = nondet_bool();
    bool timer = false, start = false, connected = false, ran = false;
    unsigned starts = 0, survived = 0, i;
    rc_state_t s;
    rc_out_t o;

    rc_boot(&s, has_periph, nondet_bool(), &o);
    for (i = 0; i <= RC_EVENTS; i++) {
        if (i > 0) {                       /* round 0 checks the state after rc_boot() */
            uint8_t ev = nondet_u8();
            __CPROVER_assume(ev <= EV_RESUME);
            __CPROVER_assume(ev != EV_TIMER || timer);
            __CPROVER_assume(ev != EV_STARTED || start);
            __CPROVER_assume(ev != EV_CONNECT || !connected);
            __CPROVER_assume(ev < EV_DISCONNECT || connected);
            switch (ev) {
            case EV_TIMER:      timer = false; rc_timer(&s, &o); break;
            case EV_STARTED:    start = false; ran = true; rc_periph_started(&s, &o); break;
            case EV_CONNECT:    connected = true; rc_connect(&s, &o); break;
            case EV_DISCONNECT: connected = false; rc_disconnect(&s, &o); break;
            case EV_HOLD:       rc_hold(&s, &o); break;
            default:
                rc_resume(&s, &o);
                __CPROVER_assert(s.mode == RC_MODE_NORMAL, "R3 RESUME leaves recovery mode");
                break;
            }
        }
        if (o.act & RC_ACT_CANCEL)
            timer = false;
        if (o.act & RC_ACT_TIMER) {
            timer = true;
            __CPROVER_assert(o.ms > 0u, "R1 a timer has a delay");
        }
        if (o.act & RC_ACT_PERIPH) {
            start = true;
            starts++;
        }
        if (o.act & RC_ACT_SURVIVE_DUE) {
            survived++;
            __CPROVER_assert(ran && s.mode == RC_MODE_NORMAL, "R5 after the peripherals ran");
        }
        __CPROVER_assert(s.mode <= RC_MODE_SAFE && s.run <= RC_RUN_DONE, "known state");
        if (s.mode == RC_MODE_WINDOW || s.mode == RC_MODE_DEBOUNCE)
            __CPROVER_assert(timer, "R1 the window ends");
        if (s.mode == RC_MODE_HELD)
            __CPROVER_assert(connected, "R2 held only while connected");
        __CPROVER_assert(starts == (has_periph && s.mode == RC_MODE_NORMAL ? 1u : 0u),
                         "R4 one start, in normal mode only");
        __CPROVER_assert(survived <= 1u, "R5 at most once");
        if (s.mode == RC_MODE_NORMAL)
            __CPROVER_assert(timer || s.run == RC_RUN_DONE || (s.run == RC_RUN_STARTING && start),
                             "R6 the crash counter gets cleared");
    }
}
