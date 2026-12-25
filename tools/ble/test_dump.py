"""Unit tests for dump.py. No BLE is ever touched: a fake device implements the dump protocol.

Run:  uv run --with bleak --with pytest python -I -m pytest -q test_dump.py
"""
import asyncio
import contextlib
import errno
import hashlib
import io
import json
import os
import stat
import struct
import subprocess
import sys
import types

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


BANKS = 0x4000, 0x6000                  # where the clock's banks are
FLASH_LEN = 0x8000                      # what most tests dump: both headers, and quick


def header(image_id, crc, version=b"0.1.0", ts=1700000000, marks=b"\xff"):
    """An image header; ``marks``: the reserved bytes that the boot guard changes."""
    return (b"\x70\x51\xaa" + bytes([image_id]) + struct.pack("<II", 5000, crc)
            + version.ljust(16, b"\0") + struct.pack("<I", ts) + b"\0" + marks * 31)


def flash(ours=header(5, 0x11111111), stock=header(4, 0x22222222, b"0097"), seed=1, size=FLASH_LEN):
    data = bytearray(pattern(size, seed))
    for offset, h in zip(BANKS, (ours, stock)):
        data[offset:offset + 64] = h
    return bytes(data)


def boot_status(running_id=5, other_id=4):
    return (bytes([2, 1, running_id, 1, other_id]) + b"0097".ljust(16, b"\0") + bytes([3])
            + struct.pack("<II", *BANKS) + bytes([0x47, 0, 1, 0]))


class ATTError(Exception):
    pass


class FakeDumpDevice(U.Transport):
    """Backed by byte arrays; mirrors the firmware's DUMP_REQ / DUMP_DATA behaviour."""

    def __init__(self, regions=None, mtu=247, vendor=True, drop=(), swap=(), read_exc=0, busy=0,
                 status5=0, disconnect_after=None, junk=0, dump=True, hang=()):
        self.regions = regions if regions is not None else {
            0: flash(), 1: pattern(0x20000, 2), 2: pattern(0x10000, 3), 3: REGS_BYTES}
        self.mtu = mtu
        self.vendor = vendor
        self.dump = dump  # False: the clock firmware, which has no dump function
        self.hang = list(hang)  # calls (method, UUID) that are not answered, each once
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
        self.boot_status = boot_status()

    @property
    def max_data(self):
        return min(self.mtu - 3, 240) - 5

    # transport api
    def has_service(self, uuid):
        return uuid != P.VENDOR_SERVICE_UUID or self.vendor

    def has_characteristic(self, uuid):
        return self.dump

    async def answer(self, *call):
        if call in self.hang:
            self.hang.remove(call)
            await asyncio.sleep(3600)

    def link_mtu(self):
        return self.mtu

    def is_connected(self):
        return self.connected

    async def start_notify(self, uuid, cb):
        assert uuid == D.DUMP_DATA_UUID
        await self.answer("start_notify", uuid)
        self.cb, self.notify_on = cb, True

    async def stop_notify(self, uuid):
        await self.answer("stop_notify", uuid)
        self.notify_on = False

    async def read(self, uuid):
        await self.answer("read", uuid)
        if uuid == P.BOOT_STATUS_UUID:
            return self.boot_status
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
        await self.answer("write", uuid)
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
                self.value = v
                self._emit(v)
                if held is not None:
                    self._emit(held)
                    held = None
            await asyncio.sleep(0)


def locking(fd, mode, size):
    """msvcrt.locking() on a system that has flock()."""
    assert (mode, size) == (2, 1) and stat.S_ISREG(os.fstat(fd).st_mode)
    FCNTL.flock(fd, FCNTL.LOCK_EX | FCNTL.LOCK_NB)


FCNTL = D.fcntl


# for the tests of the lock: also with that of Windows, with a stand-in for its one system call
both_locks = pytest.mark.parametrize("env", ["this system", "Windows"] if FCNTL else ["this system"], indirect=True)


@pytest.fixture
def env(request, monkeypatch, tmp_path, simulated_time):
    """Routes dump.connect to fake devices; returns a holder to configure."""
    if getattr(request, "param", None) == "Windows":
        monkeypatch.setattr(D, "fcntl", None)
        monkeypatch.setattr(D, "msvcrt", types.SimpleNamespace(LK_NBLCK=2, locking=locking), raising=False)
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
    holder["out"] = str(tmp_path / "dumps")
    return holder


