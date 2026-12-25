/* Host unit tests: app_logic.c (battery, comfort, time, payloads, settings, BTHome,
 * DIAG, hardware record, dump bounds), boot_guard_logic.c (flash layout, counters, write
 * safety, CRC32), flash_fw_logic.c (flash firewall), suota_guard_logic.c (SUOTA
 * session guard) and recovery_logic.c (recovery window, HOLD, debounce, survived timing,
 * crash counter / safe mode). */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "app_logic.h"
#include "boot_guard_logic.h"
#include "flash_fw_logic.h"
#include "suota_guard_logic.h"
#include "recovery_logic.h"

static int fails, checks;

#define CHECK(c) do { checks++; if (!(c)) { fails++; \
    printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #c); } } while (0)
#define CHECK_EQ(a, b) do { long long _a = (long long)(a), _b = (long long)(b); checks++; \
    if (_a != _b) { fails++; printf("FAIL %s:%d: %s = %lld, expected %lld\n", \
    __FILE__, __LINE__, #a, _a, _b); } } while (0)

/* ================================================================================ */

static void test_battery(void)
{
    app_batt_avg_t a;
    int i;

    CHECK_EQ(app_vbat_sample_to_mv(0), 0);
    CHECK_EQ(app_vbat_sample_to_mv(1705), 2998);   /* SDK: 1705 = 3.0 V */
    CHECK_EQ(app_vbat_sample_to_mv(2047), 3600);

    CHECK_EQ(app_battery_percent(3300), 100);
    CHECK_EQ(app_battery_percent(3000), 100);
    CHECK_EQ(app_battery_percent(2999), 99);
    CHECK_EQ(app_battery_percent(2892), 63);
    CHECK_EQ(app_battery_percent(2785), 28);
    {   /* BD address from the flash unique ID: wire bytes 2..7, byte 2 = MSB */
        uint8_t ad[6] = { 0xAA, 0xAA, 0xAA, 0xAA, 0xAA, 0xAA };
        static const uint8_t exp[6] = { 0x88, 0x77, 0x66, 0x55, 0x44, 0x33 };
        CHECK_EQ(app_bdaddr_from_flash_uid(0x1122334455667788ull, ad), true);
        CHECK_EQ(memcmp(ad, exp, 6), 0);   /* -> 33:44:55:66:77:88 */
        memset(ad, 0xAA, 6);
        CHECK_EQ(app_bdaddr_from_flash_uid(0x1122000000000000ull, ad), false);
        CHECK_EQ(app_bdaddr_from_flash_uid(0x0000FFFFFFFFFFFFull, ad), false);
        CHECK_EQ(ad[0], 0xAA);   /* untouched */
        CHECK_EQ(app_bdaddr_from_flash_uid(0xFFFF0000000000FFull, ad), true);
    }
    CHECK_EQ(app_batt_pct_hyst(APP_BATT_PCT_NONE, 77), 77);   /* first value taken */
    CHECK_EQ(app_batt_pct_hyst(77, 78), 77);                  /* 1 step: held */
    CHECK_EQ(app_batt_pct_hyst(77, 76), 77);
    CHECK_EQ(app_batt_pct_hyst(77, 79), 79);                  /* 2 steps: follows */
    CHECK_EQ(app_batt_pct_hyst(77, 75), 75);
    CHECK_EQ(app_batt_pct_hyst(99, 100), 100);                /* ends always reachable */
    CHECK_EQ(app_batt_pct_hyst(1, 0), 0);
    CHECK_EQ(app_batt_pct_hyst(APP_BATT_PCT_NONE, 200), 100); /* clamped */
    CHECK_EQ(app_battery_percent(2784), 27);
    CHECK_EQ(app_battery_percent(2570), 14);       /* stock low-battery threshold */
    CHECK_EQ(app_battery_percent(2390), 4);
    CHECK_EQ(app_battery_percent(2195), 2);
    CHECK_EQ(app_battery_percent(2000), 0);
    CHECK_EQ(app_battery_percent(1500), 0);
    for (i = 1500; i < 3300; i++)    /* monotonic */
        CHECK(app_battery_percent((uint16_t)(i + 1)) >= app_battery_percent((uint16_t)i));

    app_batt_avg_reset(&a);
    CHECK_EQ(app_batt_avg_push(&a, 3000), 3000);
    CHECK_EQ(app_batt_avg_push(&a, 2000), 2500);
    CHECK(!app_batt_is_low(&a));
    for (i = 0; i < 6; i++)
        app_batt_avg_push(&a, 2500);
    CHECK(app_batt_is_low(&a));
    app_batt_avg_reset(&a);
    for (i = 0; i < 5; i++)
        app_batt_avg_push(&a, 2000);
    CHECK(!app_batt_is_low(&a));                   /* stock: needs 6 samples */
    app_batt_avg_push(&a, 2000);
    CHECK(app_batt_is_low(&a));
    app_batt_avg_reset(&a);
    for (i = 0; i < 6; i++)
        app_batt_avg_push(&a, 2571);
    CHECK(!app_batt_is_low(&a));
    for (i = 0; i < 6; i++)
        app_batt_avg_push(&a, 2570);
    CHECK(app_batt_is_low(&a));
    CHECK_EQ(app_batt_avg_push(&a, 2576), 2571);   /* ring: oldest 2570 replaced */
}

static void test_comfort_and_units(void)
{
    CHECK(app_is_comfortable(1900, 20));
    CHECK(!app_is_comfortable(1899, 50));
    CHECK(app_is_comfortable(2709, 85));
    CHECK(!app_is_comfortable(2710, 50));
    CHECK(!app_is_comfortable(2200, 86));
    CHECK(!app_is_comfortable(2200, 19));
    CHECK(!app_is_comfortable(-500, 50));

    CHECK_EQ(app_centi_to_deci(2345), 235);
    CHECK_EQ(app_centi_to_deci(2344), 234);
    CHECK_EQ(app_centi_to_deci(0), 0);
    CHECK_EQ(app_centi_to_deci(-14), -1);
    CHECK_EQ(app_centi_to_deci(-15), -2);
    CHECK_EQ(app_centi_to_deci(-4500), -450);

    CHECK_EQ(app_rh_centi_to_pct(4549), 45);
    CHECK_EQ(app_rh_centi_to_pct(4550), 46);
    CHECK_EQ(app_rh_centi_to_pct(10000), 100);
    CHECK_EQ(app_rh_centi_to_pct(65535), 100);
}

static void test_time(void)
{
    uint8_t h, m, s, buf[5];
    uint32_t utc;
    int8_t tz = 99;
    bool tzp;
    bool f;
    static const uint8_t stock_sample[5] = { 0x55, 0x65, 0x25, 0x6b, 0x02 };

    CHECK(app_tz_valid(-12) && app_tz_valid(14) && app_tz_valid(0));
    CHECK(!app_tz_valid(-13) && !app_tz_valid(15));

    app_local_hms(0, 0, &h, &m, &s);
    CHECK(h == 0 && m == 0 && s == 0);
    app_local_hms(86399, 1, &h, &m, &s);
    CHECK(h == 0 && m == 59 && s == 59);
    app_local_hms(3600, -2, &h, &m, &s);
    CHECK(h == 23 && m == 0 && s == 0);
    app_local_hms(1700000000u, 3, &h, &m, &s);      /* 22:13:20 UTC */
    CHECK(h == 1 && m == 13 && s == 20);
    app_local_hms(1700000000u, -12, &h, &m, &s);
    CHECK(h == 10 && m == 13 && s == 20);
    app_local_hms(APP_EPOCH_MAX, 14, &h, &m, &s);
    CHECK(h == 13 && m == 59 && s == 59);

    CHECK_EQ(app_ms_to_next_minute(0), 60050);
    CHECK_EQ(app_ms_to_next_minute(59), 1050);
    CHECK_EQ(app_ms_to_next_minute(77), 1050);

    /* stock sample from docs/ble-api.md: epoch 0x6b256555, tz +2 */
    CHECK(app_time_decode(stock_sample, 5, &utc, &tz, &tzp));
    CHECK(utc == 0x6b256555u && tz == 2 && tzp);
    app_time_encode(utc, tz, buf);
    CHECK(memcmp(buf, stock_sample, 5) == 0);
    tz = 7;
    CHECK(app_time_decode(stock_sample, 4, &utc, &tz, &tzp));
    CHECK(!tzp && tz == 7);
    CHECK(!app_time_decode(stock_sample, 3, &utc, &tz, &tzp));
    CHECK(!app_time_decode(stock_sample, 6, &utc, &tz, &tzp));
    app_time_encode(1000, 0, buf);                  /* 1970: outside the RTC range */
    CHECK(!app_time_decode(buf, 5, &utc, &tz, &tzp));
    app_time_encode(1800000000u, 20, buf);          /* bad tz */
    CHECK(!app_time_decode(buf, 5, &utc, &tz, &tzp));
    app_time_encode(1800000000u, -5, buf);
    CHECK(buf[4] == 0xFB);
    CHECK(app_time_decode(buf, 5, &utc, &tz, &tzp) && tz == -5 && utc == 1800000000u);

    CHECK(app_units_decode(0xFF, &f) && !f);
    CHECK(app_units_decode(0x00, &f) && !f);
    CHECK(app_units_decode(0x01, &f) && f);
    CHECK(!app_units_decode(0x02, &f));
    CHECK_EQ(app_units_encode(false), 0xFF);
    CHECK_EQ(app_units_encode(true), 0x01);

    app_th_encode(2459, 36, buf);                   /* docs: 9b09 24 */
    CHECK(buf[0] == 0x9b && buf[1] == 0x09 && buf[2] == 0x24);
    app_th_encode(-150, 99, buf);
    CHECK(buf[0] == 0x6a && buf[1] == 0xff && buf[2] == 99);
}

/* registers 0x09..0x0F with alarms, CLKOUT and timer off, but no settings record */
static const uint8_t no_record[APP_RTC_SETTINGS_LEN] = { 0x80, 0x80, 0x80, 0x80, 0x00, 0x03, 0x00 };

static void test_settings(void)
{
    app_settings_t s, r;
    uint8_t regs[APP_RTC_SETTINGS_LEN];
    int tz, f;

    for (tz = APP_TZ_MIN; tz <= APP_TZ_MAX; tz++) {
        for (f = 0; f < 2; f++) {
            s.tz_hours = (int8_t)tz;
            s.fahrenheit = f != 0;
            app_settings_pack(&s, regs);
            CHECK((regs[0] & 0x80) && (regs[1] & 0x80));    /* alarms stay disabled */
            CHECK(regs[2] == 0x80 && regs[3] == 0x80 && regs[4] == 0 && regs[5] == 3);
            CHECK(app_settings_unpack(regs, &r));
            CHECK(r.tz_hours == tz && r.fahrenheit == (f != 0));
            regs[1] &= (uint8_t)~0x40u;                      /* unimplemented bit reads 0 */
            CHECK(app_settings_unpack(regs, &r) && r.tz_hours == tz);
            regs[6] ^= 0x01;                                 /* corrupted tz */
            CHECK(!app_settings_unpack(regs, &r));
        }
    }
    CHECK(!app_settings_unpack(no_record, &r));
    CHECK(r.tz_hours == 0 && !r.fahrenheit);
    memset(regs, 0xFF, sizeof(regs));
    CHECK(!app_settings_unpack(regs, &r));
    memset(regs, 0x00, sizeof(regs));
    CHECK(!app_settings_unpack(regs, &r));
}

/* Is the record in the registers the wanted one, bit by bit for every zone and unit. */
static void test_settings_stored(void)
{
    /* bits the chip implements in registers 0x09..0x0F */
    static const uint8_t impl[APP_RTC_SETTINGS_LEN] = { 0xFF, 0xBF, 0xBF, 0x87, 0x83, 0x83, 0xFF };
    uint8_t rec[APP_RTC_SETTINGS_LEN], regs[APP_RTC_SETTINGS_LEN];
    app_settings_t s, o;
    int tz, f, i, bit;

    for (tz = APP_TZ_MIN; tz <= APP_TZ_MAX; tz++) {
        for (f = 0; f < 2; f++) {
            s.tz_hours = (int8_t)tz;
            s.fahrenheit = f != 0;
            app_settings_pack(&s, rec);
            CHECK(app_settings_stored(rec, &s));
            /* unimplemented bits all read 1, all read 0 */
            for (i = 0; i < (int)APP_RTC_SETTINGS_LEN; i++)
                regs[i] = (uint8_t)(rec[i] | (uint8_t)~impl[i]);
            CHECK(app_settings_stored(regs, &s));
            for (i = 0; i < (int)APP_RTC_SETTINGS_LEN; i++)
                regs[i] = rec[i] & impl[i];
            CHECK(app_settings_stored(regs, &s));
            /* one wrong bit: also in the alarm, CLKOUT and timer registers, which
             * app_settings_unpack() does not look at */
            for (i = 0; i < (int)APP_RTC_SETTINGS_LEN; i++) {
                for (bit = 0; bit < 8; bit++) {
                    memcpy(regs, rec, sizeof(regs));
                    regs[i] ^= (uint8_t)(1u << bit);
                    CHECK(app_settings_stored(regs, &s) == !(impl[i] >> bit & 1));
                }
            }
            /* a good record of other settings */
            o = s;
            o.fahrenheit = !s.fahrenheit;
            CHECK(!app_settings_stored(rec, &o));
            o = s;
            o.tz_hours = (int8_t)(tz == APP_TZ_MAX ? APP_TZ_MIN : tz + 1);
            CHECK(!app_settings_stored(rec, &o));
            /* garbage */
            CHECK(!app_settings_stored(no_record, &s));
            memset(regs, 0xFF, sizeof(regs));
            CHECK(!app_settings_stored(regs, &s));
            memset(regs, 0x00, sizeof(regs));
            CHECK(!app_settings_stored(regs, &s));
        }
    }
}

static void test_bthome(void)
{
    app_readings_t r;
    uint8_t out[26];
    size_t n;
    static const uint8_t full[] = {
        0xD2, 0xFC, 0x40, 0x00, 0x07, 0x01, 0x55, 0x02, 0x9b, 0x09,
        0x03, 0x3a, 0x13, 0x0C, 0x86, 0x0B
    };
    static const uint8_t no_th[] = { 0xD2, 0xFC, 0x40, 0x00, 0x08, 0x01, 0x55, 0x0C, 0x86, 0x0B };

    memset(&r, 0, sizeof(r));
    r.th_valid = true;
    r.t_centi_c = 2459;        /* 0x099b */
    r.rh_centi = 4922;         /* 0x133a */
    r.batt_valid = true;
    r.batt_mv = 2950;          /* 0x0b86 */
    r.batt_pct = 85;
    n = app_build_bthome_svc_data(&r, 7, out, sizeof(out));
    CHECK_EQ(n, sizeof(full));
    CHECK(memcmp(out, full, sizeof(full)) == 0);

    r.th_valid = false;
    n = app_build_bthome_svc_data(&r, 8, out, sizeof(out));
    CHECK_EQ(n, sizeof(no_th));
    CHECK(memcmp(out, no_th, sizeof(no_th)) == 0);

    r.th_valid = true;
    r.t_centi_c = -1234;       /* 0xfb2e */
    r.rh_centi = 12000;        /* clamped to 100.00 % = 0x2710 */
    n = app_build_bthome_svc_data(&r, 9, out, sizeof(out));
    CHECK(n == 16 && out[8] == 0x2e && out[9] == 0xfb && out[11] == 0x10 && out[12] == 0x27);

    CHECK_EQ(app_build_bthome_svc_data(&r, 9, out, 10), 0);   /* too small */
}

static void test_diag(void)
{
    uint8_t d[APP_DIAG_LEN];
    static const uint8_t exp[APP_DIAG_LEN] = {
        1, 0xEF, 0x40, 0x13, 0x00, 0x00, 0x08, 0x00, 1, APP_RESET_WDOG, 0x86, 0x0B
    };

    CHECK_EQ(app_flash_size_from_jedec(0xEF3012), 0x40000);     /* W25X20CL */
    CHECK_EQ(app_flash_size_from_jedec(0xC22813), 0x80000);     /* MX25R4035F (4 Mbit) */
    CHECK_EQ(app_flash_size_from_jedec(0x856013), 0x80000);
    CHECK_EQ(app_flash_size_from_jedec(0x000000), 0);
    CHECK_EQ(app_flash_size_from_jedec(0xFFFFFF), 0);
    CHECK_EQ(app_flash_size_from_jedec(0xFFFFFFFFu), 0);
    CHECK_EQ(app_flash_size_from_jedec(0xEF300F), 0);
    CHECK_EQ(app_flash_size_from_jedec(0xEF3019), 0);

    CHECK_EQ(app_reset_cause(0x18, 0x12345678u, 0), APP_RESET_POR);
    CHECK_EQ(app_reset_cause(0x18, APP_RESET_MARK_SW, ~APP_RESET_MARK_SW), APP_RESET_POR);
    CHECK_EQ(app_reset_cause(0x19, APP_RESET_MARK_SW, ~APP_RESET_MARK_SW), APP_RESET_SW);
    CHECK_EQ(app_reset_cause(0x19, APP_RESET_MARK_RUN, ~APP_RESET_MARK_RUN), APP_RESET_WDOG);
    CHECK_EQ(app_reset_cause(0x19, APP_RESET_MARK_RUN, APP_RESET_MARK_RUN), APP_RESET_UNKNOWN);
    CHECK_EQ(app_reset_cause(0x19, 0x11111111u, ~0x11111111u), APP_RESET_UNKNOWN);

    {
        app_diag_t v;
        static const uint8_t exp2[APP_DIAG_LEN - APP_DIAG_V1_LEN] = {
            0x03, 0x00, 0x00, 0x80, 0x00, 0x00, FFW_OP_ERASE, 0x2A, 0x05, APP_DISP_DRIVEN,
            APP_BUILD_MINIMAL | APP_BUILD_DEEP_PD, APP_PROG_EARLY_GUARD | APP_PROG_DB_READY,
            RC_MODE_SAFE, 4, RC_CB_VALID | RC_CB_SAFE | RC_F_HOLD_SEEN, 3,
            0x34, 0x12, 0x07, 0x00, 0xFF, 0xFF
        };
        memset(&v, 0, sizeof(v));
        v.jedec = 0xEF4013;
        v.rtc_vl = 1;
        v.reset_cause = APP_RESET_WDOG;
        v.batt_mv = 2950;
        v.fw_refused = 3;
        v.fw_last_addr = 0x8000;
        v.fw_last_op = FFW_OP_ERASE;
        v.hw0 = 0x2A;
        v.hw1 = 0x05;
        v.display = APP_DISP_DRIVEN;
        v.build = APP_BUILD_MINIMAL | APP_BUILD_DEEP_PD;
        v.progress = APP_PROG_EARLY_GUARD | APP_PROG_DB_READY;
        v.rc_mode = RC_MODE_SAFE;
        v.crash_count = 4;
        v.rc_flags = RC_CB_VALID | RC_CB_SAFE | RC_F_HOLD_SEEN;
        v.crash_at_boot = 3;
        v.eink_busy_end = 0x1234;
        v.eink_cap_end = 7;
        v.eink_not_armed = 0xFFFF;
        memset(d, 0xEE, sizeof(d));
        app_diag_encode(&v, d);
        /* format 4 = format 3 (= format 2 + bytes 24..27, format 2 = format 1 + bytes
         * 12..23) with byte 0 = 4 + bytes 28..33 (three u16 LE e-ink wait counters) */
        CHECK_EQ(d[0], 4);
        CHECK_EQ(APP_DIAG_V2_LEN, 24);
        CHECK_EQ(APP_DIAG_V3_LEN, 28);
        CHECK_EQ(APP_DIAG_LEN, 34);
        CHECK(memcmp(&d[1], &exp[1], APP_DIAG_V1_LEN - 1) == 0);
        CHECK(memcmp(&d[APP_DIAG_V1_LEN], exp2, sizeof(exp2)) == 0);
        v.fw_last_addr = 0xFFFFFFFFu;
        v.fw_refused = 0xFFFF;
        app_diag_encode(&v, d);
        CHECK(d[12] == 0xFF && d[13] == 0xFF && d[14] == 0xFF && d[17] == 0xFF);
    }

    /* the saturating counter behind DIAG 28..33 */
    CHECK_EQ(app_count_sat16(0), 1);
    CHECK_EQ(app_count_sat16(0x1234), 0x1235);
    CHECK_EQ(app_count_sat16(0xFFFE), 0xFFFF);
    CHECK_EQ(app_count_sat16(0xFFFF), 0xFFFF);
    CHECK_EQ(APP_EINK_WAIT_BUSY, 0);
    CHECK_EQ(APP_EINK_WAIT_CAP, 1);
    CHECK_EQ(APP_EINK_WAIT_NOT_ARMED, 2);
}

static void test_hwcfg(void)
{
    /* the types the driver has: WF, LN, W2, W3, A1 */
    static const uint8_t driven[] = { 0, 1, 2, 3, 6 };
    uint8_t rec[APP_HWCFG_LEN] = { 0x2A, 0x05, 1, 2, 3, 4, 5, 6, 7 };
    unsigned type, low, i;

    CHECK_EQ(APP_DISP_DRIVEN, 1);                                 /* DIAG byte 21 */
    CHECK_EQ(APP_DISP_SKIP_TYPE, 2);
    CHECK_EQ(APP_DISP_SKIP_NOREC, 3);
    for (type = 0; type < 16; type++) {
        uint8_t want = APP_DISP_SKIP_TYPE;
        for (i = 0; i < sizeof(driven); i++)
            if (driven[i] == type)
                want = APP_DISP_DRIVEN;
        for (low = 0; low < 16; low++) {                          /* the low nibble is no type */
            rec[1] = (uint8_t)(type << 4 | low);
            CHECK_EQ(app_hwcfg_display(true, rec), want);
            CHECK_EQ(app_hwcfg_display(false, rec), APP_DISP_SKIP_NOREC);
        }
    }
    memset(rec, 0xFF, sizeof(rec));
    CHECK_EQ(app_hwcfg_display(true, rec), APP_DISP_SKIP_NOREC);
    memset(rec, 0x00, sizeof(rec));
    CHECK_EQ(app_hwcfg_display(true, rec), APP_DISP_SKIP_NOREC);
    CHECK_EQ(app_hwcfg_display(false, rec), APP_DISP_SKIP_NOREC);
    rec[0] = 1;                                                   /* type 0, not blank */
    CHECK_EQ(app_hwcfg_display(true, rec), APP_DISP_DRIVEN);
}

static void dump_req(uint8_t *b, uint8_t region, uint32_t off, uint16_t len)
{
    b[0] = region;
    b[1] = (uint8_t)off; b[2] = (uint8_t)(off >> 8); b[3] = (uint8_t)(off >> 16);
    b[4] = (uint8_t)(off >> 24);
    b[5] = (uint8_t)len; b[6] = (uint8_t)(len >> 8);
}

static void test_dump(void)
{
    static const uint32_t sizes[APP_DUMP_NREGIONS] = { 0x80000, 0x20000, 0, 102 };
    uint8_t b[8];
    app_dump_req_t r;

    dump_req(b, APP_DUMP_FLASH, 0x38000, 0x1000);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_OK);
    CHECK(r.region == 0 && r.offset == 0x38000 && r.length == 0x1000);
    CHECK_EQ(app_dump_parse(b, 6, sizes, &r), APP_DUMP_BAD_REQ);
    CHECK_EQ(app_dump_parse(b, 8, sizes, &r), APP_DUMP_BAD_REQ);
    dump_req(b, APP_DUMP_FLASH, 0x7FF00, 0x100);                 /* last byte */
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_OK);
    dump_req(b, APP_DUMP_FLASH, 0x7FF00, 0x101);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_RANGE);
    dump_req(b, APP_DUMP_FLASH, 0x80000, 1);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_RANGE);
    dump_req(b, APP_DUMP_FLASH, 0xFFFFFFF0u, 0x20);              /* no wrap-around */
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_RANGE);
    dump_req(b, APP_DUMP_FLASH, 0, 0);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_BAD_REQ);
    dump_req(b, APP_DUMP_ROM, 0x1FFFF, 1);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_OK);
    dump_req(b, APP_DUMP_ROM, 0x1FFFF, 2);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_RANGE);
    dump_req(b, APP_DUMP_OTP, 0, 16);                            /* size 0 = not built */
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_UNAVAIL);
    dump_req(b, APP_DUMP_REGS, 96, 6);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_OK);
    dump_req(b, APP_DUMP_REGS, 96, 7);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_RANGE);
    dump_req(b, 4, 0, 1);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_BAD_REGION);
    dump_req(b, 0xFF, 0, 1);
    CHECK_EQ(app_dump_parse(b, 7, sizes, &r), APP_DUMP_BAD_REGION);

    CHECK_EQ(app_dump_cap(23), 20);
    CHECK_EQ(app_dump_cap(0), 20);
    CHECK_EQ(app_dump_cap(185), 182);
    CHECK_EQ(app_dump_cap(247), 240);
    CHECK_EQ(app_dump_cap(512), 240);
    CHECK_EQ(app_dump_chunk_len(1000, 240), 235);
    CHECK_EQ(app_dump_chunk_len(10, 240), 10);
    CHECK_EQ(app_dump_chunk_len(1000, 20), 15);
    CHECK_EQ(app_dump_chunk_len(1000, 5), 0);
    CHECK_EQ(app_dump_chunk_len(0, 240), 0);
}

