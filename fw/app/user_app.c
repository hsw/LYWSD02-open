/* LYWSD02-open BLE application.
 *
 * What it does:
 *  - prints a boot banner on UART2 (P0_4),
 *  - connectable undirected advertising as "LYWSD02-open" (name in the scan
 *    response; advertising data replaceable at runtime: app_adv_set_payload()),
 *  - SUOTA receiver (service 0xFEF5) for over-the-air updates,
 *  - custom GATT services (CUSTS1, app_gatt.c) and the application core (app_main.c),
 *  - the boot-guard timers (arm at 1 s; survived once BLE is up and, in FULL, the
 *    peripherals have run BOOT_GUARD_SURVIVE_MS),
 *  - a timer that starts advertising again when it ended with an error (adv_timer),
 *  - the recovery window / HOLD / safe mode hooks (recovery.c): advert content and
 *    interval, connection events.
 *
 * Boot order (recovery first): periph_init() runs app_diag_early() (reset cause, crash
 * counter) + boot_guard_boot() before the kernel and BLE exist; user_app_init() then
 * only starts timers, so the database is created and advertising starts right away.
 * Those timers do not survive the BLE stack reset that follows (see
 * user_app_on_set_dev_config_complete): they are re-armed there. The
 * FULL build initialises RTC, sensor and display when the recovery window closes
 * (RECOVERY_WINDOW_MS, longer with HOLD, never in safe mode): a hang there happens with
 * BLE up and the boot already counted (watchdog reset -> next boot arms at once and
 * counts the crash). The MINIMAL build (make MINIMAL=1, "LYWSD02-rec") has no
 * peripheral code.
 */
#include <string.h>

#include "rwip_config.h"
#include "datasheet.h"
#include "gap.h"
#include "co_bt.h"
#include "app_easy_timer.h"
#include "arch_console.h"
#include "user_app.h"
#include "lywsd02_app.h"
#include "boot_guard.h"
#include "boot_guard_logic.h"
#include "app_diag.h"
#include "app_logic.h"
#include "flash_fw.h"
#include "suota_guard.h"
#include "suota_guard_logic.h"
#include "app_dump.h"
#include "recovery.h"
#include "recovery_logic.h"
#include "prf.h"
#include "sdk_version.h"

#if (BLE_SUOTA_RECEIVER)
#include "app_suotar.h"
#include "spi_flash.h"
#endif

#ifndef FW_VERSION
#define FW_VERSION "dev"
#endif

/* advertising data budget for connectable advertising (the stack adds 3 bytes of flags) */
#define ADV_DATA_MAX_CONN   (ADV_DATA_LEN - 3)

/* ---- retained state (zero-initialised, kept across extended sleep) ---------- */
static uint8_t   app_connection_idx                    __SECTION_ZERO("retention_mem_area0");
static timer_hnd app_param_update_request_timer_used   __SECTION_ZERO("retention_mem_area0");
static uint8_t   adv_active                            __SECTION_ZERO("retention_mem_area0");
static uint8_t   conn_active                           __SECTION_ZERO("retention_mem_area0");

static uint8_t stored_adv_data_len                     __SECTION_ZERO("retention_mem_area0");
static uint8_t stored_scan_rsp_data_len                __SECTION_ZERO("retention_mem_area0");
static uint8_t stored_adv_data[ADV_DATA_LEN]           __SECTION_ZERO("retention_mem_area0");
static uint8_t stored_scan_rsp_data[SCAN_RSP_DATA_LEN] __SECTION_ZERO("retention_mem_area0");
/* a SUOTA session ended; the flash stays out of deep power-down until the disconnect,
 * because a SUOTA reboot may still follow */
static uint8_t suota_flash_idle                        __SECTION_ZERO("retention_mem_area0");

/* boot progress (recovery-first startup) */
static uint8_t   db_ok                                 __SECTION_ZERO("retention_mem_area0");
/* 0: advertising not started, or it ended with an error; 1: started since the last check of the
 * boot guard; 2: started before that check */
