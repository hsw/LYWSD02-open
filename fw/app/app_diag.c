/* Diagnostics, see app_diag.h. */
#include <stdint.h>
#include <string.h>

#include "rwip_config.h"
#include "arch_console.h"
#include "datasheet.h"
#include "spi.h"
#include "spi_flash.h"
#include "co_bt.h"

#include "app_diag.h"
#include "app_logic.h"
#include "flash_fw.h"
#include "recovery.h"
#include "lywsd02_app.h"

#define POR_TIMER_RESET_VAL   0x18u

/* Survives watchdog/SW resets: RAM stays powered and the section is NOLOAD. SDK
 * 6.0.12's linker script puts it inside the startup zero table (__ret_data_start__ at
 * RET_DATA_UNINIT), so it is cleared by Reset_Handler, and at RET_MEM_BASE
 * (0x07FD4xxx), inside the RAM the SDK 6.0.12 secondary bootloader runs from
 * (bootloader_585.sct ER_2 0x07FD4000-0x07FD7FFF) on every reset. fw/sdk-edits/03
 * takes it out of the zero table (6.0.24 layout) and moves it below the stack, under
 * 0x07FD4000; tools/check_ram_layout.py fails the build otherwise. Random after
 * power-on, hence the inverted copy. */
static uint32_t diag_mark[2]  __attribute__((section("retention_mem_area_uninit")));

static uint32_t diag_jedec     __SECTION_ZERO("retention_mem_area0");
static uint16_t diag_batt_mv   __SECTION_ZERO("retention_mem_area0");
/* production = DEV_DEBUG off: faults and watchdog expiry reset the chip (NMI handler),
 * instead of halting at a breakpoint as in the SDK development mode */
#if defined (LYWSD02_DEV_DEBUG) && !DEVELOPMENT_DEBUG
#error "LYWSD02_DEV_DEBUG set but DEVELOPMENT_DEBUG off"
#endif
#if !defined (LYWSD02_DEV_DEBUG) && DEVELOPMENT_DEBUG
#error "production build with DEVELOPMENT_DEBUG on"
#endif
/* every RAM block retained in extended sleep (config/da1458x_config_advanced.h) */
#if !defined (CFG_CUSTOM_SCATTER_FILE) || !defined (CFG_RETAIN_RAM_1_BLOCK) || \
    !defined (CFG_RETAIN_RAM_2_BLOCK) || !defined (CFG_RETAIN_RAM_3_BLOCK)
#error "all RAM blocks must be retained (CFG_CUSTOM_SCATTER_FILE + CFG_RETAIN_RAM_1/2/3_BLOCK)"
#endif

static uint8_t  diag_rtc_vl    __SECTION_ZERO("retention_mem_area0");
static uint8_t  diag_reset     __SECTION_ZERO("retention_mem_area0");
static uint8_t  diag_por       __SECTION_ZERO("retention_mem_area0"); /* POR_TIMER_REG == 0x18 */
static uint8_t  diag_booted    __SECTION_ZERO("retention_mem_area0");
static uint8_t  flash_down     __SECTION_ZERO("retention_mem_area0"); /* 0xB9 sent, no 0xAB since */
static uint16_t diag_por_val   __SECTION_ZERO("retention_mem_area0"); /* POR_TIMER_REG at boot */
static uint8_t  diag_hw[APP_HWCFG_LEN] __SECTION_ZERO("retention_mem_area0");
static uint8_t  diag_hw_ok     __SECTION_ZERO("retention_mem_area0");
static uint8_t  diag_display   __SECTION_ZERO("retention_mem_area0");
static uint8_t  diag_progress  __SECTION_ZERO("retention_mem_area0");
/* e-ink refresh-wait outcomes (APP_EINK_WAIT_*). Plain .bss, not retention_mem_area0:
 * every RAM block is retained in extended sleep (checked above), RET_DATA is nearly full
 * in the EINK_TEST image, and the startup code zeroes .bss at every reset exactly as it
 * zeroes retention_mem_area0, so these behave like the firewall counters (DIAG 12..18):
 * zero after any reset, cold or warm. */
static uint16_t diag_eink_wait[APP_EINK_WAIT_KINDS];

static void mark_set(uint32_t m)
{
    diag_mark[0] = m;
    diag_mark[1] = ~m;
}

