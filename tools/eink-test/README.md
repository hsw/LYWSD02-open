# tools/eink-test — live e-ink experiments on the test image

`eink_test.py` drives the e-ink panel with raw frames over BLE. It needs the **e-ink test
image** (`make EINK_TEST=1`, version `0.1.0-einktest`, DIAG byte 22 bit6). The
production images do not have the characteristic, and the tool refuses to write to them.
Firmware side: `docs/behaviour.md`, "e-ink test image". Open questions this
answers: `docs/eink-controller.md` §10 and §6 (partial-update model).

```sh
docker run --rm -v "$PWD":/work lywsd02-build make -C /work/fw EINK_TEST=1 OUT_DIR=/work/fw/out-einktest
uv run --with bleak python -I tools/eink-test/eink_test.py <command> [--address X] [...]
uv run --with bleak python -I tools/eink-test/eink_test.py <command> ... --dry-run   # bytes only, no BLE
(cd tools/eink-test && uv run --with pytest python -I -m pytest -q)                  # offline tests
```

## Before you start

- **Flashing.** The image is `fw/out-einktest/lywsd02-open.img` from the first command above.
  `tools/verify.sh` builds and tests its own copy (`etest`). Flash it like any FULL image
  (`docs/install.md`, step 6).
- **Panel type.** Only WF, W2 and W3. On LN and A1 every write is refused with ATT `0x83`, and the
  clock face goes on. All results so far are from a WF clock.
- **When to write.** Wait at least 30 s after the image boots. Before about 10 s (the
  recovery window), while `HOLD` is held, and in safe mode, the job is refused with
  ATT `0x83` and no pin is touched. Waiting for the survived mark (about 25 s) also keeps
  the boot guard out of the experiment.
- **The clock face stops.** The first job suspends the clock face until the next reset:
  minute updates, time writes and the survived-mark refresh no longer touch the panel.
  Measurements, BLE and adverts continue. To get the clock back, send `REBOOT`
  (`uv run --with bleak python -I tools/ble/recover.py --address X --no-wait --no-hold --action reboot`). When you
  are done, re-flash the production FULL image. The test image is not for
  daily use.
- **One job at a time.** The tool waits for each job to finish: about 2.7 s for a
  partial and 8.6 s for a full refresh. It polls the status and retries for up to 15 s
  if the device answers "busy" (`0x82`). `status` shows the counters.
- **MTU.** A job with plane 2 is 37 bytes, which needs an ATT MTU of at least 40. macOS
  and BlueZ negotiate more than that. The tool checks it after connecting.
- **Camera.** Use a fixed mount, even light without glare, and the same exposure for
  every shot. Take each photo after the tool prints the frame (the refresh has ended),
  and always at the same delay after it. Save the tool output with `| tee <name>.log`.
  Each photo is then matched to its frame by its number in the log.

## Commands

| Command | What |
|---|---|
| `frame --segs 12,40,41 [--partial\|--full\|--clear] [--no-reset] [--no-pon] [--pad 00] [--plane2 <hex>\|--plane2-segs ..] [--release] [--deep-sleep] [--sample\|--sample-flg [--flg-dummy]]` | One job. Ranges are allowed (`0-7`). The default is `--full`. `--plane2` takes 34 hex digits (17 bytes). |
| `walk --start N --batch 8 --delay S [--end 136] [--partial] [--no-label] [--step] [--deep-sleep] [--sample..]` | Segment map, binary-coded batches (see (5)). |
| `toggle --seg N (--reset\|--no-reset) [--pad ..] [--plane2-prev] [--release] [--no-pon] [--cycles 2] [--no-base] [--delay S] [--step] [--deep-sleep] [--sample..]` | Full refresh with all segments off, then partials: on, off, on, off. `--deep-sleep` needs `--reset`. |
| `read --cmd 70 --n 2 [--dummy-bit] [--nine-bit]` | Read back `n` (1..8) bytes after one opcode from the read list (see (9)). |
| `probe [--n 4] [--no-init]` | Experiment (9): every read-list opcode in every framing, printed as a Markdown table. Runs a `clear` first if reads are refused. |
| `status` | Status of the EINK_TEST characteristic. |

