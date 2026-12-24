/* Flash firewall, pure policy. See flash_fw_logic.h. */
#include "flash_fw_logic.h"

bool ffw_suota_window(const bg_layout_t *l, uint8_t bank, uint32_t *lo, uint32_t *hi)
{
    uint32_t off, other, limit = BG_BOOT_READ_LIMIT, cap;
    unsigned i;

    if (bank > 1u || !bg_layout_offsets_ok(l->off[0], l->off[1]))
        return false;
    off = l->off[bank];
    other = l->off[bank ^ 1u];
    if ((off % BG_SECTOR_SIZE) != 0u)
        return false;                   /* a sector erase would reach below the bank */
    if (other > off && other < limit)
        limit = other;
    for (i = 0; i < BG_PROTECT_N; i++)
        if (bg_protected[i].start > off && bg_protected[i].start < limit)
            limit = bg_protected[i].start;
    /* no room for an image the bootloader could not load (BG_MAX_CODE_SIZE), rounded up
     * to the sector the SDK erases for it */
    cap = (BG_IMG_HDR_LEN + BG_MAX_CODE_SIZE + BG_SECTOR_SIZE - 1u) & ~(BG_SECTOR_SIZE - 1u);
    if (limit - off > cap)
        limit = off + cap;
    limit &= ~(BG_SECTOR_SIZE - 1u);
    if (limit < off + BG_SECTOR_SIZE)
        return false;
    *lo = off;
    *hi = limit;
    return true;
}

uint32_t ffw_erase_size(uint8_t opcode)
{
    switch (opcode) {
    case 0x20u: return 0x1000u;
    case 0x52u: return 0x8000u;
    case 0xD8u: return 0x10000u;
    default:    return 0u;
    }
}

static bool in_window(const ffw_state_t *s, uint32_t addr, uint32_t len)
{
    /* no wrap-around: addr + len must not overflow */
    if (len > 0xFFFFFFFFu - addr)
        return false;
    return addr >= s->win_lo && addr + len <= s->win_hi && s->win_lo < s->win_hi;
}

ffw_verdict_t ffw_check(const ffw_state_t *s, ffw_op_t op, uint32_t addr, uint32_t len,
                        uint8_t cur, uint8_t newval)
{
    switch (op) {
    case FFW_OP_ERASE:
        if (len == 0u)
            return FFW_DENY;           /* unknown erase size: never guess */
        return (s->suota && in_window(s, addr, len)) ? FFW_ALLOW : FFW_DENY;
    case FFW_OP_PROGRAM:
        if (len == 0u)
            return FFW_NOOP;
        if (s->suota)
            return in_window(s, addr, len) ? FFW_ALLOW : FFW_DENY;
        if (len == 1u && s->layout_ok &&
            bg_write_allowed(&s->layout, s->own, addr, cur, newval))
            return FFW_ALLOW;
        return FFW_DENY;
    default:
        return FFW_DENY;               /* chip erase, register writes, bare WREN */
    }
}
