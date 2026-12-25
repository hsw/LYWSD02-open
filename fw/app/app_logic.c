/* Pure application logic, see app_logic.h. */
#include <string.h>

#include "app_logic.h"
#if !defined (APP_MINIMAL) || !APP_MINIMAL
#include "bthome.h"
#endif

/* ---- battery ------------------------------------------------------------------- */

uint16_t app_vbat_sample_to_mv(uint32_t adc_sum)
{
    uint32_t mv = adc_sum * 3600u / 2047u;   /* as stock */
    return (uint16_t)(mv > 0xFFFFu ? 0xFFFFu : mv);
}

/* Chip-side battery voltage -> %, descending mV. Stock curve (SDK batt_cal_cr2032 ADC
 * breakpoints 1705/1584/1360/1136 -> 2998/2786/2392/1998 mV, rounded). */
static const struct { uint16_t mv; uint8_t pct; } app_batt_curve[] = {
    { 3000u, 100 },
    { 2785u,  28 },
    { 2390u,   4 },
    { 2000u,   0 },
};
#define BATT_CURVE_N (sizeof(app_batt_curve) / sizeof(app_batt_curve[0]))

uint8_t app_battery_percent(uint16_t mv)
{
    size_t i;
    if (mv >= app_batt_curve[0].mv)
        return app_batt_curve[0].pct;
    for (i = 1; i < BATT_CURVE_N; i++) {
        if (mv >= app_batt_curve[i].mv) {
            uint16_t lo = app_batt_curve[i].mv, hi = app_batt_curve[i - 1].mv;
            uint8_t plo = app_batt_curve[i].pct, phi = app_batt_curve[i - 1].pct;
            return (uint8_t)(plo + (uint32_t)(mv - lo) * (uint32_t)(phi - plo) /
                                       (uint32_t)(hi - lo));
        }
    }
    return app_batt_curve[BATT_CURVE_N - 1].pct;
}

void app_batt_avg_reset(app_batt_avg_t *a)
{
    memset(a, 0, sizeof(*a));
}

uint16_t app_batt_avg_push(app_batt_avg_t *a, uint16_t mv)
{
    uint32_t sum = 0;
    uint8_t i;

    a->mv[a->next] = mv;
    a->next = (uint8_t)((a->next + 1u) % APP_BATT_AVG_N);
    if (a->count < APP_BATT_AVG_N)
        a->count++;
    for (i = 0; i < a->count; i++)
        sum += a->mv[i];   /* while filling, slots 0..count-1 hold the samples */
    return (uint16_t)(sum / a->count);
}

uint8_t app_batt_pct_hyst(uint8_t shown, uint8_t pct)
{
    if (pct > 100u)
        pct = 100u;
    if (shown > 100u)
        return pct;
    if ((uint8_t)(pct >= shown ? pct - shown : shown - pct) >= APP_BATT_PCT_HYST)
        return pct;
    if (pct == 100u || pct == 0u)   /* the ends are always reachable */
        return pct;
    return shown;
}

bool app_batt_is_low(const app_batt_avg_t *a)
{
    uint32_t sum = 0;
    uint8_t i;

    if (a->count < APP_BATT_AVG_N)
        return false;
    for (i = 0; i < APP_BATT_AVG_N; i++)
        sum += a->mv[i];
    return sum / APP_BATT_AVG_N <= APP_BATT_LOW_MV;
}

/* ---- comfort -------------------------------------------------------------------- */

bool app_is_comfortable(int16_t t_centi_c, uint8_t rh_pct)
{
    return t_centi_c >= 1900 && t_centi_c < 2710 && rh_pct >= 20 && rh_pct < 86;
}

/* ---- conversions ----------------------------------------------------------------- */

int16_t app_centi_to_deci(int16_t centi)
{
    int32_t c = centi;
    return (int16_t)(c >= 0 ? (c + 5) / 10 : -((-c + 5) / 10));
}

uint8_t app_rh_centi_to_pct(uint16_t rh_centi)
{
    uint32_t p = ((uint32_t)rh_centi + 50u) / 100u;
    return (uint8_t)(p > 100u ? 100u : p);
}

/* ---- time ------------------------------------------------------------------------ */

