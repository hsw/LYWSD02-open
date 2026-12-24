#!/usr/bin/env python3
"""Passive BLE power monitor: speak when the clock's adverts stop (= no power) or resume.

    uv run --with bleak python -I tools/ble/power_watch.py --address <CoreBluetooth id> [--gap 15]
Read-only: scans, never connects. The default gap of 15 s allows for the 5 s advert interval of the
FULL image (a missed advert or two is common on macOS); pass --gap 4 for stock (1 s) or MINIMAL (1.5 s).
"""
import argparse, asyncio, subprocess, time
from bleak import BleakScanner

_proc = None


def say(text):
    global _proc
    if _proc and _proc.poll() is None:
        _proc.terminate()
    _proc = subprocess.Popen(["say", text])
    print(time.strftime("%H:%M:%S"), "[say]", text, flush=True)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", required=True)
    ap.add_argument("--gap", type=float, default=15.0, help="seconds without adverts = no power")
    ap.add_argument("--minutes", type=float, default=60)
    a = ap.parse_args()
    last = [0.0]
    want = a.address.upper()

    def cb(dev, adv):
        if dev.address.upper() == want:
            last[0] = time.time()

    sc = BleakScanner(cb)
    await sc.start()
    powered = None
    t_end = time.time() + a.minutes * 60
    t0 = time.time()
    while time.time() < t_end:
        await asyncio.sleep(0.5)
        now = time.time()
        if now - t0 < a.gap:
            continue
        up = (now - last[0]) < a.gap
        if up != powered:
            say("clock power is on" if up else "no clock power")
            powered = up
    await sc.stop()

asyncio.run(main())
