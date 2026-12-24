/* Boot guard: rollback safety net to the other flash bank (normally the stock image).
 *
 * The SDK dual-bank bootloader always boots the valid bank with the newer imageid and
 * falls back to the other bank only on a CRC error; there is no boot confirmation and
 * the device has no button. A running-but-broken image of ours would otherwise stay
 * active forever. The boot guard therefore:
 *   - identifies the bank we were loaded from (header + full compare of .text against
 *     flash) and checks that the other bank holds a valid image;
 *   - counts boots in our own image header (reserved bytes, bit-clear programs only):
 *     an "attempt" bit at BOOT_GUARD_ARM_MS uptime after a power-on reset, or right at
 *     boot after any other reset (watchdog, fault, software), and a "survived" bit at
 *     BOOT_GUARD_SURVIVE_MS (or earlier, right before a deliberate REBOOT / SUOTA);
 *   - rolls back when the BG_FAILED_BOOTS (3) previous boots all ended before the
 *     survived mark (3 quick power cycles, or 3 watchdog resets in a row), or on the
 *     GATT CONTROL "ROLLBACK" command. Rollback = re-check the other bank's header
 *     (as the bootloader does, plus encryption == 0) and CRC32, then program our
 *     header's validflag 0xAA -> 0x00 (no erase) and reset; the bootloader then loads
 *     the other bank.
 * Nothing here depends on the RTC or on RAM retention across power loss.
 * Pure logic: boot_guard_logic.c (host-tested). */
#ifndef BOOT_GUARD_H
#define BOOT_GUARD_H

#include <stdint.h>
#include <stdbool.h>

#define BOOT_GUARD_ARM_MS          1000u   /* uptime at which this boot counts as an attempt */
#define BOOT_GUARD_SURVIVE_MS     15000u   /* uptime that marks a boot as survived */

/* Earliest boot: called once per boot from periph_init() (app_boot_early(), right after
 * app_diag_early()), before the kernel, the BLE stack, the heap and the application
 * exist. Reads the flash layout and the counters, hands the layout to the flash
 * firewall, rolls back (does not return) if the previous BG_FAILED_BOOTS boots all
 * failed. After a reset that was not a power-on reset it also programs this boot's
 * attempt bit, so a crash or hang anywhere after this point counts. Uses only the SPI
 * flash driver, registers and pure logic; no arch_printf. */
void boot_guard_boot(void);

/* Print what boot_guard_boot() found (UART log; call once the kernel runs). */
void boot_guard_report(void);

/* Background CRC check, one short step per call (kernel context; user_app.c calls it
 * from a 10 ms timer while it returns true): CRC32 of the other bank's code, then, if
 * the other bank is FREE (see below), of our own bank's code, at most 2 KB of flash per
 * step (~0.1 M instructions), so the kernel and the link supervision timer never wait
 * long. Each result is kept with the header it belongs to (bg_crc_cache_t,
 * boot_guard_logic.h) and sets BOOT_STATUS byte 30 bit6 (other bank bootable, CRC OK) or
 * bit7 (not bootable, CRC failed or unreadable). Returns false when nothing is missing,
 * the flash is busy with an open SUOTA session, or the guard has no layout. Started at
 * the 1 s guard timer (in every recovery mode) and again after a precondition miss. */
bool boot_guard_check_step(void);

/* Preconditions of a SUOTA session (SG_PRE_*, suota_guard_logic.h), evaluated at the
 * MEM_DEV request, and the target bank (boot_guard_take_suota_target()). Reads only the
 * two 64-byte headers (~8 k instructions) and takes the CRC results of this boot's
 * background check if header bytes 0..32 are unchanged; without such a result:
 * SG_PRE_NOT_READY (the session is refused, the caller restarts the background check,
 * the host retries). Then:
 *   own bank known and not rolled back; the other bank classified (bg_other_class()):
 *     FALLBACK (bootable, CRC OK)   -> target = our own bank (the fallback survives);
 *     FREE (the bootloader can never boot it) -> target = the other bank, if our own bank
 *       passes its CRC check (else SG_PRE_OWN_CRC): our bank stays the way back;
 *     UNKNOWN -> SG_PRE_OTHER_BAD (no target: we cannot prove a way back survives);
 *   the target bank must have a SUOTA window (ffw_suota_window(), else SG_PRE_NO_WINDOW). */
int boot_guard_self_ota_check(void);

