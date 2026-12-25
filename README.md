# LYWSD02-open

[![ci](https://github.com/hsw/LYWSD02-open/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hsw/LYWSD02-open/actions/workflows/ci.yml)

<p align="center">
  <img src="docs/images/lywsd02.svg" width="560" alt="The front of the LYWSD02: a white case with an e-ink screen showing 12:34, 45 % humidity, 21.5 °C and a smiling face">
</p>

Open firmware for the Xiaomi **LYWSD02** e-ink clock with a thermometer and hygrometer, the variant
built on the Dialog (Renesas) [**DA14585**](https://www.renesas.com/en/products/da14585). It replaces the stock application, speaks
[BTHome](https://bthome.io) so Home Assistant reads it without any pairing or key, and keeps the
stock firmware in the other flash bank as a way back.

> **Unofficial project.** It is not affiliated with or endorsed by Xiaomi, Miaomiaoce, Dialog or
> Renesas. Flashing may brick the clock. You do it at your own risk.

## Is this your clock?

Two different devices are sold as "LYWSD02" / "LYWSD02MMC". Go by the chip, not by the name:

| miio model | Chip | This project |
|---|---|---|
| `miaomiaoce.sensor_ht.t1` | **Dialog DA14585** | **yes** |
| `miaomiaoce.sensor_ht.o2`, `miaomiaoce.sensor_ht.t8` | Telink TLSR825x | **no**: see [pvvx's firmware](https://pvvx.github.io/LYWSD02MMC/) |

The first flash of a Telink clock needs a wired programmer: its stock firmware takes only Xiaomi's
own updates over Bluetooth, and the web flasher
[TelinkMiFlasher](https://pvvx.github.io/ATC_MiThermometer/TelinkMiFlasher.html) finds no update
service in it. With this clock that page is of use only once pvvx's firmware is installed.

A Dialog unit exposes the SUOTA service `0xFEF5` over Bluetooth. Its hardware revision (Device
Information, `2a27`) names the display type after the `_`, for example `F2_WF`:

| Display type | This firmware |
|---|---|
| `WF` | works, checked on one clock: see [Known limits](#known-limits-read-before-flashing) |
| `LN`, `W2`, `W3`, `A1` | **experimental**: checked only in an emulator, never on a real clock. If you try it, [tell us what you see](docs/install.md#if-your-display-is-not-wf) |
| any other | not supported: the clock would work over Bluetooth, but the screen would keep its last picture |

**The easy way to check:** open the **[LYWSD02 page](https://hsw.github.io/LYWSD02-open/)** in Chrome or
Edge and connect to the clock. It names the chip and the display and says whether the firmware fits. It changes
nothing on the clock.

## What works

- Clock, temperature, humidity, comfort face and low-battery icon on the original e-ink
  display, laid out like stock (battery percentage as a build option, `BATT_PCT=1`);
  a partial refresh every minute, a full one twice an hour.
- BTHome v2 adverts (temperature, humidity, battery, voltage) every 5 s, unencrypted.
- The stock GATT characteristics for time, units, live readings and battery, so tools written for
  the stock clock keep working. A browser page to check the clock and set the time: [`tools/web`](tools/web/README.md).
- Firmware updates over Bluetooth.
- Several ways back to stock: a GATT command, three quick battery pulls, or automatically after
  three failed boots. See [`docs/behaviour.md`](docs/behaviour.md).

Not implemented: measurement history, Mi Home, the countdown overlay.

## Known limits, read before flashing

- **No authentication.** Anyone in Bluetooth range can set the time, reboot the clock, roll it back
  or upload firmware. The stock firmware accepts uploads from anyone too.
- **The recovery image lets anyone in range read the whole flash**, the clock's keys and stored
  records included. That is how you save your copy of the stock firmware. Keep it on only for the
  install. The clock firmware has no such function, but it doesn't remove the risk: uploads need no
  password, so anyone in range can upload the recovery image and then read the flash.
- **Tested on one clock.** The upload, both rollback paths, the display and daily use were checked on
  a single `F2_WF` unit with stock 1.1.2_0097. The display types LN, W2, W3 and A1 have only been
  compared with the stock firmware in the emulator. Other flash layouts are handled and tested only
  there. The checks on the clock were made with builds up to v0.1.0, which use SDK 6.0.12. **Builds of
  the current sources, with SDK 6.0.24, have run on one clock only, for a few hours**
  ([what was and was not tested](docs/install.md#later-updates)); the emulator models neither the radio
  nor the current.
- **An image that hangs before the boot guard runs can only be fixed over SWD**
  ([`docs/debug-access.md`](docs/debug-access.md)).
- Battery life has not been measured ([`docs/power.md`](docs/power.md)).

## What you need

| Item | Where from |
|---|---|
| Docker, `bash`, `unzip`; `uv` for the Python tools; GNU `parallel` for `tools/verify.sh` | your package manager |
| Dialog SDK `6.0.24.1464` (`SDK_6.0.24.1464.zip`) | [Renesas](https://www.renesas.com/en/products/da14585), free account. **Proprietary: not in this repository, and it can't be** |
| your clock's stock image (optional) | only for the comparison tests, as `stock/chameleon_plus_wf.img` |

The releases hold the sources only, no images: an image contains a closed Dialog library
([`docs/licensing.md`](docs/licensing.md)).

## Build

```sh
docker build -t lywsd02-build build
tools/setup_sdk.sh ~/Downloads/SDK_6.0.24.1464.zip
docker run --rm -v "$PWD":/work lywsd02-build make -j -C /work/fw MINIMAL=1   # recovery image
docker run --rm -v "$PWD":/work lywsd02-build make -j -C /work/fw             # the clock
```

The images are `fw/out-min/lywsd02-rec.img` and `fw/out/lywsd02-open.img`.

## Install

Follow [`docs/install.md`](docs/install.md). It goes in stages: the recovery image first, then a
rollback to stock to prove the way back, and only then the clock firmware.

## Repository

| Path | What |
|---|---|
| [`fw/`](fw/README.md) | the firmware, its host tests and [`fw/qa`](fw/qa/README.md) (static analysis, fuzzing, CBMC proofs) |
| [`tools/ble/`](tools/ble/README.md) | uploader, recovery, dump and stock-firmware tools |
| [`tools/emu/`](tools/emu/README.md) | an emulator bench that runs the linked image |
| [`tools/swd/`](tools/swd/README.md) | wired recovery with an ESP32 board |
| [`tools/web/`](tools/web/README.md) | Web Bluetooth page: does the firmware fit, time, status |
| [`docs/`](docs) | [behaviour](docs/behaviour.md), [stock BLE API](docs/ble-api.md), [hardware](docs/hardware.md), [e-ink controller](docs/eink-controller.md), [segment map](docs/eink-segment-map.md) |

`tools/verify.sh` builds every variant and runs the host tests, the emulator suites, the tests of the
Bluetooth tools, the static analysis, the fuzzers and the proofs. It lists the checks that it skips because
a private input is missing. The tests of `tools/eink-test` run only in CI.

Pull requests from forks are tested without the SDK: host tests, fuzzing, proofs, Python tools,
flawfinder and our semgrep rules. They neither build the firmware nor run the emulator or the other
static analysis; a maintainer does that before merging.

## Licence

[MIT](LICENSE), except the e-ink waveform tables in `fw/third_party/xiaomi-lywsd02-waveforms/`, which
come from the stock firmware and are not ours to license. Details: [`docs/licensing.md`](docs/licensing.md).

## Thanks

- [pvvx](https://pvvx.github.io/LYWSD02/): teardown photos and the GATT dump of a second unit.
- [gary-hobson](https://gary-hobson.github.io): board schematic and test pads.
- [h4/lywsd02](https://github.com/h4/lywsd02): the first description of the clock's BLE formats.
- [oxynatOr/esphome-uc8119](https://github.com/oxynatOr/esphome-uc8119) and
  [znanev/MHO-C401](https://github.com/znanev/MHO-C401): the same display controller elsewhere.