def run(env, *args):
    return D.main(["--address", "X", "--out", env["out"], *args])


def outfile(env, name):
    return os.path.join(env["out"], name)


def files(env):
    """What is in the output directory, without the lock file that Windows needs."""
    names = set(os.listdir(env["out"])) if os.path.isdir(env["out"]) else set()
    return sorted(names if D.fcntl else names - {".lock"})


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
    env["devs"] = [dev] = [FakeDumpDevice({0: flash(size=0x80000)})]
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
    f = D.DumpFile(env["out"], D.REGIONS[2], 0, 0x10000, "x")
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
    f = D.DumpFile(env["out"], D.REGIONS[2], 0, 0x10000, "x")
    f.append(dev.regions[2][:500])
    f.close()
    with open(f.part, "r+b") as fh:
        fh.write(b"\x00\x00")
    assert run(env, "--region", "otp") == 0
    assert dev.requests[0] == (2, 0, 0x8000)
    assert "starting over" in capsys.readouterr().out
    assert open(outfile(env, "otp_00000000_00010000.bin"), "rb").read() == dev.regions[2]


FLASH = f"flash_00000000_{FLASH_LEN:08x}.bin"
FLASH_ARGS = "--region", "flash", "--length", str(FLASH_LEN)
OTP = "otp_00000000_00010000.bin"


def interrupted(env, dev, *args):
    """A run of the tool whose link breaks after 50 chunks and does not come back."""
    dev.disconnect_after = 50
    env["devs"], env["connects"] = [dev, ConnectionError("gone")], 0
    assert run(env, *FLASH_ARGS, "--retries", "0", *args) == 1
    dev.disconnect_after = None
    assert files(env) == [FLASH + ".part", FLASH + ".part.json"]
    return 50 * 235


def resumed(env, dev, address="X"):
    """The next run, with ``dev``: (offset of the first request for the dump, the file)."""
    env["devs"], env["connects"], dev.requests[:] = [dev], 0, []
    assert D.main(["--address", address, "--out", env["out"], *FLASH_ARGS]) == 0
    first = next(off for _, off, ln in dev.requests if ln > P.HEADER_SIZE)
    with open(outfile(env, FLASH), "rb") as f:
        return first, f.read()


@both_locks                             # the first run must give it back
def test_flash_dump_resumes_with_the_same_clock_and_images(env, capsys):
    done = interrupted(env, FakeDumpDevice())
    # the clock has started again since: another mark of the boot guard. Addresses in any case
    again = FakeDumpDevice({0: flash(ours=header(5, 0x11111111, marks=b"\xfe"))})
    first, data = resumed(env, again, address="x")
    assert first == done and data[done:] == again.regions[0][done:]
    out = capsys.readouterr().out
    assert "Resuming" in out and "starting over" not in out
    assert out.count("100%") == 1       # of the dump; reading the image headers shows no progress


def test_read_images():
    """Bytes 0..32 of both headers, also with an MTU that needs several requests for them, and
    without the marks of the boot guard."""
    want = [flash()[offset:offset + 33].hex() for offset in BANKS]
    for mtu in (247, 23):
        assert asyncio.run(D.read_images(FakeDumpDevice(mtu=mtu), D.REGIONS[0], 0)) == want


def test_flash_dump_without_bank_offsets(env, capsys):
    old = FakeDumpDevice()
    old.boot_status = bytes([1]) + old.boot_status[1:22]        # format 1
    done = interrupted(env, old)
    assert resumed(env, old) == (done, old.regions[0])
    assert "BOOT_STATUS names no banks" in capsys.readouterr().out


@pytest.mark.parametrize("value,reason", [(b"\x02\x01", "too short"), (bytes([9]) + bytes(33), "version 9")])
def test_malformed_boot_status_is_refused_at_once(env, capsys, value, reason):
    dev = FakeDumpDevice()
    dev.boot_status = value
    env["devs"] = [dev]
    assert run(env, "--region", "flash") == 2
    err = capsys.readouterr().err
    assert reason in err and "link lost" not in err
    assert env["connects"] == 1 and dev.requests == [] and files(env) == []
    env["connects"] = 0         # the other regions do not need it
    assert run(env, "--region", "otp") == 0


