/* SUOTA session guard, pure decisions. See suota_guard_logic.h. */
#include "suota_guard_logic.h"

#define SG_HDR_LEN 64u

static sg_verdict_t verdict(uint8_t action, uint8_t status)
{
    sg_verdict_t v;
    v.action = action;
    v.status = status;
    return v;
}

sg_verdict_t sg_mem_dev(uint32_t mem_dev, bool session_active, uint32_t img_idx,
                        uint32_t image_len, uint8_t precond)
{
    uint8_t cmd = (uint8_t)(mem_dev >> 24);

    switch (cmd) {
    case SG_MEM_IMG_SPI_FLASH:
        /* the bank is the low 16 bits: refuse a wrong one before the SDK stores anything */
        if ((mem_dev & 0xFFFFu) > 2u)
            return verdict(SG_REFUSE, SG_ST_INVAL_IMG_BANK);
        if (precond == SG_PRE_NOT_READY)
            return verdict(SG_REFUSE, SG_ST_NOT_READY);
        if (precond != SG_PRE_OK)
            return verdict(SG_REFUSE, SG_ST_APP_ERROR);
        return verdict(SG_PASS, 0);
    case SG_CMD_IMG_END:
        if (!session_active || image_len <= SG_HDR_LEN || img_idx != image_len)
            return verdict(SG_REFUSE, SG_ST_APP_ERROR);
        return verdict(SG_PASS, 0);
    case SG_CMD_REBOOT:
    case SG_CMD_SERVICE_EXIT:
        return verdict(SG_PASS, 0);
    default:
        return verdict(SG_REFUSE, SG_ST_INVAL_MEM_TYPE);
    }
}

sg_verdict_t sg_lock_check(bool locked, uint32_t mem_dev)
{
    if (locked && (uint8_t)(mem_dev >> 24) != SG_CMD_REBOOT)
        return verdict(SG_REFUSE, SG_ST_LOCKED);
    return verdict(SG_PASS, 0);
}

bool sg_img_end_locks(uint32_t crc_calc)
{
    return crc_calc == 0u;
}

sg_verdict_t sg_img_end_base(uint32_t mem_base_add, uint32_t win_lo, uint32_t win_hi)
{
    if (win_lo >= win_hi || mem_base_add != win_lo)
        return verdict(SG_REFUSE, SG_ST_APP_ERROR);
    return verdict(SG_PASS, 0);
}

sg_verdict_t sg_block(uint8_t mem_dev, bool session_active, uint32_t gpio_map,
                      uint32_t img_idx, uint32_t block_len, uint32_t image_len,
                      bool *xor_only)
{
    *xor_only = false;
    if (mem_dev != SG_MEM_IMG_SPI_FLASH)
        return verdict(SG_PASS, 0);    /* the SDK answers INVAL_MEM_TYPE itself */
    if (!session_active)
        return verdict(SG_REFUSE, SG_ST_EXT_MEM_WRITE_ERR);
    if (gpio_map != SG_GPIO_MAP_BOARD)
        return verdict(SG_REFUSE, SG_ST_INVAL_MEM_TYPE);
    /* no image data left: only the trailing XOR byte may follow */
    if (img_idx != 0u && img_idx >= image_len) {
        if (block_len != 1u)
            return verdict(SG_REFUSE, SG_ST_EXT_MEM_WRITE_ERR);  /* nothing left to write */
        *xor_only = true;
    }
    return verdict(SG_PASS, 0);
}

sg_verdict_t sg_first_block(const uint8_t *blk, uint32_t block_len, uint32_t win_lo,
                            uint32_t win_hi)
{
    uint32_t size;
    if (block_len < SG_HDR_LEN)
        return verdict(SG_PASS, 0);
    size = (uint32_t)blk[4] | ((uint32_t)blk[5] << 8) | ((uint32_t)blk[6] << 16) |
           ((uint32_t)blk[7] << 24);
    if (size == 0u || size > SG_MAX_CODE_SIZE || win_lo >= win_hi ||
        win_hi - win_lo < SG_HDR_LEN || size > win_hi - win_lo - SG_HDR_LEN)
        return verdict(SG_REFUSE, SG_ST_INVAL_IMG_SIZE);
    return verdict(SG_PASS, 0);
}