static uint8_t   adv_started                           __SECTION_ZERO("retention_mem_area0");
static timer_hnd guard_timer                           __SECTION_ZERO("retention_mem_area0");
static uint8_t   guard_phase                           __SECTION_ZERO("retention_mem_area0"); /* 0 arm, 1 survive, 2 done */
static uint32_t  guard_wait_ms                         __SECTION_ZERO("retention_mem_area0");
static uint32_t  guard_ticks                           __SECTION_ZERO("retention_mem_area0"); /* delay of guard_timer */
static timer_hnd check_timer                           __SECTION_ZERO("retention_mem_area0"); /* background CRC check */
static uint8_t   stack_reset_done                      __SECTION_ZERO("retention_mem_area0");
static uint16_t  adv_intv_cur                          __SECTION_ZERO("retention_mem_area0"); /* slots */
static uint8_t   adv_stopping                          __SECTION_ZERO("retention_mem_area0");
/* the next try after advertising ended with an error; never set while it runs or a client is
 * connected */
static timer_hnd adv_timer                             __SECTION_ZERO("retention_mem_area0");
static uint8_t   adv_fails                             __SECTION_ZERO("retention_mem_area0"); /* in a row */

#define MS_TO_TICKS(ms)  (((ms) + 9u) / 10u)   /* app_easy_timer: 10 ms units */

#if APP_ADV_RETRY_SLOW_MS > RECOVERY_TIMER_MAX_MS
#error "APP_ADV_RETRY_SLOW_MS is longer than RECOVERY_TIMER_MAX_MS"
#endif

/* ---- connection state ------------------------------------------------------- */

uint8_t app_conn_idx(void)
{
    return app_connection_idx;
}

bool app_is_connected(void)
{
    return conn_active != 0;
}

/* ---- advertising payload ----------------------------------------------------- */

static void adv_data_set_default(void)
{
    memcpy(stored_adv_data, USER_ADVERTISE_DATA, USER_ADVERTISE_DATA_LEN);
    stored_adv_data_len = USER_ADVERTISE_DATA_LEN;
}

static uint16_t adv_interval_slots(void)
{
    /* fast in the recovery window / HOLD, so a recovery tool finds the device at once */
    return recovery_adv_fast() ? (uint16_t)MS_TO_BLESLOTS(RECOVERY_ADV_FAST_MS)
                               : (uint16_t)MS_TO_BLESLOTS(APP_ADV_INTERVAL_MS);
}

uint8_t app_adv_compose(uint8_t *adv, uint16_t *intv_slots)
{
    uint8_t n;

    *intv_slots = adv_interval_slots();
    if (!recovery_adv_flag()) {
        if (stored_adv_data_len > ADV_DATA_MAX_CONN)
            adv_data_set_default();
        memcpy(adv, stored_adv_data, stored_adv_data_len);
        return stored_adv_data_len;
    }
    /* recovery modes: SUOTA service list + recovery Service Data (no BTHome data exists
     * yet: the sensor has not been read) */
    memcpy(adv, USER_ADVERTISE_DATA, USER_ADVERTISE_DATA_LEN);
    n = USER_ADVERTISE_DATA_LEN;
    n = (uint8_t)(n + recovery_adv_ad(&adv[n], (uint8_t)(ADV_DATA_MAX_CONN - n)));
    return n;
}

