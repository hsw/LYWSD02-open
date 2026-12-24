/* Sensirion SHTC3 temperature/humidity sensor driver (I2C, portable C).
 * Integer math only. Uses hal.h / board.h (BOARD_I2C_ADDR_SHTC3). */
#ifndef SHTC3_H
#define SHTC3_H

#include <stdint.h>
#include <stddef.h>

#define SHTC3_OK          0
#define SHTC3_ERR_I2C    (-1)  /* bus error / NACK */
#define SHTC3_ERR_CRC    (-2)  /* checksum mismatch */
#define SHTC3_ERR_ID     (-3)  /* ID register does not match SHTC3 pattern */

/* Sensirion CRC-8, poly 0x31, init 0xFF (crc8({0xBE,0xEF}) == 0x92). */
uint8_t shtc3_crc8(const uint8_t *data, size_t len);

/* Raw-to-physical conversions (rounded to nearest). */
int16_t  shtc3_raw_to_centi_c(uint16_t raw);   /* -45 + 175*raw/65536, 0.01 degC */
uint16_t shtc3_raw_to_centi_rh(uint16_t raw);  /* 100*raw/65536, 0.01 %RH */

/* Probe: wake, read ID, check pattern, sleep. Returns SHTC3_OK or SHTC3_ERR_*. */
int shtc3_init(void);

/* One normal-mode measurement (T first, no clock stretching). The sensor is
 * woken before and put back to sleep after, also on error. */
int shtc3_read(int16_t *t_centi_c, uint16_t *rh_centi);

/* The same normal-mode measurement split in two, for callers that sleep (a kernel timer)
 * instead of busy-waiting: shtc3_start() wakes the sensor and sends the measure command;
 * shtc3_fetch(), at least SHTC3_MEAS_MS later, reads and checks the result once and puts
 * the sensor back to sleep, also on error. A NACK (not ready) is SHTC3_ERR_I2C. If
 * shtc3_start() fails the sensor is already back asleep: do not call shtc3_fetch(). No
 * bus transfer is in flight in between (no clock stretching), so other I2C traffic and
 * extended sleep are fine as long as the sensor stays powered. */
#define SHTC3_MEAS_MS     13   /* datasheet: 12.1 ms max (normal mode) */
int shtc3_start(void);
int shtc3_fetch(int16_t *t_centi_c, uint16_t *rh_centi);

/* Same, low-power mode (faster, noisier). */
int shtc3_read_lp(int16_t *t_centi_c, uint16_t *rh_centi);

/* Soft reset (sensor ends up in idle state, not sleep). */
int shtc3_reset(void);

/* Read the raw 16-bit ID register (sensor is woken and put back to sleep). */
int shtc3_read_id(uint16_t *id);

#endif
