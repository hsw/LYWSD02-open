/* Read-only memory dump, see app_dump.h. */
#include <stdint.h>
#include <string.h>

#include "rwip_config.h"
#include "datasheet.h"
#include "arch_wdg.h"
#include "spi_flash.h"
#include "hw_otpc.h"

#include "app_dump.h"
#include "app_logic.h"
#include "app_diag.h"
#include "flash_fw.h"
#include "suota_guard.h"

#if APP_DIAG_DUMP

/* Chip identification / trim / status registers (read-only use; 8-bit registers at
 * 0x500032xx, 16-bit elsewhere). Region 3 = 6-byte records: address u32 LE, value u16 LE. */
typedef struct {
    uint32_t addr;
    uint8_t  width;     /* 8 or 16 */
} dump_reg_t;

static const dump_reg_t dump_regs[] = {
    { 0x50003200u, 8 },   /* CHIP_ID1_REG */
    { 0x50003201u, 8 },   /* CHIP_ID2_REG */
    { 0x50003202u, 8 },   /* CHIP_ID3_REG */
    { 0x50003203u, 8 },   /* CHIP_SWC_REG */
    { 0x50003204u, 8 },   /* CHIP_REVISION_REG */
    { 0x50003205u, 8 },   /* CHIP_CONFIG1_REG */
    { 0x50003206u, 8 },   /* CHIP_CONFIG2_REG */
    { 0x50003207u, 8 },   /* CHIP_CONFIG3_REG */
    { 0x5000320Au, 8 },   /* CHIP_TEST1_REG */
    { 0x5000320Bu, 8 },   /* CHIP_TEST2_REG */
    { 0x50000002u, 16 },  /* CLK_FREQ_TRIM_REG */
    { 0x5000000Au, 16 },  /* CLK_CTRL_REG */
    { 0x50000014u, 16 },  /* SYS_STAT_REG */
    { 0x50000016u, 16 },  /* TRIM_CTRL_REG */
    { 0x50000028u, 16 },  /* BANDGAP_REG */
    { 0x5000002Au, 16 },  /* ANA_STATUS_REG */
    { 0x50000042u, 16 },  /* POR_TIMER_REG (0x19 once booted; DIAG has the boot value) */
    { 0x50003040u, 16 },  /* P2_DATA_REG: P2_0 level (strap, left as the bootloader set it) */
    { 0x50003046u, 16 },  /* P20_MODE_REG: P2_0 mode/pull, read only */
};
#define DUMP_NREGS (sizeof(dump_regs) / sizeof(dump_regs[0]))

static const uint32_t region_size[APP_DUMP_NREGIONS] = {
    APP_DUMP_FLASH_SIZE,
    APP_DUMP_ROM_SIZE,
#if APP_DUMP_WITH_OTP
    APP_DUMP_OTP_SIZE,
#else
    0u,
#endif
    DUMP_NREGS * APP_DUMP_REG_REC,
};

static app_dump_req_t dreq    __SECTION_ZERO("retention_mem_area0");
static uint32_t       dpos    __SECTION_ZERO("retention_mem_area0"); /* bytes sent */
static uint8_t        dstatus __SECTION_ZERO("retention_mem_area0");
static uint8_t        dpend   __SECTION_ZERO("retention_mem_area0"); /* something to send */

uint8_t app_dump_request(const uint8_t *buf, uint16_t len)
{
    dstatus = app_dump_parse(buf, len, region_size, &dreq);
    dpos = 0;
    dpend = 1;
    return dstatus;
}

bool app_dump_more(void)
{
    return dpend != 0;
}

void app_dump_cancel(void)
{
    dpend = 0;
}

static void put_u32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

