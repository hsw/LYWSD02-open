/* Pure application logic of the LYWSD02-open firmware: no SDK, no hardware access.
 * Compiled into the firmware and into the host unit tests (fw/app/test/).
 * Only <stdint.h>/<stddef.h>/<stdbool.h> and lib/bthome are used. */
#ifndef APP_LOGIC_H
#define APP_LOGIC_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

/* ---- battery ------------------------------------------------------------------- */

/* As stock: VBAT3V channel, ADC attenuator 3x,
 * the SDK's adc_get_vbat_sample() returns the sum of two 10-bit conversions
 * (0..2047 = 0..3.6 V). mV = sample * 3600 / 2047 (truncated, as stock). */
uint16_t app_vbat_sample_to_mv(uint32_t adc_sum);

/* Battery level 0..100 % from the battery voltage as measured by the chip (VBAT3V).
 * The two CR2032 cells most likely feed VBAT through OR-ing diodes (D8/D9, inferred
 * from the PCB), so the measured value is the cell voltage minus a diode drop. The
 * curve is therefore the stock one, which is evaluated on the same chip-side
 * measurement (stock: SDK batt_cal_cr2032() on the ADC sample, breakpoints converted
 * to mV), not a CR2032 datasheet curve. Points (mV -> %), linear in between:
 *   3000 -> 100, 2785 -> 28, 2390 -> 4, 2000 -> 0
 * The stock low-battery icon threshold (2570 mV) maps to ~14 %. To recalibrate, edit
 * the single table app_batt_curve[] in app_logic.c. */
uint8_t app_battery_percent(uint16_t mv);

/* Stock low-battery rule: icon shown when the average of the last 6 measurements is
 * <= 2570 mV, and only once 6 samples have been taken. */
#define APP_BATT_AVG_N        6
#define APP_BATT_LOW_MV       2570u

typedef struct {
    uint16_t mv[APP_BATT_AVG_N];
    uint8_t  count;   /* samples stored, saturates at APP_BATT_AVG_N */
    uint8_t  next;    /* ring index */
} app_batt_avg_t;

void     app_batt_avg_reset(app_batt_avg_t *a);
/* Add a sample, return the average of the stored samples. */
uint16_t app_batt_avg_push(app_batt_avg_t *a, uint16_t mv);
bool     app_batt_is_low(const app_batt_avg_t *a);
/* Battery % shown on the panel: follow `pct` only once it differs from the shown value
 * by >= APP_BATT_PCT_HYST, so ADC noise does not cost a partial refresh every minute.
 * `shown` = APP_BATT_PCT_NONE before the first value. */
#define APP_BATT_PCT_NONE     0xFFu
#define APP_BATT_PCT_HYST     2u
uint8_t  app_batt_pct_hyst(uint8_t shown, uint8_t pct);

/* ---- BD address ------------------------------------------------------------------ */

/* As stock: with a blank OTP address the
 * BD address is bytes 2..7 of the SPI flash unique ID (0x4B, wire order), the first of
 * them being the most significant address byte. `uid` is the SDK's
 * spi_flash_read_unique_id() value (wire byte 0 in bits 63..56). Fills `addr` in the
 * stack's little-endian order (addr[0] = LSB) and returns true; returns false (addr
 * untouched) for an all-0x00 or all-0xFF result, i.e. no usable ID. */
bool app_bdaddr_from_flash_uid(uint64_t uid, uint8_t addr[6]);

/* ---- comfort face ---------------------------------------------------------------- */

/* Stock rule: comfortable when 19.00 <= T < 27.10 degC and
 * 20 <= RH < 86 %. T in 0.01 degC, RH in whole percent. */
bool app_is_comfortable(int16_t t_centi_c, uint8_t rh_pct);

/* ---- unit conversions ------------------------------------------------------------ */

/* 0.01 degC -> 0.1 degC, rounded half away from zero. */
int16_t app_centi_to_deci(int16_t centi);
/* 0.01 %RH -> whole %, rounded, clamped to 0..100. */
uint8_t app_rh_centi_to_pct(uint16_t rh_centi);

