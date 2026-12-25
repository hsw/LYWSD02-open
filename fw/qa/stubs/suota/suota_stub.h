/* Minimal host stand-ins for the SDK declarations that the SDK SUOTA receiver
 * (sdk/app_modules/src/app_suotar/app_suotar.c, app_suotar_task.c) needs, so that the
 * receiver of our image can be fuzzed on the host. Values follow the SDK 6.0.24 headers
 * (suotar.h, suotar_task.h, spi_flash.h); the options of the receiver come from the
 * firmware's own fw/config/da1458x_config_advanced.h. Behaviour (flash model,
 * message delivery) lives in fuzz/fuzz_suota_rx.c. Not SDK code. */
#ifndef QA_SUOTA_STUB_H
#define QA_SUOTA_STUB_H

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

#include "da1458x_config_advanced.h"

#define BLE_SUOTA_RECEIVER   1
#define BLE_APP_PRESENT      1
#define BLE_APP_KEYBOARD     0
#define DEVELOPMENT_DEBUG    0
#ifndef CFG_SPI_FLASH_ENABLE
#define CFG_SPI_FLASH_ENABLE
#endif

#define __SECTION_ZERO(x)
#define __ALIGNED(n) __attribute__((aligned(n)))
#define __ARRAY_EMPTY
#define CALLBACK_ARGS_1(cb, arg1) {if (cb != NULL) cb(arg1);}

/* gpio.h / spi.h */
typedef int GPIO_PORT;
typedef int GPIO_PIN;
typedef int GPIO_PUPD;
typedef int GPIO_FUNCTION;
enum { INPUT = 0, OUTPUT = 0x300 };
enum { PID_SPI_EN = 1, PID_SPI_CLK, PID_SPI_DO, PID_SPI_DI, PID_I2C_SCL, PID_I2C_SDA };
void GPIO_ConfigurePin(GPIO_PORT port, GPIO_PIN pin, GPIO_PUPD mode, GPIO_FUNCTION f, const bool high);
typedef struct { GPIO_PORT port; GPIO_PIN pin; } SPI_Pad_t;
void spi_set_cs_pad(SPI_Pad_t cs_pad);
void spi_release(void);

/* spi_flash.h */
#define SPI_FLASH_SECTOR_SIZE 4096
#define SPI_FLASH_ERR_OK      (0)
#define SPI_FLASH_ERR_TIMEOUT (-1)
#define SPI_FLASH_ERR_PROTECTED (-3)
#define SPI_FLASH_ERR_AUTODETECT_ERROR (-11)
#define SPI_FLASH_MEM_PROT_NONE 0
#define SPI_FLASH_SR_BUSY     0x01
#define SPI_FLASH_WAIT        2000000
typedef enum { SPI_FLASH_OP_SE = 0x20 } spi_flash_op_t;
int8_t spi_flash_auto_detect(uint8_t *dev_id);
int8_t spi_flash_release_from_power_down(void);
uint16_t spi_flash_read_status_reg(void);
int8_t spi_flash_page_erase(uint32_t page_address);
int8_t spi_flash_block_erase(uint32_t address, spi_flash_op_t erase_op);
int8_t spi_flash_block_erase_no_wait(uint32_t address, spi_flash_op_t erase_op);
int8_t spi_flash_chip_erase(void);
int8_t spi_flash_chip_erase_forced(void);
int8_t spi_flash_page_program(uint8_t *wr_data_ptr, uint32_t address, uint16_t size);
int8_t spi_flash_page_program_buffer(uint8_t *wr_data_ptr, uint32_t address, uint16_t size);
int8_t spi_flash_page_fill(uint8_t data, uint32_t address, uint16_t size);
int8_t spi_flash_fill(uint8_t value, uint32_t address, uint32_t size, uint32_t *actual_size);
int8_t spi_flash_write_data(uint8_t *wr_data_ptr, uint32_t address, uint32_t size,
                            uint32_t *actual_size);
int8_t spi_flash_write_data_buffer(uint8_t *wr_data_ptr, uint32_t address, uint32_t size,
                                   uint32_t *actual_size);
int8_t spi_flash_read_data(uint8_t *rd_data_ptr, uint32_t address, uint32_t size,
                           uint32_t *actual_size);
int8_t spi_flash_write_status_reg(uint8_t data);
int8_t spi_flash_write_status_config_reg(uint32_t data);
int8_t spi_flash_configure_memory_protection(uint8_t data);
int8_t spi_flash_set_power_mode(uint8_t data);
int8_t spi_flash_set_write_enable(void);
int8_t spi_flash_write_enable_volatile(void);
typedef struct { uint8_t dev_index; uint32_t jedec_id; uint32_t chip_size; } spi_flash_cfg_t;
typedef struct { uint32_t opaque; } spi_cfg_t;
void spi_flash_configure_env(const spi_flash_cfg_t *spi_flash_cfg);
int8_t spi_flash_enable(const spi_cfg_t *spi_cfg, const spi_flash_cfg_t *spi_flash_cfg);
int8_t spi_flash_enable_with_autodetect(const spi_cfg_t *spi_cfg, uint8_t *dev_id);
int8_t spi_flash_read_data_buffer(uint8_t *rd_data_ptr, uint32_t address, uint32_t size,
                                  uint32_t *actual_size);

/* rwip.h, datasheet.h: only for the receiver's wait for an erase. Awake with the radio
 * core on, so that a busy flash would make it run the scheduler, as on the clock. */
