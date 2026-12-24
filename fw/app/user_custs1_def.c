/* LYWSD02-open CUSTS1 attribute database and custom profile table.
 * Layout and formats: user_custs1_def.h. */
#include <stdint.h>

#include "co_utils.h"
#include "prf_types.h"
#include "attm_db_128.h"
#include "app_prf_types.h"
#include "app_customs.h"
#include "user_custs1_def.h"

#if !APP_MINIMAL
static const att_svc_desc128_t env_svc  = DEF_ENV_SVC_UUID_128;

static const uint8_t ENV_TIME_UUID[ATT_UUID_128_LEN]    = DEF_ENV_TIME_UUID_128;
static const uint8_t ENV_TH_UUID[ATT_UUID_128_LEN]      = DEF_ENV_TH_UUID_128;
static const uint8_t ENV_UNITS_UUID[ATT_UUID_128_LEN]   = DEF_ENV_UNITS_UUID_128;
static const uint8_t ENV_BATT_UUID[ATT_UUID_128_LEN]    = DEF_ENV_BATT_UUID_128;
#endif
static const att_svc_desc128_t ctrl_svc = DEF_CTRL_SVC_UUID_128;
static const uint8_t CTRL_STATUS_UUID[ATT_UUID_128_LEN] = DEF_CTRL_STATUS_UUID_128;
static const uint8_t CTRL_CMD_UUID[ATT_UUID_128_LEN]    = DEF_CTRL_CMD_UUID_128;
static const uint8_t CTRL_DIAG_UUID[ATT_UUID_128_LEN]   = DEF_CTRL_DIAG_UUID_128;
#if APP_DIAG_DUMP
static const uint8_t CTRL_DUMP_REQ_UUID[ATT_UUID_128_LEN]  = DEF_CTRL_DUMP_REQ_UUID_128;
static const uint8_t CTRL_DUMP_DATA_UUID[ATT_UUID_128_LEN] = DEF_CTRL_DUMP_DATA_UUID_128;
#endif
#if APP_EINK_TEST
static const uint8_t CTRL_EINK_UUID[ATT_UUID_128_LEN]   = DEF_CTRL_EINK_UUID_128;
#endif

static const uint16_t att_decl_svc  = ATT_DECL_PRIMARY_SERVICE;
static const uint16_t att_decl_char = ATT_DECL_CHARACTERISTIC;
static const uint16_t att_desc_cfg  = ATT_DESC_CLIENT_CHAR_CFG;

/* first attribute index of each service, terminated by CUSTS1_IDX_NB (custs1.c) */
#if APP_MINIMAL
const uint8_t  custs1_services[]    = { CTRL_IDX_SVC, CUSTS1_IDX_NB };
#else
const uint8_t  custs1_services[]    = { ENV_IDX_SVC, CTRL_IDX_SVC, CUSTS1_IDX_NB };
#endif
const uint8_t  custs1_services_size = ARRAY_LEN(custs1_services) - 1;
const uint16_t custs1_att_max_nb    = CUSTS1_IDX_NB;
/* attm_db_128.c tests attribute i with (db_cfg >> i) on a 32-bit word, for every
 * i < custs1_att_max_nb: undefined from 32 attributes on (22 at most today: FULL + DUMP) */
_Static_assert(CUSTS1_IDX_NB <= 32, "attm_db_128.c handles at most 32 CUSTS1 attributes");

#define RW_PERM  (PERM(RD, ENABLE) | PERM(WR, ENABLE) | PERM(WRITE_REQ, ENABLE) | \
                  PERM(WRITE_COMMAND, ENABLE))

