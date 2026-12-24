/* LYWSD02-open: the application functions the SDK calls, by way of the tables in
 * config/user_callback_config.h. */
#ifndef LYWSD02_USER_APP_H
#define LYWSD02_USER_APP_H

#include "app.h"
#include "app_callback.h"
#include "app_task.h"
#include "gapc_task.h"

/* 10 s after connecting (10 ms units) we ask for our connection parameters */
#define APP_PARAM_UPDATE_REQUEST_TO   (1000)

/* start-up, in this order */
void user_app_init(void);
void user_app_on_set_dev_config_complete(void);
void user_app_on_db_init_complete(void);
void user_app_adv_start(void);

/* link */
void user_app_adv_undirect_complete(uint8_t status);
void user_app_connection(uint8_t connection_idx, struct gapc_connection_req_ind const *param);
void user_app_disconnect(struct gapc_disconnect_ind const *param);

/* SUOTA progress, and every message no SDK module handles */
void user_on_suotar_status_change(const uint8_t suotar_event);
void user_catch_rest_hndl(ke_msg_id_t const msgid, void const *param,
                          ke_task_id_t const dest_id, ke_task_id_t const src_id);

#endif
