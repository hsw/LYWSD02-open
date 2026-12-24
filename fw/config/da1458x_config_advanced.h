/* LYWSD02-open: advanced build options read by the Dialog SDK 6.0.12 (DA14585 only).
 *
 * The file name and the CFG_* names are the SDK's interface; an option that is not
 * listed here is off. What each option does: UM-B-119, "SDK configuration". */
#ifndef LYWSD02_CONFIG_ADVANCED_H
#define LYWSD02_CONFIG_ADVANCED_H

#include "da1458x_stack_config.h"

/* ---- clocks and sleep ---- */
#define CFG_LP_CLK                                  LP_CLK_XTAL32   /* the board has a 32 kHz crystal */
#define CFG_XTAL16M_ADAPTIVE_SETTLING                               /* needs XTAL32 */
#define CFG_USE_DEFAULT_XTAL16M_TRIM_VALUE_IF_NOT_CALIBRATED        /* only if OTP has no trim */
#define CFG_AMB_TEMPERATURE                                         /* -40..+40 C */
#define CFG_MAX_SLEEP_DURATION_PERIODIC_WAKEUP_MS   500             /* with a GTL host: not used here */
#define CFG_MAX_SLEEP_DURATION_EXTERNAL_WAKEUP_MS   600000          /* 10 min */

/* ---- memory ---- */
#define CFG_CODE_LOCATION_EXT               /* booted from the SPI flash into SysRAM */
#define DB_HEAP_SZ                  2048    /* attribute database: two 128-bit services + SUOTA */
#if APP_DIAG_DUMP && !APP_MINIMAL
#define CFG_RET_DATA_SIZE           (2816)  /* FULL with the DUMP characteristics needs more */
#else
#define CFG_RET_DATA_SIZE           (2560)  /* zero-initialised retained data, ~1.9 KB used */
#endif
/* Retained data that no reset clears: reset-cause mark (8 bytes, app_diag.c) and crash
 * record (12, recovery.c). sdk-edits/03 places it below the stack. */
#define CFG_RET_DATA_UNINIT_SIZE    (24)

/* Retain every RAM block. Otherwise the SDK derives the retained blocks from the size of
 * the code alone, and an image whose code ends just below a block boundary would have its
 * .bss and heaps in a block that extended sleep powers off.
 * tools/check_ram_layout.py checks the linked image. */
#define CFG_CUSTOM_SCATTER_FILE
#define CFG_RETAIN_RAM_1_BLOCK
#define CFG_RETAIN_RAM_2_BLOCK
#define CFG_RETAIN_RAM_3_BLOCK

/* ---- BLE stack ---- */
#define CFG_TRNG                        (1024)  /* bytes of TRNG output that seed rand() */
#define CFG_USE_H4TL                    (0)
#define CFG_MAX_TX_PACKET_LENGTH        (251)   /* data length extension, for SUOTA speed */
#define CFG_MAX_RX_PACKET_LENGTH        (251)
#define CFG_LLM_RESOLVING_LIST_MAX      LLM_RESOLVING_LIST_MAX
#define CFG_BLE_DUPLICATE_FILTER_MAX    (10)

/* ---- NVDS defaults ---- */
/* Fallback address, LSB first; the one programmed in OTP at the factory wins. */
#define CFG_NVDS_TAG_BD_ADDRESS         {0x02, 0x00, 0x00, 0xCA, 0xEA, 0x80}
#define CFG_NVDS_TAG_LPCLK_DRIFT        DRIFT_500PPM
/* channel assessment, used by a central only; the SDK needs the values to build */
#define CFG_NVDS_TAG_BLE_CA_TIMER_DUR   2000
#define CFG_NVDS_TAG_BLE_CRA_TIMER_DUR  6
#define CFG_NVDS_TAG_BLE_CA_MIN_RSSI    0x40
#define CFG_NVDS_TAG_BLE_CA_NB_PKT      100
#define CFG_NVDS_TAG_BLE_CA_NB_BAD_PKT  50

#endif
