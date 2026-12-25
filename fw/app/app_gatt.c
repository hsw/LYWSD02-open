/* LYWSD02-open GATT layer on top of the SDK custom profile CUSTS1.
 * Database: user_custs1_def.c/.h. Values are stored in the attribute database and
 * refreshed by the application (clock: at the connection and every APP_CONN_TICK_MS while
 * connected, so a read is at most ~1 s stale; units: with the clock, if they changed;
 * readings: after every measurement). */
#include <string.h>

#include "rwip_config.h"
#include "ke_msg.h"
#include "prf.h"
#include "app.h"
#include "app_easy_timer.h"
#include "arch_console.h"
#include "custs1_task.h"
#include "rwble_hl_error.h"

#include "lywsd02_app.h"
#include "app_logic.h"
#include "boot_guard.h"
#include "app_diag.h"
#include "user_custs1_def.h"
#include "app_dump.h"
#include "recovery.h"
#include "gattc.h"

#define CMD_ROLLBACK      "ROLLBACK"
#define CMD_REBOOT        "REBOOT"
#define CMD_HOLD          "HOLD"
#define CMD_RESUME        "RESUME"
#define RESET_DELAY_TICKS 50u      /* 500 ms: let the write response go out first */

/* Test images only (make RECOVERY_TEST=1): CONTROL "FAULT" hangs the CPU with interrupts
 * off 500 ms after the write response; the watchdog NMI then resets the chip exactly like
 * after a HardFault, and the reset counts for the crash counter (safe mode after 3). */
#ifndef APP_RECOVERY_TEST
#define APP_RECOVERY_TEST 0
#endif
#if APP_RECOVERY_TEST
#define CMD_FAULT         "FAULT"
static uint8_t   fault_pending __SECTION_ZERO("retention_mem_area0");
#endif

static uint8_t   db_ready      __SECTION_ZERO("retention_mem_area0");
static uint8_t   reset_pending __SECTION_ZERO("retention_mem_area0");
static timer_hnd reset_timer   __SECTION_ZERO("retention_mem_area0");
#if APP_DIAG_DUMP
/* DUMP_DATA: notifications enabled by the client, a notification in flight, and the
 * value served to reads (read indication) */
static uint8_t   dump_ntf      __SECTION_ZERO("retention_mem_area0");
static uint8_t   dump_inflight __SECTION_ZERO("retention_mem_area0");
static uint16_t  dump_len      __SECTION_ZERO("retention_mem_area0");
static uint8_t   dump_val[APP_DUMP_VAL_MAX] __SECTION_ZERO("retention_mem_area0");
#endif

/* ---- database helpers ------------------------------------------------------------- */

static void db_set(uint16_t att_idx, const uint8_t *val, uint16_t len)
{
    struct custs1_val_set_req *req;

    if (!db_ready)
        return;
    req = KE_MSG_ALLOC_DYN(CUSTS1_VAL_SET_REQ, prf_get_task_from_id(TASK_ID_CUSTS1),
                           TASK_APP, custs1_val_set_req, len);
    req->conidx = app_conn_idx();
    req->handle = att_idx;
    req->length = len;
    memcpy(req->value, val, len);
    ke_msg_send(req);
}

static void notify(uint16_t att_idx, const uint8_t *val, uint16_t len)
{
    struct custs1_val_ntf_ind_req *req;

    /* custs1 checks the client configuration itself and skips if not enabled */
    req = KE_MSG_ALLOC_DYN(CUSTS1_VAL_NTF_REQ, prf_get_task_from_id(TASK_ID_CUSTS1),
                           TASK_APP, custs1_val_ntf_ind_req, len);
    req->conidx = app_conn_idx();
    req->notification = true;
    req->handle = att_idx;
    req->length = len;
    memcpy(req->value, val, len);
    ke_msg_send(req);
}

#if !APP_MINIMAL
static void th_notify(const uint8_t *val, uint16_t len)
{
    notify(ENV_IDX_TH_VAL, val, len);
}

