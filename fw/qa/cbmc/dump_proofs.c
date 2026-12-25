/* CBMC proof harness for the memory dump request of the MINIMAL image, app_dump_parse() in
 * fw/app/app_logic.c (all inputs).
 *
 *   make -C fw/qa cbmc      (QA image)
 *
 *   D1  a request that is accepted names a known region and lies inside it. */
#include <stdint.h>
#include "app_logic.h"

uint8_t nondet_u8(void);
uint16_t nondet_u16(void);
uint32_t nondet_u32(void);

void proof_dump_request(void)
{
    uint8_t buf[APP_DUMP_REQ_LEN];
    uint32_t size[APP_DUMP_NREGIONS];
    app_dump_req_t r;
    unsigned i;

    for (i = 0; i < sizeof(buf); i++)
        buf[i] = nondet_u8();
    for (i = 0; i < APP_DUMP_NREGIONS; i++)
        size[i] = nondet_u32();
    if (app_dump_parse(buf, nondet_u16(), size, &r) != APP_DUMP_OK)
        return;
    __CPROVER_assert(r.region < APP_DUMP_NREGIONS && r.length > 0u, "D1 known region, not empty");
    __CPROVER_assert((uint64_t)r.offset + r.length <= size[r.region], "D1 inside the region");
}
