/**
 * @file user_periph_setup.c
 *
 * LYWSD02-open: pad reservation/configuration and peripheral init.
 *
 * The SDK calls periph_init() at boot and after every wake-up from extended sleep, when
 * the peripheral power domain (GPIO mode and data registers included) has been off.
 * Pins that portable drivers configure at runtime through hal.h are restored
 * from the HAL shadow table by hal_da14585_restore_pads().
 *
 * The first periph_init() of a boot also runs the boot guard (app_boot_early): the
 * attempt is recorded before the kernel, the BLE stack and the application start, so
 * a fault or hang anywhere after this point counts as a failed boot.
 */
#include "user_periph_setup.h"
#include "datasheet.h"
#include "system_library.h"
#include "rwip_config.h"
#include "gpio.h"
#include "uart.h"
#include "syscntl.h"
#include "board.h"
#include "app_diag.h"
#include "boot_guard.h"
#if !APP_MINIMAL
#include "hal_da14585.h"
#endif

/* zeroed by the startup code at every reset; survives extended sleep */
static uint8_t early_done __SECTION_ZERO("retention_mem_area0");

#if DEVELOPMENT_DEBUG
/* With DEVELOPMENT_DEBUG the SDK GPIO driver BKPTs on any pin that is configured
 * without being reserved here, so reserve every pin of the board map. */
void GPIO_reservations(void)
{
#ifdef CFG_PRINTF_UART2
    RESERVE_GPIO(UART2_TX, UART2_TX_PORT, UART2_TX_PIN, PID_UART2_TX);
#endif
    RESERVE_GPIO(SPI_EN,  SPI_EN_PORT,  SPI_EN_PIN,  PID_SPI_EN);
    RESERVE_GPIO(SPI_CLK, SPI_CLK_PORT, SPI_CLK_PIN, PID_SPI_CLK);
    RESERVE_GPIO(SPI_DO,  SPI_DO_PORT,  SPI_DO_PIN,  PID_SPI_DO);
    RESERVE_GPIO(SPI_DI,  SPI_DI_PORT,  SPI_DI_PIN,  PID_SPI_DI);
    RESERVE_GPIO(FLASH_PWR, BOARD_FLASH_PWR_PORT, BOARD_FLASH_PWR_PIN, PID_GPIO);
#if !APP_MINIMAL
    /* two I2C buses, muxed to the single I2C block per transaction by the HAL */
    RESERVE_GPIO(I2C_RTC_SCL,  BOARD_I2C_RTC_SCL_PORT,  BOARD_I2C_RTC_SCL_PIN,  PID_I2C_SCL);
    RESERVE_GPIO(I2C_RTC_SDA,  BOARD_I2C_RTC_SDA_PORT,  BOARD_I2C_RTC_SDA_PIN,  PID_I2C_SDA);
    RESERVE_GPIO(I2C_SENS_SCL, BOARD_I2C_SENS_SCL_PORT, BOARD_I2C_SENS_SCL_PIN, PID_I2C_SCL);
    RESERVE_GPIO(I2C_SENS_SDA, BOARD_I2C_SENS_SDA_PORT, BOARD_I2C_SENS_SDA_PIN, PID_I2C_SDA);
    RESERVE_GPIO(SENS_PWR,     BOARD_SENS_PWR_PORT,     BOARD_SENS_PWR_PIN,     PID_GPIO);

    RESERVE_GPIO(EINK_CS,   BOARD_EINK_CS_PORT,   BOARD_EINK_CS_PIN,   PID_GPIO);
    RESERVE_GPIO(EINK_BS,   BOARD_EINK_BS_PORT,   BOARD_EINK_BS_PIN,   PID_GPIO);
    RESERVE_GPIO(EINK_RST,  BOARD_EINK_RST_PORT,  BOARD_EINK_RST_PIN,  PID_GPIO);
    RESERVE_GPIO(EINK_SDA,  BOARD_EINK_SDA_PORT,  BOARD_EINK_SDA_PIN,  PID_GPIO);
    RESERVE_GPIO(EINK_SCL,  BOARD_EINK_SCL_PORT,  BOARD_EINK_SCL_PIN,  PID_GPIO);
    RESERVE_GPIO(EINK_BUSY, BOARD_EINK_BUSY_PORT, BOARD_EINK_BUSY_PIN, PID_GPIO);
#endif
}
#endif // DEVELOPMENT_DEBUG

