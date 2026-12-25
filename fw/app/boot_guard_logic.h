/* Boot guard, pure logic (no SDK, no flash access): parsing of the SDK dual-bank
 * flash layout, own-bank identification, the power-cycle / hang counter kept in the
 * reserved bytes of our image header, and the address safety checks for every flash
 * byte program. Host-tested in fw/app/test/. See boot_guard.h for the behaviour.
 *
 * Flash layout (SDK 6 dual-bank, also used by the stock firmware):
 *   0x38000  product header: 'p' 'R' ver[2] offset1(u32 LE) offset2(u32 LE)
 *   offsetN  64-byte image header + code
 * Image header (app_suotar.h image_header_t / mkimage):
 *   0 'p' 'Q' | 2 validflag (0xAA) | 3 imageid | 4 code_size (u32) | 8 CRC32 (u32)
 *   12 version[16] | 28 timestamp (u32) | 32 encryption | 33..63 reserved[31], 0xFF in a
 *   fresh image. mkimage writes 0x00 into byte 33, which fw/tools/fix_image_header.py
 *   repairs in the file; whatever a peer uploads, fw/sdk-edits/05 makes the receiver store
 *   0xFF there.
 * The bootloader CRC covers only the code, so programming header bytes keeps it valid. */
#ifndef BOOT_GUARD_LOGIC_H
#define BOOT_GUARD_LOGIC_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

/* Address space of the SPI flash (JEDEC a1 28 13, 512 KB). The stock app uses data
 * areas up to 0x5EFFF; the actual size is reported by the DIAG characteristic. */
#define BG_FLASH_SIZE          0x80000u
#define BG_SECTOR_SIZE         0x1000u
#define BG_PRODUCT_HDR_ADDR    0x38000u
#define BG_PRODUCT_HDR_LEN     12u

/* Facts about the Xiaomi secondary bootloader at flash 0 (docs/behaviour.md "Secondary
 * bootloader"):
 *
 *   BG_BANK_MIN: it is 0x18B0 bytes long (8-byte 'pP' header, length 0x18A8), so it ends
 *     inside sector 1; 0x2000 is the first sector boundary after it. The real product
 *     header puts bank 1 at 0x4000. The SDK's own secondary bootloader is 32 KB (banks
 *     from 0x8000); assuming that here made the recovery image reject the real layout and
 *     lock itself out (guard inactive, SUOTA and ROLLBACK refused). The bootloader region
 *     we protect is [0, min(offset1, offset2)) of the product header, never less than
 *     [0, BG_BANK_MIN): no write of ours can go below the lowest bank (bg_boot_region_end).
 *   BG_BOOT_READ_LIMIT: its FlashRead() clamps every read to the flash size it detects
 *     with REMS (0x90): 0x20000 for ID 0xEF10, else 0x40000; so an image must end at or
 *     below 0x40000 (a longer read is truncated: CRC error; a header above it underflows
 *     the length and crashes the loader).
 *   BG_MAX_CODE_SIZE: it copies itself to SysRAM 0x07FD6000 and loads the image code to
 *     0x07FC0000, so code longer than 0x16000 bytes overwrites the running loader: a hang
 *     with the watchdog frozen, no fallback to the other bank. */
#define BG_BANK_MIN            0x2000u
#define BG_BOOT_READ_LIMIT     0x40000u
#define BG_MAX_CODE_SIZE       0x16000u

/* Areas that the boot guard never writes and that no bank header may lie in
 * (docs/hardware.md, "Flash layout"):
 *   0x00000-0x01FFF  secondary bootloader (plus everything below the lowest bank, see
 *                    bg_boot_region_end())
 *   0x36000-0x7FFFF  everything from the first Xiaomi data sector to the end of flash, as
 *                    one region. Known contents: MIBLE record DB 0x36000-0x37FFF, product
 *                    header 'pR' 0x38000, hardware-config record 0x38400, config page
 *                    0x49000, bond list 0x4A000, a 13-byte production/test record 0x4B000
 *                    (not referenced by any stock code; found in the flash dump), history
 *                    ring 0x4C000-0x5EFFF. Protecting the whole range rather than the known
 *                    pieces also covers data we have not identified; no bank of ours
 *                    reaches above 0x36000 anyway (banks must end at or below
 *                    BG_BOOT_READ_LIMIT and below the product header).
 * Independently of this list, bg_write_allowed() only ever accepts bytes inside our own
 * image header. */
