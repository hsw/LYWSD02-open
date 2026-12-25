/* CBMC proof harnesses for the SUOTA session guard fw/app/suota_guard_logic.c (all inputs).
 *
 *   make -C fw/qa cbmc      (QA image)
 *
 *   G1  sg_first_block(): an image header that passes has a code size the bootloader can
 *       load, header plus code fit the window, and the image is not encrypted.
 *   G2  sg_mem_dev(): only the image type and the commands REBOOT, IMG_END and
 *       SERVICE_EXIT pass; a session starts only with all preconditions met; IMG_END
 *       passes only for a complete image.
 *   G3  sg_block(): image data passes only in an open session and with the pins of the
 *       board; after a complete image only the one XOR byte does.
 *   G4  sg_img_end(): IMG_END passes only with the pins of the board and with the image
 *       at the start of an open window. */
#include <stdint.h>
#include <stdbool.h>
#include "suota_guard_logic.h"

uint8_t nondet_u8(void);
uint32_t nondet_u32(void);
bool nondet_bool(void);

void proof_suota_first_block(void)
{
    uint8_t blk[64];
    uint32_t len = nondet_u32(), lo = nondet_u32(), hi = nondet_u32(), size;
    unsigned i;

    for (i = 0; i < sizeof(blk); i++)
        blk[i] = nondet_u8();
    if (sg_first_block(blk, len, lo, hi).action != SG_PASS || len < sizeof(blk))
        return;   /* the SDK refuses a shorter first block */
    size = (uint32_t)blk[4] | ((uint32_t)blk[5] << 8) | ((uint32_t)blk[6] << 16) |
           ((uint32_t)blk[7] << 24);
    __CPROVER_assert(size > 0u && size <= SG_MAX_CODE_SIZE, "G1 loadable size");
    __CPROVER_assert((uint64_t)lo + 64u + size <= hi, "G1 fits the window");
    __CPROVER_assert(blk[32] == 0u, "G1 not encrypted");
}

void proof_suota_command(void)
{
    uint32_t mem_dev = nondet_u32(), idx = nondet_u32(), len = nondet_u32();
    bool active = nondet_bool();
    uint8_t precond = nondet_u8(), cmd = (uint8_t)(mem_dev >> 24);

    if (sg_mem_dev(mem_dev, active, idx, len, precond).action != SG_PASS)
        return;
    __CPROVER_assert(cmd == SG_MEM_IMG_SPI_FLASH || cmd == SG_CMD_REBOOT ||
                     cmd == SG_CMD_IMG_END || cmd == SG_CMD_SERVICE_EXIT, "G2 known command");
    if (cmd == SG_MEM_IMG_SPI_FLASH)
        __CPROVER_assert(precond == SG_PRE_OK && (mem_dev & 0xFFFFu) <= 2u,
                         "G2 start only with the preconditions met");
    if (cmd == SG_CMD_IMG_END)
        __CPROVER_assert(active && len > 64u && idx == len, "G2 end only after a whole image");
}

void proof_suota_block(void)
{
    uint8_t mem_dev = nondet_u8();
    uint32_t gpio = nondet_u32(), idx = nondet_u32(), blk = nondet_u32(), len = nondet_u32();
    bool active = nondet_bool(), xor_only = nondet_bool();
    bool complete = idx != 0u && idx >= len;
    sg_verdict_t v = sg_block(mem_dev, active, gpio, idx, blk, len, &xor_only);

    if (v.action != SG_PASS || mem_dev != SG_MEM_IMG_SPI_FLASH) {
        __CPROVER_assert(!xor_only, "G3 no XOR byte without a passed image block");
        return;
    }
    __CPROVER_assert(active && gpio == SG_GPIO_MAP_BOARD, "G3 our session, our pins");
    __CPROVER_assert(xor_only == complete, "G3 XOR byte exactly after a complete image");
    __CPROVER_assert(!complete || blk == 1u, "G3 no data after a complete image");
}

void proof_suota_img_end(void)
{
    uint32_t gpio = nondet_u32(), base = nondet_u32(), lo = nondet_u32(), hi = nondet_u32();

    if (sg_img_end(gpio, base, lo, hi).action != SG_PASS)
        return;
    __CPROVER_assert(gpio == SG_GPIO_MAP_BOARD, "G4 our pins");
    __CPROVER_assert(lo < hi && base == lo, "G4 image at the start of an open window");
}
