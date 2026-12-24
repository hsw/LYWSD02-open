/* Minimal host stand-ins for the Dialog SDK 6.0.12 declarations used by fw/app/app_gatt.c.
 * Only what the GATT layer touches: kernel messages (heap-allocated so ASan sees every
 * byte), CUSTS1 message structs (field layout as in custs1_task.h), ATT error codes and
 * the easy-timer API. Behaviour lives in fuzz/fuzz_gatt_write.c. Not SDK code. */
#ifndef QA_SDK_STUB_H
#define QA_SDK_STUB_H

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>

#define __SECTION_ZERO(x)

typedef uint16_t ke_msg_id_t;
typedef uint16_t ke_task_id_t;

#define TASK_APP        0x0Bu
#define TASK_ID_CUSTS1  0x40u

void *qa_ke_msg_alloc(ke_msg_id_t id, ke_task_id_t dest, ke_task_id_t src, size_t size);
void  ke_msg_send(void const *param);
ke_task_id_t prf_get_task_from_id(uint16_t id);

#define KE_MSG_ALLOC(id, dest, src, type) \
    ((struct type *)qa_ke_msg_alloc((id), (dest), (src), sizeof(struct type)))
#define KE_MSG_ALLOC_DYN(id, dest, src, type, len) \
    ((struct type *)qa_ke_msg_alloc((id), (dest), (src), sizeof(struct type) + (len)))

enum {
    CUSTS1_VAL_SET_REQ = 0x5000,
    CUSTS1_VALUE_REQ_IND,
    CUSTS1_VALUE_REQ_RSP,
    CUSTS1_VAL_NTF_REQ,
    CUSTS1_VAL_NTF_CFM,
    CUSTS1_VAL_WRITE_IND,
    CUSTS1_ATT_INFO_REQ,
    CUSTS1_ATT_INFO_RSP,
};

struct custs1_val_write_ind  { uint8_t conidx; uint16_t handle; uint16_t length; uint8_t value[]; };
struct custs1_val_set_req    { uint8_t conidx; uint16_t handle; uint16_t length; uint8_t value[]; };
struct custs1_val_ntf_ind_req{ uint8_t conidx; bool notification; uint16_t handle; uint16_t length;
                               uint8_t value[]; };
struct custs1_value_req_ind  { uint8_t conidx; uint16_t att_idx; };
struct custs1_value_req_rsp  { uint8_t conidx; uint16_t att_idx; uint16_t length; uint8_t status;
                               uint8_t value[]; };
struct custs1_att_info_req   { uint8_t conidx; uint16_t att_idx; };
struct custs1_att_info_rsp   { uint8_t conidx; uint16_t att_idx; uint16_t length; uint8_t status; };
struct custs1_val_ntf_cfm    { uint16_t handle; uint8_t status; };

/* prf_types.h */
enum { PRF_CLI_STOP_NTFIND = 0, PRF_CLI_START_NTF, PRF_CLI_START_IND };

/* rwble_hl_error.h */
enum {
    ATT_ERR_NO_ERROR = 0x00,
    ATT_ERR_REQUEST_NOT_SUPPORTED = 0x06,
    ATT_ERR_INVALID_ATTRIBUTE_VAL_LEN = 0x0D,
    ATT_ERR_APP_ERROR = 0x80,
};

/* app_easy_timer.h */
typedef uint8_t timer_hnd;
#define EASY_TIMER_INVALID_TIMER 0u
typedef void (*timer_callback)(void);
timer_hnd app_easy_timer(uint32_t delay, timer_callback fn);
void app_easy_timer_cancel(timer_hnd h);

/* arch_console.h */
int arch_printf(const char *fmt, ...);

#endif