#define BG_XIAOMI_DATA_START   0x36000u
typedef struct {
    uint32_t start;
    uint32_t end;          /* exclusive */
} bg_region_t;

#define BG_PROTECT_N           2u
extern const bg_region_t bg_protected[BG_PROTECT_N];

/* True if [addr, addr+len) intersects a protected region. */
bool bg_in_protected(uint32_t addr, uint32_t len);

#define BG_IMG_HDR_LEN         64u
#define BG_HDR_VALIDFLAG       2u
#define BG_HDR_IMAGEID         3u
#define BG_HDR_CODE_SIZE       4u
#define BG_HDR_CRC             8u
#define BG_HDR_VERSION         12u
#define BG_HDR_ENCRYPTION      32u
#define BG_HDR_RESERVED        33u
#define BG_VALID_IMAGE         0xAAu
#define BG_INVALIDATED         0x00u      /* 0xAA -> 0x00 only clears bits */

/* Counter arrays in reserved[]: attempts = header bytes 33..47, survived = 48..62.
 * Bit i = byte (i / 8), mask (1 << (i % 8)); 1 = unused (erased), 0 = programmed. */
#define BG_ARRAY_BYTES         15u
#define BG_ATTEMPTS_OFF        33u
#define BG_SURVIVED_OFF        (BG_ATTEMPTS_OFF + BG_ARRAY_BYTES)   /* 48 */
#define BG_NBITS               (BG_ARRAY_BYTES * 8u)                /* 120 */
/* Roll back when this many consecutive previous boots never reached the survive mark. */
#define BG_FAILED_BOOTS        3u

typedef struct {
    bool     valid;        /* 'pQ' + validflag 0xAA (what the bootloader checks) */
    bool     size_ok;      /* 0 < code_size <= min(bank capacity, BG_MAX_CODE_SIZE) */
    uint8_t  imageid;
    uint8_t  validflag;
    uint32_t code_size;
    uint32_t crc;
    uint8_t  encryption;   /* header byte 32: 0 = plain image */
    bool     bootable;     /* valid && size_ok && encryption == 0: the bootloader loads it
                            * and we can check its CRC (an AES image's CRC covers the
                            * decrypted code, which we cannot reproduce) */
} bg_image_t;

typedef struct {
    uint32_t   off[2];     /* bank 1/2 header address */
    bg_image_t img[2];
} bg_layout_t;

uint32_t bg_get_u32le(const uint8_t *p);

/* Bank offsets a layout may have. Only what the hardware and the bootloader impose:
 * both 64-byte headers inside [BG_BANK_MIN, BG_BOOT_READ_LIMIT), outside the protected
 * regions, distinct and not overlapping each other. NOT required: sector alignment (only
 * a SUOTA erase needs it, ffw_suota_window() checks it), any particular order or size of
 * the banks. Every operation of the guard (bank identification, counting, ROLLBACK) works
 * on such a layout; SUOTA additionally needs a window (flash_fw_logic.h). */
bool bg_layout_offsets_ok(uint32_t off1, uint32_t off2);

/* Product header -> offsets: signature 'p' 'R' (all the bootloader checks) and
 * bg_layout_offsets_ok(). */
bool bg_parse_product_header(const uint8_t ph[BG_PRODUCT_HDR_LEN], uint32_t *off1,
                             uint32_t *off2);

/* End of the bootloader region of a layout: min(offset1, offset2). Nothing below it is
 * ever written (bg_write_allowed, ffw_check); bg_layout_offsets_ok() keeps it >=
 * BG_BANK_MIN. */
uint32_t bg_boot_region_end(const bg_layout_t *l);

