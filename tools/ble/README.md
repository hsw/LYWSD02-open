# BLE tools (LYWSD02, Dialog DA14585)

Our own helper scripts. Run with `uv` (auto-installs bleak), no venv needed:
```
uv run --with bleak python -I tools/ble/<script>.py [args]
```
`--address` is the MAC on Linux and Windows, and the CoreBluetooth UUID on macOS, which hides the MAC.
`stock_read.py` finds the clock by its advertised name, like the other scripts without `--address`, and
prints that address.

| script | what it does | safe? |
|---|---|---|
| `stock_read.py [--listen S]` | print the values of the stock firmware that need no login, then the live readings | yes — read-only |
| `stock_history.py --address X` | export the measurement history of the stock firmware to CSV and JSON in `dumps/` | yes — writes only the read cursor and the packet size, both in RAM |
| `stock_countdown.py` | show a countdown or stopwatch on the stock firmware while connected | yes |
| `adv_watch.py`, `power_watch.py --address X` | report when the clock's adverts stop and come back (`power_watch.py` says it aloud, macOS only) | yes — they never connect |
| `suota_dpd_reboot_test.py` | hardware test: does the clock boot after a reboot over SUOTA with its flash in deep power-down? | no image data, nothing erased; but it reboots the clock, which may then need its batteries pulled |
| `disp_test.py --address X HH MM` | set the clock over char `ebe0ccb7` to a known time (display test) | yes — writes time only |
| `restore_time.py --address X` | set the clock to the host's time and time zone, see below | yes |
| `suota_upload.py` | **writes firmware** over SUOTA (see below) | **no** — erases and rewrites a flash bank; `--dry-run` is safe |
| `recover.py` | catch the open firmware in its 10 s recovery window (or safe mode), send `HOLD`, then rollback / reboot / resume / DIAG, see below | yes for HOLD/DIAG/RESUME/REBOOT; `rollback` switches to the stock bank (verified) |
| `dump.py` | read-only memory dump (SPI flash, mask ROM, OTP, chip registers) from the recovery image, see below | yes — read-only; dumps are private |
| `suota_probe.py --address X` | SUOTA (`0xFEF5`) probe, two harmless control writes: dump chars, read VERSION/MTU/MEM_INFO, then **arm** `MEM_DEV=0x13` and **exit** `0xFF` | yes — **no** GPIO_MAP/PATCH_LEN/PATCH_DATA, so the flash is never erased or written |

`suota_probe.py` confirms whether the SUOTA write path is open without a Mi Home token. It stops
before any step that could modify flash (erase happens only on the first PATCH_DATA block —
as in `app_suotar.c` of SDK 6.0.12 and 6.0.24). See `docs/install.md`.

The time limits (`--connect-timeout`: to find the clock, and to connect, default 30; `--verify-timeout`;
`--timeout`) are finite numbers of seconds from 0 up; anything else ends with exit 2.

`test_scripts.py` tests what `stock_read.py`, `stock_history.py`, `disp_test.py` and `suota_probe.py` print
(no Bluetooth: a fake replaces bleak).


## `suota_upload.py` — SUOTA firmware uploader

```
uv run --with bleak python -I tools/ble/suota_upload.py \
    --address <MAC|CoreBluetooth-uuid> --image fw/out/lywsd02-open.img \
    [--bank safe|auto|1|2] [--allow-overwrite-other] [--block-size N] [--strict-block-size] [--no-reboot] [--yes] \
    [--connect-timeout S] [--dry-run [--dry-run-full] [--dry-run-boot-status HEX]]
uv run --with bleak python -I tools/ble/suota_upload.py status   --address X [--connect-timeout S]
uv run --with bleak python -I tools/ble/suota_upload.py rollback --address X [--yes] [--verify-timeout S] [--connect-timeout S]
```

Files: `suota_proto.py` (pure protocol logic: image parsing, chunking, state machine, write guard,
upload policy), `suota_upload.py` (CLI + bleak transport), `test_suota.py` (fake-receiver tests, no BLE).
All tests: `cd tools/ble && uv run --with bleak --with pytest python -I -m pytest -q` (`pytest.ini`
limits collection to `test_*.py`, so hardware scripts like `suota_dpd_reboot_test.py` are never imported).

Exit codes:

| command | 0 | 1 | 2 | 3 | 4 |
|---|---|---|---|---|---|
| upload | success | upload/transport failure (SERVICE_EXIT sent) | refused before any write (image, bank policy, size, plan guard, malformed BOOT_STATUS) | aborted by user | — |
| status | ok | error | malformed BOOT_STATUS | — | — |
| rollback | verified: device came back with the stock version that the other bank had | refused, firmware rejected it (ATT error), or device still runs the open firmware | malformed BOOT_STATUS before the rollback | aborted by user | uncertain: when the time was up, device not reached, or it showed neither that version nor a good BOOT_STATUS |

