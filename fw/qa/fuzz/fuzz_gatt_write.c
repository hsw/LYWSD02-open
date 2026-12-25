/* Fuzz harness: GATT write path of fw/app/app_gatt.c, compiled unmodified against the
 * host SDK stubs in fw/qa/stubs.
 *
 * Each input is a sequence of ATT writes (att_idx, offset, length, bytes). Every write
 * goes through app_gatt_validate_write() exactly like custs1_task.c does; an accepted
 * write is delivered as CUSTS1_VAL_WRITE_IND with a heap buffer of exactly `length`
 * value bytes (ASan catches any read past it). Invariants:
 *   G1  a good clock write has 4/5 bytes, an epoch in 2000..2099 and a valid tz;
 *   G2  a good units write is 1 byte of 0x00 / 0x01 / 0xFF;
 *   G3  ROLLBACK runs boot_guard_rollback() only for the exact 8-byte command and only
 *       if boot_guard_can_rollback(); REBOOT only for the exact 6-byte command;
 *       HOLD / RESUME reach recovery_hold() / recovery_resume() only for the exact
 *       4- / 6-byte commands, and a refused HOLD is answered with its error;
 *       anything else on CONTROL is rejected and has no side effect;
 *   G4  a reset is scheduled only after an accepted ROLLBACK / REBOOT;
 *   G5  writes with offset != 0 are rejected; other attributes are accepted unchanged.
 *   G6  clock and units writes are rejected until app_main_ready();
 *   G7  a good clock / units write calls its app_main_set_*() once, with the values sent,
 *       in app_gatt_validate_write(): accepted if that returns 0, else answered with
 *       0x80. Any other write, and the write indication, never call them.
 *   G8  a bad clock / units write is answered with 0x0D for an offset or a wrong length
 *       (also before app_main_ready()), with 0x80 for a bad value or if not ready;
 *   D1  (when app_dump.h exists) DUMP_REQ requests accepted by app_dump_parse() lie
 *       inside their region (no wrap), a DUMP_DATA value never exceeds min(MTU-3, 240)
 *       and the dump buffer is never overrun (app_dump.c's hardware reads are modelled
 *       here with the real app_dump_parse() / app_dump_chunk_len() / app_dump_cap());
 *       a DUMP_DATA read or notify carries exactly the bytes the model produced.
 *   A1  an attribute info request, which the stack sends for a prepared write, gets exactly
 *       one answer, for the same attribute, and never success: after a success any peer could
 *       reach a fatal assert in the SDK's custs1_task.c with an offset.
 * Plus ASan/UBSan on every kernel message the layer allocates. */
#include "fuzz_common.h"
#include "sdk_stub.h"
#include "app_logic.h"
#include "lywsd02_app.h"
#include "boot_guard.h"
#include "app_diag.h"
#include "user_custs1_def.h"
#if __has_include("app_dump.h")
#define QA_HAVE_DUMP 1
#include "app_dump.h"
#endif

/* ---- stub state ---------------------------------------------------------------------- */
static struct {
    bool can_rollback;
    bool ready;              /* app_main_ready(): peripherals initialised */
    int rollback_rc;
    int set_rc;              /* app_main_set_time() / app_main_set_units() result */
    uint8_t hold_rc;         /* recovery_hold() answer: 0 or 0x81 (window closed) */
    unsigned rollback_calls, survived_calls, reset_calls, set_time_calls, set_units_calls;
    unsigned hold_calls, resume_calls;
    unsigned timers, live_msgs;
    unsigned info_answers;
    const struct custs1_att_info_rsp *info_rsp;      /* allocated, not sent yet */
    uint16_t info_att;
    timer_callback timer_cb;
    uint32_t last_utc;
    bool last_tz_present;
    int8_t last_tz;
    bool last_f;
} st;

void *qa_ke_msg_alloc(ke_msg_id_t id, ke_task_id_t dest, ke_task_id_t src, size_t size)
{
    void *p = malloc(size);
    (void)dest;
    (void)src;
    QA_CHECK(p != NULL, "oom");
    memset(p, 0xCD, size);
    st.live_msgs++;
    if (id == CUSTS1_ATT_INFO_RSP)
        st.info_rsp = p;
    return p;
}

void ke_msg_send(void const *param)
{
    st.live_msgs--;
    if (param == st.info_rsp) {
        QA_CHECK(st.info_rsp->status != ATT_ERR_NO_ERROR && st.info_rsp->att_idx == st.info_att,
                 "A1 info request for att %u answered 0x%02x for att %u", st.info_att,
                 st.info_rsp->status, st.info_rsp->att_idx);
        st.info_answers++;
        st.info_rsp = NULL;
    }
    free((void *)param);
}

ke_task_id_t prf_get_task_from_id(uint16_t id) { return id; }