All commands take `--dry-run`, `--address X` (macOS: the CoreBluetooth UUID) and
`--name` (default `LYWSD02-open`, used for a scan when no address is given). `--step`
waits for Enter after each frame instead of pausing for `--delay`. `--sample` records
P0_7 every 50 ms from the refresh command (DRF) to POF and prints the timeline after each
job; `--sample-flg` also reads FLG (`0x71`) at every sample, `--flg-dummy` with the
dummy-bit framing.

### Partial-update variants: which one is stock?

| Variant | Tool flags | Wire |
|---|---|---|
| **stock** minute update | `--no-reset` | no RST pulse, pins kept driven (P1_1, CS, RST high, SCL low, SDA high as the power-off leaves it), PON, registers and LUTs, `18[frame, FF]`, DRF, 2.5 s, POF. Stock's wake-up reset in `periph_init` runs while the pads are latched, so the panel never sees it |
| **our production firmware** | `--reset --plane2-prev` | one RST pulse, PON, registers and LUTs, then `1C[frame on the panel, FF]` before `18[frame, FF]`: the reset wipes the controller's old plane, so production rewrites it (`docs/eink-controller.md` §6). The pins stay driven, as in stock |
| production until 2026-12-29 | `--reset --release --plane2-prev` | the same, but the pins become inputs after every job. Production also gave a second RST pulse right before the first one, a test job doesn't |
| old production (before the `1C` fix) | `--reset --release` | without the `1C` plane: segments turn on but never off. A test partial never writes `1C` unless asked, so this stays reproducible for comparison |
| reset with pins kept | `--reset` | as old production, but the pins stay driven between jobs |
| stock without PON | `--no-reset --no-pon` | no `04` before the registers (diagnostic only) |

`--plane2-prev` adds `1C[previous frame, pad]` right before `18` to any variant.
`--pad 00` changes the 18th byte of every plane in the partial. Full and clear jobs
always use the production two-pass sequence: inverted image with pad `FF`, then the
true image with pad `00`.

After a `--release` job the pins float until the next job drives them again. If that job
is a `--no-reset` partial, it drives RST straight high, never low. A floating RST may
still have reset the controller in the meantime.

`--deep-sleep` (any mode) sends the UC81xx deep-sleep command `07 A5` (DSLP) after the
final POF and its 100 ms wait. Neither stock nor our production firmware ever sends it.
After DSLP only a hardware reset wakes the controller. Until a job pulses RST, the
firmware refuses a `--no-reset` partial (ATT 0x80, result 7), and the status shows the
panel in deep sleep. Every full and clear job, and every partial without
`--no-reset`, pulses RST first.

## Order of the experiments

1. **(9) Identify and read the controller.** First: it only reads, and it tells how the
   rest can be measured (BUSY, FLG).
2. **(5) segment map, (6) partial-update model, (7) pad byte.** The data: what each
   segment is, and how partial updates, resets and plane 2 behave.
3. **(8) controller deep sleep.** An optimisation experiment. Run it last, once the
   data above is in.

## (9) Identify and read the controller

Questions: can the controller be read at all, which part is it, and does BUSY (P0_7) or
a status register (FLG) say when a refresh ends? Stock never reads the controller
(`docs/eink-controller.md` §3, "No read-back"), so the exact part is unknown. Stock also
waits fixed times: 2.5 s from DRF to POF for a partial, 4.0 s + 100 ms per full pass.

**How a read works** (firmware `eink_read`, `fw/drivers/eink/eink.h`):
- One command word as usual: CS low, D/C bit 0, 8 bits MSB first. CS then stays low.
- SDA (P2_3) becomes an input with pull-down **before the first read clock**, so the MCU
  never drives against the controller.
- Then `n` × 8 clocks on SCL. Each bit is sampled while SCL is low, just before its
  rising edge. This assumes the controller shifts data out on the falling edge, with
  the first bit ready after the command's last falling edge.
