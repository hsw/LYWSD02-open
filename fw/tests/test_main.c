#include "hal.h"
#include "hal_stub.h"
#include "shtc3.h"
#include "bm8563.h"
#include "bthome.h"
#include <stdio.h>
#include <string.h>

static int checks, fails;
#define CHECK(c) do { checks++; if (!(c)) { fails++; printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #c); } } while (0)
#define CHECK_EQ(a, b) do { long _a = (long)(a), _b = (long)(b); checks++; if (_a != _b) { fails++; \
    printf("FAIL %s:%d: %s == %s (%ld != %ld)\n", __FILE__, __LINE__, #a, #b, _a, _b); } } while (0)
#define CHECK_BYTES(got, glen, ...) do { static const uint8_t _e[] = { __VA_ARGS__ }; checks++; \
    if ((glen) != sizeof _e || memcmp(got, _e, sizeof _e)) { fails++; printf("FAIL %s:%d: bytes mismatch (len %zu, want %zu)\n", \
    __FILE__, __LINE__, (size_t)(glen), sizeof _e); } } while (0)

static void test_shtc3(void)
{
    const uint8_t beef[] = { 0xBE, 0xEF };
    CHECK_EQ(shtc3_crc8(beef, 2), 0x92);
    CHECK_EQ(shtc3_crc8(beef, 0), 0xFF);

    /* conversions */
    CHECK_EQ(shtc3_raw_to_centi_c(0), -4500);
    CHECK_EQ(shtc3_raw_to_centi_c(0xFFFF), 13000);
    CHECK_EQ(shtc3_raw_to_centi_c(0x8000), 4250);            /* -45 + 87.5 */
    CHECK_EQ(shtc3_raw_to_centi_c(26214), -4500 + (17500L * 26214 + 32768) / 65536);
    CHECK_EQ(shtc3_raw_to_centi_c(4000), -4500 + (17500L * 4000 + 32768) / 65536);  /* negative: -34.3 */
    CHECK(shtc3_raw_to_centi_c(4000) < 0);
    CHECK_EQ(shtc3_raw_to_centi_c(0x6600), 2473);  /* 6972.66 rounds up */
    CHECK_EQ(shtc3_raw_to_centi_rh(0), 0);
    CHECK_EQ(shtc3_raw_to_centi_rh(0xFFFF), 10000);
    CHECK_EQ(shtc3_raw_to_centi_rh(0x8000), 5000);
    CHECK_EQ(shtc3_raw_to_centi_rh(0x4000), 2500);

    /* full read, normal mode: raw_t 0x6000 -> 25.0..; check against formula */
    stub_reset();
    shtc3_sim.raw_t = 0x6000;  /* -45+175*0.375 = 20.625 -> 2063 */
    shtc3_sim.raw_rh = 0x8000;
    int16_t t = 0; uint16_t rh = 0;
    CHECK_EQ(shtc3_init(), SHTC3_OK);
    CHECK(!shtc3_sim.awake);
    stub_reset();
    shtc3_sim.raw_t = 0x6000; shtc3_sim.raw_rh = 0x8000;
    CHECK_EQ(shtc3_read(&t, &rh), SHTC3_OK);
    CHECK_EQ(t, 2063);  /* 2062.5 rounds up */
    CHECK_EQ(rh, 5000);
    CHECK(!shtc3_sim.awake);
    CHECK_EQ(shtc3_sim.ncmds, 3);
    CHECK_EQ(shtc3_sim.cmds[0], 0x3517);
    CHECK_EQ(shtc3_sim.cmds[1], 0x7866);
    CHECK_EQ(shtc3_sim.cmds[2], 0xB098);

    /* negative temperature */
    stub_reset();
    shtc3_sim.raw_t = 0x1000; shtc3_sim.raw_rh = 0x0000;  /* -45 + 175/16 = -34.0625 */
    CHECK_EQ(shtc3_read(&t, &rh), SHTC3_OK);
    CHECK_EQ(t, -3406);
    CHECK_EQ(rh, 0);

    /* low-power */
    stub_reset();
    shtc3_sim.raw_t = 0x6000; shtc3_sim.raw_rh = 0x4000;
    CHECK_EQ(shtc3_read_lp(&t, &rh), SHTC3_OK);
    CHECK_EQ(shtc3_sim.cmds[1], 0x609C);
    CHECK_EQ(rh, 2500);

    /* busy: first 3 reads NACK, then OK */
    stub_reset();
    shtc3_sim.busy_reads = 3;
    CHECK_EQ(shtc3_read(&t, &rh), SHTC3_OK);
    CHECK_EQ(shtc3_sim.reads, 4);
    /* never ready: error, still goes to sleep */
    stub_reset();
    shtc3_sim.busy_reads = 100;
    CHECK_EQ(shtc3_read(&t, &rh), SHTC3_ERR_I2C);
    CHECK(!shtc3_sim.awake);
    CHECK(stub_delay_us_total < 30000);

    /* bad CRC: error, outputs untouched, sleeps */
    stub_reset();
    shtc3_sim.bad_crc = true;
    t = 77; rh = 77;
    CHECK_EQ(shtc3_read(&t, &rh), SHTC3_ERR_CRC);
    CHECK_EQ(t, 77); CHECK_EQ(rh, 77);
    CHECK(!shtc3_sim.awake);

    /* absent device */
    stub_reset();
    shtc3_sim.nack_all = true;
    CHECK_EQ(shtc3_init(), SHTC3_ERR_I2C);
    CHECK_EQ(shtc3_read(&t, &rh), SHTC3_ERR_I2C);

    /* wrong ID */
    stub_reset();
    shtc3_sim.id = 0x1234;
    CHECK_EQ(shtc3_init(), SHTC3_ERR_ID);
    /* other bits of ID are don't-care */
    stub_reset();
    shtc3_sim.id = 0x0887;
    CHECK_EQ(shtc3_init(), SHTC3_OK);

    /* split measurement: start (wake + 7866), fetch later (one read + sleep), no delay */
    stub_reset();
    shtc3_sim.raw_t = 0x6000; shtc3_sim.raw_rh = 0x8000;
    CHECK_EQ(shtc3_start(), SHTC3_OK);
    CHECK(shtc3_sim.awake);
    CHECK_EQ(shtc3_sim.ncmds, 2);
    CHECK_EQ(shtc3_sim.cmds[0], 0x3517);
    CHECK_EQ(shtc3_sim.cmds[1], 0x7866);
    CHECK_EQ(shtc3_sim.reads, 0);
    CHECK(stub_delay_us_total < 1000);      /* only the 300 us wake-up delay */
    t = 0; rh = 0;
    CHECK_EQ(shtc3_fetch(&t, &rh), SHTC3_OK);
    CHECK_EQ(t, 2063);
    CHECK_EQ(rh, 5000);
    CHECK_EQ(shtc3_sim.reads, 1);
    CHECK_EQ(shtc3_sim.ncmds, 3);
    CHECK_EQ(shtc3_sim.cmds[2], 0xB098);
    CHECK(!shtc3_sim.awake);
    CHECK(stub_delay_us_total < 1000);      /* no busy wait in either half */
    /* fetch too early (NACK): one read only, error, outputs untouched, asleep */
    stub_reset();
    shtc3_sim.busy_reads = 1;
    CHECK_EQ(shtc3_start(), SHTC3_OK);
    t = 77; rh = 77;
    CHECK_EQ(shtc3_fetch(&t, &rh), SHTC3_ERR_I2C);
    CHECK_EQ(shtc3_sim.reads, 1);
    CHECK_EQ(t, 77); CHECK_EQ(rh, 77);
    CHECK(!shtc3_sim.awake);
    /* bad CRC on fetch */
    stub_reset();
    shtc3_sim.bad_crc = true;
    CHECK_EQ(shtc3_start(), SHTC3_OK);
    CHECK_EQ(shtc3_fetch(&t, &rh), SHTC3_ERR_CRC);
    CHECK(!shtc3_sim.awake);
    /* measure command refused: error, sensor back asleep */
    stub_reset();
    shtc3_sim.nack_meas = true;
    CHECK_EQ(shtc3_start(), SHTC3_ERR_I2C);
    CHECK(!shtc3_sim.awake);
    CHECK_EQ(shtc3_sim.cmds[shtc3_sim.ncmds - 1], 0xB098);
    /* absent sensor */
    stub_reset();
    shtc3_sim.nack_all = true;
    CHECK_EQ(shtc3_start(), SHTC3_ERR_I2C);

    /* reset */
    stub_reset();
    CHECK_EQ(shtc3_reset(), SHTC3_OK);
    CHECK_EQ(shtc3_sim.cmds[0], 0x805D);
}