static uint8_t units_val;       /* the units value sent last; .bss, all RAM is retained */

static void update_units(const app_snapshot_t *s)
{
    units_val = app_units_encode(s->fahrenheit);
    db_set(ENV_IDX_UNITS_VAL, &units_val, 1);
}

static void update_time(const app_snapshot_t *s)
{
    uint8_t v[APP_TIME_PAYLOAD_LEN];
    app_time_encode(s->utc, s->tz_hours, v);
    db_set(ENV_IDX_TIME_VAL, v, sizeof(v));
    /* an RTC that did not answer at boot: the settings came with this read */
    if (app_units_encode(s->fahrenheit) != units_val)
        update_units(s);
}

static void update_readings(const app_snapshot_t *s, bool notify)
{
    uint8_t th[APP_TH_PAYLOAD_LEN];

    /* no valid reading yet: 0 degC / 0 % (stock has no "invalid" encoding) */
    app_th_encode((int16_t)(s->th_valid ? s->t_centi_c : 0), s->th_valid ? s->rh_pct : 0, th);
    db_set(ENV_IDX_TH_VAL, th, sizeof(th));
    update_units(s);
    db_set(ENV_IDX_BATT_VAL, &s->batt_pct, 1);
    if (notify && db_ready && app_is_connected() && s->th_valid)
        th_notify(th, sizeof(th));
}
#endif

#if APP_DIAG_DUMP
/* ---- memory dump --------------------------------------------------------------------- */

static uint16_t dump_cap(void)
{
    return app_dump_cap(app_is_connected() ? gattc_get_mtu(app_conn_idx()) : 23u);
}

/* Send the next DUMP_DATA chunk as a notification (one in flight at a time; the next
 * one goes out on CUSTS1_VAL_NTF_CFM). */
static void dump_pump(void)
{
    if (dump_inflight || !dump_ntf || !app_is_connected() || !app_dump_more())
        return;
    dump_len = app_dump_next(dump_val, dump_cap());
    if (dump_len == 0)
        return;
    dump_inflight = 1;
    notify(CTRL_IDX_DUMP_DATA_VAL, dump_val, dump_len);
}

static void dump_start(const uint8_t *req, uint16_t len)
{
    (void)app_dump_request(req, len);
    if (dump_ntf) {
        dump_pump();
    } else {
        /* read mode: one chunk per request, served by DUMP_DATA reads */
        dump_len = app_dump_next(dump_val, dump_cap());
        app_dump_cancel();
    }
}

#endif

void app_gatt_dump_reset(void)
{
#if APP_DIAG_DUMP
    app_dump_cancel();
    dump_ntf = 0;
    dump_inflight = 0;
#endif
}

/* ---- public ------------------------------------------------------------------------ */

_Static_assert(DEF_CTRL_DIAG_LEN == APP_DIAG_LEN, "DIAG attribute length = DIAG format length");

static void update_diag(void)
{
    uint8_t d[APP_DIAG_LEN];
    app_diag_get(d);
    db_set(CTRL_IDX_DIAG_VAL, d, sizeof(d));
}

void app_gatt_db_ready(void)
{
    app_snapshot_t s;

    db_ready = 1;
    reset_pending = 0;
    reset_timer = EASY_TIMER_INVALID_TIMER;
#if APP_DIAG_DUMP
    dump_val[0] = APP_DUMP_NONE;
    dump_len = APP_DUMP_HDR_LEN;
#endif
#if !APP_MINIMAL
    app_main_snapshot(&s);
    update_time(&s);
    update_readings(&s, false);
#else
    (void)s;
#endif
    app_gatt_update_boot_status();
    update_diag();
#if APP_EINK_TEST
    app_gatt_update_eink_test();
#endif
}

void app_gatt_update_readings(void)
{
#if !APP_MINIMAL
    app_snapshot_t s;
    if (!db_ready)
        return;
    app_main_snapshot(&s);
    update_readings(&s, true);
#endif
    update_diag();
}