/* ---- time ------------------------------------------------------------------------ */

/* Supported UTC offsets in whole hours (stock protocol: int8 hours). */
#define APP_TZ_MIN  (-12)
#define APP_TZ_MAX  (14)
bool app_tz_valid(int8_t tz_hours);

/* Range of the RTC (BM8563, years 2000..2099). */
#define APP_EPOCH_MIN  946684800u    /* 2000-01-01 00:00:00 UTC */
#define APP_EPOCH_MAX  4102444799u   /* 2099-12-31 23:59:59 UTC */
bool app_epoch_valid(uint32_t utc);

/* Local wall-clock hour/minute/second for a UTC epoch and an hour offset. */
void app_local_hms(uint32_t utc, int8_t tz_hours, uint8_t *hour, uint8_t *minute,
                   uint8_t *second);

/* Delay until the next minute boundary in milliseconds for the current second
 * (0..59), plus a small margin so the RTC has rolled over when the timer fires. */
#define APP_MINUTE_MARGIN_MS  50u
uint32_t app_ms_to_next_minute(uint8_t second);

/* Xiaomi clock characteristic ebe0ccb7: uint32 LE Unix time (UTC) + int8 tz hours. */
#define APP_TIME_PAYLOAD_LEN  5
void app_time_encode(uint32_t utc, int8_t tz_hours, uint8_t out[APP_TIME_PAYLOAD_LEN]);
/* Accepts 5 bytes (time + tz) or 4 bytes (time only: *tz_present = false).
 * Returns false for other lengths, an epoch outside the RTC range or an invalid tz. */
bool app_time_decode(const uint8_t *buf, size_t len, uint32_t *utc, int8_t *tz_hours,
                     bool *tz_present);

/* Xiaomi units characteristic ebe0ccbe: 0x01 = degF, 0xFF = degC (stock). 0x00 is
 * also read as degC (LYWSD03MMC convention); other values are rejected. */
#define APP_UNITS_C   0xFFu
#define APP_UNITS_F   0x01u
bool    app_units_decode(uint8_t v, bool *fahrenheit);
uint8_t app_units_encode(bool fahrenheit);

/* Xiaomi live temperature/humidity characteristic ebe0ccc1: int16 LE 0.01 degC + uint8 %. */
#define APP_TH_PAYLOAD_LEN  3
void app_th_encode(int16_t t_centi_c, uint8_t rh_pct, uint8_t out[APP_TH_PAYLOAD_LEN]);

/* ---- settings kept in spare BM8563 registers ---------------------------------------
 * The RTC keeps them across MCU resets (watchdog, SUOTA reboot) and, if the RTC backup
 * cell (B3, inferred) is fitted, across battery swaps. A magic/check pattern tells
 * valid contents from power-on garbage. Registers used while alarms and the countdown
 * timer are disabled:
 *   0x09 minute alarm:  AE=1 | magic(5 bits) << 2 | 0 << 1 | fahrenheit
 *   0x0A hour alarm:    AE=1 | (tz ^ 0x2A) & 0x3F   (check value)
 *   0x0B, 0x0C alarms:  0x80 (disabled)
 *   0x0D CLKOUT:        0x00 (off)
 *   0x0E timer control: 0x03 (timer off, 1/60 Hz)
 *   0x0F timer value:   tz hours (int8)
 * regs[] = registers 0x09..0x0F (7 bytes, as read/written in one burst). */
#define APP_RTC_SETTINGS_REG    0x09u
#define APP_RTC_SETTINGS_LEN    7u

typedef struct {
    int8_t tz_hours;
    bool   fahrenheit;
} app_settings_t;

void app_settings_default(app_settings_t *s);
void app_settings_pack(const app_settings_t *s, uint8_t regs[APP_RTC_SETTINGS_LEN]);
/* Returns false (and fills defaults) if the magic/check bytes do not match. */
bool app_settings_unpack(const uint8_t regs[APP_RTC_SETTINGS_LEN], app_settings_t *s);
/* True if the registers already hold what app_settings_pack() writes for *want. Bits that
 * the chip does not implement are ignored: they need not read back as written. */