void app_adv_refresh(void)
{
    uint8_t adv[ADV_DATA_LEN];
    uint16_t intv;
    uint8_t n;

    if (!adv_active) {
        /* the payload is applied by the next user_app_adv_start(). If advertising failed and
         * there was no free timer for the next try, that is now: in FULL every measurement
         * comes here (MINIMAL has fewer timers than the SDK has slots) */
        if (adv_fails != 0 && adv_timer == EASY_TIMER_INVALID_TIMER)
            user_app_adv_start();
        return;
    }
    if (adv_stopping)
        return;     /* applied by the start that follows */
    adv_fails = 0;  /* it runs: a start that fails says so within milliseconds */
    n = app_adv_compose(adv, &intv);
    if (intv != adv_intv_cur) {
        /* the interval needs a restart: user_app_adv_undirect_complete(CANCELED) */
        adv_stopping = 1;
        app_easy_gap_advertise_stop();
        return;
    }
    /* GAPM_UPDATE_ADVERTISE_DATA_CMD: on-the-fly update, no adv restart */
    app_easy_gap_update_adv_data(adv, n, stored_scan_rsp_data, stored_scan_rsp_data_len);
}

void app_adv_set_payload(const uint8_t *svc_data, uint8_t len)
{
    if (len == 0 || svc_data == NULL) {
        adv_data_set_default();
    } else if (len > APP_ADV_SVC_DATA_MAX || len < 2) {
        arch_printf("adv: payload len %d rejected (2..%d)\r\n", len, APP_ADV_SVC_DATA_MAX);
        return;
    } else {
        stored_adv_data[0] = (uint8_t)(len + 1);            /* AD length: type + data */
        stored_adv_data[1] = GAP_AD_TYPE_SERVICE_16_BIT_DATA; /* 0x16 */
        memcpy(&stored_adv_data[2], svc_data, len);
        stored_adv_data_len = (uint8_t)(len + 2);
    }
    app_adv_refresh();
}

/* ---- connection parameter update -------------------------------------------- */

static void param_update_request_timer_cb(void)
{
    app_easy_gap_param_update_start(app_connection_idx);
    app_param_update_request_timer_used = EASY_TIMER_INVALID_TIMER;
}

/* ---- SDK callbacks (see config/user_callback_config.h) ----------------------- */

/* ---- boot guard timers ----------------------------------------------------------- */

static void guard_timer_cb(void);

/* Background CRC check of the banks (boot_guard_check_step(): <= 2 KB per step), one step
 * per 10 ms tick, so BLE events and the link supervision timer run in between. */
static void check_timer_cb(void)
{
    check_timer = EASY_TIMER_INVALID_TIMER;
    if (boot_guard_check_step())
        check_timer = app_easy_timer(1, check_timer_cb);
    else
        app_gatt_update_boot_status();      /* BOOT_STATUS byte 30 bit6/bit7 */
}

void app_guard_check_start(void)
{
    if (check_timer == EASY_TIMER_INVALID_TIMER)
        check_timer = app_easy_timer(1, check_timer_cb);
}

static void guard_timer_start(uint32_t ticks)
{
    guard_ticks = ticks;
    guard_timer = app_easy_timer(ticks, guard_timer_cb);
}

