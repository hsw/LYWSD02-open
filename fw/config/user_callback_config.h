/* LYWSD02-open: the callback tables the SDK looks up by name. A callback that is not
 * listed is NULL: the SDK then skips it. Our functions are in app/user_app.c. */
#ifndef LYWSD02_CALLBACK_CONFIG_H
#define LYWSD02_CALLBACK_CONFIG_H

#include <stddef.h>

#include "app_callback.h"
#include "app_default_handlers.h"
#include "app_entry_point.h"
#include "app_prf_types.h"
#include "app_suotar.h"
#include "user_app.h"

/* main loop: the SDK's own sleep and watchdog handling is enough, so only the init hook */
static const struct arch_main_loop_callbacks user_app_main_loop_callbacks = {
    .app_on_init = user_app_init,
};

static const struct app_callbacks user_app_callbacks = {
    /* ours */
    .app_on_set_dev_config_complete = user_app_on_set_dev_config_complete, /* re-arms the boot timers */
    .app_on_db_init_complete        = user_app_on_db_init_complete,
    .app_on_adv_undirect_complete   = user_app_adv_undirect_complete,
    .app_on_connection              = user_app_connection,
    .app_on_disconnect              = user_app_disconnect,
    /* SDK defaults: answers to GAP requests */
    .app_on_get_dev_name                = default_app_on_get_dev_name,
    .app_on_get_dev_appearance          = default_app_on_get_dev_appearance,
    .app_on_get_dev_slv_pref_params     = default_app_on_get_dev_slv_pref_params,
    .app_on_set_dev_info                = default_app_on_set_dev_info,
    .app_on_update_params_request       = default_app_update_params_request,
    .app_on_generate_static_random_addr = default_app_generate_static_random_addr,
};

/* the default handlers restart advertising through this */
static const struct default_app_operations user_default_app_operations = {
    .default_operation_adv = user_app_adv_start,
};

static const struct app_suotar_cb user_app_suotar_cb = {
    .on_suotar_status_change = user_on_suotar_status_change,
    /* No version check, on purpose. default_suotar_on_version_check() accepts only versions
     * of the form x.y.z.k: it would refuse every image of ours and the stock one, and with
     * them the way back. It also copies the version of the uploaded header without a length
     * limit. And a version that nobody signed protects from nobody. */
    .on_suotar_version_check = NULL,
};

/* no profile needs a database hook of ours: only the end marker */
static const struct prf_func_callbacks user_prf_funcs[] = {
    { TASK_ID_INVALID, NULL, NULL },
};

/* every kernel message no SDK module takes, the CUSTS1 ones among them */
#define app_process_catch_rest_cb   user_catch_rest_hndl

#endif