timer_hnd app_easy_timer(uint32_t delay, timer_callback fn)
{
    (void)delay;
    st.timers++;
    st.timer_cb = fn;
    return 1;
}

void app_easy_timer_cancel(timer_hnd h) { (void)h; }
int arch_printf(const char *fmt, ...) { (void)fmt; return 0; }

uint8_t app_conn_idx(void) { return 0; }
bool app_is_connected(void) { return true; }
bool app_main_ready(void) { return st.ready; }
void app_diag_get(uint8_t out[APP_DIAG_LEN]) { memset(out, 0, APP_DIAG_LEN); }

void app_main_snapshot(app_snapshot_t *s)
{
    memset(s, 0, sizeof(*s));
    s->utc = APP_EPOCH_MIN;
    s->rtc_ok = true;
    s->time_valid = true;
}

int app_main_set_time(uint32_t utc, bool tz_present, int8_t tz_hours)
{
    st.set_time_calls++;
    st.last_utc = utc;
    st.last_tz_present = tz_present;
    st.last_tz = tz_hours;
    return st.set_rc;
}

int app_main_set_units(bool fahrenheit)
{
    st.set_units_calls++;
    st.last_f = fahrenheit;
    return st.set_rc;
}

bool boot_guard_can_rollback(void) { return st.can_rollback; }
int boot_guard_rollback(void) { st.rollback_calls++; return st.rollback_rc; }
void boot_guard_survived(void) { st.survived_calls++; }
void boot_guard_reset(void) { st.reset_calls++; }
void boot_guard_status(uint8_t out[BOOT_GUARD_STATUS_LEN]) { memset(out, 0, BOOT_GUARD_STATUS_LEN); }
uint8_t recovery_hold(void) { st.hold_calls++; return st.hold_rc; }
uint8_t recovery_resume(void) { st.resume_calls++; return 0; }

#ifdef QA_HAVE_DUMP
/* ---- app_dump.c model (the real file reads ROM/OTP/registers by address) ------------- */
static const uint32_t dump_region_size[APP_DUMP_NREGIONS] = {
    APP_DUMP_FLASH_SIZE, APP_DUMP_ROM_SIZE, APP_DUMP_OTP_SIZE, 20u * APP_DUMP_REG_REC
};
static struct {
    app_dump_req_t req;
    uint32_t pos;
    uint8_t status, pend;
    uint16_t mtu;
    unsigned requests;
} dm;

uint16_t gattc_get_mtu(uint8_t conidx) { (void)conidx; return dm.mtu; }

uint8_t app_dump_request(const uint8_t *buf, uint16_t len)
{
    dm.status = app_dump_parse(buf, len, dump_region_size, &dm.req);
    if (dm.status == APP_DUMP_OK)
        QA_CHECK(dm.req.region < APP_DUMP_NREGIONS && dm.req.length > 0u &&
                 dm.req.offset < dump_region_size[dm.req.region] &&
                 dm.req.length <= dump_region_size[dm.req.region] - dm.req.offset,
                 "D1 dump request region %u off 0x%x len %u accepted", dm.req.region,
                 (unsigned)dm.req.offset, dm.req.length);
    dm.pos = 0;
    dm.pend = 1;
    dm.requests++;
    return dm.status;
}

bool app_dump_more(void) { return dm.pend != 0; }
void app_dump_cancel(void) { dm.pend = 0; }

uint16_t app_dump_next(uint8_t *out, uint16_t cap)
{
    uint16_t n, i;
    uint8_t stt = dm.status;
    QA_CHECK(cap <= APP_DUMP_VAL_MAX, "D1 cap %u > %u", cap, APP_DUMP_VAL_MAX);
    if (!dm.pend || cap < APP_DUMP_HDR_LEN)
        return 0;
    n = (stt == APP_DUMP_OK) ? app_dump_chunk_len(dm.req.length - dm.pos, cap) : 0u;
    QA_CHECK(n + APP_DUMP_HDR_LEN <= cap || n == 0u, "D1 chunk %u for cap %u", n, cap);
    QA_CHECK(n <= dm.req.length - dm.pos || stt != APP_DUMP_OK, "D1 chunk past the request");
    if (stt == APP_DUMP_OK && n == 0u)
        stt = APP_DUMP_BAD_REQ;
    for (i = 0; stt == APP_DUMP_OK && i < n; i++)
        out[APP_DUMP_HDR_LEN + i] = (uint8_t)(dm.req.offset + dm.pos + i);
    out[0] = stt;
    memset(&out[1], 0, 4);
    if (stt != APP_DUMP_OK) {
        dm.pend = 0;
        return APP_DUMP_HDR_LEN;
    }
    dm.pos += n;
    if (dm.pos >= dm.req.length)
        dm.pend = 0;
    return (uint16_t)(APP_DUMP_HDR_LEN + n);
}
#endif