void set_pad_functions(void)
{
#ifdef CFG_PRINTF_UART2
    GPIO_ConfigurePin(UART2_TX_PORT, UART2_TX_PIN, OUTPUT, PID_UART2_TX, false);
#endif

    /* flash bus; CS idles high, which also keeps the chip from leaving deep power-down */
    GPIO_ConfigurePin(SPI_EN_PORT,  SPI_EN_PIN,  OUTPUT, PID_SPI_EN,  true);
    GPIO_ConfigurePin(SPI_CLK_PORT, SPI_CLK_PIN, OUTPUT, PID_SPI_CLK, false);
    GPIO_ConfigurePin(SPI_DO_PORT,  SPI_DO_PIN,  OUTPUT, PID_SPI_DO,  false);
    GPIO_ConfigurePin(SPI_DI_PORT,  SPI_DI_PIN,  INPUT,  PID_SPI_DI,  false);

    /* P2_0 (BOARD_FLASH_PWR, name kept from early notes) is never configured, pulled
     * or driven: it stays exactly as the boot ROM / secondary bootloader left it
     * (reset state: input with pull-down, P20_MODE_REG 0x0200). Stock samples it at
     * boot with the pull-down enabled as a factory-test strap (high = display test
     * mode 3); no evidence of
     * a power role. It is only read (P2_DATA_REG, P20_MODE_REG) by the DUMP
     * register region. */

#if !APP_MINIMAL
    /* I2C: RTC bus (P1_2/P1_3) and sensor bus (P0_1/P0_2) idle as plain GPIO
     * inputs; the HAL muxes one of them to the I2C block per transaction. */
    hal_da14585_i2c_release_all();

    /* Pins configured at runtime by drivers via hal.h (e-ink, sensor power
     * P2_1 once the HAL switched it on, ...). */
    hal_da14585_restore_pads();
#endif
    /* MINIMAL: every other pad stays in its reset state (input, pull-down) */
}

/* Once per boot, at the end of the first periph_init(): reset cause + JEDEC, then the
 * boot guard (layout, counters, rollback, immediate arm after a non-POR reset). Uses
 * registers and the SPI flash driver only (no kernel, heap or UART). */
static void app_boot_early(void)
{
    if (early_done)
        return;
    early_done = 1;
    app_diag_early();
    boot_guard_boot();
}

#ifdef CFG_PRINTF_UART2
/* debug log: 115200 8N1, no flow control */
static const uart_cfg_t log_uart = {
    .baud_rate         = UART_BAUDRATE_115200,
    .data_bits         = UART_DATABITS_8,
    .parity            = UART_PARITY_NONE,
    .stop_bits         = UART_STOPBITS_1,
    .auto_flow_control = UART_AFCE_DIS,
    .use_fifo          = UART_FIFO_EN,
    .tx_fifo_tr_lvl    = UART_TX_FIFO_LEVEL_0,
    .rx_fifo_tr_lvl    = UART_RX_FIFO_LEVEL_0,
    .intr_priority     = 2,
};
#endif

/* SPI master for the flash: mode 0, 8-bit words, 4 MHz */
static const spi_cfg_t flash_spi = {
    .spi_ms    = SPI_MS_MODE_MASTER,
    .spi_cp    = SPI_CP_MODE_0,
    .spi_wsz   = SPI_MODE_8BIT,
    .spi_speed = SPI_SPEED_MODE_4MHz,
    .spi_cs    = SPI_CS_0,
    .cs_pad    = { .port = SPI_EN_PORT, .pin = SPI_EN_PIN },
};

static const spi_flash_cfg_t flash_chip = {
    .chip_size = SPI_FLASH_DEV_SIZE,
};

void periph_init(void)
{
    /* the peripheral domain first: no block or pad register works before it is up */
    SetBits16(PMU_CTRL_REG, PERIPH_SLEEP, 0);
    while ((GetWord16(SYS_STAT_REG) & PER_IS_UP) == 0) {
    }
    SetBits16(CLK_16M_REG, XTAL16_BIAS_SH_ENABLE, 1);

    patch_func();       /* SDK: re-installs its patches of the ROM code */

#ifdef CFG_PRINTF_UART2
    uart_initialize(UART2, &log_uart);
#endif
    spi_flash_configure_env(&flash_chip);
    spi_initialize(&flash_spi);

    /* the pads hold their pre-sleep state until the latch opens, so set them up before */
    set_pad_functions();
    GPIO_set_pad_latch_en(true);

    app_boot_early();
}