/* ================================================================================ */

static void put32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}

static void make_layout(bg_layout_t *l, uint32_t o1, uint32_t o2)
{
    memset(l, 0, sizeof(*l));
    l->off[0] = o1;
    l->off[1] = o2;
}

static void test_bg_layout(void)
{
    uint8_t ph[12] = { 0x70, 0x52, 0, 0 };
    uint8_t hdr[64];
    uint32_t a, b;
    bg_layout_t l;
    bg_image_t img;

    put32(&ph[4], 0x8000); put32(&ph[8], 0x20000);
    CHECK(bg_parse_product_header(ph, &a, &b) && a == 0x8000 && b == 0x20000);
    ph[1] = 0x51;
    CHECK(!bg_parse_product_header(ph, &a, &b));
    ph[1] = 0x52;
    put32(&ph[8], 0x20040);                     /* unaligned: fine (only SUOTA erases) */
    CHECK(bg_parse_product_header(ph, &a, &b) && b == 0x20040);
    put32(&ph[8], 0x8000);                      /* same bank twice */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x37000);                     /* inside the protected area */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x1000);                      /* bootloader code (0..0x18AF) */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x1FC0);
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x2000);                      /* first sector after the bootloader */
    CHECK(bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x7000);                      /* was refused with the 32 KB assumption */
    CHECK(bg_parse_product_header(ph, &a, &b));
    put32(&ph[4], 0x4000); put32(&ph[8], 0x1F000);   /* the real layout */
    CHECK(bg_parse_product_header(ph, &a, &b) && a == 0x4000 && b == 0x1F000);
    put32(&ph[4], 0x1000); put32(&ph[8], 0x20000);
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[4], 0x8000); put32(&ph[8], 0x8020);    /* headers overlap */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x8040);                           /* adjacent headers */
    CHECK(bg_parse_product_header(ph, &a, &b));
    put32(&ph[4], 0x8000);
    put32(&ph[8], 0x38000);
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x80000);                     /* outside the accepted range */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x49000);                     /* stock config page */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x4A000);                     /* bond list */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x4C000);                     /* history ring */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x5E000);
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x4B000);                     /* production/test record */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x5F000);
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0);
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x39000);                     /* above the product header: protected */
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x3FFC0);
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x35FC0);                     /* header ends at 0x36000 */
    CHECK(bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x35FC1);
    CHECK(!bg_parse_product_header(ph, &a, &b));
    put32(&ph[8], 0x40000);
    CHECK(!bg_parse_product_header(ph, &a, &b));

    make_layout(&l, 0x8000, 0x20000);
    CHECK_EQ(bg_bank_capacity(&l, 0), 0x18000 - 64);
    CHECK_EQ(bg_bank_capacity(&l, 1), 0x36000 - 0x20000 - 64);
    make_layout(&l, 0x20000, 0x8000);
    CHECK_EQ(bg_bank_capacity(&l, 1), 0x18000 - 64);
    make_layout(&l, 0x39000, 0x8000);           /* not a layout (protected): nothing */
    CHECK_EQ(bg_bank_capacity(&l, 0), 0);
    make_layout(&l, 0x60000, 0x8000);           /* not a layout; never reads past it */
    CHECK_EQ(bg_bank_capacity(&l, 0), 0);
    make_layout(&l, 0x4000, 0x1F000);           /* the real layout */
    CHECK_EQ(bg_bank_capacity(&l, 0), 0x1B000 - 64);
    CHECK_EQ(bg_bank_capacity(&l, 1), 0x17000 - 64);
    CHECK_EQ(bg_boot_region_end(&l), 0x4000);
    make_layout(&l, 0x20000, 0x2000);
    CHECK_EQ(bg_boot_region_end(&l), 0x2000);

    CHECK(bg_in_protected(0x35FFF, 2) && !bg_in_protected(0x35FFF, 1));
    CHECK(bg_in_protected(0x38400, 9) && bg_in_protected(0x38FFF, 1));
    /* 0x36000 up to the end of flash is one region: also the gaps between the known
     * Xiaomi areas (0x39000-0x48FFF, the production/test record 0x4B000, 0x5F000-) */
    CHECK(bg_in_protected(0x39000, 1) && bg_in_protected(0x48FFF, 1));
    CHECK(bg_in_protected(0x4B000, 13) && bg_in_protected(0x4BFFF, 1));
    CHECK(bg_in_protected(0x5F000, 0x1000) && bg_in_protected(0x7FFFF, 1));
    CHECK(!bg_in_protected(0x8000, 0x2E000));
    CHECK(bg_in_protected(0x0, 0x36000));                  /* bootloader area */
    CHECK(bg_in_protected(0x1FFF, 1) && !bg_in_protected(0x2000, 0x34000));

    memset(hdr, 0xFF, sizeof(hdr));
    hdr[0] = 0x70; hdr[1] = 0x51; hdr[2] = 0xAA; hdr[3] = 5;
    put32(&hdr[4], 70556); put32(&hdr[8], 0x0AA68EC9);
    hdr[32] = 0x00;                             /* encryption: none (stock header) */
    bg_parse_image_header(hdr, 0x18000, &img);
    CHECK(img.valid && img.size_ok && img.imageid == 5 && img.code_size == 70556 &&
          img.crc == 0x0AA68EC9 && img.encryption == 0 && img.bootable);
    bg_parse_image_header(hdr, 1000, &img);
    CHECK(img.valid && !img.size_ok && !img.bootable);
    put32(&hdr[4], BG_MAX_CODE_SIZE);           /* the longest image the loader can load */
    bg_parse_image_header(hdr, 0x20000, &img);
    CHECK(img.size_ok && img.bootable);
    put32(&hdr[4], BG_MAX_CODE_SIZE + 1u);      /* would overwrite the running loader */
    bg_parse_image_header(hdr, 0x20000, &img);
    CHECK(img.valid && !img.size_ok && !img.bootable);
    put32(&hdr[4], 70556);
    hdr[32] = 0x01;                             /* AES image: CRC not checkable */
    bg_parse_image_header(hdr, 0x18000, &img);
    CHECK(img.valid && img.size_ok && img.encryption == 1 && !img.bootable);
    hdr[32] = 0xFF;
    bg_parse_image_header(hdr, 0x18000, &img);
    CHECK(!img.bootable);
    hdr[32] = 0x00;
    put32(&hdr[4], 0);                          /* empty image */
    bg_parse_image_header(hdr, 0x18000, &img);
    CHECK(img.valid && !img.size_ok && !img.bootable);
    put32(&hdr[4], 70556);
    hdr[2] = 0x00;
    bg_parse_image_header(hdr, 0x18000, &img);
    CHECK(!img.valid);
    hdr[2] = 0xAA; hdr[1] = 0x52;
    bg_parse_image_header(hdr, 0x18000, &img);
    CHECK(!img.valid);
}

