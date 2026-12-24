/* BTHome v2 (https://bthome.io/format/) advertisement encoder, unencrypted only.
 * Pure C, no dependencies beyond <stdint.h>/<stddef.h>/<stdbool.h>/<string.h>. */
#ifndef BTHOME_H
#define BTHOME_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#define BTHOME_UUID16          0xFCD2u
#define BTHOME_ADV_MAX         31
#define BTHOME_MAX_PAYLOAD     24   /* device-info byte + objects */

#define BTHOME_OK              0
#define BTHOME_ERR_ORDER      (-1)  /* objects must be added in strictly ascending id order */
#define BTHOME_ERR_SPACE      (-2)
#define BTHOME_ERR_RANGE      (-3)

#define BTHOME_ID_PACKET_ID    0x00
#define BTHOME_ID_BATTERY      0x01
#define BTHOME_ID_TEMPERATURE  0x02
#define BTHOME_ID_HUMIDITY     0x03
#define BTHOME_ID_VOLTAGE      0x0C

typedef struct {
    uint8_t buf[BTHOME_MAX_PAYLOAD];  /* buf[0] = device info byte */
    uint8_t len;
    int16_t last_id;                  /* -1 = none yet */
} bthome_t;

/* Start a payload. trigger_based sets device-info bit 2 (0x44 instead of 0x40). */
void bthome_init(bthome_t *b, bool trigger_based);

/* Add objects. Must be called in ascending object-id order (spec requirement). */
int bthome_add_packet_id(bthome_t *b, uint8_t id);
int bthome_add_battery(bthome_t *b, uint8_t percent);              /* 0..100 % */
int bthome_add_temperature(bthome_t *b, int16_t centi_c);          /* 0.01 degC */
int bthome_add_humidity(bthome_t *b, uint16_t centi_pct);          /* 0.01 % */
int bthome_add_voltage(bthome_t *b, uint16_t millivolt);           /* 0.001 V */

/* AD structure "Service Data - 16-bit UUID": len, 0x16, 0xD2, 0xFC, payload.
 * Returns bytes written, or 0 if cap too small / nothing added. */
size_t bthome_build_adv(uint8_t *out, size_t cap, const bthome_t *b);

/* Full adv packet: Flags (02 01 06) + [Shortened Local Name (0x08)] + service data.
 * name may be NULL/empty (omitted). Returns length (<= 31) or 0 if it does not
 * fit in 31 bytes or in cap; out contents are then unspecified. */
size_t bthome_build_packet(uint8_t *out, size_t cap, const char *name, const bthome_t *b);

#endif