static void test_bm8563(void)
{
    CHECK_EQ(bm8563_bcd2bin(0x59), 59);
    CHECK_EQ(bm8563_bin2bcd(59), 0x59);
    for (int i = 0; i < 100; i++)
        CHECK_EQ(bm8563_bcd2bin(bm8563_bin2bcd((uint8_t)i)), i);

    uint32_t e;
    bm8563_time_t t;
    /* known epochs */
    t = (bm8563_time_t){ 2000, 1, 1, 0, 0, 0, 0 };
    CHECK_EQ(bm8563_to_epoch(&t, &e), 0); CHECK_EQ(e, 946684800u);
    t = (bm8563_time_t){ 2024, 2, 29, 12, 34, 56, 0 };
    CHECK_EQ(bm8563_to_epoch(&t, &e), 0); CHECK_EQ(e, 1709210096u);
    t = (bm8563_time_t){ 2099, 12, 31, 23, 59, 59, 0 };
    CHECK_EQ(bm8563_to_epoch(&t, &e), 0); CHECK_EQ(e, 4102444799u);
    CHECK_EQ(bm8563_weekday(2000, 1, 1), 6);    /* Saturday */
    CHECK_EQ(bm8563_weekday(2024, 2, 29), 4);   /* Thursday */
    CHECK_EQ(bm8563_weekday(2099, 12, 31), 4);  /* Thursday */

    /* round-trip, every 6007 s over the whole range plus leap-day edges */
    int bad = 0;
    for (uint64_t s = 946684800u; s <= 4102444799u; s += 6007) {
        bm8563_time_t u; uint32_t b;
        if (bm8563_from_epoch((uint32_t)s, &u) || bm8563_to_epoch(&u, &b) || b != (uint32_t)s ||
            u.weekday != bm8563_weekday(u.year, u.month, u.day))
            bad++;
    }
    CHECK_EQ(bad, 0);
    static const uint32_t edges[] = { 951782399u, 951782400u, 951868800u, 4102444799u, 946684800u,
                                      1709164800u, 1709251199u, 1709251200u };
    for (unsigned i = 0; i < sizeof edges / sizeof *edges; i++) {
        bm8563_time_t u; uint32_t b;
        CHECK_EQ(bm8563_from_epoch(edges[i], &u), 0);
        CHECK_EQ(bm8563_to_epoch(&u, &b), 0);
        CHECK_EQ(b, edges[i]);
    }
    bm8563_from_epoch(1709210096u, &t);
    CHECK(t.year == 2024 && t.month == 2 && t.day == 29 && t.hour == 12 && t.minute == 34 && t.second == 56);
    bm8563_from_epoch(951782400u, &t);   /* 2000-02-29 00:00:00 (2000 is leap) */
    CHECK(t.year == 2000 && t.month == 2 && t.day == 29);
    CHECK(bm8563_from_epoch(946684799u, &t) < 0);
    CHECK(bm8563_from_epoch(4102444800u, &t) < 0);

    /* invalid fields */
    t = (bm8563_time_t){ 2023, 2, 29, 0, 0, 0, 0 };  CHECK(bm8563_to_epoch(&t, &e) < 0); CHECK(bm8563_set(&t) < 0);
    t = (bm8563_time_t){ 2100, 1, 1, 0, 0, 0, 0 };   CHECK(bm8563_to_epoch(&t, &e) < 0);
    t = (bm8563_time_t){ 2100, 3, 1, 0, 0, 0, 0 };   CHECK(bm8563_set(&t) < 0);
    t = (bm8563_time_t){ 2024, 13, 1, 0, 0, 0, 0 };  CHECK(bm8563_to_epoch(&t, &e) < 0);
    t = (bm8563_time_t){ 2024, 1, 1, 24, 0, 0, 0 };  CHECK(bm8563_to_epoch(&t, &e) < 0);

    /* init */
    stub_reset();
    for (int i = 0; i < 16; i++) rtc_sim.reg[i] = (uint8_t)(0xF0 + i);
    CHECK_EQ(bm8563_init(), 0);
    CHECK_EQ(rtc_sim.reg[0], 0); CHECK_EQ(rtc_sim.reg[1], 0);
    /* time registers and the application's settings (0x09..0x0F) untouched */
    for (int i = 2; i < 16; i++) CHECK_EQ(rtc_sim.reg[i], 0xF0 + i);
    CHECK_EQ(rtc_sim.writes, 1);

    /* set -> registers -> get */
    stub_reset();
    t = (bm8563_time_t){ 2024, 2, 29, 23, 59, 58, 0 };
    rtc_sim.reg[2] = 0x80;  /* VL set from power loss */
    CHECK_EQ(bm8563_set(&t), 0);
    CHECK_EQ(rtc_sim.burst_time_writes, 1);
    CHECK_EQ(rtc_sim.writes, 1);
    { static const uint8_t exp[7] = { 0x58, 0x59, 0x23, 0x29, 0x04, 0x02, 0x24 };
      CHECK(memcmp(&rtc_sim.reg[2], exp, 7) == 0); }
    bool lost = true; bm8563_time_t g;
    CHECK_EQ(bm8563_get(&g, &lost), 0);
    CHECK(!lost);
    CHECK(g.year == 2024 && g.month == 2 && g.day == 29 && g.hour == 23 && g.minute == 59 &&
          g.second == 58 && g.weekday == 4);

    /* VL set with otherwise plausible time */
    rtc_sim.reg[2] |= 0x80;
    rtc_sim.reg[7] |= 0x80;  /* century bit ignored */
    CHECK_EQ(bm8563_get(&g, &lost), 0);
    CHECK(lost);
    CHECK_EQ(g.second, 58); CHECK_EQ(g.month, 2);

    /* garbage after power loss (month 0, bad BCD) */
    stub_reset();
    rtc_sim.reg[2] = 0x80; rtc_sim.reg[5] = 0x00; rtc_sim.reg[7] = 0x00;
    lost = false;
    CHECK(bm8563_get(&g, &lost) < 0);
    CHECK(lost);
    stub_reset();
    rtc_sim.reg[2] = 0x7A; rtc_sim.reg[3] = 0x01; rtc_sim.reg[4] = 0x01; rtc_sim.reg[5] = 0x01;
    rtc_sim.reg[7] = 0x01; rtc_sim.reg[8] = 0x24;
    CHECK(bm8563_get(&g, &lost) < 0);
}

