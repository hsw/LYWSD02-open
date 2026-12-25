/* Flash firewall, DA14585 glue. See flash_fw.h and flash_fw_logic.h.
 *
 * Wrapped (fw/Makefile FLASH_WRAP must list exactly the __wrap_ functions below):
 *   erase:    spi_flash_page_erase, spi_flash_block_erase, spi_flash_block_erase_no_wait
 *   program:  spi_flash_page_program, spi_flash_page_program_buffer, spi_flash_write_data,
 *             spi_flash_write_data_buffer, spi_flash_page_fill, spi_flash_fill
 *             (+ the _dma variants when CFG_SPI_DMA_SUPPORT is defined)
 *   refused:  spi_flash_chip_erase, spi_flash_chip_erase_forced, spi_flash_write_status_reg,
 *             spi_flash_write_status_config_reg, spi_flash_set_power_mode,
 *             spi_flash_set_write_enable, spi_flash_write_enable_volatile
 *   protect:  spi_flash_configure_memory_protection: "no protection" is answered with OK and
 *             does nothing, any other value is refused
 *   size:     spi_flash_configure_env, spi_flash_auto_detect, spi_flash_enable,
 *             spi_flash_enable_with_autodetect: the driver's chip_size is always
 *             FFW_CHIP_SIZE (0x80000). Auto-detection may know a smaller part, or fail
 *             with -2 and leave chip_size at 0; the driver clamps reads with
 *             chip_size - address, which underflows for an address above chip_size.
 *   reads:    spi_flash_read_data, spi_flash_read_data_buffer (+ _dma): refused unless
 *             address + size <= 0x80000 (same underflow), counted as FFW_OP_READ.
 * Not wrapped (they do not change the array): JEDEC/REMS/unique-ID reads, status
 * read, power-down / release, write-disable, is_empty checks. */
#include <stdint.h>
#include <string.h>

#include "rwip_config.h"
#include "spi_flash.h"
#include "spi.h"

#include "flash_fw.h"
#include "flash_fw_logic.h"

#define FFW_PAGE 256u

static ffw_state_t ffw          __SECTION_ZERO("retention_mem_area0");
static uint16_t    ffw_refused  __SECTION_ZERO("retention_mem_area0");
static uint32_t    ffw_last_addr_p1 __SECTION_ZERO("retention_mem_area0"); /* addr + 1, 0 none */
static uint8_t     ffw_last_op  __SECTION_ZERO("retention_mem_area0");

#define FFW_CHIP_SIZE BG_FLASH_SIZE     /* 512 KB, the only size the driver may use */

/* The original driver functions (GNU ld --wrap) and our replacements, both with the type the
 * driver header declares: a wrapper below that differs in a parameter does not compile. The
 * widths matter: the read, write and fill sizes are 32 bits, those of one page are 16. */
