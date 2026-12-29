# LYWSD02-open: firmware behaviour

What the open firmware (`fw/`) does at run time. Build, memory layout and TODOs are in
`fw/README.md`; the stock BLE API it partly mirrors is in `docs/ble-api.md`.

## Overview

| Area | Behaviour |
|---|---|
| Boot | recovery first: the boot guard runs inside the first `periph_init()` (before the kernel and BLE), then the BLE database and advertising come up; RTC, sensor and display are initialised when the 10 s recovery window closes (later with `HOLD`, never in safe mode; see "Boot order" and "Recovery window, HOLD and safe mode"). No image logs on UART by default; a `UART_LOG=1` debug build prints a boot banner on UART2 (P0_4, 115200 8N1): firmware/SDK version, reset cause, flash JEDEC ID/size, hardware record, guard state. Field diagnostics: DIAG / BOOT_STATUS over BLE |
| Variants | `make` = FULL production image `LYWSD02-open`; `make MINIMAL=1` = recovery image `LYWSD02-rec`: BLE, SUOTA, boot guard, flash firewall, control service (BOOT_STATUS, CONTROL, DIAG, DUMP), watchdog; no RTC/sensor/display code, no UART log (not even with `UART_LOG=1`), no pin driven except the SPI flash. Test images (never for daily use): `RECOVERY_TEST=1` (CONTROL `FAULT`), `EINK_TEST=1` (raw e-ink jobs, see "e-ink test image") |
| Clock | BM8563 RTC, UTC; local time = UTC + timezone (whole hours, stored in the RTC) |
| Measurement | SHTC3 temperature/humidity + battery voltage (GPADC) every `APP_MEAS_INTERVAL_S` = 60 s, on the minute tick |
| Advertising | connectable, every `APP_ADV_INTERVAL_MS` = 5000 ms (MINIMAL: 1500 ms; 100 ms in the recovery window / held / debounce); BTHome v2 service data in the advert (recovery Service Data instead while the peripherals are held off), name `LYWSD02-open` in the scan response |
| GATT | Xiaomi-compatible clock/units/T-RH/battery subset (`ebe0ccb0`), our control service (`6e440001`), SUOTA (`0xFEF5`), DIS |
| Display | updated every minute: partial refresh, full refresh at :00 and :30 (left out if the RTC does not give the time then, see "Display") |
| Updates | SUOTA receiver (dual bank; into our own bank, or into the other one if that holds nothing bootable; self-OTA preconditions); flash firewall on every erase/program; boot guard for rollback to the other (stock) bank |
| Sleep | extended sleep between events, all RAM retained; every timer is an `app_easy_timer` (kernel timer, sleep-compatible) |
| Watchdog | SDK watchdog enabled (production build: timeout → NMI → software reset → boot ROM) |
| Crash loop | 3 watchdog/HardFault resets in a row (counted in retained RAM, no flash write) → safe mode: BLE only, peripherals never started, until `RESUME` or a power-on reset |

## Boot order

Recovery first: everything needed to get back to stock (boot guard, BLE, SUOTA, the
control service) comes up before any peripheral driver runs.

1. Boot ROM → secondary bootloader → our image in SysRAM → `Reset_Handler` →
   `SystemInit` → newlib `_start` → `main` → `system_init()` (SDK: watchdog start,
   `GPIO_init`, reset indication, DCDC, XTAL16M trim check, OTP header read,
   `arch_rom_init`) → `periph_init()`.
2. `periph_init()` (ours): peripheral power domain, `patch_func`, UART (only with `UART_LOG=1`),
   SPI flash driver size 0x80000 + SPI init, pads (SPI flash pins; FULL also the HAL's
   I2C/e-ink pins as inputs/released), pad latch. Then, on the first call of a boot
   only, `app_diag_early()` (reset cause, POR marker, JEDEC) and `boot_guard_boot()`
   (layout, counters, rollback, immediate arm after a non-power-on reset). Only the SPI
   flash driver, registers and pure logic run here: no kernel, heap or UART.
3. SDK: BLE stack init, `app_init`, then `user_app_init()`: reads the hardware record at
   0x38400 (read-only, decides the display), prints the banner, starts the guard timer
   and the recovery window (`recovery_start()`). The SDK then resets the BLE stack
   (`GAPM_RESET_CMD` → HCI_Reset → ROM `rwip_reset()` → `ke_flush()`), which drops every
   kernel timer and message pending at that point, so the timers started in
   `user_app_init()` are re-armed with their full delay in
   `user_app_on_set_dev_config_complete()`, the first callback after that reset (DIAG
   progress bit5). The timers armed in `user_app_init()` remain as a fallback for a stack
   whose reset never happens. The database is created, advertising starts (100 ms
   interval, recovery Service Data, see "Recovery window, HOLD and safe mode").
4. 1 s: attempt bit (power-on boots); the background CRC check of the banks starts
   (2 KB per 10 ms kernel tick, about 0.7 s for the stock bank). 10 s (FULL, end of the recovery window; later
   after a `HOLD`, never in safe mode): `app_main_periph_init()` (deferred by one 10 ms
   kernel tick): RTC, sensor, first measurement, display (panel types 0, 1, 2,
   3 and 6; on any other type, or without a readable record, no display pin is touched),
   minute tick.
5. Survived bit at the first guard check (15 s, then every second while BLE is not up)
   where the database holds the vendor and SUOTA services, advertising was started before the
   previous check and not refused (or a client is connected) and, in FULL, the peripherals have
   run 15 s (`BOOT_GUARD_SURVIVE_MS`): normally ≈ 25 s after reset. After 60 s without BLE the
   firmware resets itself so the boot counts as failed. MINIMAL keeps the 15 s mark.

A hang or fault in a peripheral driver therefore happens with BLE already advertising
and with the attempt already recorded (non-power-on boots at step 2, power-on boots at
1 s); the watchdog reset that follows is a non-power-on boot and arms immediately.

**Code that runs before the attempt is recorded** (addresses from the map of one
FULL build; MINIMAL is the same SDK code at slightly different addresses):

| Function | Address | Size | Owner |
|---|---|---|---|
| boot ROM, secondary bootloader (flash 0x0) | ROM / flash | — | chip / stock |
| `Reset_Handler` (.data copy, .bss/retention zeroing) | 0x07FC0660 | 0x68 | SDK startup |
| `SystemInit` | 0x07FC06C8 | 0x44 | SDK startup |
| `_start` (`_mainCRTStartup`), `__libc_init_array` | 0x07FC05B4, 0x07FCC674 | 0x68 + 0x48 | newlib |
| `main` up to `system_init()` | 0x07FC070C | part of 0x1B8 | SDK |
| `system_init` (incl. inlined `wdg_init`, DCDC set-up, `xtal16m_calibration_check`), `set_xtal16m_trim_value` | 0x07FC0D68, 0x07FC0D0C | 0x1A0 + 0x5C | SDK |
| `GPIO_init` (empty in production) | 0x07FC1A34 | 2 | SDK |
| `hw_otpc_init` (inline), `hw_otpc_manual_read_on`, `otp_hdr_get_bd_address`, `hw_otpc_disable` | 0x07FC1BC4, 0x07FC25FC, 0x07FC1B60 | 0x14 + 0x10 + 0x64 | SDK |
| `arch_rom_init` (`patch_global_vars_init`, `memcpy` of ROM tables) | 0x07FC08C4 | 0xE4 | SDK |
| `periph_init` | 0x07FC9050 | 0x74 | ours |
| `patch_func` (ROM patch unit) | 0x07FC0FB4 | 0x44 | SDK |
| `__wrap_spi_flash_configure_env`, `spi_initialize` | 0x07FC7F7C, 0x07FC1D18 | 0x10 + 0x5C | ours + SDK |
| `set_pad_functions` → `GPIO_ConfigurePin` (+ FULL: `hal_da14585_i2c_release_all`, `hal_da14585_restore_pads`) | 0x07FC9000, 0x07FC1A8C | 0x4E + 0x2A (+0x18 +0x3C) | ours + SDK |
| `app_diag_early` | 0x07FC54D4 | 0xC4 | ours |

About 1.4 KB of SDK/newlib code and ~0.5 KB of ours (MINIMAL: ~0.4 KB, no HAL)
run before `boot_guard_boot`. None of it calls the BLE ROM, the kernel or a peripheral
driver of ours. The loops that wait on hardware are the one for the peripheral power domain
in `periph_init` (`PER_IS_UP`), two for a clock switch while the SDK sets the XTAL16M trim, and
the polls of the SPI driver when `app_diag_early` reads the JEDEC ID. A hang there is reset by
the watchdog (it is started first in `system_init`) but is **not counted** by the guard. This is
the residual brick risk: an image that hangs there on every boot keeps being chosen by the
bootloader, the gesture cannot help, and only SWD would recover it. It is mitigated by
keeping this window to SDK start-up code (the stock firmware runs an older version of
the same code at every boot), plus ~0.5 KB of ours (pin setup, a JEDEC read), and by
running the same path in the emulator (`tools/emu`) for the exact artifact.

## Timing

All periodic work hangs off a few kernel timers (`app_easy_timer`, 10 ms ticks):

| Timer | Period | Work |
|---|---|---|
| minute | aligned to the RTC: fires up to about 1.05 s after the full minute. It is set to 50 ms after the minute, but the RTC gives whole seconds only, so it comes a little later each time, until it finds second 1 and is set back (computed from the RTC seconds, re-read and re-aligned every minute, after an accepted clock write, and when the time comes back after `--:--`; 60 s after the last tick if the RTC does not answer or holds no valid date. A date with the VL flag set is not shown, but its seconds still align the timer) | read RTC, measure (every 60 s), request a display update |
| e-ink | per driver step (`eink_job_step` returns the delay to the next step); on WF and LN the refresh wait also ends on BUSY (P0_7) high, through the wake-up controller | drives one non-blocking e-ink job, the CPU sleeps between steps. WF: partial ≈ 1.4 s (100 + ~1200 on BUSY + 100 ms; at most 100 + 2500 + 100), full ≈ 4.2 s (at most 8.6 s). Other types: see the table in "Display" |
| boot guard | 1 s, then 15 s (re-checked every 1 s while BLE is not up) after boot | arm (power-on boots only; other resets arm at boot) / survived mark, once BLE is up and (FULL) the peripherals ran 15 s, ≈ 25 s after reset; 60 s without BLE before the mark → reset (counted as a failed boot). See "Rollback & recovery" |
| bank CRC check | every 10 ms from 1 s after boot until done (≈ 36 steps for the 70 KB stock bank, ≈ 0.1 M instructions each); again after a `MEM_DEV` refused with 0x20 | CRC32 of the other bank's code, and of our own bank's when the other one is free; results kept for SUOTA (BOOT_STATUS byte 30 bit6/bit7). See "Self-OTA preconditions" |
| recovery | 10 s window after every reset (FULL); 10 s debounce after a `HOLD` client disconnects; 15 s after the peripheral start (survive due); 35 min after the peripheral start (crash counter cleared), timed in 5 steps of 7 min | see "Recovery window, HOLD and safe mode" |
| peripherals | once, at the end of the recovery window + 10 ms (FULL) | RTC, sensor, first measurement, display (panel type check), minute tick |
| connection | 1 s while a central is connected (the clock and units characteristics also at the connection itself) | refresh the clock characteristic, and units if they changed; notify T/RH (if enabled by the central) |
| advertising | only after it ended with an error and no client is connected: 1 s, after five failures in a row 60 s | starts it again, see "Advertising" |
| reset | 500 ms after a `REBOOT`/`ROLLBACK` write | reset (lets the write response go out first) |

