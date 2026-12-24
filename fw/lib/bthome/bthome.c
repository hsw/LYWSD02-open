#include "bthome.h"
#include <string.h>

void bthome_init(bthome_t *b, bool trigger_based)
{
    memset(b, 0, sizeof *b);
    /* bit0 encrypt=0, bit2 trigger-based, bits7:5 version=2 */
    b->buf[0] = (uint8_t)(0x40 | (trigger_based ? 0x04 : 0x00));
    b->len = 1;
    b->last_id = -1;
}

static int add(bthome_t *b, uint8_t id, const uint8_t *data, uint8_t n)
{
    if (b->last_id >= id)
        return BTHOME_ERR_ORDER;
    if (b->len + 1 + n > BTHOME_MAX_PAYLOAD)
        return BTHOME_ERR_SPACE;
    b->buf[b->len++] = id;
    memcpy(&b->buf[b->len], data, n);
    b->len = (uint8_t)(b->len + n);
    b->last_id = id;
    return BTHOME_OK;
}

static int add16(bthome_t *b, uint8_t id, uint16_t v)
{
    uint8_t d[2] = { (uint8_t)v, (uint8_t)(v >> 8) };  /* little endian */
    return add(b, id, d, 2);
}

int bthome_add_packet_id(bthome_t *b, uint8_t id) { return add(b, BTHOME_ID_PACKET_ID, &id, 1); }

int bthome_add_battery(bthome_t *b, uint8_t pct)
{
    if (pct > 100)
        return BTHOME_ERR_RANGE;
    return add(b, BTHOME_ID_BATTERY, &pct, 1);
}

int bthome_add_temperature(bthome_t *b, int16_t c) { return add16(b, BTHOME_ID_TEMPERATURE, (uint16_t)c); }
int bthome_add_humidity(bthome_t *b, uint16_t h)  { return add16(b, BTHOME_ID_HUMIDITY, h); }
int bthome_add_voltage(bthome_t *b, uint16_t mv)  { return add16(b, BTHOME_ID_VOLTAGE, mv); }

size_t bthome_build_adv(uint8_t *out, size_t cap, const bthome_t *b)
{
    size_t total = 4u + b->len;  /* len, type, uuid lo, uuid hi, payload */
    if (b->len < 2 || total > cap || total > BTHOME_ADV_MAX)  /* len<2: no objects */
        return 0;
    out[0] = (uint8_t)(3 + b->len);  /* type + uuid(2) + payload */
    out[1] = 0x16;
    out[2] = (uint8_t)(BTHOME_UUID16 & 0xFF);
    out[3] = (uint8_t)(BTHOME_UUID16 >> 8);
    memcpy(&out[4], b->buf, b->len);
    return total;
}

size_t bthome_build_packet(uint8_t *out, size_t cap, const char *name, const bthome_t *b)
{
    size_t nlen = 0;
    if (name)
        while (name[nlen])
            nlen++;
    size_t sd = 4u + b->len;
    size_t total = 3 + (nlen ? 2 + nlen : 0) + sd;
    if (b->len < 2 || total > BTHOME_ADV_MAX || total > cap)
        return 0;
    size_t p = 0;
    out[p++] = 0x02; out[p++] = 0x01; out[p++] = 0x06;  /* Flags: LE general discoverable, no BR/EDR */
    if (nlen) {
        out[p++] = (uint8_t)(nlen + 1);
        out[p++] = 0x08;  /* Shortened Local Name */
        memcpy(&out[p], name, nlen);
        p += nlen;
    }
    return bthome_build_adv(&out[p], cap - p, b) ? p + sd : 0;
}