#define WRAPPED(fn)                         \
    __typeof__(spi_flash_##fn) __real_spi_flash_##fn; \
    __typeof__(spi_flash_##fn) __wrap_spi_flash_##fn

WRAPPED(configure_env);
WRAPPED(auto_detect);
WRAPPED(enable);
WRAPPED(enable_with_autodetect);
WRAPPED(read_data);
WRAPPED(read_data_buffer);
WRAPPED(page_erase);
WRAPPED(block_erase);
WRAPPED(block_erase_no_wait);
WRAPPED(page_program);
WRAPPED(page_program_buffer);
WRAPPED(write_data);
WRAPPED(write_data_buffer);
WRAPPED(page_fill);
WRAPPED(fill);
WRAPPED(chip_erase);
WRAPPED(chip_erase_forced);
WRAPPED(write_status_reg);
WRAPPED(write_status_config_reg);
WRAPPED(configure_memory_protection);
WRAPPED(set_power_mode);
WRAPPED(set_write_enable);
WRAPPED(write_enable_volatile);
#if defined (CFG_SPI_DMA_SUPPORT)
WRAPPED(read_data_dma);
WRAPPED(page_program_dma);
WRAPPED(write_data_dma);
#endif

/* With this option the driver would write the status register: inside spi_flash_enable*(),
 * where --wrap does not reach, and the wrapper below would report a success that is none. */
#if defined (CFG_SPI_FLASH_MEM_PROTECT_USING_STATUS_REG1)
#error "CFG_SPI_FLASH_MEM_PROTECT_USING_STATUS_REG1 bypasses the flash firewall"
#endif

/* ---- state ---------------------------------------------------------------------------- */

void flash_fw_set_layout(const bg_layout_t *l, uint8_t own_plus1)
{
    if (own_plus1 != 1u && own_plus1 != 2u) {
        ffw.layout_ok = false;
        return;
    }
    ffw.layout = *l;
    ffw.own = (uint8_t)(own_plus1 - 1u);
    ffw.layout_ok = true;
}

bool flash_fw_suota_begin(uint8_t target_plus1)
{
    uint32_t lo, hi;
    uint8_t t = (uint8_t)(target_plus1 - 1u);

    ffw.suota = false;
    ffw.win_lo = ffw.win_hi = 0;
    if (!ffw.layout_ok || (target_plus1 != 1u && target_plus1 != 2u) ||
        !ffw_suota_window(&ffw.layout, t, &lo, &hi))
        return false;
    ffw.target = t;
    ffw.win_lo = lo;
    ffw.win_hi = hi;
    ffw.suota = true;
    return true;
}

void flash_fw_suota_end(void)
{
    ffw.suota = false;
    ffw.win_lo = ffw.win_hi = 0;
}

bool flash_fw_suota_active(void)
{
    return ffw.suota;
}

void flash_fw_suota_window(uint32_t *lo, uint32_t *hi)
{
    *lo = ffw.win_lo;
    *hi = ffw.win_hi;
}

uint16_t flash_fw_refused(void)
{
    return ffw_refused;
}

uint32_t flash_fw_last_addr(void)
{
    return ffw_last_addr_p1 ? ffw_last_addr_p1 - 1u : 0xFFFFFFFFu;
}

uint8_t flash_fw_last_op(void)
{
    return ffw_last_op;
}

/* ---- checks --------------------------------------------------------------------------- */

static int8_t refuse(ffw_op_t op, uint32_t addr)
{
    if (ffw_refused != 0xFFFFu)
        ffw_refused++;
    ffw_last_addr_p1 = addr + 1u;
    ffw_last_op = (uint8_t)op;
    return SPI_FLASH_ERR_PROTECTED;
}

/* Programs: the nominal range, and for a single page program that crosses a page
 * boundary also the page it wraps around in (the flash wraps within the page). For a
 * single-byte program outside a SUOTA session the current byte is read first (boot-guard
 * bit-clear rule). Returns FFW_ALLOW / FFW_NOOP / FFW_DENY. */
static ffw_verdict_t check_program(const uint8_t *data, uint32_t addr, uint32_t size,
                                   bool page_op)
{
    uint8_t cur = 0xFFu, newval = 0xFFu;
    ffw_verdict_t v;

    if (size == 1u && !ffw.suota) {
        uint32_t got = 0;
        if (data == NULL ||
            spi_flash_read_data(&cur, addr, 1, &got) != SPI_FLASH_ERR_OK || got != 1u)
            return FFW_DENY;
        newval = data[0];
    }
    v = ffw_check(&ffw, FFW_OP_PROGRAM, addr, size, cur, newval);
    if (v == FFW_ALLOW && page_op && ((addr % FFW_PAGE) + size) > FFW_PAGE)
        v = ffw_check(&ffw, FFW_OP_PROGRAM, addr - (addr % FFW_PAGE), FFW_PAGE, cur, newval);
    return v;
}

static ffw_verdict_t check_erase(uint32_t addr, uint32_t size)
{
    if (size == 0u)
        return FFW_DENY;
    return ffw_check(&ffw, FFW_OP_ERASE, addr & ~(size - 1u), size, 0, 0);
}

/* ---- wrappers: erase ------------------------------------------------------------------- */

int8_t __wrap_spi_flash_page_erase(uint32_t page_address)
{
    if (check_erase(page_address, FFW_PAGE) != FFW_ALLOW)
        return refuse(FFW_OP_ERASE, page_address);
    return __real_spi_flash_page_erase(page_address);
}

int8_t __wrap_spi_flash_block_erase(uint32_t address, spi_flash_op_t erase_op)
{
    if (check_erase(address, ffw_erase_size((uint8_t)erase_op)) != FFW_ALLOW)
        return refuse(FFW_OP_ERASE, address);
    return __real_spi_flash_block_erase(address, erase_op);
}

/* Waits all the same. The one caller, the SUOTA receiver, would poll the flash and run the
 * kernel's scheduler meanwhile, in the middle of its block handler. A disconnect handled
 * there closes the session: the flash is busy and does not take the power-down command, which
 * nobody repeats, and the receiver goes on with base address 0. With the erase done, its
 * first look at the status finds the flash ready and the scheduler is not run. An erase that
 * never ends does not get that far: the driver gives up after 2,000,000 status reads, 8 s of
 * SPI clocks alone, and the watchdog, which nothing feeds here, resets the chip after 2 s. */
int8_t __wrap_spi_flash_block_erase_no_wait(uint32_t address, spi_flash_op_t erase_op)
{
    return __wrap_spi_flash_block_erase(address, erase_op);
}

/* ---- wrappers: program ----------------------------------------------------------------- */

/* `actual`: uint32_t * of the caller, or NULL for a page operation, which has none */
#define PROGRAM_GATE(data, addr, size, page_op, actual)            \
    do {                                                            \
        uint32_t *const actual_ = (actual);                         \
        ffw_verdict_t v_ = check_program((data), (addr), (size), (page_op)); \
        if (v_ != FFW_ALLOW && actual_ != NULL)                     \
            *actual_ = 0;                                           \
        if (v_ == FFW_NOOP)                                         \
            return SPI_FLASH_ERR_OK;                                \
        if (v_ != FFW_ALLOW)                                        \
            return refuse(FFW_OP_PROGRAM, (addr));                  \
    } while (0)

int8_t __wrap_spi_flash_page_program(uint8_t *wr_data_ptr, uint32_t address, uint16_t size)
{
    PROGRAM_GATE(wr_data_ptr, address, size, true, NULL);
    return __real_spi_flash_page_program(wr_data_ptr, address, size);
}

int8_t __wrap_spi_flash_page_program_buffer(uint8_t *wr_data_ptr, uint32_t address,
                                            uint16_t size)
{
    PROGRAM_GATE(wr_data_ptr, address, size, true, NULL);
    return __real_spi_flash_page_program_buffer(wr_data_ptr, address, size);
}

int8_t __wrap_spi_flash_write_data(uint8_t *wr_data_ptr, uint32_t address, uint32_t size,
                                   uint32_t *actual_size)
{
    PROGRAM_GATE(wr_data_ptr, address, size, false, actual_size);
    return __real_spi_flash_write_data(wr_data_ptr, address, size, actual_size);
}

int8_t __wrap_spi_flash_write_data_buffer(uint8_t *wr_data_ptr, uint32_t address,
                                          uint32_t size, uint32_t *actual_size)
{
    PROGRAM_GATE(wr_data_ptr, address, size, false, actual_size);
    return __real_spi_flash_write_data_buffer(wr_data_ptr, address, size, actual_size);
}

int8_t __wrap_spi_flash_page_fill(uint8_t value, uint32_t address, uint16_t size)
{
    PROGRAM_GATE(&value, address, size, true, NULL);
    return __real_spi_flash_page_fill(value, address, size);
}

int8_t __wrap_spi_flash_fill(uint8_t value, uint32_t address, uint32_t size,
                             uint32_t *actual_size)
{
    PROGRAM_GATE(&value, address, size, false, actual_size);
    return __real_spi_flash_fill(value, address, size, actual_size);
}

#if defined (CFG_SPI_DMA_SUPPORT)
int8_t __wrap_spi_flash_page_program_dma(uint8_t *wr_data_ptr, uint32_t address,
                                         uint16_t size)
{
    PROGRAM_GATE(wr_data_ptr, address, size, true, NULL);
    return __real_spi_flash_page_program_dma(wr_data_ptr, address, size);
}

int8_t __wrap_spi_flash_write_data_dma(uint8_t *wr_data_ptr, uint32_t address,
                                       uint32_t size, uint32_t *actual_size)
{
    PROGRAM_GATE(wr_data_ptr, address, size, false, actual_size);
    return __real_spi_flash_write_data_dma(wr_data_ptr, address, size, actual_size);
}
#endif

/* ---- wrappers: chip size and reads ------------------------------------------------------ */

static void force_chip_size(void)
{
    static const spi_flash_cfg_t cfg = { .chip_size = FFW_CHIP_SIZE };
    __real_spi_flash_configure_env(&cfg);
}

void __wrap_spi_flash_configure_env(const spi_flash_cfg_t *spi_flash_cfg)
{
    (void)spi_flash_cfg;    /* dev_index / jedec_id are not used by the driver */
    force_chip_size();
}

int8_t __wrap_spi_flash_auto_detect(uint8_t *dev_id)
{
    /* the SUOTA receiver calls this (app_spi_flash_init); keep 512 KB whatever it finds
     * and whatever it returns (-1, -2 = JEDEC read 0 / 0xFFFFFFFF, -4 = unknown part) */
    int8_t rc = __real_spi_flash_auto_detect(dev_id);
    force_chip_size();
    return rc;
}

int8_t __wrap_spi_flash_enable(const spi_cfg_t *spi_cfg, const spi_flash_cfg_t *spi_flash_cfg)
{
    int8_t rc = __real_spi_flash_enable(spi_cfg, spi_flash_cfg);
    force_chip_size();
    return rc;
}

int8_t __wrap_spi_flash_enable_with_autodetect(const spi_cfg_t *spi_cfg, uint8_t *dev_id)
{
    int8_t rc = __real_spi_flash_enable_with_autodetect(spi_cfg, dev_id);
    force_chip_size();
    return rc;
}

static bool read_ok(uint32_t address, uint32_t size)
{
    return address < FFW_CHIP_SIZE && size <= FFW_CHIP_SIZE - address;
}

int8_t __wrap_spi_flash_read_data(uint8_t *rd_data_ptr, uint32_t address, uint32_t size,
                                  uint32_t *actual_size)
{
    if (!read_ok(address, size)) {
        *actual_size = 0;
        return refuse(FFW_OP_READ, address);
    }
    return __real_spi_flash_read_data(rd_data_ptr, address, size, actual_size);
}

int8_t __wrap_spi_flash_read_data_buffer(uint8_t *rd_data_ptr, uint32_t address,
                                         uint32_t size, uint32_t *actual_size)
{
    if (!read_ok(address, size)) {
        *actual_size = 0;
        return refuse(FFW_OP_READ, address);
    }
    return __real_spi_flash_read_data_buffer(rd_data_ptr, address, size, actual_size);
}

#if defined (CFG_SPI_DMA_SUPPORT)
int8_t __wrap_spi_flash_read_data_dma(uint8_t *rd_data_ptr, uint32_t address,
                                      uint32_t size, uint32_t *actual_size)
{
    if (!read_ok(address, size)) {
        *actual_size = 0;
        return refuse(FFW_OP_READ, address);
    }
    return __real_spi_flash_read_data_dma(rd_data_ptr, address, size, actual_size);
}
#endif

/* ---- wrappers: refused ------------------------------------------------------------------ */

int8_t __wrap_spi_flash_chip_erase(void)
{
    return refuse(FFW_OP_CHIP_ERASE, 0);
}

int8_t __wrap_spi_flash_chip_erase_forced(void)
{
    return refuse(FFW_OP_CHIP_ERASE, 0);
}

int8_t __wrap_spi_flash_write_status_reg(uint8_t data)
{
    (void)data;
    return refuse(FFW_OP_REG_WRITE, 0);
}

int8_t __wrap_spi_flash_write_status_config_reg(uint32_t data)
{
    (void)data;
    return refuse(FFW_OP_REG_WRITE, 0);
}

/* The SUOTA receiver asks for "no protection" with every block. The real function does nothing
 * then (without the option refused above), and a refusal would only fill the counters. */
int8_t __wrap_spi_flash_configure_memory_protection(uint8_t data)
{
    if (data == SPI_FLASH_MEM_PROT_NONE)
        return SPI_FLASH_ERR_OK;
    return refuse(FFW_OP_REG_WRITE, 0);
}

int8_t __wrap_spi_flash_set_power_mode(uint8_t data)
{
    (void)data;
    return refuse(FFW_OP_REG_WRITE, 0);
}

int8_t __wrap_spi_flash_set_write_enable(void)
{
    return refuse(FFW_OP_WREN, 0);
}

int8_t __wrap_spi_flash_write_enable_volatile(void)
{
    return refuse(FFW_OP_WREN, 0);
}