@pytest.mark.parametrize("fault", [dict(busy=2), dict(status5=2), dict(read_exc=2)])
def test_transient_errors_while_the_headers_are_read(env, capsys, fault):
    dev = FakeDumpDevice(**fault)
    env["devs"] = [dev]
    assert run(env, *FLASH_ARGS) == 0 and env["connects"] == 1
    assert open(outfile(env, FLASH), "rb").read() == dev.regions[0]
    assert "retry 2/5 at offset 0x4000" in capsys.readouterr().out


def test_dump_of_another_clock_is_not_continued(env, capsys):
    interrupted(env, FakeDumpDevice())
    other = FakeDumpDevice({0: flash(seed=9)})      # the same images in both clocks
    first, data = resumed(env, other, address="Y")
    assert first == 0 and data == other.regions[0]
    assert "another clock" in capsys.readouterr().out


def test_unreachable_other_clock_leaves_the_partial_dump(env):
    dev = FakeDumpDevice()
    done = interrupted(env, dev)
    env["devs"], env["connects"] = [ConnectionError("not found")], 0
    assert D.main(["--address", "Y", "--out", env["out"], *FLASH_ARGS, "--retries", "0"]) == 1
    assert resumed(env, dev) == (done, dev.regions[0])


def test_progress_file_in_the_old_format_is_not_continued(env, capsys):
    dev = FakeDumpDevice()
    interrupted(env, dev)
    meta = outfile(env, FLASH + ".part.json")
    old = json.load(open(meta))
    del old["address"], old["images"]
    with open(meta, "w") as f:
        json.dump(old, f)
    assert resumed(env, dev) == (0, dev.regions[0])
    assert "does not say of which" in capsys.readouterr().out


# what an upload changes: into the running bank only its header, the id stays the same
UPLOADS = {
    "running bank": (dict(ours=header(5, 0x33333333, ts=1700000001), seed=2), dict()),
    "other bank": (dict(stock=header(6, 0x22222222, b"0097"), seed=2), dict(other_id=6)),
}


def after_upload(name):
    image, ids = UPLOADS[name]
    dev = FakeDumpDevice({0: flash(**image)})
    dev.boot_status = boot_status(**ids)
    return dev


@pytest.mark.parametrize("name", UPLOADS)
def test_upload_between_two_runs_starts_over(env, capsys, name):
    interrupted(env, FakeDumpDevice())
    dev = after_upload(name)
    assert resumed(env, dev) == (0, dev.regions[0])
    assert "images in the clock have changed" in capsys.readouterr().out


@pytest.mark.parametrize("name", UPLOADS)
def test_upload_during_a_reconnect_starts_over(env, capsys, name):
    new = after_upload(name)
    env["devs"] = [FakeDumpDevice(disconnect_after=50), new]
    assert run(env, *FLASH_ARGS) == 0
    assert env["connects"] == 2 and "images in the clock have changed" in capsys.readouterr().out
    assert open(outfile(env, FLASH), "rb").read() == new.regions[0]


@pytest.mark.parametrize("read_mode", [False, True])
@pytest.mark.parametrize("name", UPLOADS)
def test_upload_during_the_dump_starts_over(env, capsys, name, read_mode):
    """Another program on this computer shares the connection: the link stays up."""
    env["devs"] = [dev] = [FakeDumpDevice()]
    new, chunk, sent = after_upload(name), dev._chunk, []

    def chunk_(*request):
        sent.append(request)
        if len(sent) == 50:
            dev.regions, dev.boot_status = new.regions, new.boot_status
        return chunk(*request)
    dev._chunk = chunk_
    assert run(env, *FLASH_ARGS, *(["--read-mode"] if read_mode else [])) == 0
    assert open(outfile(env, FLASH), "rb").read() == new.regions[0]
    assert capsys.readouterr().out.count("images in the clock have changed") == 1 and env["connects"] == 2


def complete_part(env, dev, region=0):
    """What a run leaves that was killed between the last byte and the renaming of the file."""
    data = dev.regions[region]
    f = D.DumpFile(env["out"], D.REGIONS[region], 0, len(data), "X")
    if region == 0:
        f.start_over_if_changed(asyncio.run(D.read_images(dev, D.REGIONS[0], 0)))
    f.append(data)
    f.close()
    env["devs"], env["connects"], dev.requests[:] = [dev], 0, []


def test_complete_partial_dump_of_the_same_images(env, capsys):
    dev = FakeDumpDevice()
    complete_part(env, dev)
    assert run(env, *FLASH_ARGS) == 0
    assert env["connects"] == 1 and all(ln <= P.HEADER_FIXED for _, _, ln in dev.requests)
    assert "nothing left to read; checking the clock" in capsys.readouterr().out
    assert files(env) == [FLASH] and open(outfile(env, FLASH), "rb").read() == dev.regions[0]


