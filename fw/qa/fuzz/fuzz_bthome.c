/* Fuzz harness: BTHome v2 payload builders (fw/lib/bthome, app_build_bthome_svc_data in
 * fw/app/app_logic.c) with extreme sensor values, arbitrary object order, names and
 * output capacities. Invariants:
 *   B1  no builder writes past `cap` (canary after an exact-size heap buffer + ASan);
 *   B2  a returned length is <= cap and <= 31 (one advertising PDU);
 *   B3  app_build_bthome_svc_data() output parses back as UUID 0xFCD2 + device info 0x40
 *       + objects in ascending id order, with battery <= 100, humidity <= 10000 and the
 *       other values equal to the (clamped) inputs;
 *   B4  bthome_add_* never lets len exceed BTHOME_MAX_PAYLOAD and enforces id order. */
#include "fuzz_common.h"
#include "bthome.h"
#include "app_logic.h"

static void check_svc_data(const app_readings_t *rd, uint8_t pid, const uint8_t *o, size_t n)
{
    size_t i = 3;
    int last = -1;
    bool got_t = false, got_h = false, got_b = false, got_v = false;

    QA_CHECK(n >= 5, "svc data len %zu", n);
    QA_CHECK(o[0] == 0xD2 && o[1] == 0xFC, "uuid %02x%02x", o[1], o[0]);
    QA_CHECK(o[2] == 0x40, "device info %02x", o[2]);
    while (i < n) {
        uint8_t id = o[i++];
        size_t sz = (id == 0x02 || id == 0x03 || id == 0x0C) ? 2u : 1u;
        QA_CHECK(id == 0x00 || id == 0x01 || id == 0x02 || id == 0x03 || id == 0x0C,
                 "unknown object id %02x", id);
        QA_CHECK((int)id > last, "object order %02x after %02x", id, last);
        QA_CHECK(i + sz <= n, "object %02x truncated", id);
        last = id;
        switch (id) {
        case 0x00:
            QA_CHECK(o[i] == pid, "packet id");
            break;
        case 0x01:
            got_b = true;
            QA_CHECK(o[i] <= 100 && o[i] == (rd->batt_pct > 100 ? 100 : rd->batt_pct),
                     "battery %u", o[i]);
            break;
        case 0x02:
            got_t = true;
            QA_CHECK((int16_t)(o[i] | (o[i + 1] << 8)) == rd->t_centi_c, "temperature");
            break;
        case 0x03: {
            uint16_t h = (uint16_t)(o[i] | (o[i + 1] << 8));
            got_h = true;
            QA_CHECK(h <= 10000u && h == (rd->rh_centi > 10000u ? 10000u : rd->rh_centi),
                     "humidity %u", h);
            break;
        }
        case 0x0C:
            got_v = true;
            QA_CHECK((uint16_t)(o[i] | (o[i + 1] << 8)) == rd->batt_mv, "voltage");
            break;
        }
        i += sz;
    }
    QA_CHECK(got_b == rd->batt_valid && got_v == rd->batt_valid, "battery objects");
    QA_CHECK(got_t == rd->th_valid && got_h == rd->th_valid, "T/RH objects");
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size)
{
    qa_rd_t r = { data, size };
    app_readings_t rd;
    uint8_t pid;
    size_t cap, n;
    uint8_t *out;

    /* 1. application builder */
    rd.th_valid = qa_bool(&r);
    rd.t_centi_c = (int16_t)qa_u16(&r);
    rd.rh_centi = qa_u16(&r);
    rd.batt_valid = qa_bool(&r);
    rd.batt_mv = qa_u16(&r);
    rd.batt_pct = qa_u8(&r);
    pid = qa_u8(&r);
    cap = qa_u8(&r) % 40u;
    out = malloc(cap + 1u);
    QA_CHECK(out != NULL, "oom");
    out[cap] = 0xA5;
    n = app_build_bthome_svc_data(&rd, pid, out, cap);
    QA_CHECK(out[cap] == 0xA5, "svc data overran cap %zu", cap);
    QA_CHECK(n <= cap && n <= BTHOME_ADV_MAX - 2u, "svc len %zu cap %zu", n, cap);
    if (cap >= 26u)
        QA_CHECK(n > 0, "a full reading set must fit the 26-byte service data (cap %zu)", cap);
    if (n)
        check_svc_data(&rd, pid, out, n);
    free(out);

    /* 2. raw encoder API: arbitrary call sequence, name and caps */
    {
        bthome_t b;
        unsigned ops = qa_u8(&r) % 32u, k;
        char name[40];
        size_t nl = qa_u8(&r) % sizeof(name);
        int last_ok = -1;

        bthome_init(&b, qa_bool(&r));
        for (k = 0; k < ops; k++) {
            uint8_t op = qa_u8(&r) % 5u;
            uint16_t v = qa_u16(&r);
            uint8_t before = b.len;
            int rc, id;
            switch (op) {
            case 0: rc = bthome_add_packet_id(&b, (uint8_t)v); id = 0x00; break;
            case 1: rc = bthome_add_battery(&b, (uint8_t)v); id = 0x01; break;
            case 2: rc = bthome_add_temperature(&b, (int16_t)v); id = 0x02; break;
            case 3: rc = bthome_add_humidity(&b, v); id = 0x03; break;
            default: rc = bthome_add_voltage(&b, v); id = 0x0C; break;
            }
            QA_CHECK(b.len <= BTHOME_MAX_PAYLOAD, "len %u", b.len);
            if (rc == BTHOME_OK) {
                QA_CHECK(id > last_ok, "accepted id %02x after %02x", id, last_ok);
                last_ok = id;
                QA_CHECK(b.len > before, "len did not grow");
            } else {
                QA_CHECK(b.len == before, "failed add changed len");
            }
        }
        qa_bytes(&r, (uint8_t *)name, nl);
        name[nl] = '\0';
        cap = qa_u8(&r) % 48u;
        out = malloc(cap + 1u);
        QA_CHECK(out != NULL, "oom");
        out[cap] = 0xA5;
        n = bthome_build_adv(out, cap, &b);
        QA_CHECK(out[cap] == 0xA5 && n <= cap && n <= BTHOME_ADV_MAX, "adv %zu cap %zu", n, cap);
        out[cap] = 0xA5;
        n = bthome_build_packet(out, cap, qa_bool(&r) ? NULL : name, &b);
        QA_CHECK(out[cap] == 0xA5 && n <= cap && n <= BTHOME_ADV_MAX, "packet %zu cap %zu", n,
                 cap);
        free(out);
    }
    return 0;
}
