/* Minimal hardware abstraction used by portable drivers (sensors, RTC, e-ink).
 * Implemented for DA14585 on top of the Dialog SDK in fw/hal/hal_da14585.c,
 * and by host stubs in unit tests. Drivers must include only this + board.h. */
#ifndef HAL_H
#define HAL_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

typedef struct { uint8_t port; uint8_t pin; } hal_pin_t;

/* timing */
void hal_delay_us(uint32_t us);
void hal_delay_ms(uint32_t ms);

/* GPIO */
void hal_gpio_cfg_output(hal_pin_t p, bool initial_high);
void hal_gpio_cfg_input(hal_pin_t p, bool pullup);
void hal_gpio_write(hal_pin_t p, bool high);
bool hal_gpio_read(hal_pin_t p);
#if defined (APP_EINK_TEST) && APP_EINK_TEST
void hal_gpio_cfg_input_pulldown(hal_pin_t p);   /* e-ink test image only (bus read-back) */
#endif

/* I2C master, 7-bit address. Return 0 on success, negative on error/NACK. */
int hal_i2c_write(uint8_t addr7, const uint8_t *buf, size_t len);
int hal_i2c_read(uint8_t addr7, uint8_t *buf, size_t len);
/* write then repeated-start read (register read) */
int hal_i2c_write_read(uint8_t addr7, const uint8_t *wbuf, size_t wlen, uint8_t *rbuf, size_t rlen);

#endif
