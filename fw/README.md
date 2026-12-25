# LYWSD02-open firmware (DA14585)

Open replacement firmware for the Xiaomi LYWSD02 clock (DA14585 variant), built with
**arm-none-eabi-gcc** on top of the Dialog SDK 6.0.24.1464. Release v0.1.0 was built with SDK
6.0.12; the sources no longer build with it. Unpack your copy of the SDK with
`../tools/setup_sdk.sh` first.

## Build

The toolchain lives in the `lywsd02-build` Docker image (`../build/Dockerfile`:
Debian trixie, arm-none-eabi-gcc 14.2, newlib-nano, make, python3).

```sh
# from the repo root
docker build -t lywsd02-build build                          # once
docker run --rm -v "$PWD":/work lywsd02-build make -C /work/fw            # FULL, production
docker run --rm -v "$PWD":/work lywsd02-build make -C /work/fw MINIMAL=1  # recovery image
docker run --rm -v "$PWD":/work lywsd02-build make -C /work/fw clean
```

Variants:

* `make` (no flags) = **FULL production image** `lywsd02-open` (name `LYWSD02-open`):
  `DEV_DEBUG` off, so a fault or watchdog expiry resets the chip (SDK NMI handler →
  software reset) instead of halting. `app_diag.c` fails the build if `DEVELOPMENT_DEBUG`
  and `DEV_DEBUG` disagree; DIAG byte 22 reports the build flags.
* `make MINIMAL=1` = **recovery image** `lywsd02-rec` (name `LYWSD02-rec`, version
  `0.1.0-rec`, output `fw/out-min/`): BLE, SUOTA receiver, boot guard, flash firewall,
  control service (BOOT_STATUS, CONTROL, DIAG, DUMP), watchdog. No RTC, SHTC3, e-ink,
  BTHome or HAL code, no UART log (`UART_LOG=1` is refused), no pin driven except the SPI flash.
  The first image to install (`../docs/install.md`).

Options: `VERSION=x.y.z` (image header, max 15 chars; default `0.1.0`), `DEV_DEBUG=1`
(SDK development mode, never for the device), `UART_LOG=1` (debug build of FULL or a FULL
test image with the `arch_printf` log on UART2 TX P0_4, 115200 8N1: boot banner, guard,
RTC/sensor/e-ink events; no image logs without it, since the UART is re-initialised on
every wake and a line keeps the chip active until sent), `NO_PRINTF=1` (no log even with
`UART_LOG=1`), `I2C_KHZ=400`
(default 100), `BATT_PCT=1` (battery percentage in the lower-left field of the panel, which
stock leaves blank; DIAG byte 22 bit7), `FLASH_DEEP_PD=0` (never put the SPI flash into deep power-down;
default 1, `APP_FLASH_USE_DEEP_PD` in `app/app_diag.h`), `OUT_DIR=...` (separate output
directory), `DIAG_DUMP=1` (FULL with the DUMP characteristics; they have no
authentication, so the default FULL build leaves them out; MINIMAL always has them),
`RECOVERY_TEST=1` (test image: CONTROL `FAULT` hangs the CPU so the watchdog resets it,
to exercise the crash counter and safe mode on the device; DIAG byte 22 bit5; never for
daily use), `EINK_TEST=1` (FULL test image `0.1.0-einktest`: EINK_TEST characteristic
`6e440007` for raw e-ink jobs, controller read-back and BUSY/FLG sampling, the live
display experiments; DIAG byte 22 bit6; never for
daily use; see `../docs/behaviour.md` "e-ink test image" and `../tools/eink-test/`).
Both test variants only add code under their own macro: the production images are
byte-identical with or without it.

Every link runs two checks before the `.bin`, `.hex` and `.img` are made; if one fails, none of
these files is left. `tools/check_flash_wrap.py` (see "Flash firewall") fails the build if a
flash call site is not wrapped. The other is `tools/check_ram_layout.py`:
- no two areas overlap, and nothing above `.data` has contents;
- the stack has its `STACK_SIZE` bytes, lies above the heap, and the vector table starts with it;
- the start-up tables clear exactly `.bss` and `RET_DATA` and copy exactly `.data`, and the symbols
  that the start-up code reads them by are the bounds of their sections;