/* Image header bytes -> fields; img->valid as the bootloader checks it, img->size_ok
 * = 0 < code_size <= min(max_code, BG_MAX_CODE_SIZE) (max_code = space up to the next
 * bank / protected area / BG_BOOT_READ_LIMIT), img->bootable = valid, size_ok and not
 * encrypted. */
void bg_parse_image_header(const uint8_t hdr[BG_IMG_HDR_LEN], uint32_t max_code,
                           bg_image_t *img);
/* Max code size that fits in bank b (0/1) of the layout: offset + 64 + code_size must
 * not pass the next bank, the start of the next protected region or BG_BOOT_READ_LIMIT.
 * It only bounds reads (bank identification, CRC check), never writes. Every layout
 * in which the stock image (70556 B) overlaps neither the other bank nor a stock data
 * area and ends below BG_BOOT_READ_LIMIT passes (host test test_bg_capacity). */
uint32_t bg_bank_capacity(const bg_layout_t *l, uint8_t b);

/* Bank the secondary bootloader tries first (0/1), -1 if none is valid (findlatest():
 * id1 >= id2 -> bank 1, with the 0xFF/0 wrap special cases; same in the Xiaomi
 * bootloader, 0x07FD60B6..0x07FD60CC). */
int bg_bootloader_choice(const bg_layout_t *l);

/* ---- what the other bank is to us ------------------------------------------------ */

/* CRC check result of a bank's code (bg_crc32_update over code_size bytes). */
typedef enum {
    BG_CRC_UNCHECKED = 0,  /* not checked, or a read error */
    BG_CRC_MATCH,
    BG_CRC_MISMATCH
} bg_crc_t;

typedef enum {
    BG_OTHER_FALLBACK = 0, /* bootable and its CRC verified: the way back (ROLLBACK target),
                            * never overwritten */
    BG_OTHER_FREE,         /* the bootloader can never boot it (header not valid, empty,
                            * too long to load, or plain code with a CRC mismatch): it is no
                            * way back, a SUOTA upload may go there */
    BG_OTHER_UNKNOWN       /* neither proven (AES image, CRC not checked, size beyond our
                            * capacity bound): left alone, no ROLLBACK, no SUOTA */
} bg_other_t;

/* Classify the other bank (offset off, parsed header img, its CRC result). */
bg_other_t bg_other_class(const bg_image_t *img, uint32_t off, bg_crc_t crc);

/* SUOTA target bank (0/1), or -1 to refuse the session:
 *   other bank FALLBACK -> our own bank (we run from SysRAM; an aborted upload leaves our
 *                          bank invalid and the bootloader boots the fallback);
 *   other bank FREE     -> the other bank, if our own bank passes its CRC check (own_crc
 *                          == BG_CRC_MATCH): our bank stays untouched, so an aborted upload
 *                          or a new image with a bad CRC still boots us (the receiver gives
 *                          the new image imageid = ours + 1, the bootloader tries it first
 *                          and falls back to us on a CRC error);
 *   otherwise           -> -1.
 * The bank that holds the way back (ours, or the fallback) is never the target. */
int bg_suota_target(uint8_t own, bg_other_t other, bg_crc_t own_crc);

/* ---- counter ------------------------------------------------------------------- */
typedef enum {
    BG_CNT_BAD = 0,        /* arrays not in a state we could have produced: leave alone */
    BG_CNT_OK,
    BG_CNT_FULL            /* all attempt bits used: counting stopped (never rolls back) */
} bg_cnt_state_t;

typedef struct {
    bg_cnt_state_t state;
    uint8_t        used;   /* attempt bits already programmed (0..BG_NBITS) */
    uint8_t        fail_streak;    /* consecutive failed attempts just before this boot */
    bool           rollback;   /* fail_streak >= BG_FAILED_BOOTS */
    bool           ever_survived;  /* some earlier boot reached the survive mark */
} bg_count_t;

/* Evaluate reserved[] (header bytes 33..63 as reserved[0..30]). Attempts must be a
 * prefix of programmed bits; survived bits may only be programmed for used attempts. */
