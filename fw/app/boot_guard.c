/* Boot guard, DA14585 glue: SPI flash access via the SDK spi_flash driver.
 * Behaviour and safety rules: boot_guard.h, boot_guard_logic.h. */
#include <string.h>

#include "datasheet.h"
#include "arch_wdg.h"
#include "arch_console.h"
#include "spi_flash.h"

#include "boot_guard.h"
#include "app_diag.h"
#include "boot_guard_logic.h"
#include "flash_fw.h"
#include "flash_fw_logic.h"
#include "suota_guard_logic.h"

/* BOOT_STATUS length: boot_guard.h and boot_guard_logic.h must agree */
typedef char bg_status_len_check[(BOOT_GUARD_STATUS_LEN == BG_STATUS_LEN) ? 1 : -1];
/* the SUOTA guard's image size limit is the bootloader's */
typedef char bg_max_code_check[(SG_MAX_CODE_SIZE == BG_MAX_CODE_SIZE) ? 1 : -1];

#define SYSRAM_BASE      0x07FC0000u
#define CHUNK            64u
#define VERSION_LEN      16u
/* Bytes read and CRC-checked per background step (boot_guard_check_step()): about
 * 0.1 M instructions, < 10 ms at 16 MHz, far below any link supervision timeout. */
#define CHECK_SLICE      2048u

/* linker script symbols: start of code+rodata (after vectors, patch table, TRNG
 * buffer) and its end; this range is never written at runtime */
extern const uint8_t __ER_IROM3_BASE__[];
extern const uint8_t __etext[];

static bg_layout_t bg_layout     __SECTION_ZERO("retention_mem_area0");
static uint8_t     bg_own_plus1  __SECTION_ZERO("retention_mem_area0"); /* 0 = unknown */
static uint8_t     bg_other_ok   __SECTION_ZERO("retention_mem_area0"); /* hdr + size ok */
static uint8_t     bg_counting   __SECTION_ZERO("retention_mem_area0"); /* counters usable */
static uint8_t     bg_gesture    __SECTION_ZERO("retention_mem_area0"); /* in gesture window */
static uint8_t     bg_armed      __SECTION_ZERO("retention_mem_area0"); /* attempt recorded */
static uint8_t     bg_survived   __SECTION_ZERO("retention_mem_area0"); /* ever survived */
static uint8_t     bg_index      __SECTION_ZERO("retention_mem_area0"); /* our attempt bit */
static uint8_t     bg_streak     __SECTION_ZERO("retention_mem_area0");
static uint8_t     bg_suota      __SECTION_ZERO("retention_mem_area0"); /* SUOTA running */
static uint8_t     bg_rolled_back __SECTION_ZERO("retention_mem_area0"); /* reset pending */
static uint8_t     bg_arm_tried  __SECTION_ZERO("retention_mem_area0"); /* attempt handled */
static uint8_t     bg_reason     __SECTION_ZERO("retention_mem_area0"); /* bg_reason_t */
static uint8_t     bg_flags      __SECTION_ZERO("retention_mem_area0"); /* BG_SF_* */
static uint8_t     bg_used       __SECTION_ZERO("retention_mem_area0"); /* attempts at boot */
static uint8_t     bg_other_ver[VERSION_LEN] __SECTION_ZERO("retention_mem_area0");
/* boot-time summary, printed later by boot_guard_report() (no UART/heap this early) */
static bg_count_t  bg_cnt        __SECTION_ZERO("retention_mem_area0");
static int8_t      bg_rb_rc      __SECTION_ZERO("retention_mem_area0"); /* boot rollback rc */
static uint8_t     bg_booted     __SECTION_ZERO("retention_mem_area0"); /* boot_guard_boot ran */
static uint8_t     bg_arm_failed __SECTION_ZERO("retention_mem_area0");
static uint8_t     bg_target_plus1 __SECTION_ZERO("retention_mem_area0"); /* SUOTA target */
/* CRC results of this boot per bank (boot_guard_logic.h) and the background check */
static bg_crc_cache_t bg_cache[2] __SECTION_ZERO("retention_mem_area0");
static uint8_t     bg_job_plus1  __SECTION_ZERO("retention_mem_area0"); /* bank, 0 = none */
static uint8_t     bg_job_suota  __SECTION_ZERO("retention_mem_area0"); /* bg_suota at start */
static uint32_t    bg_job_pos    __SECTION_ZERO("retention_mem_area0"); /* next address */
static uint32_t    bg_job_end    __SECTION_ZERO("retention_mem_area0");
static uint32_t    bg_job_crc    __SECTION_ZERO("retention_mem_area0");
static uint8_t     bg_job_hdr[BG_IMG_HDR_LEN] __SECTION_ZERO("retention_mem_area0");