/* Stock image (70556 B) in the other bank: accepted in every layout where it fits,
 * i.e. overlaps neither our bank, a stock data area nor the end of the flash. */
static void test_bg_capacity(void)
{
    const uint32_t stock = 70556u, ours = 46100u;
    uint32_t s, o;
    int accepted = 0, rejected = 0;

    for (s = 0x1000; s < BG_FLASH_SIZE; s += 0x1000) {
        for (o = 0x1000; o < BG_FLASH_SIZE; o += 0x1000) {
            uint8_t ph[12] = { 0x70, 0x52, 0, 0 };
            uint32_t a, b, s_end = s + 64u + stock, o_end = o + 64u + ours;
            bool fits, overlap, prot;
            bg_layout_t l;

            put32(&ph[4], s);
            put32(&ph[8], o);
            if (!bg_parse_product_header(ph, &a, &b))
                continue;
            overlap = s < o_end && o < s_end;
            if (overlap)
                continue;                        /* not a layout two valid images can have */
            make_layout(&l, s, o);
            prot = bg_in_protected(s, s_end - s);
            fits = !prot && s_end <= BG_BOOT_READ_LIMIT;
            CHECK_EQ(stock <= bg_bank_capacity(&l, 0), fits);
            if (fits)
                accepted++;
            else
                rejected++;
            /* the capacity never reaches into the other bank, a data area or past the end */
            {
                uint32_t cap = bg_bank_capacity(&l, 0);
                if (cap) {
                    uint32_t end = s + 64u + cap;
                    CHECK(end <= BG_FLASH_SIZE);
                    CHECK(!(o > s && end > o));
                    CHECK(!bg_in_protected(s, end - s));
                }
            }
        }
    }
    if (!(accepted > 500 && rejected > 0))
        printf("test_bg_capacity: accepted %d rejected %d\n", accepted, rejected);
    CHECK(accepted > 500 && rejected > 0);
    /* the classic SDK layouts */
    {
        bg_layout_t l;
        make_layout(&l, 0x8000, 0x20000);
        CHECK(bg_bank_capacity(&l, 0) >= stock && bg_bank_capacity(&l, 1) >= stock);
        make_layout(&l, 0x20000, 0x8000);
        CHECK(bg_bank_capacity(&l, 0) >= stock && bg_bank_capacity(&l, 1) >= stock);
        make_layout(&l, 0x10000, 0x20000);       /* stock at 0x10000 would hit 0x20000 */
        CHECK(bg_bank_capacity(&l, 0) < stock);
    }
}

static void test_bg_choice(void)
{
    bg_layout_t l;
    make_layout(&l, 0x8000, 0x20000);
    l.img[0].valid = l.img[1].valid = true;
    l.img[0].imageid = 1; l.img[1].imageid = 2;
    CHECK_EQ(bg_bootloader_choice(&l), 1);
    l.img[0].imageid = 2; l.img[1].imageid = 1;
    CHECK_EQ(bg_bootloader_choice(&l), 0);
    l.img[0].imageid = 5; l.img[1].imageid = 5;
    CHECK_EQ(bg_bootloader_choice(&l), 0);
    l.img[0].imageid = 0xFF; l.img[1].imageid = 0;
    CHECK_EQ(bg_bootloader_choice(&l), 1);
    l.img[0].imageid = 0; l.img[1].imageid = 0xFF;
    CHECK_EQ(bg_bootloader_choice(&l), 0);
    l.img[0].valid = false;
    CHECK_EQ(bg_bootloader_choice(&l), 1);
    l.img[1].valid = false;
    CHECK_EQ(bg_bootloader_choice(&l), -1);
    l.img[0].valid = true;
    CHECK_EQ(bg_bootloader_choice(&l), 0);
}

/* Simulated own header reserved bytes, programmed exactly like boot_guard.c does. */
static uint8_t res[31];

static void prog(uint8_t array_off, uint8_t idx)
{
    uint8_t off, nv;
    CHECK(bg_bit_program(array_off, idx, 0xFF, &off, &nv));     /* offset only */
    CHECK(bg_bit_program(array_off, idx, res[off - BG_HDR_RESERVED], &off, &nv));
    CHECK((nv & (uint8_t)~res[off - BG_HDR_RESERVED]) == 0);   /* only clears bits */
    res[off - BG_HDR_RESERVED] = nv;
}

/* One boot, as boot_guard.c runs it (bg_boot_plan): returns true if it rolls back.
 * phase: 0 = reset/power lost before the arm mark (1 s), 1 = between the arm and
 * survive marks, 2 = survived. por = the boot started from a power-on reset; any
 * other boot (watchdog, SW reset) arms at boot. */
static bool sim_boot_r(int phase, bool por)
{
    bg_count_t c;
    bg_plan_t p;
    bool armed = false;

    bg_count_eval(res, &c);
    CHECK(c.state != BG_CNT_BAD);
    bg_boot_plan(true, &c, por, &p);
    CHECK_EQ(p.reason, c.state == BG_CNT_OK ? BG_REASON_ACTIVE :
                       (c.state == BG_CNT_FULL ? BG_REASON_CNT_FULL : BG_REASON_CNT_BAD));
    if (p.rollback)
        return true;
    if (!p.count)
        return false;
    if (p.arm_now) {
        prog(BG_ATTEMPTS_OFF, c.used);
        armed = true;
    }
    if (phase >= 1 && !armed) {
        prog(BG_ATTEMPTS_OFF, c.used);
        armed = true;
    }
    if (phase >= 2 && armed)
        prog(BG_SURVIVED_OFF, c.used);
    return false;
}

static bool sim_boot(int phase)
{
    return sim_boot_r(phase, true);
}

static void test_bg_counter(void)
{
    bg_count_t c;
    int i;

    memset(res, 0xFF, sizeof(res));
    bg_count_eval(res, &c);
    CHECK(c.state == BG_CNT_OK && c.used == 0 && !c.rollback && c.fail_streak == 0 &&
          !c.ever_survived);

    /* gesture: three quick power cycles (removed between 1 s and 15 s) */
    CHECK(!sim_boot(1));
    CHECK(!sim_boot(1));
    bg_count_eval(res, &c);
    CHECK(c.used == 2 && c.fail_streak == 2 && !c.rollback);
    CHECK(!sim_boot(1));
    CHECK(sim_boot(2));                 /* 4th insertion rolls back */

    /* removals before the arm mark (contact bounce, < 1 s) are not counted */
    memset(res, 0xFF, sizeof(res));
    for (i = 0; i < 10; i++)
        CHECK(!sim_boot(0));
    bg_count_eval(res, &c);
    CHECK(c.used == 0);

    /* a survived boot in between resets the streak */
    memset(res, 0xFF, sizeof(res));
    CHECK(!sim_boot(1));
    CHECK(!sim_boot(1));
    CHECK(!sim_boot(2));
    CHECK(!sim_boot(1));
    CHECK(!sim_boot(1));
    bg_count_eval(res, &c);
    CHECK(c.fail_streak == 2 && c.ever_survived && !c.rollback);
    CHECK(!sim_boot(1));
    CHECK(sim_boot(2));

    /* crash/hang before 1 s after a non-power-on reset is counted: power-on boot hangs
     * (not counted), then 3 watchdog resets hang too -> the 4th watchdog boot rolls back */
    memset(res, 0xFF, sizeof(res));
    CHECK(!sim_boot_r(0, true));
    CHECK(!sim_boot_r(0, false));
    CHECK(!sim_boot_r(0, false));
    bg_count_eval(res, &c);
    CHECK(c.used == 2 && c.fail_streak == 2 && !c.rollback);
    CHECK(!sim_boot_r(0, false));
    CHECK(sim_boot_r(0, false));

    /* mixed: quick power cycles and early watchdog resets add up */
    memset(res, 0xFF, sizeof(res));
    CHECK(!sim_boot_r(1, true));
    CHECK(!sim_boot_r(0, false));
    CHECK(!sim_boot_r(1, true));
    CHECK(sim_boot_r(2, true));

    /* deliberate SW resets (REBOOT) after the survive mark never accumulate */
    memset(res, 0xFF, sizeof(res));
    for (i = 0; i < 10; i++)
        CHECK(!sim_boot_r(2, false));
    bg_count_eval(res, &c);
    CHECK(c.used == 10 && c.fail_streak == 0 && c.ever_survived);

    /* REBOOT inside the 1..15 s window: the survived bit is programmed first (phase 2) */
    memset(res, 0xFF, sizeof(res));
    for (i = 0; i < 5; i++)
        CHECK(!sim_boot_r(2, false));

    /* battery bounce (power-on resets within the first second) still never counts */
    memset(res, 0xFF, sizeof(res));
    for (i = 0; i < 10; i++)
        CHECK(!sim_boot_r(0, true));
    bg_count_eval(res, &c);
    CHECK(c.used == 0);

    /* a survived boot after early watchdog resets resets the streak */
    memset(res, 0xFF, sizeof(res));
    CHECK(!sim_boot_r(0, false));
    CHECK(!sim_boot_r(0, false));
    CHECK(!sim_boot_r(2, false));
    CHECK(!sim_boot_r(0, false));
    CHECK(!sim_boot_r(0, false));
    bg_count_eval(res, &c);
    CHECK(c.fail_streak == 2 && !c.rollback);

    /* normal life: always survives; counters run out -> FULL, never rolls back */
    memset(res, 0xFF, sizeof(res));
    for (i = 0; i < (int)BG_NBITS; i++)
        CHECK(!sim_boot(2));
    bg_count_eval(res, &c);
    CHECK(c.state == BG_CNT_FULL && !c.rollback && c.used == BG_NBITS);
    CHECK(!sim_boot(1));

    /* full arrays with failures at the end: still no rollback (stop counting) */
    memset(res, 0xFF, sizeof(res));
    for (i = 0; i < (int)BG_NBITS - 3; i++)
        CHECK(!sim_boot(2));
    for (i = 0; i < 3; i++)
        CHECK(!sim_boot(1));
    bg_count_eval(res, &c);
    CHECK(c.state == BG_CNT_FULL && !c.rollback);

    /* states we never produce: leave alone */
    memset(res, 0xFF, sizeof(res));
    res[0] = 0xFD;                      /* attempt bit 1 without bit 0 */
    bg_count_eval(res, &c);
    CHECK(c.state == BG_CNT_BAD && !c.rollback);
    memset(res, 0xFF, sizeof(res));
    res[0] = 0xFE;
    res[15] = 0xFD;                     /* survived bit 1 but only 1 attempt */
    bg_count_eval(res, &c);
    CHECK(c.state == BG_CNT_BAD);
    memset(res, 0x00, sizeof(res));     /* e.g. header written by another tool */
    bg_count_eval(res, &c);
    CHECK(c.state == BG_CNT_FULL && !c.rollback);
    memset(res, 0xFF, sizeof(res));
    res[30] = 0x00;                     /* header byte 63 is not used */
    bg_count_eval(res, &c);
    CHECK(c.state == BG_CNT_OK);
}

static void test_bg_writes(void)
{
    bg_layout_t l;
    uint8_t off, nv;

    CHECK(bg_bit_program(BG_ATTEMPTS_OFF, 0, 0xFF, &off, &nv) && off == 33 && nv == 0xFE);
    CHECK(bg_bit_program(BG_ATTEMPTS_OFF, 9, 0xFF, &off, &nv) && off == 34 && nv == 0xFD);
    CHECK(bg_bit_program(BG_SURVIVED_OFF, 119, 0xFF, &off, &nv) && off == 62 && nv == 0x7F);
    CHECK(!bg_bit_program(BG_ATTEMPTS_OFF, 120, 0xFF, &off, &nv));
    CHECK(!bg_bit_program(BG_HDR_VALIDFLAG, 0, 0xFF, &off, &nv));

    make_layout(&l, 0x8000, 0x20000);
    CHECK(bg_write_allowed(&l, 0, 0x8002, 0xAA, 0x00));
    CHECK(!bg_write_allowed(&l, 0, 0x8002, 0xAA, 0x0A));
    CHECK(!bg_write_allowed(&l, 0, 0x8002, 0x00, 0x00));
    CHECK(!bg_write_allowed(&l, 0, 0x8002, 0xFF, 0x00));
    CHECK(bg_write_allowed(&l, 0, 0x8021, 0xFF, 0xFE));
    CHECK(bg_write_allowed(&l, 0, 0x803E, 0xFF, 0x7F));
    CHECK(!bg_write_allowed(&l, 0, 0x803F, 0xFF, 0xFE));    /* byte 63 */
    CHECK(!bg_write_allowed(&l, 0, 0x8020, 0xFF, 0xFE));    /* encryption byte */
    CHECK(!bg_write_allowed(&l, 0, 0x8000, 0x70, 0x00));    /* signature */
    CHECK(!bg_write_allowed(&l, 0, 0x8003, 0xFF, 0xFE));    /* imageid */
    CHECK(!bg_write_allowed(&l, 0, 0x8040, 0xFF, 0xFE));    /* code */
    CHECK(!bg_write_allowed(&l, 0, 0x20002, 0xAA, 0x00));   /* other bank */
    CHECK(!bg_write_allowed(&l, 0, 0x20021, 0xFF, 0xFE));
    CHECK(!bg_write_allowed(&l, 0, 0x8021, 0xFE, 0xFF));    /* would set a bit */
    CHECK(!bg_write_allowed(&l, 0, 0x8021, 0xFE, 0xFE));    /* no change */
    CHECK(!bg_write_allowed(&l, 0, 0x38000, 0x70, 0x00));   /* product header */
    CHECK(!bg_write_allowed(&l, 2, 0x8002, 0xAA, 0x00));
    CHECK(bg_write_allowed(&l, 1, 0x20002, 0xAA, 0x00));
    CHECK(bg_write_allowed(&l, 1, 0x20030, 0xFF, 0xEF));
    CHECK(!bg_write_allowed(&l, 1, 0x8002, 0xAA, 0x00));
    make_layout(&l, 0x37000, 0x8000);                       /* own bank in protected area */
    CHECK(!bg_write_allowed(&l, 0, 0x37002, 0xAA, 0x00));
    make_layout(&l, 0x4C000, 0x8000);
    CHECK(!bg_write_allowed(&l, 0, 0x4C021, 0xFF, 0xFE));
    make_layout(&l, 0x49000, 0x8000);
    CHECK(!bg_write_allowed(&l, 0, 0x49002, 0xAA, 0x00));
    make_layout(&l, 0x4B000, 0x8000);           /* above the bootloader's read limit */
    CHECK(!bg_write_allowed(&l, 0, 0x4B002, 0xAA, 0x00));
    make_layout(&l, 0x8000, 0x8000);
    CHECK(!bg_write_allowed(&l, 0, 0x8002, 0xAA, 0x00));
    make_layout(&l, 0x8000, 0x8020);            /* overlapping headers */
    CHECK(!bg_write_allowed(&l, 0, 0x8002, 0xAA, 0x00));
    make_layout(&l, 0x4000, 0x1F000);           /* the real layout, MINIMAL in bank 1 */
    CHECK(bg_write_allowed(&l, 0, 0x4002, 0xAA, 0x00));
    CHECK(bg_write_allowed(&l, 0, 0x4021, 0xFF, 0xFE));
    CHECK(!bg_write_allowed(&l, 0, 0x1F002, 0xAA, 0x00));  /* stock */
    CHECK(!bg_write_allowed(&l, 0, 0x0002, 0x00, 0x00));
    CHECK(!bg_write_allowed(&l, 0, 0x3FFF, 0xFF, 0xFE));   /* below our bank */
    make_layout(&l, 0x4800, 0x1F000);           /* unaligned bank: header writes still OK */
    CHECK(bg_write_allowed(&l, 0, 0x4802, 0xAA, 0x00));
    make_layout(&l, 0x2000, 0x1F000);           /* lowest possible bank */
    CHECK(bg_write_allowed(&l, 0, 0x2002, 0xAA, 0x00));
    make_layout(&l, 0x1000, 0x1F000);           /* bootloader code */
    CHECK(!bg_write_allowed(&l, 0, 0x1002, 0xAA, 0x00));
}

