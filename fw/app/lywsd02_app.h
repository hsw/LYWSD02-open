/* Application hooks shared between the BLE glue (user_app.c), the application core
 * (app_main.c) and the GATT handlers (app_gatt.c). Plain C, no SDK types. */
#ifndef LYWSD02_APP_H
#define LYWSD02_APP_H

#include <stdint.h>
#include <stdbool.h>

/* ---- build variant ------------------------------------------------------------------- */

/* make MINIMAL=1: recovery/diagnostic image "LYWSD02-rec" (BLE, SUOTA, boot guard, vendor
 * service, flash firewall, watchdog; no RTC/sensor/display code, no UART log). */
#ifndef APP_MINIMAL
#define APP_MINIMAL               0
#endif

/* make EINK_TEST=1: FULL test image with the EINK_TEST characteristic (raw e-ink jobs for
 * the live display experiments; the clock face is suspended after the first job). */
#ifndef APP_EINK_TEST
#define APP_EINK_TEST             0
#endif

/* ---- tunables ------------------------------------------------------------------------ */

/* FULL build: RTC, sensor and display are initialised when the recovery window closes
 * (RECOVERY_WINDOW_MS = 10 s after any reset, longer while a HOLD is active, never in
 * safe mode; recovery_logic.h), i.e. with BLE already advertising and after the
 * boot-guard arm at 1 s, so a hang in a peripheral driver is a counted failed boot. */

/* Survived mark: checked at BOOT_GUARD_SURVIVE_MS; it needs BLE up (database with the
 * vendor and SUOTA services complete, advertising started and not refused, or a client
 * connected) and, in FULL, the peripherals started and run for BOOT_GUARD_SURVIVE_MS (about
 * 25 s after a reset). While BLE is not up it is re-checked every APP_BLE_UP_RETRY_MS; a start
 * of advertising counts from the check after the next. If BLE is still not up at
 * APP_BLE_UP_DEADLINE_MS while the guard counts, the firmware resets itself: that boot then
 * counts as failed. The same if BLE was up, goes down before the mark and stays down for
 * APP_BLE_UP_DEADLINE_MS, also in held and safe mode. */
#define APP_BLE_UP_RETRY_MS       1000u
#define APP_BLE_UP_DEADLINE_MS    60000u

/* Sensor measurement interval. Measurements run on the minute ticks (aligned to the
 * RTC), so this must be a multiple of 60 s. */
#define APP_MEAS_INTERVAL_S       60u

/* Advertising interval: APP_ADV_INTERVAL_MS in config/user_config.h. */

/* While a central is connected: refresh the clock characteristic value and notify
 * the T/RH characteristic (if enabled) every this many ms. */
#define APP_CONN_TICK_MS          1000u

/* Show the BLE-connected icon on the display (updated at the next minute tick only;
 * a connection does not trigger an extra e-ink refresh). */
#define APP_SHOW_BLE_ICON         1
/* battery % in the lower-left field; stock leaves it blank (make BATT_PCT=1) */
#ifndef APP_SHOW_BATT_PCT
#define APP_SHOW_BATT_PCT         0
#endif

/* After an e-ink update: 1 = all e-ink pins become inputs (eink_release_pins),
 * 0 = keep the driver's output levels. Panel types LN and A1 always keep them. */
#define APP_EINK_RELEASE_PINS     1

/* ---- application core (app_main.c) ------------------------------------------------- */

/* FULL build only. When the recovery window closes (recovery.c, kernel timer, BLE up):
 * RTC, sensor, first measurement, display (if we drive its panel type), minute tick. */
void app_main_periph_init(void);
/* Display decision from the hardware record (APP_DISP_*), before app_main_periph_init. The
 * panel type comes from app_diag_panel_type(). */
void app_main_set_display_policy(uint8_t disp);
/* End of the boot-guard gesture window (survived mark): normal screen. */
void app_main_guard_window_end(void);
/* app_main_periph_init() has run (RTC/sensor values are meaningful). */
bool app_main_ready(void);

/* Connection state changes (BLE glue). */
void app_main_connected(void);
void app_main_disconnected(void);

/* Current values for the GATT layer. */
typedef struct {
    bool     time_valid;     /* RTC readable and integrity flag (VL) clear */
    uint32_t utc;            /* Unix time from the RTC (meaningful if rtc_ok) */
    bool     rtc_ok;
    int8_t   tz_hours;
    bool     fahrenheit;
    bool     th_valid;
    int16_t  t_centi_c;
    uint8_t  rh_pct;
    uint8_t  batt_pct;
} app_snapshot_t;

/* Reads the RTC (I2C) for a fresh utc. If the display shows no time although there is one
 * now, or the other unit, this starts a display update. */
void app_main_snapshot(app_snapshot_t *s);

