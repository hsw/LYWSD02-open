#!/usr/bin/env python3
"""Set the clock to this computer's time and time zone.

    uv run --with bleak python -I tools/ble/restore_time.py --address <MAC|uuid>

The clock keeps UTC and a time zone in whole hours. In a zone that is not a whole number of
hours from UTC, or outside -12..+14, it gets the local time as if it were UTC, with zone 0: the
display is right, but tools that read the clock then see a wrong UTC time. The clock knows no
summer time: run this again after a change.

Exit codes: 0 done, 1 clock not found.
"""
import argparse
import asyncio
import calendar
import struct
from datetime import datetime
from typing import Optional, Tuple

from bleak import BleakClient, BleakScanner

CLOCK_UUID = "ebe0ccb7-7a0a-4b0c-8a1a-6ff2997da3a6"
TZ_MIN, TZ_MAX = -12, 14        # what the open firmware accepts: app_tz_valid()


def clock_time(now: datetime) -> Tuple[int, Optional[int]]:
    """``now`` (with a time zone) as the clock can keep it: UTC and the zone in hours, or, where the
    zone does not fit, the local time as if it were UTC and None."""
    hours, rest = divmod(int(now.utcoffset().total_seconds()), 3600)
    if rest or not TZ_MIN <= hours <= TZ_MAX:
        return calendar.timegm(now.timetuple()), None
    return calendar.timegm(now.utctimetuple()), hours


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--address", required=True, help="MAC, or the CoreBluetooth UUID on macOS")
    a = ap.parse_args()
    # returns as soon as it is seen; 30 s covers several 5 s advert intervals
    dev = await BleakScanner.find_device_by_address(a.address, timeout=30.0)
    if not dev:
        print("NOT FOUND")
        return 1
    async with BleakClient(dev, timeout=30.0) as c:
        now = datetime.now().astimezone()
        epoch, zone = clock_time(now)
        await c.write_gatt_char(CLOCK_UUID, struct.pack("<Ib", epoch, zone or 0), response=True)
        print(f"set to {now:%H:%M:%S}, "
              + ("time zone +0 h (local time written as UTC)" if zone is None else f"time zone {zone:+d} h"))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
