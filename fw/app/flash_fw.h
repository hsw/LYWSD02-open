/* Flash firewall, DA14585 glue: the single enforcement point for every SPI-flash erase,
 * program and register write in our image (policy: flash_fw_logic.h).
 *
 * The SDK spi_flash driver entry points that change the flash are wrapped with GNU ld
 * --wrap (fw/Makefile FLASH_WRAP): every call from another translation unit (our code,
 * app_suotar.c, any SDK module) lands in __wrap_<name> here, which checks the policy and
 * calls __real_<name> only when allowed. Calls inside spi_flash.c itself (write_data ->
 * page_program, fill -> page_fill, chip_erase_forced -> chip_erase) stay internal, behind
 * the already-checked outer call. `make` verifies after linking that no call site or
 * address reference to a wrapped function remains outside spi_flash.c and the wrappers
 * (fw/tools/check_flash_wrap.py). */
#ifndef FLASH_FW_H
#define FLASH_FW_H

#include <stdint.h>
#include <stdbool.h>

#include "boot_guard_logic.h"

/* Boot guard: layout and our bank (1/2) once identified; enables the boot-guard rule. */
void flash_fw_set_layout(const bg_layout_t *l, uint8_t own_plus1);

/* SUOTA session: open the window of the target bank (1/2, boot_guard_suota_target();
 * false if the layout or the target is unknown or the bank has no window: then every
 * SUOTA erase/program is refused). End closes it. */
bool flash_fw_suota_begin(uint8_t target_plus1);
void flash_fw_suota_end(void);
bool flash_fw_suota_active(void);
void flash_fw_suota_window(uint32_t *lo, uint32_t *hi);   /* 0/0 if closed */

/* Statistics for DIAG: refused operations (saturating), address and FFW_OP_* of the
 * last refusal (0xFFFFFFFF / 0 if none). */
uint16_t flash_fw_refused(void);
uint32_t flash_fw_last_addr(void);
uint8_t  flash_fw_last_op(void);

#endif
