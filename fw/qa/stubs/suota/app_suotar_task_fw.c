/* The SDK SUOTA task handlers as linked into our image: app_suotar_read_mem and
 * app_suotar_img_hdlr are wrapped (GNU ld --wrap) by fw/app/suota_guard.c. */
#define app_suotar_read_mem __wrap_app_suotar_read_mem
#define app_suotar_img_hdlr __wrap_app_suotar_img_hdlr
#include "app_suotar_task.c"