/* ---- flash helpers -------------------------------------------------------------- */

static void flash_begin(void)
{
    /* release from deep power-down, driver size 512 KB */
    app_flash_open();
}

static void flash_end(void)
{
    /* SUOTA owns the flash once it has started; after a rollback the reset follows */
    if (!bg_suota && !bg_rolled_back)
        app_flash_close();
}

static bool flash_read(uint32_t addr, uint8_t *buf, uint16_t len)
{
    uint32_t got = 0;
    if (addr >= BG_FLASH_SIZE || len > BG_FLASH_SIZE - addr)
        return false;
    return spi_flash_read_data(buf, addr, len, &got) == SPI_FLASH_ERR_OK && got == len;
}

/* Program one byte of OUR image header from `expect` to `newval` (bits 1->0 only),
 * after re-checking the address rules and the current content; verify by read-back. */
static bool flash_program_byte(uint32_t addr, uint8_t expect, uint8_t newval)
{
    uint8_t cur;
    if (bg_own_plus1 == 0 || bg_suota || bg_rolled_back)
        return false;
    if (!flash_read(addr, &cur, 1) || cur != expect)
        return false;
    if (!bg_write_allowed(&bg_layout, (uint8_t)(bg_own_plus1 - 1u), addr, cur, newval))
        return false;
    if (spi_flash_page_program(&newval, addr, 1) != SPI_FLASH_ERR_OK)
        return false;
    if (!flash_read(addr, &cur, 1))
        return false;
    return cur == newval;
}

/* Program bit `index` of a counter array in our header (read-modify-verify). */
static bool program_counter_bit(uint8_t array_off, uint8_t index)
{
    uint32_t own = bg_layout.off[bg_own_plus1 - 1u];
    uint8_t cur, hdr_off, newval;

    if (!bg_bit_program(array_off, index, 0xFFu, &hdr_off, &newval))
        return false;
    if (!flash_read(own + hdr_off, &cur, 1))
        return false;
    bg_bit_program(array_off, index, cur, &hdr_off, &newval);
    return flash_program_byte(own + hdr_off, cur, newval);
}

/* Does bank b hold exactly the code we are running? (header plausible, code_size
 * covers .text, and .text/.rodata in flash == in SysRAM) */
static bool bank_is_running_image(uint8_t b)
{
    const bg_image_t *img = &bg_layout.img[b];
    uint32_t start = (uint32_t)__ER_IROM3_BASE__ - SYSRAM_BASE;
    uint32_t end = (uint32_t)__etext - SYSRAM_BASE;
    uint32_t code = bg_layout.off[b] + BG_IMG_HDR_LEN;
    uint8_t buf[CHUNK];
    uint32_t off;

    if (!img->valid || !img->size_ok || end <= start || img->code_size < end)
        return false;
    for (off = start; off < end; off += CHUNK) {
        uint16_t n = (uint16_t)((end - off) < CHUNK ? (end - off) : CHUNK);
        if (!flash_read(code + off, buf, n))
            return false;
        if (memcmp(buf, (const uint8_t *)(SYSRAM_BASE + off), n) != 0)
            return false;
        if ((off & 0x0FFFu) < CHUNK)
            wdg_reload(WATCHDOG_DEFAULT_PERIOD);
    }
    return true;
}