- `retention_mem_area_uninit` (reset-cause mark, crash counter) is in neither table, lies above the
  image, `.bss` and the heap, outside the stack, and ends at or below 0x07FD4000. A bootloader
  overwrites its own RAM at every reset: the one of SDK 6.0.12 uses 0x07FD4000–0x07FD7FFF, the
  Xiaomi one on the unit 0x07FD6000–0x07FD7AFF, so the SDK's bound is the conservative one;
- the fault handlers start without a prologue, which would shift the stack frame they read.

All four RAM blocks stay on in extended sleep (`CFG_RETAIN_RAM_1/2/3_BLOCK` in
`config/da1458x_config_advanced.h`; an `#error` in `app/app_diag.c` stops a build without them).

The build also fails when the `.bin` is longer than 90112 B (`MAX_CODE_SIZE` in `mk/sdk.mk`): the
bootloader loads the code to SysRAM 0x07FC0000 and a longer image overwrites the loader itself.

**Image file.** `tools/fix_image_header.py` runs after `mkimage`. The boot guard keeps its marks in
the reserved bytes 33–62 of the image header and reads a zero bit there as used, so bytes 33–63 must
be 0xFF; `mkimage` writes 0x00 into byte 33, and the tool repairs that. It stops the build if another
of these bytes is not 0xFF, if the image is encrypted, or if the length of the file is a multiple of
4096: a SUOTA receiver would then erase the sector after the image as well, and `tools/ble` refuses
such a file. The linker script avoids that length with one more word at the end of `.data`. The tool
also writes the time stamp, in seconds, each time the image is made: a receiver refuses an image
with the version and time stamp of the one in the target bank, whatever its code. So two builds of
one version that finish within the same second count as the same image.

**SDK fixes** (`sdk-edits/*.edit`, `SDK_EDITS` in the Makefile): `tools/apply_sdk_edits.py`
applies each script to a copy of the SDK file in `<OUT_DIR>/gen/sdk/`, and the build uses the
copy (it prints `EDIT <file>`). A script holds line numbers, the SHA-256 of the file it was
written for and our replacement lines, never SDK text; a different SDK file stops the build. The
SDK tree is never modified.

| Edit | SDK file | What |
|---|---|---|
| 02 | `app_task.c` | an error of a GAPC command is a warning, not a reset (LPCBARESDK-1159) |
| 03 | `ldscript_DA14585_586.lds.S` | reset-cause mark and crash counter directly below 0x07FD4000, the stack below them; lengths in the start-up tables in words; checks of sizes, overlaps and alignment; no image file of whole 4096-byte sectors |
| 04 | `suotar_task.c` | a write to a SUOTA characteristic must have the exact length |
| 05 | `app_suotar.c` | the reserved bytes of an uploaded image header are stored as 0xFF; no `#warning` about the bank selection |

Details: `../docs/behaviour.md` "SDK fixes".

Outputs in `fw/out/` (`fw/out-min/lywsd02-rec.*` for MINIMAL):

| File | What |
|---|---|
| `lywsd02-open.elf` / `.map` / `.lst` | linked image (debug info), map with cross-reference, disassembly |
| `lywsd02-open.bin` | raw SysRAM image from `0x07FC0000` (vector table first) |
| `lywsd02-open.hex` | Intel HEX of the same |
| `lywsd02-open.img` | **SUOTA image**: `mkimage single` + `tools/fix_image_header.py` = 64-byte header (`70 51`, valid `AA`, id `FF`, size, CRC32 = zlib CRC of the payload, version, timestamp) + `.bin` |
| `ldscript_DA14585_586.lds` | generated linker script actually used |

`mkimage` is the SDK tool, built for Linux by `../tools/setup_sdk.sh` as
`utilities/mkimage/gcc/mkimage.exe` in the SDK (an ELF file despite the name).

**Nothing here flashes or talks to the device.** See `../docs/install.md`.

## Layout