static void test_bg_plan(void)
{
    bg_count_t c;
    bg_plan_t p;

    memset(&c, 0, sizeof(c));
    c.state = BG_CNT_OK;
    bg_boot_plan(true, &c, true, &p);
    CHECK(p.reason == BG_REASON_ACTIVE && p.count && !p.arm_now && !p.rollback);
    bg_boot_plan(true, &c, false, &p);
    CHECK(p.reason == BG_REASON_ACTIVE && p.count && p.arm_now && !p.rollback);
    c.rollback = true;
    c.fail_streak = 3;
    bg_boot_plan(true, &c, true, &p);
    CHECK(p.rollback && p.count);
    bg_boot_plan(false, &c, false, &p);           /* nothing to roll back to */
    CHECK(p.reason == BG_REASON_OTHER_INVALID && !p.rollback && !p.count && !p.arm_now);
    c.rollback = false;
    c.state = BG_CNT_FULL;
    bg_boot_plan(true, &c, false, &p);
    CHECK(p.reason == BG_REASON_CNT_FULL && !p.count && !p.arm_now && !p.rollback);
    c.state = BG_CNT_BAD;
    c.rollback = true;                           /* never acted on in a BAD state */
    bg_boot_plan(true, &c, false, &p);
    CHECK(p.reason == BG_REASON_CNT_BAD && !p.count && !p.rollback);

    CHECK(bg_vbat_ok(0));                        /* no measurement yet */
    CHECK(bg_vbat_ok(2400) && bg_vbat_ok(3000));
    CHECK(!bg_vbat_ok(2399) && !bg_vbat_ok(1800));

    CHECK_EQ(bg_suota_bank(1, 0), 1);            /* receiver's choice -> our bank */
    CHECK_EQ(bg_suota_bank(1, 2), 1);            /* the stock bank -> our bank */
    CHECK_EQ(bg_suota_bank(2, 1), 2);
    CHECK_EQ(bg_suota_bank(2, 2), 2);
    CHECK_EQ(bg_suota_bank(0, 0), 0);            /* unknown: SDK default kept */
    CHECK_EQ(bg_suota_bank(0, 2), 2);
    CHECK_EQ(bg_suota_bank(3, 1), 1);
}

/* What the other bank is to us, and where a SUOTA upload may go. */
static void test_bg_other(void)
{
    bg_image_t img;
    memset(&img, 0, sizeof(img));

    /* bootable + CRC verified: the fallback, never the target */
    img.valid = img.size_ok = img.bootable = true;
    img.code_size = 70556;
    CHECK_EQ(bg_other_class(&img, 0x1F000, BG_CRC_MATCH), BG_OTHER_FALLBACK);
    CHECK_EQ(bg_other_class(&img, 0x1F000, BG_CRC_MISMATCH), BG_OTHER_FREE);
    CHECK_EQ(bg_other_class(&img, 0x1F000, BG_CRC_UNCHECKED), BG_OTHER_UNKNOWN);
    /* size beyond our capacity bound but loadable: not proven either way */
    img.size_ok = img.bootable = false;
    CHECK_EQ(bg_other_class(&img, 0x1F000, BG_CRC_MATCH), BG_OTHER_UNKNOWN);
    CHECK_EQ(bg_other_class(&img, 0x1F000, BG_CRC_MISMATCH), BG_OTHER_FREE);
    /* the loader cannot load it: free whatever the CRC */
    img.code_size = 0;
    CHECK_EQ(bg_other_class(&img, 0x1F000, BG_CRC_UNCHECKED), BG_OTHER_FREE);
    img.code_size = BG_MAX_CODE_SIZE + 1u;
    CHECK_EQ(bg_other_class(&img, 0x8000, BG_CRC_UNCHECKED), BG_OTHER_FREE);
    img.code_size = 0x40000u - 0x39000u - 64u;  /* ends exactly at the read limit */
    CHECK_EQ(bg_other_class(&img, 0x39000, BG_CRC_UNCHECKED), BG_OTHER_UNKNOWN);
    img.code_size++;
    CHECK_EQ(bg_other_class(&img, 0x39000, BG_CRC_UNCHECKED), BG_OTHER_FREE);
    CHECK_EQ(bg_other_class(&img, 0xFFFFFFF0u, BG_CRC_UNCHECKED), BG_OTHER_FREE);
    /* AES: the bootloader decrypts it, we cannot check it */
    img.code_size = 70556;
    img.encryption = 1;
    CHECK_EQ(bg_other_class(&img, 0x1F000, BG_CRC_MISMATCH), BG_OTHER_UNKNOWN);
    /* invalid header ('pQ' / 0xAA): the bootloader skips it */
    img.valid = false;
    CHECK_EQ(bg_other_class(&img, 0x1F000, BG_CRC_UNCHECKED), BG_OTHER_FREE);

    CHECK_EQ(bg_suota_target(0, BG_OTHER_FALLBACK, BG_CRC_UNCHECKED), 0);
    CHECK_EQ(bg_suota_target(1, BG_OTHER_FALLBACK, BG_CRC_MISMATCH), 1);
    CHECK_EQ(bg_suota_target(0, BG_OTHER_FREE, BG_CRC_MATCH), 1);
    CHECK_EQ(bg_suota_target(1, BG_OTHER_FREE, BG_CRC_MATCH), 0);
    CHECK_EQ(bg_suota_target(0, BG_OTHER_FREE, BG_CRC_MISMATCH), -1);
    CHECK_EQ(bg_suota_target(0, BG_OTHER_FREE, BG_CRC_UNCHECKED), -1);
    CHECK_EQ(bg_suota_target(0, BG_OTHER_UNKNOWN, BG_CRC_MATCH), -1);
    CHECK_EQ(bg_suota_target(2, BG_OTHER_FALLBACK, BG_CRC_MATCH), -1);
}

/* "Always a way back": on every layout the guard accepts with sector-aligned banks, a
 * running image of ours keeps one path to the stock image over BLE: the other bank is
 * the fallback (ROLLBACK, and SUOTA into our bank keeps it), or it is free and SUOTA
 * can put an image there without touching our bank. */
static void test_bg_way_back(void)
{
    uint32_t a, b;
    int layouts = 0;
    for (a = 0x1000; a < BG_BOOT_READ_LIMIT; a += 0x1000) {
        for (b = 0x1000; b < BG_BOOT_READ_LIMIT; b += 0x1000) {
            bg_layout_t l;
            uint8_t own;
            if (!bg_layout_offsets_ok(a, b))
                continue;
            make_layout(&l, a, b);
            layouts++;
            for (own = 0; own < 2u; own++) {
                uint32_t lo = 0, hi = 0;
                int t = bg_suota_target(own, BG_OTHER_FALLBACK, BG_CRC_UNCHECKED);
                CHECK(t == own && ffw_suota_window(&l, (uint8_t)t, &lo, &hi));
                CHECK(lo == l.off[own] && hi <= BG_BOOT_READ_LIMIT &&
                      hi - lo <= 0x17000u && !(l.off[own ^ 1u] > lo && hi > l.off[own ^ 1u]));
                CHECK(bg_write_allowed(&l, own, l.off[own] + 2u, 0xAA, 0x00));  /* ROLLBACK */
                t = bg_suota_target(own, BG_OTHER_FREE, BG_CRC_MATCH);
                CHECK(t == (own ^ 1) && ffw_suota_window(&l, (uint8_t)t, &lo, &hi));
                CHECK(lo == l.off[own ^ 1u] && !(l.off[own] > lo && hi > l.off[own]));
            }
        }
    }
    CHECK(layouts > 1000);
}

static void test_bg_status(void)
{
    bg_status_t st;
    uint8_t out[BG_STATUS_LEN + 1];
    unsigned i;

    memset(&st, 0, sizeof(st));
    st.own_plus1 = 2;
    st.own_imageid = 6;
    st.other_valid = true;
    st.other_imageid = 5;
    memcpy(st.other_version, "0097\0\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff", 16);
    st.gesture = true;
    st.ever_survived = true;
    st.off1 = 0x8000;
    st.off2 = 0x20000;
    st.flags = BG_SF_ARMED | BG_SF_POR | BG_SF_ACTIVE;
    st.reason = BG_REASON_ACTIVE;
    st.used = 7;
    st.streak = 2;
    memset(out, 0xEE, sizeof(out));
    bg_status_encode(&st, out);
    CHECK_EQ(out[BG_STATUS_LEN], 0xEE);          /* no overrun */
    CHECK_EQ(out[0], 2);
    CHECK(out[1] == 2 && out[2] == 6 && out[3] == 1 && out[4] == 5);
    CHECK(memcmp(&out[5], "0097", 5) == 0 && out[10] == 0xFF);
    CHECK_EQ(out[21], 0x03);
    CHECK(out[22] == 0x00 && out[23] == 0x80 && out[24] == 0 && out[25] == 0);
    CHECK(out[26] == 0x00 && out[27] == 0x00 && out[28] == 0x02 && out[29] == 0);
    CHECK_EQ(out[30], BG_SF_ACTIVE | BG_SF_ARMED | BG_SF_POR);
    CHECK(out[31] == 0 && out[32] == 7 && out[33] == 2);

    /* inactive: bit0 follows the reason, not the caller's flags */
    st.flags = BG_SF_ACTIVE | BG_SF_SURVIVED;
    st.reason = BG_REASON_SUOTA;
    st.gesture = false;
    bg_status_encode(&st, out);
    CHECK_EQ(out[30], BG_SF_SURVIVED);
    CHECK(out[31] == BG_REASON_SUOTA && out[21] == 0x02);

    /* own bank unknown: format-1 fields zeroed as before, offsets still reported */
    st.own_plus1 = 0;
    st.reason = BG_REASON_OWN_UNKNOWN;
    bg_status_encode(&st, out);
    CHECK(out[1] == 0 && out[2] == 0 && out[3] == 0 && out[4] == 0);
    for (i = 5; i < 21; i++)
        CHECK_EQ(out[i], 0);
    CHECK(out[23] == 0x80 && out[31] == BG_REASON_OWN_UNKNOWN && (out[30] & 1) == 0);
    CHECK_EQ(BG_STATUS_V1_LEN, 22);
}

static void test_crc(void)
{
    static const uint8_t s[] = "123456789";
    uint32_t c = bg_crc32_update(0, s, 9);
    CHECK_EQ(c, 0xCBF43926u);
    c = bg_crc32_update(bg_crc32_update(0, s, 4), s + 4, 5);
    CHECK_EQ(c, 0xCBF43926u);
    CHECK_EQ(bg_crc32_update(0, s, 0), 0);
    /* table-driven == the bitwise definition, over every byte value and odd splits */
    {
        uint8_t buf[600];
        uint32_t ref = 0xFFFFFFFFu, got;
        unsigned i, k;
        for (i = 0; i < sizeof(buf); i++)
            buf[i] = (uint8_t)(i * 7u + (i >> 8));
        for (i = 0; i < sizeof(buf); i++) {
            ref ^= buf[i];
            for (k = 0; k < 8; k++)
                ref = (ref >> 1) ^ (0xEDB88320u & (uint32_t)-(int32_t)(ref & 1u));
        }
        ref = ~ref;
        CHECK_EQ(bg_crc32_update(0, buf, sizeof(buf)), ref);
        got = bg_crc32_update(bg_crc32_update(bg_crc32_update(0, buf, 1), buf + 1, 255),
                              buf + 256, sizeof(buf) - 256);
        CHECK_EQ(got, ref);
    }
}

static void make_hdr(uint8_t h[BG_IMG_HDR_LEN], uint32_t size, uint32_t crc)
{
    memset(h, 0xFF, BG_IMG_HDR_LEN);
    h[0] = 0x70;
    h[1] = 0x51;
    h[2] = BG_VALID_IMAGE;
    h[3] = 4;
    h[4] = (uint8_t)size; h[5] = (uint8_t)(size >> 8); h[6] = (uint8_t)(size >> 16); h[7] = 0;
    h[8] = (uint8_t)crc; h[9] = (uint8_t)(crc >> 8); h[10] = (uint8_t)(crc >> 16);
    h[11] = (uint8_t)(crc >> 24);
    memcpy(&h[12], "0097", 4);
    h[BG_HDR_ENCRYPTION] = 0;
}

static void test_bg_cache(void)
{
    bg_crc_cache_t c;
    bg_image_t img;
    uint8_t h[BG_IMG_HDR_LEN], h2[BG_IMG_HDR_LEN];
    const uint32_t cap = 0x16000u, off = 0x1F000u;
    unsigned i;

    memset(&c, 0, sizeof(c));
    make_hdr(h, 70556u, 0x12345678u);
    bg_parse_image_header(h, cap, &img);
    CHECK(bg_crc_checkable(&img, off));
    /* nothing stored yet: no result */
    CHECK_EQ(bg_cache_lookup(&c, h, cap, off), -1);
    bg_cache_store(&c, h, BG_CRC_MATCH);
    CHECK_EQ(bg_cache_lookup(&c, h, cap, off), BG_CRC_MATCH);
    bg_cache_store(&c, h, BG_CRC_MISMATCH);
    CHECK_EQ(bg_cache_lookup(&c, h, cap, off), BG_CRC_MISMATCH);
    bg_cache_store(&c, h, BG_CRC_MATCH);
    /* any change in header bytes 0..32 voids it (validflag, id, size, CRC, version,
     * timestamp, encryption); bytes 33..63 (our counters) do not */
    for (i = 0; i < BG_IMG_HDR_LEN; i++) {
        memcpy(h2, h, sizeof(h2));
        h2[i] ^= 0x01u;
        bg_parse_image_header(h2, cap, &img);
        if (i >= BG_CACHE_HDR_LEN)
            CHECK_EQ(bg_cache_lookup(&c, h2, cap, off), BG_CRC_MATCH);
        else if (bg_crc_checkable(&img, off))
            CHECK_EQ(bg_cache_lookup(&c, h2, cap, off), -1);
        else
            CHECK_EQ(bg_cache_lookup(&c, h2, cap, off), BG_CRC_UNCHECKED);
    }
    /* dropped (valid = 0): no result */
    c.valid = 0;
    CHECK_EQ(bg_cache_lookup(&c, h, cap, off), -1);
    /* a stored UNCHECKED is no result either */
    bg_cache_store(&c, h, BG_CRC_UNCHECKED);
    CHECK_EQ(bg_cache_lookup(&c, h, cap, off), -1);
    /* not CRC-checkable images never need the cache: what check_bank() would report */
    memset(&c, 0, sizeof(c));
    memset(h2, 0xFF, sizeof(h2));                       /* erased bank */
    CHECK_EQ(bg_cache_lookup(&c, h2, cap, off), BG_CRC_UNCHECKED);
    memcpy(h2, h, sizeof(h2));
    h2[BG_HDR_ENCRYPTION] = 1;                          /* AES */
    CHECK_EQ(bg_cache_lookup(&c, h2, cap, off), BG_CRC_UNCHECKED);
    make_hdr(h2, 0, 0);                                 /* empty code */
    CHECK_EQ(bg_cache_lookup(&c, h2, cap, off), BG_CRC_UNCHECKED);
    make_hdr(h2, BG_MAX_CODE_SIZE + 1u, 0);             /* the loader cannot load it */
    CHECK_EQ(bg_cache_lookup(&c, h2, cap, off), BG_CRC_UNCHECKED);
    make_hdr(h2, 0x2000u, 0);                           /* ends beyond 0x40000 */
    CHECK_EQ(bg_cache_lookup(&c, h2, cap, 0x3F000u), BG_CRC_UNCHECKED);
    CHECK_EQ(bg_cache_lookup(&c, h2, cap, 0x3E000u - 64u), -1);   /* ends exactly there */
    /* same rule as bg_other_class(): a checkable image with no result is UNKNOWN, i.e.
     * never FALLBACK without a stored MATCH for exactly this header */
    bg_parse_image_header(h, cap, &img);
    CHECK_EQ(bg_other_class(&img, off, BG_CRC_UNCHECKED), BG_OTHER_UNKNOWN);
}