static uint8_t read_flash(uint32_t off, uint8_t *dst, uint16_t n)
{
    uint16_t got = 0;
    int8_t rc;

    /* the SUOTA receiver owns the flash while a session is open */
    if (suota_guard_session_open() || flash_fw_suota_active())
        return APP_DUMP_BUSY;
    app_flash_open();
    rc = spi_flash_read_data(dst, off, n, &got);
    app_flash_close();
    return (rc == SPI_FLASH_ERR_OK && got == n) ? APP_DUMP_OK : APP_DUMP_READ_ERR;
}

static void read_words(uint32_t base, uint32_t off, uint8_t *dst, uint16_t n)
{
    /* aligned 32-bit loads only */
    uint32_t a = (base + off) & ~3u, skip = (base + off) & 3u;
    uint16_t done = 0;

    while (done < n) {
        uint32_t w = *(volatile const uint32_t *)a;
        for (; skip < 4u && done < n; skip++)
            dst[done++] = (uint8_t)(w >> (8u * skip));
        skip = 0;
        a += 4u;
    }
}

#if APP_DUMP_WITH_OTP
static void read_otp(uint32_t off, uint8_t *dst, uint16_t n)
{
    /* system_init() sequence: controller reset + clock on (standby), manual read mode,
     * memory-mapped reads, back to standby and clock off. No program mode is used. */
    GLOBAL_INT_DISABLE();
    hw_otpc_init();
    hw_otpc_manual_read_on(false);
    read_words(APP_DUMP_OTP_BASE, off, dst, n);
    hw_otpc_disable();
    GLOBAL_INT_RESTORE();
}
#endif

static void read_regs(uint32_t off, uint8_t *dst, uint16_t n)
{
    uint16_t i;
    for (i = 0; i < n; i++, off++) {
        const dump_reg_t *r = &dump_regs[off / APP_DUMP_REG_REC];
        uint8_t rec[APP_DUMP_REG_REC];
        uint16_t v = (r->width == 8u) ? *(volatile const uint8_t *)r->addr
                                      : *(volatile const uint16_t *)r->addr;
        put_u32(rec, r->addr);
        rec[4] = (uint8_t)v;
        rec[5] = (uint8_t)(v >> 8);
        dst[i] = rec[off % APP_DUMP_REG_REC];
    }
}

uint16_t app_dump_next(uint8_t *out, uint16_t cap)
{
    uint32_t off = dreq.offset + dpos;
    uint16_t n;
    uint8_t st = dstatus;

    if (!dpend || cap < APP_DUMP_HDR_LEN)
        return 0;
    wdg_reload(WATCHDOG_DEFAULT_PERIOD);
    n = (st == APP_DUMP_OK) ? app_dump_chunk_len(dreq.length - dpos, cap) : 0u;
    if (st == APP_DUMP_OK && n == 0u)
        st = APP_DUMP_BAD_REQ;          /* cap too small to carry data */
    if (st == APP_DUMP_OK) {
        uint8_t *dst = &out[APP_DUMP_HDR_LEN];
        switch (dreq.region) {
        case APP_DUMP_FLASH:
            st = read_flash(off, dst, n);
            break;
        case APP_DUMP_ROM:
            read_words(APP_DUMP_ROM_BASE, off, dst, n);
            break;
#if APP_DUMP_WITH_OTP
        case APP_DUMP_OTP:
            read_otp(off, dst, n);
            break;
#endif
        case APP_DUMP_REGS:
            read_regs(off, dst, n);
            break;
        default:
            st = APP_DUMP_BAD_REGION;   /* not reachable: app_dump_parse() checked it */
            break;
        }
    }
    out[0] = st;
    put_u32(&out[1], off);
    if (st != APP_DUMP_OK) {
        dstatus = st;
        dpend = 0;                      /* an error is reported once, without data */
        return APP_DUMP_HDR_LEN;
    }
    dpos += n;
    if (dpos >= dreq.length)
        dpend = 0;
    return (uint16_t)(APP_DUMP_HDR_LEN + n);
}

#endif /* APP_DIAG_DUMP */
