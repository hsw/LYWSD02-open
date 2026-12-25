/* CBMC proof harnesses for the display renderer in fw/drivers/eink (all inputs).
 *
 *   make -C fw/qa cbmc      (QA image)
 *
 * gcc -fanalyzer gives up on eink_map_render() when it follows it from eink_render():
 * every segment of every digit doubles the number of paths. These proofs cover that call
 * chain instead. No access outside an array, no overflow and no conversion that loses a
 * value:
 *
 *   E1  eink_map_render() with any 30 state bytes and the map of any panel type.
 *   E2  eink_render() with any display state, for the temperatures that
 *       shtc3_raw_to_centi_c() can return. Above 163.7 degC the conversion to degF would
 *       leave int16_t.
 *
 * eink_raw_render() only picks the map, so E1 and E2 together hold for every panel type. */
#include <stdint.h>
#include <stdbool.h>
#include "eink.h"
#include "eink_tables.h"

uint8_t nondet_u8(void);
eink_state_t nondet_state(void);

void proof_eink_map(void)
{
    uint8_t raw[EINK_STATE_BYTES], frame[EINK_FRAME_BYTES];
    uint8_t i;

    for (i = 0; i < EINK_STATE_BYTES; i++)
        raw[i] = nondet_u8();
    eink_map_render(eink_panel_map((eink_panel_t)nondet_u8()), raw, frame);
}

void proof_eink_render(void)
{
    eink_state_t s = nondet_state();
    uint8_t frame[EINK_FRAME_BYTES];

    __CPROVER_assume(s.temp_dc >= -450 && s.temp_dc <= 1300);   /* 0.1 degC */
    eink_render(&s, frame);
}