void app_gatt_update_diag(void)
{
    update_diag();
}

void app_gatt_update_boot_status(void)
{
    uint8_t st[BOOT_GUARD_STATUS_LEN];
    boot_guard_status(st);
    db_set(CTRL_IDX_STATUS_VAL, st, sizeof(st));
    update_diag();
}

#if !APP_MINIMAL
void app_gatt_update_time(void)
{
    app_snapshot_t s;
    app_main_snapshot(&s);
    update_time(&s);
}

void app_gatt_conn_tick(void)
{
    app_snapshot_t s;
    uint8_t th[APP_TH_PAYLOAD_LEN];

    app_main_snapshot(&s);
    update_time(&s);
    if (s.th_valid) {
        app_th_encode(s.t_centi_c, s.rh_pct, th);
        th_notify(th, sizeof(th));
    }
}
#endif

#if APP_EINK_TEST
/* EINK_TEST rejections, application error range next to recovery.h's 0x81 */
#define EINK_ATT_ERR_BUSY      0x82u   /* an e-ink job is running: retry later */
#define EINK_ATT_ERR_NOT_READY 0x83u   /* peripherals not started / panel not driven */

void app_gatt_update_eink_test(void)
{
    uint8_t v[APP_EINK_VALUE_MAX];
    uint16_t n = app_main_eink_test_value(v);
    db_set(CTRL_IDX_EINK_VAL, v, n);
}

static uint8_t eink_test_write(const uint8_t *value, uint16_t size)
{
    switch (app_main_eink_test_write(value, size)) {
    case APP_EINK_W_OK:        return ATT_ERR_NO_ERROR;
    case APP_EINK_W_LEN:       return ATT_ERR_INVALID_ATTRIBUTE_VAL_LEN;
    case APP_EINK_W_BUSY:      return EINK_ATT_ERR_BUSY;
    case APP_EINK_W_NOT_READY: return EINK_ATT_ERR_NOT_READY;
    default:                   return ATT_ERR_APP_ERROR;
    }
}
#endif

#if APP_RECOVERY_TEST
static void fault_timer_cb(void)
{
    arch_printf("FAULT requested over GATT: hanging until the watchdog fires\r\n");
    __disable_irq();
    for (;;) {
    }
}
#endif

static void reset_timer_cb(void)
{
    reset_timer = EASY_TIMER_INVALID_TIMER;
    arch_printf("reset requested over GATT\r\n");
    boot_guard_reset();
}

/* Runs inside the custs1 task before the value is stored and the write is answered:
 * a non-zero ATT error rejects the write. */