static uint8_t read_layout(uint8_t own_hdr_out[BG_IMG_HDR_LEN])
{
    uint8_t ph[BG_PRODUCT_HDR_LEN];
    uint8_t hdr[2][BG_IMG_HDR_LEN];
    uint8_t b, o;
    int first;

    if (!flash_read(BG_PRODUCT_HDR_ADDR, ph, sizeof(ph)) ||
        !bg_parse_product_header(ph, &bg_layout.off[0], &bg_layout.off[1]))
        return BG_REASON_NO_LAYOUT;
    for (b = 0; b < 2; b++) {
        if (!flash_read(bg_layout.off[b], hdr[b], BG_IMG_HDR_LEN))
            return BG_REASON_NO_LAYOUT;
        bg_parse_image_header(hdr[b], bg_bank_capacity(&bg_layout, b), &bg_layout.img[b]);
    }

    /* the bank the bootloader picks first, else the other one (CRC fallback) */
    first = bg_bootloader_choice(&bg_layout);
    if (first < 0)
        return BG_REASON_NO_LAYOUT;
    if (bank_is_running_image((uint8_t)first))
        bg_own_plus1 = (uint8_t)(first + 1);
    else if (bank_is_running_image((uint8_t)(first ^ 1)))
        bg_own_plus1 = (uint8_t)((first ^ 1) + 1);
    else
        return BG_REASON_OWN_UNKNOWN;   /* e.g. loaded into RAM over SWD */

    b = (uint8_t)(bg_own_plus1 - 1u);
    o = (uint8_t)(b ^ 1u);
    memcpy(own_hdr_out, hdr[b], BG_IMG_HDR_LEN);
    memcpy(bg_other_ver, &hdr[o][BG_HDR_VERSION], VERSION_LEN);
    bg_other_ok = bg_layout.img[o].bootable ? 1u : 0u;
    return BG_REASON_ACTIVE;
}

/* Record this boot's attempt (flash already open). Once per boot. */
static void arm_locked(void)
{
    uint16_t mv = app_diag_batt_mv();

    bg_arm_tried = 1;
    if (!bg_vbat_ok(mv)) {
        bg_flags |= BG_SF_LOW_VBAT;    /* reported by boot_guard_report / BOOT_STATUS */
        return;
    }
    if (program_counter_bit(BG_ATTEMPTS_OFF, bg_index)) {
        bg_armed = 1;
        bg_flags |= BG_SF_ARMED;
    } else {
        bg_arm_failed = 1;
    }
}

/* CRC32 of `size` code bytes at `addr` (wdg reloaded every 4 KB). */
static bg_crc_t crc_code(uint32_t addr, uint32_t size, uint32_t expect)
{
    uint8_t buf[CHUNK];
    uint32_t end = addr + size, crc = 0;

    while (addr < end) {
        uint16_t n = (uint16_t)((end - addr) < CHUNK ? (end - addr) : CHUNK);
        if (!flash_read(addr, buf, n))
            return BG_CRC_UNCHECKED;
        crc = bg_crc32_update(crc, buf, n);
        addr += n;
        if ((addr & 0x0FFFu) < CHUNK)
            wdg_reload(WATCHDOG_DEFAULT_PERIOD);
    }
    return crc == expect ? BG_CRC_MATCH : BG_CRC_MISMATCH;
}

/* Re-read bank b's header and parse it into *img; check its code CRC when the bootloader
 * could load it (valid, plain, 0 < size <= BG_MAX_CODE_SIZE, ends below
 * BG_BOOT_READ_LIMIT). False on a header read error. */
static bool check_bank(uint8_t b, bg_image_t *img, bg_crc_t *crc)
{
    uint8_t hdr[BG_IMG_HDR_LEN];
    uint32_t off = bg_layout.off[b];

    *crc = BG_CRC_UNCHECKED;
    if (!flash_read(off, hdr, BG_IMG_HDR_LEN))
        return false;
    bg_parse_image_header(hdr, bg_bank_capacity(&bg_layout, b), img);
    if (bg_crc_checkable(img, off))
        *crc = crc_code(off + BG_IMG_HDR_LEN, img->code_size, img->crc);
    return true;
}

/* Re-read the other bank's header, check it like the bootloader does (plus encryption
 * == 0 and our capacity bound) and verify its CRC32. 0 = bootable, -2 header, -3 CRC /
 * read error. */
