/* CBMC proof harnesses for fw/app/boot_guard_logic.c (all inputs, bounded loops).
 *
 *   make -C fw/qa cbmc      (QA image)
 *
 * Each proof_* function is an entry point (--function). Properties:
 *   P1  every permitted write is a bit-clear (new = cur & ~m, new != cur) inside our own
 *       64-byte header, at validflag (0xAA -> 0x00 only) or in bytes 33..62;
 *   P2  no permitted write lies in the other bank's header, the product header, a
 *       protected range (0x36000 to the end of flash: all Xiaomi data) or the
 *       bootloader region: below min(offset1, offset2) and below 0x2000 (the Xiaomi
 *       bootloader is 0x18B0 bytes), nor at or above 0x40000 (all it reads);
 *   P3  rollback only if the other bank is bootable: 'pQ', 0xAA, 0 < size <= capacity,
 *       encryption == 0;
 *   P4  exhausted (FULL) or BAD counters never roll back or count;
 *   P6  the SUOTA target is never the bank that holds the way back: our own bank only
 *       when the other bank is the verified fallback, the other bank only when it is
 *       free (the bootloader can never boot it) and our own bank passed its CRC check;
 *       a FREE bank is never one the bootloader would boot with a matching CRC;
 *   P7  a cached CRC result (background check) is used only for the exact header it was
 *       computed for: MATCH only if a MATCH was stored and header bytes 0..32 are
 *       identical; a CRC-checkable image without such a result gets -1 (re-check), so
 *       it can never be classified FALLBACK; UNCHECKED only for images the bootloader
 *       could not load;
 *   P5  no out-of-bounds access, overflow or UB (CBMC --bounds-check --pointer-check
 *       --signed/unsigned-overflow-check ... on the whole call tree). */
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include "boot_guard_logic.h"

uint8_t nondet_u8(void);
uint32_t nondet_u32(void);
bool nondet_bool(void);

#define PH_ADDR 0x38000u

static bool in_prot(uint32_t a)
{
    return a >= 0x36000u;    /* MIBLE, product header, hw record, config, bonds, the
                              * 0x4B000 production record, history ring: all of it */
}

/* P1 + P2 for one permitted write */
static void assert_write_ok(const bg_layout_t *l, uint8_t own, uint32_t addr, uint8_t cur,
                            uint8_t nv)
{
    uint32_t base, other, rel;
    __CPROVER_assert(own <= 1u, "P1 own bank index");
    base = l->off[own];
    other = l->off[own ^ 1u];
    __CPROVER_assert(addr >= base && addr - base < 64u, "P1 inside own header");
    rel = addr - base;
    __CPROVER_assert(rel == 2u || (rel >= 33u && rel <= 62u), "P1 validflag or reserved 33..62");
    __CPROVER_assert(rel != 2u || (cur == 0xAAu && nv == 0x00u), "P1 validflag only 0xAA->0x00");
    __CPROVER_assert((uint8_t)(nv & (uint8_t)~cur) == 0u && nv != cur, "P1 bit-clear only");
    __CPROVER_assert(!(addr >= other && addr - other < 64u), "P2 not in other bank header");
    __CPROVER_assert(!(addr >= PH_ADDR && addr < PH_ADDR + 12u), "P2 not in product header");
    __CPROVER_assert(!in_prot(addr), "P2 not in a protected range");
    __CPROVER_assert(addr >= 0x2000u, "P2 not in the bootloader (0..0x18AF, sector 0x2000)");
    __CPROVER_assert(addr >= l->off[0] || addr >= l->off[1], "P2 not below both banks");
    __CPROVER_assert(addr < 0x40000u, "P2 below the bootloader's read limit");
}

/* P1/P2 for bg_write_allowed() over ALL layouts, banks, addresses and values. */
void proof_write_allowed(void)
{
    bg_layout_t l;
    uint8_t own = nondet_u8(), cur = nondet_u8(), nv = nondet_u8();
    uint32_t addr = nondet_u32();
    l.off[0] = nondet_u32();
    l.off[1] = nondet_u32();
    if (bg_write_allowed(&l, own, addr, cur, nv))
        assert_write_ok(&l, own, addr, cur, nv);
}