/* ---- harness ------------------------------------------------------------------------- */

static void deliver(uint16_t att_idx, const uint8_t *v, uint16_t len)
{
    struct custs1_val_write_ind *w = KE_MSG_ALLOC_DYN(CUSTS1_VAL_WRITE_IND, TASK_APP,
                                                      TASK_ID_CUSTS1, custs1_val_write_ind, len);
    w->conidx = 0;
    w->handle = att_idx;
    w->length = len;
    memcpy(w->value, v, len);
    app_gatt_handle_msg(CUSTS1_VAL_WRITE_IND, w, TASK_APP, TASK_ID_CUSTS1);
    ke_msg_send(w);
}

static void info_request(uint16_t att_idx)
{
    struct custs1_att_info_req req = { 0, att_idx };
    unsigned before = st.info_answers;
    st.info_att = att_idx;
    app_gatt_handle_msg(CUSTS1_ATT_INFO_REQ, &req, TASK_APP, TASK_ID_CUSTS1);
    QA_CHECK(st.info_answers == before + 1u, "A1 info request for att %u: %u answers", att_idx,
             st.info_answers - before);
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size)
{
    qa_rd_t r = { data, size };
    unsigned n, k;

    memset(&st, 0, sizeof(st));
#ifdef QA_HAVE_DUMP
    memset(&dm, 0, sizeof(dm));
    dm.mtu = qa_u16(&r);
#endif
    st.ready = (qa_u8(&r) & 7u) != 0;
    app_gatt_db_ready();

    n = qa_u8(&r) % 16u;
    for (k = 0; k < n && r.n > 0; k++) {
        uint8_t sel = qa_u8(&r);
        uint16_t att = (uint16_t)(sel & 0x1Fu);
        uint16_t off = (sel & 0x20u) ? qa_u16(&r) : 0u;
        uint16_t len = (uint16_t)(qa_u8(&r) % 24u);
        uint8_t *v = malloc(len ? len : 1u);   /* exact size: ASan sees overreads */
        uint8_t rc, before_rb, before_sv, before_hd, before_rs;
        bool is_rb, is_rbt, is_hd, is_rs, good_t = false, good_u = false;
        bool len_ok = att == ENV_IDX_TIME_VAL ? len == 4 || len == 5 : len == 1;
        unsigned before_t = st.set_time_calls, before_u = st.set_units_calls;
        uint32_t t = 0;

        QA_CHECK(v != NULL, "oom");
        qa_bytes(&r, v, len);
        st.can_rollback = (sel & 0x40u) != 0;
        st.rollback_rc = (sel & 0x80u) ? -3 : 0;
        st.set_rc = (sel & 0x80u) ? -2 : 0;
        before_rb = (uint8_t)st.rollback_calls;
        before_sv = (uint8_t)st.survived_calls;
        before_hd = (uint8_t)st.hold_calls;
        before_rs = (uint8_t)st.resume_calls;
        st.hold_rc = (sel & 0x10u) ? 0x81u : 0u;

        info_request(att);          /* as for a prepared write; before every state change */
        rc = app_gatt_validate_write(att, off, len, v);
        if (off != 0)
            QA_CHECK(rc != ATT_ERR_NO_ERROR, "offset %u accepted", off);

        is_rb = len == 8 && memcmp(v, "ROLLBACK", 8) == 0;
        is_rbt = len == 6 && memcmp(v, "REBOOT", 6) == 0;
        is_hd = len == 4 && memcmp(v, "HOLD", 4) == 0;
        is_rs = len == 6 && memcmp(v, "RESUME", 6) == 0;
        if (att == ENV_IDX_TIME_VAL && off == 0 && st.ready && (len == 4 || len == 5)) {
            t = (uint32_t)v[0] | ((uint32_t)v[1] << 8) | ((uint32_t)v[2] << 16) |
                ((uint32_t)v[3] << 24);
            good_t = t >= APP_EPOCH_MIN && t <= APP_EPOCH_MAX &&
                     (len == 4 || ((int8_t)v[4] >= APP_TZ_MIN && (int8_t)v[4] <= APP_TZ_MAX));
        }
        if (att == ENV_IDX_UNITS_VAL && off == 0 && st.ready && len == 1)
            good_u = v[0] == 0x00 || v[0] == 0x01 || v[0] == 0xFF;
        QA_CHECK(st.set_time_calls - before_t == (good_t ? 1u : 0u),
                 "G7 att %u len %u: %u set_time calls", att, len, st.set_time_calls - before_t);
        QA_CHECK(st.set_units_calls - before_u == (good_u ? 1u : 0u),
                 "G7 att %u len %u: %u set_units calls", att, len, st.set_units_calls - before_u);
        if (good_t)
            QA_CHECK(st.last_utc == t && st.last_tz_present == (len == 5) &&
                     (len == 4 || st.last_tz == (int8_t)v[4]), "G7 set_time(%u, %d, %d)",
                     (unsigned)st.last_utc, st.last_tz_present, st.last_tz);
        if (good_u)
            QA_CHECK(st.last_f == (v[0] == 0x01), "G7 set_units(%d) for %02x", st.last_f, v[0]);
        switch (att) {
        case ENV_IDX_TIME_VAL:
        case ENV_IDX_UNITS_VAL:
            if (good_t || good_u)
                QA_CHECK(rc == (st.set_rc ? ATT_ERR_APP_ERROR : ATT_ERR_NO_ERROR),
                         "G7 att %u answered %u, app_main_set_*() said %d", att, rc, st.set_rc);
            else
                QA_CHECK(rc == (off == 0 && len_ok ? ATT_ERR_APP_ERROR
                                                   : ATT_ERR_INVALID_ATTRIBUTE_VAL_LEN),
                         "G8 att %u off %u len %u ready %d answered 0x%02x", att, off, len,
                         st.ready, rc);
            break;
        case CTRL_IDX_CMD_VAL:
            if (st.rollback_calls != before_rb)
                QA_CHECK(is_rb && off == 0 && st.can_rollback, "rollback ran for len %u", len);
            if (st.survived_calls != before_sv)
                QA_CHECK(is_rbt && off == 0, "survived/reboot ran for len %u", len);
            if ((uint8_t)st.hold_calls != before_hd)
                QA_CHECK(is_hd && off == 0, "recovery_hold ran for len %u", len);
            if ((uint8_t)st.resume_calls != before_rs)
                QA_CHECK(is_rs && off == 0, "recovery_resume ran for len %u", len);
            if (is_hd && off == 0)
                QA_CHECK(rc == st.hold_rc, "HOLD answered %u, recovery_hold said %u", rc,
                         st.hold_rc);
            if (rc == ATT_ERR_NO_ERROR)
                QA_CHECK((is_rb && st.can_rollback && st.rollback_rc == 0) || is_rbt ||
                         is_hd || is_rs, "CONTROL write accepted, len %u", len);
            break;
#ifdef QA_HAVE_DUMP
        case CTRL_IDX_DUMP_REQ_VAL:
            if (off == 0)
                QA_CHECK((rc == ATT_ERR_NO_ERROR) == (len == APP_DUMP_REQ_LEN),
                         "DUMP_REQ len %u rc %u", len, rc);
            break;
#endif
        default:
            if (off == 0 && att != ENV_IDX_TIME_VAL && att != ENV_IDX_UNITS_VAL &&
                att != CTRL_IDX_CMD_VAL)
                QA_CHECK(rc == ATT_ERR_NO_ERROR, "att %u rejected", att);
            break;
        }

        if (rc == ATT_ERR_NO_ERROR) {
            unsigned timers_before = st.timers;
            before_t = st.set_time_calls;
            before_u = st.set_units_calls;
            deliver(att, v, len);
            QA_CHECK(st.set_time_calls == before_t && st.set_units_calls == before_u,
                     "G7 the write indication for att %u wrote the RTC", att);
            if (st.timers != timers_before)
                QA_CHECK(att == CTRL_IDX_CMD_VAL && (is_rb || is_rbt), "reset timer for att %u",
                         att);
        }
        if (sel & 0x10u)
            app_gatt_conn_tick();
#ifdef QA_HAVE_DUMP
        if (sel & 0x80u) {
            /* a DUMP_DATA read and a notification confirmation in between writes */
            struct custs1_value_req_ind ind = { 0, CTRL_IDX_DUMP_DATA_VAL };
            struct custs1_val_ntf_cfm cfm = { CTRL_IDX_DUMP_DATA_VAL, 0 };
            app_gatt_handle_msg(CUSTS1_VALUE_REQ_IND, &ind, TASK_APP, TASK_ID_CUSTS1);
            app_gatt_handle_msg(CUSTS1_VAL_NTF_CFM, &cfm, TASK_APP, TASK_ID_CUSTS1);
        }
#endif
        free(v);
    }
    /* fire a scheduled reset */
    if (st.timer_cb) {
        st.timer_cb();
        QA_CHECK(st.reset_calls == 1, "reset calls %u", st.reset_calls);
    }
    /* the read / info request paths answer with an error */
    {
        struct custs1_value_req_ind ind = { 0, (uint16_t)qa_u8(&r) };
        app_gatt_handle_msg(CUSTS1_VALUE_REQ_IND, &ind, TASK_APP, TASK_ID_CUSTS1);
        info_request(qa_u8(&r));
    }
    app_gatt_update_readings();
    QA_CHECK(st.live_msgs == 0, "%u kernel messages not sent", st.live_msgs);
    return 0;
}
