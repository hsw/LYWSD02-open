/* The SDK SUOTA task handlers with the two calls our image wraps (GNU ld --wrap in the
 * firmware) redirected to the harness models: on the host there is no --wrap, so the
 * renaming is done for this translation unit only. */
#define app_suotar_read_mem qa_wrap_read_mem
#define app_suotar_img_hdlr qa_wrap_img_hdlr
#include "app_suotar_task.c"
