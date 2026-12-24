#!/usr/bin/env python3
"""Hardware test: does the device boot after a SW reset with the SPI flash in deep power-down?

Sequence (no image data is sent, nothing is erased or programmed):
  MEM_DEV = 0x13000000 (select SPI flash, bank 'any')  -> expect IMG_STARTED 0x10
  MEM_DEV = 0xFF000000 (SERVICE_EXIT: SDK/stock puts the flash into deep power-down)
  MEM_DEV = 0xFD000000 (REBOOT -> platform_reset)
Then passively watch for adverts. If the device re-appears, the boot ROM / bootloader wakes the
flash (0xAB) itself. If not, a battery pull is needed (flash content untouched).

  uv run --with bleak python -I suota_dpd_reboot_test.py --watch 120
"""
import argparse, asyncio, struct, time
from bleak import BleakClient, BleakScanner
import os, sys; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import suota_proto as P

async def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--name", default="LYWSD02"); ap.add_argument("--watch", type=float, default=120)
    a = ap.parse_args()
    dev = None
    for _ in range(5):
        dev = await BleakScanner.find_device_by_filter(lambda d, adv: a.name in (adv.local_name or d.name or ""), timeout=30)
        if dev: break
    if not dev: print("device not found"); return 2
    addr = dev.address
    st = asyncio.Queue()
    async with BleakClient(dev, timeout=30) as c:
        print(f"[{time.strftime('%H:%M:%S')}] connected {addr}")
        await c.start_notify(P.CHAR_UUIDS["SERV_STATUS"], lambda _, d: st.put_nowait(d[0]))
        await c.write_gatt_char(P.CHAR_UUIDS["MEM_DEV"], struct.pack("<I", 0x13000000), response=True)
        s = await asyncio.wait_for(st.get(), 10)
        print(f"MEM_DEV 0x13000000 -> status 0x{s:02x}")
        if s != 0x10:
            print("unexpected status, aborting with SERVICE_EXIT only")
            await c.write_gatt_char(P.CHAR_UUIDS["MEM_DEV"], struct.pack("<I", 0xFF000000), response=True)
            return 1
        await c.write_gatt_char(P.CHAR_UUIDS["MEM_DEV"], struct.pack("<I", 0xFF000000), response=True)
        print(f"[{time.strftime('%H:%M:%S')}] SERVICE_EXIT sent (flash -> deep power-down)")
        await asyncio.sleep(1.0)
        try:
            await c.write_gatt_char(P.CHAR_UUIDS["MEM_DEV"], struct.pack("<I", 0xFD000000), response=False)
        except Exception as e:
            print("reboot write:", e)
        t0 = time.time(); print(f"[{time.strftime('%H:%M:%S')}] REBOOT sent")
    seen = None
    def cb(d, adv):
        nonlocal seen
        if d.address == addr and seen is None and time.time() - t0 > 2:
            seen = time.time() - t0
    sc = BleakScanner(cb); await sc.start()
    while seen is None and time.time() - t0 < a.watch:
        await asyncio.sleep(0.5)
    await sc.stop()
    if seen is not None:
        print(f"RESULT: device advertising again {seen:.1f} s after REBOOT -> ROM/bootloader wakes the flash")
        return 0
    print(f"RESULT: no adverts for {a.watch:.0f} s -> device did NOT come back (battery pull needed)")
    return 3

raise SystemExit(asyncio.run(main()))