bool app_tz_valid(int8_t tz_hours)
{
    return tz_hours >= APP_TZ_MIN && tz_hours <= APP_TZ_MAX;
}

bool app_epoch_valid(uint32_t utc)
{
    return utc >= APP_EPOCH_MIN && utc <= APP_EPOCH_MAX;
}

void app_local_hms(uint32_t utc, int8_t tz_hours, uint8_t *hour, uint8_t *minute,
                   uint8_t *second)
{
    /* seconds of the UTC day shifted by the offset, wrapped into 0..86399 */
    int32_t s = (int32_t)(utc % 86400u) + (int32_t)tz_hours * 3600;
    if (s < 0)
        s += 86400;
    else if (s >= 86400)
        s -= 86400;
    *hour = (uint8_t)(s / 3600);
    *minute = (uint8_t)(s % 3600 / 60);
    *second = (uint8_t)(s % 60);
}

uint32_t app_ms_to_next_minute(uint8_t second)
{
    if (second > 59u)
        second = 59u;
    return (uint32_t)(60u - second) * 1000u + APP_MINUTE_MARGIN_MS;
}

void app_time_encode(uint32_t utc, int8_t tz_hours, uint8_t out[APP_TIME_PAYLOAD_LEN])
{
    out[0] = (uint8_t)utc;
    out[1] = (uint8_t)(utc >> 8);
    out[2] = (uint8_t)(utc >> 16);
    out[3] = (uint8_t)(utc >> 24);
    out[4] = (uint8_t)tz_hours;
}

bool app_time_decode(const uint8_t *buf, size_t len, uint32_t *utc, int8_t *tz_hours,
                     bool *tz_present)
{
    uint32_t t;
    if (buf == NULL || (len != 4 && len != APP_TIME_PAYLOAD_LEN))
        return false;
    t = (uint32_t)buf[0] | ((uint32_t)buf[1] << 8) | ((uint32_t)buf[2] << 16) |
        ((uint32_t)buf[3] << 24);
    if (!app_epoch_valid(t))
        return false;
    if (len == APP_TIME_PAYLOAD_LEN && !app_tz_valid((int8_t)buf[4]))
        return false;
    *utc = t;
    *tz_present = (len == APP_TIME_PAYLOAD_LEN);
    if (*tz_present)
        *tz_hours = (int8_t)buf[4];
    return true;
}

bool app_units_decode(uint8_t v, bool *fahrenheit)
{
    if (v == APP_UNITS_F) {
        *fahrenheit = true;
        return true;
    }
    if (v == APP_UNITS_C || v == 0x00u) {
        *fahrenheit = false;
        return true;
    }
    return false;
}

uint8_t app_units_encode(bool fahrenheit)
{
    return fahrenheit ? APP_UNITS_F : APP_UNITS_C;
}

void app_th_encode(int16_t t_centi_c, uint8_t rh_pct, uint8_t out[APP_TH_PAYLOAD_LEN])
{
    uint16_t t = (uint16_t)t_centi_c;
    out[0] = (uint8_t)t;
    out[1] = (uint8_t)(t >> 8);
    out[2] = rh_pct;
}

/* ---- settings in BM8563 spare registers -------------------------------------------- */

#define SET_MAGIC     0x15u   /* 5 bits */
#define SET_TZ_XOR    0x2Au

void app_settings_default(app_settings_t *s)
{
    s->tz_hours = 0;
    s->fahrenheit = false;
}

void app_settings_pack(const app_settings_t *s, uint8_t regs[APP_RTC_SETTINGS_LEN])
{
    regs[0] = (uint8_t)(0x80u | (SET_MAGIC << 2) | (s->fahrenheit ? 0x01u : 0u));
    regs[1] = (uint8_t)(0x80u | (((uint8_t)s->tz_hours ^ SET_TZ_XOR) & 0x3Fu));
    regs[2] = 0x80u;      /* day alarm disabled */
    regs[3] = 0x80u;      /* weekday alarm disabled */
    regs[4] = 0x00u;      /* CLKOUT off */
    regs[5] = 0x03u;      /* timer off, 1/60 Hz source */
    regs[6] = (uint8_t)s->tz_hours;
}

