/* SUOTA session guard, DA14585 glue. See suota_guard.h / suota_guard_logic.h.
 *
 * GNU ld --wrap (fw/Makefile SUOTA_WRAP): app_suotar_read_mem and app_suotar_img_hdlr
 * are called by app_suotar_task.c (another translation unit), so the SUOTAR task reaches
 * these wrappers; the SDK originals stay reachable as __real_*. Defence in depth: the
 * flash firewall checks every flash operation underneath, whatever this layer lets
 * through. */
#include <stdint.h>

#include "rwip_config.h"

#if (BLE_SUOTA_RECEIVER)
#include "app_suotar.h"
#include "arch_console.h"

#include "suota_guard.h"
#include "suota_guard_logic.h"
#include "boot_guard.h"
#include "flash_fw.h"

void __real_app_suotar_read_mem(uint32_t mem_dev, uint32_t *mem_info);
void __real_app_suotar_img_hdlr(void);

static uint8_t sg_last_refusal __SECTION_ZERO("retention_mem_area0");
/* set by a completed IMG_END, cleared only by a reset (retention_mem_area0 is zeroed) */
static uint8_t sg_locked __SECTION_ZERO("retention_mem_area0");

/* Drop the receiver state: no session, nothing half-done that a later IMG_END could
 * finish. app_suotar_stop() also calls our SUOTAR_END hook (closes the firewall window). */
static void session_kill(void)
{
    if (suota_state.mem_dev != SUOTAR_MEM_INVAL_DEV)
        app_suotar_stop();
    app_suotar_reset();
    suota_state.mem_dev = SUOTAR_MEM_INVAL_DEV;
    suota_state.suota_img_idx = 0;
    suota_state.suota_image_len = 0;
    suota_state.crc_calc = 0;
    suota_state.mem_base_add = 0;
    flash_fw_suota_end();
}

void __wrap_app_suotar_read_mem(uint32_t mem_dev, uint32_t *mem_info)
{
    uint8_t cmd = (uint8_t)(mem_dev >> 24);
    uint8_t pre = SG_PRE_OK;
    sg_verdict_t v;

    v = sg_lock_check(sg_locked != 0u, mem_dev);
    if (v.action != SG_PASS) {
        /* no session is open after IMG_END: only the status goes out */
        sg_last_refusal = cmd;
        *mem_info = 0;
        suotar_send_status_update_req(v.status);
        return;
    }
    /* the preconditions (headers + this boot's CRC results) only for a request that
     * would start a session */
    if (cmd == SG_MEM_IMG_SPI_FLASH && (mem_dev & 0xFFFFu) <= 2u) {
        pre = (uint8_t)boot_guard_self_ota_check();
        if (pre == SG_PRE_NOT_READY)
            app_guard_check_start();    /* (re)start the background CRC check */
    }
    v = sg_mem_dev(mem_dev, flash_fw_suota_active(), suota_state.suota_img_idx,
                   suota_state.suota_image_len, pre);
    if (v.action == SG_PASS && cmd == SG_CMD_IMG_END) {
        /* and the image header went into our bank (not just a bank number) */
        uint32_t lo = 0, hi = 0;
        flash_fw_suota_window(&lo, &hi);
        v = sg_img_end_base(suota_state.mem_base_add, lo, hi);
    }
    if (v.action == SG_PASS) {
        if (cmd == SG_CMD_IMG_END && sg_img_end_locks(suota_state.crc_calc))
            sg_locked = 1u;     /* the SDK now marks the image valid: lock until reboot */
        __real_app_suotar_read_mem(mem_dev, mem_info);
        return;
    }
    sg_last_refusal = cmd;
    arch_printf("suota: MEM_DEV 0x%08lx refused (status 0x%02x, precondition %d)\r\n",
                (unsigned long)mem_dev, v.status, pre);
    session_kill();
    *mem_info = 0;
    suotar_send_status_update_req(v.status);
}

void __wrap_app_suotar_img_hdlr(void)
{
    bool xor_only;
    uint32_t i;
    sg_verdict_t v = sg_block(suota_state.mem_dev, flash_fw_suota_active(),
                              suota_state.gpio_map, suota_state.suota_img_idx,
                              suota_state.suota_block_idx, suota_state.suota_image_len,
                              &xor_only);

    if (v.action == SG_PASS && !xor_only && suota_state.mem_dev == SUOTAR_IMG_SPI_FLASH &&
        suota_state.suota_img_idx == 0u && suota_state.suota_block_idx != 0u) {
        /* the image header: its size must be loadable and fit the window */
        uint32_t lo = 0, hi = 0;
        flash_fw_suota_window(&lo, &hi);
        v = sg_first_block(suota_all_pd, suota_state.suota_block_idx, lo, hi);
    }
    if (v.action != SG_PASS) {
        arch_printf("suota: block refused (status 0x%02x)\r\n", v.status);
        session_kill();
        suotar_send_status_update_req(v.status);
        return;
    }
    if (!xor_only) {
        __real_app_suotar_img_hdlr();
        return;
    }
    /* only the trailing XOR byte: what the SDK handler does, without a flash access */
    for (i = 0; i < suota_state.suota_block_idx; i++)
        suota_state.crc_calc ^= suota_all_pd[i];
    suota_state.suota_block_idx = 0;
    suotar_send_mem_info_update_req(suota_state.suota_img_idx);
    suotar_send_status_update_req(SUOTAR_CMP_OK);
}

void suota_guard_disconnected(void)
{
    if (suota_state.mem_dev != SUOTAR_MEM_INVAL_DEV || flash_fw_suota_active()) {
        arch_printf("suota: link lost during a session (%lu/%lu B), session closed\r\n",
                    (unsigned long)suota_state.suota_img_idx,
                    (unsigned long)suota_state.suota_image_len);
        session_kill();
    }
}

bool suota_guard_session_open(void)
{
    return suota_state.mem_dev != SUOTAR_MEM_INVAL_DEV || flash_fw_suota_active();
}

uint8_t suota_guard_last_refusal(void)
{
    return sg_last_refusal;
}

bool suota_guard_locked(void)
{
    return sg_locked != 0u;
}

#else

void suota_guard_disconnected(void) {}
bool suota_guard_session_open(void) { return false; }
uint8_t suota_guard_last_refusal(void) { return 0; }
bool suota_guard_locked(void) { return false; }

#endif