```
fw/
  Makefile            our firmware (includes mk/sdk.mk)
  mk/sdk.mk           generic SDK/GCC rules: flags, include paths, core SDK source
                      sets, linker-script preprocessing, ROM symbols, bin/hex/img
  config/             SDK project configuration: the file names and macros the SDK expects
  include/            board.h (pin map), hal.h (portable HAL contract)
  hal/                hal_da14585.c: hal.h on top of the SDK gpio/i2c/systick drivers
  app/                application (see "Application" below); app/test/ = host unit
                      tests + static GATT check (own Makefile)
  drivers/**, lib/**  portable drivers (shtc3, bm8563, eink) and libs (bthome);
                      every *.c is compiled automatically (dirs test/ tests/ host/ skipped)
  sdk-edits/          our fixes to SDK sources, applied to copies at build time
  third_party/        the e-ink waveform tables (not MIT, own LICENSE)
  tests/, qa/         driver tests; static analysis, fuzzing, CBMC
  tools/              build checks, apply_sdk_edits.py, check_publishable.sh
  out/                build output (git-ignored)
```

### What is in the image

* SDK core BLE set = `ble_app_barebone`'s DA14585 Keil target (arch/boot, rwip, rwble,
  drivers, app_modules, DISS), plus SUOTA receiver (`app_suotar`, `suotar`) and `systick`.
* `da14585_586.lib` (ARMCC objects: fixes for ROM functions, radio calibration, ...) linked as-is
  with GNU ld; ROM functions resolved from `da14585_symbols.lds` (no re-implementation).
  `system_library_585_586.c` of the SDK installs the ROM fixes (`../docs/behaviour.md` "ROM fixes").
* Startup/vector table: the SDK's own C file `boot/startup_DA14585_586.c`; then newlib-nano
  `_start` → `main` (`arch_main.c`). The assembler start-up files that the SDK still has do not fit
  its linker script: the stack would get size 0, without a message.
* SDK custom profile CUSTS1 (`app_custs`, `attm_db_128`, `custom_common`, `custs1`).
* App: see below. Behaviour in detail: `../docs/behaviour.md`.

## Application (`app/`)