bool app_settings_unpack(const uint8_t regs[APP_RTC_SETTINGS_LEN], app_settings_t *s)
{
    int8_t tz = (int8_t)regs[6];
    /* bit 6 of the hour-alarm register is not implemented in the PCF8563 family */
    if ((regs[0] & 0xFEu) != (0x80u | (SET_MAGIC << 2)) ||
        (regs[1] & 0xBFu) != (0x80u | (((uint8_t)tz ^ SET_TZ_XOR) & 0x3Fu)) ||
        !app_tz_valid(tz)) {
        app_settings_default(s);
        return false;
    }
    s->tz_hours = tz;
    s->fahrenheit = (regs[0] & 0x01u) != 0;
    return true;
}

bool app_settings_stored(const uint8_t regs[APP_RTC_SETTINGS_LEN], const app_settings_t *want)
{
    /* implemented bits of registers 0x09..0x0F in the PCF8563 family */
    static const uint8_t mask[APP_RTC_SETTINGS_LEN] = { 0xFF, 0xBF, 0xBF, 0x87, 0x83, 0x83, 0xFF };
    uint8_t rec[APP_RTC_SETTINGS_LEN];
    unsigned i;

    app_settings_pack(want, rec);
    for (i = 0; i < APP_RTC_SETTINGS_LEN; i++)
        if ((regs[i] ^ rec[i]) & mask[i])
            return false;
    return true;
}

/* ---- BTHome -------------------------------------------------------------------------- */

#if !defined (APP_MINIMAL) || !APP_MINIMAL   /* the recovery image has no BTHome */
size_t app_build_bthome_svc_data(const app_readings_t *r, uint8_t packet_id,
                                 uint8_t *out, size_t cap)
{
    bthome_t b;
    uint8_t ad[BTHOME_ADV_MAX];
    size_t n;

    bthome_init(&b, false);
    if (bthome_add_packet_id(&b, packet_id) != BTHOME_OK)
        return 0;
    if (r->batt_valid &&
        bthome_add_battery(&b, r->batt_pct > 100 ? 100 : r->batt_pct) != BTHOME_OK)
        return 0;
    if (r->th_valid) {
        if (bthome_add_temperature(&b, r->t_centi_c) != BTHOME_OK ||
            bthome_add_humidity(&b, r->rh_centi > 10000u ? 10000u : r->rh_centi) != BTHOME_OK)
            return 0;
    }
    if (r->batt_valid && bthome_add_voltage(&b, r->batt_mv) != BTHOME_OK)
        return 0;

    /* AD structure = len, 0x16, UUID LE, payload; the app wants UUID + payload */
    n = bthome_build_adv(ad, sizeof(ad), &b);
    if (n < 4 || n - 2 > cap)
        return 0;
    memcpy(out, &ad[2], n - 2);
    return n - 2;
}

/* ---- DIAG ------------------------------------------------------------------------------ */
#endif

uint32_t app_flash_size_from_jedec(uint32_t jedec)
{
    uint8_t cap = (uint8_t)jedec;
    jedec &= 0xFFFFFFu;
    if (jedec == 0u || jedec == 0xFFFFFFu || cap < 0x10u || cap > 0x18u)
        return 0;
    return 1uL << cap;
}

uint8_t app_reset_cause(uint16_t por_timer_at_reset, uint32_t mark, uint32_t mark_inv)
{
    if ((por_timer_at_reset & 0x7Fu) == 0x18u)
        return APP_RESET_POR;
    if (mark_inv != ~mark)
        return APP_RESET_UNKNOWN;
    if (mark == APP_RESET_MARK_SW)
        return APP_RESET_SW;
    if (mark == APP_RESET_MARK_RUN)
        return APP_RESET_WDOG;
    return APP_RESET_UNKNOWN;
}