- CS goes high, and SDA becomes an output again, low.
- Framings, because 3-wire read framing varies between controllers:

  | Framing | Flag | What it does |
  |---|---|---|
  | plain | (none) | data right after the command word |
  | dummy bit | `--dummy-bit` | one extra clock before the first data bit |
  | 9-bit words | `--nine-bit` | one extra clock before every data byte |

- With the pull-down, a controller that does not answer reads as `00`. If it takes the
  read clocks as a write, all it sees are command words `0x00` (PSR) with no
  parameters. PSR is set again by every refresh job.

**Safety.**
- Only opcodes on the read list are ever sent by a read. The firmware refuses anything
  else with ATT `0x80`, so an action opcode such as `12` (DRF), `04` (PON), `02` (POF) or
  `07` (DSLP) can never go out this way.
- A read is refused:
  - while a job runs (`0x82`);
  - while the panel is in deep sleep (`0x80`, result 7);
  - before a test job has driven the pins, or after a `--release` job (`0x80`,
    result 8): after a `--release` job RST may float and the controller may be held in reset.
  `probe` runs a `clear` first in those cases.
- PON is not needed. On UC81xx parts REV and FLG work with the charge pumps off, and
  reads here always run after the previous job's POF.
- A read takes under 2 ms and never writes flash.

**Read list** (`READ_LIST` in `eink_test.py`, `app_eink_read_cmd_ok` in the firmware):

| Opcode | Name | Family (source) | Expected content |
|---|---|---|---|
| `70` | REV | UC81xx (UltraChip UC8151 / UC8176 class datasheets; IL0373 uses the same set) | revision: LUT / chip version |
| `71` | FLG | UC81xx (same) | status flags; bit0 is often BUSY_N (1 = idle) |
| `40` | TSC | UC81xx (same) | internal temperature sensor value |
| `2D` | display option | SSD16xx (Solomon Systech SSD1675 / SSD1680 class datasheets) | OTP display option. **May be undefined on this controller** |
| `2E` | user ID | SSD16xx (same) | OTP user ID (10 bytes there; we read at most 8). **May be undefined on this controller** |
| `2F` | status | SSD16xx (same) | status bits. **May be undefined on this controller** |

Our controller is only UC81xx-like (`docs/eink-controller.md` §4). On it, the SSD16xx
opcodes may mean anything. With SDA released they get no parameters, as described
above.

**Steps.**
1. Flash the test image (stage 7) and wait 30 s.
2. Run `probe | tee probe-1.log`. It runs a clear (one full refresh) if reads are refused,
   then reads all 6 opcodes in all 3 framings, 4 bytes each (`--n 8` for more). At the
   end it prints a Markdown table, one row per opcode with the hex bytes per framing,
   ready to paste into `docs/eink-controller.md`:

   ```
   | cmd | name (family) | plain | dummy bit | 9-bit words |
   |---|---|---|---|---|
   | `70` | REV (UC81xx) | `.. .. .. ..` | `.. .. .. ..` | `.. .. .. ..` |
   ...
   ```
3. Run `probe | tee probe-2.log` again, then warm the clock in your hand for a minute
   and run `probe | tee probe-3.log`.
4. Read the tables:
   - **All `00` in every row and framing:** nothing answers. Either SDA is not
     bidirectional on this panel, or the read needs a framing we do not try. Note it.
     The BUSY timeline below still works without reads.
   - **All `FF`:** something holds SDA high against the pull-down: the controller
     answering `FF`, or a pull-up on the panel side.
   - **Framing:** if the dummy-bit column is the plain column shifted left by one bit,
     plain is right: the controller shifts out on the falling edge, as assumed. If the
     plain column is the dummy-bit column shifted right by one bit (top bit 0),
     dummy-bit is right. 9-bit words is right if only that column gives stable,
     different values per opcode.
   - **Real register contents** repeat between probe 1 and 2 and differ between opcodes.
     REV should not change. A TSC byte that rises in probe 3 is the temperature.
   - **FLG** read with the panel idle: note which bits are set. Bit0 = 1 would fit
     BUSY_N = idle.
   - Single reads for details: `read --cmd 70 --n 8`, `read --cmd 71 --n 1 --dummy-bit`.