void rwip_schedule(void);
#define CLK_RADIO_REG       0
#define BLE_DEEPSLCNTL_REG  0
#define GetBits16(reg, field) 1
#define GetBits32(reg, field) 0

/* app_easy_timer.h: the receiver has a reboot timer only with
 * SUOTAR_SECURE_AUTO_REBOOT_TIMEOUT_MS, which we leave at 0 */
typedef uint8_t timer_hnd;
#define EASY_TIMER_INVALID_TIMER 0

/* arch_console.h */
int arch_printf(const char *fmt, ...);

/* suotar.h */
#define SUOTA_OVERALL_PD_SIZE 0x200
enum {
    SUOTAR_SRV_STARTED = 0x01, SUOTAR_CMP_OK = 0x02, SUOTAR_SRV_EXIT = 0x03,
    SUOTAR_CRC_ERR = 0x04, SUOTAR_PATCH_LEN_ERR = 0x05, SUOTAR_EXT_MEM_WRITE_ERR = 0x06,
    SUOTAR_INT_MEM_ERR = 0x07, SUOTAR_INVAL_MEM_TYPE = 0x08, SUOTAR_APP_ERROR = 0x09,
    SUOTAR_IMG_STARTED = 0x10, SUOTAR_INVAL_IMG_BANK = 0x11, SUOTAR_INVAL_IMG_HDR = 0x12,
    SUOTAR_INVAL_IMG_SIZE = 0x13, SUOTAR_INVAL_PRODUCT_HDR = 0x14, SUOTAR_SAME_IMG_ERR = 0x15,
    SUOTAR_EXT_MEM_READ_ERR = 0x16, SUOTAR_IMG_VERSION_STR_ERR = 0x17,
    SUOTAR_IMG_VERSION_ROLLBACK_ERR = 0x18, SUOTAR_LOCKED_ERR = 0x19,
};

/* ke_msg.h / app task glue */
typedef uint16_t ke_msg_id_t;
typedef uint16_t ke_task_id_t;
enum ke_msg_status_tag { KE_MSG_CONSUMED = 0, KE_MSG_NO_FREE, KE_MSG_SAVED };
typedef int (*ke_msg_func_t)(ke_msg_id_t const msgid, void const *param,
                             ke_task_id_t const dest_id, ke_task_id_t const src_id);
struct ke_msg_handler { ke_msg_id_t id; ke_msg_func_t func; };
enum process_event_response { PR_EVENT_HANDLED = 0, PR_EVENT_UNHANDLED };
enum process_event_response app_std_process_event(ke_msg_id_t const msgid, void const *param,
        ke_task_id_t const src_id, ke_task_id_t const dest_id, enum ke_msg_status_tag *msg_ret,
        const struct ke_msg_handler *handlers, const int handler_num);

#define TASK_APP        0x0Bu
#define TASK_GAPM       0x0Cu
#define TASK_ID_SUOTAR  0x30u
ke_task_id_t prf_get_task_from_id(uint16_t id);
void *qa_ke_msg_alloc(ke_msg_id_t id, ke_task_id_t dest, ke_task_id_t src, size_t size);
void  ke_msg_send(void const *param);
#define KE_MSG_SEND(param) ke_msg_send(param)
#define KE_MSG_ALLOC(id, dest, src, type) \
    ((struct type *)qa_ke_msg_alloc((id), (dest), (src), sizeof(struct type)))
#define KE_MSG_ALLOC_DYN(id, dest, src, type, len) \
    ((struct type *)qa_ke_msg_alloc((id), (dest), (src), sizeof(struct type) + (len)))

/* suotar_task.h */
enum {
    SUOTAR_PATCH_MEM_DEV_IND = 0x3000, SUOTAR_GPIO_MAP_IND, SUOTAR_PATCH_LEN_IND,
    SUOTAR_PATCH_DATA_IND, SUOTAR_PATCH_MEM_INFO_UPDATE_REQ, SUOTAR_STATUS_UPDATE_REQ,
};
struct suotar_patch_data_ind { uint16_t conhdl; uint8_t char_code; uint8_t len; uint8_t pd[]; };
struct suotar_patch_mem_dev_ind { uint16_t conhdl; uint8_t char_code; uint32_t mem_dev; };
struct suotar_gpio_map_ind { uint16_t conhdl; uint8_t char_code; uint32_t gpio_map; };
struct suotar_patch_len_ind { uint16_t conhdl; uint8_t char_code; uint16_t len; };
struct suotar_status_update_req { uint16_t conhdl; uint8_t status; };
struct suotar_patch_mem_info_update_req { uint32_t mem_info; };
struct suotar_db_cfg { uint8_t features; };

/* app.h / gapm (only for app_suotar_create_db) */
#define GAP_INVALID_CONIDX 0xFFu
#define RESET_AFTER_SUOTA_UPDATE 0xAAAA5555u
struct app_env_tag { uint8_t conidx; };
extern struct app_env_tag app_env[1];
void app_easy_gap_disconnect(uint8_t conidx);
void platform_reset(uint32_t error);
enum { GAPM_PROFILE_TASK_ADD_CMD = 0x0D1B, GAPM_PROFILE_TASK_ADD = 0x1B };
struct gapm_profile_task_add_cmd {
    uint8_t operation; uint8_t sec_lvl; uint16_t prf_task_id; uint16_t app_task;
    uint16_t start_hdl; uint8_t param[];
};
uint8_t get_user_prf_srv_perm(uint16_t task_id);

#endif
