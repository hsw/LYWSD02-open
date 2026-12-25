/* BM8563 (PCF8563-compatible) RTC driver, portable C. Uses hal.h / board.h. */
#ifndef BM8563_H
#define BM8563_H

#include <stdint.h>
#include <stdbool.h>

#define BM8563_OK          0
#define BM8563_ERR_I2C    (-1)
#define BM8563_ERR_RANGE  (-2)  /* invalid field / epoch outside 2000..2099 */

typedef struct bm8563_time {
    uint16_t year;     /* 2000..2099 */
    uint8_t  month;    /* 1..12 */
    uint8_t  day;      /* 1..31 */
    uint8_t  hour;     /* 0..23 */
    uint8_t  minute;   /* 0..59 */
    uint8_t  second;   /* 0..59 */
    uint8_t  weekday;  /* 0 = Sunday .. 6 (computed by set/from_epoch) */
} bm8563_time_t;

/* Clear STOP/TEST, flags, alarm/timer interrupts: writes only control registers 1 and 2.
 * The alarm, CLKOUT and timer registers (0x09..0x0F) are the caller's: the application
 * keeps its settings there, in values that leave all three off. */
int bm8563_init(void);

/* Read time. *integrity_lost (may be NULL) = VL bit set (time not trustworthy).
 * Returns BM8563_ERR_RANGE (and integrity_lost=true) if the registers hold
 * invalid BCD/out-of-range values, e.g. after power loss. */
int bm8563_get(bm8563_time_t *t, bool *integrity_lost);

/* Write all 7 time registers in one burst; clears VL. weekday is recomputed. */
int bm8563_set(const bm8563_time_t *t);

/* Conversions, UTC, 2000-01-01 00:00:00 .. 2099-12-31 23:59:59. */
int bm8563_to_epoch(const bm8563_time_t *t, uint32_t *epoch);   /* validates fields */
int bm8563_from_epoch(uint32_t epoch, bm8563_time_t *t);        /* fills weekday */
uint8_t bm8563_weekday(uint16_t year, uint8_t month, uint8_t day);

uint8_t bm8563_bcd2bin(uint8_t bcd);
uint8_t bm8563_bin2bcd(uint8_t bin);

#endif