Display requests are coalesced: a request while a job runs is remembered (a full
request wins over a partial one) and started when the job ends.

## Measurement

* **SHTC3** (I2C 0x70 on the sensor bus, power on P2_1): normal-mode measurement,
  temperature in 0.01 °C and RH in 0.01 %. On a read error the reading is marked
  invalid: blanks on the display, omitted from the advert. A client then reads 0.00 °C and
  0 % (the stock format has no "invalid") and gets no T/RH notifications until a measurement
  succeeds again. The same holds before the first measurement.
* **Order, no busy wait.** The minute tick (and the peripheral start) reads the battery
  first, before it starts a display job, then sends the SHTC3 measure command (`0x7866`,
  no clock stretching) and starts the display job (WF, W2, W3: panel reset, PON; LN: the same;
  A1: its init words). The chip sleeps through the job's first wait of 100 ms; the next step
  reads the SHTC3 result (ready after ≤ 12.1 ms), publishes all readings at once (advert,
  GATT, DIAG battery) and renders the frame with them before sending it. The measurement
  thus costs no wake of its own. The panel is normally off while the battery is read. It may
  be powered if a job is still running (say, for new units just before the tick), or if the last
  one did not switch it off: it found no free timer, or the panel ignored the power-off (see
  "Refresh wait on BUSY" in "Display"). If no job starts on that tick (a
  job is still running, the panel is not driven, or the face is suspended in the e-ink test
  image) a 20 ms kernel timer reads the result instead. Until then every reader sees the previous
  complete set of readings. Each measurement
  is about 100 ms later than the tick (the first one, after a reset, likewise).
* **Battery**: `adc_get_vbat_sample(false)` (VBAT3V input, 3x attenuator, offset
  calibrated), mV = sample × 3600 / 2047 — the same path as the stock
  `battery_get_lvl`-like function.
  * **Percent**: piecewise-linear over one table (`app_batt_curve[]`, `fw/app/app_logic.c`),
    taken from the stock/SDK CR2032 curve: 3000 mV → 100 %, 2785 mV → 28 %,
    2390 mV → 4 %, 2000 mV → 0 %, clamped outside. The voltage is what the chip
    measures, behind the diodes D8/D9 of the two CR2032 cells (B1/B2), so the thresholds
    are deliberately the chip-side ones the stock firmware uses, not cell voltages.
  * **Low-battery icon**: average of the last 6 samples (6-slot ring, like stock; whole mV,
    rounded down) ≤ 2570 mV, shown only once 6 samples exist (4 to 5 minutes after the first
    measurement). There is no hysteresis: with an average close to the limit the icon can come
    and go.

## Advertising (BTHome v2)

**Address.** Public BD address, the same one stock uses: the OTP header address when it
is programmed, otherwise bytes 2..7 of the SPI flash unique ID (command `0x4B`, wire
order, byte 2 most significant), read once per boot in `app_diag_early()` before
`ble_init()` (`app_bdaddr_from_flash_uid`; stock uses the
same address) **[C]**. The OTP address is blank on this unit, so before this the
firmware advertised the SDK default `80:EA:CA:00:00:02` (`CFG_NVDS_TAG_BD_ADDRESS`),
which is still the fallback when the ID reads all-0x00 or all-0xFF. MINIMAL uses the
same code, so every image of ours has the stock address.

Connectable undirected advertising (needed for time set and SUOTA), interval
`APP_ADV_INTERVAL_MS` = 5000 ms in FULL, 1500 ms in MINIMAL (`fw/config/user_config.h`;
`user_app_adv_start()` sets it on every start, `user_adv_conf` only mirrors the macro). Advert = flags + one Service Data AD (UUID `0xFCD2`); the scan response
carries the complete local name. Before the first measurement the advert carries the
SUOTA service list (`03 03 F5 FE`); in the recovery window, held, debounce and safe
mode it carries the recovery Service Data instead of BTHome (see "Recovery window,
HOLD and safe mode").

**Advertising always comes back** while no client is connected. The SDK reports every end of
advertising to `user_app_adv_undirect_complete()`:

- cancelled (`0x44`, our own stop for another interval): starts again at once;
- any other status, also a start that the stack refuses: starts again from a timer, 1 s later
  after the first five failures in a row, then every 60 s without an end
  (`app_adv_retry_ms()`). The count starts anew when a client connects or when the payload of
  running advertising is updated. A boot that is marked survived is not reset for this: a clock
  without radio still shows the time. Before the mark, BLE does not count as up until a start is
  not refused, so a boot guard that counts resets the clock after 60 s and goes back to stock
  after three such boots (see "Rollback & recovery"). This holds for held and safe mode too;
- refused because advertising runs already (`0x43`): the running one has an old payload, so it is
  stopped, and starts again with the current one;
- a client is connected: nothing. The disconnect starts advertising. A client can connect in the
  moment in which the firmware stops advertising for the new interval at the end of the recovery
  window. v0.1.0 starts advertising during that connection, and its disconnect can then stop the
  CPU in an SDK assertion (watchdog reset).

A connection cancels the timer, and there is never more than one. If all ten timers of the SDK are
in use at the failure, FULL tries again at the next measurement, within a minute; MINIMAL has only
six timers. A failed try costs about 7000 instructions and no radio time.

If the client connects just after advertising was started for the new interval, it goes on during the
connection. The link layer has room for one connection and ignores the request of a second client.

v0.1.0 does not have this: it starts advertising again only after a cancel, so after any other end
it can stay silent until the next reset.

Service data, rebuilt after every measurement (unencrypted BTHome v2, objects in
ascending ID order):

| Bytes | Meaning |
|---|---|
| `D2 FC` | UUID 0xFCD2 |
| `40` | BTHome device info: v2, unencrypted, regular interval |
| `00 nn` | packet id (increments per measurement; HA drops duplicates) |
| `01 pp` | battery, % |
| `02 tt tt` | temperature, sint16 0.01 °C |
| `03 hh hh` | humidity, uint16 0.01 % (clamped to 100.00) |
| `0C vv vv` | voltage, uint16 mV |

Invalid readings are left out. 16 bytes of service data with everything present.

**Interval choice.** 5 s (FULL). The data changes once
a minute, so Home Assistant still gets about 12 copies of each value and sees a new one
within ~5 s of the measurement; a central finds the device within ~5 s for time set or
SUOTA, so the host tools scan and connect with 30 s timeouts. Each advertising event is
a few ms at ≈ 5 mA on 3 channels: an estimated ~2.5–4 µA average at 5 s against
~8–13 µA at 1.5 s, next to the 4 µA sleep floor (datasheet estimate, not measured; see
[`power.md`](power.md) "Vendor guidance"). Advertising is
the largest cost after the sleep floor, so the interval is the main lever; if a
measurement shows it still dominates, 10 s is next (10.24 s is the legacy maximum).
Shorter intervals add current without making HA fresher. The recovery window, HOLD
and debounce keep 100 ms so a recovery tool catches the device at once; safe mode uses
the normal 5 s (it lasts until an operator acts, so it should not drain the cells
faster). MINIMAL keeps 1.5 s: it runs only during the staged install, to prove the
rollback and to receive the next image, so being found quickly matters more there.

## GATT

No pairing, no encryption. Values are stored in the attribute database (CUSTS1) and
refreshed by the application.

Long (prepared) writes are not supported: a Prepare Write Request to any attribute is
answered with the ATT error `0x06` (request not supported), and nothing is stored for it. In v0.1.0
the answer depends on the attribute, and the stack keeps some of these requests in RAM.

### Xiaomi environment service `ebe0ccb0-7a0a-4b0c-8a1a-6ff2997da3a6`

Subset of the stock service; UUIDs and formats as in `docs/ble-api.md`, so the Home
Assistant `lywsd02` time flow and `tools/ble/*.py` keep working.

| Char | Props | Format |
|---|---|---|
| `ebe0ccb7` clock | read, write, write-without-response | 5 B: uint32 LE Unix time (UTC) + int8 timezone hours. A write sets the BM8563 (UTC; clears its VL flag) and stores the timezone; 4-byte writes keep the timezone. Answered after the RTC took it: the time is read back first, the settings are acknowledged by the RTC. ATT error `0x80` for a time outside 2000–2099, a tz outside −12…+14, or if the RTC did not take the time or the timezone; `0x0D` for other lengths. After `0x80` from the RTC the time may have changed, fully or in part: write it again |
| `ebe0ccc1` T/RH | read, notify | 3 B: int16 LE 0.01 °C + uint8 %RH. Notified every 1 s while enabled and the reading is valid; a read without a valid reading gives 0.00 °C and 0 % |
| `ebe0ccbe` units | read, write, write-without-response | 1 B: `0xFF` = °C, `0x01` = °F (`0x00` accepted as °C). Answered after the RTC took it; ATT error `0x80` if it did not (then the new unit can come into effect at the next reset: write it again), and for other values; `0x0D` for other lengths. Display only; adverts and GATT stay °C |
| `ebe0ccc4` battery | read | 1 B: percent; 0 until the first measurement |

The clock value is a stored value refreshed when a client connects and every second while
connected (the CUSTS1 profile cannot combine "read on request" with writes); a read returns
the time of the last refresh, about 1 s old at most. The first refresh is queued right behind
the confirmation of the connection. Before the peripherals have started the clock value is 0;
if the RTC does not answer, it is the last known time, or 0 if there has been none since the
reset. The units value is refreshed together with the clock if the unit changed: an RTC that did
not answer at boot gives its settings later.

A write without response gets no answer: read the value back to check it. A clock write that
broke off can leave a mix of old and new time in the RTC. The clock shows it like any other
time (also after a reset: the chip has no mark for it) until a write succeeds; if the mix is
no valid date, it shows `--:--`.

Every accepted clock write sets the RTC and aligns the minute timer to it, so a client that
writes one fixed time again and again, less than a minute apart, holds the clock at that time
and can keep the minute updates and measurements from coming. Writes of the right time never
put them off. Refused writes do not either, with one exception: one fixed time that the RTC
takes every time, while only the read-back fails and a connected client's next refresh works.

A settings write that broke off (`0x80` after a units write or a clock write with a new
timezone) changes nothing until the next reset: the clock goes on with the old settings. But
the record in the RTC can be changed in part. The unit is its first byte, so after a reset the
new unit can be in effect although the write was refused; after a broken-off timezone change
the record can be invalid, and a reset then gives the defaults (UTC+0, °C). The next clock or
units write that succeeds stores the complete record again.

Not implemented (TODO): history (`ebe0ccb9`/`ba`/`bb`/`bc`/`d1`), display-refresh settings
(`ebe0ccc3`), disconnect command (`ebe0ccc8`), `ebe0ccc2`/`d2`/`d3`/`d4`, and the
Mi Home / MIBLE service.

### LYWSD02-open control service `6e440001-572f-4b2f-aa76-156672495999`

| Char | Props | Format |
|---|---|---|
| `6e440002` BOOT_STATUS | read | 34 B, see below |
| `6e440003` CONTROL | write with response | `ROLLBACK` (8 B ASCII): roll back to the other bank, if it holds a valid image, else ATT error `0x80`. `REBOOT` (6 B): plain reset (records this boot as survived first, see "Rollback & recovery"). `HOLD` (4 B): keep the peripherals off while this client is connected (+ 10 s), only while the recovery window / debounce / safe mode is on, else ATT error `0x81`; MINIMAL always answers `0x81`. `RESUME` (6 B): clear the crash counter, leave window / held / safe mode and start the peripherals now. `FAULT` (5 B): test images only (`make RECOVERY_TEST=1`): hang with interrupts off 500 ms later, so the watchdog resets the chip like after a HardFault (production images: `0x80`). Anything else: ATT error `0x80` |
| `6e440004` DIAG | read | 34 B, format 4, see below (more than ATT MTU 23 − 1: at the default MTU the client reads the rest with Read Blob, as for BOOT_STATUS; the image offers MTU 247) |
| `6e440005` DUMP_REQ | write with response | MINIMAL and `DIAG_DUMP=1` builds only. 7 B: region u8, offset u32 LE, length u16 LE (other lengths: ATT error `0x0D`); see "Memory dump" |
| `6e440006` DUMP_DATA | read, notify | MINIMAL and `DIAG_DUMP=1` builds only. Status u8, offset u32 LE, data; up to min(ATT MTU − 3, 240) bytes |
| `6e440007` EINK_TEST | read, write with response | `make EINK_TEST=1` test images only (see "e-ink test image"). Write: one raw e-ink job, 3 B header (mode, flags, pad) + 17-byte frame + optional 17-byte plane-2 frame (3, 20 or 37 B), a controller read `[4, framing, opcode, n]` (4 B) or a page select `[5, page]` (2 B); other lengths ATT `0x0D`, bad parameters `0x80`, a job running `0x82`, peripherals not started, panel not driven or panel type LN or A1 `0x83`. Read: 25-byte status, or the selected 34-byte sample page |

BOOT_STATUS (format 2; the 22-byte format 1 is its prefix, only byte 0 differs):

| Byte | Meaning |
|---|---|
| 0 | format version = 2 |
| 1 | running bank: 1 / 2, 0 = unknown (e.g. RAM load over SWD) |
| 2 | running image id |
| 3 | other bank holds a valid header (1/0) |
| 4 | other bank image id |
| 5..20 | other bank version string (16 B, as in the image header) |
| 21 | flags: bit0 = power-cycle gesture armed (other bank valid, counters not exhausted); bit1 = this image passed the survived mark at least once |
| 22..25 | product header offset1 (bank 1), uint32 LE; 0 = unknown |
| 26..29 | product header offset2 (bank 2), uint32 LE; 0 = unknown |
| 30 | guard flags: bit0 = guard active (byte 31 = 0); bit1 = this boot's attempt bit is programmed; bit2 = this boot's survived bit is programmed; bit3 = this boot was a power-on reset; bit4 = attempt not counted, because the battery was measured below 2.4 V before the attempt was due (only possible after a `RESUME` in the first second, see "Rollback & recovery"); bit5 = a rollback was due at boot but failed; bit6 = the other bank was re-read and passed its CRC32 check in this boot; bit7 = it failed that check (neither: not checked yet; the background check runs from 1 s after boot and takes about a second; a rollback checks again) |
| 31 | why the guard is not active: 0 active, 1 no flash layout (product header unreadable or offsets outside [0x2000, 0x36000) / overlapping), 2 own bank unknown (RAM load), 3 other bank not bootable (header, size or encryption), 4 counters full, 5 counters in an unknown state, 6 SUOTA started in this boot, 7 rolled back (reset pending) |
| 32 | attempt bits used at boot (0..120) |
| 33 | failed boots in a row before this boot |

SUOTA into this firmware goes into exactly one bank, chosen by the firmware, whatever
the uploader asks for: the SUOTA start hook overrides `suota_image_bank` (before the
first block erases anything) and the flash firewall then allows erases and programs
only inside that bank's window (see "Flash firewall"). The target
(`bg_suota_target()`, CBMC proof P6) is:

* **our own bank** while the other bank is the way back (header valid, CRC32 verified
  in this boot, header unchanged since): the stock image is never the target;
* **the other bank** when it holds nothing the bootloader can boot (header not `pQ`/0xAA,
  code size 0 or > 0x16000, beyond 0x40000, or a plain image whose CRC fails) **and**
  our own bank passes its CRC check: then our running bank stays as the way back. SUOTA
  writes `imageid = ours + 1`, so the bootloader boots the new image and keeps ours as
  its CRC fallback;
* nothing otherwise (an AES image in the other bank: its CRC cannot be checked, so it
  may be bootable).

The target bank's offset must be 4 KB aligned (erases); unaligned layouts still get
rollback and counting.

**Self-OTA preconditions.** A `MEM_DEV` start (`0x13000000 | bank`) is refused — the
receiver is reset, the status notification carries the error and nothing is erased —
unless all of these hold:

* the bank number is 0, 1 or 2 (else status `0x11` INVAL_IMG_BANK);
* our own bank is known (BOOT_STATUS byte 1 ≠ 0);
* the guard has not rolled back in this boot;
* the other bank is either the verified fallback or free (above), and for a free other
  bank our own bank's CRC32 checks out. Only the two 64-byte headers are re-read at this
  moment (≈ 10 k instructions); the CRCs come from this boot's background check (see the
  timer table) and count only while header bytes 0..32 (validflag, id, size, CRC,
  version, timestamp, encryption) are unchanged. Between the check and the session
  nothing can change the code: the firewall allows erases/programs only inside an open
  SUOTA window, and the target bank's result is dropped when its window opens;