5. BUSY and FLG during a refresh:

   ```sh
   frame --clear
   frame --segs 41 --partial --sample-flg | tee sample-partial.log
   frame --segs 41 --partial --sample-flg --flg-dummy | tee sample-partial-dummy.log
   frame --segs 41 --partial --no-reset --sample | tee sample-partial-stock.log   # P0_7 only
   frame --segs 41 --full --sample-flg | tee sample-full.log
   ```

   Use `--flg-dummy` in the rest of the runs if the dummy-bit framing won in step 4.
   Each job prints a timeline. `t` is in ms since that pass's DRF. It holds the first
   sample (at DRF), every change of P0_7 or FLG (sampled every 50 ms), and the last
   sample, just before POF at the fixed wait (2500 ms partial, 4100 ms per full pass):

   ```
   samples: 51 taken every 50 ms, 4 events; fixed DRF->POF wait 2500 ms per pass
     pass 1  t=    0 ms  P0_7=0  FLG=00  first (at DRF)
     pass 1  t= 1050 ms  P0_7=1  FLG=01
     pass 1  t= 2500 ms  P0_7=1  FLG=01  last (before POF)
   ```

   The sample timer is separate from the job's timer, so sampling does not change the
   job's own timing. At most 24 events are kept; the header says if that limit was hit.
6. What to conclude:
   - **P0_7 changes after DRF and changes back before the last sample:** BUSY is wired
     for panel type WF (stock reads it only for type 6). Note the polarity and when it
     returns, compared with the fixed wait. If it returns well before 2500 ms, the wait
     could be shortened later; that is an optimisation, not part of this experiment.
   - **P0_7 never changes:** BUSY is not wired, or not driven, on this panel type. The
     fixed waits stay.
   - **FLG bit0 (or another bit) changes during the refresh:** FLG can replace the fixed
     wait by polling over the bus, even without the BUSY pin.
   - **FLG never changes:** no busy status in that register, at least not in that
     framing.
   - **Reading FLG during a refresh is itself an experiment.** Photograph a partial with
     `--sample-flg` and the same partial without it. If they differ, stop using
     `--sample-flg`.