static int verify_other(uint8_t other)
{
    bg_image_t img;
    bg_crc_t crc;

    if (!check_bank(other, &img, &crc))
        return -3;
    if (!img.bootable)
        return -2;
    return crc == BG_CRC_MATCH ? 0 : -3;
}

/* ---- public ------------------------------------------------------------------------ */

void boot_guard_boot(void)
{
    uint8_t own_hdr[BG_IMG_HDR_LEN];
    bg_plan_t plan;

    /* Runs from periph_init() on the first call of a boot, before the kernel, the BLE
     * stack and the heap exist: flash driver, registers and pure logic only, no
     * arch_printf (it allocates from the kernel heap). boot_guard_report() prints later. */
    memset(&bg_layout, 0, sizeof(bg_layout));
    memset(bg_other_ver, 0, sizeof(bg_other_ver));
    memset(&bg_cnt, 0, sizeof(bg_cnt));
    bg_own_plus1 = 0;
    bg_other_ok = 0;
    bg_counting = 0;
    bg_gesture = 0;
    bg_armed = 0;
    bg_survived = 0;
    bg_index = 0;
    bg_suota = 0;
    bg_streak = 0;
    bg_rolled_back = 0;
    bg_arm_tried = 0;
    bg_used = 0;
    bg_rb_rc = 0;
    bg_arm_failed = 0;
    bg_target_plus1 = 0;
    memset(bg_cache, 0, sizeof(bg_cache));
    bg_job_plus1 = 0;
    bg_booted = 1;
    /* app_diag_early() saved POR_TIMER_REG before overwriting it */
    bg_flags = app_diag_power_on_reset() ? BG_SF_POR : 0u;

    flash_begin();
    bg_reason = read_layout(own_hdr);
    if (bg_own_plus1 != 0u)
        flash_fw_set_layout(&bg_layout, bg_own_plus1);   /* firewall: our bank, SUOTA window */
    if (bg_reason != BG_REASON_ACTIVE)
        goto out;
    bg_count_eval(&own_hdr[BG_HDR_RESERVED], &bg_cnt);
    bg_index = bg_cnt.used;
    bg_used = bg_cnt.used;
    bg_streak = bg_cnt.fail_streak;
    bg_survived = bg_cnt.ever_survived ? 1u : 0u;
    bg_boot_plan(bg_other_ok != 0, &bg_cnt, (bg_flags & BG_SF_POR) != 0, &plan);
    bg_reason = plan.reason;

    if (plan.rollback) {
        int rc = boot_guard_rollback();
        if (rc == 0)
            boot_guard_reset();     /* does not return */
        bg_rb_rc = (int8_t)rc;
        bg_flags |= BG_SF_ROLLBACK_FAILED;
        flash_begin();              /* boot_guard_rollback() closed it */
        /* keep counting; the next boots retry the rollback */
    }
    if (!plan.count)
        goto out;
    bg_counting = 1;
    bg_gesture = 1;
    if (plan.arm_now)
        arm_locked();   /* not a power-on reset: count a crash or hang from here on */
out:
    flash_end();
}

void boot_guard_report(void)
{
    if (!bg_booted) {
        arch_printf("guard: did not run\r\n");
        return;
    }
    if (bg_own_plus1 == 0u || bg_reason == BG_REASON_NO_LAYOUT ||
        bg_reason == BG_REASON_OWN_UNKNOWN) {
        arch_printf("guard: disabled (reason %d)\r\n", bg_reason);
        return;
    }
    arch_printf("guard: bank %d @0x%05lx, other %s, attempts %d, failed %d, state %d, %s, "
                "reason %d, flags 0x%02x\r\n",
                bg_own_plus1, (unsigned long)bg_layout.off[bg_own_plus1 - 1u],
                bg_other_ok ? "valid" : "INVALID", bg_cnt.used, bg_cnt.fail_streak,
                bg_cnt.state, (bg_flags & BG_SF_POR) ? "power-on" : "reset", bg_reason,
                bg_flags);
    if (bg_flags & BG_SF_ROLLBACK_FAILED)
        arch_printf("guard: %d failed boots in a row, rollback FAILED (%d)\r\n",
                    bg_cnt.fail_streak, bg_rb_rc);
    if (bg_flags & BG_SF_LOW_VBAT)
        arch_printf("guard: VBAT %d mV, attempt not counted\r\n", app_diag_batt_mv());
    if (bg_arm_failed)
        arch_printf("guard: attempt bit program failed\r\n");
}

