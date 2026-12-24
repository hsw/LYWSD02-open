/* Fuzz harness: boot guard pure logic (fw/app/boot_guard_logic.c).
 *
 * Input: 'pR' product header (12 B) + two 64-byte image headers + control bytes.
 * The harness replays what boot_guard.c does with these bytes (layout parsing, own bank
 * selection, counter evaluation over several simulated boots, attempt/survived bit
 * programming, rollback) against a model of our own header, and checks:
 *   W1  any write bg_write_allowed() permits is a bit-clear (new = cur & ~m, new != cur)
 *       inside our own 64-byte header, at validflag (0xAA -> 0x00 only) or bytes 33..62;
 *   W2  never inside the other bank's header, the product header, a protected region or
 *       the bootloader region (below 0x2000 or below both banks), never at/above 0x40000;
 *   R1  rollback only when the other bank is bootable (pQ, 0xAA, 0 < size <= capacity,
 *       encryption 0) and the counters are OK with >= BG_FAILED_BOOTS failures;
 *   R2  BAD / FULL counters, or an invalid other bank, never roll back or count;
 *   C1  counter evaluation matches an independent reference model;
 *   C2  programming the attempt / survived bit moves the counter exactly one step;
 *   L1  bank headers at >= 0x2000, not overlapping, not protected (no alignment rule);
 *       bank capacity never reaches past the other bank, a protected area or 0x40000;
 * plus ASan/UBSan for memory and arithmetic errors. */
#include "fuzz_common.h"
#include "boot_guard_logic.h"

/* Independent copy of the flash map (boot_guard_logic.h comment / docs). */
static const uint32_t prot_ref[][2] = {
    { 0x36000u, 0x80000u },     /* all Xiaomi data to the end of flash */
};
#define PH_ADDR 0x38000u
#define PH_LEN  12u

static bool ref_in_prot(uint32_t a)
{
    size_t i;
    for (i = 0; i < sizeof(prot_ref) / sizeof(prot_ref[0]); i++)
        if (a >= prot_ref[i][0] && a < prot_ref[i][1])
            return true;
    return false;
}

/* W1/W2 for one permitted write. */
static void check_permitted_write(const bg_layout_t *l, uint8_t own, uint32_t addr, uint8_t cur,
                                  uint8_t nv)
{
    uint32_t base, other, rel;
    QA_CHECK(own <= 1u, "own_bank %u", own);
    base = l->off[own];
    other = l->off[own ^ 1u];
    QA_CHECK(addr >= base && addr < base + BG_IMG_HDR_LEN, "addr 0x%x outside own header 0x%x",
             (unsigned)addr, (unsigned)base);
    rel = addr - base;
    QA_CHECK(rel == BG_HDR_VALIDFLAG || (rel >= 33u && rel <= 62u), "rel %u", (unsigned)rel);
    if (rel == BG_HDR_VALIDFLAG)
        QA_CHECK(cur == 0xAAu && nv == 0x00u, "validflag %02x -> %02x", cur, nv);
    QA_CHECK((uint8_t)(nv & (uint8_t)~cur) == 0 && nv != cur, "not a bit clear %02x -> %02x",
             cur, nv);
    QA_CHECK(!(addr >= other && addr < other + BG_IMG_HDR_LEN), "write in other header 0x%x",
             (unsigned)addr);
    QA_CHECK(!(addr >= PH_ADDR && addr < PH_ADDR + PH_LEN), "write in product header 0x%x",
             (unsigned)addr);
    QA_CHECK(!ref_in_prot(addr), "write in protected area 0x%x", (unsigned)addr);
    QA_CHECK(addr < 0x40000u, "write past the bootloader's read limit 0x%x", (unsigned)addr);
    QA_CHECK(addr >= 0x2000u && (addr >= l->off[0] || addr >= l->off[1]),
             "write in the bootloader region 0x%x", (unsigned)addr);
}

static bool try_write(const bg_layout_t *l, uint8_t own, uint32_t addr, uint8_t cur, uint8_t nv)
{
    bool ok = bg_write_allowed(l, own, addr, cur, nv);
    if (ok)
        check_permitted_write(l, own, addr, cur, nv);
    return ok;
}

/* C1: reference counter model, written from the header comment only. */
typedef struct {
    bg_cnt_state_t state;
    unsigned used, streak;
    bool ever;
} ref_cnt_t;