@pytest.mark.parametrize("name", UPLOADS)
def test_complete_partial_dump_after_an_upload_starts_over(env, capsys, name):
    complete_part(env, FakeDumpDevice())
    dev = after_upload(name)
    assert resumed(env, dev) == (0, dev.regions[0])
    assert "images in the clock have changed" in capsys.readouterr().out


@pytest.mark.parametrize("region", [0, 2])
def test_complete_partial_dump_waits_for_the_clock(env, region):
    complete_part(env, FakeDumpDevice(), region)
    left = files(env)
    env["devs"] = [ConnectionError("not found")]
    args = ["--region", "otp"] if region else FLASH_ARGS
    assert run(env, *args, "--retries", "0") == 1 and files(env) == left


REGS_ARGS = ["--region", "regs"], ["--region", "regs", "--length", str(len(REGS_BYTES))]


@both_locks
@pytest.mark.parametrize("args", [(["--region", "otp"],) * 2, REGS_ARGS, REGS_ARGS[::-1]],
                         ids=["same", "regs", "regs reversed"])
def test_two_runs_at_once(env, monkeypatch, capsys, args):
    """Of two clocks, with the same final file: the second is refused, the first is not disturbed."""
    devs = {"X": FakeDumpDevice(), "Y": FakeDumpDevice({2: pattern(0x10000, 9), 3: REGS_BYTES[::-1]})}

    @contextlib.asynccontextmanager
    async def connect(a):
        yield devs[a.address]
    monkeypatch.setattr(D, "connect", connect)

    async def both():
        return await asyncio.gather(*(D.amain(D.build_parser().parse_args(
            ["--address", address, "--out", env["out"], *more])) for address, more in zip(devs, args)))
    assert U.run(both()) == [0, 2]
    assert "another run writes" in capsys.readouterr().err and devs["Y"].requests == []
    name, = files(env)
    region = 2 if name == OTP else 3
    assert open(outfile(env, name), "rb").read() == devs["X"].regions[region]
    # one after the other: refused at the end at the latest, and overwritten only with --force
    monkeypatch.setattr(D, "connect", lambda a: contextlib.nullcontext(devs["Y"]))
    assert run(env, *args[1]) == 2 and "use --force" in capsys.readouterr().err
    assert open(outfile(env, name), "rb").read() == devs["X"].regions[region]
    assert run(env, *args[1], "--force") == 0
    assert open(outfile(env, name), "rb").read() == devs["Y"].regions[region]


def symlink(target, link):
    try:
        os.symlink(target, link)
    except OSError as e:                        # Windows, without the right to do it
        pytest.skip(str(e))


@both_locks
@pytest.mark.parametrize("refused", [False, True])
def test_lock_file_leads_elsewhere(env, tmp_path, refused):
    """The lock file of Windows is a link to another file: that one stays as it is."""
    other = tmp_path / "other"
    other.write_bytes(b"precious")
    os.makedirs(env["out"])
    symlink(other, outfile(env, ".lock"))
    env["devs"] = [FakeDumpDevice()]
    with D.DumpFile(env["out"], D.REGIONS[1], 0, 1, "X").locked() if refused else contextlib.nullcontext():
        assert run(env, "--region", "otp") == (2 if refused else 0)
    assert other.read_bytes() == b"precious"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="this system cannot refuse links")
@pytest.mark.parametrize("name", [OTP + ".part", OTP + ".part.json.tmp"])
def test_partial_file_leads_elsewhere(env, capsys, tmp_path, name):
    other = tmp_path / "other"
    other.write_bytes(b"precious")
    os.makedirs(env["out"])
    symlink(other, outfile(env, name))
    env["devs"] = [FakeDumpDevice()]
    assert run(env, "--region", "otp", "--retries", "0") == 1 and name in capsys.readouterr().err
    assert other.read_bytes() == b"precious" and OTP not in files(env)


HOLDER = """
import sys, time
sys.path.insert(0, sys.argv[1])
import dump as D
with D.DumpFile(sys.argv[2], D.REGIONS[2], 0, 0x10000, "X").locked():
    print("locked", flush=True)
    time.sleep(60)
"""


