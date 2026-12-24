/* LYWSD02-open: board pins under the names the SDK expects, and the hooks it calls.
 * The pin map itself is include/board.h. */
#ifndef LYWSD02_PERIPH_SETUP_H
#define LYWSD02_PERIPH_SETUP_H

#include "arch.h"
#include "gpio.h"
#include "uart.h"
#include "spi.h"
#include "spi_flash.h"
#include "board.h"

/* debug log (arch_printf), TX only */
#define UART2_TX_PORT   ((GPIO_PORT)BOARD_UART_TX_PORT)
#define UART2_TX_PIN    ((GPIO_PIN)BOARD_UART_TX_PIN)

/* SPI NOR flash U4; the SDK SUOTA receiver uses these names too */
#define SPI_EN_PORT     ((GPIO_PORT)BOARD_FLASH_CS_PORT)
#define SPI_EN_PIN      ((GPIO_PIN)BOARD_FLASH_CS_PIN)
#define SPI_CLK_PORT    ((GPIO_PORT)BOARD_FLASH_CLK_PORT)
#define SPI_CLK_PIN     ((GPIO_PIN)BOARD_FLASH_CLK_PIN)
#define SPI_DO_PORT     ((GPIO_PORT)BOARD_FLASH_MOSI_PORT)
#define SPI_DO_PIN      ((GPIO_PIN)BOARD_FLASH_MOSI_PIN)
#define SPI_DI_PORT     ((GPIO_PORT)BOARD_FLASH_MISO_PORT)
#define SPI_DI_PIN      ((GPIO_PIN)BOARD_FLASH_MISO_PIN)

/* Size given to the flash driver on every wake; it only bounds the driver's address
 * checks. The part is most likely a 4-Mbit one that is missing from the SDK's JEDEC
 * table (the stock application uses data up to 0x5EFFF), in which case the SDK's
 * auto-detection leaves this value alone. The JEDEC ID is in DIAG. */
#define SPI_FLASH_DEV_SIZE  (512 * 1024)

/* The two I2C buses share one I2C block; hal/hal_da14585.c muxes them per transaction. */

#if DEVELOPMENT_DEBUG
void GPIO_reservations(void);
#endif
void set_pad_functions(void);
void periph_init(void);

#endif