void app_diag_encode(const app_diag_t *d, uint8_t out[APP_DIAG_LEN])
{
    uint32_t size = app_flash_size_from_jedec(d->jedec);
    out[0] = APP_DIAG_FORMAT;
    out[1] = (uint8_t)(d->jedec >> 16);
    out[2] = (uint8_t)(d->jedec >> 8);
    out[3] = (uint8_t)d->jedec;
    out[4] = (uint8_t)size;
    out[5] = (uint8_t)(size >> 8);
    out[6] = (uint8_t)(size >> 16);
    out[7] = (uint8_t)(size >> 24);
    out[8] = d->rtc_vl;
    out[9] = d->reset_cause;
    out[10] = (uint8_t)d->batt_mv;
    out[11] = (uint8_t)(d->batt_mv >> 8);
    out[12] = (uint8_t)d->fw_refused;
    out[13] = (uint8_t)(d->fw_refused >> 8);
    out[14] = (uint8_t)d->fw_last_addr;
    out[15] = (uint8_t)(d->fw_last_addr >> 8);
    out[16] = (uint8_t)(d->fw_last_addr >> 16);
    out[17] = (uint8_t)(d->fw_last_addr >> 24);
    out[18] = d->fw_last_op;
    out[19] = d->hw0;
    out[20] = d->hw1;
    out[21] = d->display;
    out[22] = d->build;
    out[23] = d->progress;
    out[24] = d->rc_mode;
    out[25] = d->crash_count;
    out[26] = d->rc_flags;
    out[27] = d->crash_at_boot;
    out[28] = (uint8_t)d->eink_busy_end;
    out[29] = (uint8_t)(d->eink_busy_end >> 8);
    out[30] = (uint8_t)d->eink_cap_end;
    out[31] = (uint8_t)(d->eink_cap_end >> 8);
    out[32] = (uint8_t)d->eink_not_armed;
    out[33] = (uint8_t)(d->eink_not_armed >> 8);
}

uint16_t app_count_sat16(uint16_t c)
{
    return c == 0xFFFFu ? c : (uint16_t)(c + 1u);
}

/* ---- hardware-config record ------------------------------------------------------------- */

uint8_t app_hwcfg_display(bool read_ok, const uint8_t rec[APP_HWCFG_LEN])
{
    unsigned i, ff = 0, zero = 0;
    if (!read_ok)
        return APP_DISP_SKIP_NOREC;
    for (i = 0; i < APP_HWCFG_LEN; i++) {
        ff += rec[i] == 0xFFu;
        zero += rec[i] == 0x00u;
    }
    if (ff == APP_HWCFG_LEN || zero == APP_HWCFG_LEN)
        return APP_DISP_SKIP_NOREC;
    switch (rec[1] >> 4) {
    case APP_PANEL_WF:
    case APP_PANEL_LN:
    case APP_PANEL_W2:
    case APP_PANEL_W3:
    case APP_PANEL_A1:
        return APP_DISP_DRIVEN;
    default:
        return APP_DISP_SKIP_TYPE;
    }
}

/* ---- memory dump ------------------------------------------------------------------------- */

uint8_t app_dump_parse(const uint8_t *buf, uint16_t len, const uint32_t region_size[],
                       app_dump_req_t *r)
{
    uint32_t size;
    if (len != APP_DUMP_REQ_LEN)
        return APP_DUMP_BAD_REQ;
    r->region = buf[0];
    r->offset = (uint32_t)buf[1] | ((uint32_t)buf[2] << 8) | ((uint32_t)buf[3] << 16) |
                ((uint32_t)buf[4] << 24);
    r->length = (uint16_t)(buf[5] | (buf[6] << 8));
    if (r->region >= APP_DUMP_NREGIONS)
        return APP_DUMP_BAD_REGION;
    size = region_size[r->region];
    if (size == 0u)
        return APP_DUMP_UNAVAIL;
    if (r->length == 0u)
        return APP_DUMP_BAD_REQ;
    if (r->offset >= size || r->length > size - r->offset)
        return APP_DUMP_RANGE;
    return APP_DUMP_OK;
}

uint16_t app_dump_chunk_len(uint32_t remaining, uint16_t cap)
{
    uint16_t room;
    if (cap <= APP_DUMP_HDR_LEN)
        return 0;
    room = (uint16_t)(cap - APP_DUMP_HDR_LEN);
    return remaining < room ? (uint16_t)remaining : room;
}

uint16_t app_dump_cap(uint16_t mtu)
{
    uint16_t cap;
    if (mtu < 23u)
        mtu = 23u;
    cap = (uint16_t)(mtu - 3u);
    return cap < APP_DUMP_VAL_MAX ? cap : (uint16_t)APP_DUMP_VAL_MAX;
}