static void guard_timer_cb(void)
{
    /* A refusal comes milliseconds after the start of advertising. So a start since the last check
     * proves nothing yet, neither that BLE is up nor that it is not: the next check, a second
     * later, counts it. */
    bool adv_new = adv_started == 1;
    /* the attribute database is complete with our vendor service and the SUOTA service, and a
     * client is connected or advertising runs */
    bool ble_up = db_ok && (conn_active || adv_started == 2);

    if (adv_new)
        adv_started = 2;
    guard_timer = EASY_TIMER_INVALID_TIMER;
    if (guard_phase == 0) {
        boot_guard_arm();
        app_guard_check_start();    /* CRC results for BOOT_STATUS and SUOTA, every mode */
        guard_phase = 1;
        guard_wait_ms = BOOT_GUARD_SURVIVE_MS;
        app_diag_progress(APP_PROG_GUARD_TIMER);
        guard_timer_start(MS_TO_TICKS(BOOT_GUARD_SURVIVE_MS - BOOT_GUARD_ARM_MS));
    } else if (guard_phase == 1) {
        /* FULL: survived only once the peripherals started and ran BOOT_GUARD_SURVIVE_MS
         * (recovery_survive_ok), i.e. ~25 s after a reset; never in window, held or safe
         * mode. Until then RC_G_WAIT leaves no timer running; app_guard_survive_due()
         * re-enters here, and an error of advertising starts the timer again. The 60 s deadline
         * applies only while BLE is not up. */
        switch (rc_guard_step(ble_up, recovery_survive_ok(), guard_wait_ms,
                              APP_BLE_UP_DEADLINE_MS, boot_guard_counting() && !adv_new)) {
        case RC_G_SURVIVE:
            boot_guard_survived();
            app_diag_progress(APP_PROG_SURVIVED);
            guard_phase = 2;
#if !APP_MINIMAL
            app_main_guard_window_end();
#endif
            app_guard_check_start();    /* normally done since ~2 s: one cheap step */
            break;
        case RC_G_RESET:
            /* the CPU runs but BLE never came up: without a reset nothing would count
             * this boot as failed; the reset is counted (attempt without survived) */
            arch_printf("guard: BLE not up after %lu ms, reset\r\n", (unsigned long)guard_wait_ms);
            boot_guard_reset();
            break;
        case RC_G_RETRY:
            guard_wait_ms += APP_BLE_UP_RETRY_MS;
            guard_timer_start(MS_TO_TICKS(APP_BLE_UP_RETRY_MS));
            break;
        default:        /* RC_G_WAIT: BLE up, the peripherals have not run long enough */
            guard_wait_ms = APP_BLE_UP_RETRY_MS;    /* of the first check after BLE goes down */
            break;
        }
    }
    app_gatt_update_boot_status();
}

void app_guard_survive_due(void)
{
    /* recovery.c: the peripherals ran BOOT_GUARD_SURVIVE_MS. If the guard is waiting
     * (RC_G_WAIT, no timer), check now; a running guard timer sees it at its next call. */
    if (guard_phase == 1 && guard_timer == EASY_TIMER_INVALID_TIMER)
        guard_timer_cb();
}

/* ---- SDK callbacks (see config/user_callback_config.h) ----------------------- */

void user_app_init(void)
{
    uint8_t disp;

    arch_printf("\r\n%s boot, fw %s, SDK %s\r\n", USER_DEVICE_NAME, FW_VERSION, SDK_VERSION);
    /* boot guard and reset cause already ran in periph_init (app_boot_early) */
    disp = app_diag_read_hwcfg();      /* read-only, before any display pin is touched */
    app_diag_report();
    boot_guard_report();

    app_param_update_request_timer_used = EASY_TIMER_INVALID_TIMER;
    check_timer = EASY_TIMER_INVALID_TIMER;
    adv_active = 0;
    adv_stopping = 0;
    adv_intv_cur = 0;
    adv_timer = EASY_TIMER_INVALID_TIMER;
    adv_fails = 0;
    conn_active = 0;
    db_ok = 0;
    adv_started = 0;

    adv_data_set_default();
    memcpy(stored_scan_rsp_data, USER_ADVERTISE_SCAN_RESPONSE_DATA, USER_ADVERTISE_SCAN_RESPONSE_DATA_LEN);
    stored_scan_rsp_data_len = USER_ADVERTISE_SCAN_RESPONSE_DATA_LEN;
    stored_scan_rsp_data[0] = (uint8_t)(USER_DEVICE_NAME_LEN + 1u);   /* AD length: type + name */

    guard_phase = 0;
    guard_wait_ms = 0;
    stack_reset_done = 0;
    /* Armed here as well as after the stack reset: this kernel timer survives only if the
     * BLE stack reset never happens (then it is the fallback that still records the
     * attempt and, at APP_BLE_UP_DEADLINE_MS, resets); normally the reset flushes it and
     * user_app_on_set_dev_config_complete() re-arms it. */
    guard_timer_start(MS_TO_TICKS(BOOT_GUARD_ARM_MS));

#if APP_MINIMAL
    (void)disp;
    app_diag_set_display(APP_DISP_NONE);
#else
    app_main_set_display_policy(disp);
#endif
    /* FULL: RTC, sensor and display when the recovery window closes, with BLE already up
     * (recovery first); safe mode: not at all. MINIMAL: crash-counter clean timer only. */
    recovery_start();

    default_app_on_init();
}