/* ================================================================================ */

static void ffw_state(ffw_state_t *s, uint32_t o1, uint32_t o2, uint8_t own, bool suota)
{
    memset(s, 0, sizeof(*s));
    make_layout(&s->layout, o1, o2);
    s->layout_ok = true;
    s->own = own;
    s->suota = suota;
    s->target = own;
    if (suota)
        CHECK(ffw_suota_window(&s->layout, own, &s->win_lo, &s->win_hi));
}

static void test_ffw_window(void)
{
    bg_layout_t l;
    uint32_t lo, hi;

    make_layout(&l, 0x8000, 0x20000);
    CHECK(ffw_suota_window(&l, 1, &lo, &hi) && lo == 0x20000 && hi == 0x36000); /* protected */
    /* 64 + BG_MAX_CODE_SIZE rounded up to a sector: 0x17000 (no longer image can boot) */
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && lo == 0x8000 && hi == 0x1F000);
    CHECK(!ffw_suota_window(&l, 2, &lo, &hi));
    make_layout(&l, 0x20000, 0x8000);
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && lo == 0x20000 && hi == 0x36000);
    make_layout(&l, 0x39000, 0x8000);                 /* inside the Xiaomi data: none */
    CHECK(!ffw_suota_window(&l, 0, &lo, &hi));
    make_layout(&l, 0x30000, 0x8000);                 /* up to the Xiaomi data 0x36000 */
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && lo == 0x30000 && hi == 0x36000);
    make_layout(&l, 0x10000, 0x20000);                /* next bank closer than 0x17000 */
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && lo == 0x10000 && hi == 0x20000);
    make_layout(&l, 0x4B000, 0x8000);                 /* the bootloader never reads there */
    CHECK(!ffw_suota_window(&l, 0, &lo, &hi));
    make_layout(&l, 0x5F000, 0x8000);
    CHECK(!ffw_suota_window(&l, 0, &lo, &hi));
    make_layout(&l, 0x4000, 0x1F000);                 /* the real layout */
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && lo == 0x4000 && hi == 0x1B000);
    CHECK(ffw_suota_window(&l, 1, &lo, &hi) && lo == 0x1F000 && hi == 0x36000);
    make_layout(&l, 0x4800, 0x1F000);                 /* unaligned bank: no erase window */
    CHECK(!ffw_suota_window(&l, 0, &lo, &hi));
    CHECK(ffw_suota_window(&l, 1, &lo, &hi) && lo == 0x1F000 && hi == 0x36000);
    make_layout(&l, 0x8000, 0x8000);
    CHECK(!ffw_suota_window(&l, 0, &lo, &hi));
    make_layout(&l, 0, 0x20000);
    CHECK(!ffw_suota_window(&l, 1, &lo, &hi));
    make_layout(&l, 0x8000, 0x20040);                 /* unaligned */
    CHECK(!ffw_suota_window(&l, 1, &lo, &hi));
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && hi == 0x1F000);
    make_layout(&l, 0x8000, 0x37000);                 /* inside a protected region */
    CHECK(!ffw_suota_window(&l, 1, &lo, &hi));
    make_layout(&l, 0x8000, 0x80000);
    CHECK(!ffw_suota_window(&l, 1, &lo, &hi));
    /* CBMC F1/F5: a corrupt product header must never open a window over the
     * bootloader [0, 0x2000) (0x18B0 bytes) nor below the lowest bank */
    make_layout(&l, 0x8000, 0x2000);                  /* lowest bank right after it */
    CHECK(ffw_suota_window(&l, 1, &lo, &hi) && lo == 0x2000 && hi == 0x8000);
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && lo == 0x8000);
    make_layout(&l, 0x7000, 0x20000);
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && lo == 0x7000 && hi == 0x1E000);
    make_layout(&l, 0x1000, 0x20000);
    CHECK(!ffw_suota_window(&l, 1, &lo, &hi));
    CHECK(!ffw_suota_window(&l, 0, &lo, &hi));
    make_layout(&l, 0x0000, 0x20000);
    CHECK(!ffw_suota_window(&l, 1, &lo, &hi));
    CHECK(bg_in_protected(0x0000, 1) && bg_in_protected(0x1FFF, 1) && !bg_in_protected(0x2000, 1));

    CHECK_EQ(ffw_erase_size(0x20), 0x1000);
    CHECK_EQ(ffw_erase_size(0x52), 0x8000);
    CHECK_EQ(ffw_erase_size(0xD8), 0x10000);
    CHECK_EQ(ffw_erase_size(0xC7), 0);
    CHECK_EQ(ffw_erase_size(0x81), 0);
}

/* The product header (0x38000) and every other Xiaomi byte from 0x36000 to the end of
 * flash (incl. the production/test record at 0x4B000) are never written: no boot-guard
 * bit-clear, no firewall ALLOW for any op, in or out of a SUOTA session, for every bank
 * of a set of layouts (SDK-like, the real one, banks just below 0x36000). */
static void test_xiaomi_data_never_written(void)
{
    static const uint32_t lay[][2] = {
        { 0x8000, 0x20000 }, { 0x20000, 0x8000 }, { 0x4000, 0x1F000 }, { 0x1F000, 0x4000 },
        { 0x2000, 0x1F000 }, { 0x4000, 0x35000 }, { 0x35000, 0x4000 },
    };
    static const uint32_t probe[] = {
        0x36000, 0x37FFF, 0x38000, 0x38001, 0x38004, 0x38008, 0x3800B, 0x38400, 0x39000,
        0x3F000, 0x40000, 0x49000, 0x4A000, 0x4B000, 0x4B00C, 0x4C000, 0x5EFFF, 0x5F000,
        0x7F000, 0x7FFFF,
    };
    static const uint32_t lens[] = { 1, 2, 64, 0x1000, 0x8000, 0x10000 };
    ffw_state_t s;
    bg_layout_t l;
    unsigned i, j, k, own, suota, cur, nv;
    for (i = 0; i < sizeof(lay) / sizeof(lay[0]); i++) {
        make_layout(&l, lay[i][0], lay[i][1]);
        CHECK(bg_layout_offsets_ok(lay[i][0], lay[i][1]));
        for (own = 0; own < 2; own++) {
            for (j = 0; j < sizeof(probe) / sizeof(probe[0]); j++)
                for (cur = 0; cur < 256; cur += 0x55)
                    for (nv = 0; nv < 256; nv += 0x11)
                        CHECK(!bg_write_allowed(&l, (uint8_t)own, probe[j], (uint8_t)cur,
                                                (uint8_t)nv));
            for (suota = 0; suota < 2; suota++) {
                memset(&s, 0, sizeof(s));
                s.layout = l;
                s.layout_ok = true;
                s.own = (uint8_t)own;
                s.target = (uint8_t)own;
                s.suota = suota != 0;
                if (s.suota && !ffw_suota_window(&l, (uint8_t)own, &s.win_lo, &s.win_hi))
                    continue;
                if (s.suota)
                    CHECK(s.win_hi <= 0x36000u);
                for (j = 0; j < sizeof(probe) / sizeof(probe[0]); j++)
                    for (k = 0; k < sizeof(lens) / sizeof(lens[0]); k++) {
                        CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, probe[j], lens[k], 0xFF, 0x00),
                                 FFW_DENY);
                        CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, probe[j] & ~0xFFFu, lens[k] < 0x1000
                                           ? 0x1000 : lens[k], 0, 0), FFW_DENY);
                        /* a range that starts in the window and runs into 0x36000 */
                        if (s.suota && s.win_hi == 0x36000u)
                            CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x35FFF, 2, 0xFF, 0x00),
                                     FFW_DENY);
                    }
            }
        }
    }
}

static void test_ffw_check(void)
{
    ffw_state_t s;

    /* no SUOTA session: only boot-guard single-byte bit-clears in our own header */
    ffw_state(&s, 0x8000, 0x20000, 1, false);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x20002, 1, 0xAA, 0x00), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x20021, 1, 0xFF, 0xFE), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x20021, 1, 0xFE, 0xFF), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x20021, 2, 0xFF, 0xFE), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x08002, 1, 0xAA, 0x00), FFW_DENY); /* stock */
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x38000, 1, 0x70, 0x00), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x20040, 1, 0xFF, 0x00), FFW_DENY); /* code */
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x20000, 0x1000, 0, 0), FFW_DENY);   /* never */
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x08000, 0x1000, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x08000, 0, 0, 0), FFW_NOOP);
    s.layout_ok = false;
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x20002, 1, 0xAA, 0x00), FFW_DENY);

    /* SUOTA session into our bank at 0x20000: window [0x20000, 0x36000) */
    ffw_state(&s, 0x8000, 0x20000, 1, true);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x20000, 0x1000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x35000, 0x1000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x36000, 0x1000, 0, 0), FFW_DENY);   /* protected */
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x1F000, 0x1000, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x08000, 0x1000, 0, 0), FFW_DENY);   /* the other bank */
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x30000, 0x10000, 0, 0), FFW_DENY);  /* 64K crosses */
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x20000, 0x10000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x20000, 0, 0, 0), FFW_DENY);        /* unknown */
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x35F00, 0x100, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x35F01, 0x100, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x36000, 0, 0, 0), FFW_NOOP);
    /* the driver takes 32-bit sizes: the low 16 bits alone would fit (0x100) */
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x35E00, 0x10100, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x20000, 0x10000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0xFFFFFF00u, 0x200, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x08002, 1, 0xAA, 0x00), FFW_DENY);
    /* in a session the boot-guard rule does not apply outside the window */
    ffw_state(&s, 0x20000, 0x8000, 1, true);         /* own = 0x8000, window to 0x1F000 */
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x20002, 1, 0xAA, 0x00), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x1E000, 0x1000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x1F000, 0x1000, 0, 0), FFW_DENY);   /* > 0x16000 */

    /* the real layout: our MINIMAL in bank 1 at 0x4000, stock in bank 2 at 0x1F000 */
    ffw_state(&s, 0x4000, 0x1F000, 0, false);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x04002, 1, 0xAA, 0x00), FFW_ALLOW); /* ROLLBACK */
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x1F002, 1, 0xAA, 0x00), FFW_DENY);
    ffw_state(&s, 0x4000, 0x1F000, 0, true);         /* SUOTA into our bank */
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x04000, 0x1000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x1A000, 0x1000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x1F000, 0x1000, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x03000, 0x1000, 0, 0), FFW_DENY);   /* bootloader */
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x00000, 0x1000, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x38000, 1, 0x70, 0x00), FFW_DENY);
    /* SUOTA into the other bank (it held nothing bootable): our bank is out of reach */
    s.target = 1;
    CHECK(ffw_suota_window(&s.layout, 1, &s.win_lo, &s.win_hi));
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x1F000, 0x1000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x35000, 0x1000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x36000, 0x1000, 0, 0), FFW_DENY);   /* MIBLE */
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x04000, 0x1000, 0, 0), FFW_DENY);   /* ours */
    CHECK_EQ(ffw_check(&s, FFW_OP_PROGRAM, 0x04002, 1, 0xAA, 0x00), FFW_DENY);

    /* always refused */
    CHECK_EQ(ffw_check(&s, FFW_OP_CHIP_ERASE, 0, 0x80000, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_REG_WRITE, 0, 1, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_WREN, 0, 0, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_NONE, 0x20000, 1, 0, 0), FFW_DENY);
}

static void test_suota_guard(void)
{
    sg_verdict_t v;
    bool x;

    /* MEM_DEV */
    v = sg_mem_dev(0x13000000u, false, 0, 0, SG_PRE_OK);
    CHECK(v.action == SG_PASS);
    v = sg_mem_dev(0x13000002u, false, 0, 0, SG_PRE_OK);
    CHECK(v.action == SG_PASS);
    v = sg_mem_dev(0x1300FFFFu, false, 0, 0, SG_PRE_OK);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_IMG_BANK);
    v = sg_mem_dev(0x13000003u, false, 0, 0, SG_PRE_OK);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_IMG_BANK);
    v = sg_mem_dev(0x13010000u, false, 0, 0, SG_PRE_OK);          /* bank = low 16 bits = 0 */
    CHECK(v.action == SG_PASS);
    v = sg_mem_dev(0x13000000u, false, 0, 0, SG_PRE_OWN_UNKNOWN);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_APP_ERROR);
    v = sg_mem_dev(0x13000000u, false, 0, 0, SG_PRE_ROLLED_BACK);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_APP_ERROR);
    v = sg_mem_dev(0x13000000u, false, 0, 0, SG_PRE_OTHER_BAD);
    CHECK(v.action == SG_REFUSE);
    v = sg_mem_dev(0x13000000u, false, 0, 0, SG_PRE_OTHER_CRC);
    CHECK(v.action == SG_REFUSE);
    v = sg_mem_dev(0x14000000u, false, 0, 0, SG_PRE_OK);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_MEM_TYPE);
    v = sg_mem_dev(0x12000000u, false, 0, 0, SG_PRE_OK);          /* I2C EEPROM */
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_MEM_TYPE);
    v = sg_mem_dev(0x00000000u, false, 0, 0, SG_PRE_OK);          /* SYSRAM patch */
    CHECK(v.action == SG_REFUSE);
    v = sg_mem_dev(0xFE000000u, false, 0, 0, SG_PRE_OK);          /* IMG_END, no session */
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_APP_ERROR);
    v = sg_mem_dev(0xFE000000u, true, 1000, 70620, SG_PRE_OK);    /* incomplete */
    CHECK(v.action == SG_REFUSE);
    v = sg_mem_dev(0xFE000000u, true, 0, 0, SG_PRE_OK);           /* nothing sent */
    CHECK(v.action == SG_REFUSE);
    v = sg_mem_dev(0xFE000000u, true, 64, 64, SG_PRE_OK);         /* header only */
    CHECK(v.action == SG_REFUSE);
    v = sg_mem_dev(0xFE000000u, true, 70620, 70620, SG_PRE_OK);
    CHECK(v.action == SG_PASS);
    /* IMG_END also needs mem_base_add = our window start and the board's pins */
    v = sg_img_end(SG_GPIO_MAP_BOARD, 0x20000, 0x20000, 0x36000);
    CHECK(v.action == SG_PASS);
    v = sg_img_end(SG_GPIO_MAP_BOARD, 1, 0x20000, 0x36000);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_APP_ERROR);
    v = sg_img_end(SG_GPIO_MAP_BOARD, 2, 0x20000, 0x36000);
    CHECK(v.action == SG_REFUSE);
    v = sg_img_end(SG_GPIO_MAP_BOARD, 0x1F000, 0x20000, 0x36000);
    CHECK(v.action == SG_REFUSE);
    v = sg_img_end(SG_GPIO_MAP_BOARD, 0x8000, 0x20000, 0x36000); /* the stock bank */
    CHECK(v.action == SG_REFUSE);
    v = sg_img_end(SG_GPIO_MAP_BOARD, 0, 0, 0);                  /* window closed */
    CHECK(v.action == SG_REFUSE);
    v = sg_img_end(0x20212223u, 0x20000, 0x20000, 0x36000);      /* map changed at the end */
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_MEM_TYPE);
    v = sg_img_end(0, 0x20000, 0x20000, 0x36000);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_MEM_TYPE);
    v = sg_mem_dev(0x13000000u, false, 0, 0, SG_PRE_OWN_CRC);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_APP_ERROR);
    v = sg_mem_dev(0x13000000u, false, 0, 0, SG_PRE_NO_WINDOW);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_APP_ERROR);
    v = sg_mem_dev(0x13000001u, false, 0, 0, SG_PRE_NOT_READY);   /* CRC check running */
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_NOT_READY);
    v = sg_mem_dev(0x13000003u, false, 0, 0, SG_PRE_NOT_READY);   /* the bank error first */
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_IMG_BANK);
    v = sg_mem_dev(0xFE000000u, true, 70620, 70620, SG_PRE_NOT_READY); /* only for 0x13 */
    CHECK(v.action == SG_PASS);
    /* first block: the image header's code_size must be loadable and fit the window, and the
     * image must not be encrypted */
    {
        uint8_t blk[240];
        CHECK_EQ(SG_MAX_CODE_SIZE, BG_MAX_CODE_SIZE);
        memset(blk, 0xFF, sizeof(blk));
        blk[0] = 0x70; blk[1] = 0x51;
        blk[32] = 0;
        put32(&blk[4], 70556);
        v = sg_first_block(blk, 240, 0x1F000, 0x36000);
        CHECK(v.action == SG_PASS);
        v = sg_first_block(blk, 64, 0x1F000, 0x36000);
        CHECK(v.action == SG_PASS);
        v = sg_first_block(blk, 63, 0x1F000, 0x36000);          /* the SDK refuses it */
        CHECK(v.action == SG_PASS);
        for (int enc = 1; enc < 256; enc++) {
            blk[32] = (uint8_t)enc;
            v = sg_first_block(blk, 64, 0x1F000, 0x36000);
            CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_IMG_HDR);
        }
        blk[32] = 0;
        put32(&blk[4], 0);
        v = sg_first_block(blk, 240, 0x1F000, 0x36000);
        CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_IMG_SIZE);
        put32(&blk[4], SG_MAX_CODE_SIZE);
        v = sg_first_block(blk, 240, 0x4000, 0x1B000);          /* exactly fits */
        CHECK(v.action == SG_PASS);
        put32(&blk[4], SG_MAX_CODE_SIZE + 1u);                  /* the loader would hang */
        v = sg_first_block(blk, 240, 0x4000, 0x1F000);
        CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_IMG_SIZE);
        put32(&blk[4], 0x17000u - 64u + 1u);                    /* past the window */
        v = sg_first_block(blk, 240, 0x1F000, 0x36000);
        CHECK(v.action == SG_REFUSE);
        put32(&blk[4], 0x17000u - 64u);
        v = sg_first_block(blk, 240, 0x1F000, 0x36000);         /* > SG_MAX_CODE_SIZE */
        CHECK(v.action == SG_REFUSE);
        put32(&blk[4], 1000);
        v = sg_first_block(blk, 240, 0x1F000, 0x1F020);         /* window < header */
        CHECK(v.action == SG_REFUSE);
        v = sg_first_block(blk, 240, 0, 0);                     /* window closed */
        CHECK(v.action == SG_REFUSE);
        put32(&blk[4], 0xFFFFFFFFu);
        v = sg_first_block(blk, 240, 0x1F000, 0x36000);
        CHECK(v.action == SG_REFUSE);
    }
    v = sg_mem_dev(0xFD000000u, false, 0, 0, SG_PRE_OK);
    CHECK(v.action == SG_PASS);
    v = sg_mem_dev(0xFF000000u, false, 0, 0, SG_PRE_OTHER_CRC);
    CHECK(v.action == SG_PASS);

    /* PATCH_DATA blocks */
    v = sg_block(0x13, true, SG_GPIO_MAP_BOARD, 0, 512, 70620, &x);
    CHECK(v.action == SG_PASS && !x);
    v = sg_block(0x13, true, SG_GPIO_MAP_BOARD, 70144, 512, 70620, &x);  /* last, clamped */
    CHECK(v.action == SG_PASS && !x);
    v = sg_block(0x13, true, SG_GPIO_MAP_BOARD, 70620, 1, 70620, &x);    /* the XOR byte */
    CHECK(v.action == SG_PASS && x);
    v = sg_block(0x13, true, SG_GPIO_MAP_BOARD, 70620, 2, 70620, &x);
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_EXT_MEM_WRITE_ERR && !x);
    v = sg_block(0x13, false, SG_GPIO_MAP_BOARD, 0, 512, 70620, &x);     /* no session */
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_EXT_MEM_WRITE_ERR);
    v = sg_block(0x13, true, 0x00010203u, 0, 512, 70620, &x);            /* other pins */
    CHECK(v.action == SG_REFUSE && v.status == SG_ST_INVAL_MEM_TYPE);
    v = sg_block(0x14, false, 0, 0, 512, 0, &x);                         /* SDK answers */
    CHECK(v.action == SG_PASS && !x);
}