uint8_t app_gatt_validate_write(uint16_t att_idx, uint16_t offset, uint16_t size,
                                uint8_t *value)
{
#if !APP_MINIMAL
    uint32_t utc;
    int8_t tz = 0;
    bool tz_present, f;
#endif

    if (offset != 0)
        return ATT_ERR_INVALID_ATTRIBUTE_VAL_LEN;

    switch (att_idx) {
#if !APP_MINIMAL
    case ENV_IDX_TIME_VAL:
        if (size != 4 && size != APP_TIME_PAYLOAD_LEN)
            return ATT_ERR_INVALID_ATTRIBUTE_VAL_LEN;
        if (!app_main_ready())
            return ATT_ERR_APP_ERROR;      /* RTC not initialised yet (first seconds) */
        /* the RTC is written here, so that the answer says if it took the time */
        if (!app_time_decode(value, size, &utc, &tz, &tz_present) ||
            app_main_set_time(utc, tz_present, tz) != 0)
            return ATT_ERR_APP_ERROR;
        return ATT_ERR_NO_ERROR;
    case ENV_IDX_UNITS_VAL:
        if (size != 1)
            return ATT_ERR_INVALID_ATTRIBUTE_VAL_LEN;
        if (!app_main_ready())
            return ATT_ERR_APP_ERROR;
        if (!app_units_decode(value[0], &f) || app_main_set_units(f) != 0)
            return ATT_ERR_APP_ERROR;
        return ATT_ERR_NO_ERROR;
#endif
#if APP_DIAG_DUMP
    case CTRL_IDX_DUMP_REQ_VAL:
        return size == APP_DUMP_REQ_LEN ? ATT_ERR_NO_ERROR : ATT_ERR_INVALID_ATTRIBUTE_VAL_LEN;
#endif
#if APP_EINK_TEST
    case CTRL_IDX_EINK_VAL:
        /* the job starts here (first step = reset/PON, well under 1 ms of bus traffic),
         * so a second write is answered "busy" until this one has finished */
        return eink_test_write(value, size);
#endif
    case CTRL_IDX_CMD_VAL:
        if (size == sizeof(CMD_ROLLBACK) - 1 &&
            memcmp(value, CMD_ROLLBACK, sizeof(CMD_ROLLBACK) - 1) == 0) {
            int rc;
            if (!boot_guard_can_rollback())
                return ATT_ERR_APP_ERROR;
            rc = boot_guard_rollback();   /* CRC check of the other bank + invalidate us */
            arch_printf("GATT rollback: %d\r\n", rc);
            if (rc != 0)
                return ATT_ERR_APP_ERROR;
            reset_pending = 1;
            return ATT_ERR_NO_ERROR;
        }
        if (size == sizeof(CMD_REBOOT) - 1 &&
            memcmp(value, CMD_REBOOT, sizeof(CMD_REBOOT) - 1) == 0) {
            /* A deliberate reset is not a failed boot: confirm this boot first. This
             * holds in window, held and safe mode too, although the peripherals may never
             * have run in this boot: an operator connected and wrote a command, which
             * proves the recovery path (BLE + vendor service) of this image; that path is
             * what the survived mark vouches for. The peripheral path is covered by the
             * crash counter instead. Not confirming would make three operator REBOOTs
             * from a held session an automatic rollback, which is what ROLLBACK is for.
             * The reset is marked as software, so the crash counter neither counts nor
             * clears it (safe mode survives a REBOOT; RESUME leaves it). */
            boot_guard_survived();
            reset_pending = 1;
            return ATT_ERR_NO_ERROR;
        }
        if (size == sizeof(CMD_HOLD) - 1 &&
            memcmp(value, CMD_HOLD, sizeof(CMD_HOLD) - 1) == 0) {
            /* keep the peripherals off while this client stays connected (+ debounce);
             * only while the recovery window is open: RC_ATT_ERR_WINDOW_CLOSED (0x81) */
            return recovery_hold();
        }
        if (size == sizeof(CMD_RESUME) - 1 &&
            memcmp(value, CMD_RESUME, sizeof(CMD_RESUME) - 1) == 0) {
            /* clear the crash counter; leave window/held/safe mode, peripherals start */
            return recovery_resume();
        }
#if APP_RECOVERY_TEST
        if (size == sizeof(CMD_FAULT) - 1 &&
            memcmp(value, CMD_FAULT, sizeof(CMD_FAULT) - 1) == 0) {
            fault_pending = 1;
            return ATT_ERR_NO_ERROR;
        }
#endif
        return ATT_ERR_APP_ERROR;
    default:
        return ATT_ERR_NO_ERROR;
    }
}

/* An accepted write, after the value was stored. Clock and units are already set
 * (app_gatt_validate_write): only refresh the values here. */