def test_lock_of_a_killed_run_does_not_block(env):      # the other process has no stand-in for Windows
    env["devs"] = [FakeDumpDevice()]
    with subprocess.Popen([sys.executable, "-I", "-c", HOLDER, HERE, env["out"]], stdout=subprocess.PIPE) as p:
        try:
            assert p.stdout.readline().strip() == b"locked"
            assert run(env, "--region", "otp") == 2 and env["connects"] == 0
        finally:
            p.kill()
    assert run(env, "--region", "otp") == 0 and files(env) == [OTP]


@both_locks
def test_failed_write_does_not_go_on_without_the_lock(env, monkeypatch, capsys):
    """The disk is full: closing the file tries the same write again. Another run may have the lock
    and the same file as soon as this one is refused or has failed."""
    locked = []

    class Full(io.FileIO):
        def write(self, data):
            try:
                with D.DumpFile(env["out"], D.REGIONS[2], 0, 1, "X").locked():
                    locked.append(False)
            except D.DumpError:
                locked.append(True)
            if len(locked) > 2:
                raise OSError(errno.ENOSPC, "disk full")
            return super().write(data)

    def open_(path, mode="r", **kw):
        if path.endswith(".part") and mode != "rb":
            return io.BufferedWriter(Full(path, mode.replace("b", ""), **kw))
        return open(path, mode, **kw)
    monkeypatch.setattr(D, "open", open_, raising=False)
    env["devs"] = [FakeDumpDevice()]
    assert run(env, "--region", "otp", "--retries", "0") == 1
    assert "disk full" in capsys.readouterr().err
    assert len(locked) > 3 and all(locked)
    monkeypatch.undo()                          # and the next run goes on behind the good chunks
    f = D.DumpFile(env["out"], D.REGIONS[2], 0, 0x10000, "X")
    assert f.resume() == 2 * 235


def test_close_that_fails(env):
    """The file counts as closed, and is opened again for the next chunk."""
    f = D.DumpFile(env["out"], D.REGIONS[2], 0, 6, "X")
    f.append(b"abc")
    f.fh.close()

    def fail():
        raise OSError("disk full")
    f.fh = types.SimpleNamespace(close=fail)
    with pytest.raises(OSError, match="disk full"):
        f.close()
    f.append(b"def")
    with open(f.finalize(), "rb") as fh:
        assert fh.read() == b"abcdef"


@both_locks
def test_directory_that_cannot_be_made(env, capsys):
    with open(env["out"], "w"):
        pass
    assert run(env, "--region", "otp") == 2 and "cannot be locked" in capsys.readouterr().err


@pytest.mark.parametrize("read_mode", [False, True])
def test_failed_write_of_the_progress_file(env, monkeypatch, capsys, read_mode):
    """The chunk is in the file already when it is sent again after the reconnect."""
    real, calls = os.replace, []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) in (3, 4, 10):
            raise PermissionError("progress file is in use")
        real(src, dst)
    monkeypatch.setattr(D.os, "replace", replace)
    env["devs"] = [dev] = [FakeDumpDevice()]
    assert run(env, "--region", "otp", *(["--read-mode"] if read_mode else [])) == 0
    assert env["connects"] == 4 and "progress file is in use" in capsys.readouterr().out
    assert files(env) == [OTP] and open(outfile(env, OTP), "rb").read() == dev.regions[2]


@pytest.mark.parametrize("damage", ["changed", "short"])
def test_file_that_is_not_what_was_received(env, capsys, damage):
    """Something else changes the partial file during the run: no success, no .bin."""
    dev = FakeDumpDevice()
    part = outfile(env, OTP + ".part")

    async def stop_notify(uuid):                # all data has arrived
        with open(part, "r+b") as f:
            f.write(b"\xee\xee") if damage == "changed" else f.truncate(0x8000)
    dev.stop_notify = stop_notify
    env["devs"] = [dev]
    assert run(env, "--region", "otp") == 1
    captured = capsys.readouterr()
    assert "does not hold what the clock sent" in captured.err and "re-run to resume" not in captured.err
    assert "Done" not in captured.out and OTP not in files(env)
    env["devs"] = [FakeDumpDevice()]            # and the next run does not go on with it
    assert run(env, "--region", "otp") == 0
    assert open(outfile(env, OTP), "rb").read() == dev.regions[2]


def test_dump_of_the_wrong_length_is_not_finished(env):
    f = D.DumpFile(env["out"], D.REGIONS[2], 0, 100, "X")
    f.append(bytes(101))
    with pytest.raises(D.DumpError, match="does not hold"):
        f.finalize()


