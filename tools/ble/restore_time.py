import argparse, struct, asyncio, calendar
from datetime import datetime
from bleak import BleakScanner, BleakClient
CLK="ebe0ccb7-7a0a-4b0c-8a1a-6ff2997da3a6"
async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", required=True, help="MAC, or the CoreBluetooth UUID on macOS")
    a = ap.parse_args()
    # returns as soon as it is seen; 30 s covers several 5 s advert intervals
    dev=await BleakScanner.find_device_by_address(a.address, timeout=30.0)
    if not dev: print("NOT FOUND"); return
    async with BleakClient(dev, timeout=30.0) as c:
        # write local wall-clock as "fake UTC" epoch + tz=0 so the panel shows local time
        local=datetime.now()
        fake=calendar.timegm(local.timetuple())
        await c.write_gatt_char(CLK, struct.pack("<ib", fake, 0), response=True)
        print("restored to local", local.strftime("%H:%M:%S"))
asyncio.run(main())