/* Bit programming arithmetic: offset inside the array, value = cur with one bit cleared. */
void proof_bit_program(void)
{
    uint8_t arr = nondet_u8(), idx = nondet_u8(), cur = nondet_u8(), off, nv;
    if (bg_bit_program(arr, idx, cur, &off, &nv)) {
        __CPROVER_assert(arr == BG_ATTEMPTS_OFF || arr == BG_SURVIVED_OFF, "array offset");
        __CPROVER_assert(idx < BG_NBITS, "index < 120");
        __CPROVER_assert(off >= arr && off < arr + BG_ARRAY_BYTES, "byte inside the array");
        __CPROVER_assert(off >= 33u && off <= 62u, "byte inside reserved 33..62");
        __CPROVER_assert(nv == (uint8_t)(cur & (uint8_t)~(1u << (idx & 7u))), "one bit cleared");
    }
}

/* Counter evaluation over all 31 reserved bytes. */
void proof_counter(void)
{
    uint8_t res[31];
    bg_count_t c;
    unsigned i;
    for (i = 0; i < 31u; i++)
        res[i] = nondet_u8();
    bg_count_eval(res, &c);
    __CPROVER_assert(c.used <= BG_NBITS, "used <= 120");
    __CPROVER_assert(c.fail_streak <= c.used, "streak <= used");
    __CPROVER_assert(c.state != BG_CNT_FULL || c.used == BG_NBITS, "FULL => used == 120");
    __CPROVER_assert(c.state != BG_CNT_OK || c.used < BG_NBITS, "OK => used < 120");
    __CPROVER_assert(c.state == BG_CNT_OK || !c.rollback, "P4 BAD/FULL => no rollback flag");
    __CPROVER_assert(!c.rollback || c.fail_streak >= BG_FAILED_BOOTS, "rollback => 3 failures");
}

/* P3/P4 for the boot decision with any counter result. */
void proof_plan(void)
{
    bg_count_t c;
    bg_plan_t p;
    bool other_ok = nondet_bool(), por = nondet_bool();
    c.state = (bg_cnt_state_t)(nondet_u8() % 3u);
    c.used = nondet_u8();
    c.fail_streak = nondet_u8();
    c.rollback = nondet_bool();
    c.ever_survived = nondet_bool();
    bg_boot_plan(other_ok, &c, por, &p);
    __CPROVER_assert(!p.rollback || other_ok, "P3 rollback => other bank bootable");
    __CPROVER_assert(!p.rollback || c.rollback, "rollback only when the counter says so");
    __CPROVER_assert(c.state == BG_CNT_OK || (!p.rollback && !p.count), "P4 BAD/FULL => inert");
    __CPROVER_assert(other_ok || (!p.rollback && !p.count), "invalid other bank => inert");
}

/* Layout parsing: offsets, capacities, image classification over all header bytes. */
void proof_layout(void)
{
    uint8_t ph[12], hdr[64];
    bg_layout_t l;
    uint8_t b = nondet_u8() & 1u;
    unsigned i;
    uint32_t cap;
    for (i = 0; i < 12u; i++)
        ph[i] = nondet_u8();
    for (i = 0; i < 64u; i++)
        hdr[i] = nondet_u8();
    memset(&l, 0, sizeof(l));
    if (!bg_parse_product_header(ph, &l.off[0], &l.off[1]))
        return;
    __CPROVER_assert(l.off[0] + 64u <= l.off[1] || l.off[1] + 64u <= l.off[0],
                     "distinct, non-overlapping bank headers");
    __CPROVER_assert(l.off[b] >= 0x2000u && l.off[b] + 64u <= 0x40000u,
                     "bank header after the bootloader, readable by it");
    __CPROVER_assert(bg_boot_region_end(&l) >= 0x2000u, "bootloader region >= 0x2000");
    __CPROVER_assert(!in_prot(l.off[b]) && !in_prot(l.off[b] + 63u), "header not protected");
    cap = bg_bank_capacity(&l, b);
    if (cap) {
        uint32_t end = l.off[b] + 64u + cap;
        __CPROVER_assert(end <= 0x40000u, "capacity inside what the bootloader reads");
        __CPROVER_assert(l.off[b ^ 1u] < l.off[b] || end <= l.off[b ^ 1u], "capacity before other bank");
        __CPROVER_assert(end <= 0x36000u, "capacity before the Xiaomi data (0x36000)");
    }
    bg_parse_image_header(hdr, cap, &l.img[b]);
    __CPROVER_assert(!l.img[b].bootable ||
                     (hdr[0] == 0x70u && hdr[1] == 0x51u && hdr[2] == 0xAAu && hdr[32] == 0u &&
                      l.img[b].code_size != 0u && l.img[b].code_size <= cap &&
                      l.img[b].code_size <= 0x16000u),
                     "P3 bootable = pQ, 0xAA, 0 < size <= capacity and 0x16000, not encrypted");
}