/* Re-arm a kernel timer that the stack reset dropped; the handle and its callback stay. */
static timer_hnd timer_rearm(timer_hnd h, uint32_t ticks, timer_callback cb)
{
    timer_hnd n;

    if (h == EASY_TIMER_INVALID_TIMER)
        return h;
    /* APP_CANCEL_TIMER -> APP_MODIFY_TIMER -> ke_timer_set: works for a timer that is no
     * longer in the kernel queue (ke_timer_clear of a missing timer is a no-op) */
    n = app_easy_timer_modify(h, ticks);
    if (n == EASY_TIMER_INVALID_TIMER)
        n = app_easy_timer(ticks, cb);
    return n;
}

/* GAPM_SET_DEV_CONFIG complete: the first application callback after the BLE stack
 * reset. The SDK answers GAPM_DEVICE_READY_IND (first kernel pass after app_on_init)
 * with GAPM_RESET_CMD; the LLM's HCI_Reset handler (ROM 0x07f0babc, handler table entry
 * at 0x07f1e630) calls rwip_reset() (ROM 0x07f1c39a), whose first step is ke_flush()
 * (ROM 0x07f1b70e): every pending kernel message and timer is dropped, including the
 * app_easy_timer timers user_app_init() started (guard, recovery window / clean timer),
 * while their app_easy_timer slots stay taken. Without this the guard never recorded the
 * attempt nor the survived mark, and in FULL the recovery window never closed (no
 * peripherals). */
void user_app_on_set_dev_config_complete(void)
{
    if (!stack_reset_done) {
        stack_reset_done = 1;
        guard_timer = timer_rearm(guard_timer, guard_ticks, guard_timer_cb);
        recovery_after_stack_reset();
        app_diag_progress(APP_PROG_STACK_RESET);
    }
    default_app_on_set_dev_config_complete();
}

void user_app_on_db_init_complete(void)
{
    /* the recovery path needs both services: our vendor service (BOOT_STATUS, CONTROL,
     * DIAG) and SUOTA; without them this boot is not marked survived */
    db_ok = (prf_get_task_from_id(TASK_ID_CUSTS1) != TASK_NONE &&
             prf_get_task_from_id(TASK_ID_SUOTAR) != TASK_NONE) ? 1u : 0u;
    if (db_ok)
        app_diag_progress(APP_PROG_DB_READY);
    else
        arch_printf("db: vendor or SUOTA service missing\r\n");
    app_gatt_db_ready();
    default_app_on_db_init_complete();   /* starts advertising */
}

static void adv_timer_cancel(void)
{
    if (adv_timer != EASY_TIMER_INVALID_TIMER) {
        app_easy_timer_cancel(adv_timer);
        adv_timer = EASY_TIMER_INVALID_TIMER;
    }
}

static void adv_timer_cb(void)
{
    adv_timer = EASY_TIMER_INVALID_TIMER;
    user_app_adv_start();
}

void user_app_adv_start(void)
{
    struct gapm_start_advertise_cmd *cmd = app_easy_gap_undirected_advertise_get_active();
    uint16_t intv;

    adv_timer_cancel();
    /* overwrite the static USER_ADVERTISE_DATA and interval: current payload (BTHome, or
     * the recovery AD in window/held/safe mode), APP_ADV_INTERVAL_MS or the fast
     * recovery interval (user_adv_conf in user_config.h only mirrors the macro) */
    cmd->info.host.adv_data_len = app_adv_compose(cmd->info.host.adv_data, &intv);
    cmd->intv_min = intv;
    cmd->intv_max = intv;
    adv_intv_cur = intv;
    adv_stopping = 0;
    memcpy(cmd->info.host.scan_rsp_data, stored_scan_rsp_data, stored_scan_rsp_data_len);
    cmd->info.host.scan_rsp_data_len = stored_scan_rsp_data_len;

    app_easy_gap_undirected_advertise_start();
    adv_active = 1;
    adv_started = 1;
    app_diag_progress(APP_PROG_ADVERTISING);
}

