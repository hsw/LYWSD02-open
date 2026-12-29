# Installing the open firmware

The flash has two image banks. The stock firmware stays in one, ours goes into the other, and the
bootloader starts the newer one. The install goes in steps, and each step proves the way back before
the next one relies on it. **If a check fails, stop there.**

Before you start:

- Check that the clock is the Dialog variant and which display it has
  ([README](../README.md#is-this-your-clock)). The install was tested with a `WF` display only. `LN`,
  `W2`, `W3` and `A1` are experimental: read [If your display is not WF](#if-your-display-is-not-wf)
  first. On any other type the clock firmware leaves the screen as it is.
- Put in fresh CR2032 cells. A boot that weak cells cut short counts as failed, and three in a
  row bring the other firmware back.
- Close other Bluetooth sessions to the clock: it accepts one connection.
- Decide what you would do if the clock stops answering. The last resort is SWD
  ([`debug-access.md`](debug-access.md)): two wires on pads inside the case.

`X` below is the clock's address: the MAC on Linux and Windows, the CoreBluetooth UUID on macOS. The
first command of step 2 needs no address and prints it: `connected X`. It takes the first LYWSD02
that it finds, so take the cells out of any other one nearby.
Run everything from the repository root.

## 1. Build and test

```sh
tools/verify.sh --no-qa --no-cbmc
```

(It needs GNU `parallel` and `uv`. Without the two options it also runs the static analysis, fuzzers
and proofs, which need a network, the tools listed in [`fw/qa`](../fw/qa/README.md) and its Docker
image `lywsd02-qa`.) It builds all variants, runs the host tests and the emulator on them and must
end with `ALL PASSED`.
It prints the folder with the images. Flash those files, not a later rebuild: the header carries the
build time, so each `.img` differs. Set two variables for the commands below:

```sh
MIN=<folder>/min/lywsd02-rec.img
FULL=<folder>/full/lywsd02-open.img
```

## 2. Look at the stock clock

```sh
uv run --with bleak python -I tools/ble/stock_read.py --listen 15
uv run --with bleak python -I tools/ble/suota_probe.py --address X
```

The first reads the time, units, battery and live readings. The second checks that the clock accepts
uploads; it stops before anything is written. The project was tested against stock `1.1.2_0097`.

Xiaomi built `1.1.2_0097` at least twice, and both builds report the same version. We only know the
second one from the [battery saver project](https://github.com/Rain92/lywsd02-dialog-battery-saver/blob/main/TECHNICAL.md):

| Build | Code size | CRC-32 | Here |
|---|---|---|---|
| April 2021 | 70556 bytes | `0aa68ec9` | the one we tested |
| September 2021 | 70472 bytes | `f58e48ae` | not tried; characters 5 to 8 of the serial number (`2a25`) are `0098` |

The way back checks the CRC in the image's own header, not which build it is, so it should work with
both. The tests that compare our firmware with stock need the build of April.

Write down the hardware revision (`F2_WF`, for example) and the stock version. The
[LYWSD02 page](https://hsw.github.io/LYWSD02-open/) shows both. Our firmware reports neither: it has no
hardware revision, only the model number `DA14585`, and its firmware revision is the version of the SDK.

If you want to keep the measurement history, export it now. Going back to stock later can erase it
([Back to stock](#back-to-stock)):

```sh
uv run --with bleak python -I tools/ble/stock_history.py --address X
```

## 3. Upload the recovery image

`lywsd02-rec` has Bluetooth, updates and the boot guard, and never touches the sensor, the clock chip
or the display, so there is little in it that can fail.

> **Two things to know first.**
>
> - **The upload can overwrite stock in one case:** if the other bank holds a newer image with a bad
>   CRC, the receiver picks the bank that is running. Stock gives no way to check this or to save its
>   flash over Bluetooth beforehand. If you can't accept that risk, save the flash over SWD first
>   ([`debug-access.md`](debug-access.md)), or don't install.
> - **While this image runs, anyone in Bluetooth range can read the whole flash**, the clock's keys
>   included. Don't leave it running longer than the install needs.

```sh
uv run --with bleak python -I tools/ble/suota_upload.py upload --address X --image $MIN --dry-run
uv run --with bleak python -I tools/ble/suota_upload.py upload --address X --image $MIN
```

The stock receiver normally picks the older bank, so the running stock image is not touched. Within
about 30 s the clock advertises as **`LYWSD02-rec`**. The screen keeps its last picture.

If neither `LYWSD02-rec` nor `LYWSD02` shows up within 4 minutes, do the battery gesture from step 5. The
clock may still come back by itself before that: a boot without Bluetooth ends after 60 s, and after
three of them the next one switches to the other bank.

## 4. Check the recovery image

Wait 20 s after the boot, then:

```sh
uv run --with bleak python -I tools/ble/suota_upload.py status --address X
uv run --with bleak python -I tools/ble/recover.py --address X --no-wait --no-hold --action diag
```

All of this must hold:

- the guard is **active**, and this boot is recorded as survived;
- the other bank is valid, holds the stock version, and its CRC is **OK**;
- both bank offsets are shown (`0x4000` and `0x1F000` on our unit);
- the flash JEDEC ID is not all `00` or `FF`, the size is `0x80000`, firewall refusals are 0;
- the panel type, after `display: none (MINIMAL)`, is one the clock firmware drives: `0` WF, or the
  experimental `1` LN, `2` W2, `3` W3 and `6` A1 ([below](#if-your-display-is-not-wf)). On any other type
  the clock firmware leaves the screen alone.

An inactive guard means there is no way back from this image. Don't go on; open an issue with the
output, but remove the clock's address from it first.

Save a private dump of your flash now, while the recovery image runs. It is the only image with that
function, and the dump holds your copy of the stock firmware ([Back to stock](#back-to-stock)):

```sh
uv run --with bleak python -I tools/ble/dump.py --address X --region flash
```

Keep the file to yourself: it also holds the clock's keys. One dump is enough: when you repeat this step
later, leave it out (the tool refuses to overwrite the file). The file name is the same for every clock,
so give each its own folder, for example `--out dumps/kitchen`.

## 5. Prove both ways back

**Over Bluetooth:**

```sh
uv run --with bleak python -I tools/ble/suota_upload.py rollback --address X
```

It must say `VERIFIED`: the clock is back on stock, with the version that the other bank had. If it says
`UNCERTAIN`, look at the clock with the [LYWSD02 page](https://hsw.github.io/LYWSD02-open/) and go on
only if it shows the stock version from step 2. Upload the recovery image again (step 3).

**With the batteries:** insert the cells, wait about 2 s, take them out, wait about 10 s. Do this three
times, then insert them and leave them in. The clock must come back as `LYWSD02`.

If it looks dead afterwards, take the cells out for a few seconds and put them back: a bouncing supply
can lock this chip until the next clean power-up.

Upload the recovery image once more and repeat the checks of step 4, without the dump.

## 6. Upload the clock firmware

```sh
uv run --with bleak python -I tools/ble/suota_upload.py upload --address X --image $FULL --dry-run
uv run --with bleak python -I tools/ble/suota_upload.py upload --address X --image $FULL
```

Our receiver is running now. While the stock bank is intact, it writes only to its own bank, never over
stock. The tool uploads only after the stock bank has passed its CRC. Status `0x20` means that check is
still running; the tool retries.

For the first 10 s the clock is in its recovery window. Then the display starts and it advertises as
`LYWSD02-open`. After 30 s run the two commands of step 4 again: the guard is active and the boot is
survived, and the display is `driven`, with the same panel type in brackets. `skipped` means that
the firmware leaves the screen alone.

Set the time with [`tools/web`](../tools/web/README.md) or `tools/ble/restore_time.py --address X`.
The clock does not know summer time: set it again after each change. Home Assistant finds the clock
through its BTHome integration.

## If your display is not WF

The firmware also has code for the display types `LN`, `W2`, `W3` and `A1`. In the emulator the
updates of `LN` and `A1` are the same as stock's, except that we don't clear the screen at boot,
don't wait forever for an `A1` display that stays busy, and take three changes for `LN` from the
[battery saver](https://github.com/Rain92/lywsd02-dialog-battery-saver), which runs on a real `LN` clock.
`W2` and `W3` get the sequence that works on
`WF`, with stock's own waveforms. **Nobody has tried any of them on a real clock.** The screen may
stay as it is, show a wrong picture or lose segments. Install only if you can live with that until you
[go back to stock](#back-to-stock), which needs no screen.

We assume that these clocks have the same glass as WF, so the screen should look like the drawing on
the [LYWSD02 page](https://hsw.github.io/LYWSD02-open/) when you connect to the clock.

What to look at, for at least an hour:

- **The first picture**, about 15 s after the boot. If it has a small digit right of the minutes, a
  second picture without the digit follows about 15 s later.
- **Minute updates:** do segments turn on but never off, so that old digits stay under the new ones?
  On `LN` look for the opposite: old segments go, but new ones do not appear.
- **The full refresh** at :00 and :30: does it clean the picture up?
- **The picture itself:** is it inverted (light digits on a dark screen), faint or uneven? Are segments
  missing, or lit in the wrong place?

Please [open an issue](https://github.com/hsw/LYWSD02-open/issues), also if everything works. Include:

- the hardware revision `2a27` (`F2_LN`, for example) and the stock version, both from before the
  install (step 2);
- the output of the two commands of step 4, **without the clock's address**;
- what you saw, with photos: one after a minute update and one after a full refresh.

If the picture is wrong, a rollback brings the stock screen back.

## Later updates

The same two commands as in step 6. Build and test the new image first.

After the update, `recover.py ... --action diag` (step 4) shows the reset cause `software`.

**Coming from v0.1.0:**

- Builds with SDK 6.0.24 have run on one clock only, for a few hours: they started, connected, refreshed
  the display, and one updated the clock to the next. Going back to v0.1.0 or to stock from them, starts
  after the batteries were out, and the battery life have not been tested there. The recovery image
  (`MINIMAL=1`) of these sources has not run on a clock at all. Make sure first that you can
  [go back to stock](#back-to-stock).
- The sources need SDK 6.0.24 now: get it and run `tools/setup_sdk.sh` again ([README](../README.md)).
- Both builds call themselves 0.1.0. The software revision in Device Information (`2a28`) tells them
  apart: `v_6.0.24.1464` is the new one, v0.1.0 has `v_6.0.12.1020.2`.
- The first boot of the new image shows the reset cause `unknown` (0), because the two keep the mark
  for it at different addresses. The other way round it can show `unknown` too. That is no fault, and
  from the next reset on the cause is right.

## Back to stock

**Normally there is nothing to flash.** Stock is still in the other bank, and a rollback only switches
to it:

```sh
uv run --with bleak python -I tools/ble/suota_upload.py rollback --address X
```

The battery gesture of step 5 does the same without Bluetooth.

> **After more than 10 days, stock erases its own data.** When it starts and its newest history record
> is more than 10 days old, it erases the measurement history, the settings, the bond list and the Mi
> Home pairing, and sets the time zone to UTC+8. Our firmware writes no history records, so this happens
> after more than 10 days with it. Export the history before you install (step 2). Afterwards set the
> time zone and the unit again, and add the clock to Mi Home again if you use it. This was read in the
> stock code, not tried on a clock.

**If `status` says the other bank is not valid or its CRC failed**, there is nothing to switch to, and
the rollback is refused. Upload the stock image instead. This path has only been tried in the emulator,
not on a clock.

1. Cut the stock image out of the dump from step 4. `0x1F000` is where stock was on our unit; use the
   offset of the other bank that `status` showed in step 4. If you gave the dump its own folder with
   `--out`, use that path, for example `dumps/kitchen/flash_00000000_00080000.bin`, and take the dump of
   this clock. The script stops if there is no intact image at that offset.

   ```sh
   mkdir -p stock
   python3 -I - dumps/flash_00000000_00080000.bin 0x1F000 stock/stock.img <<'EOF'
   import sys, zlib
   dump, offset, out = open(sys.argv[1], "rb").read(), int(sys.argv[2], 0), sys.argv[3]
   size, crc = (int.from_bytes(dump[offset + i:offset + i + 4], "little") for i in (4, 8))
   image = dump[offset:offset + 64 + size]
   if image[:2] != b"pQ" or zlib.crc32(image[64:]) != crc:
       sys.exit("no intact image at this offset")
   open(out, "wb").write(image)
   print("version", image[12:28].split(b"\0")[0].decode(), len(image), "bytes")
   EOF
   ```

   The version must be the stock one (`0097`, for example), not `0.1.0`.

2. Upload it into the bank that is **not** running: `status` names the running one, `N` is the other.
   Our firmware stays in its own bank as the fallback.

   ```sh
   uv run --with bleak python -I tools/ble/suota_upload.py upload --address X --image stock/stock.img --bank N --dry-run
   uv run --with bleak python -I tools/ble/suota_upload.py upload --address X --image stock/stock.img --bank N
   ```

   If the bank holds a damaged copy of this same image, the receiver first refuses with `SAME_IMG_ERR`: it
   compares only the headers. The tool then sends the image again by itself, with one bit of the build
   time changed; the code stays the same. If the tool asks for `--allow-overwrite-other`, stop: the bank
   holds an intact image, or its check has not finished. Run `status` again.

The clock should come back as `LYWSD02`.

## If something goes wrong

| Situation | What to do |
|---|---|
| the clock runs, but you want stock back | [Back to stock](#back-to-stock) |
| it crashes some time after the start | it enters safe mode after three crashes and stays reachable; `recover.py --address X` offers rollback |
| it never appears over Bluetooth | wait 4 minutes: three failed boots of up to 60 s each roll back by themselves. Then the battery gesture |
| nothing helps | SWD, [`debug-access.md`](debug-access.md) §7 |

What the guard, the recovery window and safe mode do exactly is in [`behaviour.md`](behaviour.md).