bool app_settings_stored(const uint8_t regs[APP_RTC_SETTINGS_LEN], const app_settings_t *want);

/* ---- BTHome advertising payload ---------------------------------------------------- */

typedef struct {
    bool     th_valid;      /* SHTC3 read succeeded */
    int16_t  t_centi_c;
    uint16_t rh_centi;
    bool     batt_valid;    /* GPADC read done */
    uint16_t batt_mv;
    uint8_t  batt_pct;
} app_readings_t;

/* Service data for app_adv_set_payload(): UUID 0xFCD2 (LE) + BTHome v2 payload
 * (device info 0x40, packet id, battery %, temperature 0.01 C, humidity 0.01 %,
 * voltage mV). Invalid readings are omitted. Returns the length (<= cap) or 0. */
size_t app_build_bthome_svc_data(const app_readings_t *r, uint8_t packet_id,
                                 uint8_t *out, size_t cap);

/* ---- advertising that ended with an error ------------------------------------------- */

/* Delay before the next try. *fails counts the tries that failed in a row (the caller sets it
 * to 0 when advertising works again): the first APP_ADV_RETRY_FAST delays are short, then
 * once a minute without an end. A try that fails is a wake-up and about 7000 instructions, and
 * the radio stays off: less than the advertising event every 5 s that is missing meanwhile. */
#define APP_ADV_RETRY_MS      1000u
#define APP_ADV_RETRY_SLOW_MS 60000u
#define APP_ADV_RETRY_FAST    5u
uint32_t app_adv_retry_ms(uint8_t *fails);

/* ---- DIAG characteristic (6e440004) ------------------------------------------------ */

/* Flash size in bytes from a JEDEC ID (manufacturer << 16 | type << 8 | capacity): the
 * capacity byte is log2(size) for the common SPI NOR families. 0 if implausible
 * (no answer 0x000000/0xFFFFFF, or capacity outside 64 KB..16 MB). */
uint32_t app_flash_size_from_jedec(uint32_t jedec);

enum {
    APP_RESET_UNKNOWN = 0,
    APP_RESET_POR     = 1,  /* power-on / battery insertion / brown-out */
    APP_RESET_WDOG    = 2,  /* watchdog (incl. HardFault -> forced NMI) or RST pin */
    APP_RESET_SW      = 3,  /* our REBOOT/ROLLBACK, or a reset after SUOTA started */
};

/* Marker kept in uninitialised retained RAM across non-power-on resets. */
#define APP_RESET_MARK_RUN     0x52554E21u  /* "RUN!": set at boot */
#define APP_RESET_MARK_SW      0x53575253u  /* "SWRS": set just before our own reset */

/* por_timer_at_reset: POR_TIMER_REG value seen at boot (reset value 0x18 only after a
 * power-on reset; the firmware writes another value once booted). */
uint8_t app_reset_cause(uint16_t por_timer_at_reset, uint32_t mark, uint32_t mark_inv);

#define APP_DIAG_FORMAT        4u
#define APP_DIAG_V1_LEN        12u      /* format 1 = prefix of format 2 (byte 0 differs) */
#define APP_DIAG_V2_LEN        24u      /* format 2 = prefix of format 3 (byte 0 differs) */
#define APP_DIAG_V3_LEN        28u      /* format 3 = prefix of format 4 (byte 0 differs) */
#define APP_DIAG_LEN           34u
#define APP_DIAG_RTC_NO_ANSWER 0xFFu    /* byte 8 when the RTC did not answer at boot */

