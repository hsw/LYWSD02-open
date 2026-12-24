/* Flash firewall, pure policy (no SDK, host-tested in fw/app/test/).
 *
 * Every SPI-flash erase, program and status/config-register write issued by any code in
 * our image (our own code, the SDK SUOTA receiver, any other SDK module) goes through the
 * GNU ld --wrap wrappers in flash_fw.c, which ask ffw_check() for a verdict:
 *
 *   - chip erase, status / configuration register writes, memory protection and power
 *     mode changes, write-enable on its own: always refused;
 *   - zero-length programs: a no-op (never forwarded, never an erase);
 *   - during an active, validated SUOTA session: erases and programs only inside the
 *     SUOTA window of the target bank, [win_lo, win_hi) (ffw_suota_window()); the target
 *     is our own bank, or the other bank when it holds nothing bootable
 *     (bg_suota_target());
 *   - otherwise (boot guard): a single-byte program that passes bg_write_allowed()
 *     (bit-clear inside our own 64-byte image header, validflag or counter bytes);
 *   - everything else: refused (and counted by the glue).
 * Reads are never filtered. */
#ifndef FLASH_FW_LOGIC_H
#define FLASH_FW_LOGIC_H

#include <stdint.h>
#include <stdbool.h>

#include "boot_guard_logic.h"

typedef enum {
    FFW_OP_NONE = 0,
    FFW_OP_ERASE = 1,          /* page / sector / block erase */
    FFW_OP_PROGRAM = 2,        /* page program, write_data, fill */
    FFW_OP_CHIP_ERASE = 3,
    FFW_OP_REG_WRITE = 4,      /* status / config register, protection, power mode */
    FFW_OP_WREN = 5,           /* write enable on its own */
    FFW_OP_READ = 6,           /* read beyond 0x80000 (driver length underflow) */
} ffw_op_t;

typedef enum {
    FFW_DENY = 0,
    FFW_ALLOW,
    FFW_NOOP                   /* zero-length: report success, send nothing */
} ffw_verdict_t;

typedef struct {
    bool       layout_ok;      /* boot guard identified the layout and our bank */
    bg_layout_t layout;
    uint8_t    own;            /* our bank index 0/1 (valid if layout_ok) */
    bool       suota;          /* a validated SUOTA session is active */
    uint8_t    target;         /* SUOTA target bank index 0/1 (valid if suota) */
    uint32_t   win_lo, win_hi; /* SUOTA window of the target bank (valid if suota) */
} ffw_state_t;

/* SUOTA window of bank `bank` (0/1): [off, limit) where limit = the lowest of the other
 * bank's offset (if above), the start of each protected region above off (this covers
 * the product header 0x38000), BG_BOOT_READ_LIMIT (the bootloader reads nothing above)
 * and off + 64 + BG_MAX_CODE_SIZE rounded up to a sector (no longer image can boot),
 * rounded down to a 4 KB sector. False if the layout fails bg_layout_offsets_ok(), the
 * bank is not sector aligned (an erase would reach below it) or the window is shorter
 * than one sector. Never below bg_boot_region_end(): it starts at a bank offset. */
bool ffw_suota_window(const bg_layout_t *l, uint8_t bank, uint32_t *lo, uint32_t *hi);

/* Size in bytes erased by an SDK erase opcode (0x20 sector 4 KB, 0x52 block 32 KB,
 * 0xD8 block 64 KB), 0 for an unknown opcode. */
uint32_t ffw_erase_size(uint8_t opcode);

/* Verdict for one operation. For FFW_OP_ERASE, addr/len is the erased range (the glue
 * aligns it as the flash does); for FFW_OP_PROGRAM the programmed range. cur/newval are
 * the current flash byte and the value to program, used only for a single-byte program
 * outside a SUOTA session (the boot-guard rule). */
ffw_verdict_t ffw_check(const ffw_state_t *s, ffw_op_t op, uint32_t addr, uint32_t len,
                        uint8_t cur, uint8_t newval);

#endif
