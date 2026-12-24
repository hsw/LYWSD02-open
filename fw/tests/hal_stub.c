#include "hal.h"
#include "board.h"
#include "hal_stub.h"
#include <string.h>

struct sim_shtc3 shtc3_sim;
struct sim_rtc rtc_sim;
uint32_t stub_delay_us_total;

void stub_reset(void)
{
    memset(&shtc3_sim, 0, sizeof shtc3_sim);
    memset(&rtc_sim, 0, sizeof rtc_sim);
    stub_delay_us_total = 0;
    shtc3_sim.id = 0x0807;
}

uint8_t stub_crc8(const uint8_t *d, int n)
{
    uint8_t c = 0xFF;
    for (int i = 0; i < n; i++) {
        c ^= d[i];
        for (int k = 0; k < 8; k++)
            c = (c & 0x80) ? (c << 1) ^ 0x31 : c << 1;
    }
    return c;
}

void hal_delay_us(uint32_t us) { stub_delay_us_total += us; }
void hal_delay_ms(uint32_t ms) { stub_delay_us_total += ms * 1000; }
void hal_gpio_cfg_output(hal_pin_t p, bool h) { (void)p; (void)h; }
void hal_gpio_cfg_input(hal_pin_t p, bool u) { (void)p; (void)u; }
void hal_gpio_write(hal_pin_t p, bool h) { (void)p; (void)h; }
bool hal_gpio_read(hal_pin_t p) { (void)p; return false; }

static int shtc3_write(const uint8_t *b, size_t n)
{
    struct sim_shtc3 *s = &shtc3_sim;
    if (s->nack_all || n != 2)
        return -1;
    uint16_t cmd = (uint16_t)((b[0] << 8) | b[1]);
    if (s->ncmds < 32)
        s->cmds[s->ncmds++] = cmd;
    if (cmd == 0x3517) { s->awake = true; return 0; }
    if (s->nack_meas && cmd == 0x7866)
        return -1;
    if (!s->awake && cmd != 0x805D)
        return -1;               /* sleeping sensor only accepts wakeup/reset */
    if (cmd == 0xB098) { s->awake = false; s->pending = 0; return 0; }
    if (cmd == 0x805D) { s->awake = true; s->pending = 0; return 0; }
    if (cmd == 0x7866 || cmd == 0x609C || cmd == 0xEFC8) { s->pending = cmd; s->last_cmd = cmd; return 0; }
    return -1;
}

static int shtc3_read(uint8_t *b, size_t n)
{
    struct sim_shtc3 *s = &shtc3_sim;
    s->reads++;
    if (s->nack_all || !s->awake || !s->pending)
        return -1;
    if (s->pending == 0xEFC8 && n == 3) {
        b[0] = s->id >> 8; b[1] = s->id & 0xFF; b[2] = stub_crc8(b, 2);
        s->pending = 0;
        return 0;
    }
    if (n != 6 || s->pending == 0xEFC8)
        return -1;
    if (s->busy_reads > 0) { s->busy_reads--; return -1; }
    b[0] = s->raw_t >> 8;  b[1] = s->raw_t & 0xFF;  b[2] = stub_crc8(b, 2);
    b[3] = s->raw_rh >> 8; b[4] = s->raw_rh & 0xFF; b[5] = stub_crc8(b + 3, 2);
    if (s->bad_crc)
        b[2] ^= 0x01;
    s->pending = 0;
    return 0;
}

int hal_i2c_write(uint8_t a, const uint8_t *b, size_t n)
{
    if (a == BOARD_I2C_ADDR_SHTC3)
        return shtc3_write(b, n);
    if (a != BOARD_I2C_ADDR_BM8563 || n < 1)
        return -1;
    rtc_sim.writes++;
    rtc_sim.ptr = b[0];
    if (b[0] == 2 && n == 8)
        rtc_sim.burst_time_writes++;
    for (size_t i = 1; i < n; i++)
        rtc_sim.reg[rtc_sim.ptr++ & 0x0F] = b[i];
    return 0;
}

int hal_i2c_read(uint8_t a, uint8_t *b, size_t n)
{
    if (a == BOARD_I2C_ADDR_SHTC3)
        return shtc3_read(b, n);
    if (a != BOARD_I2C_ADDR_BM8563)
        return -1;
    for (size_t i = 0; i < n; i++)
        b[i] = rtc_sim.reg[rtc_sim.ptr++ & 0x0F];
    return 0;
}

int hal_i2c_write_read(uint8_t a, const uint8_t *w, size_t wl, uint8_t *r, size_t rl)
{
    if (a != BOARD_I2C_ADDR_BM8563 || wl != 1)
        return -1;
    rtc_sim.ptr = w[0];
    return hal_i2c_read(a, r, rl);
}