void boot_guard_arm(void)
{
    if (!bg_gesture || bg_arm_tried || bg_rolled_back)
        return;
    flash_begin();
    arm_locked();
    flash_end();
}

void boot_guard_survived(void)
{
    if (!bg_armed || bg_rolled_back)
        return;
    bg_armed = 0;
    bg_gesture = 0;   /* the gesture window of this boot is over */
    flash_begin();
    if (program_counter_bit(BG_SURVIVED_OFF, bg_index)) {
        bg_survived = 1;
        bg_flags |= BG_SF_SURVIVED;
        arch_printf("guard: boot %d survived\r\n", bg_index);
    } else {
        arch_printf("guard: survived bit program failed\r\n");
    }
    flash_end();
}

uint8_t boot_guard_cycles_left(void)
{
    if (!bg_gesture || bg_streak >= BG_FAILED_BOOTS)
        return 0;
    return (uint8_t)(BG_FAILED_BOOTS - bg_streak);
}

void boot_guard_suota_started(void)
{
    /* the BLE stack works: confirm this boot before the guard stops (a SUOTA reboot
     * inside the 1..15 s window must not count as a failed boot) */
    boot_guard_survived();
    bg_suota = 1;
    bg_counting = 0;
    bg_gesture = 0;
    bg_armed = 0;
    if (bg_reason == BG_REASON_ACTIVE)
        bg_reason = BG_REASON_SUOTA;
}

uint8_t boot_guard_own_bank(void)
{
    return bg_own_plus1;
}

bool boot_guard_counting(void)
{
    return bg_counting != 0 && !bg_suota && !bg_rolled_back;
}

bool boot_guard_can_rollback(void)
{
    return bg_own_plus1 != 0 && bg_other_ok && !bg_suota && !bg_rolled_back;
}

int boot_guard_rollback(void)
{
    uint8_t own, other;
    int rc;

    if (bg_own_plus1 == 0 || bg_suota || bg_rolled_back)
        return -1;
    if (!bg_other_ok)
        return -2;
    own = (uint8_t)(bg_own_plus1 - 1u);
    other = (uint8_t)(own ^ 1u);

    flash_begin();
    /* the bootloader must accept the other bank: re-read and re-check its header and
     * CRC right before invalidating ours */
    rc = verify_other(other);
    if (rc == 0 && !flash_program_byte(bg_layout.off[own] + BG_HDR_VALIDFLAG, BG_VALID_IMAGE,
                                       BG_INVALIDATED))
        rc = -4;
    if (rc == 0) {
        /* stop everything else of the guard; the flash stays awake for the reset */
        bg_rolled_back = 1;
        bg_reason = BG_REASON_ROLLED_BACK;
        bg_counting = 0;
        bg_gesture = 0;
        bg_armed = 0;
    } else {
        flash_end();
    }
    return rc;
}

/* ---- CRC results of this boot (background check, SUOTA preconditions) ----------- */

static bool read_hdr(uint8_t b, uint8_t hdr[BG_IMG_HDR_LEN])
{
    return flash_read(bg_layout.off[b], hdr, BG_IMG_HDR_LEN);
}

static int cache_lookup(uint8_t b, const uint8_t hdr[BG_IMG_HDR_LEN])
{
    return bg_cache_lookup(&bg_cache[b], hdr, bg_bank_capacity(&bg_layout, b),
                           bg_layout.off[b]);
}

/* BOOT_STATUS byte 30 bit6/bit7, the last result of this boot: the other bank is
 * bootable and its CRC matched (bit6), or not (bit7: header not bootable, CRC mismatch
 * or read error); neither = not checked yet. */
static void set_other_flags(bool ok)
{
    bg_flags &= (uint8_t)~(BG_SF_OTHER_CRC_OK | BG_SF_OTHER_CRC_BAD);
    bg_flags |= ok ? BG_SF_OTHER_CRC_OK : BG_SF_OTHER_CRC_BAD;
}