7. Record the probe tables and the timelines in `docs/eink-controller.md` (§3 "No
   read-back", §4 for the part, §10), and the BUSY result in the P0_7 row of the pin
   table in §2.

## (5) Segment map and polarity

Goal: the screen position of every segment line, in particular cells 4–7, flags 5,
0x11, 0x12, 0x16–0x18 and 0x1A, the comfort-face values, and the battery outline vs fill
(`docs/eink-controller.md` §7, §10).

1. **Polarity.** Run `frame --clear`, then `frame --segs 91,79` (the colon dots, which
   stock lights on every clock face). Photograph both. If only the two colon dots are
   black on a white panel, then bit 1 = black. If the panel is black with two white dots,
   the polarity is inverted: stop here and note it, because every later frame reads the
   other way round.
2. **Everything.** Run `frame --segs 0-135` and photograph it. This is the reference with
   every segment line on, including the 20 lines stock never lights. A line that shows
   up here and appears nowhere in step 3 belongs to a batch whose label was left out;
   find it with a single-segment frame.
3. **Walk.** Run `walk --start 0 --batch 8 --delay 5 | tee walk.log`. That is 17 batches
   of 4 frames each, 68 full refreshes, about 16 minutes. For each batch starting at
   `B`:
   - frame "all" lights segments `B..B+7`;
   - frames "bit 0", "bit 1" and "bit 2" light the segments whose offset `o = seg − B`
     has that bit set.
   The label shows `B` on the clock digits and the frame kind (0 = all, 1..3 = bit 0..2)
   on the humidity units digit. If the batch has a segment in one of those cells, the
   label moves to the temperature digits, with the kind on the humidity tens digit. If
   both places overlap the batch, there is no label; the log says so. Decoding: an
   element that is lit in "all" is segment `B + o`, where `o` is the sum of `2^j` over
   the bit frames it is lit in. An element lit only in "all" is offset 0. A label digit
   is not part of the batch.
4. **Single segments for the gaps.** One frame per segment, for example
   `walk --start 113 --end 114 --batch 1 --no-label`, or `frame --segs 113` and then
   `frame --segs 107` (battery outline vs fill). Do the same for:
   - cell 4: 57, 54, 47, 45, 46, 53, 51;
   - cell 5: 120, 118, 119, 6, 123, 122, 121;
   - cell 6: 108, 104, 105, 7, 117, 115, 116;
   - cell 7: 89, 90, 101, 8, 103, 102, 100;
   - flags: 5 and 124 (S 0x05), 42 (0x11), 56 (0x12), 85 (0x16), 87 (0x17), 61 (0x18),
     86 (0x1A), 92 (BLE);
   - face lines 20, 21, 24, 27, 30, 31;
   - lines stock never lights: 0–4, 60, 62, 64, 67, 69, 71, 127–135.
5. **Comfort-face values.** Photograph each:
   - value 0: `frame --segs 20,21,30,31`;
   - value 1: `frame --segs 20,21,27`;
   - value 2: `frame --segs 21,24,27`;
   - value 3: `frame --segs 20,21,31`;
   - value 4: `frame --segs 20,21,24,27,30,31`.
6. Record the map in `docs/eink-controller.md` §7 (positions) and §10 (closed items).

## (6) Partial-update model

Question: where does the "old" state that the partial waveform depends on live, and does
a reset keep it? (`docs/eink-controller.md` §6, partial-update model: models (a) the
controller copies new → old by itself, (b) old = plane 2 from the last full refresh, (c)
the partial LUTs drive every segment to its target whatever the old state was.)

**Resolved [live]:** A and E are correct, B and C lose the OFF transitions (model (a), and
the reset wipes the old plane); production now does E, with the pins kept driven. The runs
stay here for re-checks.

Pick one large segment that is easy to see. The `%` sign (41) or the BLE icon (92) works.
Each run below does a full refresh with everything off, then partials ON, OFF, ON, OFF.
Photograph after the base and after every partial (`--step` makes this easy):

| Run | Command | Variant |
|---|---|---|
| A | `toggle --seg 41 --no-reset --step` | stock |
| B | `toggle --seg 41 --reset --release --step` | old production firmware (before the `1C` fix) |
| C | `toggle --seg 41 --reset --step` | reset, pins kept |
| D | `toggle --seg 41 --no-reset --plane2-prev --step` | stock + `1C` = previous frame |
| E | `toggle --seg 41 --reset --release --plane2-prev --step` | old production + `1C` = previous frame; production is now this without `--release` |

For each photo, note the segment as ON (black), OFF (white), grey, or with a ghost
outline. How to read the results:
- **A is correct at every step:** the controller handles the old state by itself, (a) or
  (c). If B and C are correct too, either the reset keeps the plane RAM or the model is
  (c).
- **A sticks at the first OFF (the segment stays black) but D is correct:** model (b).
  The partial compares against plane 2, which still holds the all-off base, so OFF looks
  like "no change". Writing the previous frame into `1C` fixes it.
- **A is correct, but B or C sticks while E is correct:** the reset clears or corrupts
  the "old" plane. Stock never resets between partials, so our per-update reset is a
  real difference and worth removing.
- **Different shades of grey between the variants:** note it. The waveform depends on
  the old state, even if the end state is right.

Repeat A with a segment of a digit cell (for example 112) to rule out a quirk of the
icon line. Record the outcome in `docs/eink-controller.md` §6 and §10, if it changes them.

## (7) Pad byte

Run A and D from (6) twice more, with `--pad 00` instead of the default `FF`:

```sh
toggle --seg 41 --no-reset --pad 00 --step
toggle --seg 41 --no-reset --plane2-prev --pad 00 --step
```

Compare with the `FF` runs, photo by photo. If they look the same, the pad byte is
probably a dummy or a border byte. If they differ, note how (a segment that does not
switch, grey levels, an effect on the whole panel or the border) and record it in
`docs/eink-controller.md` §6 "Pad byte" and §10.

## (8) Optimisation: controller deep sleep between updates

Run this last, after (9) and (5)–(7): it is an optimisation experiment, not data.

Question: does the controller keep its frame and plane RAM across DSLP (`07 A5`) plus the
hardware reset that wakes it? Production already resets the panel before every update,
so the answer decides whether production can also deep-sleep the panel after every
update and save its idle current.

Use a segment that is easy to see, for example the `%` sign (41) plus a digit segment
(112). Photograph after every step.

Sanity check first (is `07 A5` accepted at all?):

```sh
frame --clear
frame --segs 41 --partial --deep-sleep          # DSLP at the end
status                                          # "panel in DEEP SLEEP"
frame --segs 41 --partial --no-reset            # must be refused: result 7, nothing changes
frame --segs 41,112 --partial                   # with reset: must update, 112 turns black
```

If the last partial does not update, the reset did not wake the controller from DSLP
(or DSLP left it in a state the partial sequence does not handle). Stop there and note it.

Main run, then the same run without `--deep-sleep` as the reference:

| Step | With deep sleep | Reference |
|---|---|---|
| 1. full refresh to a known image A | `frame --segs 41,112 --full --deep-sleep` | `frame --segs 41,112 --full` |
| 2. partial B | `frame --segs 41 --partial --plane2-segs 41,112 --deep-sleep` (112 off) | `frame --segs 41 --partial --plane2-segs 41,112` |
| 3. partial C, with reset | `frame --segs 112 --partial --plane2-segs 41` (41 off, 112 on) | `frame --segs 112 --partial --plane2-segs 41` |

Both runs reset the panel before every partial and write `1C` with the frame on the panel,
as production does (without `1C` the reset alone already loses OFF transitions, run B of
(6)), so the only difference is DSLP before each reset. Compare photo by photo:
- **Same result in both runs:** DSLP plus reset keeps whatever the partial waveform
  needs (or the waveform does not depend on it). Production can deep-sleep after every
  update; measure the idle current before deciding.
- **Ghosting, grey levels or segments that do not change in the deep-sleep run only:**
  DSLP loses the frame or plane RAM that `1C` does not restore (registers, plane `18`).
- **Everything works, but the whole panel flickers or the border changes:** note it;
  that points at register state, not frame RAM.

Run `toggle --seg 41 --reset --plane2-prev --deep-sleep --step` as well, and compare with
`toggle --seg 41 --reset --plane2-prev --step` (production, no DSLP).
Record the outcome in `docs/eink-controller.md` §4 and §10.

## Status value

`status` (and the end of every command) reads EINK_TEST:

| Field | Meaning |
|---|---|
| state | 0 no test job yet (clock face running), 1 job running, 2 idle (clock face suspended until reset) |
| last result | 0 none, 1 done, 2 refused busy, 3 refused bad request, 4 refused not ready, 5 aborted (no kernel timer), 6 running, 7 refused: panel in deep sleep (a `--no-reset` partial or a read after DSLP), 8 refused: read before a test job drove the pins |
| accepted / completed / rejected | counters, u8, saturating |
| mode / flags / pad | of the last accepted job (a read: 4, framing, opcode) |
| panel | deep sleep (DSLP sent, no reset since) or awake; pins driven by a test job (reads allowed) or not |
| last read | opcode, framing, `n` and the bytes |
| samples | events stored (0..24), flags (event buffer full, no free timer), samples taken |

The current layout is format 3 (25 bytes). The tool also reads format 2 (10 bytes) and
format 1 (9 bytes) from older test images. A `select` write (`[5, page]`) switches the
read value to sample page 1..3 (8 events each). The tool does that by itself after a
`--sample` job, and switches back to the status (page 0) at the end. Every other write
switches back too.