/* One connection at a time, here and in the SDK's handler: a second one ends there in a fatal
 * assertion, a watchdog reset. */
#if CFG_MAX_CONNECTIONS != 1
#error "CFG_MAX_CONNECTIONS must be 1"
#endif

/* Advertising that was started again just before the client connected goes on during the
 * connection. It is left alone: the link layer has no room for a second client and ignores its
 * request, and user_app_adv_undirect_complete() renews the payload after the disconnect. */
void user_app_connection(uint8_t connection_idx, struct gapc_connection_req_ind const *param)
{
    adv_active = 0;

    if (app_env[connection_idx].conidx != GAP_INVALID_CONIDX) {
        app_connection_idx = connection_idx;
        conn_active = 1;
        adv_timer_cancel();
        adv_fails = 0;
        arch_printf("conn idx %d\r\n", connection_idx);
        recovery_on_connect();     /* a plain connection never delays anything */
#if !APP_MINIMAL
        app_main_connected();
#endif

        if ((param->con_interval < user_connection_param_conf.intv_min) ||
            (param->con_interval > user_connection_param_conf.intv_max) ||
            (param->con_latency != user_connection_param_conf.latency) ||
            (param->sup_to != user_connection_param_conf.time_out)) {
            app_param_update_request_timer_used =
                app_easy_timer(APP_PARAM_UPDATE_REQUEST_TO, param_update_request_timer_cb);
        }
    } else {
        user_app_adv_start();
    }

    default_app_on_connection(connection_idx, param);
}

void user_app_adv_undirect_complete(uint8_t status)
{
    adv_active = 0;
    adv_stopping = 0;
    /* A client is connected: the disconnect starts advertising. A cancel that a connection
     * overtook ends here too. A start now would tell the SDK that no client is connected, and
     * its assertion at the disconnect would stop the CPU. */
    if (conn_active)
        return;
    if (status == GAP_ERR_CANCELED) {
        user_app_adv_start();
        return;
    }
    /* Any other end: try again, for ever. No reset from here: a clock without radio still shows
     * the time. But until a start is not refused this boot does not count as survived: nobody
     * could reach it. The boot guard resets it after APP_BLE_UP_DEADLINE_MS and goes back to stock
     * after three such boots. */
    adv_started = 0;
    arch_printf("adv: ended, status 0x%02x\r\n", status);
    adv_timer_cancel();
    adv_timer = app_easy_timer(MS_TO_TICKS(app_adv_retry_ms(&adv_fails)), adv_timer_cb);
    /* the guard found BLE up and waits for the peripherals, which safe mode never starts */
    if (guard_phase == 1 && guard_timer == EASY_TIMER_INVALID_TIMER)
        guard_timer_start(MS_TO_TICKS(APP_BLE_UP_RETRY_MS));
    /* Refused because advertising runs already, started just before a connection that is over
     * now: its content is old. End it; the completion (cancelled) starts it with the new one. */
    if (status == GAP_ERR_COMMAND_DISALLOWED)
        app_easy_gap_advertise_stop();
}

bool app_suota_holds_flash(void)
{
    return flash_fw_suota_active() || suota_flash_idle;
}

