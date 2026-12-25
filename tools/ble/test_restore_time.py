"""Unit tests for restore_time.py. No BLE: the scanner and the client are fakes.

Run:  uv run --with bleak --with pytest python -I -m pytest -q test_restore_time.py
"""
import asyncio
import os
import struct
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python -I drops the script directory

import pytest  # noqa: E402

import restore_time as T  # noqa: E402

UTC = 1782907200                        # 2026-07-01 12:00:00 UTC


def at(hours, epoch=UTC):
    return datetime.fromtimestamp(epoch, timezone(timedelta(hours=hours)))


@pytest.mark.parametrize("hours", [0, 1, 3, 14, -1, -5, -12])
def test_whole_hours_are_utc_and_zone(hours):
    assert T.clock_time(at(hours)) == (UTC, hours)


@pytest.mark.parametrize("hours", [5.5, 5.75, -3.5, -0.5, 15, -13, 14.5])
def test_other_zones_are_local_time_with_zone_0(hours):
    """What the clock shows is its time plus its zone: right, though its UTC time is not."""
    assert T.clock_time(at(hours)) == (UTC + int(hours * 3600), None)


@pytest.mark.parametrize("zone,change,before", [
    ("Europe/Berlin", datetime(2026, 3, 29, 1, tzinfo=timezone.utc), 1),
    ("America/New_York", datetime(2026, 3, 8, 7, tzinfo=timezone.utc), -5),
])
def test_change_to_summer_time(zone, change, before):
    try:
        rules = ZoneInfo(zone)
    except ZoneInfoNotFoundError:
        pytest.skip("no time zone database (Windows)")
    epoch = int(change.timestamp())
    for t, tz in ((epoch - 1, before), (epoch, before + 1)):
        assert T.clock_time(datetime.fromtimestamp(t, rules)) == (t, tz)


class Clock:
    """BleakClient, and the scanner that finds it."""
    writes = []
    found = True

    def __init__(self, dev, timeout):
        pass

    @classmethod
    async def find_device_by_address(cls, address, timeout):
        return cls.found and address

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def write_gatt_char(self, uuid, data, response):
        self.writes.append((uuid, bytes(data), response))


@pytest.fixture
def ble(monkeypatch):
    monkeypatch.setattr(T, "BleakClient", Clock)
    monkeypatch.setattr(T, "BleakScanner", Clock)
    monkeypatch.setattr(Clock, "writes", [])
    monkeypatch.setattr(sys, "argv", ["restore_time.py", "--address", "X"])


@pytest.fixture
def host_zone(monkeypatch):
    """Sets the time zone of this process."""
    if not hasattr(time, "tzset"):
        pytest.skip("the time zone of a process cannot be set here (Windows)")
    with monkeypatch.context() as m:
        def set_zone(zone):
            m.setenv("TZ", zone)
            time.tzset()
        yield set_zone
    time.tzset()


@pytest.mark.parametrize("zone,hours,shift", [
    ("Asia/Tokyo", 9, 0), ("America/Phoenix", -7, 0), ("UTC", 0, 0),
    ("Asia/Kolkata", 0, 19800),                         # 5:30: the local time as UTC
])
def test_main_writes_this_computers_time(ble, host_zone, capsys, zone, hours, shift):
    host_zone(zone)
    assert asyncio.run(T.main()) == 0
    (uuid, data, response), = Clock.writes
    epoch, tz = struct.unpack("<Ib", data)
    assert uuid == "ebe0ccb7-7a0a-4b0c-8a1a-6ff2997da3a6" and response
    assert abs(epoch - shift - time.time()) < 5 and tz == hours
    out = capsys.readouterr().out
    assert "set to" in out and f"time zone {hours:+d} h" in out
    assert ("local time written as UTC" in out) == bool(shift)


def test_main_clock_not_found(ble, monkeypatch, capsys):
    monkeypatch.setattr(Clock, "found", False)
    assert asyncio.run(T.main()) == 1
    assert "NOT FOUND" in capsys.readouterr().out and Clock.writes == []