/* byte 21: display state */
enum {
    APP_DISP_PENDING = 0,      /* peripherals not initialised yet (first seconds of a boot) */
    APP_DISP_DRIVEN = 1,       /* a panel type our driver has: driven (the type is in byte 20) */
    APP_DISP_SKIP_TYPE = 2,    /* hardware record names another panel type: not driven */
    APP_DISP_SKIP_NOREC = 3,   /* hardware record unreadable / blank: not driven */
    APP_DISP_NONE = 4,         /* MINIMAL build: no display code */
};
/* byte 22: build flags */
#define APP_BUILD_MINIMAL      0x01u
#define APP_BUILD_DEV_DEBUG    0x02u
#define APP_BUILD_DEEP_PD      0x04u
#define APP_BUILD_PRINTF       0x08u
#define APP_BUILD_DUMP         0x10u    /* DUMP characteristics compiled in */
#define APP_BUILD_RECOVERY_TEST 0x20u   /* test image: CONTROL "FAULT" (make RECOVERY_TEST=1) */
#define APP_BUILD_EINK_TEST    0x40u    /* test image: EINK_TEST characteristic (make EINK_TEST=1) */
#define APP_BUILD_BATT_PCT     0x80u    /* battery % on the panel (make BATT_PCT=1) */
/* byte 23: boot progress */
#define APP_PROG_EARLY_GUARD   0x01u    /* boot_guard_boot() ran from periph_init */
#define APP_PROG_DB_READY      0x02u    /* BLE database complete, vendor + SUOTA services added */
#define APP_PROG_ADVERTISING   0x04u    /* advertising was started */
#define APP_PROG_PERIPH        0x08u    /* RTC / sensor / display initialised (FULL) */
#define APP_PROG_SURVIVED      0x10u    /* this boot passed the survived check */
#define APP_PROG_STACK_RESET   0x20u    /* BLE stack reset done (GAPM_SET_DEV_CONFIG complete),
                                         * boot timers re-armed */
#define APP_PROG_GUARD_TIMER   0x40u    /* the guard timer fired: arm step ran */

typedef struct {
    uint32_t jedec;
    uint8_t  rtc_vl;           /* 0/1, APP_DIAG_RTC_NO_ANSWER */
    uint8_t  reset_cause;
    uint16_t batt_mv;
    uint16_t fw_refused;       /* flash firewall refusals */
    uint32_t fw_last_addr;     /* 0xFFFFFFFF = none */
    uint8_t  fw_last_op;       /* FFW_OP_* */
    uint8_t  hw0, hw1;         /* hardware record 0x38400 bytes 0, 1 (0xFF if unread) */
    uint8_t  display;          /* APP_DISP_* */
    uint8_t  build;            /* APP_BUILD_* */
    uint8_t  progress;         /* APP_PROG_* */
    uint8_t  rc_mode;          /* RC_MODE_* (recovery_logic.h) */
    uint8_t  crash_count;      /* consecutive watchdog/fault resets, now */
    uint8_t  rc_flags;         /* RC_CB_* | RC_F_* (recovery_logic.h) */
    uint8_t  crash_at_boot;    /* the counter as evaluated at this boot */
    uint16_t eink_busy_end;    /* e-ink refresh waits ended by the BUSY wake */
    uint16_t eink_cap_end;     /* armed refresh waits ended by the ceiling timer; A1: updates
                                * given up on BUSY */
    uint16_t eink_not_armed;   /* refresh waits with BUSY already high at DRF (fixed wait) */
} app_diag_t;

/* How an e-ink refresh wait that could use BUSY ended (WF, LN panel, busy_wait on; never the
 * other panel types or the EINK_TEST raw jobs): the DIAG format 4 counters, in this order.
 * On A1 only the second one is used: +1 per update given up because BUSY stayed low. */
enum {
    APP_EINK_WAIT_BUSY = 0,      /* armed after DRF, ended by the BUSY wake */
    APP_EINK_WAIT_CAP = 1,       /* armed after DRF, ended by the ceiling timer; A1 gave up */
    APP_EINK_WAIT_NOT_ARMED = 2, /* BUSY read high at DRF: nothing armed, fixed wait */
    APP_EINK_WAIT_KINDS = 3,
};

/* c + 1, saturating at 0xFFFF (the DIAG u16 counters) */
uint16_t app_count_sat16(uint16_t c);

