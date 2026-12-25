#!/usr/bin/env python3
"""Export the stock LYWSD02 hourly history (min/max T and RH) over BLE.

Writes are RAM-only: the history read cursor (ebe0ccba) and the notify packet size
(ebe0ccc2, reset to 23 by stock on every connect). Nothing in flash is changed.

    uv run --with bleak python -I tools/ble/stock_history.py --address <MAC|uuid> [--out DIR]

Output: <out>/history-<UTC timestamp>.csv and .json (raw records, newest index and count).
"""
import argparse, asyncio, csv, json, os, struct, time
from datetime import datetime, timezone
from bleak import BleakClient, BleakScanner

U = "ebe0cc{}-7a0a-4b0c-8a1a-6ff2997da3a6".format
CNT, CUR, STREAM, PKT = U("b9"), U("ba"), U("bc"), U("c2")
REC = struct.Struct("<IIhBhB")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", required=True, help="MAC, or the CoreBluetooth UUID on macOS")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "..", "..", "dumps"))
    ap.add_argument("--start", type=int, default=0, help="first record index (default 0)")
    ap.add_argument("--idle", type=float, default=4.0, help="stop after this many quiet seconds")
    a = ap.parse_args()

    dev = await BleakScanner.find_device_by_address(a.address, timeout=30)
    if dev is None:
        raise SystemExit("device not found")
    recs, raw, last = {}, [], [time.monotonic()]

    def on_notify(_, data: bytearray):
        raw.append(bytes(data).hex())
        last[0] = time.monotonic()
        for i in range(0, len(data) - REC.size + 1, REC.size):
            idx, ts, tmax, hmax, tmin, hmin = REC.unpack_from(data, i)
            recs[idx] = (ts, tmax / 100, hmax, tmin / 100, hmin)

    async with BleakClient(dev, timeout=30) as c:
        newest, count = struct.unpack("<II", await c.read_gatt_char(CNT))
        print(f"history: newest index={newest}, count={count}")
        try:
            await c.write_gatt_char(PKT, bytes([247]), response=True)
        except Exception as e:  # optional speed-up only
            print("packet size not set:", e)
        await c.write_gatt_char(CUR, struct.pack("<I", a.start), response=True)
        await c.start_notify(STREAM, on_notify)
        last[0] = time.monotonic()
        while time.monotonic() - last[0] < a.idle:
            await asyncio.sleep(0.5)
        await c.stop_notify(STREAM)

    os.makedirs(a.out, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(a.out, f"history-{stamp}")
    with open(base + ".csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["idx", "ts_unix", "time_utc", "t_max_c", "rh_max", "t_min_c", "rh_min"])
        for idx in sorted(recs):
            ts, tmax, hmax, tmin, hmin = recs[idx]
            w.writerow([idx, ts, datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                        tmax, hmax, tmin, hmin])
    with open(base + ".json", "w") as f:
        json.dump({"address": a.address, "counters": [newest, count], "start": a.start,
                   "notifications": raw}, f, indent=1)
    if recs:
        lo, hi = min(recs), max(recs)
        t0 = datetime.fromtimestamp(recs[lo][0], timezone.utc)
        t1 = datetime.fromtimestamp(recs[hi][0], timezone.utc)
        print(f"{len(recs)} records, idx {lo}..{hi}, {t0:%Y-%m-%d %H:%M} .. {t1:%Y-%m-%d %H:%M} UTC")
        missing = sorted(set(range(lo, hi + 1)) - set(recs))
        if missing:
            print(f"missing indices: {missing[:20]}{' ...' if len(missing) > 20 else ''}")
    else:
        print("no records received")
    print("saved", os.path.relpath(base + ".csv"), "and .json")


asyncio.run(main())
