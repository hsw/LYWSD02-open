/* Read-only memory dump over the vendor service (MINIMAL and FULL builds):
 *   DUMP_REQ  6e440005-572f-4b2f-aa76-156672495999  write: region u8, offset u32 LE,
 *             length u16 LE (7 bytes; other lengths: ATT error 0x0D)
 *   DUMP_DATA 6e440006-572f-4b2f-aa76-156672495999  read + notify: status u8, offset u32 LE,
 *             data (value up to min(ATT MTU - 3, 240) bytes)
 * Regions, status codes and the pure bounds checks: app_logic.h (APP_DUMP_*). With
 * notifications enabled the whole range streams one chunk per notification (the next
 * chunk is sent when the stack confirms the previous one); without them, one chunk is
 * prepared per request and read with DUMP_DATA reads.
 *
 * Nothing here can change any memory: the flash is only read through
 * spi_flash_read_data (the flash firewall still guards every write path), the ROM and
 * the register table are plain loads, and the OTP controller is only put in manual-read
 * mode and back to standby (hw_otpc_init / hw_otpc_manual_read_on / hw_otpc_disable,
 * the same sequence system_init() runs at every boot to read the OTP header). */
#ifndef APP_DUMP_H
#define APP_DUMP_H

#include <stdint.h>
#include <stdbool.h>

/* DUMP has no authentication: anyone connected could read the bond list, the MIBLE
 * records, OTP and ROM. It is compiled only into the MINIMAL image and into an explicit
 * `make DIAG_DUMP=1` build (Makefile -DAPP_DIAG_DUMP); the default FULL build has no
 * DUMP characteristics. */
/* fw/Makefile always sets it (-DAPP_DIAG_DUMP=0|1); a build that does not (host tests,
 * the fw/qa harnesses) compiles DUMP in, so that it stays tested. The GATT check
 * (fw/app/test gatt, --expect-dump no) verifies that the default FULL image has no DUMP. */
#ifndef APP_DIAG_DUMP
#define APP_DIAG_DUMP 1
#endif

#ifndef APP_DUMP_WITH_OTP
#define APP_DUMP_WITH_OTP 1          /* 0: OTP region answers APP_DUMP_UNAVAIL */
#endif

#if APP_DIAG_DUMP
/* New request (replaces any running one). Returns the APP_DUMP_* status of the request;
 * the first DUMP_DATA chunk carries it too. */
uint8_t app_dump_request(const uint8_t *buf, uint16_t len);

/* Build the next DUMP_DATA value into out (cap = app_dump_cap(MTU), >= 6 to carry data).
 * Returns its length (>= 5), or 0 if there is nothing to send. An error status is sent
 * once, with no data. Reloads the watchdog. */
uint16_t app_dump_next(uint8_t *out, uint16_t cap);

/* More chunks are pending for the running request. */
bool app_dump_more(void);

/* Stop a running stream (disconnect, SUOTA start). */
void app_dump_cancel(void);
#else
static inline void app_dump_cancel(void) {}
#endif

#endif
