# Portable drivers

All modules are plain C99, include only `<stdint.h>`/`<stddef.h>`/`<stdbool.h>`, `hal.h`,
`board.h` (and `<string.h>` for memcpy/memset in bthome). Return 0 on success, negative on error.
Host tests: `make -C fw/tests test`.

## shtc3 (`drivers/shtc3/shtc3.h`)
- `shtc3_init()` – wake, read ID (checks `id & 0x083F == 0x0807`), sleep.
- `shtc3_read(&t_centi_c, &rh_centi)` – wake, T-first normal-mode measurement (no clock stretching,
  waits 10 ms then polls), CRC-checked, sleep. `shtc3_read_lp()` – low-power mode.
- `shtc3_start()` / `shtc3_fetch(&t, &rh)` – the same measurement split for callers that sleep in
  between (`SHTC3_MEAS_MS` = 13 ms or more): start wakes the sensor and sends the command (back to
  sleep on error); fetch reads once, CRC-checks and always sends the sleep command. The app uses
  these (no busy wait).
- `shtc3_reset()`, `shtc3_read_id()`, `shtc3_crc8()`, `shtc3_raw_to_centi_c/rh()`.
- Errors: `SHTC3_ERR_I2C`, `SHTC3_ERR_CRC`, `SHTC3_ERR_ID`. Integer math only.

## bm8563 (`drivers/bm8563/bm8563.h`)
- `bm8563_init()` – clears STOP/TEST, flags and interrupt enables (control registers 1 and 2 only;
  the alarm, CLKOUT and timer registers belong to the caller, which keeps its settings there).
- `bm8563_get(&t, &integrity_lost)` / `bm8563_set(&t)` (single 7-register burst, clears VL).
- `bm8563_to_epoch()` / `bm8563_from_epoch()` – UTC, 2000-01-01..2099-12-31; `bm8563_weekday()`.
- `bm8563_time_t`: year (2000..2099), month, day, hour, minute, second, weekday (0 = Sunday).

## bthome (`lib/bthome/bthome.h`)
- `bthome_init(&b, trigger_based)`, then `bthome_add_packet_id/battery/temperature/humidity/voltage()`
  in ascending object-id order (otherwise `BTHOME_ERR_ORDER`).
- `bthome_build_adv(out, cap, &b)` – Service Data (0xFCD2) AD structure; returns length or 0.
- `bthome_build_packet(out, cap, name, &b)` – Flags + optional shortened name + service data,
  at most 31 bytes, returns 0 if it does not fit. Unencrypted BTHome v2 only.

## Cross-check against ESPHome (reference only)
Compared with ESPHome's `components/shtcx/shtcx.cpp` and `components/pcf8563/pcf8563.cpp`
(dev branch, 2026-12): same SHTC3 commands (wakeup 0x3517, sleep 0xB098, read-ID 0xEFC8,
soft-reset 0x805D, measure 0x7866), SHTC3 identified by ID bit 11 (0x800) — consistent with our
`(id & 0x083F) == 0x0807` check; ESPHome waits 200 µs after wakeup (we use 300 µs). PCF8563:
same handling of the VL bit (seconds reg bit 7) and STOP bit, burst write of the 7 calendar regs.
No code was copied (ESPHome C++ is GPLv3); these drivers are independent implementations.
