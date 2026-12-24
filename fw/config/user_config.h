/* LYWSD02-open: BLE parameters the SDK looks up by name: sleep mode, advertising, GAP,
 * connection parameters. Force-included into every C file, like the two
 * da1458x_config_*.h. The variable and field names are the SDK's interface. */
#ifndef LYWSD02_USER_CONFIG_H
#define LYWSD02_USER_CONFIG_H

#include "app_user_config.h"
#include "arch_api.h"
#include "app_default_handlers.h"
#include "app_adv_data.h"
#include "co_bt.h"

/* coin cell: extended sleep, RAM (and the code in it) retained */
static const sleep_state_t app_default_sleep_mode = ARCH_EXT_SLEEP_ON;

/* ---- identity ---- */

/* public address (from OTP), no privacy */
#define USER_CFG_ADDRESS_MODE       APP_CFG_ADDR_PUB
#define USER_CFG_CNTL_PRIV_MODE     APP_CFG_CNTL_PRIV_MODE_NETWORK

/* USER_DEVICE_NAME_AD_LEN: AD length byte, 1 + strlen (user_app.c computes it again) */
#if APP_MINIMAL
#define USER_DEVICE_NAME            "LYWSD02-rec"     /* recovery image, make MINIMAL=1 */
#define USER_DEVICE_NAME_AD_LEN     "\x0C"
#else
#define USER_DEVICE_NAME            "LYWSD02-open"
#define USER_DEVICE_NAME_AD_LEN     "\x0D"
#endif
#define USER_DEVICE_NAME_LEN        (sizeof(USER_DEVICE_NAME) - 1)

/* ---- advertising ---- */

/* Connectable, BTHome service data in the adverts, name in the scan response.
 * FULL: 5 s. The data changes once a minute, so Home Assistant still gets ~12 copies of
 * each value, and a central connects within ~5 s (the host tools scan for 20-30 s or
 * more). Each advert costs a few ms at ~5 mA on 3 channels, so 5 s is ~3 uA on average
 * instead of ~10 uA at 1.5 s (estimate). The recovery window, HOLD and debounce use
 * RECOVERY_ADV_FAST_MS (100 ms); safe mode uses this interval. MINIMAL (only run to prove
 * the rollback and to receive the next image) uses 1.5 s so the tools find it at once.
 * See docs/behaviour.md "Interval choice". */
#if APP_MINIMAL
#define APP_ADV_INTERVAL_MS         1500
#else
#define APP_ADV_INTERVAL_MS         5000
#endif

/* First payload only: the SUOTA service UUID. The application replaces the advertising
 * data at runtime (app_adv_set_payload() in user_app.c). */
#define USER_ADVERTISE_DATA         "\x03" ADV_TYPE_COMPLETE_LIST_16BIT_SERVICE_IDS ADV_UUID_SUOTAR_SERVICE
#define USER_ADVERTISE_DATA_LEN     (sizeof(USER_ADVERTISE_DATA) - 1)
/* 0x09 = Complete Local Name */
#define USER_ADVERTISE_SCAN_RESPONSE_DATA       USER_DEVICE_NAME_AD_LEN "\x09" USER_DEVICE_NAME
#define USER_ADVERTISE_SCAN_RESPONSE_DATA_LEN   (sizeof(USER_ADVERTISE_SCAN_RESPONSE_DATA) - 1)

static const struct advertise_configuration user_adv_conf = {
    .addr_src        = APP_CFG_ADDR_SRC(USER_CFG_ADDRESS_MODE),
    .mode            = GAP_GEN_DISCOVERABLE,
    .channel_map     = ADV_ALL_CHNLS_EN,
    .adv_filt_policy = ADV_ALLOW_SCAN_ANY_CON_ANY,
    /* user_app_adv_start() sets the interval again on every start */
    .intv_min        = MS_TO_BLESLOTS(APP_ADV_INTERVAL_MS),
    .intv_max        = MS_TO_BLESLOTS(APP_ADV_INTERVAL_MS),
    /* the peer of directed advertising, which we never use */
    .peer_addr_type  = 0,
    .peer_addr       = {1, 2, 3, 4, 5, 6},
};

static const struct default_handlers_configuration user_default_hnd_conf = {
    .adv_scenario              = DEF_ADV_FOREVER,
    .advertise_period          = MS_TO_TIMERUNITS(180000),   /* DEF_ADV_WITH_TIMEOUT only */
    .security_request_scenario = DEF_SEC_REQ_NEVER,
};

/* ---- GAP and the link ---- */

static const struct gapm_configuration user_gapm_conf = {
    .role         = GAP_ROLE_PERIPHERAL,
    .addr_type    = APP_CFG_ADDR_TYPE(USER_CFG_ADDRESS_MODE),
    .att_cfg      = GAPM_MASK_ATT_SVC_CHG_EN,   /* Service Changed: stock <-> ours differ */
    /* large packets, for SUOTA and DUMP throughput (no pairing, so no SMP limit) */
    .max_mtu      = 247,
    .max_txoctets = 251,
    .max_txtime   = 2120,                       /* us, for 251 octets at 1 Mbit/s */
    /* Privacy is off, so neither value is used. The IRK is a dummy, not a secret. */
    .renew_dur    = 15000,                      /* 10 ms units */
    .irk          = {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15},
};

/* requested by user_app.c when the central's own choice differs */
static const struct connection_param_configuration user_connection_param_conf = {
    .intv_min   = MS_TO_DOUBLESLOTS(10),
    .intv_max   = MS_TO_DOUBLESLOTS(20),
    .latency    = 0,
    .time_out   = MS_TO_TIMERUNITS(1250),       /* supervision timeout */
    .ce_len_min = MS_TO_DOUBLESLOTS(0),
    .ce_len_max = MS_TO_DOUBLESLOTS(0),
};

/* ---- required by the SDK, not used here ---- */

/* central role: this device never scans or connects */
static const struct central_configuration user_central_conf = {
    .code     = GAPM_CONNECTION_DIRECT,
    .addr_src = APP_CFG_ADDR_SRC(USER_CFG_ADDRESS_MODE),
};

/* pairing */
static const struct security_configuration user_security_conf = {
    .iocap     = GAP_IO_CAP_NO_INPUT_NO_OUTPUT,
    .oob       = GAP_OOB_AUTH_DATA_NOT_PRESENT,
    .auth      = GAP_AUTH_NONE,
    .sec_req   = GAP_NO_SEC,
    .key_size  = KEY_LEN,
    .ikey_dist = GAP_KDIST_NONE,
    .rkey_dist = GAP_KDIST_ENCKEY,
};

#endif
