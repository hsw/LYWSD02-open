#!/usr/bin/env python3
"""Read-only dump of the stock LYWSD02 GATT values that need no Mi Home auth.

Reads clock, units, battery, display-refresh settings, history packet size, newest history index
and count and one history record (docs/ble-api.md), then listens to live T/RH (ebe0ccc1) and the
history stream (ebe0ccbc) for --listen seconds. Writes nothing.

  uv run --with bleak python -I tools/ble/stock_read.py --listen 15
"""
import argparse, asyncio, struct, time
from datetime import datetime, timezone
from bleak import BleakClient, BleakScanner

U = lambda s: f"ebe0cc{s}-7a0a-4b0c-8a1a-6ff2997da3a6"
READS = [("b7", "clock"), ("be", "units"), ("c4", "battery %"), ("c3", "refresh settings"),
         ("c2", "history packet size"), ("b9", "history index, count"), ("bb", "history record")]
REFRESH = ("max_acc", "ext_refresh_one_hour", "min_update")   # of c3, each enable + value

def decode(k, v):
    try:
        if k == "b7":
            ts = struct.unpack_from("<I", v)[0]; tz = struct.unpack_from("<b", v, 4)[0] if len(v) > 4 else None
            return f"{datetime.fromtimestamp(ts, timezone.utc):%Y-%m-%d %H:%M:%S} UTC, tz={tz}"
        if k == "be": return {0x01: "°F", 0xFF: "°C"}.get(v[0], hex(v[0]))
        if k == "c4": return f"{v[0]} %"
        if k == "b9":
            newest, count = struct.unpack_from("<II", v); return f"newest index={newest}, count={count}"
        if k == "c3" and len(v) >= 6:
            return ", ".join(f"{name} {v[2 * i + 1] if v[2 * i] else 'off'}" for i, name in enumerate(REFRESH))
    except Exception as e:
        return f"decode error {e}"
    return ""

async def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--name", default="LYWSD02"); ap.add_argument("--listen", type=float, default=15)
    a = ap.parse_args()
    dev = None
    for _ in range(5):
        dev = await BleakScanner.find_device_by_filter(lambda d, adv: a.name in (adv.local_name or d.name or ""), timeout=30)
        if dev: break
    if not dev: print("device not found"); return
    async with BleakClient(dev, timeout=30) as c:
        print("connected", dev.address)
        for k, name in READS:
            try:
                v = await c.read_gatt_char(U(k)); print(f"{name:22} {U(k)[:8]} len={len(v):2} {v.hex():32} {decode(k, v)}")
            except Exception as e:
                print(f"{name:22} {U(k)[:8]} read failed: {e}")
        def on(tag):
            def f(_, d):
                extra = ""
                if tag == "live" and len(d) >= 3:
                    extra = f"T={struct.unpack_from('<h', d)[0]/100:.2f} °C RH={d[2]} %"
                print(f"[{time.strftime('%H:%M:%S')}] {tag} {d.hex()} {extra}", flush=True)
            return f
        for k, tag in (("c1", "live"), ("bc", "history")):
            try: await c.start_notify(U(k), on(tag))
            except Exception as e: print(tag, "notify failed:", e)
        await asyncio.sleep(a.listen)
    print("disconnected")

if __name__ == "__main__":
    asyncio.run(main())