/* ---- recovery window / HOLD / safe mode (recovery_logic.c) ---------------------------- */

typedef struct {
    rc_state_t s;
    long now, timer_at;            /* ms; timer_at < 0: no timer */
    long periph_at, survive_at, clean_at;
    int periph_n, survive_n, clear_n, adv_n, timer_n;
} rc_sim_t;

static void rcs_apply(rc_sim_t *m, const rc_out_t *o)
{
    if (o->act & RC_ACT_CANCEL)
        m->timer_at = -1;
    if (o->act & RC_ACT_TIMER) {
        /* never longer than 7 min: the ROM kernel may not sleep before a longer one */
        CHECK(o->ms > 0 && o->ms <= 420000u);
        m->timer_at = m->now + (long)o->ms;
        m->timer_n++;
    }
    if (o->act & RC_ACT_ADV)
        m->adv_n++;
    if (o->act & RC_ACT_SURVIVE_DUE) {
        m->survive_at = m->now;
        m->survive_n++;
    }
    if (o->act & RC_ACT_CRASH_CLEAR) {
        m->clean_at = m->now;
        m->clear_n++;
    }
    if (o->act & RC_ACT_PERIPH) {
        rc_out_t o2;
        m->periph_at = m->now;
        m->periph_n++;
        rc_periph_started(&m->s, &o2);    /* the glue starts them (deferred) */
        rcs_apply(m, &o2);
    }
}

static void rcs_boot(rc_sim_t *m, bool has_periph, bool safe)
{
    rc_out_t o;
    memset(m, 0, sizeof(*m));
    m->timer_at = m->periph_at = m->survive_at = m->clean_at = -1;
    rc_boot(&m->s, has_periph, safe, &o);
    rcs_apply(m, &o);
}

static void rcs_until(rc_sim_t *m, long t)
{
    while (m->timer_at >= 0 && m->timer_at <= t) {
        rc_out_t o;
        m->now = m->timer_at;
        m->timer_at = -1;
        rc_timer(&m->s, &o);
        rcs_apply(m, &o);
    }
    m->now = t;
}

static void rcs_connect(rc_sim_t *m)
{
    rc_out_t o;
    rc_connect(&m->s, &o);
    CHECK_EQ(o.act, 0);          /* a plain connection never acts */
}

static void rcs_disconnect(rc_sim_t *m)
{
    rc_out_t o;
    rc_disconnect(&m->s, &o);
    rcs_apply(m, &o);
}

static uint8_t rcs_hold(rc_sim_t *m)
{
    rc_out_t o;
    uint8_t rc = rc_hold(&m->s, &o);
    rcs_apply(m, &o);
    return rc;
}

static void rcs_resume(rc_sim_t *m)
{
    rc_out_t o;
    rc_resume(&m->s, &o);
    rcs_apply(m, &o);
}

static void test_rc_window(void)
{
    rc_sim_t m;
    uint8_t ad[RC_ADV_AD_LEN + 4];
    static const uint8_t ad_exp[RC_ADV_AD_LEN] = {
        0x13, 0x21, 0x99, 0x59, 0x49, 0x72, 0x66, 0x15, 0x76, 0xaa, 0x2f, 0x4b, 0x2f, 0x57,
        0x01, 0x00, 0x44, 0x6e, RC_MODE_WINDOW, 2
    };

    /* normal boot: window 10 s, peripherals at 10 s, survived 25 s, clean at 35 min */
    rcs_boot(&m, true, false);
    CHECK_EQ(m.s.mode, RC_MODE_WINDOW);
    CHECK(rc_adv_fast(&m.s) && rc_adv_flag(&m.s) && rc_hold_allowed(&m.s));
    rcs_until(&m, RECOVERY_WINDOW_MS - 1);
    CHECK_EQ(m.periph_n, 0);
    rcs_until(&m, RECOVERY_WINDOW_MS);
    CHECK(m.periph_n == 1 && m.periph_at == (long)RECOVERY_WINDOW_MS);
    CHECK(m.s.mode == RC_MODE_NORMAL && !rc_adv_fast(&m.s) && !rc_adv_flag(&m.s));
    CHECK(!rc_hold_allowed(&m.s));
    rcs_until(&m, RECOVERY_WINDOW_MS + RECOVERY_SURVIVE_MS - 1);
    CHECK_EQ(m.survive_n, 0);
    rcs_until(&m, 60000);
    CHECK(m.survive_n == 1 && m.survive_at == 25000);
    CHECK(m.s.flags & RC_F_SURVIVE_DUE);
    rcs_until(&m, (long)RECOVERY_WINDOW_MS + (long)RECOVERY_CLEAN_MS - 1);
    CHECK_EQ(m.clear_n, 0);
    rcs_until(&m, 3L * 3600 * 1000);
    CHECK(m.clear_n == 1 && m.clean_at == (long)RECOVERY_WINDOW_MS + (long)RECOVERY_CLEAN_MS);
    CHECK(m.s.flags & RC_F_CLEAN);
    CHECK(m.timer_at < 0 && m.periph_n == 1 && m.survive_n == 1);

    /* a plain connection (Home Assistant) inside the window does not delay anything */
    rcs_boot(&m, true, false);
    rcs_until(&m, 2000);
    rcs_connect(&m);
    rcs_until(&m, 30000);
    CHECK(m.periph_at == 10000 && m.survive_at == 25000);
    rcs_disconnect(&m);
    CHECK(m.s.mode == RC_MODE_NORMAL && m.timer_at >= 0);   /* clean timer still runs */

    /* HOLD after the window: refused, nothing changes */
    CHECK_EQ(rcs_hold(&m), RC_ATT_ERR_WINDOW_CLOSED);
    CHECK(m.s.mode == RC_MODE_NORMAL && !(m.s.flags & RC_F_HOLD_SEEN));

    /* advert AD */
    memset(ad, 0xEE, sizeof(ad));
    CHECK_EQ(rc_adv_ad(RC_MODE_WINDOW, 2, ad, sizeof(ad)), RC_ADV_AD_LEN);
    CHECK(memcmp(ad, ad_exp, sizeof(ad_exp)) == 0 && ad[RC_ADV_AD_LEN] == 0xEE);
    CHECK_EQ(rc_adv_ad(RC_MODE_SAFE, 3, ad, RC_ADV_AD_LEN - 1), 0);
    CHECK_EQ(rc_adv_ad(RC_MODE_SAFE, 3, NULL, 64), 0);
    /* 3 flags + SUOTA list (4) + this AD fit the connectable advert (31) */
    CHECK(3 + 4 + RC_ADV_AD_LEN <= 31);

    /* MINIMAL: no window, no HOLD, only the clean timer */
    rcs_boot(&m, false, true);
    CHECK(m.s.mode == RC_MODE_NORMAL && !rc_adv_flag(&m.s) && !rc_adv_fast(&m.s));
    CHECK_EQ(rcs_hold(&m), RC_ATT_ERR_WINDOW_CLOSED);
    rcs_until(&m, 3L * 3600 * 1000);
    CHECK(m.periph_n == 0 && m.survive_n == 0 && m.clear_n == 1 &&
          m.clean_at == (long)RECOVERY_CLEAN_MS);
    rcs_resume(&m);
    CHECK(m.clear_n == 2 && m.periph_n == 0 && m.s.mode == RC_MODE_NORMAL);
}

/* the 35 min clean run: 5 timers of 7 min in a row, the first one shorter in FULL */
static void test_rc_clean_steps(void)
{
    static const long full[] = { 25000, 430000, 850000, 1270000, 1690000, 2110000 };
    rc_sim_t m;
    int i;

    CHECK_EQ(RECOVERY_CLEAN_MS, 35u * 60u * 1000u);

    /* FULL, peripherals at 10 s: every step ends where it should, only the last one clears */
    rcs_boot(&m, true, false);
    for (i = 0; i < 5; i++) {
        rcs_until(&m, full[i]);
        CHECK(m.timer_at == full[i + 1] && m.clear_n == 0 && !(m.s.flags & RC_F_CLEAN));
    }
    rcs_until(&m, full[5] - 1);
    CHECK_EQ(m.clear_n, 0);
    rcs_until(&m, full[5]);
    CHECK(m.clear_n == 1 && (m.s.flags & RC_F_CLEAN) && m.timer_at < 0);
    CHECK_EQ(m.timer_n, 7);                     /* window, survive, 5 steps */

    /* MINIMAL: from the boot on */
    rcs_boot(&m, false, false);
    for (i = 1; i <= 5; i++) {
        CHECK(m.timer_at == i * 420000L && m.clear_n == 0);
        rcs_until(&m, i * 420000L);
    }
    CHECK(m.clear_n == 1 && m.clean_at == 2100000 && m.timer_at < 0 && m.timer_n == 5);

    /* in the middle of the run: HOLD is refused, RESUME clears the counter at once, clients
     * come and go; the run goes on as if nothing had happened */
    rcs_boot(&m, true, false);
    rcs_until(&m, 1000000);
    rcs_connect(&m);
    CHECK_EQ(rcs_hold(&m), RC_ATT_ERR_WINDOW_CLOSED);
    rcs_resume(&m);
    CHECK(m.clear_n == 1 && !(m.s.flags & RC_F_CLEAN) && m.periph_n == 1);
    rcs_disconnect(&m);
    CHECK(m.timer_at == full[3] && m.timer_n == 5);
    rcs_until(&m, full[5] - 1);
    CHECK_EQ(m.clear_n, 1);
    rcs_until(&m, full[5]);
    CHECK(m.clear_n == 2 && (m.s.flags & RC_F_CLEAN) && m.timer_at < 0);

    /* HOLD longer than the whole run, then RESUME: all five steps from the late start on */
    rcs_boot(&m, true, false);
    rcs_connect(&m);
    CHECK_EQ(rcs_hold(&m), 0);
    rcs_until(&m, 3000000);
    CHECK(m.clear_n == 0 && m.timer_at < 0);
    rcs_resume(&m);
    CHECK(m.periph_at == 3000000 && m.clear_n == 1);
    rcs_until(&m, 5100000 - 1);
    CHECK_EQ(m.clear_n, 1);
    rcs_until(&m, 5100000);
    CHECK(m.clear_n == 2 && (m.s.flags & RC_F_CLEAN));
}

