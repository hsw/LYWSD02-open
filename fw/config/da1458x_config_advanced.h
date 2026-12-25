/* LYWSD02-open: advanced build options read by the Dialog SDK 6.0.24 (DA14585 only).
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
/* Zero-initialised retained data: 2372 bytes used in FULL, 2480 in MINIMAL. FULL with the DUMP
 * characteristics and the DEV_DEBUG=1 builds need more. */
#if (APP_DIAG_DUMP && !APP_MINIMAL) || defined (LYWSD02_DEV_DEBUG)
#define CFG_RET_DATA_SIZE           (2816)
#else
#define CFG_RET_DATA_SIZE           (2560)
#endif
/* Retained data that no reset clears: reset-cause mark (8 bytes, app_diag.c) and crash
 * record (12, recovery.c). sdk-edits/03 places it directly below the bootloader's RAM and
 * the stack below it; a multiple of 8 keeps the top of the stack aligned. */
#define CFG_RET_DATA_UNINIT_SIZE    (24)
/* Read by the C start-up file (the array) and by the linker script (the place). */
#define STACK_SIZE                  (0x600)

/* Retain every RAM block. The SDK retains exactly the blocks named here, plus the fourth
 * one, whatever the image has in the others: without one of these lines extended sleep
 * powers that block off, with the code, .bss, heap or stack in it. app/app_diag.c stops the
 * build then. */
#define CFG_RETAIN_RAM_1_BLOCK
#define CFG_RETAIN_RAM_2_BLOCK
#define CFG_RETAIN_RAM_3_BLOCK

/* ---- BLE stack ---- */
/* Bytes of raw TRNG output. Of the 16 seed bytes made from them only 4 reach rand(). */
#define CFG_TRNG                        (1024)
/* CFG_USE_CHACHA20_RAND is off on purpose: the C library's rand() is enough here. Its numbers only
 * spread the adverts by up to 10 ms; there is no pairing, there are no keys, and the address is
 * public. Turn it on before adding any of these. The linker script then needs a section for its
 * state. */
#define CFG_USE_H4TL                    (0)
#define CFG_MAX_TX_PACKET_LENGTH        (251)   /* data length extension, for SUOTA speed */
#define CFG_MAX_RX_PACKET_LENGTH        (251)
#define CFG_LLM_RESOLVING_LIST_MAX      LLM_RESOLVING_LIST_MAX
#define CFG_BLE_DUPLICATE_FILTER_MAX    (10)

/* ---- SUOTA receiver ---- */
/* app/suota_guard.c stops the build if one of these has another value. */
/* 1: the receiver writes to the bank in suota_image_bank, where user_app.c puts our own one
 * whatever the peer asked for. At 0, the default, it would choose the older image, which is
 * the fallback. (Written out although a development build has 1 by default.) */
#define SUOTAR_ALLOW_BANK_SELECTION             (1)
/* 1 (default): no upload of the image that the target bank holds already (same version string
 * and same time stamp) */
#define SUOTAR_DO_NOT_ALLOW_SAME_IMAGE          (1)
/* 1 (default): after a completed image everything but REBOOT gets status 0x19 until the
 * reboot, so that a second session cannot erase the bank that was just validated */
#define SUOTAR_SECURE_LOCK_FEATURE              (1)

/* ---- NVDS defaults ---- */
/* Fallback address, LSB first; the one programmed in OTP at the factory wins. */
#define CFG_NVDS_TAG_BD_ADDRESS         {0x02, 0x00, 0x00, 0xCA, 0xEA, 0x80}
#define CFG_NVDS_TAG_LPCLK_DRIFT        DRIFT_500PPM
/* Channel assessment, off on purpose: the link layer counts bad packets only above the
 * minimum RSSI, a signed value, and +64 dBm is never reached. Only a central can send a channel
 * map update. In a peripheral a lower value, such as -60 in the SDK's examples, would let the
 * link layer change the central's channel map while it waits for its instant, and connection
 * events would be missed. The SDK needs all the values to build. */
#define CFG_NVDS_TAG_BLE_CA_TIMER_DUR   2000
#define CFG_NVDS_TAG_BLE_CRA_TIMER_DUR  6
#define CFG_NVDS_TAG_BLE_CA_MIN_RSSI    0x40
#define CFG_NVDS_TAG_BLE_CA_NB_PKT      100
#define CFG_NVDS_TAG_BLE_CA_NB_BAD_PKT  50

#endif
