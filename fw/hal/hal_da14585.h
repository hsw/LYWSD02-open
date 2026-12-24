/* DA14585-specific extras of the HAL (not part of the portable hal.h contract).
 * Used only by the platform glue in fw/app/. */
#ifndef HAL_DA14585_H
#define HAL_DA14585_H

#include <stdbool.h>
#include "hal.h"

/* Re-apply every pin configured through hal_gpio_cfg_*() / hal_gpio_write().
 * GPIO mode/data registers live in the peripheral power domain, which is off
 * during extended sleep; call from set_pad_functions() (boot + every wake-up). */
void hal_da14585_restore_pads(void);

/* Put both I2C buses (RTC P1_2/P1_3, sensor P0_1/P0_2) back to plain GPIO
 * inputs. Called from set_pad_functions(); the HAL muxes a bus only for the
 * duration of a transaction. */
void hal_da14585_i2c_release_all(void);

/* Wake-up controller (WKUPCT, SDK wkupct_quadec driver) on one port-0 pin: cb runs in
 * interrupt context once the pin is at the active level (after the debounce), also from
 * extended sleep (the peripheral domain and pads are brought back first, as the SDK
 * note in wkupct_quadec.c asks). The controller then disables itself; arm again for
 * another event. Arm while the pin is inactive: the event may otherwise come at once.
 * Keep cb short and kernel-free; post work with arch_ble_force_wakeup() +
 * app_easy_wakeup(), which needs EXCLUDE_DLG_MSG (0); the SDK's callback slot is one-shot,
 * so call app_easy_wakeup_set() from kernel context before every arm. One user at a time
 * (the board has no button; the e-ink BUSY wait is the only user). Returns false for a
 * pin outside port 0. */
typedef void (*hal_wake_cb_t)(void);
bool hal_da14585_wake_arm(hal_pin_t p, bool active_high, hal_wake_cb_t cb);
void hal_da14585_wake_disarm(void);

#endif