/* DIAG, format 4 (34 bytes; format 3 = bytes 0..27 with byte 0 = 3, format 2 = bytes
 * 0..23 with byte 0 = 2, format 1 = bytes 0..11 with byte 0 = 1):
 * [0] format (4), [1..3] JEDEC manufacturer/type/capacity, [4..7] flash size u32 LE,
 * [8] RTC VL at boot (0/1, 0xFF = no answer), [9] reset cause, [10..11] battery mV LE,
 * [12..13] flash firewall refusals u16 LE (saturating), [14..17] address of the last
 * refusal u32 LE (0xFFFFFFFF none), [18] its operation (0 none, 1 erase, 2 program,
 * 3 chip erase, 4 status/config register write, 5 bare write-enable, 6 read beyond
 * 0x80000),
 * [19] hardware record byte 0, [20] byte 1 (panel type = high nibble), [21] display
 * state (APP_DISP_*), [22] build flags (APP_BUILD_*), [23] boot progress (APP_PROG_*),
 * [24] recovery mode (RC_MODE_*: 0 normal, 1 window, 2 held, 3 held/debounce, 4 safe),
 * [25] crash counter now (consecutive watchdog/fault resets), [26] recovery flags
 * (bit0 crash record valid at boot, bit1 safe mode at boot, bit2 HOLD accepted, bit3
 * RESUME received, bit4 counter cleared after the clean run, bit5 peripherals ran the
 * survive time), [27] crash counter at boot,
 * [28..29] e-ink refresh waits ended by the BUSY wake, [30..31] armed waits ended by the
 * ceiling timer, [32..33] waits with BUSY already high at DRF (nothing armed): u16 LE
 * each, saturating, zeroed at every boot (0 in MINIMAL, which has no e-ink) */
void app_diag_encode(const app_diag_t *d, uint8_t out[APP_DIAG_LEN]);

/* ---- hardware-config record (flash 0x38400, read-only) ------------------------------- */

#define APP_HWCFG_ADDR         0x38400u
#define APP_HWCFG_LEN          9u
/* panel type = byte 1, high nibble; the ones the driver has (= EINK_PANEL_*, eink.h) */
#define APP_PANEL_WF           0u
#define APP_PANEL_LN           1u
#define APP_PANEL_W2           2u
#define APP_PANEL_W3           3u
#define APP_PANEL_A1           6u

/* Display decision from the record (read_ok = the flash read succeeded): APP_DISP_DRIVEN
 * for the panel types above; APP_DISP_SKIP_NOREC for a failed read or a blank record (all
 * 0xFF or all 0x00); APP_DISP_SKIP_TYPE for every other type (stock shows nothing on
 * those either). */
uint8_t app_hwcfg_display(bool read_ok, const uint8_t rec[APP_HWCFG_LEN]);

/* ---- memory dump (DUMP_REQ 6e440005 / DUMP_DATA 6e440006) ---------------------------- */

#define APP_DUMP_REQ_LEN       7u       /* region u8, offset u32 LE, length u16 LE */
#define APP_DUMP_HDR_LEN       5u       /* status u8, offset u32 LE */
#define APP_DUMP_VAL_MAX       240u     /* DUMP_DATA value: min(ATT MTU - 3, 240) */

enum {
    APP_DUMP_FLASH = 0,        /* SPI flash 0..0x7FFFF, read through the driver */
    APP_DUMP_ROM = 1,          /* mask ROM 0x07F00000, 128 KB */
    APP_DUMP_OTP = 2,          /* OTP 0x07F80000, 64 KB, controller in manual-read mode */
    APP_DUMP_REGS = 3,         /* fixed register table, 6-byte records (addr u32, val u16) */
    APP_DUMP_NREGIONS = 4,
};

enum {
    APP_DUMP_OK = 0,
    APP_DUMP_BAD_REQ = 1,      /* length 0 */
    APP_DUMP_BAD_REGION = 2,
    APP_DUMP_RANGE = 3,        /* offset + length beyond the region */
    APP_DUMP_BUSY = 4,         /* a SUOTA session owns the flash */
    APP_DUMP_READ_ERR = 5,
    APP_DUMP_UNAVAIL = 6,      /* region not available in this build */
    APP_DUMP_NONE = 0xFF,      /* no request yet */
};