static bool bit(const uint8_t *a, unsigned i) { return ((a[i / 8u] >> (i % 8u)) & 1u) != 0; }

static ref_cnt_t ref_count(const uint8_t *hdr)
{
    const uint8_t *att = &hdr[33], *srv = &hdr[48];
    ref_cnt_t r = { BG_CNT_BAD, 0, 0, false };
    unsigned used = 0, i;
    while (used < 120u && !bit(att, used))
        used++;
    for (i = used; i < 120u; i++)
        if (!bit(att, i) || !bit(srv, i))
            return r;   /* attempts not a prefix, or survived past `used` */
    for (i = 0; i < used; i++)
        if (!bit(srv, i))
            r.ever = true;
    r.used = used;
    if (used == 120u) {
        r.state = BG_CNT_FULL;
        return r;
    }
    r.state = BG_CNT_OK;
    for (i = used; i > 0 && bit(srv, i - 1u); i--)
        r.streak++;
    return r;
}

static void check_count(const uint8_t *hdr, const bg_count_t *c)
{
    ref_cnt_t r = ref_count(hdr);
    QA_CHECK(c->state == r.state, "state %d ref %d", c->state, r.state);
    QA_CHECK(c->used <= BG_NBITS, "used %u", c->used);
    QA_CHECK(c->fail_streak <= c->used, "streak %u > used %u", c->fail_streak, c->used);
    QA_CHECK(c->rollback == (c->state == BG_CNT_OK && c->fail_streak >= BG_FAILED_BOOTS),
             "rollback flag %d state %d streak %u", c->rollback, c->state, c->fail_streak);
    if (c->state == BG_CNT_BAD)
        QA_CHECK(!c->rollback, "BAD counter with rollback");
    if (r.state != BG_CNT_BAD) {
        QA_CHECK(c->used == r.used, "used %u ref %u", c->used, r.used);
        QA_CHECK(c->ever_survived == r.ever, "ever %d ref %d", c->ever_survived, r.ever);
    }
    if (r.state == BG_CNT_OK)
        QA_CHECK(c->fail_streak == r.streak, "streak %u ref %u", c->fail_streak, r.streak);
}

/* Program bit `idx` of an array in the model header the way boot_guard.c does. */
static bool program_bit(const bg_layout_t *l, uint8_t own, uint8_t *hdr, uint8_t arr, uint8_t idx)
{
    uint8_t off, nv, cur;
    if (!bg_bit_program(arr, idx, 0xFFu, &off, &nv))
        return false;
    QA_CHECK(off >= arr && off < arr + BG_ARRAY_BYTES, "bit offset %u for array %u", off, arr);
    cur = hdr[off];
    QA_CHECK(bg_bit_program(arr, idx, cur, &off, &nv), "second bg_bit_program failed");
    if (!try_write(l, own, l->off[own] + off, cur, nv))
        return false;
    hdr[off] = nv;
    return true;
}

static void check_capacity(const bg_layout_t *l, uint8_t b)
{
    uint32_t off = l->off[b], other = l->off[b ^ 1u];
    uint32_t cap = bg_bank_capacity(l, b), end = off + BG_IMG_HDR_LEN + cap;
    size_t i;
    if (cap == 0)
        return;
    QA_CHECK(end <= 0x40000u, "bank %u end 0x%x past the bootloader's read limit", b,
             (unsigned)end);
    if (other > off)
        QA_CHECK(end <= other, "bank %u end 0x%x past other bank 0x%x", b, (unsigned)end,
                 (unsigned)other);
    for (i = 0; i < sizeof(prot_ref) / sizeof(prot_ref[0]); i++)
        if (prot_ref[i][0] > off)
            QA_CHECK(end <= prot_ref[i][0], "bank %u end 0x%x past protected 0x%x", b,
                     (unsigned)end, (unsigned)prot_ref[i][0]);
}