/* GATT writes, syntax already checked, only after app_main_ready(). Return 0 only if the RTC
 * took the new value: the time is read back, the settings are acknowledged. After a failed
 * time write the time in the RTC can have changed, fully or in part (then it can also be a
 * wrong one that passes as valid): the next snapshot shows it. */
int  app_main_set_time(uint32_t utc, bool tz_present, int8_t tz_hours);
int  app_main_set_units(bool fahrenheit);

#if APP_EINK_TEST
/* EINK_TEST write (make EINK_TEST=1): one raw e-ink job (format: app_logic.h,
 * app_eink_req_decode). Accepted only after app_main_periph_init() with a panel of type WF,
 * W2 or W3 driven (the test jobs send those types' words) and no e-ink job running; the
 * first well-formed request suspends the clock face until the next reset (also when it is
 * rejected as busy). Returns APP_EINK_W_*. */
enum {
    APP_EINK_W_OK = 0,
    APP_EINK_W_LEN = 1,          /* wrong length for the mode */
    APP_EINK_W_PARAM = 2,        /* mode / flags / pad invalid */
    APP_EINK_W_BUSY = 3,         /* a job (test or clock face) is running: retry later */
    APP_EINK_W_NOT_READY = 4,    /* peripherals not started (window, held, safe mode) or
                                  * panel not driven or of a type without test jobs */
};
uint8_t app_main_eink_test_write(const uint8_t *buf, uint16_t len);
/* EINK_TEST status (APP_EINK_STATUS_LEN bytes, app_eink_status_encode). */
void app_main_eink_test_status(uint8_t *out);
/* EINK_TEST read value: the status, or the sample page chosen by a select write
 * (APP_EINK_PAGE_LEN bytes); out holds APP_EINK_VALUE_MAX bytes. Returns the length. */
#define APP_EINK_VALUE_MAX 34u
uint16_t app_main_eink_test_value(uint8_t *out);
/* Push the EINK_TEST status to the database (app_gatt.c). */
void app_gatt_update_eink_test(void);
#endif

/* ---- GATT (app_gatt.c) -------------------------------------------------------------- */

/* Called when the attribute database is ready (sets the initial values). */
void app_gatt_db_ready(void);
/* Push new readings to the database (+ T/RH notification when connected). */
void app_gatt_update_readings(void);
/* Push boot-guard status (BOOT_STATUS characteristic). */
void app_gatt_update_boot_status(void);
/* Push DIAG alone (e.g. after an e-ink job, for its refresh-wait counters). */
void app_gatt_update_diag(void);
/* Push the RTC's time to the database (reads the RTC over I2C), and the units if they changed. */
void app_gatt_update_time(void);
/* Connected tick: the same, and notify T/RH. */
void app_gatt_conn_tick(void);
/* Disconnect: stop a running DUMP stream and forget its notification state. */
void app_gatt_dump_reset(void);
/* Messages from the CUSTS1 task (via user_catch_rest_hndl). */
void app_gatt_handle_msg(uint16_t msgid, void const *param, uint16_t dest_id,
                         uint16_t src_id);

/* ---- advertising (user_app.c) -------------------------------------------------------- */

/* Replace the advertising payload with one Service Data AD structure
 * (AD type 0x16). svc_data = 16-bit service UUID (little endian) followed by
 * the service data, e.g. BTHome v2: {0xD2, 0xFC, <device info>, <objects...>}.
 * len = number of bytes in svc_data, 2..APP_ADV_SVC_DATA_MAX; len 0 restores
 * the default advertising data. Takes effect immediately while advertising,
 * otherwise at the next advertising start. A payload longer than
 * APP_ADV_SVC_DATA_MAX is rejected (old payload kept, error logged).
 * The device name stays in the scan response. */
#define APP_ADV_SVC_DATA_MAX       26   /* 31 - 3 (flags) - 2 (AD length + type) */
void app_adv_set_payload(const uint8_t *svc_data, uint8_t len);

/* Build the advertising data for the current state into adv (ADV_DATA_LEN bytes): the
 * payload above, or in recovery modes the SUOTA service list + recovery AD
 * (recovery_logic.h rc_adv_ad); *intv_slots = interval in 0.625 ms slots. */
uint8_t app_adv_compose(uint8_t *adv, uint16_t *intv_slots);
/* Apply a changed advert (data, or interval with an advertising restart). */
void app_adv_refresh(void);

/* ---- boot guard (user_app.c) ----------------------------------------------------------- */

/* recovery.c: the peripherals ran BOOT_GUARD_SURVIVE_MS; the survived mark may follow. */
void app_guard_survive_due(void);

/* An upload runs (its flash window is open), or it has ended and the client, whose REBOOT may
 * follow, is still connected: the flash must not go into deep power-down. */
bool app_suota_holds_flash(void);

/* Connection index of the current central (valid while connected). */
uint8_t app_conn_idx(void);
bool    app_is_connected(void);

#endif