void bg_count_eval(const uint8_t reserved[31], bg_count_t *c);

/* ---- boot decision ---------------------------------------------------------------- */

/* Why the guard is not active (BOOT_STATUS byte 31). */
typedef enum {
    BG_REASON_ACTIVE = 0,      /* counting and rollback available */
    BG_REASON_NO_LAYOUT,       /* product header unreadable/invalid, or no valid bank */
    BG_REASON_OWN_UNKNOWN,     /* running code matches neither bank (e.g. RAM load) */
    BG_REASON_OTHER_INVALID,   /* other bank not bootable: header, size or encryption */
    BG_REASON_CNT_FULL,        /* all 120 attempt bits used */
    BG_REASON_CNT_BAD,         /* counter bytes in a state we never produce */
    BG_REASON_SUOTA,           /* a SUOTA upload started in this boot */
    BG_REASON_ROLLED_BACK      /* rollback done, reset pending */
} bg_reason_t;

typedef struct {
    uint8_t reason;        /* bg_reason_t */
    bool    rollback;      /* roll back now */
    bool    count;         /* count this boot (attempt / survived bits) */
    bool    arm_now;       /* program the attempt bit right away (else at 1 s uptime) */
} bg_plan_t;

/* Boot-time decision once our bank is identified. other_ok = other bank bootable.
 * power_on_reset = POR_TIMER_REG still held its reset value at boot. A power-on boot
 * arms at 1 s (debounces a bouncy battery insertion); any other reset (watchdog,
 * HardFault -> watchdog NMI, software reset) arms at once, so a crash or hang in the
 * first second is counted too. */
void bg_boot_plan(bool other_ok, const bg_count_t *c, bool power_on_reset, bg_plan_t *p);

/* The attempt bit is programmed only if the last VBAT measurement is >= this (0 = no
 * measurement yet: allowed). The survived bit is never gated: skipping it would turn
 * a good boot into a failed one. */
#define BG_MIN_PROGRAM_MV      2400u
bool bg_vbat_ok(uint16_t mv);

/* SDK suota_image_bank to use (0 = receiver's choice, 1/2 = forced): the target bank
 * (bg_suota_target() + 1) when known (target_plus1 = 1/2), else the requested one
 * unchanged (the MEM_DEV wrapper refuses such a session anyway). */
uint8_t bg_suota_bank(uint8_t target_plus1, uint8_t requested);

/* ---- BOOT_STATUS ---------------------------------------------------------------------- */

#define BG_STATUS_FMT          2u
#define BG_STATUS_V1_LEN       22u     /* format 1 layout = prefix of format 2 */
#define BG_STATUS_LEN          34u

/* byte 30 flags */
#define BG_SF_ACTIVE           0x01u   /* reason == BG_REASON_ACTIVE (set by the encoder) */
#define BG_SF_ARMED            0x02u   /* this boot's attempt bit is programmed */
#define BG_SF_SURVIVED         0x04u   /* this boot's survived bit is programmed */
#define BG_SF_POR              0x08u   /* this boot was a power-on reset (arm at 1 s) */
#define BG_SF_LOW_VBAT         0x10u   /* attempt bit skipped: VBAT < BG_MIN_PROGRAM_MV */
#define BG_SF_ROLLBACK_FAILED  0x20u   /* a rollback was due at boot but failed */
#define BG_SF_OTHER_CRC_OK     0x40u   /* other bank re-read and CRC-verified in this boot */
#define BG_SF_OTHER_CRC_BAD    0x80u   /* other bank CRC check failed in this boot */

typedef struct {
    uint8_t  own_plus1;        /* 1/2, 0 = unknown */
    uint8_t  own_imageid;
    bool     other_valid;      /* other bank header valid ('pQ' + 0xAA) */
    uint8_t  other_imageid;
    uint8_t  other_version[16];
    bool     gesture;          /* counting active (power-cycle gesture armed) */
    bool     ever_survived;
    uint32_t off1, off2;       /* product header offsets, 0 if unknown */
    uint8_t  flags;            /* BG_SF_* (BG_SF_ACTIVE is derived from reason) */
    uint8_t  reason;           /* bg_reason_t */
    uint8_t  used;             /* attempt bits used at boot */
    uint8_t  streak;           /* failed boots in a row before this one */
} bg_status_t;

