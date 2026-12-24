"""Unit tests for dump.py. No BLE is ever touched: a fake device implements the dump protocol.

Run:  uv run --with bleak --with pytest python -I -m pytest -q test_dump.py
"""
import asyncio
import contextlib
import hashlib
import json
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pytest  # noqa: E402

import dump as D  # noqa: E402
import suota_proto as P  # noqa: E402
import suota_upload as U  # noqa: E402


def pattern(n, seed=1):
    return bytes(((i * 31 + seed * 7 + (i >> 8)) & 0xFF) for i in range(n))


REGS = [(0x50003200, 0x35), (0x50003201, 0x38), (0x50003202, 0x35), (0x50003203, 0x00),
        (0x50003204, 0x41), (0x50000014, 0x00A3), (0x5000ABCD, 0x1234)]
REGS_BYTES = b"".join(struct.pack("<IH", a, v) for a, v in REGS)


class ATTError(Exception):
    pass


class FakeDumpDevice(U.Transport):
    """Backed by byte arrays; mirrors the firmware's DUMP_REQ / DUMP_DATA behaviour."""

    def __init__(self, regions=None, mtu=247, vendor=True, drop=(), swap=(), read_exc=0, busy=0,
                 status5=0, disconnect_after=None, junk=0):
        self.regions = regions if regions is not None else {
            0: pattern(0x80000, 1), 1: pattern(0x20000, 2), 2: pattern(0x10000, 3), 3: REGS_BYTES}
        self.mtu = mtu
        self.vendor = vendor
        self.drop = set(drop)  # global chunk numbers (1-based) that are lost once
        self.swap = set(swap)  # chunk numbers delivered after their successor
        self.read_exc = read_exc  # transient exceptions on read (link stays up)
        self.busy = busy  # first N requests answer status 4
        self.status5 = status5  # next N requests answer status 5
        self.disconnect_after = disconnect_after  # drop the link after N chunks sent
        self.junk = junk  # first N notifications are a garbage 3-byte value
        self.connected = True
        self.cb = None
        self.notify_on = False
        self.value = bytes([D.ST_NO_REQUEST, 0, 0, 0, 0])
        self.requests = []
        self.sent = 0
        self.task = None
        self.reads = 0

    @property
    def max_data(self):
        return min(self.mtu - 3, 240) - 5

    # transport api
    def has_service(self, uuid):
        return uuid != P.VENDOR_SERVICE_UUID or self.vendor

    def link_mtu(self):
        return self.mtu

    def is_connected(self):
        return self.connected

    async def start_notify(self, uuid, cb):
        assert uuid == D.DUMP_DATA_UUID
        self.cb, self.notify_on = cb, True

    async def stop_notify(self, uuid):
        self.notify_on = False

    async def read(self, uuid):
        assert uuid == D.DUMP_DATA_UUID
        if not self.connected:
            raise ConnectionError("not connected")
        self.reads += 1
        if self.read_exc:
            self.read_exc -= 1
            raise RuntimeError("GATT read failed")
        return self.value

    async def write(self, uuid, data, response):
        assert uuid == D.DUMP_REQ_UUID and response
        if not self.connected:
            raise ConnectionError("not connected")
        if len(data) != 7:
            raise ATTError("ATT error 0x0D (invalid attribute value length)")
        region, off, ln = struct.unpack("<BIH", data)
        self.requests.append((region, off, ln))
        if self.task:
            self.task.cancel()
            self.task = None
        st = self._status(region, off, ln)
        if st:
            self.value = bytes([st]) + off.to_bytes(4, "little")
            if self.notify_on:
                self._emit(self.value)
            return
        if self.notify_on:
            self.task = asyncio.get_running_loop().create_task(self._stream(region, off, ln))
        else:
            n = min(ln, self.max_data)
            self.value = self._chunk(region, off, n)

    def _status(self, region, off, ln):
        if self.busy:
            self.busy -= 1
            return D.ST_BUSY
        if self.status5:
            self.status5 -= 1
            return D.ST_READ_ERROR
        if ln == 0:
            return D.ST_BAD_REQUEST
        if region not in self.regions:
            return D.ST_UNKNOWN_REGION
        if self.regions[region] is None:
            return D.ST_NOT_AVAILABLE
        if off + ln > len(self.regions[region]):
            return D.ST_OUT_OF_RANGE
        return 0

    def _chunk(self, region, off, n):
        return bytes([0]) + off.to_bytes(4, "little") + self.regions[region][off:off + n]

    def _emit(self, v):
        if self.junk:
            self.junk -= 1
            self.cb(b"\x00\x01\x02")
        self.cb(v)

    async def _stream(self, region, off, ln):
        pos, end = off, off + ln
        held = None
        while pos < end:
            n = min(self.max_data, end - pos)
            v = self._chunk(region, pos, n)
            self.sent += 1
            if self.disconnect_after is not None and self.sent > self.disconnect_after:
                self.connected = False
                return
            k = self.sent
            pos += n
            if k in self.drop:
                self.drop.discard(k)
            elif k in self.swap and pos < end:
                self.swap.discard(k)
                held = v
                continue
            else:
                self._emit(v)
                if held is not None:
                    self._emit(held)
                    held = None
            await asyncio.sleep(0)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Routes dump.connect to fake devices; returns a holder to configure."""
    holder = {"devs": [], "connects": 0}

    @contextlib.asynccontextmanager
    async def fake_connect(a):
        holder["connects"] += 1
        dev = holder["devs"][min(holder["connects"], len(holder["devs"])) - 1]
        if isinstance(dev, BaseException):
            raise dev
        dev.connected = True
        yield dev

    monkeypatch.setattr(D, "connect", fake_connect)
    monkeypatch.setattr(D, "CHUNK_TIMEOUT", 0.05)
    monkeypatch.setattr(D, "BUSY_DELAY", 0.0)
    monkeypatch.setattr(D, "RECONNECT_DELAY", 0.0)
    holder["out"] = str(tmp_path / "dumps")
    return holder


def run(env, *args):
    return D.main(["--address", "X", "--out", env["out"], *args])


def outfile(env, name):
    return os.path.join(env["out"], name)


def files(env):
    return sorted(os.listdir(env["out"])) if os.path.isdir(env["out"]) else []


# --------------------------------------------------------------------------
# pure protocol


def test_request_encoding():
    assert D.encode_request(0, 0x12345, 0xEB) == bytes([0x00, 0x45, 0x23, 0x01, 0x00, 0xEB, 0x00])
    assert D.encode_request(3, 6, 6) == bytes.fromhex("03060000000600")
    assert len(D.encode_request(1, 0xFFFFFFFF, 0xFFFF)) == 7
    for bad in ((0, 0, 0), (0, 0, 0x10000), (256, 0, 1), (0, -1, 1)):
        with pytest.raises(ValueError):
            D.encode_request(*bad)


def test_parse_chunk_and_mtu():
    assert D.parse_chunk(bytes([0, 0x10, 0, 0, 0]) + b"ab") == (0, 0x10, b"ab")
    assert D.parse_chunk(bytes([3, 1, 0, 0, 0])) == (3, 1, b"")
    with pytest.raises(ValueError):
        D.parse_chunk(b"\x00\x01")
    with pytest.raises(ValueError):
        D.parse_chunk(bytes(241))
    assert D.max_data_for_mtu(247) == 235 and D.max_data_for_mtu(23) == 15 and D.max_data_for_mtu(512) == 235


def test_region_parse():
    assert D.parse_region("flash").rid == 0 and D.parse_region("3").name == "regs"
    assert D.parse_region("0x2").name == "otp" and D.parse_region("ROM").rid == 1
    with pytest.raises(ValueError):
        D.parse_region("eeprom")


def test_regs_decoding():
    rows = D.decode_regs(REGS_BYTES)
    assert rows[0] == (0x50003200, 0x35, "CHIP_ID1") and rows[-1] == (0x5000ABCD, 0x1234, "")
    text = D.format_regs(REGS_BYTES + b"\x01")
    assert "CHIP_ID1" in text and "'5'" in text and "SYS_STAT" in text and "0x5000abcd" in text
    assert "trailing" in text


def test_fake_rejects_non_7_byte_request():
    dev = FakeDumpDevice()
    with pytest.raises(ATTError, match="0x0D"):
        asyncio.run(dev.write(D.DUMP_REQ_UUID, b"\x00" * 6, True))


# --------------------------------------------------------------------------
# full dumps


@pytest.mark.parametrize("read_mode", [False, True])
def test_full_rom_dump(env, capsys, read_mode):
    dev = FakeDumpDevice()
    env["devs"] = [dev]
    args = ["--region", "rom"] + (["--read-mode"] if read_mode else [])
    assert run(env, *args) == 0
    path = outfile(env, "rom_00000000_00020000.bin")
    data = open(path, "rb").read()
    assert data == dev.regions[1]
    assert files(env) == ["rom_00000000_00020000.bin"]  # .part and sidecar removed
    out = capsys.readouterr().out
    assert hashlib.sha256(data).hexdigest() in out and hashlib.md5(data).hexdigest() in out
    if read_mode:
        assert dev.reads == len(dev.requests) == -(-0x20000 // 235)
    else:
        assert dev.requests == [(1, i * 0x8000, 0x8000) for i in range(4)]  # streamed 32 KB spans


def test_full_flash_dump_notify(env):
    dev = FakeDumpDevice()
    env["devs"] = [dev]
    assert run(env, "--region", "flash") == 0
    assert open(outfile(env, "flash_00000000_00080000.bin"), "rb").read() == dev.regions[0]


@pytest.mark.parametrize("read_mode", [False, True])
def test_mtu_23(env, read_mode):
    dev = FakeDumpDevice(mtu=23)
    env["devs"] = [dev]
    args = ["--region", "otp", "--offset", "0x100", "--length", "1000"] + (["--read-mode"] if read_mode else [])
    assert run(env, *args) == 0
    assert open(outfile(env, "otp_00000100_000003e8.bin"), "rb").read() == dev.regions[2][0x100:0x100 + 1000]
    if read_mode:
        assert dev.reads == -(-1000 // 15)


def test_resume_from_partial_file(env):
    dev = FakeDumpDevice()
    env["devs"] = [dev]
    os.makedirs(env["out"])
    f = D.DumpFile(env["out"], D.REGIONS[2], 0, 0x10000)
    done = 0x1234
    f.append(dev.regions[2][:done])
    f.close()
    with open(f.part, "ab") as fh:  # unverified garbage past the recorded prefix
        fh.write(b"\xEE" * 100)
    assert run(env, "--region", "otp") == 0
    assert dev.requests[0] == (2, done, 0x8000)
    assert open(outfile(env, "otp_00000000_00010000.bin"), "rb").read() == dev.regions[2]


def test_resume_rejects_corrupt_prefix(env, capsys):
    dev = FakeDumpDevice()
    env["devs"] = [dev]
    os.makedirs(env["out"])
    f = D.DumpFile(env["out"], D.REGIONS[2], 0, 0x10000)
    f.append(dev.regions[2][:500])
    f.close()
    with open(f.part, "r+b") as fh:
        fh.write(b"\x00\x00")
    assert run(env, "--region", "otp") == 0
    assert dev.requests[0] == (2, 0, 0x8000)
    assert "starting over" in capsys.readouterr().out
    assert open(outfile(env, "otp_00000000_00010000.bin"), "rb").read() == dev.regions[2]


def test_chunk_loss_and_out_of_order_rerequest(env):
    dev = FakeDumpDevice(drop={3, 40}, swap={10, 77}, junk=1)
    env["devs"] = [dev]
    assert run(env, "--region", "otp", "--length", "0x8000") == 0
    assert open(outfile(env, "otp_00000000_00008000.bin"), "rb").read() == dev.regions[2][:0x8000]
    assert len(dev.requests) >= 5
    # every re-request starts at a chunk boundary we were missing
    assert all(off % 235 == 0 for _, off, _ in dev.requests)


def test_transient_errors_retry(env):
    dev = FakeDumpDevice(read_exc=2, status5=2, busy=1)
    env["devs"] = [dev]
    assert run(env, "--region", "otp", "--length", "2000", "--read-mode") == 0
    assert open(outfile(env, "otp_00000000_000007d0.bin"), "rb").read() == dev.regions[2][:2000]


def test_retries_exhausted(env, capsys):
    dev = FakeDumpDevice(busy=100)
    env["devs"] = [dev]
    assert run(env, "--region", "otp", "--retries", "2") == 1
    assert "giving up" in capsys.readouterr().err
    assert files(env) == []


def test_reconnect_on_link_loss(env, capsys):
    dev = FakeDumpDevice(disconnect_after=50)
    env["devs"] = [dev, ConnectionError("not found"), dev]

    def reset():  # the device keeps its data; streaming resumes normally after reconnect
        dev.disconnect_after = None
    real = D.Dumper.run

    async def run_and_heal(self):
        try:
            return await real(self)
        finally:
            reset()
    D.Dumper.run = run_and_heal
    try:
        assert run(env, "--region", "otp") == 0
    finally:
        D.Dumper.run = real
    assert env["connects"] == 3
    assert open(outfile(env, "otp_00000000_00010000.bin"), "rb").read() == dev.regions[2]
    assert "reconnect" in capsys.readouterr().out
    assert dev.requests[1] == (2, 50 * 235, 0x8000)  # resumed at the first missing byte


@pytest.mark.parametrize("read_mode", [False, True])
@pytest.mark.parametrize("dev_kw,args,status", [
    ({"regions": {0: b"", 1: b"", 3: b""}}, ["--region", "otp"], D.ST_UNKNOWN_REGION),
    ({"regions": {2: None}}, ["--region", "otp"], D.ST_NOT_AVAILABLE),
    ({"regions": {2: bytes(0x100)}}, ["--region", "otp"], D.ST_OUT_OF_RANGE),
])
def test_fatal_statuses_write_nothing(env, capsys, dev_kw, args, status, read_mode):
    dev = FakeDumpDevice(**dev_kw)
    env["devs"] = [dev]
    assert run(env, *args, *(["--read-mode"] if read_mode else [])) == 2
    assert D.status_name(status) in capsys.readouterr().err
    assert files(env) == []


def test_busy_then_ok(env):
    dev = FakeDumpDevice(busy=2)
    env["devs"] = [dev]
    assert run(env, "--region", "otp", "--length", "300") == 0
    assert dev.requests[0][1] == dev.requests[2][1] == 0


def test_regs_until_out_of_range(env, capsys):
    for read_mode in (False, True):
        dev = FakeDumpDevice()
        env["devs"] = [dev]
        env["connects"] = 0
        assert run(env, "--region", "regs", "--force", *(["--read-mode"] if read_mode else [])) == 0
        path = outfile(env, f"regs_00000000_{len(REGS_BYTES):08x}.bin")
        assert open(path, "rb").read() == REGS_BYTES
        assert dev.requests[-1] == (3, len(REGS_BYTES), 6)
        out = capsys.readouterr().out
        assert "CHIP_ID1" in out and "POR_TIMER" not in out and "0x5000abcd" in out


def test_no_vendor_service(env, capsys):
    env["devs"] = [FakeDumpDevice(vendor=False)]
    assert run(env, "--region", "rom") == 2
    assert "vendor service" in capsys.readouterr().err


def test_argument_checks_and_existing_output(env, capsys):
    env["devs"] = [FakeDumpDevice()]
    assert run(env, "--region", "eeprom") == 2
    assert run(env, "--region", "otp", "--offset", "0x10000") == 2
    assert run(env, "--region", "otp", "--offset", "0xFF00", "--length", "0x200") == 2
    assert env["connects"] == 0
    assert run(env, "--region", "otp", "--length", "100") == 0
    assert run(env, "--region", "otp", "--length", "100") == 2  # exists
    assert run(env, "--region", "otp", "--length", "100", "--force") == 0


def test_sidecar_progress(env):
    os.makedirs(env["out"])
    f = D.DumpFile(env["out"], D.REGIONS[0], 0x1000, 0x2000)
    f.append(b"abc")
    m = json.load(open(f.meta))
    assert m["done"] == 3 and m["region"] == "flash" and m["offset"] == 0x1000 and m["length"] == 0x2000
    f.close()
    g = D.DumpFile(env["out"], D.REGIONS[0], 0x1000, 0x2000)
    assert g.resume(log=lambda *_: None) == 3
    h = D.DumpFile(env["out"], D.REGIONS[0], 0x1000, 0x3000)  # different request: no resume
    assert h.resume(log=lambda *_: None) == 0


def test_default_out_dir():
    assert D.DEFAULT_OUT.endswith(os.sep + "dumps")
    assert os.path.isabs(D.DEFAULT_OUT)