| File | Role |
|---|---|
| `user_periph_setup.c` | pads (SPI flash; FULL also the HAL's pins), `periph_init()`; its first call of a boot runs `app_diag_early()` + `boot_guard_boot()` (earliest point with a working flash driver) |
| `user_app.c` | SDK callbacks: boot banner, advertising (BTHome service data via `app_adv_set_payload`, or the recovery Service Data; interval 5000 ms (MINIMAL 1500 ms) / 100 ms set on every start, `app_adv_compose`; a timer starts it again when it ended with an error), connection state, CUSTS1 message routing, SUOTA status (bank forcing, firewall window), boot-guard timers (arm 1 s, survived when BLE is up and, FULL, the peripherals ran 15 s; 60 s deadline) |
| `recovery.c` / `recovery_logic.c` | recovery window (10 s, no peripherals), CONTROL `HOLD` / `RESUME`, debounce, survive-due timing, crash counter in uninit retained RAM and safe mode (`docs/behaviour.md` "Recovery window, HOLD and safe mode"); starts the FULL peripherals |
| `app_main.c` | FULL only, application core: peripheral init (from `recovery.c`, when the window closes), minute tick aligned to the RTC, measurement (SHTC3, GPADC VBAT), BTHome payload, non-blocking e-ink jobs (panel types 0, 1, 2, 3 and 6; only type 0 was seen on a real clock), settings in RTC registers |
| `app_gatt.c`, `user_custs1_def.[ch]`, `config/user_custs_config.h` | GATT database (Xiaomi `ebe0ccb0` subset in FULL + control service `6e440001`) and write handling, DUMP streaming |
| `att_filter.c` | wrapper of the ROM's handler of ATT PDUs: long (prepared) writes are refused |
| `boot_guard.c` / `boot_guard_logic.c` | rollback to the other bank (GATT command, power-cycle gesture, watchdog loops); flash-write safety rules; self-OTA preconditions |
| `flash_fw.c` / `flash_fw_logic.c` | flash firewall: `--wrap` wrappers of every mutating SPI-flash driver function, chip size pinned to 512 KB, reads bounded; pure policy |
| `suota_guard.c` / `suota_guard_logic.c` | wrappers of the SDK SUOTA receiver entry points (`app_suotar_read_mem`, `app_suotar_img_hdlr`): bank/precondition/sequence checks, disconnect clean-up |
| `app_diag.c` | reset cause, SPI flash JEDEC ID/size, hardware record 0x38400 (DIAG + UART banner), shared flash open/close helpers (deep power-down switch `APP_FLASH_USE_DEEP_PD`), flash wake-up before our resets |
| `app_dump.c` | read-only DUMP of flash, ROM, OTP and chip registers |
| `app_logic.c` | pure logic, no SDK: battery %/average/low, comfort rule, time/tz math, GATT value formats, RTC settings record, BTHome payload, delay before advertising is tried again, DIAG format, hardware-record decision, dump bounds |
| `lywsd02_app.h` | tunables (`APP_MEAS_INTERVAL_S` 60, `APP_CONN_TICK_MS` 1000, `APP_SHOW_BLE_ICON`, `APP_SHOW_BATT_PCT`, `APP_EINK_RELEASE_PINS`) and module interfaces; `APP_ADV_INTERVAL_MS` (5000, MINIMAL 1500) is in `config/user_config.h` |

Host tests (pure logic incl. the boot-guard rules; no SDK needed) and the static GATT
check of the linked image:

```sh
docker run --rm -v "$PWD":/work lywsd02-build make -C /work/fw/app/test test
docker run --rm -v "$PWD":/work lywsd02-build make -C /work/fw/app/test gatt   # after a build
docker run --rm -v "$PWD":/work lywsd02-build make -C /work/fw/app/test gatt-min  # after MINIMAL=1
```

`test` covers `app_logic.c`, `boot_guard_logic.c` (layout rules from the real
bootloader: headers ≥ 0x2000, ≤ 0x40000, Xiaomi data 0x36000–0x7FFFF; SUOTA target
choice; a way back on every accepted layout), `flash_fw_logic.c` (firewall
windows and verdicts, no write ever into 0x36000–0x7FFFF), `suota_guard_logic.c` (MEM_DEV/IMG_END/block
decisions, IMG_END base address and GPIO map), `recovery_logic.c` (window, HOLD,
debounce, survive/clean timing on a simulated clock, crash record and counter rules,
advert AD, guard step), DIAG format 4, hardware record and dump bounds. `gatt`/`gatt-min` check the linked attribute table (both variants; `OUT=`/`OUT_MIN=`
select another build): the default FULL image must have no DUMP characteristics, MINIMAL
must have them (`gatt OUT=… DIAG_DUMP=1` for a DUMP build); every primary-service row
must declare the UUID length of its value (a 128-bit service with uuid size 2 is
published as its 16-bit truncation, e.g. `0x5999`, as the first MINIMAL did). The
emulator (`../tools/emu`) runs the linked image itself; `LYWSD02_EMU_LAYOUT=xiaomi` runs
its synthetic scenarios with the real bank offsets 0x4000/0x1F000.

**Real layout.** `test_real_dump` (host) and `scenario_real_dump` (emulator
`test_boot_guard.py`, `test_suota_fw.py`) build the flash from the unit's dump at run
time (a dump of your own clock, `dumps/flash_00000000_00040000.bin` or `$LYWSD02_DUMP`; private, never
committed) and print `SKIP` without it. The emulator ones read the dump, so run them with
`uv run --with unicorn==2.1.4 --with pyelftools python -I tools/emu/<test>.py`.

## Flash firewall

`app/flash_fw.c` is the single enforcement point for every SPI-flash erase, program and
register write of any code in the image, the SDK SUOTA receiver included (policy and
the "covered where" table: `../docs/behaviour.md`, "Flash firewall"). The
Makefile links with `-Wl,--wrap=<fn>` for every mutating function of
`sdk/platform/driver/spi_flash/spi_flash.c` (`FLASH_WRAP`), plus the chip-size setters
and the reads, for the two SUOTA receiver entry points (`SUOTA_WRAP`) and for the ROM's
handler of ATT PDUs in the SDK's jump table (`ATT_WRAP`, `app/att_filter.c`).
`tools/check_flash_wrap.py` then checks the linked ELF, also that the SUOTA task and the jump table
use the wrappers (`WRAP_USERS`), and prints the evidence:

```
spi_flash_block_erase   real linked  __wrap refs: app_suotar.o; real called by: __wrap_spi_flash_block_erase
spi_flash_page_program  real linked  __wrap refs: boot_guard.o; real called by: __wrap_spi_flash_page_program, spi_flash_write_data
spi_flash_write_data    real linked  __wrap refs: app_suotar.o; real called by: __wrap_spi_flash_write_data
...
flash wrap check: OK
```

`spi_flash_write_data` → `spi_flash_page_program` is the driver's internal call (same
object, behind the wrapped `write_data`). Functions that are not linked are listed as
such; a mutating driver function that is linked but not wrapped fails the build.

