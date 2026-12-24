/* LYWSD02-open GATT database for the SDK custom profile CUSTS1 (custs1 is the SDK
 * mechanism used by ble_app_peripheral). Two primary services:
 *
 *  1. Xiaomi environment service ebe0ccb0-7a0a-4b0c-8a1a-6ff2997da3a6 (subset of the
 *     stock firmware, see docs/ble-api.md), so lywsd02_time / h4 lywsd02 keep working:
 *       ebe0ccb7 clock   read/write/wwr  5 B: uint32 LE Unix UTC + int8 tz hours
 *       ebe0ccc1 T/RH    read/notify     3 B: int16 LE 0.01 degC + uint8 %RH
 *       ebe0ccbe units   read/write/wwr  1 B: 0xFF = degC, 0x01 = degF
 *       ebe0ccc4 battery read            1 B: percent
 *     (FULL build only; the MINIMAL build has only the control service)
 *  2. "LYWSD02-open control" 6e440001-572f-4b2f-aa76-156672495999:
 *       6e440002 BOOT_STATUS read        34 B (boot_guard.h)
 *       6e440003 CONTROL     write (rsp) "ROLLBACK" / "REBOOT" / "HOLD" / "RESUME"
 *       6e440004 DIAG        read        34 B, format 4 (app_logic.h app_diag_encode);
 *                                        > MTU 23 - 1: long read (Read Blob), as BOOT_STATUS
 *       6e440005 DUMP_REQ    write (rsp) 7 B (app_dump.h)  } MINIMAL and DIAG_DUMP=1
 *                                                         } builds only (no auth)
 *       6e440006 DUMP_DATA   read/notify up to 240 B (app_dump.h); read indication,
 *                                        the value is not stored in the database
 *       6e440007 EINK_TEST   read/write (rsp) 37 B job / 10 B status (app_logic.h);
 *                                        make EINK_TEST=1 test images only
 * No pairing or encryption. UUID byte arrays are little endian. */
#ifndef USER_CUSTS1_DEF_H
#define USER_CUSTS1_DEF_H

#include "attm_db_128.h"
#include "lywsd02_app.h"
#include "app_dump.h"           /* APP_DIAG_DUMP */

#define XIAOMI_UUID_128(b12)  {0xa6, 0xa3, 0x7d, 0x99, 0xf2, 0x6f, 0x1a, 0x8a, \
                               0x0c, 0x4b, 0x0a, 0x7a, (b12), 0xcc, 0xe0, 0xeb}
#define CTRL_UUID_128(b12)    {0x99, 0x59, 0x49, 0x72, 0x66, 0x15, 0x76, 0xaa, \
                               0x2f, 0x4b, 0x2f, 0x57, (b12), 0x00, 0x44, 0x6e}

#define DEF_ENV_SVC_UUID_128       XIAOMI_UUID_128(0xb0)
#define DEF_ENV_TIME_UUID_128      XIAOMI_UUID_128(0xb7)
#define DEF_ENV_TH_UUID_128        XIAOMI_UUID_128(0xc1)
#define DEF_ENV_UNITS_UUID_128     XIAOMI_UUID_128(0xbe)
#define DEF_ENV_BATT_UUID_128      XIAOMI_UUID_128(0xc4)

#define DEF_CTRL_SVC_UUID_128      CTRL_UUID_128(0x01)
#define DEF_CTRL_STATUS_UUID_128   CTRL_UUID_128(0x02)
#define DEF_CTRL_CMD_UUID_128      CTRL_UUID_128(0x03)
#define DEF_CTRL_DIAG_UUID_128     CTRL_UUID_128(0x04)
#define DEF_CTRL_DUMP_REQ_UUID_128 CTRL_UUID_128(0x05)
#define DEF_CTRL_DUMP_DATA_UUID_128 CTRL_UUID_128(0x06)
#define DEF_CTRL_EINK_UUID_128     CTRL_UUID_128(0x07)

#define DEF_ENV_TIME_LEN       5
#define DEF_ENV_TH_LEN         3
#define DEF_ENV_UNITS_LEN      1
#define DEF_ENV_BATT_LEN       1
#define DEF_CTRL_STATUS_LEN    34
#define DEF_CTRL_CMD_LEN       8
#define DEF_CTRL_DIAG_LEN      34   /* APP_DIAG_LEN */
#define DEF_CTRL_DUMP_REQ_LEN  7
#define DEF_CTRL_DUMP_DATA_LEN 240
#define DEF_CTRL_EINK_LEN      37   /* APP_EINK_REQ_MAX */

enum
{
#if !APP_MINIMAL
    ENV_IDX_SVC = 0,

    ENV_IDX_TIME_CHAR,
    ENV_IDX_TIME_VAL,

    ENV_IDX_TH_CHAR,
    ENV_IDX_TH_VAL,
    ENV_IDX_TH_NTF_CFG,

    ENV_IDX_UNITS_CHAR,
    ENV_IDX_UNITS_VAL,

    ENV_IDX_BATT_CHAR,
    ENV_IDX_BATT_VAL,
#endif

    CTRL_IDX_SVC,

    CTRL_IDX_STATUS_CHAR,
    CTRL_IDX_STATUS_VAL,

    CTRL_IDX_CMD_CHAR,
    CTRL_IDX_CMD_VAL,

    CTRL_IDX_DIAG_CHAR,
    CTRL_IDX_DIAG_VAL,

#if APP_DIAG_DUMP
    CTRL_IDX_DUMP_REQ_CHAR,
    CTRL_IDX_DUMP_REQ_VAL,

    CTRL_IDX_DUMP_DATA_CHAR,
    CTRL_IDX_DUMP_DATA_VAL,
    CTRL_IDX_DUMP_DATA_NTF_CFG,
#endif

#if APP_EINK_TEST
    CTRL_IDX_EINK_CHAR,
    CTRL_IDX_EINK_VAL,
#endif

    CUSTS1_IDX_NB
};

/* Write validation hook (cust_prf_funcs[].value_wr_validation_func), app_gatt.c:
 * runs before the value is stored and the write is acknowledged. */
uint8_t app_gatt_validate_write(uint16_t att_idx, uint16_t offset, uint16_t size,
                                uint8_t *value);

#endif