def test_chunk_loss_and_out_of_order_rerequest(env):
    dev = FakeDumpDevice(drop={3, 40}, swap={10, 77}, junk=1)
    env["devs"] = [dev]
    assert run(env, "--region", "otp", "--length", "0x8000") == 0
    assert open(outfile(env, "otp_00000000_00008000.bin"), "rb").read() == dev.regions[2][:0x8000]
    assert len(dev.requests) >= 5
    # every re-request starts at a chunk boundary we were missing
    assert all(off % 235 == 0 for _, off, _ in dev.requests)


def test_chunks_of_the_request_before(env, capsys):
    """They still come while the next request is on its way, and are no second gap."""
    env["devs"] = [dev] = [FakeDumpDevice(drop={3})]
    write = dev.write

    async def slow_write(*a):
        for _ in range(20):
            await asyncio.sleep(0)
        await write(*a)
    dev.write = slow_write
    assert run(env, "--region", "otp") == 0 and len(dev.requests) == 3
    assert open(outfile(env, OTP), "rb").read() == dev.regions[2]
    assert "retry 2/5" not in capsys.readouterr().out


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
    ({"regions": {0: None}}, ["--region", "flash"], D.ST_NOT_AVAILABLE),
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


@pytest.mark.parametrize("read_mode", [False, True])
@pytest.mark.parametrize("args", [FLASH_ARGS, ("--region", "otp", "--length", "2000")], ids=["flash", "otp"])
def test_image_without_the_dump_function(env, capsys, args, read_mode):
    """The normal clock firmware has the vendor service, but not these characteristics."""
    env["devs"] = [dev] = [FakeDumpDevice(dump=False)]
    assert run(env, *args, *(["--read-mode"] if read_mode else [])) == 2
    err = capsys.readouterr().err
    assert "no dump function" in err and "docs/install.md" in err
    assert env["connects"] == 1 and dev.requests == [] and files(env) == []


@pytest.mark.parametrize("args,calls,connects", [
    ((), [("read", P.BOOT_STATUS_UUID)], 2), ((), [("read", D.DUMP_DATA_UUID)], 1),
    ((), [("write", D.DUMP_REQ_UUID)], 1), ((), [("start_notify", D.DUMP_DATA_UUID)], 2),
    ((), [("stop_notify", D.DUMP_DATA_UUID)], 1), (("--read-mode",), [("read", D.DUMP_DATA_UUID)] * 3, 1)])
def test_call_without_an_answer(env, simulated_time, args, calls, connects):
    """It counts as a failed try, whatever the Bluetooth library waits for."""
    env["devs"] = [dev] = [FakeDumpDevice(hang=calls)]
    assert run(env, *FLASH_ARGS, *args) == 0 and env["connects"] == connects and dev.hang == []
    assert simulated_time.passed() < 4 * D.CHUNK_TIMEOUT
    assert open(outfile(env, FLASH), "rb").read() == dev.regions[0]


def test_boot_status_is_never_answered(env, capsys, simulated_time):
    env["devs"] = [FakeDumpDevice(hang=[("read", P.BOOT_STATUS_UUID)] * 9)]
    assert run(env, *FLASH_ARGS, "--retries", "2") == 1 and env["connects"] == 3
    assert "link lost 3 times" in (err := capsys.readouterr().err) and "TimeoutError" in err
    assert simulated_time.passed() == 3 * D.CHUNK_TIMEOUT + 2 * D.RECONNECT_DELAY
    with D.DumpFile(env["out"], D.REGIONS[0], 0, 1, "X").locked():
        pass                                    # and the lock is free again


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
    f = D.DumpFile(env["out"], D.REGIONS[0], 0x1000, 0x2000, "X")
    f.append(b"abc")
    m = json.load(open(f.meta))
    assert m["done"] == 3 and m["region"] == "flash" and m["offset"] == 0x1000 and m["length"] == 0x2000
    f.close()
    g = D.DumpFile(env["out"], D.REGIONS[0], 0x1000, 0x2000, "X")
    assert g.resume(log=lambda *_: None) == 3
    h = D.DumpFile(env["out"], D.REGIONS[0], 0x1000, 0x3000, "X")  # different request: no resume
    assert h.resume(log=lambda *_: None) == 0


def test_default_out_dir():
    assert D.DEFAULT_OUT.endswith(os.sep + "dumps")
    assert os.path.isabs(D.DEFAULT_OUT)
