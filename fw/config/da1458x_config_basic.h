/* LYWSD02-open: basic build options read by the Dialog SDK 6.0.12 (DA14585 only).
 *
 * The file name and the CFG_* names are the SDK's interface; an option that is not
 * listed here is off. What each option does: UM-B-119, "SDK configuration". */
#ifndef LYWSD02_CONFIG_BASIC_H
#define LYWSD02_CONFIG_BASIC_H

#include "da1458x_stack_config.h"
#include "user_profiles_config.h"

/* The application runs on the DA14585 itself, as one BLE peripheral with one link. */
#define CFG_APP
#define CFG_MAX_CONNECTIONS     (1)

/* Watchdog on. A production image gets an NMI, whose handler resets the chip. */
#define CFG_WDOG

/* SDK development mode, `make DEV_DEBUG=1` only. It turns ASSERTs into BKPT, which locks
 * the clock up without a debugger, and stops on every pin that is configured but not
 * reserved in GPIO_reservations(). Never for an image that goes to the device. */
#ifdef LYWSD02_DEV_DEBUG
#define CFG_DEVELOPMENT_DEBUG
#endif

/* arch_printf log on UART2 (pins and speed: user_periph_setup.*). */
#ifndef LYWSD02_NO_PRINTF
#define CFG_PRINTF
#define CFG_PRINTF_UART2
#endif

/* The SPI NOR flash holds the two firmware banks; the SUOTA receiver writes to it. */
#define CFG_SPI_FLASH_ENABLE

#endif
