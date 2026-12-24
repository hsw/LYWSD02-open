/* fw/app/flash_fw.c as linked into our image: its own calls to wrapped spi_flash
 * functions (e.g. the read-back of the current byte) also go through __wrap_<fn>. */
#include "flash_wrap.h"
#include "flash_fw.c"