/* One complete boot: layout, own bank, counters, plan, and the writes it performs. */
void proof_boot_sequence(void)
{
    uint8_t ph[12], hdr[2][64];
    bg_layout_t l;
    bg_count_t c;
    bg_plan_t p;
    int first;
    uint8_t own, other, off, nv, b;
    unsigned i;

    for (i = 0; i < 12u; i++)
        ph[i] = nondet_u8();
    for (i = 0; i < 64u; i++) {
        hdr[0][i] = nondet_u8();
        hdr[1][i] = nondet_u8();
    }
    memset(&l, 0, sizeof(l));
    if (!bg_parse_product_header(ph, &l.off[0], &l.off[1]))
        return;
    for (b = 0; b < 2u; b++)
        bg_parse_image_header(hdr[b], bg_bank_capacity(&l, b), &l.img[b]);
    first = bg_bootloader_choice(&l);
    if (first < 0)
        return;
    own = (uint8_t)(nondet_bool() ? (first ^ 1) : first);   /* which bank matches RAM */
    if (!l.img[own].valid || !l.img[own].size_ok)
        return;
    other = own ^ 1u;
    bg_count_eval(&hdr[own][BG_HDR_RESERVED], &c);
    bg_boot_plan(l.img[other].bootable, &c, nondet_bool(), &p);

    if (p.rollback) {
        const bg_image_t *o = &l.img[other];
        __CPROVER_assert(hdr[other][0] == 0x70u && hdr[other][1] == 0x51u &&
                         hdr[other][2] == 0xAAu && hdr[other][32] == 0u && o->code_size != 0u &&
                         o->code_size <= bg_bank_capacity(&l, other),
                         "P3 rollback target bootable");
        __CPROVER_assert(c.state == BG_CNT_OK && c.fail_streak >= BG_FAILED_BOOTS,
                         "P4 rollback only from OK counters with 3 failures");
        if (bg_write_allowed(&l, own, l.off[own] + 2u, hdr[own][2], 0x00u))
            assert_write_ok(&l, own, l.off[own] + 2u, hdr[own][2], 0x00u);
    }
    __CPROVER_assert(c.state == BG_CNT_OK || (!p.rollback && !p.count), "P4 BAD/FULL inert");
    if (p.count) {
        /* attempt bit, then survived bit, as boot_guard.c programs them */
        if (bg_bit_program(BG_ATTEMPTS_OFF, c.used, hdr[own][BG_ATTEMPTS_OFF + (c.used >> 3)],
                           &off, &nv) &&
            bg_write_allowed(&l, own, l.off[own] + off, hdr[own][off], nv))
            assert_write_ok(&l, own, l.off[own] + off, hdr[own][off], nv);
        if (bg_bit_program(BG_SURVIVED_OFF, c.used, hdr[own][BG_SURVIVED_OFF + (c.used >> 3)],
                           &off, &nv) &&
            bg_write_allowed(&l, own, l.off[own] + off, hdr[own][off], nv))
            assert_write_ok(&l, own, l.off[own] + off, hdr[own][off], nv);
    }
    /* an arbitrary probe on this real layout */
    {
        uint32_t addr = nondet_u32();
        uint8_t cur = nondet_u8(), v = nondet_u8();
        if (bg_write_allowed(&l, own, addr, cur, v))
            assert_write_ok(&l, own, addr, cur, v);
    }
}

/* BOOT_STATUS encoder: writes exactly 34 bytes for any field values. */
void proof_status_encode(void)
{
    bg_status_t s;
    uint8_t out[BG_STATUS_LEN];
    unsigned i;
    s.own_plus1 = nondet_u8();
    s.own_imageid = nondet_u8();
    s.other_valid = nondet_bool();
    s.other_imageid = nondet_u8();
    for (i = 0; i < 16u; i++)
        s.other_version[i] = nondet_u8();
    s.gesture = nondet_bool();
    s.ever_survived = nondet_bool();
    s.off1 = nondet_u32();
    s.off2 = nondet_u32();
    s.flags = nondet_u8();
    s.reason = nondet_u8();
    s.used = nondet_u8();
    s.streak = nondet_u8();
    bg_status_encode(&s, out);
    __CPROVER_assert(out[0] == BG_STATUS_FMT, "format byte");
    __CPROVER_assert(((out[30] & 1u) != 0) == (s.reason == BG_REASON_ACTIVE), "active flag");
}