/* Target bank (1/2) found by the last successful boot_guard_self_ota_check(), 0 = none;
 * cleared by the call, so a later session always re-evaluates. The SUOTA START hook
 * forces the receiver into it and opens its firewall window; the bank's CRC result is
 * dropped here, because the window lets the upload change it. */
uint8_t boot_guard_take_suota_target(void);

/* Provided by user_app.c: start the 10 ms timer that runs boot_guard_check_step() until
 * it returns false (no-op while the timer runs). */
void app_guard_check_start(void);

/* Call BOOT_GUARD_ARM_MS after boot: records this boot attempt (attempt bit) unless
 * boot_guard_boot() already did. Arming a power-on boot at 1 s, not at reset,
 * debounces battery insertion: a bouncy insertion that resets the chip several times
 * within milliseconds counts at most once. Skipped (not counted) if the last VBAT
 * measurement is below BG_MIN_PROGRAM_MV. */
void boot_guard_arm(void);

/* Call BOOT_GUARD_SURVIVE_MS after boot: records that this boot survived. Also called
 * right before a deliberate reset (GATT REBOOT) and by boot_guard_suota_started(). */
void boot_guard_survived(void);

/* Quick power cycles (this boot included) still needed to trigger the rollback,
 * 1..BG_FAILED_BOOTS; 0 if the gesture is not armed (no valid other bank, counters
 * full/unknown, or this boot already survived). For the boot screen. */
uint8_t boot_guard_cycles_left(void);

/* A SUOTA upload started: confirm this boot (survived bit, if armed), then stop
 * touching the flash for the rest of this boot (an upload into our own bank erases and
 * rewrites our header; programming counter bits into the new header would corrupt its
 * counters) and refuse rollbacks. */
void boot_guard_suota_started(void);

/* Bank we run from (1/2), 0 if unknown (RAM load, unreadable layout). */
uint8_t boot_guard_own_bank(void);

/* The guard counts boots in this boot (active, attempt/survived bits in use). */
bool boot_guard_counting(void);

/* True if a rollback is possible (own bank known, other bank header valid). */
bool boot_guard_can_rollback(void);

/* Re-check the other bank (header + CRC32) and invalidate our header. Returns 0 on
 * success (the caller then resets with boot_guard_reset(); the guard stops all further
 * flash access and keeps the flash awake), negative on error: -1 own bank unknown,
 * SUOTA running or already rolled back, -2 other bank not bootable, -3 other bank CRC
 * mismatch / read error, -4 flash program/verify failed or refused. */
int  boot_guard_rollback(void);

/* Software reset into the boot ROM (same as the SDK platform_reset / watchdog NMI),
 * after marking it as a software reset and releasing the flash from deep power-down. */
void boot_guard_reset(void);

/* BOOT_STATUS characteristic (6e440002-572f-4b2f-aa76-156672495999), 34 bytes,
 * format 2 (the 22-byte format 1 is its prefix; only byte 0 differs):
 * [0] format version = 2
 * [1] running bank (1 or 2; 0 = unknown)
 * [2] running imageid
 * [3] other bank: 1 = valid image header (0xAA + 'pQ'), 0 = invalid/empty
 * [4] other bank imageid
 * [5..20] other bank version string (16 bytes from its image header, as stored)
 * [21] flags: bit0 = power-cycle gesture armed (other bank valid and counters not
 *      exhausted), bit1 = this image passed the survive mark at least once
 * [22..25] product header offset1 (bank 1), u32 LE, 0 = unknown
 * [26..29] product header offset2 (bank 2), u32 LE, 0 = unknown
 * [30] guard flags (BG_SF_*): bit0 guard active (reason == 0), bit1 attempt recorded
 *      in this boot, bit2 survived recorded in this boot, bit3 this boot was a
 *      power-on reset, bit4 attempt skipped (low VBAT), bit5 boot-time rollback failed,
 *      bit6 other bank CRC-verified OK in this boot, bit7 other bank CRC check failed
 *      in this boot (neither: not checked yet; the background check starts 1 s after
 *      boot and takes about a second; a rollback checks again)
 * [31] reason the guard is not active (bg_reason_t): 0 active, 1 no layout, 2 own bank
 *      unknown, 3 other bank not bootable, 4 counters full, 5 counters invalid,
 *      6 SUOTA started, 7 rolled back (reset pending)
 * [32] attempt bits used at boot (0..120)
 * [33] failed boots in a row before this boot */
#define BOOT_GUARD_STATUS_LEN 34
void boot_guard_status(uint8_t out[BOOT_GUARD_STATUS_LEN]);

#endif