* the target bank has a SUOTA window (aligned offset, at least one sector).

Otherwise status `0x09` APP_ERROR, or `0x20` NOT_READY (ours, outside the SDK codes)
while the background check has no result for a bank whose CRC decides: about the first
2 s after boot, and after a header change or a session that opened the window of the
free bank. The refusal restarts the check; retry after a few seconds (the uploader does).
The internal reason codes (`SG_PRE_*`): 1 own bank
unknown, 2 rolled back, 3 other bank neither fallback nor free, 4 a bank header
unreadable, 5 other bank free but our own CRC fails, 6 no SUOTA window, 7 not ready
(`0x20`). The first data
block (the image header) is also checked: code size 0, above 0x16000 (the bootloader
could not load it) or longer than the window → status `0x13` INVAL_IMG_SIZE, an encrypted image
(byte 32 not 0) → status `0x12` INVAL_IMG_HDR, both before anything is erased.

An upload into our own bank destroys the running image's flash copy; the bootloader then
needs the other bank, so it must be proven bootable first. `tools/ble/suota_upload.py`
refuses such an upload unless byte 30 bit6 is set and bit7 clear (it waits up to 30 s for
the background check to report). Further receiver rules (SUOTA layer, `fw/app/suota_guard.c`): `IMG_END`
only after the complete image arrived in an open session **and** the receiver's base
address is the start of our bank window (proves the header block went into our bank);
other memory types (`0x14`,
I2C, SysRAM patch modes) are refused; the GPIO map must be the board's SPI pins
(`0x05060300`) at every block and at `IMG_END`; a block that would only carry the trailing
XOR byte is handled without
a flash access. A disconnect
during an unfinished upload ends the session explicitly: receiver state cleared,
firewall window closed, flash back to deep power-down. One that arrives while a sector is
being erased is handled after the block: the erase is waited for.

