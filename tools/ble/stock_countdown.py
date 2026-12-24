#!/usr/bin/env python3
"""Stock LYWSD02 firmware: countdown / stopwatch overlay over BLE (no Mi Home auth needed).

Characteristic 2b43ccc2-2506-415c-a16c-e4cc5f52ef78 (stock att idx 0x04, write + notify).
Write 6 bytes: [mode, enable, m_tens, m_ones, s_tens, s_ones]
  mode != 0 -> countdown (shows remaining), mode == 0 -> stopwatch (shows elapsed, stops at limit)
  enable == 1 -> start; anything else -> clear
The overlay is only shown while connected (the firmware clears it when the link drops).

  uv run --with bleak python -I stock_countdown.py --mode down --mm 1 --ss 30 --hold 100
"""
import argparse, asyncio, time
from bleak import BleakClient, BleakScanner

CHR = "2b43ccc2-2506-415c-a16c-e4cc5f52ef78"

def payload(mode, mm, ss, enable=True):
    assert 0 <= mm < 60 and 0 <= ss < 60
    return bytes([1 if mode == "down" else 0, 1 if enable else 0, mm // 10, mm % 10, ss // 10, ss % 10])

async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="LYWSD02")
    ap.add_argument("--mode", choices=["down", "up"], default="down")
    ap.add_argument("--mm", type=int, default=1)
    ap.add_argument("--ss", type=int, default=30)
    ap.add_argument("--hold", type=float, default=100, help="seconds to stay connected")
    a = ap.parse_args()
    dev = None
    for _ in range(5):
        dev = await BleakScanner.find_device_by_filter(lambda d, adv: a.name in (adv.local_name or d.name or ""), timeout=30)
        if dev: break
    if not dev:
        print("device not found"); return
    async with BleakClient(dev, timeout=30) as c:
        print("connected", dev.address)
        def ntf(_, data): print(f"[{time.strftime('%H:%M:%S')}] notify {data.hex()}  -> {data[0]:02d}:{data[1]:02d}" if len(data) >= 2 else data.hex(), flush=True)
        try:
            await c.start_notify(CHR, ntf)
        except Exception as e:
            print("notify not enabled:", e)
        p = payload(a.mode, a.mm, a.ss)
        print("write", p.hex())
        await c.write_gatt_char(CHR, p, response=True)
        t_end = time.time() + a.hold
        while time.time() < t_end and c.is_connected:
            await asyncio.sleep(1)
        if c.is_connected:
            await c.write_gatt_char(CHR, bytes([0, 0, 0, 0, 0, 0]), response=True)
            print("cleared")
    print("disconnected")

asyncio.run(main())