#define APP_DUMP_FLASH_SIZE    0x80000u
#define APP_DUMP_ROM_BASE      0x07F00000u
#define APP_DUMP_ROM_SIZE      0x20000u
#define APP_DUMP_OTP_BASE      0x07F80000u
#define APP_DUMP_OTP_SIZE      0x10000u
#define APP_DUMP_REG_REC       6u

typedef struct {
    uint8_t  region;
    uint32_t offset;
    uint16_t length;
} app_dump_req_t;

/* Parse and bounds-check a request. region_size[] = size of each region (0 = not
 * available). Returns APP_DUMP_OK or the status to report. Never overflows:
 * offset + length is compared without wrap-around. */
uint8_t app_dump_parse(const uint8_t *buf, uint16_t len, const uint32_t region_size[],
                       app_dump_req_t *r);

/* Bytes of the next chunk: min(remaining, cap - APP_DUMP_HDR_LEN), 0 if cap is too small. */
uint16_t app_dump_chunk_len(uint32_t remaining, uint16_t cap);

/* Chunk capacity for an ATT MTU: min(mtu - 3, APP_DUMP_VAL_MAX). */
uint16_t app_dump_cap(uint16_t mtu);

#if defined (APP_EINK_TEST) && APP_EINK_TEST
/* ---- e-ink test jobs (EINK_TEST 6e440007, make EINK_TEST=1 only) ---------------------
 * Write (with response), one raw job:
 *   [0] mode   1 partial, 2 full (stock two-pass), 3 clear (full refresh of an all-off frame),
 *              4 read (controller read-back), 5 select what the read value shows
 *   [1] flags  bit0 no reset before the partial (no eink_init pulse, no step-0 pulse;
 *              pins set to their idle levels without an RST edge) = stock's minute update,
 *              bit1 no PON (partial), bit2 write plane 0x1C [plane2, pad] right before 0x18
 *              (partial), bit3 release the pins to inputs after the job, as our production
 *              firmware does (any mode), bit4 deep sleep: DSLP 07 A5 after the final POF
 *              (any mode), bit5 sample P0_7 from DRF to POF, bit6 also read FLG (0x71)
 *              at each sample (needs bit5), bit7 that FLG read uses the dummy-bit framing
 *              (needs bit6); full/clear accept bits 3..7 only
 *   [2] pad    partial: 18th byte of each plane (stock 0xFF); full/clear: must be 0xFF
 *   [3..19]    17-byte frame (segment k = bit 0x80 >> (k & 7) of byte k >> 3, 1 = on)
 *   [20..36]   17-byte plane-2 frame, present iff flags bit2 (partial only)
 * Read (mode 4): [4, rflags, cmd, n]: one command word, then n (1..8) bytes read back
 *   (eink_read; rflags bit0 dummy bit, bit1 9-bit read words). cmd must be on the read
 *   list (app_eink_read_cmd_ok), never an action opcode. Result in the status.
 * Select (mode 5): [5, page]: page 0 = status (default, and after every other write),
 *   1..APP_EINK_PAGES (3) = sample events, 8 per page (app_eink_page_encode). Not a job.
 * Lengths: partial 20 or 37, full 20, clear 3, read 4, select 2. Wrong length:
 * APP_EINK_ERR_LEN; anything else invalid: APP_EINK_ERR_PARAM. */
#define APP_EINK_FRAME_LEN     17u
#define APP_EINK_HDR_LEN       3u
#define APP_EINK_REQ_MAX       (APP_EINK_HDR_LEN + 2u * APP_EINK_FRAME_LEN)   /* 37 */

