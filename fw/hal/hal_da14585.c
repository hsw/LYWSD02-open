/* hal.h implementation for the DA14585 on top of the Dialog SDK 6.0.12 drivers.
 *
 * - GPIO: SDK gpio driver (GPIO_ConfigurePin / SetActive / SetInactive /
 *   GetPinStatus). Every configuration is mirrored in a retained shadow table
 *   and re-applied by hal_da14585_restore_pads() after extended sleep, because
 *   the GPIO registers live in the peripheral power domain.
 * - Delays: SDK systick driver (SysTick on the 1 MHz reference clock), so they
 *   stay correct whatever the system clock divider is.
 * - I2C: SDK i2c driver (DesignWare controller) in master mode, 7-bit address.
 *   The board has TWO I2C buses on the single I2C block (as the stock firmware
 *   does, the pins are re-muxed per transaction), routed by target address:
 *     0x70 (SHTC3)        -> sensor bus P0_1 SCL / P0_2 SDA, power P2_1 HIGH
 *     anything else       -> RTC bus    P1_2 SCL / P1_3 SDA (BM8563 @ 0x51)
 *   Only the active bus is muxed to the I2C block; both buses are returned to
 *   plain GPIO inputs after every transaction so they never drive each other
 *   (and nothing needs restoring after sleep). The controller is initialised
 *   per transaction and released (clock gated) afterwards. All waits are
 *   bounded (HAL_I2C_TIMEOUT_US); the controller enable/disable handshake is
 *   done here with a bounded wait instead of the SDK i2c_init()/i2c_release(),
 *   which poll IC_ENABLE_STATUS forever.
 * - Wake-up controller: one port-0 pin as an interrupt that also ends extended
 *   sleep (hal_da14585_wake_arm), for the e-ink BUSY wait.
 * - Every busy-wait in this file returns after a bounded number of polls, so a
 *   stuck peripheral ends in an error code (or a short delay), not in a hang.
 *
 * Compile-time options:
 *   HAL_I2C_SPEED_KHZ   100 (default) or 400
 *   HAL_I2C_TIMEOUT_US  per-byte timeout, default 2000 us
 */
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>

#include "hal.h"
#include "board.h"
#include "hal_da14585.h"

#include "arch.h"
#include "arch_wdg.h"
#include "datasheet.h"
#include "gpio.h"
#include "i2c.h"
#include "systick.h"
#include "wkupct_quadec.h"
#include "user_periph_setup.h"

#ifndef HAL_I2C_SPEED_KHZ
#define HAL_I2C_SPEED_KHZ   100
#endif
#ifndef HAL_I2C_TIMEOUT_US
#define HAL_I2C_TIMEOUT_US  2000u
#endif

#if (HAL_I2C_SPEED_KHZ != 100) && (HAL_I2C_SPEED_KHZ != 400)
#error "HAL_I2C_SPEED_KHZ must be 100 or 400"
#endif

/* ------------------------------------------------------------------------ */
/* Timing                                                                   */
/* ------------------------------------------------------------------------ */

#define SYSTICK_MAX_US  0x00FFFFFFu   /* 24-bit reload at 1 MHz */

/* systick_wait() with a bounded poll: SysTick counts the 1 MHz reference, COUNTFLAG
 * sets after `usec`. A poll iteration takes at least 4 CPU cycles and the CPU runs at
 * most 16 MHz, so 4 polls per microsecond (+ margin) never end a working delay early;
 * if the reference clock does not run, the wait still ends. */
static void systick_wait_bounded(uint32_t usec)
{
    uint32_t polls = (usec > (0xFFFFFFFFu - 64u) / 4u) ? 0xFFFFFFFFu : usec * 4u + 64u;

    systick_start(usec, false);
    while (!GetBits32(&SysTick->CTRL, SysTick_CTRL_COUNTFLAG_Msk) && polls != 0u)
        polls--;
    systick_stop();
}

void hal_delay_us(uint32_t us)
{
    while (us > 0) {
        if (us < 2) {
            /* SysTick needs LOAD >= 1; ~1 us at 16 MHz is a handful of cycles */
            for (volatile int i = 0; i < 4; i++) {
            }
            return;
        }
        uint32_t chunk = (us > SYSTICK_MAX_US) ? SYSTICK_MAX_US : us;
        systick_wait_bounded(chunk);
        us -= chunk;
    }
}