Always start with `--dry-run`: it validates the image and prints every write (with hex) the tool
would perform; it never scans or connects. A real run validates the image (signature `70 51`,
size = 64 + `code_size`, CRC32), connects, reads VERSION / PATCH_DATA size / MTU, prints the plan and
asks for confirmation (skip with `--yes`). Any error sends `SERVICE_EXIT` (`0xFF000000`) and disconnects.

Write sequence (from the Dialog Android reference app and `app_suotar.c`):
1. enable notifications on SERV_STATUS
2. `MEM_DEV = 0x13000000 | bank` → wait `IMG_STARTED (0x10)`
3. `GPIO_MAP = 0x05060300` (bytes `00 03 06 05`: CLK P0_0, CS P0_3, MOSI P0_6, MISO P0_5)
4. `PATCH_LEN = block size` (default 240, raised to the chunk size, so 244)
5. image **+ 1 trailing XOR checksum byte** as `PATCH_DATA` write-without-response chunks of
   `min(PD size, MTU-3)`; wait `CMP_OK (0x02)` after every block; before a shorter last block rewrite `PATCH_LEN`
6. `MEM_DEV = 0xFE000000` (end) → wait `CMP_OK` (receiver verified the XOR; it then sets the valid flag)
7. `MEM_DEV = 0xFD000000` (reboot; skipped with `--no-reboot`)

### Safety / bank semantics
- The device keeps two image banks. **`--bank auto` (MEM_DEV bank 0) writes into the older (or invalid)
  bank, erases it on the first block and makes it the active one** when the upload completes. The other
  bank is left untouched, so an interrupted or CRC-failed upload leaves the previous firmware bootable.
- `--bank 1|2` asks for a bank. Stock firmware and our firmware with BOOT_STATUS format 1 take it and erase
  it as soon as the first block is accepted — asking for the *only valid* bank and failing mid-way leaves no
  good image (wired recovery needed). With format 2 our firmware picks the bank itself, whatever is asked.
  Keep the default, `safe` (see "Bank policy" below), except to repair a damaged bank as in `docs/install.md`.
- The receiver refuses with `SAME_IMG_ERR (0x15)` if the target bank already holds the same version+timestamp.
  It compares only the headers, so it also refuses the image that would repair a bank with a damaged body.
  If BOOT_STATUS (format 2) says that the other bank has a good header with the version of the image but
  failed its CRC, `upload` answers the refusal with a second try: the same image with one bit of the build
  time (header byte 28) changed, in the same connection. If the clock did not confirm in time that the first
  try is over, there is no second one: run the same command again. The CRC does not cover that field, and
  neither the bootloader nor the boot guard uses it. An intact duplicate, stock firmware and an unknown CRC
  result stay refused.
