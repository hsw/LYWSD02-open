/* Long (prepared) writes are not supported: every Prepare Write Request is answered with
 * the ATT error "request not supported" before the stack stores anything for it. None of our
 * attributes needs one, and the ROM's ATT server would keep each request in the message heap
 * until it is executed.
 *
 * The ROM calls its own handler through the SDK's table of ROM functions (jump_table.c), so
 * GNU ld --wrap (fw/Makefile ATT_WRAP) puts this function into the table; check_flash_wrap.py
 * checks that. It runs for every ATT PDU of a live connection. A request that is too short
 * never gets here: L2CAP answers it as an invalid PDU. */
#include <stdint.h>

#include "rwip_config.h"
#include "att.h"
#include "atts.h"
#include "ke_msg.h"
#include "l2cc_pdu.h"
#include "l2cc_task.h"
#include "rwble_hl_error.h"

/* opcode, handle and offset as sent; the value may be empty */
#define PREP_WR_MIN_LEN (ATT_CODE_AND_HANDLE_LEN + 2)

int __real_atts_l2cc_pdu_recv_handler_func(uint8_t conidx, struct l2cc_pdu_recv_ind *ind);
int __wrap_atts_l2cc_pdu_recv_handler_func(uint8_t conidx, struct l2cc_pdu_recv_ind *ind);

int __wrap_atts_l2cc_pdu_recv_handler_func(uint8_t conidx, struct l2cc_pdu_recv_ind *ind)
{
    if (ind->pdu.payld_len >= PREP_WR_MIN_LEN && ind->pdu.data.code == L2C_CODE_ATT_PREP_WR_REQ) {
        atts_send_error(conidx, L2C_CODE_ATT_PREP_WR_REQ, ind->pdu.data.prep_wr_req.handle,
                        ATT_ERR_REQUEST_NOT_SUPPORTED);
        return KE_MSG_CONSUMED;
    }
    return __real_atts_l2cc_pdu_recv_handler_func(conidx, ind);
}
