/* CBMC proof harnesses for the flash firewall policy fw/app/flash_fw_logic.c and the
 * SUOTA session guard fw/app/suota_guard_logic.c (all inputs).
 *
 *   make -C fw/qa cbmc      (QA image)
 *
 *   F1  ffw_check() ALLOW/NOOP for any op, address and length, in any state built the
 *       way flash_fw.c builds it (layout from the boot guard, window from
 *       ffw_suota_window()), never touches: the secondary bootloader [0, 0x2000) (it
 *       is 0x18B0 bytes) or anything below the lowest bank (min(offset1, offset2)),
 *       the Xiaomi data 0x36000-0x7FFFF (product header, MIBLE, hw record, config,
 *       bonds, production record 0x4B000, history), the 64-byte header of the bank
 *       that is not written, or anything at or above 0x40000 (the bootloader reads
 *       nothing there); an allowed range never wraps around.
 *   F2  outside a SUOTA session the only allowed write is one byte, a bit-clear inside
 *       our own header (P1 of the boot guard).
 *   F3  in a SUOTA session every allowed erase/program lies in [target bank, window
 *       end), and the window never reaches the other bank's start when that lies above
 *       the target; it is at most 0x17000 bytes (64 + 0x16000 rounded up to a sector).
 *   F4  chip erase, register writes and bare WREN are always denied.
 *   F5  the window computed by ffw_suota_window() starts at the bank, is sector
 *       aligned, lies below 0x40000 and not below the lowest bank or 0x2000. */
#include <stdint.h>
#include <stdbool.h>
#include "flash_fw_logic.h"

uint8_t nondet_u8(void);
uint32_t nondet_u32(void);
bool nondet_bool(void);

static bool overlap(uint32_t a, uint32_t alen, uint32_t b, uint32_t blen)
{
    return a < b + blen && b < a + alen;
}

static void build_state(ffw_state_t *s)
{
    uint32_t lo = 0, hi = 0;

    s->layout.off[0] = nondet_u32();
    s->layout.off[1] = nondet_u32();
    s->own = nondet_u8();
    __CPROVER_assume(s->own <= 1u);
    s->layout_ok = nondet_bool();
    s->target = nondet_u8();
    __CPROVER_assume(s->target <= 1u);   /* our bank or the other one (boot guard choice) */
    /* flash_fw_suota_begin(): suota only with a window from ffw_suota_window() */
    s->suota = s->layout_ok && nondet_bool() &&
               ffw_suota_window(&s->layout, s->target, &lo, &hi);
    s->win_lo = s->suota ? lo : 0u;
    s->win_hi = s->suota ? hi : 0u;
}

void proof_ffw_check(void)
{
    ffw_state_t s;
    ffw_op_t op = (ffw_op_t)nondet_u8();
    uint32_t addr = nondet_u32(), len = nondet_u32();
    uint8_t cur = nondet_u8(), nv = nondet_u8();
    ffw_verdict_t v;
    uint32_t own, other, tgt, keep, low;

    build_state(&s);
    v = ffw_check(&s, op, addr, len, cur, nv);
    if (v == FFW_NOOP)
        __CPROVER_assert(len == 0u && op == FFW_OP_PROGRAM, "NOOP only for a zero-length program");
    if (v != FFW_ALLOW)
        return;
    own = s.layout.off[s.own];
    other = s.layout.off[s.own ^ 1u];
    /* the bank written (target in a session, own outside) and the one kept */
    tgt = s.suota ? s.layout.off[s.target] : own;
    keep = s.suota ? s.layout.off[s.target ^ 1u] : other;
    low = own < other ? own : other;
    __CPROVER_assert(op == FFW_OP_ERASE || op == FFW_OP_PROGRAM, "F4 only erase/program");
    __CPROVER_assert(len > 0u && addr + len > addr, "F1 no empty or wrapping range");
    __CPROVER_assert(addr + len <= 0x40000u, "F1 below the bootloader's read limit");
    __CPROVER_assert(addr >= 0x2000u, "F1 not the secondary bootloader");
    __CPROVER_assert(addr >= low, "F1 not below the lowest bank");
    __CPROVER_assert(addr + len <= 0x36000u,
                     "F1 not the Xiaomi data 0x36000-0x7FFFF (MIBLE, product header, hw record,"
                     " config, bonds, production record 0x4B000, history)");
    __CPROVER_assert(!overlap(addr, len, keep, 64u), "F1 not the kept bank's header");
    if (!s.suota) {
        __CPROVER_assert(op == FFW_OP_PROGRAM && len == 1u, "F2 single-byte program");
        __CPROVER_assert(addr >= own && addr - own < 64u, "F2 inside own header");
        __CPROVER_assert((nv & (uint8_t)~cur) == 0u && nv != cur, "F2 bit-clear");
    } else {
        __CPROVER_assert(addr >= tgt, "F3 not below the target bank");
        __CPROVER_assert(!(keep > tgt) || addr + len <= keep, "F3 not into the kept bank");
        __CPROVER_assert(addr + len - tgt <= 0x17000u, "F3 no room past a loadable image");
    }
}

void proof_ffw_window(void)
{
    bg_layout_t l;
    uint8_t own = nondet_u8();
    uint32_t lo = 0, hi = 0;

    l.off[0] = nondet_u32();
    l.off[1] = nondet_u32();
    if (!ffw_suota_window(&l, own, &lo, &hi))
        return;
    __CPROVER_assert(own <= 1u, "F5 own index");
    __CPROVER_assert(lo == l.off[own], "F5 starts at our bank");
    __CPROVER_assert(lo < hi && hi <= 0x40000u, "F5 below the bootloader's read limit");
    __CPROVER_assert((lo & 0xFFFu) == 0u && (hi & 0xFFFu) == 0u, "F5 sector aligned");
    __CPROVER_assert(lo >= 0x2000u, "F5 not the secondary bootloader");
    __CPROVER_assert(lo >= l.off[0] || lo >= l.off[1], "F5 not below the lowest bank");
    __CPROVER_assert(hi - lo <= 0x17000u, "F5 no room past a loadable image");
}
