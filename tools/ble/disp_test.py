import argparse, struct, asyncio, time
from datetime import datetime, timezone
from bleak import BleakScanner, BleakClient

CLK = "ebe0ccb7-7a0a-4b0c-8a1a-6ff2997da3a6"   # time char: uint32 LE epoch + int8 tz
TH  = "ebe0ccc1-7a0a-4b0c-8a1a-6ff2997da3a6"   # temp/humidity notify (int16 0.01 C, uint8 %)

def epoch_for(hh, mm, ss=0):
    now = datetime.now(timezone.utc).replace(hour=hh, minute=mm, second=ss, microsecond=0)
    return int(now.timestamp())

async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", required=True, help="MAC, or the CoreBluetooth UUID on macOS")
    ap.add_argument("hh", type=int)
    ap.add_argument("mm", type=int)
    a = ap.parse_args()
    hh, mm = a.hh, a.mm
    # returns as soon as it is seen; 30 s covers several 5 s advert intervals
    dev = await BleakScanner.find_device_by_address(a.address, timeout=30.0)
    if not dev:
        print("NOT FOUND within 30 s"); return
    print("found:", repr(dev.name), dev.address)
    async with BleakClient(dev, timeout=30.0) as c:
        print("connected:", c.is_connected)
        payload = struct.pack("<ib", epoch_for(hh, mm), 0)
        await c.write_gatt_char(CLK, payload, response=True)
        print(f"wrote time {hh:02d}:{mm:02d}:00  (tz=0)  bytes={payload.hex()}")
        # read current temp/humidity for reference (best effort)
        try:
            got = {}
            def cb(_, data): got['d']=bytes(data)
            await c.start_notify(TH, cb); await asyncio.sleep(4.0); await c.stop_notify(TH)
            if 'd' in got:
                b=got['d']; t=struct.unpack('<h', b[0:2])[0]/100.0; h=b[2]
                print(f"sensor now: temp={t:.1f}C  hum={h}%  raw={b.hex()}")
        except Exception as e:
            print("temp/hum read skipped:", e)
        print("DONE — look at the panel now.")

asyncio.run(main())
