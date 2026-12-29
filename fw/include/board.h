/* LYWSD02 (DA14585 variant) board pin map — extracted from stock firmware 1.1.2_0097
 * (its pad setup), see docs/hardware.md "Pins". */
#ifndef BOARD_H
#define BOARD_H

/* port, pin pairs (DA14585: P0_x, P1_x, P2_x) */
#define BOARD_FLASH_CLK_PORT   0
#define BOARD_FLASH_CLK_PIN    0
#define BOARD_FLASH_CS_PORT    0
#define BOARD_FLASH_CS_PIN     3
#define BOARD_FLASH_MISO_PORT  0
#define BOARD_FLASH_MISO_PIN   5
#define BOARD_FLASH_MOSI_PORT  0
#define BOARD_FLASH_MOSI_PIN   6
#define BOARD_FLASH_PWR_PORT   2   /* P2_0: role uncertain (stock reads it as a factory-test
                                       strap with the pull-down on); never configured or
                                       driven by our firmware, see user_periph_setup.c */
#define BOARD_FLASH_PWR_PIN    0

#define BOARD_UART_TX_PORT     0   /* UART2_TX debug log, no RX */
#define BOARD_UART_TX_PIN      4

/* Two I2C buses share the single DA14585 I2C block; firmware re-muxes pins per transaction.
 * RTC bus  (addr 0x51): P1_2 SCL / P1_3 SDA
 * Sensor bus (addr 0x70): P0_1 SCL / P0_2 SDA, sensor power P2_1 (driven HIGH) */
#define BOARD_I2C_RTC_SCL_PORT     1
#define BOARD_I2C_RTC_SCL_PIN      2
#define BOARD_I2C_RTC_SDA_PORT     1
#define BOARD_I2C_RTC_SDA_PIN      3
#define BOARD_I2C_SENS_SCL_PORT    0
#define BOARD_I2C_SENS_SCL_PIN     1
#define BOARD_I2C_SENS_SDA_PORT    0
#define BOARD_I2C_SENS_SDA_PIN     2
#define BOARD_SENS_PWR_PORT        2   /* SHTC3 supply/enable, HIGH before measuring (inferred) */
#define BOARD_SENS_PWR_PIN         1
/* deprecated aliases (RTC bus) */
#define BOARD_I2C_SCL_PORT     BOARD_I2C_RTC_SCL_PORT
#define BOARD_I2C_SCL_PIN      BOARD_I2C_RTC_SCL_PIN
#define BOARD_I2C_SDA_PORT     BOARD_I2C_RTC_SDA_PORT
#define BOARD_I2C_SDA_PIN      BOARD_I2C_RTC_SDA_PIN

/* segment e-ink (panel type 0 "WF"): bit-banged 3-wire SPI, 9-bit words (D/C bit first),
 * see docs/eink-controller.md. Types 1, 2 and 3 use the same roles; type 6 "A1" has its own
 * below. */
#define BOARD_EINK_CS_PORT     1
#define BOARD_EINK_CS_PIN      0
#define BOARD_EINK_BS_PORT     1   /* P1_1: held HIGH at every reset (strap/enable), never low */
#define BOARD_EINK_BS_PIN      1
#define BOARD_EINK_RST_PORT    2
#define BOARD_EINK_RST_PIN     2
#define BOARD_EINK_SDA_PORT    2
#define BOARD_EINK_SDA_PIN     3
#define BOARD_EINK_SCL_PORT    2
#define BOARD_EINK_SCL_PIN     4
#define BOARD_EINK_BUSY_PORT   0   /* P0_7: input, low = busy; stock reads it on type 6 only,
                                    * our driver on types 0, 1 and 6 */
#define BOARD_EINK_BUSY_PIN    7
/* panel type 6 "A1": the same pads in other roles (BUSY the same); SCL idles high */
#define BOARD_EINK_A1_CS_PORT  2
#define BOARD_EINK_A1_CS_PIN   2
#define BOARD_EINK_A1_SDA_PORT 1
#define BOARD_EINK_A1_SDA_PIN  0
#define BOARD_EINK_A1_SCL_PORT 1
#define BOARD_EINK_A1_SCL_PIN  1
#define BOARD_EINK_A1_RST_PORT 2
#define BOARD_EINK_A1_RST_PIN  4
#define BOARD_EINK_A1_NC_PORT  2   /* P2_3: not used by this panel, held low */
#define BOARD_EINK_A1_NC_PIN   3
/* deprecated aliases kept for in-flight code */
#define BOARD_EINK_DCBUSY_PORT BOARD_EINK_BS_PORT
#define BOARD_EINK_DCBUSY_PIN  BOARD_EINK_BS_PIN
#define BOARD_EINK_AUX_PORT    BOARD_EINK_BUSY_PORT
#define BOARD_EINK_AUX_PIN     BOARD_EINK_BUSY_PIN

#define BOARD_I2C_ADDR_SHTC3   0x70
#define BOARD_I2C_ADDR_BM8563  0x51

#endif