The receiver itself (the SDK's) locks after an `IMG_END` that wrote the valid flag: every
further `MEM_DEV` except `REBOOT`, and every write to `GPIO_MAP`, `PATCH_LEN` and
`PATCH_DATA`, gets status `0x19` LOCKED until the device reboots, so a second session cannot
erase the image just validated. After a checksum error or a valid flag that could not be
written there is no lock, and a new upload can start.

The version of an uploaded image is not checked: an older one, the stock one and one with any
other text are accepted (only an image with the version **and** the time stamp of the one in
the target bank is refused, status `0x15`). The receiver compares only the headers, so it also refuses
the intact copy of an image whose code is damaged in the target bank; the uploader then changes one bit of
the time stamp ([`tools/ble`](../tools/ble/README.md)). A version is not signed, so a check would keep out
nobody. The 31 reserved bytes of the image header are stored as `0xFF` whatever the peer sent:
the boot guard keeps its marks there.

DIAG (format 4; format 3 = bytes 0..27 with byte 0 = 3, format 2 = bytes 0..23 with
byte 0 = 2, format 1 = bytes 0..11 with byte 0 = 1):

| Byte | Meaning |
|---|---|
| 0 | format = 4 |
| 1..3 | SPI flash JEDEC ID (command `0x9F`): manufacturer, type, capacity |
| 4..7 | flash size in bytes, uint32 LE = `1 << capacity` (0 if the ID is implausible) |
| 8 | RTC VL flag seen at boot: 0 / 1, `0xFF` = RTC did not answer |
| 9 | last reset cause: 0 unknown, 1 power-on (battery insertion, brown-out), 2 watchdog (also HardFault, which forces the watchdog NMI), 3 software (our `REBOOT`/`ROLLBACK`, or the reset after a SUOTA upload; a SUOTA `REBOOT` that the SDK executes itself because the peer had already disconnected shows as 2) |
| 10..11 | battery mV at the last measurement, uint16 LE (0 until the first one, so always 0 in safe mode and in MINIMAL) |
| 12..13 | flash firewall refusals since boot, uint16 LE (saturating) |
| 14..17 | address of the last refusal, uint32 LE (`0xFFFFFFFF` = none) |
| 18 | its operation: 0 none, 1 erase, 2 program, 3 chip erase, 4 status/config register write, 5 bare write-enable, 6 read beyond 0x80000 |
| 19, 20 | hardware record (flash 0x38400) bytes 0 and 1; panel type = byte 20 >> 4 (`0xFF 0xFF` if unreadable) |
| 21 | display: 0 not initialised yet (recovery window, held, safe mode), 1 driven (panel type 0 WF, 1 LN, 2 W2, 3 W3 or 6 A1: see byte 20), 2 other panel type (not driven), 3 record unreadable or blank (not driven), 4 MINIMAL (no display code) |
| 22 | build flags: bit0 MINIMAL, bit1 DEV_DEBUG (never on the device), bit2 flash deep power-down, bit3 UART log (`UART_LOG=1` builds only), bit4 DUMP compiled in, bit5 recovery test image (`FAULT` command), bit6 e-ink test image (EINK_TEST characteristic, `make EINK_TEST=1`), bit7 battery % on the panel (`make BATT_PCT=1`) (MINIMAL `0x15`, default FULL `0x04`, e-ink test image `0x44`; `UART_LOG=1` adds `0x08`) |
| 23 | boot progress: bit0 early guard ran, bit1 BLE database complete (vendor + SUOTA services), bit2 advertising started, bit3 peripherals initialised, bit4 survived check passed, bit5 BLE stack reset done and boot timers re-armed, bit6 guard timer fired (arm step ran). DIAG and BOOT_STATUS are refreshed whenever a bit is added |
| 24 | recovery mode: 0 normal, 1 window, 2 held (a `HOLD` client is connected), 3 debounce (10 s after it left), 4 safe mode. MINIMAL: always 0 |
| 25 | crash counter now (consecutive watchdog/HardFault resets, see "Recovery window, HOLD and safe mode") |
| 26 | recovery flags: bit0 crash record valid at boot, bit1 safe mode at boot (counter ≥ 3; FULL only), bit2 `HOLD` accepted in this boot, bit3 `RESUME` received, bit4 counter cleared after the clean run, bit5 the peripherals ran the survive time (survived may follow) |
| 27 | crash counter at boot (after counting this reset) |
| 28..29 | e-ink refresh waits ended by the BUSY wake (WKUPCT), uint16 LE |
| 30..31 | e-ink refresh waits armed at DRF (BUSY low) but ended by the ceiling timer (BUSY late or stuck low); on panel type A1 the updates given up because BUSY stayed low; uint16 LE |
| 32..33 | e-ink refresh waits with BUSY already high at DRF: nothing armed, the fixed wait ran (a missing or stuck-high BUSY line), uint16 LE |

Bytes 28..33 (see "Refresh wait on BUSY"): each refresh wait that can use BUSY (WF and LN panels)
is counted once, by how it finally ends; a glitch re-arm is part of the same wait. Waits
that never end early on BUSY (the W2, W3 and A1 panels, the EINK_TEST raw jobs) are not
counted. On A1 bytes 30..31 count something else: every update that was given up because BUSY
stayed low for 3 s. Saturating at `0xFFFF`, zero after every reset (like the firewall counters, bytes
12..18), pushed to the characteristic at the end of each display job. MINIMAL has no e-ink:
format 4 with the three counters 0, so every image has the same layout.

Reset cause: `POR_TIMER_REG` holds its reset value 0x18 only after a power-on reset
(the firmware writes 0x19 once booted); other resets are told apart by a marker in
uninitialised retained RAM written at boot and just before our own resets. The start-up code
does not clear that area, but the SDK's linker script places it at 0x07FD41EC, inside the RAM
that the SDK 6.0.12 secondary bootloader runs from at every reset
(`utilities/secondary_bootloader/startup/bootloader_585.sct`: `ER_2 0x07FD4000 0x4000`,
code + data + stack; the clock's own bootloader uses less, 0x07FD6000–0x07FD7AFF).
`fw/sdk-edits/03` places it directly below 0x07FD4000 instead (0x07FD3FE8 in every variant, 20
of 24 B used: reset mark 8 B + crash record 12 B), above the image, `.bss`, heap and stack;
`fw/tools/check_ram_layout.py` fails the build otherwise. The boot ROM's own RAM use is
not documented, so only a device can show that the area survives the boot path: the reset cause
is then 3 after `REBOOT`. The address 0x07FD3FE8 has not been checked on one yet (v0.1.0 has the
area at 0x07FD3BD4).

Because of the other address, the first boot after an upload that replaces v0.1.0 with a later image
finds no valid mark and reports reset cause 0 instead of 3. The other way round it can be 0 too, or 3
if the mark that v0.1.0 left is still there: at that place the later image has the lower part of its
stack, which it hardly uses.
From the next reset on the cause is right.

The DA14585 has no reset-status register (`RESET_STAT_REG` exists on the DA14531 only;
SDK `arch_system.c` `system_init()` reads it under `__DA14531__` and passes
`POR_TIMER_REG` on the 585). A HardFault in the production build reloads the watchdog
with 1 and spins (`hardfault_handler.c`), the watchdog NMI then writes `SW_RESET`
(`nmi_handler.c`), so to the hardware every non-power-on reset is a software reset; only
the RAM marker tells ours (`MARK_SW`, written just before `REBOOT`, `ROLLBACK`, the
post-SUOTA reset and the BLE-deadline reset) from a watchdog/fault (`MARK_RUN` left
from boot).

### Memory dump

`DUMP_REQ` then `DUMP_DATA`, strictly read-only. **No authentication**: any connected
peer can read the whole flash (bond list, Xiaomi records), the ROM, OTP and registers.
It is therefore compiled only into the MINIMAL recovery image and into an explicit
`make DIAG_DUMP=1` build (`APP_DIAG_DUMP`); the default FULL build has neither the two
characteristics nor the code (DIAG byte 22 bit4 tells). Regions:

| Region | What | Size |
|---|---|---|
| 0 | SPI flash, through the driver (bounds 0..0x7FFFF checked before the driver is called) | 0x80000 |
| 1 | mask ROM at 0x07F00000 (UM-B-119: 128 KB) | 0x20000 |
| 2 | OTP at 0x07F80000, read in the controller's manual-read mode: the same `hw_otpc_init` → `hw_otpc_manual_read_on(false)` → read → `hw_otpc_disable` sequence the SDK runs at every boot to read the OTP header; no program mode is ever selected (`APP_DUMP_WITH_OTP=0` removes it, status 6) | 0x10000 |
| 3 | fixed registers, 6-byte records (address u32, value u16): CHIP_ID1..3, CHIP_SWC, CHIP_REVISION, CHIP_CONFIG1..3, CHIP_TEST1/2 (byte reads), CLK_FREQ_TRIM, CLK_CTRL, SYS_STAT, TRIM_CTRL, BANDGAP, ANA_STATUS, POR_TIMER, P2_DATA, P20_MODE | 19 × 6 |

Status byte: 0 ok, 1 bad request (length 0, or MTU too small), 2 unknown region,
3 out of range, 4 busy (a SUOTA session owns the flash), 5 flash read error, 6 region not
available, `0xFF` no request yet. With notifications enabled on `DUMP_DATA` the whole
range streams, one notification per chunk (the next one is queued when the stack
confirms the previous one); without, each request prepares one chunk for a read. Every
chunk reloads the watchdog; a chunk is at most 235 data bytes (well under 1 ms of SPI
reads). `tools/ble/dump.py` drives it (resume, retries; output in `dumps/`,
git-ignored).

P2_0 (once noted as "flash power") is never configured, pulled or driven by our
firmware; it stays as the bootloader left it. Stock samples it at boot with the
pull-down on as a factory-test strap (high = display test mode 3). Region 3 reports its
level and mode register.

### Other services

SUOTA receiver `0xFEF5` (SDK `suotar`), Device Information `0x180A`, GAP/GATT.

## Display

The hardware record names the panel type. The firmware drives the types stock drives:

| Panel type | 0 WF | 2 W2, 3 W3 | 1 LN | 6 A1 |
|---|---|---|---|---|
| seen working on a real clock | yes | **no, experimental** | **no, experimental** | **no, experimental** |
| first refresh after boot, no gesture hint | full | full | full | full |
| first refresh after boot, with the gesture hint | partial | partial | **full** | **full** |
| partial | ≈ 1.4 s, at most 2.7 s | 2.7 s | ≈ 1.4 s, at most 1.7 s | ≈ 1.8 s |
| full | ≈ 4.2 s, at most 8.6 s | 8.6 s | ≈ 3.1 s, at most 3.7 s | ≈ 3.8 s |
| refresh wait | ends on BUSY | fixed | ends on BUSY | fixed, then BUSY must be high |
| panel reset | before every update | before every update | before every update | at boot, before a full |
| panel pins between updates | inputs | inputs | **driven** | **driven** |

The four experimental types were checked in the emulator only, against the stock firmware
(`tools/emu/test_eink_diff.py`) and with the whole image (`tools/emu/test_eink_panels.py`).
What an owner can report: [`install.md`](install.md#if-your-display-is-not-wf). On any other
type the screen keeps its last picture, and everything else works.

Rendered every minute, after a time or unit write, and when the RTC answers again while the
display shows `--:--` (noticed at a connection and with every 1 s refresh while connected,
otherwise with the next minute; if that update is lost, see below, the next minute brings it):

* **Clock** `HH:MM` local time; `--:--` while the RTC time is unset (VL flag set:
  the RTC lost power) or the RTC does not answer.
* **Temperature** in °C or °F (units setting), 0.1 resolution; **humidity** in %.
  Blank when the SHTC3 reading is invalid.
* **Comfort face** (stock rule): smiling when 19.00 °C ≤ T < 27.10 °C and
  20 % ≤ RH < 86 %, sad otherwise; blank without a reading.
* **Low-battery icon**: see Measurement.
* **BLE icon** while a central is connected (`APP_SHOW_BLE_ICON`; drawn at the next
  minute update, a connection does not trigger its own refresh).
* **Battery %** (only with `make BATT_PCT=1`; by default the field stays blank, as on stock) in the lower-left `888` field (cells 5–7, right-aligned, leading zeros
  blank) with the `%` before `TDS` (line 86); `TDS` and `PM2.5` stay off. The value is
  the stock-curve % of the 6-sample average voltage, and it follows a new value only
  when it moves by ≥ 2 % (or reaches 0/100), so ADC noise does not cost a partial
  refresh every minute (`app_batt_pct_hyst`). Blank until the first measurement. The
  BLE/BTHome battery level stays the single-sample value.
* **Boot-guard hint**: from the first picture until the survived mark (normally from about
  10 s to 25 s after boot), while the power-cycle gesture is armed, the small digit right of
  the minutes (cell 4) shows `3`, `2` or `1`: the number of quick power cycles, this one
  included, still needed for a rollback. The humidity field is not touched.

Refresh policy (driver `eink_policy_*`): partial updates, a full refresh at :00
and :30 (two passes, on LN one). At boot the first frame is a full refresh, which also clears
the panel; when the gesture hint is shown, the first frame is a fast partial update (LN, A1: a full refresh)
and another full refresh follows at the survived mark, when the hint goes. If the minute
tick at :00 or :30 gets no time from the RTC, its full refresh is left out: this update is a
partial one, and the next full refresh comes half an hour later.

*WF, W2, W3.* Unlike stock, each partial writes the controller's old plane `1C` with the
frame on the panel before the new frame `18`: the reset at the start of every update wipes
that plane, and without it segments would turn on but never off (`docs/eink-controller.md`
§6). The driver keeps the frame on the panel in the retained job, all off after boot. Each
update re-inits the panel pins (`eink_init`, which also drives P1_1/BS high through the
reset sequence); after the job the pins are released to their low-power state
(`eink_release_pins`).

*LN.* Each partial starts with a reset and sends the old plane too, as on WF. Stock does neither
on LN, and there the controller can get stuck on weak cells (about 2.3 V) until the next full
refresh, says an owner of an LN clock (`docs/eink-controller.md` §8). A full refresh is one pass:
stock's second one ends in a power-off that the busy panel ignores.

*A1.* As stock, the controller is not reset between updates and keeps the old image by itself.

*LN, A1.* The pins stay driven, also through sleep: the HAL sets their levels again after
every wake-up, before the pad latch opens. After boot and after a job that did not reach its
end (no free kernel timer, or A1 given up on BUSY) the driver turns a partial into a full
refresh, which starts with a reset.

*No free kernel timer* (every type): the running job is dropped. A refresh requested during it
is not lost and does not cost a second one: the next update serves it, as a full refresh if one
was requested. If the dropped job was itself a full refresh, the next update is a full one too, so a
full refresh stays due until one gets through.

*A1 and BUSY.* The controller must report BUSY high before it gets an image and before the
power-down. While it is low the job tries again every 50 ms, 60 times at most (3 s) at each
of these checks. Then the job is given up without a power-down, so the panel may stay
powered until a later job gets through, and DIAG bytes 30..31 count it. The firmware does not
retry by itself: the next display request, at the latest the next minute tick, starts a full
refresh. A request that came while the job was still running starts it at once.

The job is stepped from a timer on every type, so BLE and sleep continue while it runs.

**Refresh wait on BUSY (WF and LN).** The times here are those of WF; we know of no
measured ones for LN (estimates: `docs/eink-controller.md` §8).
After DRF the controller holds BUSY (P0_7, input without
pull, driven by the controller) low while the waveform runs and drives it high when done:
~1.2 s for a partial, ~2.45 s and ~1.5 s for the full passes, measured on the WF unit
(`docs/eink-controller.md` §6). Stock type 0 never reads it and waits 2.5 s / 4.1 s.
`app_main.c` sets the e-ink timer to that old fixed wait as before (the ceiling) and, if
BUSY reads low right after DRF, also arms the DA14585 wake-up controller (WKUPCT, SDK
`wkupct_quadec`, 1 ms debounce) for BUSY going high. The chip stays in extended sleep;
the interrupt brings the peripheral domain back if needed, wakes the BLE core and posts
`app_easy_wakeup()` (a message to TASK_APP that the SDK message utility hands to the
callback; `EXCLUDE_DLG_MSG (0)`, and the callback is set again before every arm because
the SDK slot is one-shot); in kernel context the handler re-reads BUSY (a glitch re-arms),
disarms the controller, cancels the timer and runs the POF step. If the timer comes
first (BUSY stuck low, no BUSY line), the wake source is disarmed and POF follows at the
old time; if BUSY already reads high at DRF, nothing is armed. If the panel really is still busy
at the ceiling, it may ignore that POF, as an LN panel does, and stay powered until the reset of
the next update; LN has the smaller margin. Normally that reset comes with the next minute tick,
long after the waveform. But an update that still waits when the job ends (a new time or new
units) starts at once, 100 ms after the POF. Its reset cuts off a waveform that needs more than the
ceiling plus 100 ms (WF 2.6 s partial, 4.2 s full pass; LN 1.6 s, 3.6 s). If that update is a partial,
it sends the picture that was cut off as the old one, so a segment that changed in that picture and
does not change again can stay half drawn until the next full refresh. The firmware does not
detect this. The first pass of a full refresh on WF needs no such request: the reset of the second
pass always comes 100 ms after its POF, and cuts it off if it needs more than 4.2 s. How much slower
than normal the waveform must be: on WF 2.2 times for a partial, 1.7 times for the first full pass,
2.8 times for the second one; on LN, by the estimates (1.3 s, 2.9 s), about a quarter.
The handler reads BUSY once, when the chip is awake: a false high pulse that lasts until then ends
the wait too early, with the same consequences. DIAG bytes 28..33 count
which of the three ended each wait. One wake per refresh wait either way, as with the fixed wait
(no polling), and one more for each false pulse that re-arms; the panel is powered ≈ 1.3 s less per
partial and ≈ 4.2 s less per full refresh. The WKUPCT has no other user (no button).
Only for panel types WF, where we measured BUSY, and LN, where the battery saver project uses it
(ceilings 1.5 s / 3.5 s, one wait in a full); `eink_config_t.busy_wait` turns it off. W2 and W3
keep stock's fixed waits and do not read BUSY, A1 has fixed waits and the BUSY
checks above. The EINK_TEST raw jobs keep the fixed waits too, so the live experiments stay
comparable; the clock face in that image uses BUSY. Emulator: `tools/emu/test_eink_busy.py`.

*Fixed: the BUSY wake never ended a wait in the first build.* DIAG
format 4 read on the clock about a minute after boot showed busy_end 0, cap_end 4,
not_armed 0 **[live]**: the controller was armed every time (BUSY low at DRF), yet every
wait ran to the ceiling, although a polling test image saw BUSY rise at ~1200 ms
(partial) and 2450 / 1500 ms (full passes) **[live]**. Two faults **[C]** on the message path: `EXCLUDE_DLG_MSG` was 1, so
`app_msg_utils_api_process_handler` was compiled out of the app's process-handler chain
and the `app_easy_wakeup()` message fell through to `user_catch_rest_hndl`, which drops
it; and the callback was set only once, at the peripheral start, while the SDK clears
the slot before each call, so even with the handler only the first wait after boot would
have ended on BUSY. The emulator test stubbed `app_easy_wakeup_set` / `app_easy_wakeup`
and called the handler itself, so it passed. It now runs the real SDK path: only the
ROM's `ke_msg_send_basic` is replaced (it records the message), and each message goes
through `app_entry_point_handler`, as the kernel delivers TASK_APP messages; on the old
code it reports busy_end 0 / cap_end 7 (no handler) or busy_end 1 / cap_end 6 (handler
present, callback set once) **[E]**.

### e-ink test image

`make EINK_TEST=1` builds a FULL image with version `0.1.0-einktest` (DIAG byte 22
bit6) for the live display experiments of `docs/eink-controller.md` §10: segment map,
partial-update model, pad byte. Everything else (boot guard, recovery window, safe mode,
SUOTA, rollback, flash firewall, watchdog, the clock face until the first job) is the
production FULL code; the additions are compiled only into this variant (production
images are byte-identical with or without them). Host tool and procedures:
`tools/eink-test/`.

**Job** (EINK_TEST write, `fw/app/app_logic.h`):

| Byte | Meaning |
|---|---|
| 0 | mode: 1 partial, 2 full (stock two-pass refresh), 3 clear (full refresh of an all-off frame); 4 read and 5 select have their own layouts, see below |
| 1 | flags: bit0 `NO_RESET` (partial: no reset pulse at all, pins set to idle levels without an RST edge), bit1 `NO_PON` (partial: no `04`), bit2 `PLANE2` (partial: `1C[plane2×17, pad]` right before `18`), bit3 `RELEASE` (any mode: pins become inputs after the job), bit4 `DEEP_SLEEP` (any mode: DSLP `07 A5` after the final POF and its 100 ms wait, see below), bit5 `SAMPLE` (any mode: record P0_7 from DRF to POF), bit6 `SAMPLE_FLG` (also read FLG at each sample; needs bit5), bit7 `FLG_DUMMY` (those FLG reads use the dummy-bit framing; needs bit6); full/clear accept bits 3..7 only |
| 2 | pad: 18th byte of each plane of a partial (stock `FF`); must be `FF` for full/clear (they use stock's pads) |
| 3..19 | frame, segment k = bit `0x80 >> (k & 7)` of byte `k >> 3` |
| 20..36 | plane-2 frame, present iff `PLANE2` |

Full and clear run the driver's production full sequence unchanged. A partial is the
production partial (`eink_job_step`) with the knobs above, except that it never writes
`1C` by itself: the host names plane 2, so each variant sends the bytes it sent in the
experiments. With `PLANE2`, pad `FF` and plane 2 = the frame on the panel it is word for
word the production partial, including its two reset pulses (`eink_init` + step 0); with
flags 0 it is the production partial before the `1C` fix (no `1C`, OFF transitions lost).
The clock face's job and the test jobs share one job, so the driver's record of the frame
on the panel carries over. Without `NO_RESET` the job starts with `eink_init(NULL)` like `display_start()`;
with it, with `eink_pins_idle()` (P1_1, CS, RST high, SDA, SCL low; RST is never driven
low). Unless `RELEASE` is set the pins stay at those idle levels after the job (through
the HAL pad shadow, so across sleep), as in stock, which never releases them after boot;
production releases them (`APP_EINK_RELEASE_PINS`). So `NO_RESET` without `RELEASE` is
stock's minute update (PON, registers/LUTs, `18`, DRF, POF, no reset since boot), and
flags `RELEASE` alone is our production update.

`DEEP_SLEEP` (experiment (8) of `tools/eink-test/README.md`) appends the UC81xx
deep-sleep command `07` with check byte `A5` (same 9-bit framing) as the last words of
the job, after the final POF and its 100 ms wait; then the job ends (`RELEASE` still
applies). Neither stock nor the production firmware sends it. After DSLP only a hardware
reset wakes the controller, so the image tracks "panel in deep sleep" (retained, set when
a `DEEP_SLEEP` job completes, cleared by every accepted job that pulses RST: full, clear,
or a partial without `NO_RESET`). While it is set, a `NO_RESET` partial is refused with
ATT `0x80` and last result 7.

**Rules.** Accepted only after `app_main_periph_init()` (recovery window closed, not held,
not safe mode) with the panel driven (DIAG 21 = 1) and of type WF, W2 or W3, else ATT `0x83`: a test
partial sends the words of these types, so on LN and A1 every write is refused and the clock
face goes on. One job at a time: the job starts inside the write (its first step is the
reset/PON burst) and runs from the e-ink kernel timer (partial ≈ 2.7 s, full ≈ 8.6 s); a
write while it runs, or while a clock-face job runs, gets `0x82`. The first well-formed
request (even one refused as busy) suspends the clock face until the next reset: minute
ticks, time/unit writes and the survived-mark refresh no longer drive the panel;
measurements, BLE and adverts go on. `REBOOT` brings the clock face back. Test jobs never
touch flash.

**Read** (mode 4, experiment (9) of `tools/eink-test/README.md`): `[4, framing, opcode,
n]`, n = 1..8. Framing bit0 adds a dummy clock before the data, bit1 one clock before
every byte (9-bit read words).
- The opcode must be on the read list. UC81xx: `70` REV, `71` FLG, `40` TSC. SSD16xx:
  `2D` display option, `2E` user ID, `2F` status (meaning on this controller unknown).
  Anything else is refused with `0x80`, so a read can never send an action opcode.
- `eink_read()` sends the command word with CS held low. Before the first read clock it
  turns SDA (P2_3) into an input with pull-down, then clocks n × 8 bits on SCL. Each bit
  is sampled with SCL low, just before its rising edge. Then CS goes high and SDA is an
  output again, low.
- The read runs inside the write (under 2 ms, synchronous) and does not need PON. The
  result goes in the status.
- Refused:
  - while a job runs (`0x82`);
  - while the panel is in deep sleep (`0x80`, result 7);
  - unless an earlier accepted job without `RELEASE` left the pins driven (`0x80`,
    result 8). Otherwise RST may float, and the controller may be held in reset.

Stock never reads the controller.

**Sampling** (`SAMPLE`): from the DRF of each pass to its POF, a separate 50 ms
`app_easy_timer` records P0_7, and with `SAMPLE_FLG` also FLG through the read path. The
job's own timer and words are unchanged. A sample is taken at DRF, every 50 ms, and just
before POF at the fixed wait. It is stored as an event only if it is the first or last
of a pass, or if P0_7 / FLG changed. At most 24 events are kept (retained RAM is tight), each 4 bytes: `t_ms`
since that pass's DRF (u16 LE, 10 ms kernel-timer resolution), info (bit0 P0_7, bit1 FLG
valid, bit2 first, bit3 last, bit4 second pass of a full), FLG.

**Select** (mode 5): `[5, page]`. Page 0 is the status (the default, and what every
other write switches back to). Pages 1..3 hold the sample events:
`[0x10 + page, events stored, 8 × 4-byte event]` (34 bytes, zeros past the last one).
Select is not a job: it touches no pin and no counter.

**Status** (EINK_TEST read, page 0, 25 bytes, format 3):

| Byte | Meaning |
|---|---|
| 0 | format = 3 |
| 1 | state: 0 no test job yet (clock face running), 1 job running, 2 idle with the clock face suspended |
| 2 | last result: 0 none, 1 done, 2 refused busy, 3 refused bad request, 4 refused not ready, 5 aborted (no kernel timer), 6 running, 7 refused: needs a reset, the panel is in deep sleep (a `NO_RESET` partial or a read), 8 refused: read before a test job drove the pins |
| 3, 4, 5 | jobs accepted, completed, refused (u8, saturating) |
| 6, 7, 8 | mode, flags, pad of the last accepted job (a read: 4, framing, opcode) |
| 9 | panel: bit0 in deep sleep (DSLP sent, no reset pulse since), bit1 pins driven by a test job (reads allowed) |
| 10, 11, 12 | last read: opcode, framing, n (0 = no read yet) |
| 13..20 | the bytes read (zeros past n) |
| 21 | sample events stored (0..24) |
| 22 | sample flags: bit0 the event buffer filled up (later changes lost), bit1 no free timer (sampling cut short; the POF sample still comes) |
| 23, 24 | samples taken, u16 LE |

Format 2 (`DEEP_SLEEP` images) was bytes 0..9, format 1 bytes 0..8.

## Settings storage

Timezone and units live in the BM8563's unused alarm/timer registers (0x09–0x0F): alarm
enable bits stay set (alarms disabled), the timer stays off, a signature and a check
byte reject garbage. The RTC is powered by B3 independently of the MCU, so the settings
survive MCU resets and CR2032 swaps. Without a valid record the defaults are UTC+0, °C.
The record is written only when it is not right: at boot if the registers do not hold a valid
one, later when a client changes the timezone or the units; a clock write also repairs a record
that an earlier failed write damaged. A normal boot only reads it, so
power lost during a boot (the battery-pull gesture) cannot damage it. The boot path **never
writes the time registers**: a valid RTC time is never overwritten at boot. With VL set
the time shows as unset (and is still advertised); the next clock write sets the time and
clears VL.

## Power considerations

* The MCU is in extended sleep (all RAM retained) except for: the per-minute tick
  (RTC read, sensor + ADC measurement, display job steps), advertising events every
  5 s (MINIMAL 1.5 s), connection events while connected, and the 1 s connection tick.
* The e-ink update rate equals the stock firmware's (once a minute, full refresh twice
  an hour).
* No image logs on UART2: `CFG_PRINTF` (UART init on every wake, a log line keeps the
  chip active until sent) only in `make UART_LOG=1` debug builds.
* I2C and flash are only active during transfers; the SPI flash is put into deep
  power-down (0xB9) after boot-guard and diagnostic accesses (`APP_FLASH_USE_DEEP_PD`,
  `fw/app/app_diag.h`; `make FLASH_DEEP_PD=0` leaves it in standby instead). From the
  start of a SUOTA session it stays awake until the disconnect, because a SUOTA reboot may
  follow; an access of ours in between (bank check, `DUMP`) does not put it down.
* While a central is connected the 1 s tick and the 10–20 ms connection interval cost
  far more than advertising; tools should disconnect when done.
* Also on the power budget, not yet tuned (the full comparison with stock is in
  [`power.md`](power.md)):
  - 10 s of 100 ms advertising after every reset (recovery window), and during HOLD;
  - a partial update wakes the chip three more times (the driver steps), and on WF,
    W2 and W3 the panel pins are released to floating inputs and the panel reset twice per
    update, where stock keeps the pins driven and doesn't reset it;
  - the sensor supply P2.1 stays on, and the I2C pins float between transfers;
  - while connected, an RTC read over I2C every second (P1_2/P1_3, see KLL-95 in
    power.md);

## Rollback & recovery

The flash holds two image banks (product header `pR` at 0x38000). Our firmware runs
from one bank; the stock firmware stays in the other. The Xiaomi secondary bootloader
(see "Secondary bootloader" below) boots the valid bank with the newer image id and
falls back to the other only on a CRC error. The **boot guard** (`fw/app/boot_guard.c`, pure logic in `boot_guard_logic.c`)
adds two ways back to stock:

1. **GATT**: write `ROLLBACK` to `6e440003`.
2. **Power-cycle gesture** — **Rollback to stock: insert batteries, wait about 2 s,
   remove them, wait about 10 s; repeat 3 times.** On the next insertion the firmware
   rolls back. (Removing the batteries for about 10 s lets the capacitors discharge so
   that the next insertion is a real power-on.)
   If the clock seems dead after the gesture (no adverts, blank or frozen screen),
   take the batteries out for a few seconds and reinsert them. A bouncing supply can
   lock the DA1458x until the next clean power cycle (silicon known limitation; see
   [`power.md`](power.md) "Vendor guidance").

**How the gesture is counted.** Our image header has 31 reserved bytes (0xFF after
an upload). The guard uses two 120-bit arrays in them: `attempts[]` (header bytes
33–47) and `survived[]` (48–62). Bits are only ever programmed from 1 to 0 (no erase).

* After a **power-on reset** (`POR_TIMER_REG` still 0x18, i.e. batteries inserted) the
  next `attempts` bit is programmed at **1 s** uptime (a contact bounce in the first
  second therefore does not count).
* After **any other reset** (watchdog, HardFault → watchdog NMI, software reset) the
  `attempts` bit is programmed right at boot, inside the first `periph_init()`, before
  the kernel, BLE, RTC, sensor and display — a crash or hang anywhere after that point
  is counted too (see "Boot order" for what runs before it).
* The matching `survived` bit is programmed at the **survived mark**: in MINIMAL 15 s after
  the boot; in FULL when the peripherals have run 15 s, so normally ≈ 25 s after the boot,
  later after a `HOLD`, and never in safe mode (see "Recovery window, HOLD and safe mode").
  It is programmed only if BLE is up (database with the vendor and SUOTA services,
  advertising started and not refused, or a client connected). The first check comes at 15 s
  in both images; without BLE it repeats every second and at 60 s the firmware resets itself,
  so a boot without a working recovery path counts as failed. A refusal comes milliseconds
  after the start, so a start counts only when a later check finds that it was not refused: if
  advertising was started anew just before a check, the mark comes 1 to 2 s later.
* If BLE was up and advertising ends with an error before the mark, the checks go on, and 60 s
  without BLE from then on reset the clock too, also in held and safe mode.
* A deliberate reset before the mark does not count as a failure: the `REBOOT` command and
  the start of a SUOTA upload program the survived bit first.
* At boot, if the last 3 attempts all lack a survived mark — three boots in a row that
  ended before it — the guard rolls back.
* The gesture window is "remove the batteries between 1 s after inserting them and the
  survived mark", normally ≈ 25 s in FULL and 15 s in MINIMAL.
* A hang or crash also counts: the watchdog resets the chip (production build:
  watchdog NMI → software reset → boot ROM → bootloader), the boot path runs again, so
  three hangs in a row roll back too. Only a hang in the first second after a
  *power-on* reset is not counted; its watchdog reset then counts from the next boot
  on. In `DEV_DEBUG=1` builds the SDK NMI handler halts instead of resetting.
* **An empty battery is not told from the gesture.** The attempt bit is not programmed if the
  battery was already measured in this boot and is below 2.4 V (BOOT_STATUS byte 30 bit4). But the
  first measurement comes when the peripherals start, normally at 10 s, and the attempt is
  programmed at 1 s, or at boot after any other reset. So these boots count at any voltage, and
  three in a row that end before the survived mark roll back. The limit takes effect only if
  `RESUME` starts the peripherals in the first second after a power-on; that boot then gets no
  survived bit either, because the bit belongs to an attempt. MINIMAL and safe mode never
  measure the battery.
* Counting is active only when the other bank holds a valid image. When the 120 bits
  are used up (after ~120 boots of one image) counting stops (fail safe: no rollback);
  a new upload starts with fresh 0xFF bytes. Once a SUOTA upload starts, the guard
  stops touching the flash for the rest of that boot, and after a successful `ROLLBACK`
  it stops all counting until the reset.
* BOOT_STATUS byte 30 bit0 / byte 31 tell whether the guard is active and, if not, why.

### Secondary bootloader

The loader at flash 0 decides which bank runs. What matters for the firmware:

* It is 0x18B0 bytes long; 0x2000-0x3FFF is blank. It never writes or erases the flash.
* It wakes the flash from deep power-down first, and it reads nothing above 0x40000.
* The product header at 0x38000 gives the bank offsets. If its `70 52` signature is damaged, the
  loader retries forever: **a permanent hang that only SWD can fix**. Hence: never write 0x38000.
* A bank is present iff its header starts `70 51 AA` (no CRC before the choice). Both present:
  the higher image id wins and **a tie goes to bank 1**; ids 0xFF and 0 are a special case, there
  0 counts as newer. One present: that one. None: it restarts itself and nothing boots.
* It copies the code to SysRAM and checks its CRC-32 (zlib). On a mismatch with both banks present
  it tries the other once; if that fails too, it hangs. With **one** bank present a CRC mismatch is
  ignored and the image is started anyway.
* Code longer than 0x16000 bytes overwrites the running loader (hang, no fallback).

What the firmware takes from this (`boot_guard_logic.h`): bank headers at ≥ 0x2000
(`BG_BANK_MIN`, the first sector after 0x18B0), everything below the lowest bank is
protected as bootloader area, banks end at or below 0x40000 (`BG_BOOT_READ_LIMIT`),
code ≤ 0x16000 (`BG_MAX_CODE_SIZE`, also enforced by the build and by
`tools/ble/suota_proto.py`). Because a single remaining bank boots even with a bad
CRC, a rollback (which leaves only the other bank present) verifies its CRC first.

The flash layout of a real unit: bootloader 0x0000; bank 1 at **0x4000**; bank 2 at **0x1F000**
(stock 0097, imageid 4, byte-identical to `stock/chameleon_plus_wf.img` apart from
the id byte); product header 0x38000; hardware record 0x38400. The first recovery image
(0.1.0-rec) assumed the SDK's 32 KB bootloader (banks ≥ 0x8000), found this layout
implausible and disabled its guard (BOOT_STATUS reason 1 "no flash layout"): SUOTA and
ROLLBACK were refused. The host test `test_real_dump` and the emulator scenarios
`scenario_real_dump` now run against the dumped layout (skipped without the dump).

**SWD recovery to stock** (bit-clears only, one page program, no erase; check the status
register's BP bits and send WREN 0x06 first). In order of certainty:

1. clear the valid flag of bank 1: byte 0x4002 0xAA → 0x00. Bank 1 is no longer present,
   bank 2 (stock, CRC OK in the dump) boots. This is exactly what `ROLLBACK` does.
2. clear the `pQ` magic (0x4000/0x4001): same path.
3. lower bank 1's imageid 5 → 1 or 0 (0x4003): stock wins with 4 > id. 5 → 4 does
   **not** work (tie → bank 1).
4. break bank 1's CRC (clear one bit in its code): works through the both-present CRC
   fallback, but loads twice and destroys the image. Not recommended.

**Rollback by imageid instead of the valid flag?** Considered and not adopted: lowering
our imageid with bit-clears keeps our bank as the bootloader's CRC fallback, but it is
not always possible (ours is id 0 after an upload over stock id 0xFF: nothing lower;
the 0/0xFF special cases and the tie rule decide per layout), and the CRC fallback it
would buy is already covered by verifying the other bank's CRC immediately before the
rollback. The valid-flag clear works in every layout.

**What a rollback does.**

1. Verify the other bank, re-reading its header right before: `pQ`, valid flag 0xAA,
   size, encryption byte 0 (we cannot check the CRC of an AES image), then CRC32 over
   its code, as the bootloader does.
2. Program **our** valid flag 0xAA → 0x00 (one byte, bit-clear program, read back to verify).
3. Reset (flash released from deep power-down first): the bootloader no longer accepts
   our bank and boots the other one.

Our image stays in flash (invalid); re-uploading our firmware makes it bootable again.

**Write safety.** The guard's flash writes go through the SDK `spi_flash` driver, as
single-byte page programs (never an erase), after checking the current byte value, and
only to bytes inside our own image header (valid flag, or header bytes 33–62); the
flash firewall enforces the same rule underneath. The
check (`bg_write_allowed`, unit-tested, CBMC P1/P2) also refuses the other bank's header,
everything below the lowest bank (bootloader area, at least 0x0000–0x1FFF), anything at
or above 0x40000, and all Xiaomi data as one region **0x36000–0x7FFFF**: MIBLE records,
product header 0x38000, hardware-config record 0x38400, config page 0x49000, bond list
0x4A000, a 13-byte production/test record at 0x4B000 (unused by stock) and
the history ring 0x4C000–0x5EFFF, plus whatever we have not identified. The running bank is identified by comparing its
flash contents with the code in RAM; if no bank matches (e.g. a RAM load over SWD), the
guard is disabled.

**Bank layout.** The bank offsets come from the product header at 0x38000. They are
accepted when both 64-byte headers lie in [0x2000, 0x36000) (after the bootloader,
before the Xiaomi data, readable by the bootloader) and do not overlap; no alignment is
required (only SUOTA erases need an aligned target). A bank's capacity is the space from
its header to the next bank, 0x36000 or 0x40000, whichever comes first; an image is
bootable for us only if `0 < code_size ≤ min(capacity, 0x16000)`. This only bounds reads
(bank identification, CRC check), never writes, and it accepts the stock image (70556 B)
in every layout where it overlaps neither our bank nor the Xiaomi data (host test
`test_bg_capacity`). Host test `test_bg_way_back`: on every accepted aligned layout
either rollback or SUOTA into a non-fallback bank is available.

**SPI flash size.** U4 is most likely a 4-Mbit (512 KB) part that is not in the SDK
auto-detect table. As in the stock firmware, the driver size is 0x80000
(`SPI_FLASH_DEV_SIZE`, applied by `periph_init` on every wake before any flash access,
and by our `app_flash_open()` before every access of ours). The firewall pins it: the
wrappers of `spi_flash_configure_env`, `spi_flash_auto_detect` (called by the SDK SUOTA
receiver), `spi_flash_enable` and `spi_flash_enable_with_autodetect` always leave
`chip_size` = 0x80000, whatever auto-detection finds or returns (it returns −2 and keeps
the old size when the JEDEC read gives 0 or 0xFFFFFFFF). The driver clamps a read with
`chip_size − address`, which underflows above `chip_size` and overruns RAM, so every
read (`spi_flash_read_data*`) is also refused unless `address + size ≤ 0x80000`.
DIAG reports the actual JEDEC ID.

## Recovery window, HOLD and safe mode

Second line of defence after the boot guard: the guard only rolls back images that fail
**before** the survived mark; this catches an image that crashes later (say in the
first measurement or display refresh) on every boot. Logic: `fw/app/recovery_logic.c`
(host tests in `fw/app/test`), glue: `fw/app/recovery.c`; emulator bench:
`tools/emu/test_recovery.py`; host tool: `tools/ble/recover.py`.

**Recovery window (FULL).** For `RECOVERY_WINDOW_MS` = 10 s after **every** reset only
BLE, the control service and SUOTA run: no I2C, GPADC, RTC, SHTC3 or e-ink access (the
boot guard's flash accesses still happen: attempt bit at 1 s). The advert is sent every
`RECOVERY_ADV_FAST_MS` = 100 ms and carries the recovery Service Data (below). At 10 s
the advert returns to 5000 ms with the normal content and `app_main_periph_init()`
runs (one 10 ms kernel tick later). A plain connection does not delay anything: Home
Assistant may connect in the window to read or set the clock.

**HOLD.** CONTROL `HOLD` (4 B) is accepted while the window, the debounce or safe mode is
on, else ATT error `0x81` (`RC_ATT_ERR_WINDOW_CLOSED`, application error range; MINIMAL:
always `0x81`). While that client stays connected the peripherals stay off (mode
"held"); when it disconnects the device advertises fast again with mode "debounce"
for `RECOVERY_DEBOUNCE_MS` = 10 s; a reconnect + `HOLD` in that time holds again (a
reconnect without `HOLD` does not restart the debounce). Then the normal peripheral
start. `ROLLBACK`, `REBOOT`, `RESUME`, BOOT_STATUS, DIAG and SUOTA all work while held.

**Survived later.** In FULL the survived mark needs, besides BLE up, the peripherals
started **and** run for `BOOT_GUARD_SURVIVE_MS` = 15 s: normally at ≈ 25.01 s after
reset (10 s window + 10 ms + 15 s), or 15 to 16 s after the peripheral start that follows a
HOLD/debounce or `RESUME`. Held and safe mode never mark it automatically. The early
attempt mark is unchanged (1 s, or at boot after a non-power-on reset). An explicit
`REBOOT` still marks the boot survived first, also from a held session or safe mode:
an operator reached the image over BLE and wrote a command, which proves the recovery
path the survived mark vouches for; the peripheral path is covered by the crash counter.
Not marking would turn three operator REBOOTs from a held session into an automatic
rollback, which is what `ROLLBACK` is for. Consequence: the boot-guard gesture (battery
pull before the survived mark) now works from 1 s to ≈ 25 s after insertion.

**Crash counter.** Kept in uninitialised retained RAM (`retention_mem_area_uninit`, see
"Reset cause"), never in flash: `{magic "CRSH", data (count in byte 0), check}` where
check = `~(magic ^ mix((data ^ salt) * 0x9E3779B1))` and salt = the image's `__etext`
address, so random RAM after power-on, or a record left by another build, is invalid
(count restarts at 0). At every boot (in `app_diag_early()`, before the reset mark
changes):

| Reset cause (DIAG byte 9) | Counter |
|---|---|
| power-on (1) | cleared to 0 |
| watchdog / HardFault (2) | +1 (saturates at 255); 0 + 1 if the record was invalid |
| software (3): `REBOOT`, `ROLLBACK`, post-SUOTA reset, BLE-deadline reset | unchanged |
| unknown (0) | unchanged (0 if invalid) |

It is also cleared by `RESUME`, at a SUOTA start, and after the peripherals have run
`RECOVERY_CLEAN_MS` = 35 min without a reset (the record is rewritten, no flash). The 35
min are 5 timers of 7 min (`RECOVERY_CLEAN_STEPS`), one after the other: with a timer more than
655 s away at the head of its queue, the ROM kernel can take it for due and keep the chip awake
(LPCBARESDK-787, in every SDK version). In MINIMAL this timer is the only one after the boot, so
it would be the head. The build refuses a recovery timer of more than 7 min.
A crash at minute 5 (or anywhere up to 35 min after the peripheral start) is therefore
counted, and so is a watchdog reset during the window itself.

**Safe mode (FULL).** When the counter is ≥ `RC_CRASH_SAFE` = 3 at boot, the device stays
in recovery mode as long as BLE is up: BLE, control service and SUOTA only, no peripheral is
ever started, no survived mark, normal 5000 ms advert interval with the recovery
Service Data (mode 4). It leaves safe mode only by `RESUME` (counter 0, peripherals now,
survived 15 to 16 s later), a power-on reset (counter 0), or a SUOTA upload (counter 0 at the
start). `REBOOT` keeps safe mode (software reset: neither counts nor clears). `ROLLBACK`
works. The display shows nothing new (it is never initialised).

Interaction with the boot guard: a crash **before** the survived mark (< 25 s) is a
failed boot for the guard: 3 of them in a row → automatic rollback at the next boot,
which the guard decides in the same `periph_init()` before safe mode would matter.
A crash **after** the survived mark is invisible to the guard and counted here: 3 in a
row → safe mode, no rollback.

**MINIMAL.** No window, no HOLD (always `0x81`), no safe mode; the counter and DIAG
bytes 24..27 work (mode always 0, `RESUME` clears it); survived stays at 15 s.

**Recovery Service Data** (in the advert; BTHome-compatible: BTHome is the separate
16-bit Service Data `0xFCD2`, absent in these modes because nothing has been measured):

| Bytes | Meaning |
|---|---|
| `13 21` | AD length 19, type 0x21 (Service Data, 128-bit UUID) |
| `99594972661576aa2f4b2f570100446e` | vendor service UUID `6e440001-572f-4b2f-aa76-156672495999`, little-endian |
| `mm` | mode: 1 window, 2 held, 3 debounce, 4 safe |
| `cc` | crash counter |

Full advert in the window: `03 03 F5 FE` + the 20 bytes above = 24 of the 28 bytes the
SDK leaves after the flags. Present only while `mode != 0` (in held mode the device is
connected and does not advertise).

**Home Assistant in the window.** HA's BTHome integration sees no BTHome data for the
first ≈ 10 s after a reset (the device is not measured yet). A clock write in that time
is answered with ATT error `0x80` (`app_main_ready()` is false until the peripherals
started, as before for the first 3 s): the time sync retries later.

**Bounded waits.** Every busy-wait in our drivers ends with an error instead of hanging:
I2C (HAL: enable/disable handshakes with 200 × 1 µs polls instead of the SDK's
unbounded `i2c_init()`/`i2c_release()` loops; FIFO/idle waits `HAL_I2C_TIMEOUT_US`
= 2 ms), SysTick delay (iteration cap), SHTC3 (`shtc3_read()`: 6 polls; the app reads once, after
a kernel-timer or job-step wait), GPADC (SDK `ADC_TIMEOUT`
loop), e-ink (timer steps; the refresh wait ends at a fixed time, on WF and LN also on the
BUSY wake-up interrupt if that comes first; A1 looks at BUSY once per 50 ms timer step, 60 times
at most, then gives the job up). The SDK power-domain wait in
`periph_init()` (`PER_IS_UP`) and the SDK's SPI flash driver polls are unchanged.

## Flash firewall

One enforcement point for every SPI-flash erase, program and register write issued by
any code in the image (`fw/app/flash_fw.c`, policy in `flash_fw_logic.c`, host-tested).
GNU ld `--wrap` redirects every call from another object file to the driver's mutating
entry points to `__wrap_<fn>`; the driver's own internal calls stay inside
`spi_flash.c`, behind the wrapped entry point. `fw/tools/check_flash_wrap.py` runs
after every link: no direct branch to a real function from outside `spi_flash.o` and the
wrapper module, no stored address of a real function in any loaded section, the SUOTA task's
handlers and the SDK's jump table reach their wrappers (`WRAP_USERS` in `fw/Makefile`), and every
mutating driver function that is linked is wrapped (the build fails otherwise).

| Operation | Rule |
|---|---|
| chip erase, status/config register write, power mode, bare write-enable | always refused |
| memory protection | "none", which the SUOTA receiver asks for with every block: OK, nothing is sent and nothing is counted. Any other value: refused. The build stops if the driver is configured to write the status register for it |
| erase (page, 4 KB sector, 32/64 KB block) | only during an active SUOTA session, only inside the window (the erased range is aligned as the flash aligns it) |
| program (page program, write_data, fill) | zero length: no-op (never an erase). In a SUOTA session: inside the window. Otherwise: one byte, boot-guard rule (bit-clear in our own 64-byte header: valid flag or bytes 33–62) |
| read | only inside 0..0x7FFFF |
| chip size | always 0x80000 |

Protected regions (never in a window, never a bank offset): the secondary bootloader
area 0x00000–0x01FFF (0x18B0 bytes of code; everything below the lowest bank is never
written either) and all Xiaomi data 0x36000–0x7FFFF (MIBLE, product header 0x38000,
hardware record 0x38400, config, bonds, production record 0x4B000, history). Bank
offsets below 0x2000 or with a header in the Xiaomi data are rejected when the product
header is parsed (CBMC proofs P2, F1/F5 in `fw/qa`; host test
`test_xiaomi_data_never_written`).

The SUOTA window opens at `SUOTAR_START` (after the bank was forced to the target) and
closes at the session end, a refusal or a disconnect: `[target bank offset, limit)`,
limit = the lowest of the other bank's offset (if above), 0x36000, 0x40000 (all the
bootloader reads) and offset + 0x17000 (64 + 0x16000 rounded up to a sector), rounded
down to a 4 KB sector. On the real layout: [0x4000, 0x1B000) for bank 1,
[0x1F000, 0x36000) for bank 2. The target offset must be sector aligned. Every refusal returns `SPI_FLASH_ERR_PROTECTED` (−3) to the caller and
is counted in DIAG (bytes 12..18).

What is covered where:

| Hazard | SUOTA layer (`suota_guard.c`) | Firewall (`flash_fw.c`) |
|---|---|---|
| `IMG_END` before any image data | refused (status 0x09): base address ≠ our window start | anything outside the window is refused |
| second session after a completed image | the SDK's lock, before this layer: status 0x19 LOCKED until reboot | — |
| invalid bank number | refused at `MEM_DEV` (status 0x11), receiver reset | anything outside the window is refused |
| disconnect while a sector is erased (the receiver would run the kernel's scheduler meanwhile, close the session in the middle of a block and leave the flash out of deep power-down) | — | the erase without waiting waits all the same |
| erase running past the end of the image | — | refused when the sector is outside the window; inside it only the target bank |
| image the bootloader cannot load (code > 0x16000) or longer than the window | refused at the header block (status 0x13) before any erase | the window ends at offset + 0x17000 |
| encrypted image (its padding length, header byte 33, would be lost, and we cannot check its CRC) | refused at the header block (status 0x12) before any erase | — |
| last block holding only the XOR byte | completed without any flash access (CRC update, `CMP_OK`) | zero-length program = no-op |
| `IMG_END` without a complete transfer | refused (status 0x09), receiver reset | — |
| invalid memory type / patch modes | refused (status 0x08) | — |
| foreign GPIO map (would reconfigure other pins) | refused at a block and at `IMG_END` (status 0x08) | — |
| upload while the fallback is unproven | refused at `MEM_DEV` (self-OTA preconditions; `0x20` while the CRC check has no result) | — |
| disconnect mid-upload | session ended, receiver reset, flash to deep power-down | window closed |
| any other code (ours, SDK) writing outside the rules | — | refused and counted |
| `chip_size` shrunk by auto-detect / read underflow | — | size pinned, reads bounded |

For the first install, through the stock receiver, `tools/ble/suota_upload.py` applies its
own rules: a valid bank only, `IMG_END` only after every block was acknowledged, no image
whose file length is a multiple of 4096 B, no image over 70556 B of code without a known
layout, no upload over an unproven fallback; see `tools/ble/README.md`.

## SDK fixes

The SDK tree stays read-only. Our fixes for defects of SDK 6.0.24 are
either in our code or are edit scripts in `fw/sdk-edits/`, applied by `fw/mk/sdk.mk` at
build time to copies in `<OUT_DIR>/gen/sdk`. An edit script holds line numbers, the
SHA-256 of the SDK file it was written for and our own text, never SDK source; the build
stops if the hash does not match. The table also names defects of SDK 6.0.12, which v0.1.0 was
built with, where 6.0.24 has a fix of its own:

| Finding | Fix |
|---|---|
| H1 XTAL16M OTP trim lost after the first sleep (LPCBARESDK-706) | fixed in the SDK: `xtal16m_calibration_check()` records the active trim whatever set it |
| H2 write offset ≠ 0 → `ASSERT_ERROR` (watchdog reset) in `custs1_task.c` | no peer gets there: only a prepared write has an offset, and those are refused (next row); behind that, `app_gatt.c` answers every attribute info request with an error |
| long (prepared) writes: the stack would keep each request in RAM, and no attribute of ours needs one | not supported. `att_filter.c`: a wrapper (`--wrap`) in the SDK's jump table, in front of the ROM's handler of ATT PDUs, refuses every Prepare Write Request; `check_flash_wrap.py` checks that the table holds the wrapper |
| M1 GAPC command error → `ASSERT_ERROR` (races the SUOTA reboot disconnect) | edit 02: `ASSERT_WARNING` for every status (LPCBARESDK-1159). The SDK lets only a disconnect with 0x43 pass; this ROM reports 0x9C when ours races the peer's |
| M2 uninit retention area zeroed at every reset | fixed in the SDK; edit 03 still moves the area out of the bootloader's RAM (see "Reset cause") |
| M3 RAM retention sized from the code end only | fixed in the SDK: the project names the blocks to retain. We retain all (`#error` otherwise) |
| the start-up code counts the lengths in its tables in words, the linker script writes bytes: four times too much would be cleared | edit 03: words; `check_ram_layout.py` compares both tables with the areas |
| the stack lies directly above the heap | edit 03: at a fixed address over free RAM, below the reset mark |
| an image file whose length is a multiple of 4096 makes a SUOTA receiver erase the sector after it too | edit 03: one more word at the end of `.data`; `fix_image_header.py` stops the build if a file has such a length all the same |
| `mkimage` writes 0x00 into byte 33 of the image header, which the boot guard would read as eight failed boots | `fix_image_header.py`: 0xFF, and a check of bytes 33–63 |
| M4/U5 no secure lock after IMG_END | fixed in the SDK: `SUOTAR_SECURE_LOCK_FEATURE` (`#error` otherwise; status 0x19) |
| L1 `suotar_task.c` reads 4/2 value bytes whatever the write length | edit 04: exact lengths, for `MEM_DEV`, `GPIO_MAP`, `PATCH_LEN` and the status configuration (ATT error `0x0D`) |
| the receiver stores the reserved header bytes as the peer sent them, and the boot guard would take them for its marks | edit 05: `0xFF`. It also takes out the `#warning` about the bank selection, which we need |
| the receiver runs the kernel's scheduler while the flash erases | `flash_fw.c`: the erase is waited for |
| L4 `attm_db_128.c` 32-attribute limit | `_Static_assert(CUSTS1_IDX_NB <= 32)` (17 FULL, 22 with DUMP, 12 MINIMAL) |

**ROM fixes.** Much of the BLE stack is in the chip's mask ROM. The SDK replaces ROM code at every
boot and wake-up: 18 functions and 7 message handlers (10 and 4 with SDK 6.0.12, in v0.1.0). What
the ones that a client can reach before pairing do:

| Input | With the fix |
|---|---|
| connection request with timing values outside the specification | ignored, advertising goes on (new: the ROM alone checks only some of the values) |
| channel map update that arrives after its instant | the new map is used at once, the connection stays (new) |
| data packet while an encryption starts | the connection is closed at once with 0x3D (new) |
| request for longer packets with a length or time outside our range | limited to our values, and longer packets are used (new: v0.1.0 rejects the request and stays at short ones) |
| L2CAP packet in fragments | put together before anything reads it (also in v0.1.0) |

Six of the new functions belong to pairing, which this firmware does not use. `tools/emu/test_rom.py`
checks that the image installs the fixes, `test_sdk_fixes.py` what they do (all of the table but the
packet length).

**Resets and deep power-down.** Renesas AN-B-010 warns that a software or watchdog
reset with the flash in deep power-down can leave a device with the secondary
bootloader in external flash unbootable until power is removed. On this device the
boot ROM / bootloader wakes the flash itself: verified on hardware (2026-12-19, SW
reset via SUOTA `REBOOT` with the flash in deep power-down, stock firmware,
`docs/install.md`). The watchdog path uses the same ROM boot and is covered
by inference; its NMI handler is SDK code and cannot wake the flash first. Every reset
we trigger (`REBOOT`, `ROLLBACK`, the automatic rollback, the SUOTA reboot on
disconnect) releases the flash (0xAB) first anyway. `make FLASH_DEEP_PD=0` would avoid
deep power-down altogether.

**Hardware facts (confirmed on a unit).** B1/B2 (CR2032) feed VBAT through diodes; B3
powers only the BM8563. With both CR2032 removed, BLE advertising stopped completely
and resumed on reinsertion while the RTC kept the correct time: pulling the CR2032 cells
is a full power-on reset of the DA14585, so the power-cycle gesture works, and the clock
survives it.
