# LYWSD02 — BLE GATT API

Complete GATT reference for the Xiaomi **LYWSD02** "Mijia" e-ink clock /
thermo-hygrometer (Dialog **DA14585** variant, miio model
`miaomiaoce.sensor_ht.t1`).

Decoding is cross-checked across three independent sources and the live device:

- **Live dump** from this project's unit — `fw 1.1.2_0097`, `hw F2_WF`.
- **pvvx dump** — <https://pvvx.github.io/LYWSD02/uuid.txt> — a second unit
  (`fw 1.1.2_0085`, `hw F2_LN`). Handle numbers below are from this dump.
- **h4/lywsd02** Python library source — struct formats and units.
- **qwandor** GATT dump of the sibling LYWSD03MMC — carries human-readable
  *Characteristic User Description* (0x2901) labels, which name several
  characteristics the LYWSD02 leaves undescribed.

Properties are as advertised by the device. Values shown are a one-time read
sample. Base UUID for the Xiaomi service is `ebe0ccXX-7a0a-4b0c-8a1a-6ff2997da3a6`.

## Services overview

| Service UUID | Handles | Role |
|---|---|---|
| `00001800` | 1– | Generic Access (`DeviceName` = `LYWSD02`, Appearance) |
| `00001801` | – | Generic Attribute (`ServiceChanged`) |
| `0000180a` | 9–23 | Device Information |
| `0000fe95` | 93–109 | Xiaomi MIBLE secure-auth service (pairing / token / beaconkey) |
| `ebe0ccb0-7a0a-4b0c-8a1a-6ff2997da3a6` | 60–89 | Xiaomi environment service (sensor, clock, display, history, settings) |
| `0000fef5` | 25–43 | **Dialog SUOTA — firmware upload** (see [below](#suota-service-0xfef5--present)) |
| `2b43ccc0-2506-415c-a16c-e4cc5f52ef78` | 45–58 | Vendor service, 6 chars: countdown / stopwatch overlay, see [below](#vendor-services) |
| `fafafa00-fafa-fafa-fafa-fafafafafafa` | 91–92 | Factory test function, one char: **don't write to it**, see [below](#vendor-services) |

## Device Information (`0x180A`)

| Char | Meaning | Sample value |
|---|---|---|
| `2a29` | Manufacturer | `miaomiaoce.com` |
| `2a24` | Model | `LYWSD02` |
| `2a25` | Serial | 9 bytes in hex; the first two are the hardware record bytes 0 and 1 |
| `2a27` | Hardware rev | `F2_WF` (pvvx unit: `F2_LN`); the part after `_` is the display type, [`eink-controller.md`](eink-controller.md) §1 |
| `2a26` | Firmware rev | `1.1.2_0097` |
| `2a28` | Software rev | `0097` |
| `2a23` | System ID | the MAC address, byte-reversed |

## Xiaomi environment service (`ebe0ccb0`)

Summary table; byte-level detail and examples follow below.

| Char | Handle | Props | Meaning | Sample / notes |
|---|---|---|---|---|
| `ebe0ccb7` | 61 | read / write / wwr | **Clock** (time + tz) | `5565256b 02` → epoch `0x6b256555`, tz `+2` |
| `ebe0ccb9` | 63 | read | **History record counters** | `1f000000 20000000` → newest idx 31, count 32 |
| `ebe0ccba` | 65 | read / write / wwr | **History read start index** | `07000000` → idx 7 |
| `ebe0ccbb` | 67 | read | **History record at the read cursor** (set at connect = oldest stored) | `00000000 90a4236b 9708 4c bb07 4c 0000` |
| `ebe0ccbc` | 69 | read / notify | **History record stream** | notify; per-record `<IIhBhB` |
| `ebe0ccbe` | 72 | read / write / wwr | **Display temperature unit** | `ff` → °C |
| `ebe0ccc1` | 74 | read / notify | **Temperature + humidity (live)** | notify; `<hB` |
| `ebe0ccc2` | 77 | (write; read+wwr on live unit) | **History packet size** (23..247; (v−3)/14 records per notify) | `9b` |
| `ebe0ccc3` | 79 | read / write / wwr | **Display-refresh settings** (3 × enable+value: max_acc, ext_refresh_one_hour, min_update) | `00ff00ff00ff` (factory default) |
| `ebe0ccc4` | 81 | read | **Battery percent** | `0c` → 12 % |
| `ebe0ccc8` | 83 | write / wwr | **Disconnect command** | write-only; `88` disconnects |
| `ebe0ccd2` | 85 | read / write | Device-specific id/token blob, unconfirmed | `0a` + 10 ASCII digits |
| `ebe0ccd3` | 87 | read / write | unconfirmed | `00` |
| `ebe0ccd4` | 89 | write | **Factory reset: don't write to it**, see [below](#commands--unconfirmed-characteristics) | write-only |

The names of `ccc8` (*disconnect*) and of `ccb9`/`ccba`/`ccbb`/`ccbc` (history) come
from the qwandor LYWSD03MMC descriptor labels. The stock code (`1.1.2_0097`) and the live
`ebe0ccbb` read decoded below agree with them. Only `ebe0ccb7`, `ebe0ccc1`, `ebe0ccc4`
are relied on by this project; the rest are recorded as observed and labelled "unconfirmed" where the
semantics could not be verified on this exact firmware.

### `ebe0ccb7` — Clock (verified)

```
read  ebe0ccb7 -> 5 bytes: struct '<Ib' = (unix_utc, tz_hours)
write ebe0ccb7 <- 5 bytes: struct '<Ib' = (now_unix_utc, local_utc_offset_hours)
```

- `uint32` LE Unix epoch seconds (UTC) + `int8` UTC-offset in whole hours.
- Sample `5565256b 02` = epoch `0x6b256555`, tz `+2`.
- A 4-byte read (epoch only, tz implied 0) is also accepted by some firmware;
  writes always send 5 bytes. Some hosts write local time with tz 0 instead.
- Stock takes zones from −12 to +12. It ignores any other one without an error, but has set the
  time by then (stock code).

### `ebe0ccc1` — Temperature + humidity, live (verified)

```
enable notify on ebe0ccc1
payload: 3 bytes, struct '<hB' = (temp_x100, humidity)
```

- `int16` LE temperature in units of 0.01 °C, then `uint8` relative humidity %.
- Example: `6608 2d` → `0x0866` = 2150 → **21.50 °C**, `0x2d` = **45 %**.

### `ebe0ccbe` — Display temperature unit (verified)

- 1 byte. `0xFF` = **°C**, `0x01` = **°F** (h4/lywsd02 `UNITS` map).
- Sample `ff` → °C. Write with response.
- (The LYWSD03MMC sibling firmware uses `0x00`/`0x01` instead; on this DA14585
  LYWSD02 the `0xFF`/`0x01` mapping is the correct one.)

### `ebe0ccc4` — Battery (verified)

- 1 byte `uint8`, percent 0–100. Sample `0c` → 12 %.

### History subsystem — `ebe0ccb9` / `ebe0ccba` / `ebe0ccbb` / `ebe0ccbc`

The device logs **hourly min/max** temperature and humidity records.

**`ebe0ccb9` — record counters** (read, 8 bytes):

```
struct '<II' = (last_id, count)
```
`last_id` is the newest record index and `count` the number of used slots found by the boot scan
(`history_scan`); `count == last_id + 1` only while the ring starts at idx 0 and has not wrapped.
Sample `1f000000 20000000` → newest idx 31, 32 records.

**`ebe0ccba` — read start index** (read/write, 4 bytes `uint32` LE): set this to
the first record index you want to read back. To fetch the newest 10 records,
write `last_id - 9`. Sample `07000000` → 7.

**`ebe0ccbb` — history record at the read cursor** (read, 16 bytes; 14 significant). Stock fills it once at connect, when the cursor is set to the oldest stored index; writing `ebe0ccba` does not refresh it until the next connection:

```
struct '<IIhBhB' = (idx, ts, max_temp_x100, max_hum, min_temp_x100, max_hum) + 2 uninitialised bytes
```
Stock copies `max_hum` into the last field too, so `min_hum` is not exposed here; the stream (`ebe0ccbc`) carries the real `min_hum`.
Example: `00000000 00b95569 6608 2d d007 2d 0000` decodes to:
- `idx` = 0
- `ts`  = `0x6955b900` (Unix UTC)
- `max_temp` = `0x0866` = 2150 → **21.50 °C**, `max_hum` = `0x2d` = **45 %**
- `min_temp` = `0x07d0` = 2000 → **20.00 °C**, last byte `0x2d` = `max_hum` repeated (45 %)

**`ebe0ccbc` — history stream** (read/notify): after setting `ebe0ccba`, enable
notifications here; the device streams stored records back, each one in the same
14-byte layout as `ebe0ccbb`:

```
per record: struct '<IIhBhB' = (idx, ts, max_temp_x100, max_hum, min_temp_x100, min_hum)
```
(h4/lywsd02 stores `[ts, min_temp, min_hum, max_temp, max_hum]` keyed by `idx`.)

### `ebe0ccc3` — display-refresh settings

6 bytes = 3 × `(enable, value)` byte pairs:

- `max_acc`: partial refreshes before a forced full refresh.
- `ext_refresh_one_hour`: full refresh every 60/value minutes (checked at second 1 of the minute).
- `min_update`: measurement period in seconds, default 6; this is the ~6 s
  cadence of the live `ebe0ccc1` notify.

Live units read `00ff00ff00ff`: all three pairs disabled, so the defaults apply. The comfort-face
thresholds are not configurable here: they are hard-coded (19.00 ≤ T < 27.10 °C, 20 ≤ RH ≤ 85).
The LYWSD03MMC "comfort range" layout that earlier notes assumed does not apply to this device.

### Commands & unconfirmed characteristics

| Char | Role | Notes |
|---|---|---|
| `ebe0ccc8` | **Disconnect** command (write) | first byte `88` ends the connection; any other value does nothing (stock code) |
| `ebe0ccc2` | write / (read+wwr on live unit), `9b` | history packet size: 1–2 B clamped to 23..247; the stream sends (v−3)/14 records per notify; reset to 23 on connect |
| `ebe0ccd2` | read/write, `0a` + 10 ASCII digits | device-specific id/token blob; unconfirmed |
| `ebe0ccd3` | read/write, `00` | unconfirmed |
| `ebe0ccd4` | **Factory reset** (write) | **Don't write to it.** The single byte `01` erases the settings, the bond list and the whole history, sets the zone to UTC+8 and restarts the clock. Stock obeys only a client that has logged in through the Mi service or is bonded (stock code) |

The LYWSD03MMC has a *clear data* command `ebe0ccd1`. This clock doesn't: the UUID is not in its
stock image (`1.1.2_0097`).

## Xiaomi MIBLE auth service (`0xfe95`)

The Mi "secure pairing" service (`MIBLE_SERVER_FSM` in firmware). Characteristics
carry the token / beaconkey / DID handshake:

| Char | Handle | Props | Sample |
|---|---|---|---|
| `0x0001` | 95 | write / notify | (auth, read not permitted) |
| `0x0002` | 98 | read | `5B-04` |
| `0x0004` | 100 | read | 10 bytes, device-specific |
| `0x0005` | 102 | write / notify | (read not permitted) |
| `0x0010` | 105 | write | (read not permitted) |
| `0x0013` | 107 | read / write | 20-byte token blob |
| `0x0014` | 109 | read | 12-byte beaconkey/DID blob |

Home Assistant's Xiaomi BLE pairs through this; no cloud bindkey is required for
this model. Mi Home's firmware OTA is also brokered here before data moves over
SUOTA.

## SUOTA service (`0xfef5`) — present

Firmware-upload service exposed by stock firmware. How the uploader uses these characteristics is in
[`tools/ble/README.md`](../tools/ble/README.md#suota_uploadpy--suota-firmware-uploader), how to install
our firmware in [`install.md`](install.md). Quick facts from the live device:

| Char | Handle | Meaning | Sample |
|---|---|---|---|
| `8082caa8` | 26 | MEM_DEV (target memory select) | write |
| `724249f0` | 28 | GPIO map (SPI pins) | write |
| `6c53db25` | 30 | MEM_INFO | read |
| `9d84b9a3` | 32 | PATCH_LEN (block size) | write |
| `457871e8` | 34 | PATCH_DATA (image block sink) | write |
| `5f78df94` | 36 | SERV_STATUS (ack/notify) | `00` |
| `64b4e8b5` | 39 | SUOTA protocol version | `0d` → v1.3 |
| `42c3dfdd` | 41 | largest PATCH_DATA write | `f400` → 244 bytes |
| `b7de1eea` | 43 | ATT MTU | `f700` → 247 |

## Vendor services

**`2b43ccc0-2506-415c-a16c-e4cc5f52ef78`** — 6 characteristics `2b43ccc1`…`2b43ccc6`
(handles 46–58). Only `2b43ccc1` is readable (`FE-FE-FE-FE-FE-FE`); the rest are
read-not-permitted. `2b43ccc2` and `2b43ccc3` draw an overlay on the screen, see below; the
role of the others is unconfirmed.

### Verified live (2026-12-18, stock 1.1.2_0097, no Mi Home auth)

**Countdown / stopwatch overlay: `2b43ccc2` (stock att idx 0x04), write + notify.**
- Write 6 bytes `[mode, enable, M10, M1, S10, S1]`. `mode=1` counts down, `mode=0` counts up (a stopwatch that stops at the limit). `enable=1` starts; any other value clears. Digits must be < 60.
  - Example: `01 01 00 01 03 00` = countdown from 01:30.
- After enabling the CCCD, the device notifies 2 bytes `[MM, SS]` once per second.
- The screen switches to a **full-screen MM:SS**: clock, T and RH are hidden, and the BLE (link) icon is on.
- The e-ink redraws about **every 2 s**; the notifications still arrive every second.
- At 00:00 it shows the happy face `( ^ _ ^ )`.
- Clearing the overlay, or disconnecting, restores the normal screen.
- Tool: `tools/ble/stock_countdown.py`.

The 13-byte **custom overlay frame** (digits, icons, face) is reached only via `2b43ccc3`,
and only after a Mi Home login. It was not tested.

**Read without auth** (tool: `tools/ble/stock_read.py`):

| Char | Value seen | Meaning |
|---|---|---|
| `ebe0ccb7` | `22c5256b 00` | u32 epoch + i8 tz hours (here local time with tz 0, as written by a host) |
| `ebe0ccbe` | `ff` | units: `ff` = °C, `01` = °F |
| `ebe0ccc4` | `64` | battery 100 % |
| `ebe0ccc3` | `00ff00ff00ff` | **not a comfort range.** Three `(enable, value)` byte pairs, all disabled here. They are display-refresh settings: `max_acc`, `ext_refresh_one_hour`, `min_update` (see the `ebe0ccc3` section above). |
| `ebe0ccc2` | empty | (1–2 B, written value clamped to 0x17..0xF7) |
| `ebe0ccb9` | `24000000 25000000` | history: newest idx 36, 37 records |
| `ebe0ccbb` | 16 B | record at the read cursor (oldest at connect); stream layout except that the last byte repeats RHmax; 2 trailing bytes uninitialised |

- **`ebe0ccc1` live notify:** about every 6 s, 3 bytes `i16 T×100, u8 RH`. Example: `66082d` = 21.50 °C, 45 %.
- **`ebe0ccbc` history stream:** subscribing to the notify dumps every stored record immediately. Records are 14 bytes: `u32 idx, u32 ts, i16 Tmax×100, u8 RHmax, i16 Tmin×100, u8 RHmin`. There is one record per hour, with timestamps on the hour. Example: idx 11, 11:00, max 21.50 °C / 45 %, min 20.00 °C / 40 %.

**`fafafa00-fafa-fafa-fafa-fafafafafafa`** — single characteristic
`fafafa01-…` (handle 92), read value `00`. A factory test function: **don't write to it**, a write can erase the stored history. The tools here refuse to.

## Sources

- Live GATT dump of this project's device (`fw 1.1.2_0097`, `hw F2_WF`).
- pvvx LYWSD02 UUID dump — <https://pvvx.github.io/LYWSD02/uuid.txt>
- h4/lywsd02 Python library — <https://github.com/h4/lywsd02>
  (`lywsd02/client.py`: struct formats for time, sensor, battery, units, history).
- h4 LYWSD02 GATT gist — <https://gist.github.com/h4/485c733aff816db5ccce5028819d534a>
- qwandor Xiaomi BLE (LYWSD03MMC) GATT dump with 0x2901 descriptor labels —
  <https://gist.github.com/qwandor/39f97d84854e0f1fcdae00b8a130c0f3>
- ESPHome `xiaomi_lywsd02` component (advertisement-based; no GATT) —
  <https://github.com/esphome/esphome/tree/dev/esphome/components/xiaomi_lywsd02>
- Gadgetbridge Mijia LYWSD02 notes (comfort-level configuration over BLE) —
  <https://gadgetbridge.org/gadgets/thermometers/xiaomi/>