void hal_delay_ms(uint32_t ms)
{
    while (ms > 0) {
        uint32_t chunk = (ms > 1000u) ? 1000u : ms;
        hal_delay_us(chunk * 1000u);
        ms -= chunk;
        if (ms > 0) {
            /* long blocking waits (e-ink refresh) must not trip the watchdog */
            wdg_reload(WATCHDOG_DEFAULT_PERIOD);
        }
    }
}

/* ------------------------------------------------------------------------ */
/* GPIO                                                                     */
/* ------------------------------------------------------------------------ */

#define HAL_PORTS        4
#define HAL_PINS         10

#define PAD_USED         0x01u
#define PAD_OUTPUT       0x02u
#define PAD_HIGH         0x04u
#define PAD_PULLUP       0x08u
#if defined (APP_EINK_TEST) && APP_EINK_TEST
#define PAD_PULLDOWN     0x10u
#endif

/* Retained across extended sleep (zero-initialised by the startup code). */
static uint8_t pad_shadow[HAL_PORTS][HAL_PINS] __SECTION_ZERO("retention_mem_area0");

static bool pin_ok(hal_pin_t p)
{
    static const uint16_t pin_mask[HAL_PORTS] = { 0xFF, 0x3F, 0x3FF, 0xFF };
    return (p.port < HAL_PORTS) && (p.pin < HAL_PINS) && (pin_mask[p.port] & (1u << p.pin));
}

static void pad_apply(uint8_t port, uint8_t pin, uint8_t st)
{
    if (st & PAD_OUTPUT) {
        GPIO_ConfigurePin((GPIO_PORT)port, (GPIO_PIN)pin, OUTPUT, PID_GPIO, (st & PAD_HIGH) != 0);
#if defined (APP_EINK_TEST) && APP_EINK_TEST
    } else if (st & PAD_PULLDOWN) {
        GPIO_ConfigurePin((GPIO_PORT)port, (GPIO_PIN)pin, INPUT_PULLDOWN, PID_GPIO, false);
#endif
    } else {
        GPIO_ConfigurePin((GPIO_PORT)port, (GPIO_PIN)pin,
                          (st & PAD_PULLUP) ? INPUT_PULLUP : INPUT, PID_GPIO, false);
    }
}

void hal_gpio_cfg_output(hal_pin_t p, bool initial_high)
{
    if (!pin_ok(p)) {
        return;
    }
    uint8_t st = PAD_USED | PAD_OUTPUT | (initial_high ? PAD_HIGH : 0);
    pad_shadow[p.port][p.pin] = st;
    pad_apply(p.port, p.pin, st);
}

void hal_gpio_cfg_input(hal_pin_t p, bool pullup)
{
    if (!pin_ok(p)) {
        return;
    }
    uint8_t st = PAD_USED | (pullup ? PAD_PULLUP : 0);
    pad_shadow[p.port][p.pin] = st;
    pad_apply(p.port, p.pin, st);
}

#if defined (APP_EINK_TEST) && APP_EINK_TEST
void hal_gpio_cfg_input_pulldown(hal_pin_t p)
{
    if (!pin_ok(p)) {
        return;
    }
    uint8_t st = PAD_USED | PAD_PULLDOWN;
    pad_shadow[p.port][p.pin] = st;
    pad_apply(p.port, p.pin, st);
}
#endif

void hal_gpio_write(hal_pin_t p, bool high)
{
    if (!pin_ok(p)) {
        return;
    }
    if (high) {
        pad_shadow[p.port][p.pin] |= PAD_HIGH;
        GPIO_SetActive((GPIO_PORT)p.port, (GPIO_PIN)p.pin);
    } else {
        pad_shadow[p.port][p.pin] &= (uint8_t)~PAD_HIGH;
        GPIO_SetInactive((GPIO_PORT)p.port, (GPIO_PIN)p.pin);
    }
}

bool hal_gpio_read(hal_pin_t p)
{
    if (!pin_ok(p)) {
        return false;
    }
    return GPIO_GetPinStatus((GPIO_PORT)p.port, (GPIO_PIN)p.pin);
}

void hal_da14585_restore_pads(void)
{
    for (uint8_t port = 0; port < HAL_PORTS; port++) {
        for (uint8_t pin = 0; pin < HAL_PINS; pin++) {
            uint8_t st = pad_shadow[port][pin];
            if (st & PAD_USED) {
                pad_apply(port, pin, st);
            }
        }
    }
}

/* ------------------------------------------------------------------------ */
/* I2C                                                                      */
/* ------------------------------------------------------------------------ */