- **Back to stock:** use `rollback`; upload the stock image only when the other bank holds none. Both are
  in [`docs/install.md`](../../docs/install.md#back-to-stock).
- The first block must carry the whole 64-byte header (block size >= 64, <= 512).

### Host-side protections
The first install goes through the stock Xiaomi receiver (= SDK 6.0.12 `app_suotar.c`), which trusts the
initiator completely, so the uploader refuses anything outside a proven-safe sequence:

- **Write guard** (`suota_proto.WriteGuard`): the whole plan is simulated and validated before the
  confirmation prompt (also in `--dry-run`), and every single write is checked again at run time; a
  violation aborts with SERVICE_EXIT *before* the offending write. Rules: MEM_DEV only
  `0x13000000|bank` with bank 0/1/2 (once, first), `0xFE000000` only after every block got CMP_OK,
  `0xFD000000` only after the end was acknowledged, `0xFF000000` any time (nothing after it);
  GPIO_MAP exactly `0x05060300`, once, after IMG_STARTED; PATCH_LEN before the first block and before
  any block of another size, 64 <= first <= 512, every block <= 512, never mid-block; PATCH_DATA
  write-without-response, never across a block boundary, never before the previous block's CMP_OK, and
  the concatenation must equal image + XOR byte exactly.
- **XOR-only last block**: if the image file length is a multiple of the block size, the last block
  would carry only the XOR byte. The block size is lowered automatically
  (>= 64; the chunk shrinks with it if needed) and the plan prints a `Note:`; `--strict-block-size`
  refuses instead. The guard refuses any block that holds no image byte.
- **Image ending on a 4 KB boundary**: refused when `(64 + code_size) % 4096 == 0`, at plan time
  (`check_upload`) and again by the write guard before MEM_DEV. Bank offsets are 4 KB aligned, so the
  image then ends exactly on a sector boundary, and the receiver erases the sector after it as well.
  Our build does not make such an image (`fw/README.md`, "Image file").
- **Exact last block, full transfer only**: every PATCH_LEN equals the bytes its block carries (the
  receiver writes the whole announced block, so a longer last PATCH_LEN would write past the image
  end); IMAGE END only after every block was acknowledged.
- **Image size**: without BOOT_STATUS format 2 (stock firmware, or format 1) the bank layout is
  unknown: images with `code_size > 70556` (the stock image: 70620 B = 64 + 70556) are refused. With
  format 2 the capacity of every possible target bank is computed like the firmware does:
  `window = round_down_4K(min(other bank offset if above, 0x36000, target offset + 0x17000)) - target
  offset`; refused if `64 + code_size > window`, or if an offset is missing, below 0x2000 (bootloader) or
  in the Xiaomi data (0x36000-0x7FFFF), if the headers overlap or the target bank is not 4 KB aligned.
- **Running bank needs a verified fallback**: if the upload can land in the RUNNING bank (on format-2
  firmware always, unless the other bank holds nothing bootable; `--bank safe` on format 1) it
  is refused unless BOOT_STATUS format 2 reports guard flag bit6 (other bank CRC-verified in this boot)
  and not bit7 (other bank CRC failed). Format 1 cannot report it, so it is refused there. The firmware
  checks the CRC in the background from 1 s after boot (about a second); `upload` polls BOOT_STATUS
  for up to 30 s until bit6 or bit7 appears. A `MEM_DEV` refused with status 0x20 NOT_READY (the
  check has no result yet, nothing was written) is retried up to 8 times, 2 s apart.
- `--dry-run --dry-run-boot-status <hex>` applies all of the above as if the device returned that value.

### Bank policy (`--bank`, default `safe`) and rollback subcommands
- `upload` is the default subcommand (bare options still work); `status` and `rollback` need `--address`.
- Our firmware exposes a vendor service `6e440001-572f-4b2f-aa76-156672495999` with
  BOOT_STATUS (`...0002`, read; format 1 = 22 B: version, running bank, running imageid, other-valid,
  other imageid, other version[16], flags bit0 gesture armed / bit1 survived; format 2 = 34 B, the same
  22 bytes + bank offsets 1/2 (u32 LE), guard flags (byte 30: bit0 active, bit1 attempt recorded,
  bit2 survived recorded, bit3 power-on boot, bit4 low VBAT skip, bit5 boot-time rollback failed,
  bit6 other bank CRC OK, bit7 other bank CRC FAILED), inactive reason, attempts used, failed streak;
  both are parsed, see `docs/behaviour.md`), CONTROL (`...0003`, write ASCII `ROLLBACK` or
  `REBOOT`) and the dump interface (`...0005`/`...0006`, see `dump.py`).
- Since BOOT_STATUS format 2 the firmware itself picks the bank, whatever bank is requested: the other one
  if that holds nothing bootable (no valid header, or its CRC failed), else its running bank. The policy
  below still applies on the host side.
- `--bank safe`: if BOOT_STATUS is present, upload into the **running** bank so the other (stock) bank is
  preserved (the plan prints e.g. "keeping other bank 1: version 0097") — only allowed when that bank is
  reported CRC-verified (see above); if the device is stock (no BOOT_STATUS) it means `auto`, which is
  right for the first install. If the running bank is unknown (0), `safe` is refused — pass `--bank 1|2`.
  It is also refused if the other bank holds nothing bootable: there is nothing to keep, and the running
  bank must stay. `--bank auto`, or the number of the other bank, writes that bank.
- Explicit `--bank 1|2` (or `auto` when it would hit the older, valid other bank) targeting a bank that
  BOOT_STATUS reports as valid and not running is refused unless `--allow-overwrite-other` is given. A
  bank that failed its CRC needs no such option.
  A malformed/short BOOT_STATUS aborts before anything is written.
- `suota_upload.py status --address X` prints the parsed BOOT_STATUS.
- `suota_upload.py rollback --address X [--yes] [--verify-timeout S]` writes `ROLLBACK` after confirmation
  (refused when the other bank is not valid or the device has no vendor service), then **verifies**:
  - the write fails and the link is still up → the firmware rejected it (ATT error, e.g. 0x80): exit 1;
  - the write succeeds, or fails because the link dropped → wait for the reset, reconnect (retries until
    `--verify-timeout`, default 60 s; a try that hangs is given up then, but gets at least 20 s) and look
    at the device. After a final answer the tool ends within 30 s, even if the Bluetooth library never
    answers again (at most 10 s for each disconnect and for the end). It prints one verdict:
    - **`VERIFIED`**, exit 0: no vendor service of ours, the Xiaomi service `fe95` is there, and Device
      Information (`2a28`, or the end of `2a26`) shows the version that BOOT_STATUS gave for the other
      bank before the rollback, byte for byte;
    - `FAILED`, exit 1: the device answers with a good BOOT_STATUS, which is printed. If its reason is
      7 "reset pending", the tool tries again, and it is `FAILED` only if the last try shows it too;
    - anything else is tried again until the timeout, because the host may remember the services, handles
      and name from before: no proof of stock, a BOOT_STATUS that cannot be read or is malformed, no
      reconnect. If the last try ends like that, it is `UNCERTAIN`, exit 4: compare the version with the
      one from before the install.
- `--dry-run` never queries the device, so it assumes no BOOT_STATUS (`safe` = `auto`).


## `dump.py` — read-only memory dump (recovery image only)

```
uv run --with bleak python -I tools/ble/dump.py --address <MAC|uuid> --region flash|rom|otp|regs|0..3 \
    [--offset N] [--length N] [--out DIR] [--read-mode] [--retries N] [--force] [--connect-timeout S]
```

Reads memory through the vendor service of the recovery image (MINIMAL), or of a FULL build made with
`DIAG_DUMP=1`. The normal clock firmware has no dump function: the tool then ends with exit 2, and you need
the recovery image first ([`docs/install.md`](../../docs/install.md)). Nothing is written to
the device except dump requests. **Dumps are private**: the default output directory `dumps/`
(resolved from the script location) is git-ignored; never publish them.

| region | id | size | bus address |
|---|---|---|---|
| `flash` | 0 | 0x80000 | SPI flash 0..0x7FFFF |
| `rom` | 1 | 0x20000 | mask ROM 0x07F00000 |
| `otp` | 2 | 0x10000 | OTP 0x07F80000 (may answer "not available") |
| `regs` | 3 | 6 × records | table of `address u32, value u16` records; read until "out of range" |

Protocol: DUMP_REQ `6e440005-…` (write with response, exactly 7 bytes: region u8, offset u32 LE,
length u16 LE; other lengths get ATT error 0x0D); DUMP_DATA `6e440006-…` (read + notify: status u8,
offset u32 LE, data; at most `min(ATT_MTU - 3, 240)` bytes, i.e. 235 data bytes with MTU 247, 15 with
MTU 23). Status: 0 OK, 1 bad request, 2 unknown region, 3 out of range, 4 busy (SUOTA active),
5 read error, 6 not available in this build, 0xFF no request yet.

- Default **notify mode**: one request per 32 KB span, the firmware streams the chunks; they are accepted
  only in order (offset must equal the next expected byte); a gap or a 5 s timeout re-requests from the
  first missing offset. `--read-mode`: request + read per chunk (fallback for stacks with flaky notify).
- Every chunk is validated (status, offset, length); data with a non-zero status is never written.
  Statuses 4/5/0xFF, transport errors and calls without an answer for 5 s are retried (`--retries`,
  default 5, per chunk; reset on progress); 1/2/6, and 3 for a fixed length, abort with exit 2. No `.bin` is
  made then; a partial dump, also one from an earlier run, is kept.
- Output `<out>/<region>_<offset:08x>_<length:08x>.bin`, written through `.bin.part` plus a
  `.bin.part.json` sidecar (verified byte count + CRC32, the clock's address and, for `flash`, the
  first 33 bytes of both image headers). An interrupted dump resumes from the verified prefix on the next
  identical run; a link loss reconnects automatically (up to `--retries` times). If nothing is left to
  read, the tool still connects and checks the clock before it finishes the file.
- Before the `.bin` gets its name, the file is read back; if its size or CRC32 is not that of the data that
  the clock sent, the run fails (exit 1) and the next one starts over.
- Only one run at a time writes into a directory: a second one is refused (exit 2), also if it dumps
  something else. The lock ends with its process, so a killed run does not block the next one. On Windows
  it is a lock on the file `.lock` in the directory, which stays there.
- It starts over if the partial dump is of another address or has no address (older versions of the
  tool), and, for `flash`, if the images in the banks have changed: they are compared on every connection,
  and once more after the last byte. BOOT_STATUS says where the banks are. If it is malformed, a dump of
  `flash` is refused; if it names no banks, the tool says that it cannot notice an upload.
- The file name does not name the clock: use another `--out` for each. An existing complete dump is not
  overwritten without `--force`.
- At the end the size, md5 and sha256 are printed; for `regs` the decoded register table
  (CHIP_ID1..3, CHIP_SWC, CHIP_REVISION, CHIP_CONFIG1..3, CHIP_TEST1/2, CLK_FREQ_TRIM, CLK_CTRL, SYS_STAT,
  TRIM_CTRL, BANDGAP, ANA_STATUS, POR_TIMER; unknown addresses raw).
- Exit codes: 0 done, 1 failed (retries/reconnects exhausted), 2 refused (bad arguments, no vendor
  service, no dump function in this image, malformed BOOT_STATUS for `flash`, device status 1/2/3/6, output
  exists, another run writes into the same directory).
- Tests: `test_dump.py` (fake device backed by byte arrays: notify/read mode, MTU 23, resume, another clock,
  an upload in between or during the dump, an image without the dump function, calls without an answer,
  two runs at once, links in the output directory, failed writes of the progress file,
  a damaged file, chunk loss and reordering, transient errors, link loss, error statuses, regs decoding, request encoding).


## `recover.py` — recovery window, HOLD and safe mode (open firmware)

```
uv run --with bleak python -I tools/ble/recover.py [--address <MAC|uuid>] [--action menu|rollback|reboot|resume|diag|status|fault|none]
    [--timeout 120] [--no-hold] [--no-wait] [--require-hold] [--yes] [--verify-timeout S] [--connect-timeout S]
```

The FULL firmware starts no peripheral for 10 s after every reset and advertises (every
100 ms) a recovery Service Data entry: AD type `0x21`, our vendor service UUID
`6e440001-572f-4b2f-aa76-156672495999`, data `[mode, crash counter]` (mode 1 window,
2 held, 3 debounce, 4 safe). In safe mode (3 watchdog/fault resets in a row) the same
entry stays in the advert (5000 ms interval). Details: `docs/behaviour.md`
"Recovery window, HOLD and safe mode".

1. Start the tool, then reset the clock (battery out/in once, or REBOOT): it waits for
   the recovery entry (from `--address` only, if given) and connects at once.
2. It writes CONTROL `HOLD`: the clock keeps its peripherals off while the tool stays
   connected and 10 s after it disconnects. A refused HOLD (ATT `0x81`: the window has
   closed) is reported; the menu still works (the device runs normally). `--require-hold`
   makes that exit 1.
3. It prints BOOT_STATUS and DIAG (format 4: mode, crash counter, reset cause, e-ink
   refresh-wait counters), then the
   menu: `r` ROLLBACK (to the stock bank, confirmation unless `--yes`, verified by
   reconnecting, as `suota_upload.py rollback`), `b` REBOOT, `s` RESUME (clear the crash
   counter, leave safe mode, peripherals start now), `d` DIAG, `t` status, `f` FAULT
   (test images built with `make RECOVERY_TEST=1` only: the CPU hangs and the watchdog
   resets it, counted as a crash; production images answer `0x80`), `q` quit
   (disconnect: the peripherals start 10 s later). `--action X` runs one action instead.

MINIMAL images have no window and no recovery entry: use `--address X --no-wait
--no-hold` (connect on any advert from that device), e.g. `--action diag` to read DIAG.

Writes: only CONTROL (`HOLD`, `RESUME`, `REBOOT`, `ROLLBACK`, `FAULT`), through the same
write allowlist as the other tools (never `fafafa01`). Exit codes: 0 done, 1 failure (not
found, command rejected, HOLD refused with `--require-hold`, rollback failed), 3 aborted
by the user, 4 rollback outcome uncertain (checked as by `suota_upload.py rollback`, with the same
`--verify-timeout`). Decoders: `suota_proto.parse_diag` (DIAG formats 1..4), `parse_recovery_adv` /
`parse_recovery_ad_bytes` (recovery entry).
Tests: `test_recover.py` (fake scanner and device; no BLE).


## `restore_time.py` — set the clock

```
uv run --with bleak python -I tools/ble/restore_time.py --address <MAC|uuid>
```

Writes this computer's UTC time and time zone to `ebe0ccb7` (stock and open firmware). The clock stores a
zone in whole hours, -12..+14. In any other zone (UTC+5:30, for example) it gets the local time as if it
were UTC, with zone 0, and the tool says so: the display is right, but a program that reads the clock sees a
wrong UTC time. The clock does not know summer time, so run the tool again after a change. Exit codes: 0
done, 1 clock not found. Tests: `test_restore_time.py`.