static void on_write(struct custs1_val_write_ind const *w)
{
#if !APP_MINIMAL
    app_snapshot_t s;
#endif

    switch (w->handle) {
#if APP_DIAG_DUMP
    case CTRL_IDX_DUMP_REQ_VAL:
        dump_start(w->value, w->length);
        break;
    case CTRL_IDX_DUMP_DATA_NTF_CFG:
        dump_ntf = (w->length >= 1 && (w->value[0] & PRF_CLI_START_NTF)) ? 1u : 0u;
        if (!dump_ntf)
            app_dump_cancel();
        break;
#endif
#if !APP_MINIMAL
    case ENV_IDX_TIME_VAL:
        app_gatt_update_time();   /* also restores a 5-byte value after a 4-byte write */
        break;
    case ENV_IDX_UNITS_VAL:
        app_main_snapshot(&s);
        update_readings(&s, false);   /* normalises 0x00 to 0xFF */
        break;
#endif
#if APP_EINK_TEST
    case CTRL_IDX_EINK_VAL:
        app_gatt_update_eink_test();   /* the stored value is the job: show the status */
        break;
#endif
    case CTRL_IDX_CMD_VAL:
        if (reset_pending && reset_timer == EASY_TIMER_INVALID_TIMER)
            reset_timer = app_easy_timer(RESET_DELAY_TICKS, reset_timer_cb);
#if APP_RECOVERY_TEST
        if (fault_pending && reset_timer == EASY_TIMER_INVALID_TIMER)
            reset_timer = app_easy_timer(RESET_DELAY_TICKS, fault_timer_cb);
#endif
        break;
    default:
        break;
    }
}

void app_gatt_handle_msg(uint16_t msgid, void const *param, uint16_t dest_id,
                         uint16_t src_id)
{
    (void)dest_id;

    switch (msgid) {
    case CUSTS1_VAL_WRITE_IND:
        on_write((struct custs1_val_write_ind const *)param);
        break;

    case CUSTS1_VALUE_REQ_IND: {
        /* only DUMP_DATA uses a read indication (PERM RI) */
        struct custs1_value_req_ind const *ind = (struct custs1_value_req_ind const *)param;
        struct custs1_value_req_rsp *rsp;
#if APP_DIAG_DUMP
        bool dump = ind->att_idx == CTRL_IDX_DUMP_DATA_VAL;
        uint16_t len = dump ? dump_len : 0u;
        uint16_t cap = dump_cap();

        if (len > cap)
            len = cap;          /* a single Read Response, never a blob read */
#else
        bool dump = false;
        uint16_t len = 0;
#endif
        rsp = KE_MSG_ALLOC_DYN(CUSTS1_VALUE_REQ_RSP, src_id, TASK_APP, custs1_value_req_rsp,
                               len);
        rsp->conidx = ind->conidx;
        rsp->att_idx = ind->att_idx;
        rsp->length = len;
        rsp->status = dump ? ATT_ERR_NO_ERROR : ATT_ERR_APP_ERROR;
#if APP_DIAG_DUMP
        if (len)
            memcpy(rsp->value, dump_val, len);
#endif
        ke_msg_send(rsp);
        break;
    }

#if APP_DIAG_DUMP
    case CUSTS1_VAL_NTF_CFM: {
        struct custs1_val_ntf_cfm const *cfm = (struct custs1_val_ntf_cfm const *)param;
        if (cfm->handle == CTRL_IDX_DUMP_DATA_VAL) {
            dump_inflight = 0;
            dump_pump();
        }
        break;
    }
#endif

    case CUSTS1_ATT_INFO_REQ: {
        /* Prepared (long) writes are not supported. att_filter.c refuses them before the
         * stack asks here; this answer has to stay an error all the same: success would
         * allow a write with an offset, which the SDK's custs1_task.c answers with a fatal
         * assert, a watchdog reset. */
        struct custs1_att_info_req const *req = (struct custs1_att_info_req const *)param;
        struct custs1_att_info_rsp *rsp = KE_MSG_ALLOC(CUSTS1_ATT_INFO_RSP, src_id, TASK_APP,
                                                       custs1_att_info_rsp);
        rsp->conidx = req->conidx;
        rsp->att_idx = req->att_idx;
        rsp->length = 0;
        rsp->status = ATT_ERR_REQUEST_NOT_SUPPORTED;
        ke_msg_send(rsp);
        break;
    }

    default:
        break;
    }
}
