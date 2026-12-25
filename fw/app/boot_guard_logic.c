/* Boot guard, pure logic. See boot_guard_logic.h. */
#include "boot_guard_logic.h"

uint32_t bg_get_u32le(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

const bg_region_t bg_protected[BG_PROTECT_N] = {
    { 0x00000u, BG_BANK_MIN },  /* secondary bootloader (0x18B0 B), rounded up to a sector */
    { BG_XIAOMI_DATA_START, BG_FLASH_SIZE },  /* all Xiaomi data, see the header */
};

bool bg_in_protected(uint32_t addr, uint32_t len)
{
    unsigned i;
    for (i = 0; i < BG_PROTECT_N; i++)
        if (addr < bg_protected[i].end && addr + len > bg_protected[i].start)
            return true;
    return false;
}

static bool bank_off_ok(uint32_t off)
{
    /* the whole 64-byte header readable by the bootloader, not in a protected region
     * (this includes [0, BG_BANK_MIN)) */
    return off >= BG_BANK_MIN && off <= BG_BOOT_READ_LIMIT - BG_IMG_HDR_LEN &&
           !bg_in_protected(off, BG_IMG_HDR_LEN);
}

bool bg_layout_offsets_ok(uint32_t off1, uint32_t off2)
{
    uint32_t gap = off1 > off2 ? off1 - off2 : off2 - off1;
    return bank_off_ok(off1) && bank_off_ok(off2) && gap >= BG_IMG_HDR_LEN;
}

bool bg_parse_product_header(const uint8_t ph[BG_PRODUCT_HDR_LEN], uint32_t *off1,
                             uint32_t *off2)
{
    uint32_t a, b;
    if (ph[0] != 0x70u || ph[1] != 0x52u)     /* 'p' 'R' */
        return false;
    a = bg_get_u32le(&ph[4]);
    b = bg_get_u32le(&ph[8]);
    if (!bg_layout_offsets_ok(a, b))
        return false;
    *off1 = a;
    *off2 = b;
    return true;
}

uint32_t bg_boot_region_end(const bg_layout_t *l)
{
    return l->off[0] < l->off[1] ? l->off[0] : l->off[1];
}

uint32_t bg_bank_capacity(const bg_layout_t *l, uint8_t b)
{
    uint32_t off = l->off[b & 1u], other = l->off[(b & 1u) ^ 1u];
    uint32_t limit = BG_BOOT_READ_LIMIT;
    if (bg_in_protected(off, BG_IMG_HDR_LEN))
        return 0;                       /* not a bank (bg_layout_offsets_ok refuses it) */
    if (other > off && other < limit)
        limit = other;
    {
        unsigned i;
        for (i = 0; i < BG_PROTECT_N; i++)
            if (bg_protected[i].start > off && bg_protected[i].start < limit)
                limit = bg_protected[i].start;
    }
    if (off > limit || limit - off < BG_IMG_HDR_LEN)
        return 0;
    return limit - off - BG_IMG_HDR_LEN;
}

void bg_parse_image_header(const uint8_t hdr[BG_IMG_HDR_LEN], uint32_t max_code,
                           bg_image_t *img)
{
    img->validflag = hdr[BG_HDR_VALIDFLAG];
    img->imageid = hdr[BG_HDR_IMAGEID];
    img->code_size = bg_get_u32le(&hdr[BG_HDR_CODE_SIZE]);
    img->crc = bg_get_u32le(&hdr[BG_HDR_CRC]);
    img->encryption = hdr[BG_HDR_ENCRYPTION];
    img->valid = hdr[0] == 0x70u && hdr[1] == 0x51u && img->validflag == BG_VALID_IMAGE;
    img->size_ok = img->code_size != 0 && img->code_size <= max_code &&
                   img->code_size <= BG_MAX_CODE_SIZE;
    img->bootable = img->valid && img->size_ok && img->encryption == 0u;
}

int bg_bootloader_choice(const bg_layout_t *l)
{
    bool v1 = l->img[0].valid, v2 = l->img[1].valid;
    uint8_t id1 = l->img[0].imageid, id2 = l->img[1].imageid;
    if (v1 && v2) {
        /* SDK secondary_bootloader findlatest() */
        if (id1 == 0xFFu && id2 == 0u)
            return 1;
        if (id2 == 0xFFu && id1 == 0u)
            return 0;
        return id1 >= id2 ? 0 : 1;
    }
    if (v1)
        return 0;
    if (v2)
        return 1;
    return -1;
}

bg_other_t bg_other_class(const bg_image_t *img, uint32_t off, bg_crc_t crc)
{
    if (!img->valid)
        return BG_OTHER_FREE;               /* the bootloader skips this header */
    if (img->bootable && crc == BG_CRC_MATCH)
        return BG_OTHER_FALLBACK;
    if (img->encryption != 0u)
        return BG_OTHER_UNKNOWN;            /* AES: the bootloader may well boot it */
    if (img->code_size == 0u || img->code_size > BG_MAX_CODE_SIZE ||
        off > BG_BOOT_READ_LIMIT - BG_IMG_HDR_LEN ||
        img->code_size > BG_BOOT_READ_LIMIT - BG_IMG_HDR_LEN - off)
        return BG_OTHER_FREE;               /* nothing to run, or the loader cannot load it */
    if (crc == BG_CRC_MISMATCH)
        return BG_OTHER_FREE;               /* the bootloader rejects it on the CRC */
    return BG_OTHER_UNKNOWN;
}

int bg_suota_target(uint8_t own, bg_other_t other, bg_crc_t own_crc)
{
    if (own > 1u)
        return -1;
    if (other == BG_OTHER_FALLBACK)
        return own;
    if (other == BG_OTHER_FREE && own_crc == BG_CRC_MATCH)
        return (int)(own ^ 1u);
    return -1;
}

static bool bit_is_set(const uint8_t *arr, uint8_t i)
{
    return (arr[i >> 3] & (uint8_t)(1u << (i & 7u))) != 0;
}

void bg_count_eval(const uint8_t reserved[31], bg_count_t *c)
{
    const uint8_t *att = &reserved[BG_ATTEMPTS_OFF - BG_HDR_RESERVED];
    const uint8_t *srv = &reserved[BG_SURVIVED_OFF - BG_HDR_RESERVED];
    uint8_t used = 0, i;

    c->state = BG_CNT_BAD;
    c->used = 0;
    c->rollback = false;
    c->ever_survived = false;
    c->fail_streak = 0;

    while (used < BG_NBITS && !bit_is_set(att, used))
        used++;
    /* attempts: programmed prefix, erased rest; survived: never past `used` */
    for (i = used; i < BG_NBITS; i++) {
        if (!bit_is_set(att, i) || !bit_is_set(srv, i))
            return;
    }
    c->used = used;
    for (i = 0; i < used; i++) {
        if (!bit_is_set(srv, i))
            c->ever_survived = true;
    }
    if (used >= BG_NBITS) {
        c->state = BG_CNT_FULL;
        return;
    }
    c->state = BG_CNT_OK;
    for (i = used; i > 0 && bit_is_set(srv, (uint8_t)(i - 1u)); i--)
        c->fail_streak++;
    c->rollback = c->fail_streak >= BG_FAILED_BOOTS;
}

void bg_boot_plan(bool other_ok, const bg_count_t *c, bool power_on_reset, bg_plan_t *p)
{
    p->rollback = false;
    p->count = false;
    p->arm_now = false;
    if (!other_ok) {
        p->reason = BG_REASON_OTHER_INVALID;
        return;
    }
    if (c->state == BG_CNT_FULL) {
        p->reason = BG_REASON_CNT_FULL;
        return;
    }
    if (c->state != BG_CNT_OK) {
        p->reason = BG_REASON_CNT_BAD;
        return;
    }
    p->reason = BG_REASON_ACTIVE;
    p->rollback = c->rollback;
    /* also after a failed rollback: the next boots retry it */
    p->count = true;
    p->arm_now = !power_on_reset;
}

bool bg_vbat_ok(uint16_t mv)
{
    return mv == 0u || mv >= BG_MIN_PROGRAM_MV;
}

uint8_t bg_suota_bank(uint8_t target_plus1, uint8_t requested)
{
    return (target_plus1 == 1u || target_plus1 == 2u) ? target_plus1 : requested;
}

static void put_u32le(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

void bg_status_encode(const bg_status_t *s, uint8_t out[BG_STATUS_LEN])
{
    bool known = s->own_plus1 != 0u;
    unsigned i;

    out[0] = BG_STATUS_FMT;
    out[1] = s->own_plus1;
    out[2] = known ? s->own_imageid : 0u;
    out[3] = (known && s->other_valid) ? 1u : 0u;
    out[4] = known ? s->other_imageid : 0u;
    for (i = 0; i < 16u; i++)
        out[5u + i] = known ? s->other_version[i] : 0u;
    out[21] = (uint8_t)((s->gesture ? 0x01u : 0u) | (s->ever_survived ? 0x02u : 0u));
    /* format 2 extension */
    put_u32le(&out[22], s->off1);
    put_u32le(&out[26], s->off2);
    out[30] = (uint8_t)((s->flags & (uint8_t)~BG_SF_ACTIVE) |
                        (s->reason == BG_REASON_ACTIVE ? BG_SF_ACTIVE : 0u));
    out[31] = s->reason;
    out[32] = s->used;
    out[33] = s->streak;
}

bool bg_bit_program(uint8_t array_off, uint8_t index, uint8_t cur, uint8_t *hdr_off,
                    uint8_t *newval)
{
    if ((array_off != BG_ATTEMPTS_OFF && array_off != BG_SURVIVED_OFF) || index >= BG_NBITS)
        return false;
    *hdr_off = (uint8_t)(array_off + (index >> 3));
    *newval = (uint8_t)(cur & (uint8_t)~(1u << (index & 7u)));
    return true;
}

bool bg_write_allowed(const bg_layout_t *l, uint8_t own_bank, uint32_t addr, uint8_t cur,
                      uint8_t newval)
{
    uint32_t own, other, rel;
    if (own_bank > 1u)
        return false;
    own = l->off[own_bank];
    other = l->off[own_bank ^ 1u];
    if (!bg_layout_offsets_ok(own, other))
        return false;
    if (addr < own || addr - own >= BG_IMG_HDR_LEN)
        return false;
    if (addr < bg_boot_region_end(l))
        return false;                       /* implied by addr >= own; kept explicit */
    if (bg_in_protected(addr, 1))
        return false;
    if (addr >= other && addr < other + BG_IMG_HDR_LEN)
        return false;
    if ((uint8_t)(newval & (uint8_t)~cur) != 0 || newval == cur)
        return false;    /* must clear at least one bit and set none */
    rel = addr - own;
    if (rel == BG_HDR_VALIDFLAG)
        return cur == BG_VALID_IMAGE && newval == BG_INVALIDATED;
    return rel >= BG_ATTEMPTS_OFF && rel < BG_SURVIVED_OFF + BG_ARRAY_BYTES;
}

/* Reflected CRC-32 table (polynomial 0xEDB88320), one entry per byte value: 1 KB of
 * .rodata, about 8x fewer instructions per byte than the bitwise loop (the background
 * check slices, boot_guard.c, stay short; a rollback's synchronous check stays short). */
static const uint32_t crc_table[256] = {
    0x00000000u, 0x77073096u, 0xEE0E612Cu, 0x990951BAu, 0x076DC419u, 0x706AF48Fu,
    0xE963A535u, 0x9E6495A3u, 0x0EDB8832u, 0x79DCB8A4u, 0xE0D5E91Eu, 0x97D2D988u,
    0x09B64C2Bu, 0x7EB17CBDu, 0xE7B82D07u, 0x90BF1D91u, 0x1DB71064u, 0x6AB020F2u,
    0xF3B97148u, 0x84BE41DEu, 0x1ADAD47Du, 0x6DDDE4EBu, 0xF4D4B551u, 0x83D385C7u,
    0x136C9856u, 0x646BA8C0u, 0xFD62F97Au, 0x8A65C9ECu, 0x14015C4Fu, 0x63066CD9u,
    0xFA0F3D63u, 0x8D080DF5u, 0x3B6E20C8u, 0x4C69105Eu, 0xD56041E4u, 0xA2677172u,
    0x3C03E4D1u, 0x4B04D447u, 0xD20D85FDu, 0xA50AB56Bu, 0x35B5A8FAu, 0x42B2986Cu,
    0xDBBBC9D6u, 0xACBCF940u, 0x32D86CE3u, 0x45DF5C75u, 0xDCD60DCFu, 0xABD13D59u,
    0x26D930ACu, 0x51DE003Au, 0xC8D75180u, 0xBFD06116u, 0x21B4F4B5u, 0x56B3C423u,
    0xCFBA9599u, 0xB8BDA50Fu, 0x2802B89Eu, 0x5F058808u, 0xC60CD9B2u, 0xB10BE924u,
    0x2F6F7C87u, 0x58684C11u, 0xC1611DABu, 0xB6662D3Du, 0x76DC4190u, 0x01DB7106u,
    0x98D220BCu, 0xEFD5102Au, 0x71B18589u, 0x06B6B51Fu, 0x9FBFE4A5u, 0xE8B8D433u,
    0x7807C9A2u, 0x0F00F934u, 0x9609A88Eu, 0xE10E9818u, 0x7F6A0DBBu, 0x086D3D2Du,
    0x91646C97u, 0xE6635C01u, 0x6B6B51F4u, 0x1C6C6162u, 0x856530D8u, 0xF262004Eu,
    0x6C0695EDu, 0x1B01A57Bu, 0x8208F4C1u, 0xF50FC457u, 0x65B0D9C6u, 0x12B7E950u,
    0x8BBEB8EAu, 0xFCB9887Cu, 0x62DD1DDFu, 0x15DA2D49u, 0x8CD37CF3u, 0xFBD44C65u,
    0x4DB26158u, 0x3AB551CEu, 0xA3BC0074u, 0xD4BB30E2u, 0x4ADFA541u, 0x3DD895D7u,
    0xA4D1C46Du, 0xD3D6F4FBu, 0x4369E96Au, 0x346ED9FCu, 0xAD678846u, 0xDA60B8D0u,
    0x44042D73u, 0x33031DE5u, 0xAA0A4C5Fu, 0xDD0D7CC9u, 0x5005713Cu, 0x270241AAu,
    0xBE0B1010u, 0xC90C2086u, 0x5768B525u, 0x206F85B3u, 0xB966D409u, 0xCE61E49Fu,
    0x5EDEF90Eu, 0x29D9C998u, 0xB0D09822u, 0xC7D7A8B4u, 0x59B33D17u, 0x2EB40D81u,
    0xB7BD5C3Bu, 0xC0BA6CADu, 0xEDB88320u, 0x9ABFB3B6u, 0x03B6E20Cu, 0x74B1D29Au,
    0xEAD54739u, 0x9DD277AFu, 0x04DB2615u, 0x73DC1683u, 0xE3630B12u, 0x94643B84u,
    0x0D6D6A3Eu, 0x7A6A5AA8u, 0xE40ECF0Bu, 0x9309FF9Du, 0x0A00AE27u, 0x7D079EB1u,
    0xF00F9344u, 0x8708A3D2u, 0x1E01F268u, 0x6906C2FEu, 0xF762575Du, 0x806567CBu,
    0x196C3671u, 0x6E6B06E7u, 0xFED41B76u, 0x89D32BE0u, 0x10DA7A5Au, 0x67DD4ACCu,
    0xF9B9DF6Fu, 0x8EBEEFF9u, 0x17B7BE43u, 0x60B08ED5u, 0xD6D6A3E8u, 0xA1D1937Eu,
    0x38D8C2C4u, 0x4FDFF252u, 0xD1BB67F1u, 0xA6BC5767u, 0x3FB506DDu, 0x48B2364Bu,
    0xD80D2BDAu, 0xAF0A1B4Cu, 0x36034AF6u, 0x41047A60u, 0xDF60EFC3u, 0xA867DF55u,
    0x316E8EEFu, 0x4669BE79u, 0xCB61B38Cu, 0xBC66831Au, 0x256FD2A0u, 0x5268E236u,
    0xCC0C7795u, 0xBB0B4703u, 0x220216B9u, 0x5505262Fu, 0xC5BA3BBEu, 0xB2BD0B28u,
    0x2BB45A92u, 0x5CB36A04u, 0xC2D7FFA7u, 0xB5D0CF31u, 0x2CD99E8Bu, 0x5BDEAE1Du,
    0x9B64C2B0u, 0xEC63F226u, 0x756AA39Cu, 0x026D930Au, 0x9C0906A9u, 0xEB0E363Fu,
    0x72076785u, 0x05005713u, 0x95BF4A82u, 0xE2B87A14u, 0x7BB12BAEu, 0x0CB61B38u,
    0x92D28E9Bu, 0xE5D5BE0Du, 0x7CDCEFB7u, 0x0BDBDF21u, 0x86D3D2D4u, 0xF1D4E242u,
    0x68DDB3F8u, 0x1FDA836Eu, 0x81BE16CDu, 0xF6B9265Bu, 0x6FB077E1u, 0x18B74777u,
    0x88085AE6u, 0xFF0F6A70u, 0x66063BCAu, 0x11010B5Cu, 0x8F659EFFu, 0xF862AE69u,
    0x616BFFD3u, 0x166CCF45u, 0xA00AE278u, 0xD70DD2EEu, 0x4E048354u, 0x3903B3C2u,
    0xA7672661u, 0xD06016F7u, 0x4969474Du, 0x3E6E77DBu, 0xAED16A4Au, 0xD9D65ADCu,
    0x40DF0B66u, 0x37D83BF0u, 0xA9BCAE53u, 0xDEBB9EC5u, 0x47B2CF7Fu, 0x30B5FFE9u,
    0xBDBDF21Cu, 0xCABAC28Au, 0x53B39330u, 0x24B4A3A6u, 0xBAD03605u, 0xCDD70693u,
    0x54DE5729u, 0x23D967BFu, 0xB3667A2Eu, 0xC4614AB8u, 0x5D681B02u, 0x2A6F2B94u,
    0xB40BBE37u, 0xC30C8EA1u, 0x5A05DF1Bu, 0x2D02EF8Du
};

uint32_t bg_crc32_update(uint32_t crc, const uint8_t *buf, size_t len)
{
    crc = ~crc;
    while (len--)
        crc = (crc >> 8) ^ crc_table[(crc ^ *buf++) & 0xFFu];
    return ~crc;
}

bool bg_crc_checkable(const bg_image_t *img, uint32_t off)
{
    /* what the bootloader would load: valid, plain, 0 < size <= BG_MAX_CODE_SIZE, the
     * code ending at or below BG_BOOT_READ_LIMIT */
    return img->valid && img->encryption == 0u && img->code_size != 0u &&
           img->code_size <= BG_MAX_CODE_SIZE && off <= BG_BOOT_READ_LIMIT - BG_IMG_HDR_LEN &&
           img->code_size <= BG_BOOT_READ_LIMIT - BG_IMG_HDR_LEN - off;
}

void bg_cache_store(bg_crc_cache_t *c, const uint8_t hdr[BG_IMG_HDR_LEN], bg_crc_t crc)
{
    unsigned i;
    for (i = 0; i < BG_CACHE_HDR_LEN; i++)
        c->hdr[i] = hdr[i];
    c->crc = (uint8_t)crc;
    c->valid = 1u;
}

int bg_cache_lookup(const bg_crc_cache_t *c, const uint8_t hdr[BG_IMG_HDR_LEN],
                    uint32_t max_code, uint32_t off)
{
    bg_image_t img;
    unsigned i;

    bg_parse_image_header(hdr, max_code, &img);
    if (!bg_crc_checkable(&img, off))
        return BG_CRC_UNCHECKED;     /* nothing to check: what check_bank() would give */
    if (!c->valid || (c->crc != (uint8_t)BG_CRC_MATCH && c->crc != (uint8_t)BG_CRC_MISMATCH))
        return -1;                   /* no result for this bank in this boot */
    for (i = 0; i < BG_CACHE_HDR_LEN; i++)
        if (c->hdr[i] != hdr[i])
            return -1;               /* not the header that was checked: check again */
    return c->crc;
}