#define HAL_I2C_EIO       (-1)   /* timeout / bus error */
#define HAL_I2C_ENACK     (-2)   /* address or data NACK, arbitration lost */
#define HAL_I2C_EINVAL    (-3)

static const i2c_cfg_t hal_i2c_cfg = {
    /* reset values give ~100 kHz (SS) / ~400 kHz (FS) at the 16 MHz I2C clock */
    .clock_cfg.ss_hcnt = I2C_SS_SCL_HCNT_REG_RESET,
    .clock_cfg.ss_lcnt = I2C_SS_SCL_LCNT_REG_RESET,
    .clock_cfg.fs_hcnt = I2C_FS_SCL_HCNT_REG_RESET,
    .clock_cfg.fs_lcnt = I2C_FS_SCL_LCNT_REG_RESET,
    .restart_en = I2C_RESTART_ENABLE,
#if HAL_I2C_SPEED_KHZ == 400
    .speed = I2C_SPEED_FAST,
#else
    .speed = I2C_SPEED_STANDARD,
#endif
    .mode = I2C_MODE_MASTER,
    .addr_mode = I2C_ADDRESSING_7B,
    .address = 0,
    .tx_fifo_level = 1,
    .rx_fifo_level = 1,
};

/* ---- bus routing / pin mux ---- */
typedef struct {
    hal_pin_t scl;
    hal_pin_t sda;
} hal_i2c_bus_t;

static const hal_i2c_bus_t bus_rtc = {
    { BOARD_I2C_RTC_SCL_PORT, BOARD_I2C_RTC_SCL_PIN },
    { BOARD_I2C_RTC_SDA_PORT, BOARD_I2C_RTC_SDA_PIN },
};
static const hal_i2c_bus_t bus_sens = {
    { BOARD_I2C_SENS_SCL_PORT, BOARD_I2C_SENS_SCL_PIN },
    { BOARD_I2C_SENS_SDA_PORT, BOARD_I2C_SENS_SDA_PIN },
};

static const hal_i2c_bus_t *bus_for(uint8_t addr7)
{
    return (addr7 == BOARD_I2C_ADDR_SHTC3) ? &bus_sens : &bus_rtc;
}

static void bus_release(const hal_i2c_bus_t *b)
{
    /* plain GPIO input, no internal pull: an unpowered SHTC3 must not be
     * back-fed through pull-ups; idle levels come from the board. */
    GPIO_ConfigurePin((GPIO_PORT)b->scl.port, (GPIO_PIN)b->scl.pin, INPUT, PID_GPIO, false);
    GPIO_ConfigurePin((GPIO_PORT)b->sda.port, (GPIO_PIN)b->sda.pin, INPUT, PID_GPIO, false);
}

static void bus_mux(const hal_i2c_bus_t *b)
{
    /* stock 0x07fc4d24 (sensor bus): func I2C_SCL/I2C_SDA, mode 0x300 (OUTPUT);
     * the same mode is used for the RTC bus. */
    GPIO_ConfigurePin((GPIO_PORT)b->scl.port, (GPIO_PIN)b->scl.pin, OUTPUT, PID_I2C_SCL, true);
    GPIO_ConfigurePin((GPIO_PORT)b->sda.port, (GPIO_PIN)b->sda.pin, OUTPUT, PID_I2C_SDA, true);
}

void hal_da14585_i2c_release_all(void)
{
    bus_release(&bus_rtc);
    bus_release(&bus_sens);
}

static void sensor_power_on(void)
{
    const hal_pin_t pwr = { BOARD_SENS_PWR_PORT, BOARD_SENS_PWR_PIN };
    uint8_t st = pad_shadow[pwr.port][pwr.pin];
    if ((st & (PAD_USED | PAD_OUTPUT | PAD_HIGH)) != (PAD_USED | PAD_OUTPUT | PAD_HIGH)) {
        /* via the shadow table, so the level is restored after sleep */
        hal_gpio_cfg_output(pwr, true);
        hal_delay_us(1000);   /* SHTC3 power-up time is 240 us max */
    }
}

/* IC_ENABLE_STATUS follows IC_ENABLE after two ic_clk periods; give it up to
 * HAL_I2C_ENABLE_POLLS ~1 us polls (the SDK waits forever). */
#define HAL_I2C_ENABLE_POLLS  200u

