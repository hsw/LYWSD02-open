/* QA host stub: the firmware's SUOTA status callback is emulated by the harness
 * (fuzz/fuzz_suota_rx.c, qa_on_suotar_status_change mirrors user_app.c). */
#include "suota_stub.h"
void qa_on_suotar_status_change(const uint8_t suotar_event);
static const struct app_suotar_cb user_app_suotar_cb = {
    .on_suotar_status_change = qa_on_suotar_status_change,
};
