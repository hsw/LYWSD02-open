#include "shtc3.h"
#include "hal.h"
#include "board.h"



#define CMD_SLEEP      0xB098u
#define CMD_WAKEUP     0x3517u
#define CMD_RESET      0x805Du
#define CMD_READ_ID    0xEFC8u
#define CMD_MEAS_NORM  0x7866u  /* T first, normal mode, clock stretching off */
#define CMD_MEAS_LP    0x609Cu  /* T first, low-power mode, clock stretching off */

#define WAKE_US        300u     /* datasheet: 240 us max */
#define RESET_US       300u     /* datasheet: 240 us max */
#define NORM_WAIT_MS   10u      /* datasheet max measurement time 12.1 ms: wait, then poll */
#define NORM_POLLS     6u
#define LP_WAIT_MS     1u       /* datasheet max 0.8 ms */
#define LP_POLLS       4u

uint8_t shtc3_crc8(const uint8_t *data, size_t len)
{
    uint8_t crc = 0xFF;
    while (len--) {
        crc ^= *data++;
        for (int i = 0; i < 8; i++)
            crc = (crc & 0x80) ? (uint8_t)((crc << 1) ^ 0x31) : (uint8_t)(crc << 1);
    }
    return crc;
}

int16_t shtc3_raw_to_centi_c(uint16_t raw)
{
    /* -4500 + 17500*raw/65536; max product 17500*65535 fits in int32 */
    int32_t v = (int32_t)(((int32_t)17500 * raw + 32768) >> 16);
    return (int16_t)(v - 4500);
}

uint16_t shtc3_raw_to_centi_rh(uint16_t raw)
{
    return (uint16_t)(((uint32_t)10000 * raw + 32768u) >> 16);
}

static int send_cmd(uint16_t cmd)
{
    uint8_t b[2] = { (uint8_t)(cmd >> 8), (uint8_t)cmd };
    return hal_i2c_write(BOARD_I2C_ADDR_SHTC3, b, 2) < 0 ? SHTC3_ERR_I2C : SHTC3_OK;
}

static int wake(void)
{
    int rc = send_cmd(CMD_WAKEUP);
    if (rc == SHTC3_OK)
        hal_delay_us(WAKE_US);
    return rc;
}

/* Read n (<=6) bytes in groups of 2 data + CRC, verifying each. */
static int check_words(const uint8_t *b, size_t words)
{
    for (size_t i = 0; i < words; i++)
        if (shtc3_crc8(&b[i * 3], 2) != b[i * 3 + 2])
            return SHTC3_ERR_CRC;
    return SHTC3_OK;
}

/* Wake the sensor and send a measurement command. On error the sensor is put back to
 * sleep (if the wake-up reached it). */
static int start(uint16_t cmd)
{
    int rc = wake();
    if (rc != SHTC3_OK)
        return rc;
    rc = send_cmd(cmd);
    if (rc != SHTC3_OK)
        (void)send_cmd(CMD_SLEEP);
    return rc;
}

/* Read the result (up to `polls` reads, `gap_ms` apart; with clock stretching off the
 * sensor NACKs the read until ready), then always send the sleep command. */
static int fetch(uint32_t polls, uint32_t gap_ms, int16_t *t, uint16_t *rh)
{
    uint8_t b[6];
    int rc = SHTC3_ERR_I2C;

    for (uint32_t i = 0; i < polls; i++) {
        if (i)
            hal_delay_ms(gap_ms);
        if (hal_i2c_read(BOARD_I2C_ADDR_SHTC3, b, sizeof b) == 0) {
            rc = check_words(b, 2);
            break;
        }
    }
    (void)send_cmd(CMD_SLEEP);  /* always try to sleep, keep first error */

    if (rc == SHTC3_OK) {
        if (t)
            *t = shtc3_raw_to_centi_c((uint16_t)((b[0] << 8) | b[1]));
        if (rh)
            *rh = shtc3_raw_to_centi_rh((uint16_t)((b[3] << 8) | b[4]));
    }
    return rc;
}

static int measure(uint16_t cmd, uint32_t wait_ms, uint32_t polls,
                   int16_t *t, uint16_t *rh)
{
    int rc = start(cmd);
    if (rc != SHTC3_OK)
        return rc;
    hal_delay_ms(wait_ms);
    return fetch(polls, 1, t, rh);
}

int shtc3_start(void)
{
    return start(CMD_MEAS_NORM);
}

int shtc3_fetch(int16_t *t, uint16_t *rh)
{
    /* one read: the caller waited SHTC3_MEAS_MS; a NACK means not ready = error */
    return fetch(1, 0, t, rh);
}

int shtc3_read(int16_t *t, uint16_t *rh)
{
    return measure(CMD_MEAS_NORM, NORM_WAIT_MS, NORM_POLLS, t, rh);
}

int shtc3_read_lp(int16_t *t, uint16_t *rh)
{
    return measure(CMD_MEAS_LP, LP_WAIT_MS, LP_POLLS, t, rh);
}

int shtc3_reset(void)
{
    int rc = send_cmd(CMD_RESET);
    if (rc == SHTC3_OK)
        hal_delay_us(RESET_US);
    return rc;
}

int shtc3_read_id(uint16_t *id)
{
    uint8_t b[3];
    int rc = wake();
    if (rc != SHTC3_OK)
        return rc;
    rc = send_cmd(CMD_READ_ID);
    if (rc == SHTC3_OK) {
        if (hal_i2c_read(BOARD_I2C_ADDR_SHTC3, b, sizeof b) < 0)
            rc = SHTC3_ERR_I2C;
        else
            rc = check_words(b, 1);
    }
    (void)send_cmd(CMD_SLEEP);
    if (rc == SHTC3_OK && id)
        *id = (uint16_t)((b[0] << 8) | b[1]);
    return rc;
}

int shtc3_init(void)
{
    uint16_t id;
    int rc = shtc3_read_id(&id);
    if (rc != SHTC3_OK)
        return rc;
    /* Datasheet: bits 5:0 = 0b000111 and bit 11 = 1 (other bits unspecified). */
    return ((id & 0x083Fu) == 0x0807u) ? SHTC3_OK : SHTC3_ERR_ID;
}