void user_app_disconnect(struct gapc_disconnect_ind const *param)
{
    (void)param;                        /* only in the log line */
    arch_printf("disconnected, reason 0x%02x\r\n", param->reason);
    conn_active = 0;
#if !APP_MINIMAL
    app_main_disconnected();
#endif
    app_gatt_dump_reset();
    recovery_on_disconnect();      /* HOLD client gone: debounce */

    if (app_param_update_request_timer_used != EASY_TIMER_INVALID_TIMER) {
        app_easy_timer_cancel(app_param_update_request_timer_used);
        app_param_update_request_timer_used = EASY_TIMER_INVALID_TIMER;
    }

#if (BLE_SUOTA_RECEIVER)
    /* a completed SUOTA update asks for a reboot into the new image */
    if (suota_state.reboot_requested) {
        suota_state.reboot_requested = 0;
        app_diag_prepare_reset();   /* software-reset mark + flash out of deep power-down */
        platform_reset(RESET_AFTER_SUOTA_UPDATE);
    }
    /* an unfinished upload: end the session explicitly (receiver state, firewall
     * window), then the flash goes back to its idle state below */
    suota_guard_disconnected();
    if (suota_flash_idle) {
        suota_flash_idle = 0;
        app_flash_close();
    }
#endif

    user_app_adv_start();
}

void user_on_suotar_status_change(const uint8_t suotar_event)
{
#if (BLE_SUOTA_RECEIVER) && (!SUOTAR_SPI_DISABLE)
    if (suotar_event == SUOTAR_START) {
        /* Runs in app_suotar_start(), after MEM_DEV stored the requested bank and
         * before the first PATCH_DATA block erases anything. */
        uint8_t own, target, bank;

        boot_guard_suota_started();     /* confirms this boot first, then stops the guard */
        recovery_crash_clear();         /* operator intervention; a new image follows */
        own = boot_guard_own_bank();
        /* the target the MEM_DEV wrapper's precondition check found; evaluated here if
         * the session was started without it (defence in depth: no target, no window) */
        target = boot_guard_take_suota_target();
        if (target == 0u && boot_guard_self_ota_check() == SG_PRE_OK)
            target = boot_guard_take_suota_target();
        bank = bg_suota_bank(target, suota_state.suota_image_bank);
        app_dump_cancel();
        (void)own;                      /* only in the log lines */
        if (target) {
            /* never the bank that holds the way back: our own bank while the other one is
             * a verified fallback (we run from SysRAM, so erasing ours is safe; an aborted
             * upload leaves it invalid and the bootloader boots the fallback), the other
             * bank only when it holds nothing bootable (ours stays untouched) */
            arch_printf("suota: bank %d requested, writing to bank %d (%s)\r\n",
                        suota_state.suota_image_bank, bank,
                        target == own ? "ours" : "the free one");
            suota_state.suota_image_bank = bank;
        } else {
            /* not reachable: the MEM_DEV wrapper refuses a session without a target */
            arch_printf("suota: no target bank, the firewall refuses every write\r\n");
        }
        /* firewall: erase/program allowed only inside the target bank from now on */
        if (flash_fw_suota_begin(target)) {
            uint32_t lo, hi;
            flash_fw_suota_window(&lo, &hi);
            arch_printf("suota: flash window 0x%05lx-0x%05lx\r\n", (unsigned long)lo,
                        (unsigned long)hi);
        } else {
            arch_printf("suota: no flash window, writes refused\r\n");
        }
    }

    /* same role as SDK ble_app_ota's release + auto-detect: wake the flash (our helper
     * keeps the driver size at 512 KB; the SUOTA block handler auto-detects itself) */
    app_flash_open();

    if (suotar_event == SUOTAR_END) {
        flash_fw_suota_end();
        /* no deep power-down here: SUOTAR_REBOOT may follow and the SDK then resets
         * directly if the peer is already gone. Powered down at the disconnect. */
        suota_flash_idle = 1;
        app_diag_mark_running();        /* no reset of ours is pending (yet) */
    }
#else
    (void)suotar_event;
#endif
}

void user_catch_rest_hndl(ke_msg_id_t const msgid,
                          void const *param,
                          ke_task_id_t const dest_id,
                          ke_task_id_t const src_id)
{
    /* CUSTS1 messages (writes, notification confirmations, ...) */
    app_gatt_handle_msg(msgid, param, dest_id, src_id);
}