static void test_rc_hold(void)
{
    rc_sim_t m;

    /* HOLD at 3 s, client stays 60 s, disconnects: debounce 10 s, then peripherals */
    rcs_boot(&m, true, false);
    rcs_until(&m, 3000);
    rcs_connect(&m);
    CHECK_EQ(rcs_hold(&m), 0);
    CHECK(m.s.mode == RC_MODE_HELD && m.timer_at < 0 && (m.s.flags & RC_F_HOLD_SEEN));
    CHECK(rc_adv_fast(&m.s) && rc_adv_flag(&m.s));
    CHECK_EQ(rcs_hold(&m), 0);                  /* again: idempotent */
    rcs_until(&m, 63000);
    CHECK(m.periph_n == 0 && m.survive_n == 0);
    rcs_disconnect(&m);
    CHECK(m.s.mode == RC_MODE_DEBOUNCE && m.timer_at == 73000);
    rcs_until(&m, 72999);
    CHECK_EQ(m.periph_n, 0);
    rcs_until(&m, 200000);
    CHECK(m.periph_at == 73000 && m.survive_at == 88000);

    /* reconnect + HOLD inside the debounce extends it; a plain reconnect does not */
    rcs_boot(&m, true, false);
    rcs_connect(&m);
    CHECK_EQ(rcs_hold(&m), 0);
    rcs_until(&m, 5000);
    rcs_disconnect(&m);                         /* debounce until 15 s */
    rcs_until(&m, 9000);
    rcs_connect(&m);                            /* plain reconnect at 9 s ... */
    rcs_until(&m, 12000);
    rcs_disconnect(&m);                         /* ... does not restart the debounce */
    CHECK_EQ(m.timer_at, 15000);
    rcs_until(&m, 14000);
    rcs_connect(&m);
    CHECK_EQ(rcs_hold(&m), 0);                  /* HOLD during the debounce: held again */
    CHECK(m.s.mode == RC_MODE_HELD && m.timer_at < 0);
    rcs_until(&m, 40000);
    CHECK_EQ(m.periph_n, 0);
    rcs_disconnect(&m);
    rcs_until(&m, 49999);
    CHECK_EQ(m.periph_n, 0);
    rcs_until(&m, 50000);
    CHECK(m.periph_at == 50000 && m.s.mode == RC_MODE_NORMAL);
    CHECK_EQ(rcs_hold(&m), RC_ATT_ERR_WINDOW_CLOSED);

    /* HOLD client disconnects early (1 s): debounce end (11 s) is after the window end */
    rcs_boot(&m, true, false);
    rcs_connect(&m);
    rcs_until(&m, 500);
    CHECK_EQ(rcs_hold(&m), 0);
    rcs_until(&m, 1000);
    rcs_disconnect(&m);
    rcs_until(&m, 10500);
    CHECK_EQ(m.periph_n, 0);
    rcs_until(&m, 11000);
    CHECK_EQ(m.periph_at, 11000);

    /* RESUME from held: peripherals now, crash counter cleared, survive 15 s later */
    rcs_boot(&m, true, false);
    rcs_connect(&m);
    rcs_until(&m, 2000);
    CHECK_EQ(rcs_hold(&m), 0);
    rcs_until(&m, 30000);
    rcs_resume(&m);
    CHECK(m.periph_at == 30000 && m.clear_n == 1 && (m.s.flags & RC_F_RESUMED));
    rcs_until(&m, 50000);
    CHECK_EQ(m.survive_at, 45000);
    rcs_disconnect(&m);                         /* no debounce after RESUME */
    CHECK(m.s.mode == RC_MODE_NORMAL && m.periph_n == 1);

    /* RESUME inside the window ends it early; RESUME in normal mode only clears */
    rcs_boot(&m, true, false);
    rcs_until(&m, 400);
    rcs_resume(&m);
    CHECK(m.periph_at == 400 && m.clear_n == 1);
    rcs_until(&m, 20000);
    CHECK(m.periph_n == 1 && m.survive_at == 15400);
    rcs_resume(&m);
    CHECK(m.periph_n == 1 && m.clear_n == 2);
}

static void test_rc_safe(void)
{
    rc_sim_t m;

    /* safe mode: no timer, no peripherals, no survived, ever; HOLD ok; normal adv interval */
    rcs_boot(&m, true, true);
    CHECK(m.s.mode == RC_MODE_SAFE && m.timer_at < 0);
    CHECK(rc_adv_flag(&m.s) && !rc_adv_fast(&m.s));
    rcs_connect(&m);
    CHECK_EQ(rcs_hold(&m), 0);
    CHECK_EQ(m.s.mode, RC_MODE_SAFE);
    rcs_disconnect(&m);
    CHECK(m.s.mode == RC_MODE_SAFE && m.timer_at < 0);
    rcs_until(&m, 48L * 3600 * 1000);
    CHECK(m.periph_n == 0 && m.survive_n == 0 && m.clear_n == 0);
    /* a stale timer event changes nothing */
    {
        rc_out_t o;
        rc_timer(&m.s, &o);
        CHECK(o.act == 0 && m.s.mode == RC_MODE_SAFE);
    }
    /* RESUME leaves safe mode */
    rcs_resume(&m);
    CHECK(m.s.mode == RC_MODE_NORMAL && m.periph_n == 1 && m.clear_n == 1);
    rcs_until(&m, m.now + RECOVERY_SURVIVE_MS);
    CHECK_EQ(m.survive_n, 1);
}

static void test_rc_crash(void)
{
    rc_crash_rec_t r;
    uint8_t f = 0xEE;
    const uint32_t salt = 0x07FCA5A4u;

    /* garbage after power-up, any cause: count 0, record rewritten valid */
    memset(&r, 0x5A, sizeof(r));
    CHECK(!rc_crash_valid(&r, salt));
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_WDOG, salt, &f), 0);
    CHECK(f == 0 && rc_crash_valid(&r, salt));
    /* 3 watchdog/fault resets in a row -> safe */
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_WDOG, salt, &f), 1);
    CHECK_EQ(f, RC_CB_VALID);
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_WDOG, salt, &f), 2);
    CHECK_EQ(f, RC_CB_VALID);
    /* deliberate software resets and unknown causes neither count nor clear */
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_SW, salt, &f), 2);
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_UNKNOWN, salt, &f), 2);
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_WDOG, salt, &f), 3);
    CHECK_EQ(f, RC_CB_VALID | RC_CB_SAFE);
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_SW, salt, &f), 3);   /* REBOOT keeps safe mode */
    CHECK_EQ(f, RC_CB_VALID | RC_CB_SAFE);
    /* POR clears */
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_POR, salt, &f), 0);
    CHECK_EQ(f, 0);
    /* another image (other salt): record invalid -> 0 */
    rc_crash_set(&r, 2, salt);
    CHECK(rc_crash_valid(&r, salt) && !rc_crash_valid(&r, salt + 4));
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_WDOG, salt + 4, &f), 0);
    CHECK_EQ(f, 0);
    /* a flipped bit anywhere invalidates it */
    rc_crash_set(&r, 2, salt);
    r.data ^= 0x01u;
    CHECK(!rc_crash_valid(&r, salt));
    rc_crash_set(&r, 2, salt);
    r.check ^= 0x80000000u;
    CHECK(!rc_crash_valid(&r, salt));
    rc_crash_set(&r, 2, salt);
    r.data |= 0x100u;
    r.check = rc_crash_check(r.magic, r.data, salt);
    CHECK(!rc_crash_valid(&r, salt));           /* only byte 0 may be used */
    /* saturates at 255 */
    rc_crash_set(&r, 254, salt);
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_WDOG, salt, NULL), 255);
    CHECK_EQ(rc_crash_boot(&r, APP_RESET_WDOG, salt, NULL), 255);
}

static void test_adv_retry(void)
{
    uint8_t f = 0;

    for (unsigned i = 0; i < APP_ADV_RETRY_FAST; i++)
        CHECK_EQ(app_adv_retry_ms(&f), APP_ADV_RETRY_MS);
    for (unsigned i = 0; i < 300; i++)                      /* no wrap back to the short one */
        CHECK_EQ(app_adv_retry_ms(&f), APP_ADV_RETRY_SLOW_MS);
    f = 0;
    CHECK_EQ(app_adv_retry_ms(&f), APP_ADV_RETRY_MS);
    CHECK(APP_ADV_RETRY_MS >= 1000u && APP_ADV_RETRY_SLOW_MS >= 60000u);    /* battery */
    CHECK(APP_ADV_RETRY_SLOW_MS <= RECOVERY_TIMER_MAX_MS);                  /* LPCBARESDK-787 */
}

static void test_rc_guard(void)
{
    /* survived only with BLE up AND (FULL) the peripherals' survive time elapsed */
    CHECK_EQ(rc_guard_step(true, true, 15000, 60000, true), RC_G_SURVIVE);
    CHECK_EQ(rc_guard_step(true, false, 15000, 60000, true), RC_G_WAIT);
    CHECK_EQ(rc_guard_step(true, false, 600000, 60000, true), RC_G_WAIT);  /* held: no reset */
    CHECK_EQ(rc_guard_step(false, true, 15000, 60000, true), RC_G_RETRY);
    CHECK_EQ(rc_guard_step(false, false, 59999, 60000, true), RC_G_RETRY);
    CHECK_EQ(rc_guard_step(false, false, 60000, 60000, true), RC_G_RESET);
    CHECK_EQ(rc_guard_step(false, false, 60000, 60000, false), RC_G_RETRY);
}

/* The real flash layout, read at run time from the dump of a real unit (first 256 KB:
 * Xiaomi bootloader, our MINIMAL 0.1.0-rec in bank 1 at 0x4000 with imageid 5, stock
 * 0097 in bank 2 at 0x1F000 with imageid 4, product header at 0x38000). The dump is not
 * part of the test sources; without it the test is skipped. Path: $LYWSD02_DUMP, default
 * dumps/flash_00000000_00040000.bin from the repository root. */
#define DUMP_DEFAULT "../../../dumps/flash_00000000_00040000.bin"
#define DUMP_LEN     0x40000u

static void test_real_dump(void)
{
    static uint8_t f[DUMP_LEN];
    const char *path = getenv("LYWSD02_DUMP");
    FILE *fp = fopen(path ? path : DUMP_DEFAULT, "rb");
    bg_layout_t l;
    ffw_state_t s;
    uint32_t lo, hi, boot_len;
    uint8_t b;
    size_t n;

    if (!fp) {
        printf("SKIP test_real_dump: %s not found\n", path ? path : DUMP_DEFAULT);
        return;
    }
    n = fread(f, 1, sizeof(f), fp);
    fclose(fp);
    CHECK_EQ(n, DUMP_LEN);
    if (n != DUMP_LEN)
        return;

    /* the bootloader: 'pP' header, big-endian length; it must end below BG_BANK_MIN */
    CHECK(f[0] == 0x70 && f[1] == 0x50);
    boot_len = 8u + (((uint32_t)f[6] << 8) | f[7]);
    CHECK_EQ(boot_len, 0x18B0);
    CHECK(boot_len <= BG_BANK_MIN);

    /* layout accepted (it was not with BG_BANK_MIN 0x8000) */
    memset(&l, 0, sizeof(l));
    CHECK(bg_parse_product_header(&f[BG_PRODUCT_HDR_ADDR], &l.off[0], &l.off[1]));
    CHECK(l.off[0] == 0x4000 && l.off[1] == 0x1F000);
    CHECK(bg_boot_region_end(&l) >= boot_len);
    for (b = 0; b < 2u; b++) {
        bg_image_t *im = &l.img[b];
        bg_parse_image_header(&f[l.off[b]], bg_bank_capacity(&l, b), im);
        CHECK(im->valid && im->size_ok && im->bootable);
        CHECK(l.off[b] + 64u + im->code_size <= BG_BOOT_READ_LIMIT);
        CHECK_EQ(bg_crc32_update(0, &f[l.off[b] + 64u], im->code_size), im->crc);
    }
    CHECK(l.img[0].imageid == 5 && l.img[1].imageid == 4);
    CHECK_EQ(bg_bootloader_choice(&l), 0);                 /* boots our bank 1 */

    /* boot guard on it: we run from bank 1, the stock bank is the fallback */
    CHECK_EQ(bg_other_class(&l.img[1], l.off[1], BG_CRC_MATCH), BG_OTHER_FALLBACK);
    CHECK_EQ(bg_suota_target(0, BG_OTHER_FALLBACK, BG_CRC_MATCH), 0);
    CHECK(bg_write_allowed(&l, 0, 0x4002, f[0x4002], 0x00));        /* ROLLBACK */
    CHECK(bg_write_allowed(&l, 0, 0x4021, f[0x4021], 0xFE));        /* attempt bit 0 */
    CHECK(!bg_write_allowed(&l, 0, 0x1F002, f[0x1F002], 0x00));
    CHECK(!bg_write_allowed(&l, 0, 0x38000, f[0x38000], 0x00));
    CHECK(!bg_write_allowed(&l, 0, 0x0002, f[0x0002], 0x00));
    {
        uint8_t res[31];
        bg_count_t c;
        bg_plan_t p;
        memcpy(res, &f[0x4000 + BG_HDR_RESERVED], sizeof(res));
        bg_count_eval(res, &c);
        CHECK(c.state == BG_CNT_OK);
        bg_boot_plan(l.img[1].bootable, &c, true, &p);
        CHECK(p.reason == BG_REASON_ACTIVE && p.count);
    }

    /* firewall: SUOTA into bank 1 stays in [0x4000, 0x1B000) */
    CHECK(ffw_suota_window(&l, 0, &lo, &hi) && lo == 0x4000 && hi == 0x1B000);
    memset(&s, 0, sizeof(s));
    s.layout = l;
    s.layout_ok = true;
    s.own = 0;
    s.target = 0;
    s.suota = true;
    s.win_lo = lo;
    s.win_hi = hi;
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x4000, 0x1000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x3000, 0x1000, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x1F000, 0x1000, 0, 0), FFW_DENY);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x10000, 0x8000, 0, 0), FFW_ALLOW);
    CHECK_EQ(ffw_check(&s, FFW_OP_ERASE, 0x18000, 0x8000, 0, 0), FFW_DENY);
    /* the largest image that fits: MINIMAL, FULL and stock all do */
    CHECK(hi - lo - 64u >= l.img[0].code_size && hi - lo - 64u >= l.img[1].code_size);
    /* the free-bank path on this layout: bank 2's window ends at the MIBLE area */
    CHECK(ffw_suota_window(&l, 1, &lo, &hi) && lo == 0x1F000 && hi == 0x36000);

    /* ROLLBACK (validflag 0xAA -> 0x00 at 0x4002): the bootloader then boots stock */
    f[0x4002] = 0x00;
    bg_parse_image_header(&f[0x4000], bg_bank_capacity(&l, 0), &l.img[0]);
    CHECK(!l.img[0].valid);
    CHECK_EQ(bg_bootloader_choice(&l), 1);
    /* the SWD fallbacks with bit-clears only (docs/behaviour.md) */
    f[0x4002] = 0xAA;
    bg_parse_image_header(&f[0x4000], bg_bank_capacity(&l, 0), &l.img[0]);
    CHECK_EQ(bg_bootloader_choice(&l), 0);
    l.img[0].imageid = 0x05 & 0x04;             /* id 4: a tie still boots bank 1 */
    CHECK_EQ(bg_bootloader_choice(&l), 0);
    l.img[0].imageid = 0x05 & 0x01;             /* id 1 < 4: bank 2 */
    CHECK_EQ(bg_bootloader_choice(&l), 1);
    l.img[0].imageid = 0x00;                    /* id 0 < 4 (0/0xFF wrap needs id2 0xFF) */
    CHECK_EQ(bg_bootloader_choice(&l), 1);
    printf("test_real_dump: layout 0x%05lx/0x%05lx checked\n", (unsigned long)l.off[0],
           (unsigned long)l.off[1]);
}

/* ================================================================================ */
/* EINK_TEST request parser and status (make EINK_TEST=1 images only) */

