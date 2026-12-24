#include "bm8563.h"
#include "hal.h"
#include "board.h"
#include <string.h>

#define REG_CTRL1   0x00
#define REG_SEC     0x02
#define REG_ALARM   0x09  /* min, hour, day, weekday alarms (bit7 = AE: 1 = disabled) */
#define REG_CLKOUT  0x0D
#define REG_TIMERC  0x0E
#define REG_TIMER   0x0F

#define EPOCH_2000  946684800u
#define EPOCH_END   4102444799u  /* 2099-12-31 23:59:59 */

uint8_t bm8563_bcd2bin(uint8_t b) { return (uint8_t)((b >> 4) * 10 + (b & 0x0F)); }
uint8_t bm8563_bin2bcd(uint8_t v) { return (uint8_t)(((v / 10) << 4) | (v % 10)); }

static bool is_leap(unsigned y) { return (y % 4 == 0 && y % 100 != 0) || y % 400 == 0; }

static uint8_t days_in_month(unsigned y, unsigned m)
{
    static const uint8_t d[12] = { 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31 };
    return (uint8_t)((m == 2 && is_leap(y)) ? 29 : d[m - 1]);
}

/* days since 1970-01-01 (Howard Hinnant's days_from_civil, y >= 1970) */
static uint32_t days_from_civil(unsigned y, unsigned m, unsigned d)
{
    if (m <= 2)
        y--;
    uint32_t era = y / 400;
    uint32_t yoe = y - era * 400;
    uint32_t doy = (153 * (m > 2 ? m - 3 : m + 9) + 2) / 5 + d - 1;
    uint32_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + doe - 719468;
}

static bool valid(const bm8563_time_t *t)
{
    return t->year >= 2000 && t->year <= 2099 && t->month >= 1 && t->month <= 12 &&
           t->day >= 1 && t->day <= days_in_month(t->year, t->month) &&
           t->hour < 24 && t->minute < 60 && t->second < 60;
}

uint8_t bm8563_weekday(uint16_t y, uint8_t m, uint8_t d)
{
    /* 1970-01-01 was a Thursday (4) */
    return (uint8_t)((days_from_civil(y, m, d) + 4) % 7);
}

int bm8563_to_epoch(const bm8563_time_t *t, uint32_t *epoch)
{
    if (!t || !epoch || !valid(t))
        return BM8563_ERR_RANGE;
    *epoch = days_from_civil(t->year, t->month, t->day) * 86400u +
             t->hour * 3600u + t->minute * 60u + t->second;
    return BM8563_OK;
}

int bm8563_from_epoch(uint32_t e, bm8563_time_t *t)
{
    if (!t || e < EPOCH_2000 || e > EPOCH_END)
        return BM8563_ERR_RANGE;
    uint32_t days = e / 86400u, rem = e % 86400u;
    t->hour = (uint8_t)(rem / 3600u);
    t->minute = (uint8_t)(rem % 3600u / 60u);
    t->second = (uint8_t)(rem % 60u);
    t->weekday = (uint8_t)((days + 4) % 7);

    /* civil_from_days */
    uint32_t z = days + 719468;
    uint32_t era = z / 146097;
    uint32_t doe = z - era * 146097;
    uint32_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    uint32_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    uint32_t mp = (5 * doy + 2) / 153;
    uint32_t d = doy - (153 * mp + 2) / 5 + 1;
    uint32_t m = mp < 10 ? mp + 3 : mp - 9;
    uint32_t y = yoe + era * 400 + (m <= 2);
    t->year = (uint16_t)y;
    t->month = (uint8_t)m;
    t->day = (uint8_t)d;
    return BM8563_OK;
}

static int wr(const uint8_t *buf, size_t len)
{
    return hal_i2c_write(BOARD_I2C_ADDR_BM8563, buf, len) < 0 ? BM8563_ERR_I2C : BM8563_OK;
}

int bm8563_init(void)
{
    /* ctrl1 = 0 (STOP=0, TEST=0), ctrl2 = 0 (TI_TP=0, AF/TF cleared, AIE=TIE=0) */
    static const uint8_t ctl[] = { REG_CTRL1, 0x00, 0x00 };
    /* alarms disabled (AE=1), CLKOUT off (FE=0, FD=0), timer off (TE=0, lowest rate), timer=0 */
    static const uint8_t rest[] = { REG_ALARM, 0x80, 0x80, 0x80, 0x80, 0x00, 0x03, 0x00 };
    int rc = wr(ctl, sizeof ctl);
    return rc ? rc : wr(rest, sizeof rest);
}

int bm8563_get(bm8563_time_t *t, bool *lost)
{
    uint8_t r[7], reg = REG_SEC;
    if (!t)
        return BM8563_ERR_RANGE;
    if (hal_i2c_write_read(BOARD_I2C_ADDR_BM8563, &reg, 1, r, sizeof r) < 0)
        return BM8563_ERR_I2C;

    bool vl = (r[0] & 0x80) != 0;
    /* Reject invalid BCD digits before converting. */
    static const uint8_t mask[7] = { 0x7F, 0x7F, 0x3F, 0x3F, 0x07, 0x1F, 0xFF };
    bool bad = false;
    for (int i = 0; i < 7; i++) {
        uint8_t v = r[i] & mask[i];
        if ((v & 0x0F) > 9 || (v >> 4) > 9)
            bad = true;
    }
    bm8563_time_t x;
    x.second = bm8563_bcd2bin(r[0] & 0x7F);
    x.minute = bm8563_bcd2bin(r[1] & 0x7F);
    x.hour = bm8563_bcd2bin(r[2] & 0x3F);
    x.day = bm8563_bcd2bin(r[3] & 0x3F);
    x.weekday = r[4] & 0x07;
    x.month = bm8563_bcd2bin(r[5] & 0x1F);  /* century bit (bit7) ignored: range is 20xx */
    x.year = (uint16_t)(2000 + bm8563_bcd2bin(r[6]));
    if (bad || !valid(&x) || x.weekday > 6) {
        vl = true;
        bad = true;
    }
    if (lost)
        *lost = vl;
    if (bad)
        return BM8563_ERR_RANGE;
    *t = x;
    return BM8563_OK;
}

int bm8563_set(const bm8563_time_t *t)
{
    if (!t || !valid(t))
        return BM8563_ERR_RANGE;
    uint8_t b[8];
    b[0] = REG_SEC;
    b[1] = bm8563_bin2bcd(t->second);  /* VL = 0 */
    b[2] = bm8563_bin2bcd(t->minute);
    b[3] = bm8563_bin2bcd(t->hour);
    b[4] = bm8563_bin2bcd(t->day);
    b[5] = bm8563_weekday(t->year, t->month, t->day);
    /* Century bit left 0 (PCF8563: C=0 -> 20xx). UNVERIFIED on BM8563 silicon;
     * the driver ignores the bit on read, so either polarity is harmless. */
    b[6] = bm8563_bin2bcd(t->month);
    b[7] = bm8563_bin2bcd((uint8_t)(t->year - 2000));
    return wr(b, sizeof b);
}