/* tRES1 (release from deep power-down until the next command) is 3..35 us on common
 * SPI NOR parts: >= ~60 us at the 16 MHz maximum CPU clock. No timer needed. */
static void flash_release_delay(void)
{
    volatile uint32_t n = 200u;
    while (n--) {
    }
}

static void flash_wake(void)
{
    spi_enable();     /* SPI clock may be gated (spi_release() at the end of SUOTA) */
    spi_flash_release_from_power_down();
    flash_release_delay();
    flash_down = 0;
}

uint32_t app_flash_open(void)
{
    static const spi_flash_cfg_t size_cfg = { .chip_size = APP_FLASH_SIZE };
    uint32_t id = 0;

    flash_wake();
    spi_flash_configure_env(&size_cfg);
    if (spi_flash_read_jedec_id(&id) != SPI_FLASH_ERR_OK)
        id = 0;
    return id & 0xFFFFFFu;
}

void app_flash_close(void)
{
#if APP_FLASH_USE_DEEP_PD
    if (flash_down)
        return;      /* a status read of a sleeping flash would see a floating MISO */
    if (spi_flash_power_down() == SPI_FLASH_ERR_OK)
        flash_down = 1;
#endif
}

void app_flash_wake_for_reset(void)
{
    /* the SPI block is in the peripheral power domain; if it is off there is nothing
     * to drive the bus with */
    if ((GetWord16(SYS_STAT_REG) & PER_IS_UP) == 0)
        return;
    flash_wake();
}

/* The BD address as stock derives it (app_bdaddr_from_flash_uid): system_init() has
 * just copied the OTP address into dev_bdaddr; when that is blank (this unit), and only
 * then, take it from the flash unique ID. Runs before ble_init(), which reads the address
 * through nvds_get(). dev_bdaddr is retained, so this is needed once per boot. */
static void bdaddr_from_flash_uid(void)
{
    extern struct bd_addr dev_bdaddr;
    static const uint8_t zero[6] = { 0 };
    uint64_t uid = 0;
    uint8_t addr[6];

    if (diag_jedec == 0u || memcmp(&dev_bdaddr, zero, sizeof zero) != 0)
        return;
    if (spi_flash_read_unique_id(&uid) != SPI_FLASH_ERR_OK)
        return;
    if (app_bdaddr_from_flash_uid(uid, addr)) {
        uint8_t i;
        for (i = 0; i < sizeof addr; i++)
            dev_bdaddr.addr[i] = addr[i];
    }
}

void app_diag_early(void)
{
    uint16_t por = GetWord16(POR_TIMER_REG);

    diag_por_val = por;
    diag_reset = app_reset_cause(por, diag_mark[0], diag_mark[1]);
    recovery_crash_boot(diag_reset);    /* crash counter, before the mark changes */
    diag_por = (por == POR_TIMER_RESET_VAL) ? 1u : 0u;
    diag_booted = 1;
    /* POR_TIMER_REG returns to its reset value (0x18) only on a power-on reset; the POR
     * pin function is not used on this board, so the value is otherwise unused (the SDK
     * documents this use in arch_system.c reset_indication). */
    SetWord16(POR_TIMER_REG, 0x19);
    mark_set(APP_RESET_MARK_RUN);

    flash_down = 0;     /* unknown after a reset: always send the release first */
    diag_jedec = app_flash_open();
    bdaddr_from_flash_uid();
    app_flash_close();
    diag_progress |= APP_PROG_EARLY_GUARD;
}

void app_diag_report(void)
{
#if defined (CFG_PRINTF)
    static const char *const names[] = { "unknown", "power-on", "watchdog/fault", "software" };

    arch_printf("reset: %s (por_timer 0x%02x)\r\n", names[diag_reset & 3u], diag_por_val);
    arch_printf("flash: jedec %02x %02x %02x, %lu KB\r\n",
                (unsigned)(diag_jedec >> 16) & 0xFFu, (unsigned)(diag_jedec >> 8) & 0xFFu,
                (unsigned)diag_jedec & 0xFFu,
                (unsigned long)(app_flash_size_from_jedec(diag_jedec) / 1024u));
    arch_printf("hwcfg: %s %02x %02x, panel type %d\r\n", diag_hw_ok ? "ok" : "UNREADABLE",
                diag_hw[0], diag_hw[1], app_diag_panel_type());
#endif
}