static void other_flags_from(const uint8_t hdr[BG_IMG_HDR_LEN], int crc)
{
    uint8_t other = (uint8_t)((bg_own_plus1 - 1u) ^ 1u);
    bg_image_t img;
    bg_parse_image_header(hdr, bg_bank_capacity(&bg_layout, other), &img);
    set_other_flags(img.bootable && crc == BG_CRC_MATCH);
}

/* Forget bank b's result: its header changed, or a SUOTA window opens on it (the
 * BOOT_STATUS flags keep the last result until the next check). */
static void cache_drop(uint8_t b)
{
    bg_cache[b].valid = 0;
}

/* The bank whose CRC result is missing (flash open), with its header in hdr: the other
 * bank first; our own bank only when the other one is FREE (its CRC is then a SUOTA
 * precondition). -1 = nothing missing, -2 = header read error. */
static int next_check(uint8_t hdr[BG_IMG_HDR_LEN])
{
    uint8_t own = (uint8_t)(bg_own_plus1 - 1u), other = (uint8_t)(own ^ 1u);
    bg_image_t img;
    int crc;

    if (!read_hdr(other, hdr))
        return -2;
    crc = cache_lookup(other, hdr);
    if (crc < 0)
        return other;
    other_flags_from(hdr, crc);
    bg_parse_image_header(hdr, bg_bank_capacity(&bg_layout, other), &img);
    if (bg_other_class(&img, bg_layout.off[other], (bg_crc_t)crc) != BG_OTHER_FREE)
        return -1;
    if (!read_hdr(own, hdr))
        return -2;
    return cache_lookup(own, hdr) < 0 ? own : -1;
}

bool boot_guard_check_step(void)
{
    uint8_t buf[CHUNK];
    uint32_t stop;
    uint8_t b;
    bg_crc_t res;

    /* nothing to protect, or the SUOTA receiver owns the flash (a session is open); a
     * later precondition miss restarts the check */
    if (bg_own_plus1 == 0u || bg_rolled_back || flash_fw_suota_active()) {
        bg_job_plus1 = 0;
        return false;
    }
    flash_begin();
    if (bg_job_plus1 == 0u) {
        int n = next_check(bg_job_hdr);
        if (n < 0) {
            if (n == -2)
                set_other_flags(false);
            flash_end();
            return false;
        }
        bg_job_plus1 = (uint8_t)(n + 1);
        bg_job_suota = bg_suota;
        bg_job_pos = bg_layout.off[n] + BG_IMG_HDR_LEN;
        bg_job_end = bg_job_pos + bg_get_u32le(&bg_job_hdr[BG_HDR_CODE_SIZE]);
        bg_job_crc = 0;
    }
    b = (uint8_t)(bg_job_plus1 - 1u);
    stop = bg_job_end - bg_job_pos > CHECK_SLICE ? bg_job_pos + CHECK_SLICE : bg_job_end;
    while (bg_job_pos < stop) {
        uint16_t n = (uint16_t)((stop - bg_job_pos) < CHUNK ? (stop - bg_job_pos) : CHUNK);
        if (!flash_read(bg_job_pos, buf, n)) {
            bg_job_plus1 = 0;           /* no result: the next miss retries */
            if (b != (uint8_t)(bg_own_plus1 - 1u))
                set_other_flags(false);
            flash_end();
            return false;
        }
        bg_job_crc = bg_crc32_update(bg_job_crc, buf, n);
        bg_job_pos += n;
    }
    if (bg_job_pos < bg_job_end) {
        flash_end();
        return true;
    }
    bg_job_plus1 = 0;
    /* a SUOTA session started meanwhile: its window may have covered this bank */
    if (bg_job_suota == bg_suota) {
        res = bg_job_crc == bg_get_u32le(&bg_job_hdr[BG_HDR_CRC]) ? BG_CRC_MATCH
                                                                  : BG_CRC_MISMATCH;
        bg_cache_store(&bg_cache[b], bg_job_hdr, res);
        if (b != (uint8_t)(bg_own_plus1 - 1u)) {
            other_flags_from(bg_job_hdr, res);
            if (res != BG_CRC_MATCH)
                arch_printf("guard: other bank FAILED its CRC check\r\n");
        }
    }
    flash_end();
    return true;      /* the next step finds what else is missing, if anything */
}

