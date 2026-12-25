"""Tests of what the small scripts print. No BLE: bleak is replaced by a fake.

Run:  uv run --with bleak --with pytest python -I -m pytest -q test_scripts.py
"""
import csv
import json
import os
import runpy
import struct
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python -I drops the script directory

import pytest  # noqa: E402

import stock_read  # noqa: E402


def test_stock_read_labels():
    """As in docs/ble-api.md."""
    names = dict(stock_read.READS)
    assert "comfort" not in " ".join(names.values())
    assert stock_read.decode("b9", bytes.fromhex("1f00000020000000")) == "newest index=31, count=32"
    assert stock_read.decode("c3", bytes.fromhex("00ff00ff00ff")) == \
        "max_acc off, ext_refresh_one_hour off, min_update off"
    assert stock_read.decode("c3", bytes.fromhex("010501020106")) == \
        "max_acc 5, ext_refresh_one_hour 2, min_update 6"
    assert stock_read.decode("c3", bytes(5)) == ""              # too short: only the raw value is printed
    assert stock_read.decode("b9", bytes(7)).startswith("decode error")


def test_stock_history(monkeypatch, capsys, tmp_path):
    """The two counters and the records, on the screen and in the files."""
    records = [(30, 1700000000, 2150, 45, 2010, 40), (31, 1700003600, -150, 80, -320, 70)]

    class Client:
        def __init__(self, dev, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def read_gatt_char(self, uuid):
            assert uuid.startswith("ebe0ccb9")
            return struct.pack("<II", 31, 32)

        async def write_gatt_char(self, uuid, data, response):
            assert uuid[:8] in ("ebe0ccc2", "ebe0ccba"), "only the packet size and the read cursor"

        async def start_notify(self, uuid, callback):
            callback(uuid, bytearray(b"".join(struct.pack("<IIhBhB", *r) for r in records)))

        async def stop_notify(self, uuid):
            pass

    class Scanner:
        @staticmethod
        async def find_device_by_address(address, timeout):
            return address
    monkeypatch.setitem(sys.modules, "bleak", types.SimpleNamespace(BleakScanner=Scanner, BleakClient=Client))
    monkeypatch.setattr(sys, "argv", ["stock_history.py", "--address", "X", "--out", str(tmp_path), "--idle", "0"])
    runpy.run_path(os.path.join(HERE, "stock_history.py"), run_name="__main__")
    out = capsys.readouterr().out
    assert "newest index=31, count=32" in out and "2 records, idx 30..31" in out
    table, raw = sorted(tmp_path.iterdir())
    assert json.loads(raw.read_text())["counters"] == [31, 32]
    with open(table, newline="") as f:
        rows = list(csv.DictReader(f))
    assert [(r["idx"], r["t_max_c"], r["rh_max"], r["t_min_c"], r["rh_min"]) for r in rows] == [
        ("30", "21.5", "45", "20.1", "40"), ("31", "-1.5", "80", "-3.2", "70")]


@pytest.mark.parametrize("script,args", [("disp_test.py", ["12", "34"]), ("suota_probe.py", [])])
def test_no_control_characters_in_the_advertised_name(monkeypatch, capsys, script, args):
    class Scanner:
        @staticmethod
        async def find_device_by_address(address, timeout):
            return types.SimpleNamespace(name="LYWSD02\x1b[2J\x9b", address=address)

    def client(dev, timeout):
        raise ConnectionError("far enough")
    monkeypatch.setitem(sys.modules, "bleak", types.SimpleNamespace(BleakScanner=Scanner, BleakClient=client))
    monkeypatch.setattr(sys, "argv", [script, "--address", "X", *args])
    with pytest.raises(ConnectionError, match="far enough"):
        runpy.run_path(os.path.join(HERE, script), run_name="__main__")
    out = capsys.readouterr().out
    assert "LYWSD02" in out and "\x1b" not in out and "\x9b" not in out