static void test_bthome(void)
{
    bthome_t b;
    uint8_t out[40];
    size_t n;

    /* individual objects, byte-exact (BTHome spec examples) */
    bthome_init(&b, false);
    CHECK_EQ(bthome_add_temperature(&b, 2506), 0);      /* 25.06 C -> 02 CA 09 */
    CHECK_BYTES(b.buf, b.len, 0x40, 0x02, 0xCA, 0x09);

    bthome_init(&b, false);
    CHECK_EQ(bthome_add_humidity(&b, 5055), 0);         /* 50.55 % -> 03 BF 13 */
    CHECK_BYTES(b.buf, b.len, 0x40, 0x03, 0xBF, 0x13);

    bthome_init(&b, false);
    CHECK_EQ(bthome_add_temperature(&b, -1000), 0);     /* -10.00 C = 0xFC18 */
    CHECK_BYTES(b.buf, b.len, 0x40, 0x02, 0x18, 0xFC);

    /* all objects + service data AD */
    bthome_init(&b, false);
    CHECK_EQ(bthome_add_packet_id(&b, 0x2A), 0);
    CHECK_EQ(bthome_add_battery(&b, 93), 0);
    CHECK_EQ(bthome_add_temperature(&b, 2506), 0);
    CHECK_EQ(bthome_add_humidity(&b, 5055), 0);
    CHECK_EQ(bthome_add_voltage(&b, 3000), 0);          /* 0x0BB8 */
    n = bthome_build_adv(out, sizeof out, &b);
    CHECK_BYTES(out, n, 0x11, 0x16, 0xD2, 0xFC, 0x40, 0x00, 0x2A, 0x01, 0x5D,
                0x02, 0xCA, 0x09, 0x03, 0xBF, 0x13, 0x0C, 0xB8, 0x0B);

    /* trigger-based flag */
    bthome_init(&b, true);
    bthome_add_battery(&b, 1);
    CHECK_EQ(b.buf[0], 0x44);

    /* ordering and range */
    bthome_init(&b, false);
    CHECK_EQ(bthome_add_humidity(&b, 1), 0);
    CHECK_EQ(bthome_add_temperature(&b, 1), BTHOME_ERR_ORDER);
    CHECK_EQ(bthome_add_humidity(&b, 1), BTHOME_ERR_ORDER);  /* duplicate */
    CHECK_EQ(b.len, 4);
    CHECK_EQ(bthome_add_battery(&b, 101), BTHOME_ERR_RANGE);
    bthome_init(&b, false);
    CHECK_EQ(bthome_add_battery(&b, 100), 0);
    CHECK_EQ(bthome_add_packet_id(&b, 1), BTHOME_ERR_ORDER);

    /* small output buffer / empty payload */
    bthome_init(&b, false);
    CHECK_EQ(bthome_build_adv(out, sizeof out, &b), 0);
    bthome_add_temperature(&b, 2506);
    CHECK_EQ(bthome_build_adv(out, 7, &b), 0);
    CHECK_EQ(bthome_build_adv(out, 8, &b), 8);

    /* full packet: flags + name + service data */
    bthome_init(&b, false);
    bthome_add_temperature(&b, 2506);
    bthome_add_humidity(&b, 5055);
    n = bthome_build_packet(out, sizeof out, "LY", &b);
    CHECK_BYTES(out, n, 0x02, 0x01, 0x06, 0x03, 0x08, 'L', 'Y',
                0x0A, 0x16, 0xD2, 0xFC, 0x40, 0x02, 0xCA, 0x09, 0x03, 0xBF, 0x13);
    n = bthome_build_packet(out, sizeof out, NULL, &b);
    CHECK_EQ(n, 3 + 11);
    n = bthome_build_packet(out, sizeof out, "", &b);
    CHECK_EQ(n, 3 + 11);

    /* exactly 31 bytes OK, 32 rejected. Payload here = 4+1+... all objects (14) -> sd 18, flags 3 -> name field 10 => 8 chars */
    bthome_init(&b, false);
    bthome_add_packet_id(&b, 1); bthome_add_battery(&b, 50); bthome_add_temperature(&b, 1);
    bthome_add_humidity(&b, 1); bthome_add_voltage(&b, 1);
    n = bthome_build_packet(out, sizeof out, "12345678", &b);
    CHECK_EQ(n, 31);
    CHECK_EQ(out[3], 9);
    memset(out, 0xEE, sizeof out);
    n = bthome_build_packet(out, sizeof out, "123456789", &b);
    CHECK_EQ(n, 0);
    n = bthome_build_packet(out, 30, "12345678", &b);   /* cap too small */
    CHECK_EQ(n, 0);
    n = bthome_build_packet(out, 31, "12345678", &b);
    CHECK_EQ(n, 31);
}

int main(void)
{
    stub_reset();
    test_shtc3();
    test_bm8563();
    test_bthome();
    printf("%s: %d checks, %d failed\n", fails ? "FAILED" : "PASSED", checks, fails);
    return fails ? 1 : 0;
}
