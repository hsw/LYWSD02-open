/* Diagnostics (reset cause, SPI flash JEDEC ID/size, RTC VL at boot, battery mV, e-ink
 * refresh-wait outcomes),
 * exposed as the DIAG characteristic 6e440004 (format: app_logic.h app_diag_encode),
 * the shared SPI-flash power helpers and the preparation for our own resets. */
#ifndef APP_DIAG_H
#define APP_DIAG_H

#include <stdint.h>
#include <stdbool.h>

#include "app_logic.h"

/* SPI flash deep power-down (command 0xB9) after our flash accesses.
 *   1: app_flash_close() sends 0xB9 (lowest idle current; the stock firmware does too,
 *      e.g. in its SUOTA stop path).
 *   0: app_flash_close() does nothing, the flash idles in standby.
 * Renesas AN-B-010 warns that a software or watchdog reset with the flash in deep
 * power-down may leave a device with the secondary bootloader in external flash
 * unbootable. On this device the boot ROM / bootloader wakes the flash: verified on
 * hardware (2026-12-19, SW reset via SUOTA REBOOT with the flash in deep power-down);
 * the watchdog path uses the same ROM boot (covered by inference; the watchdog NMI
 * handler is SDK code and cannot wake the flash first). We still release the flash
 * before every reset we trigger (app_diag_prepare_reset). Build with
 * `make FLASH_DEEP_PD=0` to never send 0xB9. */
#ifndef APP_MINIMAL
#define APP_MINIMAL               0      /* make MINIMAL=1: recovery image */
#endif

#ifndef APP_FLASH_USE_DEEP_PD
#define APP_FLASH_USE_DEEP_PD     1
#endif

/* Driver size used for every access of ours (stock: spi_flash_configure_env(0x80000)).
 * spi_flash_auto_detect() is never used: a smaller detected part would make the SDK
 * read length (chip_size - address) underflow for addresses above it. */
#define APP_FLASH_SIZE            0x80000u

/* Wake the SPI flash (SPI clock on, CS toggle + 0xAB, release delay), set the driver
 * size to APP_FLASH_SIZE. Returns the JEDEC ID (0 if none). */
uint32_t app_flash_open(void);

/* End of an access: deep power-down if APP_FLASH_USE_DEEP_PD (idempotent: nothing is
 * sent if the flash is already down), else nothing. Nothing either while SUOTA needs the
 * flash awake (app_suota_holds_flash()), so an access in between needs no check of its own. */
void app_flash_close(void);

/* Release the flash from deep power-down right before a reset (no size setup, no
 * status reads; nothing if the peripheral power domain is off). */
void app_flash_wake_for_reset(void);

/* Call once per boot, first thing in app_boot_early() (periph_init, before
 * boot_guard_boot): determines the reset cause (POR_TIMER_REG is read before it is
 * overwritten) and reads the flash JEDEC ID. Registers and flash driver only, no
 * arch_printf (no kernel heap yet). */
void app_diag_early(void);

/* UART log of what app_diag_early() and app_diag_read_hwcfg() found. */
void app_diag_report(void);

/* Read the 9-byte hardware-config record at flash 0x38400 (read-only) and return the
 * display decision (APP_DISP_*, app_logic.h); the bytes are kept for DIAG. */
uint8_t app_diag_read_hwcfg(void);
/* Panel type of the record read above (byte 1, high nibble; 15 if it was unreadable). */
uint8_t app_diag_panel_type(void);
void app_diag_set_display(uint8_t state);   /* APP_DISP_* (DIAG byte 21) */
void app_diag_progress(uint8_t flag);       /* APP_PROG_* (DIAG byte 23), OR-ed in */
uint8_t app_diag_progress_get(void);

/* This boot started from a power-on reset (POR_TIMER_REG held its reset value 0x18).
 * Valid after app_diag_boot(); before it, reads the register directly. */
bool app_diag_power_on_reset(void);

/* Right before a reset we trigger ourselves (REBOOT, ROLLBACK, SUOTA reboot): mark it
 * as a software reset and wake the flash. */
void app_diag_prepare_reset(void);
void app_diag_mark_sw_reset(void);
/* Undo app_diag_mark_sw_reset(): no reset of ours is pending (any reset from now on is
 * a watchdog/fault). */
void app_diag_mark_running(void);

void app_diag_set_rtc_vl(uint8_t vl);      /* 0/1, APP_DIAG_RTC_NO_ANSWER */
void app_diag_set_batt_mv(uint16_t mv);
uint16_t app_diag_batt_mv(void);           /* last measurement, 0 = none yet */
/* An e-ink refresh wait that could use BUSY ended, or A1 gave an update up:
 * APP_EINK_WAIT_* (app_logic.h); one call per wait, from kernel context.
 * Saturating u16 counters, DIAG bytes 28..33. */
void app_diag_eink_wait_end(uint8_t how);

void app_diag_get(uint8_t out[APP_DIAG_LEN]);   /* DIAG format 4, app_logic.h */

#endif