#define APP_EINK_MODE_PARTIAL  1u
#define APP_EINK_MODE_FULL     2u
#define APP_EINK_MODE_CLEAR    3u
#define APP_EINK_MODE_READ     4u
#define APP_EINK_MODE_SELECT   5u
#define APP_EINK_F_NO_RESET    0x01u
#define APP_EINK_F_NO_PON      0x02u
#define APP_EINK_F_PLANE2      0x04u
#define APP_EINK_F_RELEASE     0x08u
#define APP_EINK_F_DEEP_SLEEP  0x10u
#define APP_EINK_F_SAMPLE      0x20u
#define APP_EINK_F_SAMPLE_FLG  0x40u
#define APP_EINK_F_FLG_DUMMY   0x80u
#define APP_EINK_F_ALL         0xFFu
#define APP_EINK_F_FULL_OK     (APP_EINK_F_RELEASE | APP_EINK_F_DEEP_SLEEP | APP_EINK_F_SAMPLE | \
                                APP_EINK_F_SAMPLE_FLG | APP_EINK_F_FLG_DUMMY)
#define APP_EINK_READ_LEN      4u
#define APP_EINK_READ_MAX      8u
#define APP_EINK_R_DUMMY       0x01u
#define APP_EINK_R_NINE        0x02u
#define APP_EINK_R_ALL         0x03u
#define APP_EINK_SELECT_LEN    2u
#define APP_EINK_FLG_CMD       0x71u   /* UC81xx FLG, read during sampling */

enum { APP_EINK_OK = 0, APP_EINK_ERR_LEN = 1, APP_EINK_ERR_PARAM = 2 };

typedef struct {
    uint8_t mode, flags, pad;             /* read: pad = cmd; select: flags = page */
    uint8_t rn;                           /* read: bytes to read */
    uint8_t frame[APP_EINK_FRAME_LEN];
    uint8_t plane2[APP_EINK_FRAME_LEN];   /* zero unless APP_EINK_F_PLANE2 */
} app_eink_req_t;

/* Read list: opcodes that are reads in a known controller family. UC81xx: 0x70 REV,
 * 0x71 FLG, 0x40 TSC; SSD16xx: 0x2D display option, 0x2E user ID, 0x2F status (their
 * meaning on this UC81xx-like part is unknown). Nothing else is ever sent by a read. */
bool    app_eink_read_cmd_ok(uint8_t cmd);

uint8_t app_eink_req_decode(const uint8_t *buf, uint16_t len, app_eink_req_t *r);

/* The job pulses RST before it starts (full, clear, a partial without NO_RESET). */
bool    app_eink_req_resets(const app_eink_req_t *r);
/* Panel-state gate. After DSLP only a reset pulse wakes the controller: with the panel in
 * deep sleep a job that does not reset it (a NO_RESET partial, a read) is refused
 * (APP_EINK_ERR_DSLP). A read also needs the pins driven by an earlier test job without
 * RELEASE (RST known high, controller out of reset), else APP_EINK_ERR_PANEL. Select is
 * never refused. */
#define APP_EINK_ERR_DSLP      3u
#define APP_EINK_ERR_PANEL     4u
uint8_t app_eink_req_check_panel(const app_eink_req_t *r, bool panel_dslp, bool pins_driven);

/* Status (EINK_TEST read value, page 0, 25 bytes; format 2 was bytes 0..9, format 1 0..8):
 *   [0] format 3
 *   [1] state: 0 no test job yet (clock face running), 1 job running,
 *       2 idle, clock face suspended until a reset
 *   [2] last result (APP_EINK_RES_*)
 *   [3] jobs accepted, [4] jobs completed, [5] writes rejected (u8, saturating)
 *   [6] mode, [7] flags, [8] pad of the last accepted job (read: 4, rflags, cmd)
 *   [9] panel: bit0 the controller is in deep sleep (DSLP sent, no reset pulse since;
 *       a NO_RESET partial or a read is refused, APP_EINK_RES_REJ_DSLP), bit1 pins
 *       driven by a test job (a read is allowed)
 *   [10] last read: cmd, [11] rflags, [12] n (0 = no read yet), [13..20] the bytes
 *   [21] sample events stored (0..APP_EINK_EV_MAX), [22] sample flags: bit0 the event
 *       buffer filled up (later changes lost), bit1 no free timer (sampling cut short)
 *   [23..24] samples taken, u16 LE (every 50 ms tick plus the DRF and POF samples) */
