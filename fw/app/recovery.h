/* Recovery window, HOLD and crash-loop safe mode: DA14585 glue (kernel timer, advert,
 * crash record in uninitialised retained RAM). Behaviour and timings:
 * recovery_logic.h, docs/behaviour.md "Recovery window, HOLD and safe mode". */
#ifndef RECOVERY_H
#define RECOVERY_H

#include <stdint.h>
#include <stdbool.h>

/* Earliest boot (app_diag_early, before the reset-cause mark is overwritten): update the
 * crash counter for this reset (APP_RESET_*). Registers and RAM only. */
void recovery_crash_boot(uint8_t reset_cause);

/* user_app_init: start the window (FULL), safe mode, or (MINIMAL) only the clean timer. */
void recovery_start(void);

/* First callback after the BLE stack reset (user_app.c): that reset flushed every kernel
 * timer, so the timer recovery_start() (or a later step) armed is armed again. */
void recovery_after_stack_reset(void);

/* Connection events (user_app.c). */
void recovery_on_connect(void);
void recovery_on_disconnect(void);

/* CONTROL commands, from app_gatt_validate_write (before the write response):
 * HOLD returns 0 or RC_ATT_ERR_WINDOW_CLOSED; RESUME always 0. */
uint8_t recovery_hold(void);
uint8_t recovery_resume(void);

/* SUOTA upload started: operator intervention, a new image follows: clear the counter. */
void recovery_crash_clear(void);

/* The boot guard may mark this boot survived (MINIMAL: always; FULL: the peripherals
 * started and ran RECOVERY_SURVIVE_MS). */
bool recovery_survive_ok(void);

/* State for the advert (user_app.c) and DIAG (app_diag.c). */
uint8_t recovery_mode(void);           /* RC_MODE_* */
bool    recovery_adv_fast(void);
bool    recovery_adv_flag(void);
uint8_t recovery_crash_count(void);
uint8_t recovery_crash_at_boot(void);
uint8_t recovery_flags(void);          /* RC_CB_* | RC_F_* (DIAG byte 26) */

/* Advert AD of the current mode into out (rc_adv_ad); 0 in normal mode. */
uint8_t recovery_adv_ad(uint8_t *out, uint8_t cap);

#endif