static bool ctrl_status_wait(i2c_controller_t want)
{
    for (uint32_t n = HAL_I2C_ENABLE_POLLS; n != 0u; n--) {
        if (i2c_get_controller_status() == want) {
            return true;
        }
        hal_delay_us(1);
    }
    return false;
}

/* Clock on and the controller set up for polled use, no interrupt. Every wait is bounded:
 * returns false if the controller does not follow. */
static bool ctrl_init(const i2c_cfg_t *cfg)
{
    GLOBAL_INT_DISABLE();
    i2c_set_clock_status(I2C_CLOCK_ENABLE);
    GLOBAL_INT_RESTORE();

    i2c_set_controller_status(I2C_CONTROLLER_DISABLE);
    if (!ctrl_status_wait(I2C_CONTROLLER_DISABLE)) {
        return false;
    }
    i2c_set_int_mask(0x0000);
    SetWord16(I2C_SS_SCL_HCNT_REG, cfg->clock_cfg.ss_hcnt);
    SetWord16(I2C_SS_SCL_LCNT_REG, cfg->clock_cfg.ss_lcnt);
    SetWord16(I2C_FS_SCL_HCNT_REG, cfg->clock_cfg.fs_hcnt);
    SetWord16(I2C_FS_SCL_LCNT_REG, cfg->clock_cfg.fs_lcnt);
    i2c_set_speed(cfg->speed);
    i2c_set_tx_fifo_threshold((uint8_t)(cfg->tx_fifo_level - 1u));
    i2c_set_rx_fifo_threshold((uint8_t)(cfg->rx_fifo_level - 1u));
    i2c_setup_master(cfg->restart_en, cfg->addr_mode, cfg->address);
    i2c_set_controller_status(I2C_CONTROLLER_ENABLE);
    return ctrl_status_wait(I2C_CONTROLLER_ENABLE);
}

/* Controller off (bounded wait) and its clock gated, whatever the controller answered. */
static void ctrl_release(void)
{
    i2c_set_controller_status(I2C_CONTROLLER_DISABLE);
    (void)ctrl_status_wait(I2C_CONTROLLER_DISABLE);
    i2c_set_clock_status(I2C_CLOCK_DISABLE);
}

static bool i2c_begin(uint8_t addr7)
{
    /* clock on, controller off, timings, master setup, controller on.
     * The target address can only change while the controller is disabled. */
    i2c_cfg_t cfg = hal_i2c_cfg;
    cfg.address = addr7;
    const hal_i2c_bus_t *b = bus_for(addr7);

    if (b == &bus_sens) {
        sensor_power_on();
    }
    /* never have both buses on the I2C block at once */
    bus_release(b == &bus_sens ? &bus_rtc : &bus_sens);
    bus_mux(b);

    NVIC_DisableIRQ(I2C_IRQn);   /* polled use only */
    if (!ctrl_init(&cfg)) {
        return false;
    }
    i2c_reset_int_tx_abort();
    return true;
}

static void i2c_end(void)
{
    ctrl_release();
    hal_da14585_i2c_release_all();
}

/* Wait for cond() with a timeout measured in ~1 us polling steps. */
static bool wait_until(bool (*cond)(void), uint32_t timeout_us)
{
    while (!cond()) {
        if (i2c_get_abort_source() != I2C_ABORT_NONE) {
            return false;
        }
        if (timeout_us-- == 0) {
            return false;
        }
        hal_delay_us(1);
    }
    return true;
}

static bool tx_not_full(void) { return i2c_is_tx_fifo_not_full(); }
static bool tx_empty(void)    { return i2c_is_tx_fifo_empty(); }
static bool master_idle(void) { return !i2c_is_master_busy(); }
static bool rx_ready(void)    { return i2c_get_rx_fifo_level() != 0; }

static int finish(bool ok)
{
    i2c_abort_t abrt = i2c_get_abort_source();
    int rc = 0;
    if (abrt != I2C_ABORT_NONE) {
        i2c_reset_int_tx_abort();
        rc = HAL_I2C_ENACK;
    } else if (!ok) {
        rc = HAL_I2C_EIO;
    }
    i2c_end();
    return rc;
}

/* One combined transaction: optional write phase, optional read phase with a
 * repeated START in between. On the DA14585 controller a STOP is issued
 * automatically whenever the TX FIFO runs empty, so every command (data bytes,
 * then read commands) is queued back-to-back with interrupts masked; the mask
 * is lifted as soon as the last command is in the 32-deep FIFO, i.e. after a
 * few microseconds for typical sensor/RTC transfers, not for the whole
 * transfer on the bus. */
