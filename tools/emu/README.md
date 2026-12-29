# tools/emu — Unicorn test bench for the DA14585 firmware

Host-side emulation of firmware code in [Unicorn](https://www.unicorn-engine.org/) 2.1.4
(QEMU-based CPU emulator, Cortex-M0, Thumb). It needs no device and no SWD. Every
script declares its dependencies in a PEP 723 header (`unicorn==2.1.4`, `pyelftools`)
and runs with `uv run --script`.

What you need: the Dialog SDK (`sdk/dialog-6.0.24`, or `SDK_ROOT=<path>`) for the ROM symbol
table, and a firmware build. Four more inputs are private to you, optional, and git-ignored:

| Input | Default path | Without it |
|---|---|---|
| dump of the mask ROM of your own chip | `dumps/rom_00000000_00020000.bin` (`LYWSD02_ROM`) | the suites run with Python stand-ins for the ROM; `test_rom.py` checks only which ROM fixes the image installs; `test_sdk_fixes.py` is skipped |
| stock firmware image 1.1.2_0097 | `stock/chameleon_plus_wf.img` (`STOCK_IMG`) | the other bank holds a stand-in image with a valid header; `test_eink_diff.py` is skipped |
| the clock's own bootloader | `dumps/bootloader_00000000_000018b0.bin` (`LYWSD02_BOOTLOADER`), else the start of the flash dump | `test_bootloader.py` is skipped |
| flash dump of your own clock | `dumps/flash_00000000_00040000.bin` (`LYWSD02_DUMP`) | the "real dump" scenarios print `SKIP` |

```sh
# from the repo root; build the firmware first if fw/out is missing:
#   docker run --rm -v "$PWD":/work lywsd02-build make -C /work/fw
uv run --script tools/emu/flashmodel.py          # flash model self-test
uv run --script tools/emu/test_boot_guard.py     # boot guard + fault injection     (-v: boot logs + flash ops)
uv run --script tools/emu/test_bootloader.py     # the real bootloader starts our image, from the reset vector on
uv run --script tools/emu/test_suota_fw.py       # real SDK SUOTA receiver vs flash firewall, DUMP
uv run --script tools/emu/test_recovery.py       # recovery window, HOLD, survived timing, crash loop -> safe mode

uv run --script tools/emu/test_eink_diff.py      # e-ink bus: stock vs our driver, every panel type  (-v: full decoded traces, --types 0,2: only these)
uv run --script tools/emu/test_eink_busy.py      # refresh waits end on BUSY (wake-up controller model), fallback, DIAG counters
uv run --script tools/emu/test_eink_panels.py    # boot, updates, sleep and lost jobs on a clock of each panel type (~40 s)
uv run --script tools/emu/test_meas.py           # SHTC3 read in the e-ink job's step 1 (no busy wait), timer path
uv run --script tools/emu/test_rtc.py            # RTC time and settings: boot, clock and units writes with bus faults, a new connection
LYWSD02_ELF=fw/out-einktest/lywsd02-open.elf uv run --script tools/emu/test_eink_job.py   # EINK_TEST jobs (make EINK_TEST=1)
uv run --script tools/emu/test_devices.py        # the models of the devices, seen through our firmware
uv run --script tools/emu/test_faults.py         # a broken RTC, sensor, I2C bus or BUSY line: the rest goes on, update and rollback work
uv run --script tools/emu/test_battery.py        # a weak battery: readings, sign, percentage, boot guard
uv run --script tools/emu/test_day.py            # 4 h 30 min over midnight, a client, missed readings
uv run --script tools/emu/test_rom.py            # ROM fixes in the image; native mask ROM: load, guard, kernel timer on the real path
uv run --script tools/emu/test_sdk_fixes.py      # what those fixes do: each input with the fix and with the ROM's own code
uv run --script tools/emu/bootloader_model.py <flash.bin>   # which bank would boot
```

### ROM mode

`LYWSD02_ROM=<path>|off` selects how the mask ROM is handled. Unset: the dump
`dumps/rom_00000000_00020000.bin` when it exists (git-ignored, never committed),
else off. Each test prints one line naming the mode, e.g.
`emu: ROM mode: native (…/rom_00000000_00020000.bin, md5 …, contents ok; …)` or
`emu: ROM mode: off (…)`.

- **native**: the 128 KB dump is mapped read-only + exec at `0x07F00000`. Before use,
  six of its words are checked by their hash; on a mismatch the dump is refused and the
  bench falls back to off mode, with a message.
- **off**: the bench behaves as before ROM support: every ROM fetch is trapped and a few
  helpers are faked in Python (see below).

All suites pass in both modes on FULL and MINIMAL. Their ROM use is limited to the
compiler helpers (`memcmp`, `__aeabi_uidiv`, `__aeabi_idiv`, `__ARM_common_switch8`,
`__aeabi_memset`), which run natively in ROM mode. Four suites go further: `test_rom.py` runs
the BLE stack, `test_suota_fw.py` too with a connected client (`fwboard.Client`),
`test_sdk_fixes.py` with packets from the link layer up, and `test_bootloader.py` its start-up. `tools/verify.sh` runs every suite in
the default mode, and with a dump also `test_recovery.py`, `test_boot_guard.py`, `test_suota_fw.py`,
`test_eink_diff.py`, `test_rom.py`, `test_bootloader.py`, `test_devices.py`, `test_faults.py`,
`test_battery.py` and `test_day.py` with `LYWSD02_ROM=off`.

`LYWSD02_ROM_TRACE=1` (stderr) or `=<file>` logs every entry into a ROM function: native
entries (`entry`), jump-table dispatches (`jt`), stubs (`stub`), and off-mode traps
(`trap`), with r0-r3 and the caller.

To test another build, point the tests at it:
`LYWSD02_ELF=/path/lywsd02-open.elf` (and optionally `LYWSD02_IMG`; by default the `.img`
next to the ELF). Each test prints the path and md5 of the ELF and image it tested.
`test_boot_guard.py`, `test_suota_fw.py`, `test_recovery.py` and `test_bootloader.py` run
against both builds; run them twice:

```sh
LYWSD02_ELF=fw/out/lywsd02-open.elf    uv run --script tools/emu/test_boot_guard.py   # FULL
LYWSD02_ELF=fw/out-min/lywsd02-rec.elf uv run --script tools/emu/test_boot_guard.py   # MINIMAL
LYWSD02_ELF=fw/out/lywsd02-open.elf    uv run --script tools/emu/test_suota_fw.py
LYWSD02_ELF=fw/out-min/lywsd02-rec.elf uv run --script tools/emu/test_suota_fw.py     # + DUMP
LYWSD02_ELF=fw/out/lywsd02-open.elf    uv run --script tools/emu/test_recovery.py
LYWSD02_ELF=fw/out-min/lywsd02-rec.elf uv run --script tools/emu/test_recovery.py     # counter only
LYWSD02_ELF=fw/out/lywsd02-open.elf    uv run --script tools/emu/test_bootloader.py
LYWSD02_ELF=fw/out-min/lywsd02-rec.elf uv run --script tools/emu/test_bootloader.py
```

`test_eink_diff.py` needs the FULL build (the MINIMAL build has no display code). The other suites
that need a device pass with 0 checks on MINIMAL; `test_faults.py` has one check there: no device
is touched. The percentage on the panel, in `test_battery.py`, needs a `BATT_PCT=1` build;
`test_devices.py`, `test_faults.py` and `test_day.py` are for builds without it.

The tests exit with status 0 only if every check passes.

## Files

| File | What |
|---|---|
| `emu_core.py` | Unicorn harness: memory map, ROM trap (off) or native ROM with BKPT stubs (ROM mode), `call()`, `probe()`, MMIO (GPIO model, register file), polling/budget guard, printf capture, ELF/DWARF symbol lookup |
| `rommodel.py` | ROM mode: dump selection and verification, ROM symbols, trampoline decoding, patch hooks, stub tables with reasons, BLE core and patch unit register models (`uv run --script tools/emu/rommodel.py` lists trampolines and hooks) |
| `devices.py` | the devices of the clock, all working, on every emulated clock (`Emu.devices`): RTC, sensor, battery; the faults; `PanelBusy` + `Wave`, the BUSY line of the panel with the wake-up controller. See "The devices" |
| `i2cmodel.py` | the chips behind `devices.py`: the DesignWare I2C master at `0x50001300` (`DwI2c`), the BM8563 RTC (`Bm8563`, `0x51`, a log of register writes) and the SHTC3 sensor (`Shtc3`, `0x70`, measurement with CRC), each with finer faults |
| `panel.py` | the panel's side of the wire: the decoder (`decode()`: words, resets, driven pins) and `Screen`, the picture on a WF, W2 or W3 panel as text |
| `overlay_windows.py` | puts the real words of the patch windows over the ROM dump (see "ROM mode in detail") |
| `flashmodel.py` | `SpiNorFlash` (SPI NOR chip) + `Da14585Spi` (SPI controller registers at `0x50001200`) + `wire_cs()` (CS# = GPIO P0_3) |
| `bootloader_model.py` | SDK secondary bootloader `loadActiveImage()`/`findlatest()` in Python, reading through the flash model |
| `fwboard.py` | our firmware on the emulated board: payload load, stubs, `periph_init()`; FULL or MINIMAL build. ROM mode: `arch_rom_init()` at load, `system_init_native()`, `MainLoop`, `Client`, a connected central: ATT requests to the ROM's server, no radio and no L2CAP, and `Stack`: packets from the link layer up |
| `fwstatus.py` | decoders for BOOT_STATUS (format 1/2), DIAG (format 1/2/3/4) and the BTHome advertisement |
| `test_boot_guard.py` | boot-guard scenarios over persistent flash, fault injection, survived gating |
| `test_bootloader.py` | the clock's own bootloader against `bootloader_model.py`, then our image from its reset vector: power-on, watchdog resets, rollback |
| `test_suota_fw.py` | the real SDK SUOTA receiver against the flash firewall and the SUOTA layer; DUMP handlers |
| `test_eink_diff.py` | differential e-ink bus test, one comparison per panel type stock drives, and a render sweep |
| `test_eink_panels.py` | the whole FULL firmware on a clock of each panel type (hardware record, first refresh, wake-ups, minute updates, lost jobs, BUSY of A1) |
| `test_eink_busy.py` | FULL: the refresh waits of a WF and of an LN panel end on BUSY, through a model of the wake-up controller and the SDK's real message path; the fixed wait as the fallback; the DIAG counters |
| `test_meas.py` | FULL: the SHTC3 is read in the first wait of the display job, never too early; a timer reads it when no job runs; a sensor that does not answer |
| `test_eink_job.py` | EINK_TEST characteristic of the `make EINK_TEST=1` image: gating (window, busy), clock-face suspension, job bus traces against the production driver path, reset / no-reset / plane 2 / pad / release / deep sleep (DSLP `07 A5` last, the `NO_RESET` refusal until a reset); READ (SDA released before the first read clock, emulated controller, refusals); SAMPLE timelines and select pages; on a production image: nothing compiled in |
| `test_rom.py` | the ROM fixes the image installs (both modes); ROM mode: dump checks, trampolines, patch unit, replaced message handlers, native helpers, the guard, and the kernel timer on the real boot path (system_init → GAPM reset → `ke_flush` → re-arm → guard timer → survived) |
| `test_sdk_fixes.py` | ROM mode only: the ROM fixes a client reaches before pairing (connection request, channel map update, data packet while an encryption starts, L2CAP packet in fragments), each input with the fix and with the ROM's own code; and that our application always advertises again |
| `test_recovery.py` | recovery window / HOLD / debounce / survived timing / crash counter / safe mode on the real `user_app_init()` with a kernel-timer and advertising model; peripheral access trace (I2C, GPADC, e-ink/I2C/sensor pins). Its harness (`Unit`, `Run`) is the one of all suites below and of the e-ink and measurement suites, but for `test_eink_diff.py` |
| `test_rtc.py` | the RTC (`i2cmodel.Bm8563`) and the values a client writes and reads: settings record at boot, answers to clock and units writes when transfers fail, writes that repeat, an RTC that answers again (panel types WF, LN and A1; `--type N` runs every scenario on one type), the clock and units values at a new connection. Connections and writes go through the SDK's handlers (application task, CUSTS1); the ATT layer and its database in the ROM are not run, a table of stored values stands in |
| `test_devices.py` | FULL: the models themselves: what a test sets there reaches the firmware through its real drivers, a fault looks to it as it says, `Screen` reads what the driver was told to show and finds a damaged word |
| `test_faults.py` | FULL: a clock with a broken device, see below; MINIMAL: no device is touched |
| `test_battery.py` | FULL: a weak battery, see below |
| `test_day.py` | FULL: an ordinary day of the clock, see below |

## What is emulated, modelled, stubbed

| Part | How |
|---|---|
| CPU, SysRAM `0x07FC0000–0x07FD7FFF` | Unicorn. Code is loaded as the bootloader would load it: the bank payload for our firmware, `img[64:]` for stock |
| Mask ROM `0x07F00000–0x07FBFFFF`, off mode | **not available.** A code hook traps every fetch in this range and looks up the name in the SDK `da14585_symbols.lds`. Emulated in Python: `__aeabi_(u)idiv(mod)`, `memcpy`/`memset`/`memclr`/`memcmp`, `__aeabi_uread4/uwrite4/llsl/lmul`, and Keil's `__ARM_common_switch8` (the stock jump tables). `platform_reset` acts as a reset. Every other ROM call is logged and returns 0. The window is filled with `BKPT` so that an untrapped fetch cannot run silently |
| Mask ROM, ROM mode | the verified dump runs natively at `0x07F00000–0x07F1FFFF` (`0x07F20000–0x07FBFFFF`, the OTP window and the return magic stay trapped as in off mode). See "ROM mode in detail" |
| SysRAM at address 0 | opt-in `Emu.map_remap0()`: SysRAM is shown at `0x00000000` as well (the chip remaps address 0 to SysRAM after boot), so a NULL-pointer access lands in `0x07FC0000 + addr`; writes through it are recorded in `Emu.remap0_writes`. Without it address 0 is unmapped and such an access stops the run |
| Peripherals `0x50000000–0x5000FFFF` | Unicorn `mmio_map` callbacks (one read and one write callback per access; this is the MMIO form of memory hooks, and the read value is returned directly instead of being written to backing RAM first). **GPIO** P0..P3: DATA/SET/RESET/MODE, the latch, edge listeners. **SPI controller**: 8/16/32-bit words, MSB first; a write to `RX_TX_REG0` completes the transfer at once and sets `SPI_INT_BIT`; 9-bit mode is not modelled. **SYS_CTRL_REG**: a `SW_RESET` write ends the run as a reset (see "Chip resets"). **SYS_STAT_REG**: every domain is reported up. Everything else (watchdog, CLK_*, PMU, UART, POR_TIMER_REG, …) is a register file that accepts writes and reads back the last value; `Emu.status_bits` (opt-in) names bits that always read as set, e.g. a clock-ready flag. **GP_ADC_CTRL_REG**: a conversion is over at once; the battery input gives `Emu.devices.battery_mv`, a muted input the middle of the range, any other input 0 |
| RTC, sensor, battery, BUSY | `devices.py`, working on every clock that `fwboard.new_emu()` makes; see "The devices" |
| SPI flash | `SpiNorFlash` (every transaction's opcode is also kept in `opcodes`): `9F`, `90`, `05`, `06`/`04`, `01` (logged), `02` page program (AND semantics, wraps within the 256-byte page), `20/52/D8/60/C7` erase, `03`/`0B` read, `B9` deep power-down, `AB` release (+ RES ID). In deep power-down every command except `AB` is ignored and logged, and MISO reads `0xFF`. Programs and erases take effect when CS goes high and are logged with their address ranges. After a write operation the status register reports BUSY for one read (`busy_polls`; `erase_polls` for longer erases), which exercises the driver's polling; until then every other command is ignored and logged. JEDEC: `856013` (an unknown 4-Mbit ID, P25Q40H) or `EF3012` (W25X20CL) |
| BLE core `0x40000000` | off mode: plain RAM. ROM mode: `rommodel.BleCore` (see below) |
| Not modelled | interrupts/NVIC (the ROM-mode main loop calls `rwble_isr` itself, `PanelBusy` the wake-up callback), SysTick, timers, sleep, clocks, radio, UART output; the timing of the I2C bus and of the ADC; the physics of the panel (ghosts, temperature); RTC contents that survive a reset: each emulated boot has new chips with a valid time |
| Guard (both modes) | a peripheral or BLE register (the SPI flash controller excepted: it is a modelled device) read 200 000 times with the same value and no MMIO write in between stops the run with `PollingLoop`; a call that uses up its instruction budget (`max_insns`, 20 M) raises `EmuError`. Both messages name the PC and its symbol (ROM symbol in ROM mode, else the ELF function), e.g. `MMIO polling loop: pc=0x7f0c8be (ROM ea_time_get_slot_rounded+0x6) read 0x400000fc = 0x1 200000 times`. `Emu.call(timeout_s=…)` adds a wall-clock limit |
| Stack | the image's own `__StackTop` (from the ELF), so emulated calls do not overwrite the retained sections |
| Peripheral access trace | `Emu.mmio_log` (optional): every register access outside the SPI controller and the GPIO model |
| Stubbed SysRAM functions | ours: `arch_printf` (captured; absent in MINIMAL / NO_PRINTF builds), `patch_func` (ROM patch unit; off mode only, it runs natively in ROM mode), `hal_delay_us/ms` (recorded, the fake clock advances; absent in MINIMAL), `platform_reset_func` (reset); in a `test_recovery.Run` the kernel timers and the SDK's advertising calls (a model of each), `default_app_on_init` (nothing), the ROM's `ke_msg_alloc` / `ke_msg_send` (one buffer, and the message is dropped: `test_rtc.Bench` delivers them), and with a panel `arch_ble_force_wakeup` (nothing) and the ROM's `ke_msg_send_basic` (`PanelBusy` delivers the message to `TASK_APP`); in `test_suota_fw.py` also `suotar_send_status_update_req` / `suotar_send_mem_info_update_req` (they allocate kernel messages; recorded), `user_app_adv_start` and `app_easy_timer` (recorded; `Rx.run_timers()` calls the callbacks: the background CRC check); in the gating scenario `app_easy_timer` (recorded, returns a handle). Stock: `arch_printf`, `arch_printf_process`, `app_easy_timer` (records the delay and callback; the harness calls the callback after advancing the fake clock), `disp_t0_delay`/`disp_t0_long_delay` (recorded; see below) |

### The devices

Every clock made by `fwboard.new_emu()` has all its devices, and they work: a test breaks only what
it is about. The RTC has a valid time (2026-12-24 12:00 UTC at the reset), the sensor gives
readings, the battery has 2950 mV. They are plain attributes of `Emu.devices`:

| | |
|---|---|
| `rtc` | `Bm8563`: `now()`, `vl`, `held` (registers that hold no valid time), `writes` |
| `sensor` | `Shtc3`: `temp_c` and `rh` of the next measurement, `log` |
| `battery_mv` | what the ADC measures |
| `clock` | the time the chips see, in ms: the fake clock of the emulator, in a `test_recovery.Run` the clock of its kernel timers |

The BUSY line needs kernel timers, so it is there in a `Run` only (`Run.panel`, a `PanelBusy`). The
line goes low with each refresh and high after the times measured on a WF clock (`Wave.rise`; W2 and
W3 get the same times, which nobody has measured; LN gets 1.2 s and 2.9 s, from the code of the
battery saver project, see `docs/eink-controller.md` §8). On A1 it stays high until a test moves it:
its BUSY during a refresh is not modelled. A power-off does not move the line. A busy panel ignores it,
seen on LN and assumed on the other types: `panel.update_faults()` finds one that comes too early in the
words on the wire, and `Screen` (below) lets the refresh go on and the panel keep its power.

How to break a part:

| Fault | How |
|---|---|
| the RTC, the sensor or both do not answer | `Emu.devices.no_rtc()`, `no_sensor()`, `absent()` |
| the I2C controller does not finish a transfer | `dead_bus()`: the I2C registers are a plain register file, so our HAL waits for room in the transmit FIFO until its time-out, in each transfer (slow to emulate) |
| these faults are over | `repair()`; the chips kept their state, and the RTC ran on |
| from the reset on | `Unit(name, fault="no_rtc")`, the name of one of these methods; it holds for every boot of this unit |
| one kind of transfer fails | `refuse` of a chip; `nack`, `refuse_readback` of the RTC (`i2cmodel.py`) |
| BUSY stuck, late or with a glitch | `Unit(name, wave=Wave(stuck="low"))`; `stuck="high"`, `rise`, `glitch`, `race`; in a run `Run.panel.wave` |
| the test drives BUSY itself | `Unit(name, wave=Wave(stuck="low"))` or `"high"`, then `Run.panel.set_busy()` |
| a weak battery from the reset on | `Unit(name, battery_mv=2300)`; in a run `Emu.devices.battery_mv` |

A bare `Emu()` has none of these devices. It is for code that needs none: the stock side of
`test_eink_diff.py`, the clock's own bootloader, the start-up code alone.

What the panel shows: make a `panel.Screen(run)` right after `Unit.boot()`. `Screen.read()` gives a
`Picture`, such as `Picture("12:00", "20.1 C", "58 %", "(^_^)", hint="3")`; `Screen.updates` lists the
finished updates with their time and kind. A refresh counts when its waveform is over; one that a reset
cuts off leaves the old picture. `Screen` reads the words on the wire by `docs/eink-segment-map.md`, not
through our driver's tables, so an error in those shows. A damaged word, or segments that form no digit
or sign, raise `PanelError`; so does a `read()` in the middle of a full refresh (`Screen.seen()` returns
the text of the error instead), and a reset of a panel that was not switched off after its refresh. A
test that ends a job early calls `Screen.cut_off()`, so that no part of it counts for the next update.
`Screen` takes what it has read out of `Emu.events` (450,000 events an hour), so other checks of the
same run cannot use them.

### Chip resets

A reset (a write of any width that sets `SW_RESET`, `platform_reset`) stops the run and is recorded
for good in `Emu.resets`. Unless the test runs that code inside `with e.reset_expected():`, the call
raises `ChipReset`, in every suite and at every point of a boot. After a reset the same `Emu` runs
nothing more: the next boot needs a new one. Only the boot (a guard rollback), the reset timer after
`REBOOT`/`ROLLBACK`, the 60 s deadline of the guard and `test_bootloader.py` expect one.

### ROM mode in detail

What the dump is: a read by our MINIMAL image (at that time an SDK 6.0.12 build) over BLE while
it ran, so the ROM is seen through the hardware **patch unit**. Ten function entries show the unit's
substitution `push {r0,r1}; movs r0,#0xC0; ldr r0,[r0,#4i]; str r0,[sp,#4]; pop {r0,pc}`
instead of ROM bytes (entries 0–9: `atts_mtu_exc_req`, `smpc_dhkey_calc_start`,
`smpc_is_sec_mode_reached`, `smpc_check_key_distrib`, `smpc_construct_id_addr_info_pdu`,
`gapm_get_ad_type_flag`, `llc_util_gen_skdx`, `lld_evt_move_to_master`,
`llm_adv_report_set`, `gapm_adv_sanity`), and the word at `0x07F1BF8C`, the ROM kernel's pointer
to the application's own message handlers, is that build's data patch. Its real value
(`0x07FC2758`) is known, and the bench puts it back.

An SDK 6.0.24 build patches 18 functions: the same ten, in the same slots, and eight more in
entries 10–17 (`llc_ch_map_req_ind`, `llm_con_req_ind`, `smpc_recv_pair_rand_pdu`,
`smpc_recv_public_key_exchange_pdu`, `hci_le_ltk_request_evt_handler`, `smpc_pdu_send`,
`smpc_recv_pair_req_pdu`, `smpc_recv_pair_fail_pdu`). The dump shows the real ROM code of those
eight. Data patch 20 leads the kernel to `my_custom_msg_handlers`, seven message handlers that the
image has instead of the ROM's.

The real words there were read over SWD with `PATCH_VALID = 0` (`atom_swd.py patchread`,
`dumps/rom_patch_windows.txt`). When that
file exists, the bench overlays them on the dump (`tools/emu/overlay_windows.py`);
`LYWSD02_ROM_WINDOWS=<path>|off` overrides the default. The mode line then ends with
"real window bytes from rom_patch_windows.txt" and the number of words replaced. With the real bytes:
- the windows are plain ROM code until the firmware enables an entry;
- `PATCH_VALID` writes add hooks for valid entries and undo the previous set (hooks and
  data words), so a patch set that differs from ours (the stock image's) also runs.

Without the file the ten windows are hooks from the start, and a window whose entry the
firmware did not enable fails with "unknown ROM bytes". That is fine for our ELFs, which patch all
ten. The other eight entries work as with the file: plain ROM code until the firmware enables them.

ROM writes after code has run (hooks, data patches, their undo) drop Unicorn's translated
blocks for the changed range (`ctl_remove_cache`); otherwise a cached block would keep
running the old bytes.

| Part | ROM mode |
|---|---|
| Init | `fwboard.new_emu()` calls the app's own `arch_rom_init()` right after the load (as `system_init` does before `periph_init`): it zeroes the BLE EM + ROM variables up to `0x07FD8000` and sets `rom_func_addr_table`, `rom_cfg_table`, `gap_cfg_user`, the HCI root table, `_ble_base` |
| Patch unit `0x40080000` | register model. `patch_func()` is no longer stubbed: it runs natively inside `periph_init`, copies `patch_orig_table` into the entries, fills the table at `0x07FC00C0` (address `0xC0` through the remap of 0 to SysRAM) and writes `PATCH_VALID`. On that write the bench applies the data entries to the in-emulator ROM copy and turns code entries into hooks |
| Patch hooks | `BKPT #0x5A` at each enabled window. The handler branches to the word at `0x07FC00C0 + 4i` (our `PATCHED_*` function) only if the patch unit has entry *i* valid for that address. Otherwise the hook removes itself and the ROM code runs; if its bytes are unknown the run fails with "unknown ROM bytes" |
| Trampolines | the 81 jump-table trampolines (`0x07F026B0–0x07F029F0`, slot decoded from the code) get `BKPT #0x5A`; the handler branches to `rom_func_addr_table[slot]` with registers and stack untouched. A NULL slot (`SetSystemVars`, `llc_data_notif`) or an unset table returns 0 and is logged in `rom_calls` |
| Stubs | `rommodel.ROM_STUBS` (ROM functions) and `TRAMP_STUBS` (slots), each with its reason; `BKPT #0x5A` at the entry, handled in `UC_HOOK_INTR`: r0 (r1) set, `PC = LR`. No per-stub code hook (in Unicorn 2.1.4 a code hook per stub with `emu_start(count=…)` costs more than 4× runtime). The stubs: **sleep** `platform_sleep` (WFI), `BLE_WAKEUP_LP_Handler`, `lld_sleep_enter`, `lld_sleep_wakeup`, slot `lld_sleep_compensate`; **reset** `platform_reset_func`, slot `platform_reset` (end the run as a reset); **RF** the three radio calibrations (ROM and slots), slot `rf_reinit`; **UART** the ROM UART driver, GTL and H4TL transports (ROM and slots); **PRNG** `xorshift64star` (writes the fixed SysRAM address `0x07FC2768`; Python xorshift with a private state) |
| Native | everything else: the kernel (`ke_msg`, `ke_timer`, `ke_task`, `ke_event`, `ke_mem`), `co_*`, the Keil helpers, `rand`/`srand` (seed at `0x07FD7760`), AES/uECC software, NVDS (the app's `nvds_*_func` through the table), `rf_init` (the app's `rf_init_func`; its pollers are stubbed by `system_init_native`), and the BLE host and controller (`rwip_init`, GAPM, GATTM, LLM, LLD, EA) as far as the register model carries them |
| BLE core model | register file; `RWBLECNTL` soft-reset / `SWINT_REQ` / abort bits clear themselves; `INTCNTL`, `INTRAWSTAT`, `INTSTAT` = raw & mask, `INTACK` clears; `SAMPLECLK` latches `BASETIMECNT` (625 µs slots of the fake clock) and `FINETIMECNT`; `GROSSTIMTGT` (10 ms units, the kernel timer) and `FINETIMTGT` (slots) raise their interrupts when reached; `AESCNTL.AES_START` clears itself and raises CRYPT; `DEEPSLCNTL` never reports deep sleep. **Not modelled**: AES results (no cipher), the event scheduler/radio (advertising events are programmed but never run: no RX/TX/event-end interrupts), deep sleep |
| Scratch heap | `Emu.alloc()` grows down from `0x07FD7600` (below the ROM variables) instead of `0x07FD7F00` |

`fwboard.system_init_native(e)` runs the SDK's own `system_init()` (stubs, each with its
reason in `SYSINIT_STUBS`: XTAL16M trim, OTP controller, TRNG, RC16M counter, radio
calibration). `fwboard.MainLoop` is the BLE part of the main loop: ROM `rwip_schedule()`,
then the fake clock jumps to the next armed BLE timer target (at most 10 ms, at least one
slot), and the app's `rwble_isr()` is called while `INTSTAT` is set. The app's sleep path
is not run.

## test_rom.py

In off mode only the first part runs.

- Link (both modes): the image's own `patch_func()` runs without the ROM and must program exactly
  the 18 entries and data patch 20 (`PATCH_VALID 0x13FFFF`). Every entry must be the address of the
  ROM function in the SDK's symbol table, its slot in `0xC0–0x104` the library's `PATCHED_*`
  function of the same name, and the data patch must point to `my_custom_msg_handlers`. That table
  must hold the seven replaced handlers and its end mark. The fix for a data packet during the start
  of an encryption is one of these handlers (`LLC_DATA_IND`), not a patch entry.
- Load: a dump with one flipped bit is refused; a missing `LYWSD02_ROM` path falls back
  to off with a message; 81 trampolines; the ten patch windows of the dump;
  odd-address data symbols are not code, all patched functions are; `arch_rom_init` set both
  tables; `periph_init` runs the native `patch_func`; a call of each of the 18 ROM functions arrives
  at its `PATCHED_*` function; data patch 20 applied; `PATCH_VALID = 0` restores the ROM word and
  the code of every entry whose bytes are known, and enabling the set again hooks all of them. With
  the real window bytes also:
  - no stub is left;
  - ROM `gapm_get_ad_type_flag`, a window, runs natively before `patch_func`, then through
    the hook to `PATCHED_gapm_get_ad_type_flag` after it, and natively again with `PATCH_VALID = 0`.

  Then native `memcmp`/`memcpy`/`uidivmod`/`idiv` against
  Python; `srand`/`rand` seed in ROM RAM.
- Message handlers: one message for each of the seven is sent with the ROM's `ke_msg_send`; the
  ROM's scheduler must give it to the image's handler (which does not run: there is no connection).
- Guard: a SysRAM loop polling a register; a ROM loop polling a stuck `SAMPLECLK`
  (reported as `ROM ea_time_get_slot_rounded+0x6`); the instruction budget; `AESCNTL`
  self-clear; a chip reset with and without `reset_expected()`; `LYWSD02_ROM_TRACE`.
- Kernel timer on the real path (no `app_easy_timer` stub): the kernel's heaps are filled with
  noise, because the start-up code does not clear them; all four must be set up before the first
  allocation. `system_init()` runs natively
  (`ble_init` → `rwip_init`, `app_init`, `user_app_init` → real `app_easy_timer` →
  `ke_timer_set`), then `MainLoop`. The SDK answers `GAPM_DEVICE_READY_IND` with
  `GAPM_RESET_CMD`; the ROM HCI reset calls `rwip_reset` → `ke_flush`, which drops the
  timers armed in `user_app_init` (probed: pending at `ke_flush`, gone at
  `user_app_on_set_dev_config_complete`). The app re-arms them there; `guard_timer_cb`
  fires at 1.0 s (attempt bit, DIAG `0x20|0x40`), the boot survives at 15 s (MINIMAL) or
  25 s (FULL, after the peripherals start at 10 s). An early build without the re-arm
  failed here the way the device did: the guard timer never fired and DIAG progress stayed
  `0x07`.

## test_sdk_fixes.py

`test_rom.py` shows that the fixes are installed; this suite shows what they do. It needs the mask
ROM and prints `SKIP` with 0 checks without it. The same suite runs on every build (about 3 s).

The firmware boots natively up to advertising. A PDU is put into a receive buffer of the exchange
memory, and the ROM function that the receive interrupt calls gets that buffer (`llm_con_req_ind`,
`llc_cntl_rcv`, `llc_data_rcv`). From there the link layer, HCI, L2CAP, the ATT server and the
application run. Each input runs twice: with the image's fixes, and with that one entry of the
patch unit switched off, so that the ROM's own code handles it. RAM, the BLE registers and the clock
go back to a saved state before every input.

| Input | With the fix | The ROM's own code |
|---|---|---|
| connection request with a field outside the specification that the ROM accepts | ignored, still advertising | connects, advertising ends, the application is told |
| the same with a field that the ROM checks too | ignored | ignored |
| channel map update that comes too late | new map in use at once, the next request is answered | disconnects |
| channel map update in time | waits for its instant | the same |
| data packet while an encryption starts | closed at once, nothing sent | answers in the clear, reports an encryption change to the host, still connected until the peer acknowledges |
| request in fragments, one of which ends inside the headers | put together first: one whole request, wherever it is cut | not served, or memory behind the message would be overwritten |
| request in fragments, the first holds the headers | served | served |

The bench reports a write behind the message and does not carry it out. "The ROM's own code" for the
last three rows means without data patch 20, so all seven message handlers are the ROM's; the
function that unpacks the L2CAP header is the SDK library's in both cases (jump table), as it was
with SDK 6.0.12. The fix for fragments is in SDK 6.0.12 too, and so in v0.1.0.

Not covered: what the radio does (no event ends, so an instant never arrives and a closing
connection stays in its last state), and packets of an encrypted link (no AES engine).

The last part is about our own application on the same native stack: advertising always comes
back. The controller refuses every start for a while (the command gets an interval of 0), and a
connection request arrives while the stack cancels advertising for a new interval, before each
message that the kernel takes from its queue (`Stack.schedule_until()`). No advertising event ends
here, so the suite does not show whether the chip can still receive a connection request that late.

### SDK init (how a function is called without running `main`)

This holds for every suite but `test_bootloader.py`, which starts at the reset vector.
Each emulated boot of our firmware uses a fresh Unicorn instance, so all RAM is zero,
which is what the C startup leaves in `.bss` and the zero-initialised retained sections.
The harness copies the payload of the bank that `bootloader_model` selects to
`0x07FC0000` and calls the firmware's own `periph_init()`. That function runs
`spi_flash_configure_env(512 KB)`, `spi_initialize()` and the pad setup exactly as on
every wake-up, and on its first call of a boot `app_boot_early()`: `app_diag_early()`
(reset cause, JEDEC) and `boot_guard_boot()` (layout, counters, rollback, immediate arm
after a non-power-on reset). No driver global is set by hand.
After that the tests call the 1 s `boot_guard_arm()` and the 15 s
`boot_guard_survived()` directly; the survived-gating scenario instead drives
`user_app.c`'s own `guard_timer_cb()` with a recording `app_easy_timer` stub. The GATT path calls
`app_gatt_validate_write(CTRL_IDX_CMD_VAL, …)` with `ROLLBACK`/`REBOOT`; the index comes
from DWARF. It then calls `reset_timer_cb()`.
Every function and variable is looked up by name in the ELF symbol table, and struct
layouts and enum values come from DWARF, so the bench keeps working when the firmware is
rebuilt.

For stock, Keil `__scatterload` runs until `main`. That initialises RW/ZI the same way
the real startup does. The few function addresses it needs are in `stock_symbols.tsv`.

## Flash reads

The guard checks the CRC of both banks at every boot. Of a sequence of flash reads, each going on
where the last one ended, only the first runs in the SDK's SPI driver; the next ones copy the bytes
(`fwboard.fast_reads()`). The driver runs again when the chip sleeps or is busy, after any other
command, and after a change of the pins or the SPI set-up. `test_boot_guard.py` checks that a boot
ends in the same state either way. `LYWSD02_EMU_FAST_READS=off` runs every read in the driver.

## test_boot_guard.py

Flash layout: bootloader placeholder at 0, **bank A = stock** (the real
`chameleon_plus_wf.img`, imageid `0xFF`) at `0x08000`, **bank B = ours**
(`lywsd02-open.img`, imageid `0x00` as SUOTA gives it) at `0x20000`, product header at
`0x38000`, hw-config at `0x38400`. The Xiaomi regions `0x36000–0x38FFF`,
`0x49000–0x4AFFF` and `0x4C000–0x5EFFF` are filled with a pseudo-random pattern. The real
bank offsets are unknown, but the guard reads them from the product header, so any
accepted layout behaves the same. The flash persists across boots. A power-on boot
power-cycles the flash model, which clears deep power-down. A software reset keeps it.

Scenarios: arm/survive bits; 3 unconfirmed boots → rollback → `bootloader_model` picks
stock; bounces (< 1 s) neither count nor break the streak; a survived boot resets the
streak; GATT `ROLLBACK` (valid, invalid, CRC-broken other bank); invalid other bank →
guard disarmed; CRC-broken other bank + gesture; exhausted arrays (all used, last 3
failed, 118 used + 4 cycles, non-prefix garbage); DIAG format 4 with both JEDEC IDs
(firewall counters, build flags, early-guard progress bit, driver `chip_size` stays
0x80000 even on the 256 KB `EF3012` part); hardware record 0x38400 → display decision
(types 0, 1, 6 → driven, type 4 → skipped, blank FF/00 → skipped, never a write); deep
power-down vs the next boot after `REBOOT`. BOOT_STATUS assertions decode format 2
(bank offsets, reason, flags).

Fault injection (`Device.boot(hang=...)`, next boot `reset_kind="wdog"`: not a POR, the
flash keeps its state):

| Scenario | Result |
|---|---|
| (a) hang inside `periph_init` **before** the guard (`set_pad_functions` never returns), 1 POR + 5 watchdog boots | nothing recorded, no rollback: **not counted** (residual risk: the startup code, `system_init` up to `periph_init` and `periph_init` itself before `app_boot_early()` are SDK/ROM code plus our pad setup) |
| (b) hang right **after** `boot_guard_boot`, non-POR boots | attempt already armed inside `periph_init`: each hang counts; after 3 the next boot rolls back inside `periph_init` and `bootloader_model` picks stock |
| (b) same on a **POR** boot | the POR boot itself is not armed (1 s debounce); its watchdog reset is not a POR, so every following hang counts: `S → Sx → Sxx → Sxxx` → rollback → stock |
| (c) power loss mid header program | validflag `AA` partly programmed (`A8`, `2A`, `88`, `0A`, `00`) → bootloader picks stock; still `AA` → our image boots and rolls back again; attempt/survived bit lost → under-count / one failed boot only; non-prefix (weak bit) → state BAD: no writes, no rollback, GATT `ROLLBACK` still available |
| (d) reset right after survived | the survived boot stays confirmed; the reset's boot (non-POR) counts as an attempt until it survives |
| (e) watchdog hangs ×3 | rollback → stock (see (b)) |
| survived gating | `guard_timer_cb`: no survived bit while `db_ok`/`adv_started` are 0; reset at the 60 s deadline, that boot counts as failed; with BLE up: survived at the 15 s callback; the background CRC check the 1 s callback started (its 10 ms timer callbacks run by the test) sets BOOT_STATUS flag bit 6 |

The hang scenarios record whether the flash is in deep power-down at the watchdog reset
(it is, after `boot_guard_boot`); the boot ROM wakes it (hardware-verified, see
`docs/install.md`).

## test_bootloader.py

The other suites pick the bank with `bootloader_model.py` and enter the firmware at
`periph_init()`. This one runs the real code before that point (the `.img` must hold the code
of the ELF):

- **Bank selection.** The clock's own bootloader runs from its reset vector, with noise in
  SysRAM, and reads the flash through the SPI controller. For every flash state the outcome
  must be the expected one and the one the model names: a bank, or the way it fails
  (restarts itself, goes back to the boot ROM, retries for ever, crashes in a read that
  overwrites it). When a bank starts, SysRAM must hold the code the model names. The states:
  valid flag, signature, blank and half-written banks; CRC errors in one bank or both; image
  ids, including all pairs of seven values around the wrap and the sign bit; code sizes 0, 1,
  the largest and larger; the read limit; the flash id; no product header; flash left in
  deep power-down. In all of them, the pairs of image ids included, it must send only read
  commands to the flash, call no ROM function and keep the value of `POR_TIMER_REG`; when it
  starts our image, the reset mark and the crash record must be as they were. The mask ROM is
  trapped in this part, in ROM mode too.
- **Reset loop.** One flash, one SysRAM and one `POR_TIMER_REG` through a power-on and watchdog
  resets: the bootloader, then our image from its vector table, in the RAM the bootloader left
  behind. Checked: cleared areas (right after the start-up code's tables, when the C library takes
  over), the order `SystemInit`, `_mainCRTStartup`, `main`, `system_init`, `periph_init`,
  `boot_guard_boot`, no write through a NULL pointer, the reset cause, the crash counter, and
  what the boot guard writes (nothing after a power-on, one attempt bit after a watchdog
  reset). After three failed attempts the guard rolls back with a reset into the boot ROM (not
  into SysRAM, which would start the same image again), and the bootloader must start the other
  bank and write nothing. In ROM mode a start-up goes on through the BLE start-up and
  `user_app_init` to the first `rwip_schedule` call of the main loop; in off mode it stops at
  the end of `periph_init`.

Its checks print addresses, lengths and symbols, never the content of the flash or the RAM: a
failure in the public CI must not show bytes of a private input.

Run it with `LYWSD02_EMU_LAYOUT=xiaomi` too: our image is then bank 1 (`0x4000`) instead of
bank 2, which matters for equal image ids.

Known difference: the model calls any code above `0x16000` bytes a crash. The real bootloader
still starts an image a few bytes larger; 4 KB more crash it. The model keeps the limit that
the build and the firmware enforce.

Code cut off at the read limit has a CRC that also counts the SysRAM behind it. If no bank was
loaded there before, the model does not know that RAM and counts the CRC as failed.

Not covered: the boot ROM that loads the bootloader itself and its own use of SysRAM; clocks
(the crystal is always ready); peripheral registers handed over from the bootloader (but for
`POR_TIMER_REG` and `REMAP_ADR0`, our image starts with the bench's defaults); images that are
really encrypted; and the hardware that `SYSINIT_STUBS` in `fwboard.py` stand for.

## test_suota_fw.py

The real SDK receiver (`app_suotar.c` compiled into our ELF) runs against the flash model.
Each call goes either through the wrapper the SUOTAR task reaches (`__wrap_app_suotar_*`:
SUOTA layer + firewall) or through the plain SDK name (only the firewall). The status
hook in `user_app.c` (guard stop, bank forcing, firewall window), `app_read_image_headers`,
`app_flash_write_data`, `app_set_image_valid_flag` and the flash driver all run for real.
The lock and the write lengths are checked in front of that. Those scenarios send messages: to
the application's SUOTAR handlers (`TaskRx`), to the SUOTAR profile task and to the GAPC
handlers (`Gatt`), with the kernel's message functions stubbed.

| Scenario | Real receiver (firewall only) | Wrapped (SUOTA layer) |
|---|---|---|
| valid 5 KB upload | — | completes, erases/programs only in `[0x20000, 0x36000)`, boots from bank 2 |
| a valid image in the other bank, the peer asks for bank 0, 1 or 2 | — | the image lands in our own bank and boots; no status register write, nothing refused |
| header with byte 33 = `0x00` / with all attempts used | — | the reserved bytes are stored as `0xFF`; the next boot runs the image, no rollback |
| an image that is in the target bank already | — | refused at the header block (`0x15`), no erase, no program; accepted with another time stamp |
| the exact copy of an image whose body is damaged in the other bank | — | the same, although the bank failed its CRC: the receiver compares the headers only. The copy that the uploader sends then (`with_other_timestamp()`) is accepted in the same connection, after a new background check, and boots |
| header with the encryption flag set (`0x01`, `0xFF`) | — | refused at the header block (`0x12`), no erase, no program |
| versions `0.0.0.1`, `0097`, 16 characters without an end | — | accepted, boot |
| flash busy for 500 status reads after an erase | — | every erase is waited for, the kernel's scheduler never runs; after a disconnect the flash is in deep power-down |
| a bank number that does not exist, then `IMG_END` | refused, nothing reaches the flash | `MEM_DEV` refused (`0x11`), state reset; `IMG_END` refused (`0x09`), no flash op |
| `IMG_END` without any image data | nothing reaches the flash | `IMG_END` refused (`0x09`), no flash op |
| `IMG_END` base check: complete transfer, wrong base address | — | `IMG_END` refused (`0x09`), no program |
| secure lock after a completed image (messages) | — | `0x13…`, `IMG_END`, `SERVICE_EXIT`, `GPIO_MAP`, `PATCH_LEN`, `PATCH_DATA` all get `0x19` LOCKED and change nothing, `REBOOT` passes; an `IMG_END` with a CRC error or with a valid flag that cannot be written does not lock |
| writes of every wrong length (messages) | — | `0x0D` for `MEM_DEV`, `GPIO_MAP`, `PATCH_LEN` and the status configuration; the application hears nothing |
| GAPC commands that end with an error (messages) | — | `DISCONNECT` with `0x43` and `0x9C` and two others: no reset; the planned reboot follows the disconnect indication |
| attribute info requests | — | an error for each of the 256 indexes |
| ATT filter called directly, the ROM's functions stubbed | — | a Prepare Write is answered once with `0x06` and goes no further; a shorter one and every other opcode go on to the ROM's handler unchanged |
| image ending exactly at the end of our window | nothing from that address on changes | the upload completes and boots |
| image ending on a sector boundary inside our bank | an erase inside our bank is allowed | — |
| link lost mid-upload | stale SDK state + real handler: firewall refuses | `user_app_disconnect`: receiver reset, window closed, flash in deep power-down; later block/`IMG_END` refused |
| flash power around a session, background check steps and a `DUMP` in between | — | awake from the start of the session until the disconnect, in deep power-down after it: after an aborted upload also when the background check runs later, and when a later `MEM_DEV` gets NOT_READY |
| premature `IMG_END` | CRC error (or a partial image marked valid inside our window: the bootloader's CRC check rejects it) | refused (`0x09`) |
| foreign GPIO map (P2_x) | the SDK reconfigures P2_0..P2_3 as SPI | refused (`0x08`) before any pin change, at a block and at `IMG_END` |
| background CRC check, instruction budgets | — | `MEM_DEV` before the check finished → `0x20` NOT_READY, receiver reset, no flash op, the check (re)started; each check step < 400 000 instructions (≈ 110 000 for 2 KB); the whole `MEM_DEV` wrapper call < 50 000 instructions (≈ 9 600; the synchronous CRC took 8.4 M, ≈ 0.9 s, and dropped the link); a changed other-bank header voids the cached result (NOT_READY, re-check); same budgets on the real dump layout |
| preconditions | — | other bank CRC broken / not bootable → session forced into that free bank (after such a session the free bank's CRC result is gone: NOT_READY until re-checked); our own CRC broken with a free other bank / own bank unknown → `MEM_DEV` refused (`0x09`), no session; bank 1 requested → forced to bank 2 |

In ROM mode the whole firmware also runs with a connected client (`fwboard.Client`): short
writes, prepared writes to every attribute (refused with `0x06`, no memory kept, the next request
is served), a disconnect that arrives in the middle of an erase, an upload aborted before the
guard timer runs out, an upload up to the reboot. Prepared writes of every length also go in as
packets of the link layer (`fwboard.Stack`).

Plus the firewall wrappers called directly (writes outside a session, stock validflag, memory
protection: "none" is OK, anything else refused and counted,
zero-length write = no-op, reads past `0x80000` refused as op 6, sizes above 16 bits judged and
reported whole, `configure_env` /
`auto_detect` keep `chip_size` 0x80000 on a W25X20CL), and the DUMP handlers (MINIMAL, or
a build with DUMP): flash/ROM/OTP/register regions, bounds statuses 1/2/3, status 4 while
a SUOTA session is open, and only `03`/`05`/`9F`/`AB`/`B9` flash commands.

After every scenario: stock bank, bootloader area, product header, hw record and the
protected regions are byte-identical, and no erase/program left `[0x20000, 0x36000)`.

Invariants after every scenario:

- (a) programs only clear bits of our own header's validflag or bytes 33..62, and
  there are no erases or status-register writes;
- (d) the stock bank, the bootloader, the product header and the protected regions are
  byte-identical to the start;
- no command reaches the flash while it is in deep power-down. A status read in DPD is
  reported as a warning, any other command is a failure;
- at every reset (`SW_RESET` write, `platform_reset`) the flash must not be in deep
  power-down. A failure here is reported as a FINDING.

## test_recovery.py

Each boot runs `periph_init()` and then `user_app_init()` itself. Kernel timers
(`app_easy_timer` / `app_easy_timer_cancel`) are a Python scheduler on a fake ms clock
(10 ms ticks); the SDK advertising calls are stubbed (`get_active` returns a scratch
`gapm_start_advertise_cmd`, layout from DWARF; `start` records interval and data; `stop`
is completed with `user_app_adv_undirect_complete(GAP_ERR_CANCELED)` like the SDK does).
BLE is "up" after `user_app_adv_start()` with `db_ok` set. Connections call
`recovery_on_connect/disconnect()`, commands go through `app_gatt_validate_write()`. The
peripheral start is the real `app_main_periph_init()`. Peripheral access = any I2C
(`0x500013xx`) or GPADC (`0x500015xx`) register access, or a level/mode change on an
e-ink, I2C or sensor-power pin, after `periph_init()` returned (`Run.early_access` has the ones
before that: the I2C pins in FULL, none in MINIMAL). Between boots only the
uninit retained section is carried over (non-power-on resets), after checking it lies
outside the bootloader's RAM (0x07FD4000–0x07FD7FFF) and the image, and above the stack.
A crash = the run stops; the next boot is a watchdog reset with the RAM mark "running".

The start-up code runs once as well, from `Reset_Handler` to `main()`, with noise in all SysRAM
that the image does not fill: `.bss` and `RET_DATA` must be zero to the last byte, and everything
else but the stack must be as it was, the reset mark and the crash record included.

Scenarios (both images): advertising that ends without a connection starts again for each of the
256 statuses, the interval of the tries when all of them fail, one timer at most, a connection
before and after the end, the stack reset during the wait; FULL also in the recovery window and
after a HOLD session. Every start refused, from the boot on, just after a check, or later in held
and safe mode: a reset after 60 s without BLE and no survived mark; no reset if it comes back in
time, or without another firmware. An upload whose link is lost before the survived mark: the
flash is in deep power-down, also after the bank check that the guard timer starts later.

Scenarios (FULL): layout; no peripheral access in the first 10 s, fast advert with the
recovery AD, peripherals at 10.01 s, normal advert, survived at 25.01 s and not before;
a plain connection does not delay; HOLD keeps the peripherals off for 2 min, debounce,
reconnect + HOLD extends, start at disconnect + 10 s, survived 16 s later; ROLLBACK and
REBOOT from held mode; crash at minute 5 three times → safe mode (no peripheral access,
mode-4 advert, no rollback, HOLD works, REBOOT keeps it, RESUME leaves it); POR clears
the counter; the 35 min clean run clears it, also when the BLE stack is reset during one of its
7 min steps (that step starts again); no timer is longer than 7 min; random RAM is no valid record; `FAULT`
refused by production images (accepted by `RECOVERY_TEST=1`). MINIMAL: no recovery AD,
HOLD refused, survived at 15 s, counter counts but no safe mode, RESUME clears, and so does the
clean run, 35 min after the reset.

## test_eink_diff.py

Runs stock and our driver on the same GPIO model, once per panel type that stock drives: 0 WF,
1 LN, 2 W2, 3 W3, 6 A1. `--types 1,6` picks some of them (default: all). The `result:` line
at the end gives the result per type.

The capture is the level changes of the panel pins (P1_0 CS, P2_3 SDA, P2_4 SCL, P2_2 RST and
P1_1; A1 has other roles for them: P2_2 CS, P1_0 SDA, P1_1 SCL, P2_4 RST), plus pin-mode
changes, busy-waits and timer waits. BUSY (P0_7) reads high. The decoder turns it into 9-bit
words (D/C + 8 bits, sampled on SCL rising edges, one word per CS frame), reset pulses and wait
markers. The script compares, per type:

1. the rendered 30-byte state and 17-byte frame (12:34, 20.1 °C, 58 %);
2. LN and A1 only: the first job after `eink_init(&cfg)`. A partial is asked for, and the driver
   must send stock's full refresh (LN: its first pass only, see below);
3. the partial update: stock wake (`disp_panel_reset`, as its `set_pad_functions` does) +
   `disp_refresh_dispatch()` + timer chain, against ours: `eink_job_start/step`, the same flow
   as `app_main.c` `display_start()`, on one zeroed job as the app's retained one;
4. the full refresh: stock with the full flag `ctx+0x12` forced; it refreshes its shadow
   frame, which is the same content here;
5. a second partial (12:35);
6. WF, W2 and W3, for information only: the stock boot clear against our full refresh of an
   all-off frame;
7. the render sweep: every state byte over its values (glyphs 0..19, flags 0..11 and 255), on
   an empty and on a full face, through stock's renderer and `eink_raw_render()`. The frames
   must be equal. One known difference is counted apart: A1 draws glyph 17 as `H`, we as `t`; the
   clock face never shows it.

What "equal" means depends on the type:

| | WF, W2, W3 | A1; LN after the changes below |
|---|---|---|
| full refresh | same words | same words |
| partial | stock's words with exactly one plane inserted, `1C[prev, FF]` right before `18` | same words, nothing inserted |
| timer waits | same | same |
| reset pulses | one before every power-on (`04`), as long as stock's | same number, as long as stock's |
| busy-waits, words, SCL phases | about as long as stock's | about as long as stock's |
| SCL when CS falls and rises | same level | same level |
| pins driven in words, resets and timer waits | same, with the same idle levels | same, with the same idle levels |
| pins after every update | same pins driven, same levels | same pins driven, same levels |

- **LN** is compared with stock's trace after the three changes that the driver makes on purpose: a
  reset before the power-on of a partial and `1C[~prev, 80]` before its `18` (`ln_partial()`), and no
  second pass in a full refresh (`ln_full()`). They are made of stock's own words, so their times are
  compared too.
- **`1C[prev, FF]`** on WF, W2 and W3: our reset before every update wipes the controller's old
  plane, so the driver rewrites it (`docs/eink-controller.md` §6). In the first partial `prev` is
  all off (the panel after stock's boot clear), in the second it is the 12:34 frame that the full
  left on the panel. The busy-waits in this plane must be those of the `18` plane after it.
- **Pins driven:** a level written to a pin that is an input does not reach the panel. So the decoder
  names, for every word, reset and timer wait, the pins that were outputs all the time, and the level
  of those that should not move (RST, P1_1, A1's unused P2_3, CS and SCL during a wait). A change of
  that level on the way counts, also if it is back at the end. Only stock's wake-up pulse has one: there
  stock raises CS and P1_1 while RST is low. Ours are high all the time.
- **The wake-up pulse** of stock is hidden from the panel by the pad latch on a clock
  (`docs/eink-controller.md` §2). For LN and A1 it is left out of the capture; for WF, W2 and
  W3 it is shown: stock has no other reset to compare the one of our partial with.
- **The end of A1's full refresh:** stock sends the last power-down from a separate timer, so the
  wait after the last word is not compared there. The host test (`make -C fw eink-test`) checks it.

Apart from the changes named above, both firmwares put the same words on the panel pins. The suite
says nothing about the picture on a real LN, W2, W3 or A1 panel: nobody has tried our driver on one.

Stock busy-waits are converted with the cycle counts of the loops at 16 MHz: `disp_t0_delay(N)`
and LN's `disp1_delay(N)` = (N+1)·14 cycles, `disp_t0_long_delay(N)` = (N+1)·`0x898`·5 cycles,
A1's `disp_t6_delay(N)` = N·16091 cycles. The test takes the `0x898` constant from the image at run
time. Our delays are the requested `hal_delay_us` values. "About as long" means within 2 % from 1 ms
on, and at most 20 % shorter and 30 % longer below that; it covers the pause before every word, reset
and timer wait, and the shortest and the longest of the words (CS low) and of the SCL phases in them.
Instruction time between delays is not counted.

## test_eink_panels.py

`test_eink_diff.py` compares the driver with stock; this suite checks what the application
does with the driver on each panel type (0 WF, 1 LN, 2 W2, 3 W3, 6 A1). It uses
`test_meas.py`'s boot harness (kernel-timer model, real `app_main_periph_init`, SHTC3 with
new values every minute), an RTC without a valid time, a hardware record that names the type,
and P0_7 (BUSY) stuck high unless a scenario pulls it low. Before every timer callback the chip "wakes
up": the GPIO model goes back to its reset state and the real `periph_init()` runs, every other time
from the BUSY interrupt's `wake_isr()`. Until that opens the pad latch the panel sees nothing of it,
so it is not in the trace. At that moment every panel pin must have the mode and level it had, and
nothing may touch the pins after it.

Each update is compared (words, resets, timer waits) with the driver alone in a second emulator,
for the same frame and kind of refresh, and the panel's pins must be outputs in every word and
reset. Between updates, also after a dropped job, all of them but BUSY stay driven at stock's
levels, and none changes its mode. A chip reset at any time, start-up included, ends the scenario as
failed. The frames themselves must show `--:--` and the values just measured, drawn with the panel
type's segment map.
Expected per type:

| | WF, W2, W3 | LN, A1 |
|---|---|---|
| first update, boot-guard hint on | partial | full |
| end of the guard window | full | full |
| minute updates | partial, one reset first | partial; LN: one reset first, A1: RST never moves |
| update after a dropped partial (no free timer) | partial | full with a reset |
| update after a dropped full | full | full with a reset |

On all types but A1 every refresh must be complete on the wire: one reset, power-on, settings and
the new image, refresh, power-off, and nothing else (`panel.update_faults()`, also used by
`test_eink_busy.py`). The power-off must come when the panel is no longer busy: a busy panel
ignores it and stays powered. The suite also tests this check itself.

Further scenarios: a boot without the hint; BUSY low on W2 and W3 (no effect); requests during a
job (one update follows, a full one if the window ended meanwhile); a job dropped for lack of a
timer while a full refresh is requested, then the two updates after it as well (the full refresh
stays due, and one serves all as soon as there is a timer); A1 with BUSY late (same words) and stuck
low (the job ends after 60 retries of 50 ms, DIAG counts it, the measurement is published, no retry
loop, a full refresh once BUSY is back); types 4 and 15 and a blank record (no pin touched,
measurements go on). On a `make EINK_TEST=1` image: test jobs are refused with `0x83` on LN and A1
(`--einktest` runs only this part; `verify.sh` does so). A MINIMAL image passes with 0 checks. No
stock image is needed.

## test_faults.py

Six faults: RTC silent, sensor silent, both, a dead I2C bus, BUSY stuck low, BUSY stuck high. Each is
there from the boot on; a silent RTC and a silent sensor also come in the middle of a run. Every
scenario first proves that the broken part was in use.

| Scenario | Checked |
|---|---|
| life | the boot survives at the usual time; panel and advertisement show what is left (`--:--` without the RTC, no temperature, humidity and face without the sensor); a client connects, gets T/RH notifications if there is a measurement, reads and leaves; no timer stays behind; after the repair all is back with the next minute tick |
| upload | an SUOTA upload across a minute tick with its refresh: the image is valid and the bootloader takes it; the reset at the disconnect leaves the flash alone |
| rollback | `ROLLBACK` after the peripherals started brings the other firmware back |
| cycles | so do three power cycles, each cut in the 15 s after the peripherals started |

The harness has no watchdog. In its place the minute tick, each step of its display job and the
connection tick have a time budget (20, 70 and 10 ms), counted from the instructions and the busy waits.

Present behaviour, stated by a check: without the sensor a client reads 0.00 °C and 0 %.

## test_battery.py

The expected values are computed in the test from the voltage, by the rules in `docs/behaviour.md`.

- The voltage falls from 3.0 V to 2.0 V and rises again: DIAG, the advertisement and the GATT value
  follow at each measurement, the percentage follows its curve.
- The battery sign is on when the average of the last six samples is 2570 mV or less, and never before
  the sixth one.
- The percentage on the panel has a hysteresis of 2. This needs a `BATT_PCT=1` image; `verify.sh` runs
  it on its `log` variant, built with `UART_LOG=1 BATT_PCT=1`. In other images the field stays blank and
  this scenario is skipped, with a line that says so; `--batt-pct` makes that a failure.

Present behaviour, stated by checks: the sign has no hysteresis, so noise around the limit makes it
come and go; the 2.4 V limit of the boot guard does nothing in an ordinary boot, because the attempt is
written 1 s after a power-on, or at once after any other reset, and the first measurement comes after
10 s.

## test_day.py

Temperature, humidity and battery change after every measurement, so an old value shows. The RTC is
a little slower than the kernel timers, so the minute tick must be aligned to it again and again.

- **day**: 4 h 30 min over midnight without a client. Every minute has one update with the right time and
  values, full at :00 and :30, else partial; one more full comes when the boot guard's window ends. The
  advertisement has the same values and the next packet id, which wraps after 256. Nothing piles up:
  timers, messages, crashes.
- **client**: reads the values, sets time, time zone and unit, stays for some minutes and leaves. The
  panel follows at once; new values are advertised after the disconnect.
- **missed**: the sensor or the RTC misses a minute, and the next one is right again. Present
  behaviour, stated by a check: an RTC that misses the tick at :00 or :30 loses this full refresh.

It is meant for images without `BATT_PCT=1`.

## test_eink_job.py

Runs on the `make EINK_TEST=1` image with test_recovery.py's boot harness (real
`periph_init`, `user_app_init`, kernel-timer model, real `app_main_periph_init` at
10.01 s). EINK_TEST writes go through the real `app_gatt_validate_write()`; jobs run from
the real timer callbacks; the wire is decoded with `panel.decode()`. Checks: a
write in the window is refused with `0x83` and drives no pin; during the first clock-face
job `0x82`, after which the clock face stays suspended (no e-ink pin activity through the
survived-mark refresh and two minute ticks); full and clear give the word stream of the
production full (`eink_job_*` in the same emulator); the clock face's
job is the test job's base (no `eink_job` symbol, `base.prev` holds the face's frame); a
partial with `PLANE2` = prev the production partial word for word with its one reset
pulse (`1C[prev, FF]` before `18`); flags 0 the old production partial, the same words
without the `1C` plane; every job leaves `base.prev` = its frame; `NO_RESET` the old
words with RST never low and the pins left driven; `NO_PON`, `PLANE2` + pad `00`,
pad `00`; `RELEASE` leaves every e-ink output an input, and the next job drives them
again; a job aborted for lack of a timer leaves the pins as any other job; `DEEP_SLEEP`
ends with `07 A5` and blocks `NO_RESET` jobs and reads until a reset; READ (mode 4)
against an emulated controller (a listener that drives SDA while it is an input): refused
before a test job drove the pins, after `RELEASE`, in deep sleep and while busy; one CS
frame, SDA switched to input with pull-down after the 9 command clocks and before the
first read clock, never written while an input, the bytes in all three framings, `00` from
a silent controller; `SAMPLE` / `SAMPLE_FLG`: the job's words and duration unchanged,
sample count, P0_7 / FLG events (P0_7 toggled mid-refresh), both passes of a full, select
pages; a second write while a job runs is `0x82`; bad lengths `0x0D`, bad parameters
`0x80` (incl. reads of opcodes off the read list); status counters; DIAG bit6; flash
invariants. On a production FULL image it checks that no EINK_TEST code or flag is
present.

## Assumptions

- **The secondary bootloader is modelled in Python (`bootloader_model.py`)** in every suite
  but `test_bootloader.py`, which compares the model with the real one. The model reads the
  full `code_size`. Option `sdk_u16_read_len=True` reproduces the 6.0.12 `FlashRead()` →
  `spi_flash_read_data(uint16_t size)` truncation: with it, the stock image (70556 B) fails
  its CRC. Stock boots on real units, so the real bootloader does not truncate.
- **(e) ROM 0xAB.** `bootloader_model.select_boot_bank(rom_releases_dpd=True)` assumes that
  the boot ROM sends `0xAB` before it reads the flash; the SDK bootloader's
  `spi_flash_enable` does it too. This is flagged in the output. The test also reports
  the result without it. `test_bootloader.py` shows that the clock's own bootloader wakes the
  flash; that the boot ROM can read the bootloader itself from a sleeping flash stays an
  assumption here.
- MISO is read as `0xFF` when nothing drives it. On hardware a floating line may read
  differently.
- The bank offsets `0x08000`/`0x20000` are made up. Bank capacities fit both images.
- Stock e-ink: one wake-up reset per update is modelled. Stock's `periph_init` resets the
  panel on every wake from extended sleep; whether stock sleeps between refresh steps is
  not modelled.
- ROM mode: without `rom_patch_windows.txt` the dump is the ROM seen through our patch unit
  (see "ROM mode in detail").
  The BLE core model has no AES engine, no event scheduler and no radio, so anything
  that needs a cipher result, an advertising/connection event to complete or RX data is
  out of reach; `test_rom.py` stops at what the kernel timer path needs, and
  `test_sdk_fixes.py` puts received packets into the buffers itself.