#if defined (APP_EINK_TEST) && APP_EINK_TEST
/* ---- e-ink test jobs ------------------------------------------------------------------ */

bool app_eink_read_cmd_ok(uint8_t cmd)
{
    switch (cmd) {
    case 0x70: case 0x71: case 0x40:            /* UC81xx REV, FLG, TSC */
    case 0x2D: case 0x2E: case 0x2F:            /* SSD16xx option, user ID, status */
        return true;
    default:
        return false;
    }
}

/* sampling sub-flags need their parent flag */
static bool eink_sample_flags_ok(uint8_t f)
{
    if ((f & APP_EINK_F_SAMPLE_FLG) && !(f & APP_EINK_F_SAMPLE))
        return false;
    if ((f & APP_EINK_F_FLG_DUMMY) && !(f & APP_EINK_F_SAMPLE_FLG))
        return false;
    return true;
}

uint8_t app_eink_req_decode(const uint8_t *buf, uint16_t len, app_eink_req_t *r)
{
    memset(r, 0, sizeof(*r));
    if (len >= 1u && buf[0] == APP_EINK_MODE_SELECT) {
        r->mode = APP_EINK_MODE_SELECT;
        if (len != APP_EINK_SELECT_LEN)
            return APP_EINK_ERR_LEN;
        r->flags = buf[1];
        return r->flags <= APP_EINK_PAGES ? APP_EINK_OK : APP_EINK_ERR_PARAM;
    }
    if (len < APP_EINK_HDR_LEN)
        return APP_EINK_ERR_LEN;
    r->mode = buf[0];
    r->flags = buf[1];
    r->pad = buf[2];
    if (r->mode != APP_EINK_MODE_READ && !eink_sample_flags_ok(r->flags))
        return APP_EINK_ERR_PARAM;
    switch (r->mode) {
    case APP_EINK_MODE_READ:
        if (len != APP_EINK_READ_LEN)
            return APP_EINK_ERR_LEN;
        r->rn = buf[3];
        if ((r->flags & (uint8_t)~APP_EINK_R_ALL) != 0u || !app_eink_read_cmd_ok(r->pad) ||
            r->rn == 0u || r->rn > APP_EINK_READ_MAX)
            return APP_EINK_ERR_PARAM;
        return APP_EINK_OK;
    case APP_EINK_MODE_PARTIAL:
        if (r->flags & (uint8_t)~APP_EINK_F_ALL)
            return APP_EINK_ERR_PARAM;
        if (len != ((r->flags & APP_EINK_F_PLANE2) ? APP_EINK_REQ_MAX
                                                   : APP_EINK_HDR_LEN + APP_EINK_FRAME_LEN))
            return APP_EINK_ERR_LEN;
        break;
    case APP_EINK_MODE_FULL:
        if (len != APP_EINK_HDR_LEN + APP_EINK_FRAME_LEN)
            return APP_EINK_ERR_LEN;
        if ((r->flags & (uint8_t)~APP_EINK_F_FULL_OK) != 0u || r->pad != 0xFFu)
            return APP_EINK_ERR_PARAM;
        break;
    case APP_EINK_MODE_CLEAR:
        if (len != APP_EINK_HDR_LEN)
            return APP_EINK_ERR_LEN;
        if ((r->flags & (uint8_t)~APP_EINK_F_FULL_OK) != 0u || r->pad != 0xFFu)
            return APP_EINK_ERR_PARAM;
        return APP_EINK_OK;
    default:
        return APP_EINK_ERR_PARAM;
    }
    memcpy(r->frame, &buf[APP_EINK_HDR_LEN], APP_EINK_FRAME_LEN);
    if (r->flags & APP_EINK_F_PLANE2)
        memcpy(r->plane2, &buf[APP_EINK_HDR_LEN + APP_EINK_FRAME_LEN], APP_EINK_FRAME_LEN);
    return APP_EINK_OK;
}