`app_adv_set_payload(svc_data, len)` replaces the advertising data with one Service Data
AD (type `0x16`; `svc_data` = UUID LE + data, max 26 bytes; `len 0` restores the
default), applied immediately while advertising, else at the next adv start.

### HAL notes (`hal/hal_da14585.c`)

* GPIO via SDK `GPIO_ConfigurePin/SetActive/SetInactive/GetPinStatus`. Every pin set up
  through hal.h is mirrored in a retained shadow table and re-applied from
  `set_pad_functions()` after each wake-up (GPIO registers are in the peripheral power
  domain, which is off in extended sleep).
* Delays via the SDK systick driver (SysTick on the 1 MHz reference); `hal_delay_ms`
  reloads the watchdog every second.
* I2C: two physical buses share the one I2C block (as in the stock firmware), routed by
  address: `0x70` (SHTC3) → sensor bus P0_1/P0_2 (P2_1 sensor power driven HIGH first),
  anything else → RTC bus P1_2/P1_3 (BM8563 `0x51`). Only the active bus is muxed to the
  I2C function (mode `0x300` like stock); both are plain GPIO inputs otherwise. The
  controller is initialised per transaction and clock-gated afterwards; all waits have
  timeouts, including the controller enable/disable handshakes (done here, 200 × 1 µs,
  instead of the SDK `i2c_init()`/`i2c_release()`, which poll forever). The SysTick
  delay is bounded by an iteration cap as well. Write+read uses a repeated START (all commands are queued back-to-back,
  IRQs masked only while queueing, because the DA14585 controller sends STOP whenever
  its TX FIFO runs empty). Return: 0 ok, -1 timeout/bus error, -2 NACK, -3 bad args.

## Memory

`arm-none-eabi-size`:

| Image | text | data | bss | `.bin` | `.img` |
|---|---|---|---|---|---|
| FULL `lywsd02-open` | 55632 | 1152 | 9604 | 56784 | 56848 |
| MINIMAL `lywsd02-rec` | 42984 | 1144 | 9692 | 44128 | 44192 |
| FULL + `DIAG_DUMP=1` | 57068 | 1152 | 9868 | 58220 | 58284 |

The stack (1536 bytes) counts as bss. The numbers are of the current sources, not of the release
v0.1.0.

FULL layout:

