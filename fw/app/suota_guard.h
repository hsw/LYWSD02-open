/* SUOTA session guard (glue): wraps app_suotar_read_mem / app_suotar_img_hdlr of the SDK
 * receiver (GNU ld --wrap, fw/Makefile SUOTA_WRAP).
 *
 * - MEM_DEV image start (0x13): refused (status INVAL_IMG_BANK 0x11) for a bank > 2;
 *   refused (status APP_ERROR 0x09) unless the SUOTA preconditions hold (boot_guard_self_ota_check():
 *   own bank known, not rolled back, a target bank that keeps a way back: our own bank
 *   when the other bank is a CRC-verified fallback, the other bank when it holds nothing
 *   bootable and our own bank passes its CRC check); refused with status NOT_READY 0x20
 *   while this boot's background CRC check has no result for a bank that decides (it is
 *   then restarted; the host retries).
 * - IMG_END (0xFE): refused (0x09) unless a session is open and the whole image arrived;
 *   refused (0x08) if GPIO_MAP is not the board's flash pins.
 * - After a completed image the receiver itself refuses everything but REBOOT with status
 *   0x19 until the reboot (SUOTAR_SECURE_LOCK_FEATURE): that does not reach these wrappers.
 * - REBOOT (0xFD), SERVICE_EXIT (0xFF): passed; every other MEM_DEV value: refused (0x08).
 * - PATCH_DATA block: refused when no session of ours is open or GPIO_MAP is not the
 *   board's flash pins; the first block (image header) is refused (status INVAL_IMG_SIZE
 *   0x13) when its code_size is 0, above 0x16000 (the bootloader cannot load it and
 *   hangs) or does not fit the target bank's window; a block that holds only the trailing XOR byte is handled here
 *   without a flash access.
 * A refusal closes the session: the receiver state is reset and the firewall window is
 * closed. */
#ifndef SUOTA_GUARD_H
#define SUOTA_GUARD_H

#include <stdint.h>
#include <stdbool.h>

/* BLE link lost: an unfinished session is terminated explicitly (receiver state cleared,
 * firewall window closed); the caller then returns the flash to its idle state. */
void suota_guard_disconnected(void);

/* A receiver session is open (MEM_DEV accepted, not yet ended). */
bool suota_guard_session_open(void);

#endif