/* Byte layout: boot_guard.h (BOOT_STATUS). */
void bg_status_encode(const bg_status_t *s, uint8_t out[BG_STATUS_LEN]);

/* Header offset and new byte value that programs bit `index` of an array
 * (array_off = BG_ATTEMPTS_OFF or BG_SURVIVED_OFF). Returns false if index is out of
 * range. cur = current byte value; *newval = cur with the bit cleared. */
bool bg_bit_program(uint8_t array_off, uint8_t index, uint8_t cur, uint8_t *hdr_off,
                    uint8_t *newval);

/* A byte program at absolute flash address `addr` changing `cur` into `newval` is
 * allowed only if: the layout passes bg_layout_offsets_ok(), addr is inside our own
 * header at one of the permitted offsets (validflag or the counter arrays), outside the
 * protected area, the bootloader region and the other bank's header, and newval only
 * clears bits of cur (newval & ~cur == 0) and differs. */
bool bg_write_allowed(const bg_layout_t *l, uint8_t own_bank, uint32_t addr, uint8_t cur,
                      uint8_t newval);

/* ---- CRC32 (zlib / mkimage / bootloader), streaming ----------------------------- */
uint32_t bg_crc32_update(uint32_t crc, const uint8_t *buf, size_t len); /* start with 0 */

/* Whether the bootloader could load the image of a bank at offset off (header valid,
 * plain, 0 < code_size <= BG_MAX_CODE_SIZE, code ending at or below BG_BOOT_READ_LIMIT):
 * only then is its CRC checked; otherwise its CRC result is BG_CRC_UNCHECKED. */
bool bg_crc_checkable(const bg_image_t *img, uint32_t off);

/* ---- CRC results of this boot ------------------------------------------------------
 * The CRC of a bank's code is computed in the background (boot_guard.c, short slices
 * per kernel step) and kept with the header bytes it belongs to. A later check (SUOTA
 * precondition at MEM_DEV) re-reads only the 64-byte header and reuses the result if
 * header bytes 0..32 (signature, validflag, imageid, code_size, CRC, version,
 * timestamp, encryption) are unchanged. That is sound because between the background
 * check and the reuse nothing can write the code: the flash firewall refuses every
 * erase/program outside a SUOTA window, a window opens only on the target bank and
 * that bank's result is dropped when it opens (boot_guard_take_suota_target()). The
 * counter bytes 33..63 of our own header are not compared (the guard programs them). */
#define BG_CACHE_HDR_LEN       BG_HDR_RESERVED      /* 33: header bytes 0..32 */
typedef struct {
    uint8_t valid;                       /* a result was stored in this boot */
    uint8_t crc;                         /* bg_crc_t: BG_CRC_MATCH or BG_CRC_MISMATCH */
    uint8_t hdr[BG_CACHE_HDR_LEN];       /* header bytes 0..32 the result belongs to */
} bg_crc_cache_t;

/* Store the CRC result of the code behind header hdr (read when the check started). */
void bg_cache_store(bg_crc_cache_t *c, const uint8_t hdr[BG_IMG_HDR_LEN], bg_crc_t crc);

/* CRC result for a bank whose header hdr was just re-read (max_code = its capacity,
 * off = its offset): BG_CRC_UNCHECKED if its image is not CRC-checkable
 * (bg_crc_checkable(): no CRC needed, the cache is not consulted); the stored result
 * (BG_CRC_MATCH / BG_CRC_MISMATCH) if one exists and header bytes 0..32 are identical
 * to the stored ones; else -1 (no usable result: the bank must be checked again). */
int bg_cache_lookup(const bg_crc_cache_t *c, const uint8_t hdr[BG_IMG_HDR_LEN],
                    uint32_t max_code, uint32_t off);

#endif