int boot_guard_self_ota_check(void)
{
    uint8_t own, other;
    uint8_t hdr[2][BG_IMG_HDR_LEN];
    bg_image_t img;
    int other_crc, own_crc = BG_CRC_UNCHECKED;
    bg_other_t cls;
    uint32_t lo, hi;
    int target;
    bool ok;

    bg_target_plus1 = 0;
    if (bg_own_plus1 == 0u)
        return SG_PRE_OWN_UNKNOWN;
    if (bg_rolled_back)
        return SG_PRE_ROLLED_BACK;
    own = (uint8_t)(bg_own_plus1 - 1u);
    other = (uint8_t)(own ^ 1u);

    /* both headers only (2 x 64 bytes); the CRCs come from this boot's background
     * check, valid while the headers are unchanged (boot_guard_logic.h) */
    flash_begin();
    ok = read_hdr(other, hdr[other]) && read_hdr(own, hdr[own]);
    flash_end();
    if (!ok)
        return SG_PRE_OTHER_CRC;                /* header read error */
    other_crc = cache_lookup(other, hdr[other]);
    if (other_crc < 0) {
        cache_drop(other);
        return SG_PRE_NOT_READY;                /* not checked yet in this boot */
    }
    bg_parse_image_header(hdr[other], bg_bank_capacity(&bg_layout, other), &img);
    cls = bg_other_class(&img, bg_layout.off[other], (bg_crc_t)other_crc);
    if (cls == BG_OTHER_FREE) {
        /* the upload would go to the other bank: our bank must boot on its own */
        own_crc = cache_lookup(own, hdr[own]);
        if (own_crc < 0) {
            cache_drop(own);
            return SG_PRE_NOT_READY;
        }
    }
    target = bg_suota_target(own, cls, (bg_crc_t)own_crc);
    if (target < 0)     /* FREE with our own CRC failing, or UNKNOWN */
        return cls == BG_OTHER_FREE ? SG_PRE_OWN_CRC : SG_PRE_OTHER_BAD;
    if (!ffw_suota_window(&bg_layout, (uint8_t)target, &lo, &hi))
        return SG_PRE_NO_WINDOW;
    bg_target_plus1 = (uint8_t)(target + 1);
    return SG_PRE_OK;
}

uint8_t boot_guard_take_suota_target(void)
{
    uint8_t t = bg_target_plus1;
    bg_target_plus1 = 0;
    if (t != 0u)
        cache_drop((uint8_t)(t - 1u));   /* its window opens: the bank may change */
    return t;
}

void boot_guard_reset(void)
{
    /* map ROM at 0 and reset: boot ROM -> secondary bootloader -> bank selection
     * (same register write as the SDK platform_reset_func / watchdog NMI handler) */
    __disable_irq();
    app_diag_prepare_reset();   /* software-reset mark + flash out of deep power-down */
    SetWord16(SYS_CTRL_REG, (GetWord16(SYS_CTRL_REG) & ~REMAP_ADR0) | SW_RESET);
    for (;;) {
    }
}

void boot_guard_status(uint8_t out[BOOT_GUARD_STATUS_LEN])
{
    uint8_t own = bg_own_plus1 ? (uint8_t)(bg_own_plus1 - 1u) : 0u;
    uint8_t other = (uint8_t)(own ^ 1u);
    bg_status_t st;

    st.own_plus1 = bg_own_plus1;
    st.own_imageid = bg_layout.img[own].imageid;
    st.other_valid = bg_layout.img[other].valid;
    st.other_imageid = bg_layout.img[other].imageid;
    memcpy(st.other_version, bg_other_ver, VERSION_LEN);
    st.gesture = bg_counting != 0;
    st.ever_survived = bg_survived != 0;
    st.off1 = bg_layout.off[0];
    st.off2 = bg_layout.off[1];
    st.flags = bg_flags;
    st.reason = bg_reason;
    st.used = bg_used;
    st.streak = bg_streak;
    bg_status_encode(&st, out);
}