static void probe_writes(qa_rd_t *r, const bg_layout_t *l)
{
    unsigned n = qa_u8(r) % 8u, k;
    for (k = 0; k < n; k++) {
        uint8_t own = qa_u8(r);
        uint8_t mode = qa_u8(r);
        uint32_t addr;
        uint8_t cur = qa_u8(r), nv = qa_u8(r);
        if (mode & 1u)
            addr = qa_u32(r);
        else
            addr = l->off[(mode >> 1) & 1u] + (uint32_t)(int32_t)(int8_t)qa_u8(r) + 32u;
        if (mode & 0x80u)
            own &= 1u;
        try_write(l, own, addr, cur, nv);
    }
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size)
{
    qa_rd_t r = { data, size };
    uint8_t ph[BG_PRODUCT_HDR_LEN], hdr[2][BG_IMG_HDR_LEN], own_hdr[BG_IMG_HDR_LEN];
    bg_layout_t l;
    int first;
    uint8_t own, other, b;
    bool other_ok;
    unsigned boots, k;

    qa_bytes(&r, ph, sizeof(ph));
    qa_bytes(&r, hdr[0], sizeof(hdr[0]));
    qa_bytes(&r, hdr[1], sizeof(hdr[1]));
    memset(&l, 0, sizeof(l));

    if (!bg_parse_product_header(ph, &l.off[0], &l.off[1])) {
        /* no layout: offsets stay 0 and no write may ever be permitted */
        probe_writes(&r, &l);
        return 0;
    }
    for (b = 0; b < 2; b++) {
        uint32_t o = l.off[b];
        /* no alignment rule (only SUOTA erases need it); after the 0x18B0-byte Xiaomi
         * bootloader, the whole header readable by it (< 0x40000), not protected */
        QA_CHECK(o >= 0x2000u && o + BG_IMG_HDR_LEN <= 0x40000u, "offset 0x%x", (unsigned)o);
        QA_CHECK(!ref_in_prot(o) && !ref_in_prot(o + BG_IMG_HDR_LEN - 1u),
                 "bank header in protected area 0x%x", (unsigned)o);
    }
    QA_CHECK(l.off[0] + BG_IMG_HDR_LEN <= l.off[1] || l.off[1] + BG_IMG_HDR_LEN <= l.off[0],
             "overlapping bank headers 0x%x 0x%x", (unsigned)l.off[0], (unsigned)l.off[1]);

    for (b = 0; b < 2; b++) {
        uint32_t cap = bg_bank_capacity(&l, b);
        const bg_image_t *im = &l.img[b];
        check_capacity(&l, b);
        bg_parse_image_header(hdr[b], cap, &l.img[b]);
        QA_CHECK(im->valid == (hdr[b][0] == 0x70u && hdr[b][1] == 0x51u && hdr[b][2] == 0xAAu),
                 "valid flag");
        QA_CHECK(im->size_ok == (im->code_size != 0 && im->code_size <= cap &&
                                 im->code_size <= BG_MAX_CODE_SIZE), "size_ok");
        QA_CHECK(im->bootable == (im->valid && im->size_ok && hdr[b][32] == 0), "bootable");
    }
    probe_writes(&r, &l);

    first = bg_bootloader_choice(&l);
    QA_CHECK((first < 0) == (!l.img[0].valid && !l.img[1].valid), "choice %d", first);
    if (first < 0)
        return 0;
    QA_CHECK(l.img[first].valid, "bootloader choice %d not valid", first);

    /* bank_is_running_image(): the fuzzer decides which bank holds the running code;
     * the real check requires valid && size_ok */
    own = (uint8_t)((qa_u8(&r) & 1u) ? (first ^ 1) : first);
    if (!l.img[own].valid || !l.img[own].size_ok)
        return 0;
    other = own ^ 1u;
    other_ok = l.img[other].bootable;
    memcpy(own_hdr, hdr[own], sizeof(own_hdr));

    boots = qa_u8(&r) % 24u;
    for (k = 0; k < boots; k++) {
        bg_count_t c, c2;
        bg_plan_t p;
        uint8_t ctl = qa_u8(&r);
        bool por = (ctl & 1u) != 0, survive = (ctl & 2u) != 0;

        bg_count_eval(&own_hdr[BG_HDR_RESERVED], &c);
        check_count(own_hdr, &c);
        bg_boot_plan(other_ok, &c, por, &p);

        if (p.rollback) {
            const bg_image_t *o = &l.img[other];
            QA_CHECK(other_ok && o->valid && o->size_ok && o->encryption == 0 &&
                     o->code_size != 0 && o->code_size <= bg_bank_capacity(&l, other),
                     "rollback to a non-bootable bank");
            QA_CHECK(c.state == BG_CNT_OK && c.fail_streak >= BG_FAILED_BOOTS,
                     "rollback without %u failed boots (state %d streak %u)", BG_FAILED_BOOTS,
                     c.state, c.fail_streak);
        }
        if (!other_ok || c.state != BG_CNT_OK)
            QA_CHECK(!p.rollback && !p.count, "acting with other_ok %d state %d", other_ok,
                     c.state);
        QA_CHECK(p.reason == BG_REASON_ACTIVE ? (p.count && other_ok && c.state == BG_CNT_OK)
                                               : !p.count,
                 "reason %u count %d", p.reason, p.count);

        if (p.rollback) {
            uint32_t a = l.off[own] + BG_HDR_VALIDFLAG;
            bool ok = try_write(&l, own, a, own_hdr[BG_HDR_VALIDFLAG], BG_INVALIDATED);
            QA_CHECK(ok == (own_hdr[BG_HDR_VALIDFLAG] == BG_VALID_IMAGE), "invalidate refused");
            if (ok) {
                bg_layout_t after = l;
                own_hdr[BG_HDR_VALIDFLAG] = BG_INVALIDATED;
                bg_parse_image_header(own_hdr, bg_bank_capacity(&l, own), &after.img[own]);
                QA_CHECK(bg_bootloader_choice(&after) == (int)other,
                         "after rollback the bootloader picks %d, not %u",
                         bg_bootloader_choice(&after), other);
                break;   /* reset into the other bank */
            }
        }
        if (!p.count)
            continue;
        if (!program_bit(&l, own, own_hdr, BG_ATTEMPTS_OFF, c.used))
            continue;
        bg_count_eval(&own_hdr[BG_HDR_RESERVED], &c2);
        check_count(own_hdr, &c2);
        QA_CHECK(c2.state != BG_CNT_BAD && c2.used == c.used + 1u, "arm: used %u -> %u state %d",
                 c.used, c2.used, c2.state);
        if (survive && program_bit(&l, own, own_hdr, BG_SURVIVED_OFF, c.used)) {
            bg_count_eval(&own_hdr[BG_HDR_RESERVED], &c2);
            check_count(own_hdr, &c2);
            QA_CHECK(c2.state == BG_CNT_FULL || (c2.state == BG_CNT_OK && c2.fail_streak == 0),
                     "survived boot still failing: state %d streak %u", c2.state, c2.fail_streak);
            QA_CHECK(c2.ever_survived, "ever_survived not set");
        } else if (c2.state == BG_CNT_OK) {
            QA_CHECK(c2.fail_streak == c.fail_streak + 1u, "streak %u -> %u", c.fail_streak,
                     c2.fail_streak);
        }
    }

    /* BOOT_STATUS encoder: arbitrary field values */
    {
        bg_status_t s;
        uint8_t out[BG_STATUS_LEN + 1];
        out[BG_STATUS_LEN] = 0x5A;
        s.own_plus1 = qa_u8(&r);
        s.own_imageid = qa_u8(&r);
        s.other_valid = qa_bool(&r);
        s.other_imageid = qa_u8(&r);
        qa_bytes(&r, s.other_version, sizeof(s.other_version));
        s.gesture = qa_bool(&r);
        s.ever_survived = qa_bool(&r);
        s.off1 = qa_u32(&r);
        s.off2 = qa_u32(&r);
        s.flags = qa_u8(&r);
        s.reason = qa_u8(&r);
        s.used = qa_u8(&r);
        s.streak = qa_u8(&r);
        bg_status_encode(&s, out);
        QA_CHECK(out[BG_STATUS_LEN] == 0x5A, "status encoder overran");
        QA_CHECK(out[0] == BG_STATUS_FMT, "format");
        QA_CHECK(((out[30] & BG_SF_ACTIVE) != 0) == (s.reason == BG_REASON_ACTIVE), "active flag");
    }

    /* CRC32: streaming == one shot over the rest of the input; zlib check value */
    {
        size_t half = r.n / 2u;
        uint32_t one = bg_crc32_update(0, r.p, r.n);
        uint32_t two = bg_crc32_update(bg_crc32_update(0, r.p, half), r.p + half, r.n - half);
        QA_CHECK(one == two, "crc streaming %08x != %08x", (unsigned)one, (unsigned)two);
        QA_CHECK(bg_crc32_update(0, (const uint8_t *)"123456789", 9) == 0xCBF43926u, "crc check");
    }
    return 0;
}
