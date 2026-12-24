#!/usr/bin/env python3
"""Passive BLE advertisement watcher (read-only: scans, never connects).

Prints a line whenever adverts from the target appear/disappear, to check e.g. whether pulling
the main batteries really powers the MCU down.

  uv run --with bleak python -I adv_watch.py [--name LYWSD02] [--gap 15] [--duration 300]
"""
import argparse, asyncio, time
from bleak import BleakScanner

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="LYWSD02", help="substring of the local name to match")
    ap.add_argument("--svc", default="fe95", help="also match service-data UUID containing this")
    ap.add_argument("--gap", type=float, default=15.0,
                    help="seconds without adverts = 'gone' (our FULL image advertises every 5 s)")
    ap.add_argument("--duration", type=float, default=300.0)
    a = ap.parse_args()
    state = {"last": None, "gone": True, "n": 0, "t0": time.time()}

    def cb(dev, adv):
        name = adv.local_name or dev.name or ""
        sd = " ".join(adv.service_data.keys())
        if a.name.lower() in name.lower() or (a.svc and a.svc in sd.lower()):
            now = time.time()
            if state["gone"]:
                print(f"[{time.strftime('%H:%M:%S')}] SEEN  {name!r} rssi={adv.rssi} svc={sd}", flush=True)
                state["gone"] = False
            state["last"] = now
            state["n"] += 1

    async def run():
        async with BleakScanner(cb):
            end = time.time() + a.duration
            while time.time() < end:
                await asyncio.sleep(0.5)
                if not state["gone"] and state["last"] and time.time() - state["last"] > a.gap:
                    print(f"[{time.strftime('%H:%M:%S')}] GONE  (no adverts for {a.gap:.0f}s)", flush=True)
                    state["gone"] = True
        print(f"done, {state['n']} adverts seen")
    asyncio.run(run())

if __name__ == "__main__":
    main()