#define APP_EINK_STATUS_LEN    25u
#define APP_EINK_STATUS_FORMAT 3u
#define APP_EINK_PANEL_DSLP    0x01u
#define APP_EINK_PANEL_DRIVEN  0x02u
#define APP_EINK_SMP_FULL      0x01u
#define APP_EINK_SMP_NO_TIMER  0x02u
enum { APP_EINK_ST_NONE = 0, APP_EINK_ST_BUSY = 1, APP_EINK_ST_IDLE = 2 };
enum {
    APP_EINK_RES_NONE = 0,
    APP_EINK_RES_DONE = 1,          /* last job completed */
    APP_EINK_RES_REJ_BUSY = 2,      /* rejected: a job (test or clock face) was running */
    APP_EINK_RES_REJ_BAD = 3,       /* rejected: length or parameters */
    APP_EINK_RES_REJ_NOT_READY = 4, /* rejected: peripherals not started / panel not driven */
    APP_EINK_RES_ABORTED = 5,       /* no kernel timer for the next step: job abandoned */
    APP_EINK_RES_RUNNING = 6,       /* last job accepted and still running */
    APP_EINK_RES_REJ_DSLP = 7,      /* rejected: needs a reset, the panel is in deep sleep */
    APP_EINK_RES_REJ_PANEL = 8,     /* rejected: read before a test job drove the pins */
};

typedef struct {
    uint8_t  state, result, accepted, completed, rejected, mode, flags, pad, panel;
    uint8_t  rcmd, rflags, rn, rdata[APP_EINK_READ_MAX];
    uint8_t  ev_count, smp_flags;
    uint16_t smp_taken;
} app_eink_status_t;

void app_eink_status_encode(const app_eink_status_t *s, uint8_t out[APP_EINK_STATUS_LEN]);

/* Sample events: a sample is stored when it is the first of a pass (at DRF), the last
 * (just before POF), or differs from the previous sample (P0_7, FLG valid, FLG value).
 *   t_ms  ms since this pass's DRF (kernel timer, 10 ms resolution)
 *   info  bit0 P0_7 level, bit1 FLG valid, bit2 first of pass, bit3 last of pass,
 *         bit4 pass 2 (second pass of a full refresh)
 *   flg   FLG byte if valid, else 0 */
#define APP_EINK_EV_MAX        24u   /* retained RAM (RET_DATA) is tight */
#define APP_EINK_EV_PER_PAGE   8u
#define APP_EINK_PAGES         (APP_EINK_EV_MAX / APP_EINK_EV_PER_PAGE)
#define APP_EINK_EV_P07        0x01u
#define APP_EINK_EV_FLG        0x02u
#define APP_EINK_EV_FIRST      0x04u
#define APP_EINK_EV_LAST       0x08u
#define APP_EINK_EV_PASS2      0x10u
#define APP_EINK_SAMPLE_MS     50u
typedef struct { uint16_t t_ms; uint8_t info, flg; } app_eink_ev_t;

/* Page p (1..APP_EINK_PAGES): [0] 0x10 + p, [1] events stored, [2..33] events
 * (p - 1) * 8 .. +7, 4 bytes each (t_ms LE, info, flg), zeros past the last one. */
#define APP_EINK_PAGE_LEN      (2u + 4u * APP_EINK_EV_PER_PAGE)   /* 34 */
void app_eink_page_encode(uint8_t page, const app_eink_ev_t *ev, uint8_t count,
                          uint8_t out[APP_EINK_PAGE_LEN]);
/* Append a sample to the event buffer if it must be kept (see above). prev_valid: an
 * earlier sample of this job exists, prev = its info/flg. Returns the new count; sets
 * APP_EINK_SMP_FULL in *smp_flags when a kept sample does not fit. */
uint8_t app_eink_ev_add(app_eink_ev_t *ev, uint8_t count, const app_eink_ev_t *smp,
                        bool prev_valid, const app_eink_ev_t *prev, uint8_t *smp_flags);
#endif

#endif