/* P6: SUOTA target selection over every header, offset, CRC result and own bank. */
void proof_suota_target(void)
{
    uint8_t hdr[64];
    bg_image_t img;
    uint32_t off = nondet_u32(), cap = nondet_u32();
    bg_crc_t crc = (bg_crc_t)(nondet_u8() % 3u), own_crc = (bg_crc_t)(nondet_u8() % 3u);
    uint8_t own = nondet_u8();
    bg_other_t cls;
    int t;
    unsigned i;

    for (i = 0; i < 64u; i++)
        hdr[i] = nondet_u8();
    bg_parse_image_header(hdr, cap, &img);
    cls = bg_other_class(&img, off, crc);
    __CPROVER_assert(cls != BG_OTHER_FALLBACK || (img.bootable && crc == BG_CRC_MATCH),
                     "P6 FALLBACK = bootable with a matching CRC");
    /* FREE: the bootloader could never boot it */
    __CPROVER_assert(cls != BG_OTHER_FREE ||
                     !(hdr[0] == 0x70u && hdr[1] == 0x51u && hdr[2] == 0xAAu) ||
                     (hdr[32] == 0u &&
                      (img.code_size == 0u || img.code_size > 0x16000u ||
                       (uint64_t)off + 64u + img.code_size > 0x40000u ||
                       crc == BG_CRC_MISMATCH)),
                     "P6 FREE = header skipped, or plain code it cannot load / with a bad CRC");
    __CPROVER_assert(cls != BG_OTHER_FREE || hdr[32] == 0u || hdr[2] != 0xAAu ||
                     hdr[0] != 0x70u || hdr[1] != 0x51u, "P6 an AES image is never FREE");
    t = bg_suota_target(own, cls, own_crc);
    if (t >= 0) {
        __CPROVER_assert(own <= 1u, "P6 own index");
        __CPROVER_assert((t == (int)own && cls == BG_OTHER_FALLBACK) ||
                         (t == (int)(own ^ 1u) && cls == BG_OTHER_FREE &&
                          own_crc == BG_CRC_MATCH),
                         "P6 target keeps a way back");
    }
}

/* P7: CRC result cache over every cache content, header, capacity and offset. */
void proof_crc_cache(void)
{
    bg_crc_cache_t c, c2;
    uint8_t hdr[64];
    bg_image_t img;
    uint32_t off = nondet_u32(), cap = nondet_u32();
    bool same = true, checkable;
    bg_other_t cls;
    int r;
    unsigned i;

    c.valid = nondet_u8();
    c.crc = nondet_u8();
    for (i = 0; i < BG_CACHE_HDR_LEN; i++)
        c.hdr[i] = nondet_u8();
    for (i = 0; i < 64u; i++)
        hdr[i] = nondet_u8();
    for (i = 0; i < BG_CACHE_HDR_LEN; i++)
        if (c.hdr[i] != hdr[i])
            same = false;
    bg_parse_image_header(hdr, cap, &img);
    checkable = bg_crc_checkable(&img, off);
    r = bg_cache_lookup(&c, hdr, cap, off);
    __CPROVER_assert(r == -1 || r == BG_CRC_UNCHECKED || r == BG_CRC_MATCH ||
                     r == BG_CRC_MISMATCH, "P7 result range");
    __CPROVER_assert(r != BG_CRC_MATCH || (c.valid && c.crc == BG_CRC_MATCH && same &&
                     checkable), "P7 MATCH only from a stored MATCH for this header");
    __CPROVER_assert(r != BG_CRC_MISMATCH || (c.valid && c.crc == BG_CRC_MISMATCH && same),
                     "P7 MISMATCH only from a stored MISMATCH for this header");
    __CPROVER_assert((r == BG_CRC_UNCHECKED) == !checkable,
                     "P7 UNCHECKED exactly for images the loader could not load");
    __CPROVER_assert(!checkable || (c.valid && same &&
                     (c.crc == BG_CRC_MATCH || c.crc == BG_CRC_MISMATCH)) || r == -1,
                     "P7 no stored result for this header: re-check");
    if (r >= 0) {
        cls = bg_other_class(&img, off, (bg_crc_t)r);
        __CPROVER_assert(cls != BG_OTHER_FALLBACK || r == BG_CRC_MATCH,
                         "P7 FALLBACK only with a stored MATCH");
    }
    /* store, then look up the same header: the stored result comes back */
    c2.valid = 0;
    bg_cache_store(&c2, hdr, BG_CRC_MATCH);
    r = bg_cache_lookup(&c2, hdr, cap, off);
    __CPROVER_assert(r == (checkable ? BG_CRC_MATCH : BG_CRC_UNCHECKED), "P7 store/lookup");
}