static void test_eink_req(void)
{
    uint8_t b[64];
    app_eink_req_t r;
    uint8_t st[APP_EINK_STATUS_LEN];
    app_eink_status_t s = { 2, APP_EINK_RES_DONE, 5, 4, 3, 1, 0x05, 0x00, APP_EINK_PANEL_DSLP,
                            0x70, 0x01, 2, { 0xA1, 0xB2, 0, 0, 0, 0, 0, 0x99 }, 7, 0x03, 0x1234 };
    int i;

    for (i = 0; i < (int)sizeof b; i++) b[i] = (uint8_t)(0x10 + i);
    /* partial, no plane 2: 20 bytes */
    b[0] = APP_EINK_MODE_PARTIAL; b[1] = APP_EINK_F_NO_RESET; b[2] = 0x00;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    CHECK_EQ(r.mode, 1); CHECK_EQ(r.flags, 1); CHECK_EQ(r.pad, 0);
    CHECK(memcmp(r.frame, &b[3], 17) == 0);
    for (i = 0; i < 17; i++) CHECK_EQ(r.plane2[i], 0);
    CHECK_EQ(app_eink_req_decode(b, 37, &r), APP_EINK_ERR_LEN);   /* plane 2 without flag */
    CHECK_EQ(app_eink_req_decode(b, 19, &r), APP_EINK_ERR_LEN);
    CHECK_EQ(app_eink_req_decode(b, 21, &r), APP_EINK_ERR_LEN);
    /* partial with plane 2: 37 bytes */
    b[1] = APP_EINK_F_PLANE2 | APP_EINK_F_NO_PON; b[2] = 0xFF;
    CHECK_EQ(app_eink_req_decode(b, 37, &r), APP_EINK_OK);
    CHECK_EQ(r.flags, 6);
    CHECK(memcmp(r.frame, &b[3], 17) == 0);
    CHECK(memcmp(r.plane2, &b[20], 17) == 0);
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_LEN);   /* flag without plane 2 */
    /* release flag: partial (any length rule unchanged) */
    b[1] = APP_EINK_F_RELEASE | APP_EINK_F_NO_RESET;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    CHECK_EQ(r.flags, 9);
    /* deep sleep: partial with any other flag */
    b[1] = APP_EINK_F_DEEP_SLEEP | APP_EINK_F_RELEASE;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    CHECK_EQ(r.flags, 0x18);
    /* sampling flags: sub-flags need their parent */
    b[1] = APP_EINK_F_SAMPLE;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    b[1] = APP_EINK_F_SAMPLE | APP_EINK_F_SAMPLE_FLG | APP_EINK_F_FLG_DUMMY | APP_EINK_F_NO_RESET;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    CHECK_EQ(r.flags, 0xE1);
    b[1] = APP_EINK_F_SAMPLE_FLG;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    b[1] = APP_EINK_F_SAMPLE | APP_EINK_F_FLG_DUMMY;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    b[1] = APP_EINK_F_FLG_DUMMY;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    /* full: 20 bytes, flags 0, pad 0xFF only */
    b[0] = APP_EINK_MODE_FULL; b[1] = 0; b[2] = 0xFF;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    CHECK_EQ(r.mode, 2);
    CHECK(memcmp(r.frame, &b[3], 17) == 0);
    CHECK_EQ(app_eink_req_decode(b, 37, &r), APP_EINK_ERR_LEN);
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_ERR_LEN);
    b[1] = APP_EINK_F_NO_RESET;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    b[1] = APP_EINK_F_NO_PON;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    b[1] = APP_EINK_F_RELEASE;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    b[1] = APP_EINK_F_DEEP_SLEEP | APP_EINK_F_RELEASE;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    b[1] = APP_EINK_F_DEEP_SLEEP | APP_EINK_F_PLANE2;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    b[1] = APP_EINK_F_SAMPLE | APP_EINK_F_SAMPLE_FLG | APP_EINK_F_FLG_DUMMY | APP_EINK_F_RELEASE;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_OK);
    b[1] = APP_EINK_F_SAMPLE_FLG;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    b[1] = 0; b[2] = 0x00;
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    /* clear: 3 bytes */
    b[0] = APP_EINK_MODE_CLEAR; b[1] = 0; b[2] = 0xFF;
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_OK);
    CHECK_EQ(r.mode, 3);
    for (i = 0; i < 17; i++) CHECK_EQ(r.frame[i], 0);
    CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_LEN);
    b[1] = APP_EINK_F_PLANE2;
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_ERR_PARAM);
    b[1] = APP_EINK_F_RELEASE;
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_OK);
    b[1] = APP_EINK_F_DEEP_SLEEP;
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_OK);
    b[1] = APP_EINK_F_DEEP_SLEEP | APP_EINK_F_NO_RESET;
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_ERR_PARAM);
    b[1] = APP_EINK_F_SAMPLE;
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_OK);
    /* read: [4, rflags, cmd, n], read list only, n 1..8 */
    b[0] = APP_EINK_MODE_READ; b[1] = 0; b[2] = 0x70; b[3] = 2;
    CHECK_EQ(app_eink_req_decode(b, 4, &r), APP_EINK_OK);
    CHECK_EQ(r.mode, 4); CHECK_EQ(r.flags, 0); CHECK_EQ(r.pad, 0x70); CHECK_EQ(r.rn, 2);
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_ERR_LEN);
    CHECK_EQ(app_eink_req_decode(b, 5, &r), APP_EINK_ERR_LEN);
    b[1] = APP_EINK_R_DUMMY | APP_EINK_R_NINE;
    CHECK_EQ(app_eink_req_decode(b, 4, &r), APP_EINK_OK);
    b[1] = 0x04;
    CHECK_EQ(app_eink_req_decode(b, 4, &r), APP_EINK_ERR_PARAM);
    b[1] = 0;
    b[3] = 0;
    CHECK_EQ(app_eink_req_decode(b, 4, &r), APP_EINK_ERR_PARAM);
    b[3] = 8;
    CHECK_EQ(app_eink_req_decode(b, 4, &r), APP_EINK_OK);
    b[3] = 9;
    CHECK_EQ(app_eink_req_decode(b, 4, &r), APP_EINK_ERR_PARAM);
    b[3] = 1;
    for (i = 0; i < 256; i++) {
        bool listed = i == 0x70 || i == 0x71 || i == 0x40 || i == 0x2D || i == 0x2E || i == 0x2F;
        b[2] = (uint8_t)i;
        CHECK_EQ(app_eink_read_cmd_ok((uint8_t)i), listed);
        CHECK_EQ(app_eink_req_decode(b, 4, &r) == APP_EINK_OK, listed);
    }
    /* never an action opcode */
    CHECK(!app_eink_read_cmd_ok(0x12) && !app_eink_read_cmd_ok(0x04) &&
          !app_eink_read_cmd_ok(0x02) && !app_eink_read_cmd_ok(0x07) && !app_eink_read_cmd_ok(0x00));
    /* select: [5, page 0..APP_EINK_PAGES] */
    CHECK_EQ(APP_EINK_EV_MAX, 24); CHECK_EQ(APP_EINK_PAGES, 3);
    b[0] = APP_EINK_MODE_SELECT;
    for (i = 0; i < 256; i++) {
        b[1] = (uint8_t)i;
        CHECK_EQ(app_eink_req_decode(b, 2, &r), i <= (int)APP_EINK_PAGES ? APP_EINK_OK
                                                                         : APP_EINK_ERR_PARAM);
    }
    b[1] = 1;
    CHECK_EQ(app_eink_req_decode(b, 2, &r), APP_EINK_OK);
    CHECK_EQ(r.mode, 5); CHECK_EQ(r.flags, 1);
    CHECK_EQ(app_eink_req_decode(b, 1, &r), APP_EINK_ERR_LEN);
    CHECK_EQ(app_eink_req_decode(b, 3, &r), APP_EINK_ERR_LEN);
    /* bad modes, short writes */
    b[1] = 0;
    for (i = 0; i < 256; i++) {
        if (i >= 1 && i <= 5) continue;
        b[0] = (uint8_t)i;
        CHECK_EQ(app_eink_req_decode(b, 20, &r), APP_EINK_ERR_PARAM);
    }
    CHECK_EQ(app_eink_req_decode(b, 0, &r), APP_EINK_ERR_LEN);
    CHECK_EQ(app_eink_req_decode(b, 2, &r), APP_EINK_ERR_LEN);
    /* every length 0..64 for every mode: never OK outside the documented lengths */
    for (i = 1; i <= 3; i++) {
        int n;
        b[0] = (uint8_t)i; b[2] = 0xFF;
        for (n = 0; n <= 64; n++) {
            uint8_t want_ok;
            b[1] = 0;
            want_ok = (i == 1 && n == 20) || (i == 2 && n == 20) || (i == 3 && n == 3);
            CHECK_EQ(app_eink_req_decode(b, (uint16_t)n, &r) == APP_EINK_OK, want_ok);
            b[1] = APP_EINK_F_PLANE2;
            want_ok = (i == 1 && n == 37);
            CHECK_EQ(app_eink_req_decode(b, (uint16_t)n, &r) == APP_EINK_OK, want_ok);
        }
    }
    CHECK_EQ(APP_EINK_REQ_MAX, 37);

    /* deep sleep: only a job with a reset pulse may follow */
    {
        static const struct { uint8_t mode, flags; bool resets; } c[] = {
            { APP_EINK_MODE_PARTIAL, 0, true },
            { APP_EINK_MODE_PARTIAL, APP_EINK_F_DEEP_SLEEP | APP_EINK_F_PLANE2, true },
            { APP_EINK_MODE_PARTIAL, APP_EINK_F_NO_RESET, false },
            { APP_EINK_MODE_PARTIAL, APP_EINK_F_NO_RESET | APP_EINK_F_DEEP_SLEEP, false },
            { APP_EINK_MODE_FULL, 0, true },
            { APP_EINK_MODE_FULL, APP_EINK_F_DEEP_SLEEP, true },
            { APP_EINK_MODE_CLEAR, APP_EINK_F_RELEASE, true },
        };
        for (i = 0; i < (int)(sizeof c / sizeof c[0]); i++) {
            memset(&r, 0, sizeof r);
            r.mode = c[i].mode;
            r.flags = c[i].flags;
            CHECK_EQ(app_eink_req_resets(&r), c[i].resets);
            CHECK_EQ(app_eink_req_check_panel(&r, false, false), APP_EINK_OK);
            CHECK_EQ(app_eink_req_check_panel(&r, true, true),
                     c[i].resets ? APP_EINK_OK : APP_EINK_ERR_DSLP);
        }
        /* read: refused in deep sleep and before the pins are driven; select never */
        memset(&r, 0, sizeof r);
        r.mode = APP_EINK_MODE_READ;
        CHECK_EQ(app_eink_req_resets(&r), false);
        CHECK_EQ(app_eink_req_check_panel(&r, false, true), APP_EINK_OK);
        CHECK_EQ(app_eink_req_check_panel(&r, false, false), APP_EINK_ERR_PANEL);
        CHECK_EQ(app_eink_req_check_panel(&r, true, true), APP_EINK_ERR_DSLP);
        r.mode = APP_EINK_MODE_SELECT;
        CHECK_EQ(app_eink_req_resets(&r), false);
        CHECK_EQ(app_eink_req_check_panel(&r, true, false), APP_EINK_OK);
        /* a NO_RESET partial does not need driven pins (it drives them itself) */
        r.mode = APP_EINK_MODE_PARTIAL; r.flags = APP_EINK_F_NO_RESET;
        CHECK_EQ(app_eink_req_check_panel(&r, false, false), APP_EINK_OK);
    }

    /* sample events: first/last always, otherwise only changes; buffer bound */
    {
        static app_eink_ev_t ev[APP_EINK_EV_MAX];
        app_eink_ev_t e = { 0, APP_EINK_EV_FIRST | APP_EINK_EV_P07, 0 }, prev;
        uint8_t n = 0, fl = 0, pg[APP_EINK_PAGE_LEN];
        n = app_eink_ev_add(ev, n, &e, false, &e, &fl);
        CHECK_EQ(n, 1);
        prev = e;
        e.t_ms = 50; e.info = APP_EINK_EV_P07;
        n = app_eink_ev_add(ev, n, &e, true, &prev, &fl);
        CHECK_EQ(n, 1);                                       /* no change: dropped */
        prev = e;
        e.t_ms = 100; e.info = 0;
        n = app_eink_ev_add(ev, n, &e, true, &prev, &fl);
        CHECK_EQ(n, 2);                                       /* P0_7 changed */
        prev = e;
        e.t_ms = 150; e.info = APP_EINK_EV_FLG; e.flg = 0;
        n = app_eink_ev_add(ev, n, &e, true, &prev, &fl);
        CHECK_EQ(n, 3);                                       /* FLG became valid */
        prev = e;
        e.t_ms = 200; e.flg = 0x02;
        n = app_eink_ev_add(ev, n, &e, true, &prev, &fl);
        CHECK_EQ(n, 4);                                       /* FLG value changed */
        prev = e;
        e.t_ms = 2500; e.info = APP_EINK_EV_FLG | APP_EINK_EV_LAST;
        n = app_eink_ev_add(ev, n, &e, true, &prev, &fl);
        CHECK_EQ(n, 5);                                       /* last: kept */
        prev = e;
        e.t_ms = 0; e.info = APP_EINK_EV_FLG | APP_EINK_EV_FIRST | APP_EINK_EV_PASS2;
        n = app_eink_ev_add(ev, n, &e, true, &prev, &fl);
        CHECK_EQ(n, 6); CHECK_EQ(fl, 0);
        CHECK_EQ(ev[4].t_ms, 2500); CHECK_EQ(ev[5].info & APP_EINK_EV_PASS2, APP_EINK_EV_PASS2);
        /* page 1 */
        app_eink_page_encode(1, ev, n, pg);
        CHECK_EQ(APP_EINK_PAGE_LEN, 34);
        CHECK_EQ(pg[0], 0x11); CHECK_EQ(pg[1], 6);
        CHECK_EQ(pg[2], 0); CHECK_EQ(pg[3], 0); CHECK_EQ(pg[4], APP_EINK_EV_FIRST | APP_EINK_EV_P07);
        CHECK_EQ(pg[2 + 4 * 4], 2500 & 0xFF); CHECK_EQ(pg[3 + 4 * 4], 2500 >> 8);
        for (i = 2 + 4 * 6; i < (int)APP_EINK_PAGE_LEN; i++) CHECK_EQ(pg[i], 0);
        app_eink_page_encode(2, ev, n, pg);
        CHECK_EQ(pg[0], 0x12); CHECK_EQ(pg[1], 6);
        for (i = 2; i < (int)APP_EINK_PAGE_LEN; i++) CHECK_EQ(pg[i], 0);
        app_eink_page_encode(9, ev, n, pg);                   /* out of range: header only */
        CHECK_EQ(pg[0], 0x19);
        for (i = 2; i < (int)APP_EINK_PAGE_LEN; i++) CHECK_EQ(pg[i], 0);
        /* fill up: overflow flag, count bounded */
        for (i = 0; i < 100; i++) {
            e.t_ms = (uint16_t)i; e.info = APP_EINK_EV_FIRST;
            n = app_eink_ev_add(ev, n, &e, true, &prev, &fl);
        }
        CHECK_EQ(n, APP_EINK_EV_MAX); CHECK_EQ(fl, APP_EINK_SMP_FULL);
        app_eink_page_encode(APP_EINK_PAGES, ev, n, pg);
        CHECK_EQ(pg[1], APP_EINK_EV_MAX);
        CHECK_EQ(pg[2 + 4 * 7], (uint8_t)(APP_EINK_EV_MAX - 6 - 1));   /* fill t_ms = index - 6 */
    }

    app_eink_status_encode(&s, st);
    CHECK_EQ(st[0], APP_EINK_STATUS_FORMAT);
    CHECK_EQ(st[1], 2); CHECK_EQ(st[2], 1); CHECK_EQ(st[3], 5); CHECK_EQ(st[4], 4);
    CHECK_EQ(st[5], 3); CHECK_EQ(st[6], 1); CHECK_EQ(st[7], 5); CHECK_EQ(st[8], 0);
    CHECK_EQ(APP_EINK_STATUS_LEN, 25); CHECK_EQ(st[0], 3); CHECK_EQ(st[9], 1);
    CHECK_EQ(st[10], 0x70); CHECK_EQ(st[11], 1); CHECK_EQ(st[12], 2);
    CHECK_EQ(st[13], 0xA1); CHECK_EQ(st[14], 0xB2); CHECK_EQ(st[20], 0x99);
    CHECK_EQ(st[21], 7); CHECK_EQ(st[22], 3); CHECK_EQ(st[23], 0x34); CHECK_EQ(st[24], 0x12);
}

int main(void)
{
    test_battery();
    test_comfort_and_units();
    test_time();
    test_settings();
    test_settings_stored();
    test_bthome();
    test_diag();
    test_hwcfg();
    test_dump();
    test_bg_layout();
    test_bg_capacity();
    test_bg_choice();
    test_bg_counter();
    test_bg_plan();
    test_bg_other();
    test_bg_way_back();
    test_bg_status();
    test_bg_writes();
    test_crc();
    test_bg_cache();
    test_ffw_window();
    test_ffw_check();
    test_xiaomi_data_never_written();
    test_suota_guard();
    test_real_dump();
    test_rc_window();
    test_rc_clean_steps();
    test_rc_hold();
    test_rc_safe();
    test_rc_crash();
    test_rc_guard();
    test_adv_retry();
    test_eink_req();
    printf("%d checks, %d failures\n", checks, fails);
    return fails ? 1 : 0;
}