bool app_eink_req_resets(const app_eink_req_t *r)
{
    switch (r->mode) {
    case APP_EINK_MODE_FULL:
    case APP_EINK_MODE_CLEAR:
        return true;
    case APP_EINK_MODE_PARTIAL:
        return (r->flags & APP_EINK_F_NO_RESET) == 0u;
    default:
        return false;
    }
}

uint8_t app_eink_req_check_panel(const app_eink_req_t *r, bool panel_dslp, bool pins_driven)
{
    if (r->mode == APP_EINK_MODE_SELECT)
        return APP_EINK_OK;
    if (panel_dslp && !app_eink_req_resets(r))
        return APP_EINK_ERR_DSLP;
    if (r->mode == APP_EINK_MODE_READ && !pins_driven)
        return APP_EINK_ERR_PANEL;
    return APP_EINK_OK;
}

void app_eink_page_encode(uint8_t page, const app_eink_ev_t *ev, uint8_t count,
                          uint8_t out[APP_EINK_PAGE_LEN])
{
    uint8_t i;

    memset(out, 0, APP_EINK_PAGE_LEN);
    out[0] = (uint8_t)(0x10u + page);
    out[1] = count;
    if (page == 0u || page > APP_EINK_PAGES)
        return;
    for (i = 0; i < APP_EINK_EV_PER_PAGE; i++) {
        uint16_t k = (uint16_t)((page - 1u) * APP_EINK_EV_PER_PAGE + i);
        uint8_t *o = &out[2u + 4u * i];
        if (k >= count || k >= APP_EINK_EV_MAX)
            break;
        o[0] = (uint8_t)(ev[k].t_ms & 0xFFu);
        o[1] = (uint8_t)(ev[k].t_ms >> 8);
        o[2] = ev[k].info;
        o[3] = ev[k].flg;
    }
}

uint8_t app_eink_ev_add(app_eink_ev_t *ev, uint8_t count, const app_eink_ev_t *smp,
                        bool prev_valid, const app_eink_ev_t *prev, uint8_t *smp_flags)
{
    const uint8_t state = APP_EINK_EV_P07 | APP_EINK_EV_FLG;
    bool keep = !prev_valid || (smp->info & (APP_EINK_EV_FIRST | APP_EINK_EV_LAST)) != 0u ||
                (smp->info & state) != (prev->info & state) || smp->flg != prev->flg;

    if (!keep)
        return count;
    if (count >= APP_EINK_EV_MAX) {
        *smp_flags |= APP_EINK_SMP_FULL;
        return count;
    }
    ev[count] = *smp;
    return (uint8_t)(count + 1u);
}

void app_eink_status_encode(const app_eink_status_t *s, uint8_t out[APP_EINK_STATUS_LEN])
{
    out[0] = APP_EINK_STATUS_FORMAT;
    out[1] = s->state;
    out[2] = s->result;
    out[3] = s->accepted;
    out[4] = s->completed;
    out[5] = s->rejected;
    out[6] = s->mode;
    out[7] = s->flags;
    out[8] = s->pad;
    out[9] = s->panel;
    out[10] = s->rcmd;
    out[11] = s->rflags;
    out[12] = s->rn;
    memcpy(&out[13], s->rdata, APP_EINK_READ_MAX);
    out[21] = s->ev_count;
    out[22] = s->smp_flags;
    out[23] = (uint8_t)(s->smp_taken & 0xFFu);
    out[24] = (uint8_t)(s->smp_taken >> 8);
}
#endif

uint32_t app_adv_retry_ms(uint8_t *fails)
{
    if (*fails >= APP_ADV_RETRY_FAST)
        return APP_ADV_RETRY_SLOW_MS;
    (*fails)++;
    return APP_ADV_RETRY_MS;
}

bool app_bdaddr_from_flash_uid(uint64_t uid, uint8_t addr[6])
{
    uint8_t b[6], i, ones = 0, zeros = 0;

    for (i = 0; i < 6u; i++) {
        b[i] = (uint8_t)(uid >> (8u * i));   /* b[0] = wire byte 7 = address LSB */
        ones += (b[i] == 0xFFu) ? 1u : 0u;
        zeros += (b[i] == 0x00u) ? 1u : 0u;
    }
    if (ones == 6u || zeros == 6u)
        return false;
    memcpy(addr, b, 6);
    return true;
}