uint8_t app_diag_read_hwcfg(void)
{
    uint16_t got = 0;
    bool ok;

    memset(diag_hw, 0xFF, sizeof(diag_hw));
    app_flash_open();
    ok = spi_flash_read_data(diag_hw, APP_HWCFG_ADDR, APP_HWCFG_LEN, &got) == SPI_FLASH_ERR_OK &&
         got == APP_HWCFG_LEN;
    app_flash_close();
    diag_hw_ok = ok ? 1u : 0u;
    if (!ok)
        memset(diag_hw, 0xFF, sizeof(diag_hw));
    return app_hwcfg_display(ok, diag_hw);
}

uint8_t app_diag_panel_type(void)
{
    return (uint8_t)(diag_hw[1] >> 4);
}

void app_diag_set_display(uint8_t state)
{
    diag_display = state;
}

void app_diag_progress(uint8_t flag)
{
    if ((diag_progress & flag) == flag)
        return;
    diag_progress |= flag;
    /* refresh the DIAG / BOOT_STATUS values at once (no-op before the database exists),
     * so a boot that stalls after a step still reports the steps it reached */
    app_gatt_update_boot_status();
}

uint8_t app_diag_progress_get(void)
{
    return diag_progress;
}

bool app_diag_power_on_reset(void)
{
    if (!diag_booted)
        return GetWord16(POR_TIMER_REG) == POR_TIMER_RESET_VAL;
    return diag_por != 0;
}

void app_diag_mark_sw_reset(void)
{
    mark_set(APP_RESET_MARK_SW);
}

void app_diag_mark_running(void)
{
    mark_set(APP_RESET_MARK_RUN);
}

void app_diag_prepare_reset(void)
{
    app_diag_mark_sw_reset();
    app_flash_wake_for_reset();
}

void app_diag_set_rtc_vl(uint8_t vl)
{
    diag_rtc_vl = vl;
}

void app_diag_set_batt_mv(uint16_t mv)
{
    diag_batt_mv = mv;
}

uint16_t app_diag_batt_mv(void)
{
    return diag_batt_mv;
}

void app_diag_eink_wait_end(uint8_t how)
{
    if (how < APP_EINK_WAIT_KINDS)
        diag_eink_wait[how] = app_count_sat16(diag_eink_wait[how]);
}

void app_diag_get(uint8_t out[APP_DIAG_LEN])
{
    app_diag_t d;

    d.jedec = diag_jedec;
    d.rtc_vl = diag_rtc_vl;
    d.reset_cause = diag_reset;
    d.batt_mv = diag_batt_mv;
    d.fw_refused = flash_fw_refused();
    d.fw_last_addr = flash_fw_last_addr();
    d.fw_last_op = flash_fw_last_op();
    d.hw0 = diag_hw[0];
    d.hw1 = diag_hw[1];
    d.display = diag_display;
    d.build = (uint8_t)(
#if APP_MINIMAL
        APP_BUILD_MINIMAL |
#endif
#if DEVELOPMENT_DEBUG
        APP_BUILD_DEV_DEBUG |
#endif
#if APP_FLASH_USE_DEEP_PD
        APP_BUILD_DEEP_PD |
#endif
#if defined (CFG_PRINTF)
        APP_BUILD_PRINTF |
#endif
#if APP_DIAG_DUMP
        APP_BUILD_DUMP |
#endif
#if defined (APP_RECOVERY_TEST) && APP_RECOVERY_TEST
        APP_BUILD_RECOVERY_TEST |
#endif
#if defined (APP_EINK_TEST) && APP_EINK_TEST
        APP_BUILD_EINK_TEST |
#endif
#if APP_SHOW_BATT_PCT
        APP_BUILD_BATT_PCT |
#endif
        0u);
    d.progress = diag_progress;
    d.rc_mode = recovery_mode();
    d.crash_count = recovery_crash_count();
    d.rc_flags = recovery_flags();
    d.crash_at_boot = recovery_crash_at_boot();
    d.eink_busy_end = diag_eink_wait[APP_EINK_WAIT_BUSY];
    d.eink_cap_end = diag_eink_wait[APP_EINK_WAIT_CAP];
    d.eink_not_armed = diag_eink_wait[APP_EINK_WAIT_NOT_ARMED];
    app_diag_encode(&d, out);
}