static int i2c_xfer(uint8_t addr7, const uint8_t *wbuf, size_t wlen, uint8_t *rbuf, size_t rlen)
{
    if ((addr7 > 0x7F) || (wlen == 0 && rlen == 0) ||
        (wlen && !wbuf) || (rlen && !rbuf) || wlen > 0xFFFF || rlen > 0xFFFF) {
        return HAL_I2C_EINVAL;
    }

    const uint32_t byte_to = HAL_I2C_TIMEOUT_US;
    bool ok = true;
    size_t wr = 0, req = 0, got = 0;

    if (!i2c_begin(addr7)) {
        i2c_end();               /* controller did not follow the enable handshake */
        return HAL_I2C_EIO;
    }

    uint32_t primask = __get_PRIMASK();
    __set_PRIMASK(1);
    bool masked = true;

    while (ok && (wr < wlen || got < rlen)) {
        /* queue as much as the FIFO takes: data bytes first, then read commands */
        while (wr < wlen && i2c_is_tx_fifo_not_full()) {
            i2c_write_byte(wbuf[wr++]);
        }
        if (wr == wlen) {
            while (req < rlen && i2c_is_tx_fifo_not_full()) {
                i2c_write_byte(I2C_CMD);   /* read command; direction change => RESTART */
                req++;
            }
        }
        if (masked && wr == wlen && req == rlen) {
            __set_PRIMASK(primask);
            masked = false;
        }
        /* drain received bytes */
        while (got < req && i2c_get_rx_fifo_level()) {
            rbuf[got++] = i2c_read_byte();
        }
        if (wr < wlen) {
            ok = wait_until(tx_not_full, byte_to);
        } else if (got < rlen) {
            ok = (req > got) ? wait_until(rx_ready, byte_to) : wait_until(tx_not_full, byte_to);
        }
    }
    if (masked) {
        __set_PRIMASK(primask);
    }

    if (ok) {
        ok = wait_until(tx_empty, byte_to * 2) && wait_until(master_idle, byte_to * 2);
    }

    return finish(ok);
}

int hal_i2c_write(uint8_t addr7, const uint8_t *buf, size_t len)
{
    return i2c_xfer(addr7, buf, len, NULL, 0);
}

int hal_i2c_read(uint8_t addr7, uint8_t *buf, size_t len)
{
    return i2c_xfer(addr7, NULL, 0, buf, len);
}

int hal_i2c_write_read(uint8_t addr7, const uint8_t *wbuf, size_t wlen, uint8_t *rbuf, size_t rlen)
{
    return i2c_xfer(addr7, wbuf, wlen, rbuf, rlen);
}

/* ------------------------------------------------------------------------ */
/* Wake-up controller                                                       */
/* ------------------------------------------------------------------------ */

#define HAL_WAKE_DEBOUNCE_MS  1u    /* WKUP_DEB_VALUE, 0..63 ms on the LP clock */

/* .bss: every RAM block is retained in extended sleep (CFG_CUSTOM_SCATTER_FILE) */
static hal_wake_cb_t wake_cb;

/* WKUPCT callback (WKUP_QUADEC_Handler, interrupt context). */
static void wake_isr(void)
{
    hal_wake_cb_t cb = wake_cb;

    /* the interrupt may have ended extended sleep before the BLE core woke: power the
     * peripheral domain and release the pad latches first (SDK note, wkupct_quadec.c) */
    if (GetBits16(SYS_STAT_REG, PER_IS_DOWN))
        periph_init();
    if (cb != NULL)
        cb();
}

bool hal_da14585_wake_arm(hal_pin_t p, bool active_high, hal_wake_cb_t cb)
{
    if (!pin_ok(p) || p.port != 0u || cb == NULL)
        return false;
    wake_cb = cb;
    wkupct_register_callback(wake_isr);
    /* port 0 pins are bits 0..7 of both masks (WKUPCT_PIN_SELECT / _POLARITY) */
    wkupct_enable_irq((uint32_t)1u << p.pin,
                      (uint32_t)(active_high ? WKUPCT_PIN_POLARITY_HIGH
                                             : WKUPCT_PIN_POLARITY_LOW) << p.pin,
                      1, HAL_WAKE_DEBOUNCE_MS);
    return true;
}

void hal_da14585_wake_disarm(void)
{
    (void)wkupct_disable_irq();     /* ack + IRQ off; NVIC off while the quad decoder is off */
    wake_cb = NULL;
}