const struct attm_desc_128 custs1_att_db[CUSTS1_IDX_NB] =
{
#if !APP_MINIMAL
    /* ---- Xiaomi environment service (subset) ---- */
    /* service rows: uuid_size is the SERVICE UUID length (attm_svc_create_db_128() sets
     * SVC_UUID_LEN from it), not the size of the 0x2800 declaration UUID; with 16 the
     * stack published only the first two bytes of the 128-bit UUID (0xccb0 / 0x5999) */
    [ENV_IDX_SVC]        = {(uint8_t *)&att_decl_svc, ATT_UUID_128_LEN, PERM(RD, ENABLE),
                            sizeof(env_svc), sizeof(env_svc), (uint8_t *)&env_svc},

    [ENV_IDX_TIME_CHAR]  = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [ENV_IDX_TIME_VAL]   = {ENV_TIME_UUID, ATT_UUID_128_LEN, RW_PERM, DEF_ENV_TIME_LEN, 0, NULL},

    [ENV_IDX_TH_CHAR]    = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [ENV_IDX_TH_VAL]     = {ENV_TH_UUID, ATT_UUID_128_LEN, PERM(RD, ENABLE) | PERM(NTF, ENABLE),
                            DEF_ENV_TH_LEN, 0, NULL},
    [ENV_IDX_TH_NTF_CFG] = {(uint8_t *)&att_desc_cfg, ATT_UUID_16_LEN,
                            PERM(RD, ENABLE) | PERM(WR, ENABLE) | PERM(WRITE_REQ, ENABLE),
                            sizeof(uint16_t), 0, NULL},

    [ENV_IDX_UNITS_CHAR] = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [ENV_IDX_UNITS_VAL]  = {ENV_UNITS_UUID, ATT_UUID_128_LEN, RW_PERM, DEF_ENV_UNITS_LEN, 0, NULL},

    [ENV_IDX_BATT_CHAR]  = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [ENV_IDX_BATT_VAL]   = {ENV_BATT_UUID, ATT_UUID_128_LEN, PERM(RD, ENABLE), DEF_ENV_BATT_LEN, 0, NULL},
#endif

    /* ---- LYWSD02-open control service ---- */
    /* service row: uuid_size = service UUID length (see ENV_IDX_SVC) */
    [CTRL_IDX_SVC]         = {(uint8_t *)&att_decl_svc, ATT_UUID_128_LEN, PERM(RD, ENABLE),
                              sizeof(ctrl_svc), sizeof(ctrl_svc), (uint8_t *)&ctrl_svc},

    [CTRL_IDX_STATUS_CHAR] = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [CTRL_IDX_STATUS_VAL]  = {CTRL_STATUS_UUID, ATT_UUID_128_LEN, PERM(RD, ENABLE),
                              DEF_CTRL_STATUS_LEN, 0, NULL},

    [CTRL_IDX_CMD_CHAR]    = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [CTRL_IDX_CMD_VAL]     = {CTRL_CMD_UUID, ATT_UUID_128_LEN,
                              PERM(WR, ENABLE) | PERM(WRITE_REQ, ENABLE), DEF_CTRL_CMD_LEN, 0, NULL},

    [CTRL_IDX_DIAG_CHAR]   = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [CTRL_IDX_DIAG_VAL]    = {CTRL_DIAG_UUID, ATT_UUID_128_LEN, PERM(RD, ENABLE),
                              DEF_CTRL_DIAG_LEN, 0, NULL},

#if APP_DIAG_DUMP
    [CTRL_IDX_DUMP_REQ_CHAR] = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [CTRL_IDX_DUMP_REQ_VAL]  = {CTRL_DUMP_REQ_UUID, ATT_UUID_128_LEN,
                                PERM(WR, ENABLE) | PERM(WRITE_REQ, ENABLE), DEF_CTRL_DUMP_REQ_LEN, 0, NULL},

    /* read indication (RI): the stack asks the app for the value, nothing is stored */
    [CTRL_IDX_DUMP_DATA_CHAR] = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [CTRL_IDX_DUMP_DATA_VAL]  = {CTRL_DUMP_DATA_UUID, ATT_UUID_128_LEN, PERM(RD, ENABLE) | PERM(NTF, ENABLE),
                                 PERM(RI, ENABLE) | DEF_CTRL_DUMP_DATA_LEN, 0, NULL},
    [CTRL_IDX_DUMP_DATA_NTF_CFG] = {(uint8_t *)&att_desc_cfg, ATT_UUID_16_LEN,
                                    PERM(RD, ENABLE) | PERM(WR, ENABLE) | PERM(WRITE_REQ, ENABLE),
                                    sizeof(uint16_t), 0, NULL},
#endif

#if APP_EINK_TEST
    /* test images only: one raw e-ink job per write, status on read (app_logic.h) */
    [CTRL_IDX_EINK_CHAR] = {(uint8_t *)&att_decl_char, ATT_UUID_16_LEN, PERM(RD, ENABLE), 0, 0, NULL},
    [CTRL_IDX_EINK_VAL]  = {CTRL_EINK_UUID, ATT_UUID_128_LEN,
                            PERM(RD, ENABLE) | PERM(WR, ENABLE) | PERM(WRITE_REQ, ENABLE),
                            DEF_CTRL_EINK_LEN, 0, NULL},
#endif
};

/* Custom profile table (user_custs_config.h), as in the SDK ble_app_peripheral. */
const struct cust_prf_func_callbacks cust_prf_funcs[] =
{
    {   TASK_ID_CUSTS1,
        custs1_att_db,
        CUSTS1_IDX_NB,
        app_custs1_create_db, NULL,
        NULL, app_gatt_validate_write,
    },
    {TASK_ID_INVALID, NULL, 0, NULL, NULL, NULL, NULL},   /* must be last */
};