| Region (SysRAM 0x07FC0000–0x07FD7FFF, 96 KB) | Address | Size |
|---|---|---|
| vectors `ER_IROM1` + patch table `ER_IROM2` | 0x07FC0000 | 0xC0 + 0x50 |
| TRNG buffer `LR_TRNG_ZI` (must be < 64 KB) | 0x07FC0110 | 0x400 |
| code+rodata `ER_IROM3` … `.data` | 0x07FC0510 | ends 0x07FCDDD0 |
| `.bss` + non-retained heap `ER_NZI` | 0x07FCDDD0 | ends 0x07FCE400 |
| free for growth | 0x07FCE400–0x07FD39E8 | 21 KB |
| stack | 0x07FD39E8–0x07FD3FE8 | 0x600 |
| `RET_DATA_UNINIT` (reset-cause mark + crash record; not in the zero table, above the stack and below the bootloader's RAM at 0x07FD4000, `sdk-edits/03`) | 0x07FD3FE8 | 0x14 (of 0x18) |
| retained `RET_DATA` + `RET_HEAP` | 0x07FD41EC | 0x944 + 0xFFC |
| BLE exchange memory | up to 0x07FD8000 | — |

The stack and `RET_DATA_UNINIT` have the same addresses in every variant. Under the stack is only free
RAM, so an overflow reaches neither the marks nor a heap.

Our code (`size` of the objects, text): app ≈ 17.8 KB (app_main 2.8, boot_guard 3.0 + 2.4
logic, app_logic 1.7, user_app 1.7, flash firewall 1.5, recovery 1.4, app_gatt 1.0, SUOTA
checks 0.8, diag 0.8, GATT table 0.6), CUSTS1 SDK sources 3.6 KB, HAL 1.6 KB, drivers ≈
6.2 KB (eink 3.9, its font and segment maps 0.5, bm8563 1.1, shtc3 0.6) plus generated
e-ink tables, bthome 0.4 KB. The stock firmware's code is ~69 KB.

## Deviations from the stock SDK setup

1. Sources, start-up file, linker script and ROM symbol table are those of the SDK's own GCC project
   for the DA14585; the linker script with `sdk-edits/03`. The ROM symbol table is used as it is;
   `tools/rom_symbols.py` marks its functions as such, or the linker warns about every call to them.
2. Include path: the list of that project (GCC headers only, CMSIS 5.9.0).
3. SDK sources get `-Wno-array-bounds -Wno-comment` (two harmless GCC warnings about one SDK
   file); our code builds with `-Wall -Wextra`, zero warnings.
4. Config vs `ble_app_barebone`: `CFG_DEVELOPMENT_DEBUG` off by default (BKPT asserts lock
   up a device without a debugger; reservation checks for all board pins are in
   `GPIO_reservations()` for `DEV_DEBUG=1`), `CFG_PRINTF` only with `UART_LOG=1` (UART2 P0_4),
   `CFG_SPI_FLASH_ENABLE` + `CFG_PRF_SUOTAR` (SUOTA), extended sleep,
   `CFG_RET_DATA_SIZE` 2560 (2816 with `DIAG_DUMP=1` or `DEV_DEBUG=1`) + `CFG_RET_DATA_UNINIT_SIZE` 24,
   all RAM blocks retained, `CFG_PRF_CUST1` (custom GATT), `SPI_FLASH_DEV_SIZE` 512 KB, LP clock
   XTAL32 (board has the 32.768 kHz crystal Y2).
5. SUOTA receiver (`config/da1458x_config_advanced.h`): the bank is ours to choose
   (`SUOTAR_ALLOW_BANK_SELECTION` 1; the default takes the older image, which is the fallback), the
   lock after a completed image is on, and there is no version check on uploads.

## Known gaps / TODO

* Stock GATT not implemented: history (`ebe0ccb9`/`ba`/`bb`/`bc`/`d1`, flash ring at
  0x4C000), display-refresh settings `ebe0ccc3`, disconnect `ebe0ccc8`,
  `ebe0ccc2`/`d2`/`d3`/`d4`, Mi Home/MIBLE.
* The RTC settings record (tz, units) uses the BM8563 alarm/timer registers and is written at
  boot only if they do not hold it (bits the PCF8563 family does not implement are ignored).
  Verify on hardware that they read back as written: a `UART_LOG=1` build must not print
  `rtc: settings record written` at every boot.
* Battery thresholds are the stock chip-side ones (behind the D8/D9 diodes); calibrate
  the % curve against real cells if needed.
* P2_0 (`BOARD_FLASH_PWR`): stock samples it at boot with the pull-down on, as a
  factory-test strap (high = display test mode 3); we never configure or drive it (both
  variants). DUMP region 3 reports `P2_DATA_REG` / `P20_MODE_REG`.
* Idle I2C pins are GPIO inputs without internal pulls; confirm external pull-ups (and
  idle current) on the PCB. P2_1 (sensor power) stays HIGH after the first sensor access.
* `arch_printf` output during sleep transitions is not verified.

## Vendor material

None is stored here except the e-ink waveform tables in `third_party/xiaomi-lywsd02-waveforms/`
(data only, **not MIT**, own `LICENSE` and `WHENCE`). If that directory is absent,
`drivers/eink/tools/extract_tables.py` generates `out/gen/eink_lut.c` from your stock image
(`STOCK_IMG`, default `../stock/chameleon_plus_wf.img`). Glyphs, panel wiring and icon segments are
hand-authored in `drivers/eink/eink_font.c`. `make -C fw eink-check` (needs `STOCK_IMG`) verifies
the waveforms, the font and the WF map against the stock image, `../tools/emu/test_eink_diff.py` the
maps of every panel type. `make -C fw eink-test` runs the host tests of the display driver, without
and with the test jobs of `EINK_TEST=1`; `../tools/verify.sh` runs them too.

`tools/check_publishable.sh` checks every tracked file for vendor text, stock-derived data, binaries
and personal data, and exits non-zero if it finds any. Outside CI it also looks at the commits that are
not in `origin/main`: their author and committer addresses must end in `@users.noreply.github.com` (the
committer may also be GitHub itself, `noreply@github.com`). `tools/test_check_publishable.py` tests that
part. See `../docs/licensing.md`.
