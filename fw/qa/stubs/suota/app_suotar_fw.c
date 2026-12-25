/* The SDK SUOTA receiver as linked into our image (the copy with fw/sdk-edits/05): GNU ld
 * --wrap redirects its calls to the spi_flash functions into the flash firewall
 * (fw/app/flash_fw.c). The host linker has no --wrap, so the renaming is done for this
 * translation unit only. */
#include "flash_wrap.h"
#include "app_suotar.c"
