"""Unit tests for suota_proto / suota_upload. No BLE is ever touched.

Run:  uv run --with bleak --with pytest python -I -m pytest -q test_suota.py
"""
import asyncio
import contextlib
import io
import os
import struct
import sys
import types
import zlib
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python -I drops the script/cwd directory

import pytest  # noqa: E402

import dump as D  # noqa: E402
import recover as R  # noqa: E402
import suota_proto as P  # noqa: E402
import suota_upload as U  # noqa: E402

ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
OPEN_IMG = os.path.join(ROOT, "fw", "out", "lywsd02-open.img")
STOCK_IMG = os.path.join(ROOT, "firmware", "chameleon_plus_wf.img")


def run(coro):
    return asyncio.run(coro)


def make_image(code: bytes, version=b"T001", ts=1700000000, image_id=0xFF) -> bytes:
    hdr = bytearray(b"\xff" * 64)
    hdr[0:2] = b"\x70\x51"
    hdr[2] = 0xAA
    hdr[3] = image_id
    struct.pack_into("<II", hdr, 4, len(code), zlib.crc32(code) & 0xFFFFFFFF)
    hdr[12:28] = version.ljust(16, b"\x00")
    struct.pack_into("<I", hdr, 28, ts)
    hdr[32] = 0
    return bytes(hdr) + code


def synth(n=1000, **kw):
    return make_image(bytes((i * 7 + 3) & 0xFF for i in range(n)), **kw)


# --------------------------------------------------------------------------
# Fake receiver (mirrors app_suotar.c / app_suotar_task.c)


class FakeDevice(U.Transport):
    def __init__(self, bank1=None, bank2=None, pd=244, mtu=247, corrupt_last=False,
                 silent=False, fail_write_at=None, boot_status=None, name=None, rollback_mode="ok",
                 not_ready=0, services=None, revisions=None, late_exit=None, recheck=0):
        # bank: dict(valid, imageid, version, ts, data) or None (blank flash)
        self.banks = {1: bank1, 2: bank2}
        self.pd, self.mtu = pd, mtu
        self.corrupt_last = corrupt_last
        self.silent = silent
        self.fail_write_at = fail_write_at
        self.log = []  # (name, bytes)
        self.cb = None
        self.mem_dev = None
        self.bank_req = 0
        self.gpio = None
        self.patch_len = 0
        self.buf = bytearray()
        self.img_idx = 0
        self.crc = 0
        self.target = None
        self.hdr = None
        self.rebooted = False
        self.exited = False
        self.writes = 0
        # bytes, or None = stock firmware (no vendor service); a list = successive reads
        # (the last one repeats)
        self.boot_status = boot_status
        self.boot_status_reads = 0
        self.not_ready = not_ready  # open fw: refuse this many MEM_DEV starts with NOT_READY
        self.recheck = recheck  # open fw: not_ready again after a SERVICE_EXIT
        # when the answer to SERVICE_EXIT arrives: at once, or with the next "subscribe" / "start"
        self.late_exit = late_exit
        self.exit_due = False
        self.control = []
        self.connected = True
        self.name = name if name is not None else ("LYWSD02-open" if boot_status else "LYWSD02")
        self.rollback_mode = rollback_mode  # ok | att | drop | ignore
        self.disconnects = 0
        self.zero_len_write = False
        # what the host's list of services holds, and Device Information 2a26 and 2a28 (None: the
        # read fails, as both do without any service)
        self.services = services if services is not None else {
            P.SERVICE_UUID, P.VENDOR_SERVICE_UUID if boot_status else P.XIAOMI_SERVICE_UUID}
        self.revisions = revisions or ((b"v_6.0.24.1464",) * 2 if boot_status else (b"1.1.2_0097", b"0097"))

    def is_connected(self):
        return self.connected

    async def disconnect(self):
        self.disconnects += 1
        self.connected = False

    def adv_name(self):
        return self.name

    # transport api
    def has_service(self, uuid):
        return uuid in self.services

    async def read(self, uuid):
        if uuid in (P.FW_REV_UUID, P.SW_REV_UUID):
            value = self.revisions[uuid == P.SW_REV_UUID]
            if value is None or not self.services:
                raise KeyError(uuid)
            return value
        if uuid == P.BOOT_STATUS_UUID and self.boot_status is not None:
            self.boot_status_reads += 1
            if isinstance(self.boot_status, list):
                return self.boot_status.pop(0) if len(self.boot_status) > 1 else self.boot_status[0]
            return self.boot_status
        if uuid == P.CHAR_UUIDS["VERSION"]:
            return bytes([13])
        if uuid == P.CHAR_UUIDS["PD_SIZE"]:
            return struct.pack("<H", self.pd)
        if uuid == P.CHAR_UUIDS["MTU"]:
            return struct.pack("<H", self.mtu)
        raise KeyError(uuid)

    async def start_notify(self, uuid, cb):
        assert uuid == P.CHAR_UUIDS["SERV_STATUS"]
        self.cb = cb
        self._late("subscribe")

    def _late(self, when):
        if self.exit_due and self.late_exit == when:
            self.exit_due = False
            self._n(0x03)

    def _n(self, code):
        if not self.silent:
            self.cb(bytes([code]))

    async def write(self, uuid, data, response):
        self.writes += 1
        if uuid == P.CONTROL_UUID:
            self.control.append(bytes(data))
            if self.rollback_mode == "att":
                raise RuntimeError("ATT error 0x80 (application error)")
            if self.rollback_mode == "drop":
                self.connected = False
                raise ConnectionError("disconnected")
            if self.rollback_mode == "ok":
                self.connected = False  # resets right after the write response
            return
        if self.fail_write_at is not None and self.writes == self.fail_write_at:
            raise ConnectionError("link lost")
        name = next(k for k, v in P.CHAR_UUIDS.items() if v == uuid)
        self.log.append((name, bytes(data)))
        if name == "PATCH_DATA":
            assert not response, "PATCH_DATA must be write-without-response"
            assert len(data) <= self.mtu - 3 and len(data) <= self.pd
            return self._data(bytes(data))
        assert response, f"{name} must be written with response"
        if name == "MEM_DEV":
            return self._mem_dev(struct.unpack("<I", data)[0])
        if name == "GPIO_MAP":
            assert len(data) == 4
            self.gpio = struct.unpack("<I", data)[0]
        elif name == "PATCH_LEN":
            (n,) = struct.unpack("<H", data)
            if n == 0:
                return self._n(0x05)
            if n > P.RECEIVER_BUFFER:
                return self._n(0x07)
            self.patch_len = n
        else:
            raise AssertionError(name)

    def _mem_dev(self, v):
        t = v >> 24
        if t == 0x13:
            self._late("start")
            if (v & 0xFFFF) > 2:
                return self._n(0x11)
            if self.not_ready:
                self.not_ready -= 1
                return self._n(P.ST_NOT_READY)
            self.bank_req = v & 0xFFFF
            self.mem_dev = t
            self.buf = bytearray()
            self.img_idx = self.crc = self.patch_len = 0
            self._n(0x10)
        elif v == P.CMD_IMG_END:
            if self.crc != 0:
                self._n(0x04)
            else:
                self.banks[self.target]["valid"] = True
                self._n(0x02)
            self.mem_dev = None
        elif v == P.CMD_SERVICE_EXIT:
            self.exited = True
            self.mem_dev = None
            self.not_ready = self.recheck
            self.exit_due = True
            self._late(None)
        elif v == P.CMD_REBOOT:
            self.rebooted = True
        else:
            self._n(0x08)

    def _data(self, d):
        if self.mem_dev is None:
            return
        if not self.patch_len:
            return self._n(0x05)
        self.buf += d
        if len(self.buf) == self.patch_len:
            blk = bytes(self.buf)
            self.buf = bytearray()
            self._block(blk)
        elif len(self.buf) > self.patch_len:
            self._n(0x05)

    def _block(self, blk):
        # the transit corruption hits the very last byte of the whole payload
        last = self.img_idx + len(blk) >= self._expected_total() if self.hdr else False
        if self.corrupt_last and last:
            blk = blk[:-1] + bytes([blk[-1] ^ 0x5A])
        for b in blk:
            self.crc ^= b
        if self.img_idx == 0:
            st = self._headers(blk)
            if st:
                return self._n(st)
            self.img_idx += len(blk)
        else:
            if self.hdr["len"] + 1 >= self.img_idx + len(blk):
                n = min(len(blk), self.hdr["len"] - self.img_idx)
                if n <= 0:  # a block without image data
                    self.zero_len_write = True
                self.banks[self.target]["data"] += blk[:max(n, 0)]
                self.img_idx += len(blk)
            else:
                return self._n(0x06)
        self._n(0x02)

    def _expected_total(self):
        return self.hdr["len"] + 1

    def _headers(self, blk):
        if len(blk) < 64 or blk[0:2] != b"\x70\x51":
            return 0x12
        code_size, = struct.unpack_from("<I", blk, 4)
        ver = bytes(blk[12:28])
        ts, = struct.unpack_from("<I", blk, 28)
        self.hdr = {"len": code_size + 64}
        if code_size == 0 or code_size > 0x20000:
            return 0x13

        def st(b):
            x = self.banks[b]
            if not x or not x["valid"]:
                return "invalid", 0xFF
            return ("same" if (x["version"] == ver and x["ts"] == ts) else "ok"), x["imageid"]

        s1, id1 = st(1)
        s2, id2 = st(2)
        if self.bank_req == 0:
            if s1 == "invalid":
                nb = 1
            elif s2 == "invalid":
                nb = 2
            else:  # app_find_old_img
                if id1 == 0xFF and id2 == 0xFF:
                    nb = 1
                elif id1 == 0xFF and id2 == 0:
                    nb = 1
                elif id2 == 0xFF and id1 == 0:
                    nb = 2
                else:
                    nb = 2 if id1 > id2 else 1
        else:
            nb = self.bank_req
        if (s2 if nb == 2 else s1) == "same":
            return 0x15
        other_ok = (s1 if nb == 2 else s2) != "invalid"
        other_id = id1 if nb == 2 else id2
        new_id = (0 if other_id == 0xFF else other_id + 1) if other_ok else 1
        self.target = nb
        self.banks[nb] = {"valid": False, "imageid": new_id, "version": ver, "ts": ts,
                          "data": bytearray(blk)}
        return 0


def bank(img: bytes, image_id=1, valid=True):
    i = P.parse_image(img).info
    return {"valid": valid, "imageid": image_id, "version": i.version_raw, "ts": i.timestamp,
            "data": bytearray(img)}


def session_for(img_bytes, dev, bank_sel=0, block=240):
    img = P.parse_image(img_bytes)
    chunk = P.effective_chunk_size(dev.pd, dev.mtu)
    return P.SuotaSession(img, bank_sel, chunk, block)


def upload(dev, sess, reboot=True):
    run(U.run_upload(dev, sess, reboot=reboot, log=lambda *_: None))


def names(dev):
    return [n for n, _ in dev.log]


STOCK_A = synth(3000, version=b"0097", ts=1617000000)
STOCK_B = synth(2500, version=b"0090", ts=1600000000)
NEW = synth(1500, version=b"0.1.0", ts=1700000000)


# --------------------------------------------------------------------------
# Image parsing


def test_parse_ok_and_payload_xor():
    img = P.parse_image(NEW)
    assert img.info.version == "0.1.0" and img.info.code_size == 1500
    assert len(img.payload) == len(NEW) + 1
    x = 0
    for b in img.payload:
        x ^= b
    assert x == 0


@pytest.mark.parametrize("mut,msg", [
    (lambda d: b"\x70\x52" + d[2:], "signature"),
    (lambda d: d[:-1], "size mismatch"),
    (lambda d: d + b"\x00", "size mismatch"),
    (lambda d: d[:100] + bytes([d[100] ^ 1]) + d[101:], "CRC32"),
    (lambda d: d[:40], "too short"),
    (lambda d: d[:4] + b"\x00\x00\x00\x00" + d[8:], "code_size"),
])
def test_parse_rejects(mut, msg):
    with pytest.raises(P.ImageError, match=msg):
        P.parse_image(mut(NEW))


@pytest.mark.skipif(not os.path.exists(STOCK_IMG), reason="stock image not present")
def test_stock_image_parses():
    img = P.parse_image(open(STOCK_IMG, "rb").read())
    assert img.info.version == "0097"
    assert img.info.file_size == 70620


@pytest.mark.skipif(not os.path.exists(OPEN_IMG), reason="open image not built")
def test_open_image_full_upload_matches_receiver():
    raw = open(OPEN_IMG, "rb").read()
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(STOCK_B, 0))
    sess = session_for(raw, dev)
    upload(dev, sess)
    assert dev.target == 2  # older bank (id 0) chosen by auto
    assert bytes(dev.banks[2]["data"]) == raw  # XOR byte not stored
    assert dev.banks[2]["valid"] and dev.rebooted
    assert bytes(dev.banks[1]["data"]) == STOCK_A  # other bank untouched
    assert sess.state == P.S_REBOOTING


# --------------------------------------------------------------------------
# Encoding


def test_constants():
    assert P.mem_dev_value(0) == 0x13000000 and P.mem_dev_value(2) == 0x13000002
    assert P.u32(P.GPIO_MAP_LYWSD02) == bytes([0x00, 0x03, 0x06, 0x05])
    assert P.u32(P.CMD_IMG_END) == bytes([0, 0, 0, 0xFE])
    assert P.u32(P.CMD_REBOOT) == bytes([0, 0, 0, 0xFD])
    assert P.u32(P.CMD_SERVICE_EXIT) == bytes([0, 0, 0, 0xFF])
    with pytest.raises(ValueError):
        P.mem_dev_value(3)
    assert P.CHAR_UUIDS["GPIO_MAP"] == "724249f0-5ec3-4b5f-8804-42345af08651"
    assert P.CHAR_UUIDS["PATCH_DATA"] == "457871e8-d516-4ca1-9116-57d0b17b9cb2"
    assert P.CHAR_UUIDS["MEM_DEV"] == "8082caa8-41a6-4021-91c6-56f9b954cc34"
    assert P.CHAR_UUIDS["SERV_STATUS"] == "5f78df94-798c-46f5-990a-b3eb6a065c88"
    assert P.CHAR_UUIDS["VERSION"] == "64b4e8b5-0de5-401b-a21d-acc8db3b913a"


def test_chunk_and_block_sizes():
    assert P.effective_chunk_size(244, 247) == 244
    assert P.effective_chunk_size(244, 100) == 97
    assert P.effective_chunk_size(244, 247, 185) == 182
    assert P.effective_chunk_size(None, None) == 20
    # reference raises block size to at least the chunk size
    assert P.effective_block_size(240, 244, 10000) == 244
    assert P.effective_block_size(240, 20, 10000) == 240
    assert P.effective_block_size(240, 20, 100) == 100
    with pytest.raises(ValueError):
        P.effective_block_size(32, 20, 1000)
    with pytest.raises(ValueError):
        P.effective_block_size(600, 20, 1000)


# --------------------------------------------------------------------------
# State machine / fake device


def test_write_sequence_matches_reference():
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(STOCK_B, 0))
    sess = session_for(NEW, dev)  # 1565 B payload, block=244 -> 6 full + remainder 101
    upload(dev, sess)
    seq = dev.log
    assert seq[0] == ("MEM_DEV", bytes.fromhex("00000013"))
    assert seq[1] == ("GPIO_MAP", bytes.fromhex("00030605"))
    assert seq[2] == ("PATCH_LEN", struct.pack("<H", 244))
    assert seq[-2] == ("MEM_DEV", bytes.fromhex("000000fe"))
    assert seq[-1] == ("MEM_DEV", bytes.fromhex("000000fd"))
    assert names(dev).count("PATCH_LEN") == 2  # initial + last partial block
    pl = [i for i, (n, _) in enumerate(seq) if n == "PATCH_LEN"]
    assert seq[pl[1]][1] == struct.pack("<H", len(NEW) + 1 - 6 * 244)
    sent = b"".join(d for n, d in seq if n == "PATCH_DATA")
    assert sent == P.parse_image(NEW).payload


def test_exact_multiple_has_no_second_patch_len():
    # payload multiple of the block size -> PATCH_LEN written once
    raw = make_image((bytes(range(256)) * 3)[:244 * 3 - 64 - 1])
    dev = FakeDevice(bank1=None, bank2=None)
    sess = session_for(raw, dev)
    assert len(sess.payload) == 244 * 3
    upload(dev, sess)
    assert names(dev).count("PATCH_LEN") == 1


def test_small_chunks_split_blocks():
    dev = FakeDevice(bank1=None, bank2=None, pd=20, mtu=23)
    sess = session_for(NEW, dev, block=240)
    upload(dev, sess)
    assert max(len(d) for n, d in dev.log if n == "PATCH_DATA") == 20
    assert bytes(dev.banks[1]["data"]) == NEW  # blank flash -> bank 1


@pytest.mark.parametrize("b", [1, 2])
def test_forced_bank(b):
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(STOCK_B, 0))
    upload(dev, session_for(NEW, dev, bank_sel=b))
    assert dev.target == b
    assert dev.log[0] == ("MEM_DEV", struct.pack("<I", 0x13000000 | b))
    assert bytes(dev.banks[b]["data"]) == NEW
    other = 2 if b == 1 else 1
    assert dev.banks[other]["valid"]


def test_same_img_error_and_service_exit():
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(NEW, 2))
    sess = session_for(NEW, dev, bank_sel=2)
    with pytest.raises(P.SuotaError) as ei:
        upload(dev, sess)
    assert ei.value.status == 0x15 and "SAME_IMG" in str(ei.value)
    assert dev.exited and dev.log[-1] == ("MEM_DEV", bytes.fromhex("000000ff"))
    assert not dev.rebooted
    assert bytes(dev.banks[2]["data"]) == NEW  # untouched (error before erase)


def test_crc_failure_on_last_block():
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(STOCK_B, 0), corrupt_last=True)
    sess = session_for(NEW, dev)
    with pytest.raises(P.SuotaError) as ei:
        upload(dev, sess)
    assert ei.value.status == 0x04
    assert dev.exited and not dev.rebooted
    assert not dev.banks[2]["valid"]  # never marked valid
    assert dev.banks[1]["valid"]  # other bank still bootable


def test_rollback_stock_into_our_bank():
    stock = STOCK_A
    dev = FakeDevice(bank1=bank(stock, 1), bank2=bank(STOCK_B, 0))
    upload(dev, session_for(NEW, dev))  # open fw -> bank 2 (older)
    assert bytes(dev.banks[2]["data"]) == NEW
    # stock into its own bank 1 -> refused as SAME_IMG
    dev2 = FakeDevice(bank1=dev.banks[1], bank2=dev.banks[2])
    with pytest.raises(P.SuotaError) as ei:
        upload(dev2, session_for(stock, dev2, bank_sel=1))
    assert ei.value.status == 0x15
    # stock into OUR bank 2 -> accepted
    dev3 = FakeDevice(bank1=dev.banks[1], bank2=dev.banks[2])
    upload(dev3, session_for(stock, dev3, bank_sel=2))
    assert bytes(dev3.banks[2]["data"]) == stock and dev3.banks[2]["valid"]
    # auto would also work: it picks the older bank (ours has the higher id -> bank 1 is older!)
    # which holds the same stock image -> refused; hence --bank is required for rollback
    dev4 = FakeDevice(bank1=dev.banks[1], bank2=dev.banks[2])
    with pytest.raises(P.SuotaError):
        upload(dev4, session_for(stock, dev4, bank_sel=0))


def test_first_block_smaller_than_header_never_sent():
    dev = FakeDevice()
    sess = session_for(NEW, dev)
    sess.blocks = [sess.payload[:32]] + [sess.payload[32:]]  # tampered plan
    with pytest.raises(P.PlanError, match="first block"):
        P.validate_session(sess)
    with pytest.raises(P.PlanError, match="first block"):
        upload(dev, sess)  # the runtime guard stops it too
    assert ("PATCH_LEN", struct.pack("<H", 32)) not in dev.log
    assert "PATCH_DATA" not in names(dev)
    assert dev.exited  # SERVICE_EXIT sent


def test_silent_device_times_out(monkeypatch):
    monkeypatch.setattr(U, "FIRST_BLOCK_TIMEOUT", 0.05)
    dev = FakeDevice(silent=True)
    with pytest.raises(P.SuotaError, match="timeout"):
        upload(dev, session_for(NEW, dev))
    assert dev.exited


def test_transport_error_aborts_cleanly():
    dev = FakeDevice(bank1=None, bank2=None, fail_write_at=6)
    with pytest.raises(P.SuotaError, match="transport"):
        upload(dev, session_for(NEW, dev))
    assert dev.exited  # SERVICE_EXIT attempted after the failed write


def test_no_reboot():
    dev = FakeDevice()
    upload(dev, session_for(NEW, dev), reboot=False)
    assert not dev.rebooted and dev.log[-1] == ("MEM_DEV", bytes.fromhex("000000fe"))


def test_not_ready_is_retried(monkeypatch):
    # open firmware: MEM_DEV refused while its background CRC check of the banks runs
    monkeypatch.setattr(U, "NOT_READY_DELAY", 0.0)
    dev = FakeDevice(not_ready=2)
    logs = []
    run(U.run_upload(dev, session_for(NEW, dev), log=logs.append))
    starts = [d for n, d in dev.log if n == "MEM_DEV" and d[3] == 0x13]
    assert len(starts) == 3 and dev.rebooted and not dev.exited
    assert sum("CRC check not finished" in x for x in logs) == 2
    assert bytes(dev.banks[dev.target]["data"]) == NEW


def test_not_ready_gives_up(monkeypatch):
    monkeypatch.setattr(U, "NOT_READY_DELAY", 0.0)
    dev = FakeDevice(not_ready=100)
    with pytest.raises(P.SuotaError) as ei:
        upload(dev, session_for(NEW, dev))
    assert ei.value.status == P.ST_NOT_READY and "NOT_READY" in str(ei.value)
    assert set(names(dev)) == {"MEM_DEV"} and dev.exited
    assert len(dev.log) == U.NOT_READY_RETRIES + 2      # starts + SERVICE_EXIT


def test_not_ready_only_before_any_write():
    s = P.SuotaSession(P.parse_image(NEW), 0, 244, 240)
    s.start()
    s.on_status(P.ST_NOT_READY)
    assert s.failed and s.not_ready
    s.restart()
    assert s.state == P.S_NEW and s.start()[0].char == "MEM_DEV"
    s.on_status(P.ST_IMG_STARTED)
    s.on_status(P.ST_CMP_OK)
    s.on_status(P.ST_NOT_READY)       # after a block: an error like any other
    assert s.failed and not s.not_ready
    assert "retry" in P.status_name(P.ST_NOT_READY)


def test_unexpected_status_fails():
    s = P.SuotaSession(P.parse_image(NEW), 0, 244, 240)
    s.start()
    s.on_status(0x02)  # CMP_OK before IMG_STARTED
    assert s.failed and s.error.status == 0x02


def test_midblock_error_stops_sending():
    class Mid(FakeDevice):
        async def write(self, uuid, data, response):
            await super().write(uuid, data, response)
            if len(self.log) == 5:  # after 2nd data write of the first block
                self.cb(bytes([0x05]))
    dev = Mid(pd=100, mtu=103)
    with pytest.raises(P.SuotaError) as ei:
        upload(dev, session_for(NEW, dev))
    assert ei.value.status == 0x05
    assert names(dev).count("PATCH_DATA") < 5


# --------------------------------------------------------------------------
# CLI


def run_cli(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = U.main(argv)
    return rc, buf.getvalue()


def test_cli_dry_run(tmp_path):
    f = tmp_path / "x.img"
    f.write_bytes(NEW)
    rc, out = run_cli(["--image", str(f), "--dry-run", "--bank", "2"])
    assert rc == 0
    assert "DRY RUN" in out and "00000013" not in out.split("MEM_DEV")[0]
    assert "write        MEM_DEV    [  4 B] 02000013" in out
    assert "GPIO_MAP" in out and "00030605" in out
    assert "000000fe" in out and "000000fd" in out
    assert "write-no-rsp PATCH_DATA" in out


def test_cli_dry_run_no_reboot(tmp_path):
    f = tmp_path / "x.img"
    f.write_bytes(NEW)
    rc, out = run_cli(["--image", str(f), "--dry-run", "--no-reboot"])
    assert rc == 0 and "000000fd" not in out


def test_cli_rejects_bad_image(tmp_path, capsys):
    f = tmp_path / "bad.img"
    f.write_bytes(NEW[:-5])
    rc = U.main(["--image", str(f), "--dry-run"])
    assert rc == 2
    assert "rejected" in capsys.readouterr().err


def test_cli_requires_address_without_dry_run(tmp_path):
    f = tmp_path / "x.img"
    f.write_bytes(NEW)
    with pytest.raises(SystemExit):
        U.parse_args(["--image", str(f)])


# --------------------------------------------------------------------------
# BOOT_STATUS parsing and bank policy


def bs_bytes(running=1, rid=2, other_valid=1, oid=1, ver=b"0097", flags=0, ver_len=1):
    return bytes([ver_len, running, rid, other_valid, oid]) + ver.ljust(16, b"\x00") + bytes([flags])


def bs2_bytes(running=2, rid=3, other_valid=1, oid=2, flags=3, off1=0x8000, off2=0x20000,
              gflags=0x0F, reason=0, used=7, streak=1):
    return (bs_bytes(running, rid, other_valid, oid, flags=flags, ver_len=2)
            + off1.to_bytes(4, "little") + off2.to_bytes(4, "little")
            + bytes([gflags, reason, used, streak]))


def test_boot_status_parse_v2():
    st = P.parse_boot_status(bs2_bytes())
    assert st.fmt == 2 and (st.running_bank, st.other_bank) == (2, 1)
    assert st.other_valid and st.other_version == "0097" and st.gesture_armed and st.survived
    assert (st.offset1, st.offset2) == (0x8000, 0x20000)
    assert st.guard_active and st.reason == 0 and st.attempts_used == 7 and st.fail_streak == 1
    d = st.describe()
    assert "0x08000 / 0x20000" in d and "ACTIVE" in d
    st = P.parse_boot_status(bs2_bytes(gflags=0x08, reason=3))
    assert st.guard_active is False and "not bootable" in st.describe()
    st = P.parse_boot_status(bs2_bytes(reason=42, gflags=0))
    assert "code 42" in st.describe()
    # the format-1 prefix of a format-2 value parses to the same common fields
    v2 = bs2_bytes()
    st1 = P.parse_boot_status(bytes([1]) + v2[1:22])
    assert st1.fmt == 1 and st1.offset1 is None and st1.guard_active is None
    assert (st1.running_bank, st1.other_version, st1.survived) == (2, "0097", True)
    # format-2 bank policy behaves like format 1
    assert P.resolve_bank("safe", P.parse_boot_status(v2))[0] == 2


def test_boot_status_parse():
    st = P.parse_boot_status(bs_bytes(running=2, rid=3, oid=2, flags=3))
    assert (st.running_bank, st.other_bank, st.running_imageid, st.other_imageid) == (2, 1, 3, 2)
    assert st.other_valid and st.other_version == "0097" and st.gesture_armed and st.survived
    assert "running bank: 2" in st.describe() and "0097" in st.describe()


@pytest.mark.parametrize("data,msg", [
    (b"", "too short"),
    (bs_bytes()[:21], "too short"),
    (bs_bytes(ver_len=3), "format version"),
    (bs_bytes(ver_len=2), "format 2 too short"),
    (bs_bytes(running=3), "running bank"),
    (bs_bytes(other_valid=2), "valid flag"),
])
def test_boot_status_malformed(data, msg):
    with pytest.raises(P.BootStatusError, match=msg):
        P.parse_boot_status(data)


@pytest.mark.parametrize("running,keep", [(1, 2), (2, 1)])
def test_safe_uses_running_bank(running, keep):
    st = P.parse_boot_status(bs_bytes(running=running))
    bank, notes = P.resolve_bank("safe", st)
    assert bank == running
    assert any(f"keeping other bank {keep}: version 0097" in n for n in notes)


def test_safe_without_boot_status_is_auto():
    bank, notes = P.resolve_bank("safe", None)
    assert bank == 0 and notes


def test_safe_unknown_running_bank_refused():
    st = P.parse_boot_status(bs_bytes(running=0))
    with pytest.raises(P.BankPolicyError, match="unknown"):
        P.resolve_bank("safe", st)


def test_explicit_other_bank_needs_override():
    st = P.parse_boot_status(bs_bytes(running=1))
    with pytest.raises(P.BankPolicyError, match="allow-overwrite-other"):
        P.resolve_bank("2", st)
    assert P.resolve_bank("2", st, True)[0] == 2
    assert P.resolve_bank("1", st)[0] == 1  # running bank: fine
    # other bank not valid -> nothing to protect
    st2 = P.parse_boot_status(bs_bytes(running=1, other_valid=0))
    assert P.resolve_bank("2", st2)[0] == 2
    # other bank failed its CRC -> the same, but only if it is known which one that is
    st2 = P.parse_boot_status(bs2_bytes(running=1, gflags=0x81))
    assert P.resolve_bank("2", st2)[0] == 2 and P.resolve_bank("auto", st2)[0] == 0
    for gflags in (0x01, 0x41):         # not checked yet, or intact
        with pytest.raises(P.BankPolicyError, match="allow-overwrite-other"):
            P.resolve_bank("2", P.parse_boot_status(bs2_bytes(running=1, gflags=gflags)))
    with pytest.raises(P.BankPolicyError):
        P.resolve_bank("2", P.parse_boot_status(bs2_bytes(running=0, gflags=0x81)))
    # no BOOT_STATUS (stock) -> explicit banks pass through
    assert P.resolve_bank("2", None)[0] == 2
    # unknown running bank + valid other: any explicit bank needs the override
    st3 = P.parse_boot_status(bs_bytes(running=0))
    with pytest.raises(P.BankPolicyError):
        P.resolve_bank("1", st3)


def test_auto_with_boot_status():
    # running is newer -> auto would hit the other (older) bank: refuse
    st = P.parse_boot_status(bs_bytes(running=2, rid=5, oid=1))
    with pytest.raises(P.BankPolicyError):
        P.resolve_bank("auto", st)
    assert P.resolve_bank("auto", st, True)[0] == 0
    # running is the older one -> auto targets it: allowed
    st = P.parse_boot_status(bs_bytes(running=2, rid=1, oid=5))
    assert P.resolve_bank("auto", st)[0] == 0


# --------------------------------------------------------------------------
# CLI flows through a fake device


@pytest.fixture
def fake_cli(monkeypatch):
    holder = {}

    holder["queue"] = []  # devices (or exceptions) for later connections, e.g. rollback verification
    holder["connects"] = 0      # and holder["then"]: the device after the last one of the queue

    @contextlib.asynccontextmanager
    async def ct(a, timeout=None):
        holder["connects"] += 1
        if holder["connects"] == 1 or not holder["queue"]:
            if holder["connects"] > 1 and holder.get("no_reconnect"):
                raise ConnectionError("device not found")
            yield holder["dev"] if holder["connects"] == 1 else holder.get("then", holder["dev"])
            return
        nxt = holder["queue"].pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        yield nxt
    monkeypatch.setattr(U, "connect_transport", ct)
    real_amain = U.amain

    async def amain(a):  # each CLI run starts with the primary device
        holder["connects"] = 0
        return await real_amain(a)
    monkeypatch.setattr(U, "amain", amain)
    for k in ("ROLLBACK_ATT_GRACE", "ROLLBACK_DROP_WAIT", "ROLLBACK_FIRST_DELAY", "ROLLBACK_RETRY_DELAY",
              "CRC_WAIT_TIMEOUT", "CRC_WAIT_POLL", "NOT_READY_DELAY"):
        monkeypatch.setattr(U, k, 0.0)
    return holder


def write_img(tmp_path, data=NEW):
    f = tmp_path / "x.img"
    f.write_bytes(data)
    return str(f)


def test_cli_upload_safe_on_our_firmware(fake_cli, tmp_path, capsys):
    # our fw running from bank 2, stock in bank 1 (CRC-verified) -> upload must go to bank 2
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(STOCK_B, 2),
                     boot_status=bs2_bytes(running=2, rid=2, oid=1, gflags=0x41))
    fake_cli["dev"] = dev
    rc = U.main(["--address", "X", "--image", write_img(tmp_path), "--yes"])
    out = capsys.readouterr().out
    assert rc == 0
    assert dev.log[0] == ("MEM_DEV", struct.pack("<I", 0x13000002))
    assert "keeping other bank 1: version 0097" in out
    assert bytes(dev.banks[1]["data"]) == STOCK_A and bytes(dev.banks[2]["data"]) == NEW


def test_cli_upload_waits_for_the_crc_check(fake_cli, tmp_path, monkeypatch, capsys):
    # right after boot: BOOT_STATUS shows neither bit6 nor bit7 until the background check
    # of the other bank finished; the uploader waits for it instead of refusing
    monkeypatch.setattr(U, "CRC_WAIT_TIMEOUT", 5.0)
    early = bs2_bytes(running=2, rid=2, oid=1, gflags=0x07)
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(STOCK_B, 2),
                     boot_status=[early, early, bs2_bytes(running=2, rid=2, oid=1, gflags=0x47)])
    fake_cli["dev"] = dev
    rc = U.main(["--address", "X", "--image", write_img(tmp_path), "--yes"])
    out = capsys.readouterr().out
    assert rc == 0 and dev.boot_status_reads == 3 and "Waiting for the firmware's CRC check" in out
    assert bytes(dev.banks[2]["data"]) == NEW
    # never reported: the plan refuses as before (running bank needs a verified fallback)
    fake_cli["dev"] = dev = FakeDevice(boot_status=early)
    monkeypatch.setattr(U, "CRC_WAIT_TIMEOUT", 0.0)
    assert U.main(["--address", "X", "--image", write_img(tmp_path), "--yes"]) == 2
    assert dev.log == [] and "not (yet) reported CRC-verified" in capsys.readouterr().err


def test_cli_upload_stock_firmware_uses_auto(fake_cli, tmp_path):
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=None)
    fake_cli["dev"] = dev
    assert U.main(["upload", "--address", "X", "--image", write_img(tmp_path), "--yes"]) == 0
    assert dev.log[0] == ("MEM_DEV", struct.pack("<I", 0x13000000))
    assert bytes(dev.banks[1]["data"]) == STOCK_A and bytes(dev.banks[2]["data"]) == NEW


def test_cli_other_bank_refused_without_override(fake_cli, tmp_path, capsys):
    dev = FakeDevice(boot_status=bs_bytes(running=2, rid=2, oid=1))
    fake_cli["dev"] = dev
    argv = ["--address", "X", "--image", write_img(tmp_path), "--yes", "--bank", "1"]
    assert U.main(argv) == 2
    assert dev.log == [] and "allow-overwrite-other" in capsys.readouterr().err
    assert U.main(argv + ["--allow-overwrite-other"]) == 0
    assert dev.log[0] == ("MEM_DEV", struct.pack("<I", 0x13000001))


FLIPPED = 1000                  # offset of the damaged byte


def damaged(img: bytes, image_id=1):
    """A bank with the good header of ``img`` and one flipped bit in its code."""
    b = bank(img, image_id)
    b["data"][FLIPPED] ^= 0x10
    return b


OTHER_DAMAGED = bs2_bytes(running=2, rid=2, oid=1, gflags=0x81)
STARTS = struct.pack("<I", 0x13000001), struct.pack("<I", 0x13000000)


@pytest.mark.parametrize("late_exit", [None, "subscribe", "start"])
@pytest.mark.parametrize("option,start", [("1", STARTS[0]), ("auto", STARTS[1])])
def test_cli_exact_copy_into_a_damaged_bank(fake_cli, tmp_path, capsys, option, start, late_exit):
    """The receiver compares only the headers and refuses the copy that would repair the bank:
    the second try has another build time. No --allow-overwrite-other for a damaged bank.
    As on a clock: the banks are checked again first, and SRV_EXIT can arrive late."""
    dev = FakeDevice(bank1=damaged(STOCK_A), bank2=bank(NEW, 2), boot_status=OTHER_DAMAGED,
                     late_exit=late_exit, recheck=2)
    if option == "auto":        # as the firmware does with a bank that holds nothing bootable
        real = dev._mem_dev
        dev._mem_dev = lambda v: real(v | 1 if v >> 24 == 0x13 else v)
    fake_cli["dev"] = dev
    assert U.main(["--address", "X", "--image", write_img(tmp_path, STOCK_A), "--yes", "--bank", option]) == 0
    out = capsys.readouterr().out
    assert [d for n, d in dev.log if n == "MEM_DEV"] == [start, P.u32(P.CMD_SERVICE_EXIT), *[start] * 3,
                                                         P.u32(P.CMD_IMG_END), P.u32(P.CMD_REBOOT)]
    assert "SAME_IMG_ERR" in out and "trying again" in out and out.rstrip().endswith("SUCCESS")
    assert ("of the session before, ignored" in out) == bool(late_exit)
    got = bytes(dev.banks[1]["data"])
    assert got[P.HEADER_SIZE:] == STOCK_A[P.HEADER_SIZE:] and dev.banks[1]["valid"] and dev.rebooted
    assert [i for i in range(len(got)) if got[i] != STOCK_A[i]] == [P.TIMESTAMP_OFFSET]
    assert P.parse_image(got).info.version == "0097"
    assert bytes(dev.banks[2]["data"]) == NEW


@pytest.mark.parametrize("late_exit", [None, "subscribe", "start"])
@pytest.mark.parametrize("fault,text", [
    ("header", "INVAL_IMG_SIZE"), ("start", "INVAL_IMG_BANK"), ("silent", "timeout"), ("link", "link lost"),
    ("same", "SAME_IMG_ERR")])
def test_cli_second_try_fails(fake_cli, tmp_path, simulated_time, capsys, fault, text, late_exit):
    """An error of the second try is reported, also right behind the late SRV_EXIT of the first,
    and there is no third try."""
    class Dev(FakeDevice):
        def _mem_dev(self, v):
            second = self.exited and v >> 24 == 0x13
            if second and fault == "link":
                raise ConnectionError("link lost")
            if second and fault in ("start", "silent"):
                self._late("start")
                return self._n(0x11) if fault == "start" else None
            super()._mem_dev(v)

        def _headers(self, blk):
            return (0x13 if fault == "header" else 0x15) if self.exited else super()._headers(blk)
    dev = Dev(bank1=damaged(STOCK_A), bank2=bank(NEW, 2), boot_status=OTHER_DAMAGED, late_exit=late_exit)
    before = bytes(dev.banks[1]["data"])
    fake_cli["dev"] = dev
    assert U.main(["--address", "X", "--image", write_img(tmp_path, STOCK_A), "--yes", "--bank", "1"]) == 1
    assert text in capsys.readouterr().err
    exit_ = P.u32(P.CMD_SERVICE_EXIT)
    assert [d for n, d in dev.log if n == "MEM_DEV"] == [STARTS[0], exit_, STARTS[0], exit_]
    assert bytes(dev.banks[1]["data"]) == before and not dev.rebooted


@pytest.mark.parametrize("how", ["hangs", "fails"])
@pytest.mark.parametrize("step", ["SERVICE_EXIT", "unsubscribe"])
def test_cli_no_second_try_unless_the_first_has_ended(fake_cli, tmp_path, simulated_time, capsys, step, how):
    """It could still end during the second try, and would cancel or silence that one."""
    async def fault():
        await asyncio.sleep(3600 if how == "hangs" else 0)
        raise RuntimeError("GATT error")

    class Dev(FakeDevice):
        async def write(self, uuid, data, response):
            if step == "SERVICE_EXIT" and data == P.u32(P.CMD_SERVICE_EXIT):
                await fault()
            await super().write(uuid, data, response)

        async def stop_notify(self, uuid):
            if step == "unsubscribe":
                await fault()
    argv = ["--address", "X", "--image", write_img(tmp_path, STOCK_A), "--yes", "--bank", "1"]
    fake_cli["dev"] = dev = Dev(bank1=damaged(STOCK_A), bank2=bank(NEW, 2), boot_status=OTHER_DAMAGED)
    assert U.main(argv) == 1
    assert [d for n, d in dev.log if n == "MEM_DEV" and d[3] == 0x13] == [STARTS[0]]
    assert "run the same command again" in capsys.readouterr().err
    fake_cli["dev"] = FakeDevice(bank1=dev.banks[1], bank2=dev.banks[2], boot_status=OTHER_DAMAGED)
    assert U.main(argv) == 0


def test_cli_second_try_without_reboot(fake_cli, tmp_path, capsys):
    fake_cli["dev"] = dev = FakeDevice(bank1=damaged(STOCK_A), bank2=bank(NEW, 2), boot_status=OTHER_DAMAGED)
    assert U.main(["--address", "X", "--image", write_img(tmp_path, STOCK_A), "--yes", "--bank", "1",
                   "--no-reboot"]) == 0
    assert "not rebooted" in capsys.readouterr().out and dev.banks[1]["valid"] and not dev.rebooted


def test_srv_exit_after_the_start_is_an_error():
    s = FakeDevice()
    real = s._block
    s._block = lambda blk: s._n(0x03) if s.img_idx else real(blk)
    with pytest.raises(P.SuotaError, match="SRV_EXIT"):
        upload(s, session_for(NEW, s))


def assert_same_image_refused(fake_cli, tmp_path, dev, *options):
    before = bytes(dev.banks[1]["data"])
    fake_cli["dev"] = dev
    rc = U.main(["--address", "X", "--image", write_img(tmp_path, STOCK_A), "--yes", "--bank", "1", *options])
    starts = [d for n, d in dev.log if n == "MEM_DEV" and d[3] == 0x13]
    assert rc == 1
    assert len(starts) == 1
    assert not dev.rebooted
    assert bytes(dev.banks[1]["data"]) == before


@pytest.mark.parametrize("status", [
    None,                                                       # stock firmware: nothing known
    bs_bytes(running=2, rid=2, oid=1),                          # format 1: no CRC result
    bs2_bytes(running=2, rid=2, oid=1, gflags=0x41),            # an intact duplicate
])
def test_cli_same_image_not_retried(fake_cli, tmp_path, capsys, status):
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(NEW, 2), boot_status=status)
    assert_same_image_refused(fake_cli, tmp_path, dev, "--allow-overwrite-other")
    assert "SAME_IMG_ERR" in capsys.readouterr().err


def test_cli_damaged_bank_with_another_version_not_retried(fake_cli, tmp_path, capsys):
    """BOOT_STATUS names another version than the image, so the refusal is not understood."""
    status = bytearray(OTHER_DAMAGED)
    status[5:9] = b"0090"
    dev = FakeDevice(bank1=damaged(STOCK_A), bank2=bank(NEW, 2), boot_status=bytes(status))
    assert_same_image_refused(fake_cli, tmp_path, dev)
    assert "SAME_IMG_ERR" in capsys.readouterr().err


def test_is_damaged_copy_and_other_timestamp():
    img = P.parse_image(STOCK_A)
    twin = P.with_other_timestamp(img)
    assert twin.info.timestamp == img.info.timestamp ^ 1 and twin.info.crc32 == img.info.crc32
    assert twin.data[32:] == img.data[32:] and P.with_other_timestamp(twin).data == img.data
    st = P.parse_boot_status(OTHER_DAMAGED)
    assert P.is_damaged_copy(img, st) and not P.is_damaged_copy(P.parse_image(NEW), st)
    for other in (None, P.parse_boot_status(bs_bytes()), P.parse_boot_status(bs2_bytes(gflags=0x41)),
                  P.parse_boot_status(bs2_bytes(gflags=0x01)),
                  P.parse_boot_status(bs2_bytes(gflags=0x81, other_valid=0)),
                  P.parse_boot_status(bs2_bytes(gflags=0x81, running=0))):     # which bank is it?
        assert not P.is_damaged_copy(img, other)


TWINS = b"00\x0197", b"00\x0297"               # both are printed as "00?97"


def test_is_damaged_copy_compares_the_bytes_of_the_version():
    status = bytearray(OTHER_DAMAGED)
    status[5:21] = TWINS[0].ljust(16, b"\xff")  # the padding does not count
    st = P.parse_boot_status(bytes(status))
    images = [P.parse_image(synth(version=v)) for v in TWINS]
    assert {i.info.version for i in images} == {st.other_version} == {"00?97"}
    assert [P.is_damaged_copy(i, st) for i in images] == [True, False]
    status[5:21] = b"0097\0" + b"\xff" * 11    # as in the header of the stock image
    assert P.parse_boot_status(bytes(status)).other_version_raw == b"0097"
    status[20] = 0x31                           # not padding: another version
    st = P.parse_boot_status(bytes(status))
    assert st.other_version.startswith("0097?") and not P.is_damaged_copy(P.parse_image(synth(version=b"0097")), st)


def test_cli_malformed_boot_status_and_unknown_bank(fake_cli, tmp_path, capsys):
    img = write_img(tmp_path)
    fake_cli["dev"] = FakeDevice(boot_status=b"\x01\x01")
    assert U.main(["--address", "X", "--image", img, "--yes"]) == 2
    assert "too short" in capsys.readouterr().err
    fake_cli["dev"] = dev = FakeDevice(boot_status=bs_bytes(running=0))
    assert U.main(["--address", "X", "--image", img, "--yes"]) == 2
    assert "unknown" in capsys.readouterr().err and dev.log == []


def test_cli_status(fake_cli, capsys):
    fake_cli["dev"] = FakeDevice(boot_status=bs_bytes(running=1, rid=2, oid=1, flags=1))
    assert U.main(["status", "--address", "X"]) == 0
    out = capsys.readouterr().out
    assert "running bank: 1" in out and "0097" in out and "armed: yes" in out
    fake_cli["dev"] = FakeDevice()
    assert U.main(["status", "--address", "X"]) == 0
    assert "No BOOT_STATUS" in capsys.readouterr().out


def test_cli_rollback(fake_cli, monkeypatch, capsys):
    dev = FakeDevice(boot_status=bs_bytes())
    fake_cli["dev"] = dev
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    assert U.main(["rollback", "--address", "X"]) == 3 and dev.control == []
    monkeypatch.setattr("builtins.input", lambda *_: (_ for _ in ()).throw(AssertionError("prompted")))
    fake_cli["queue"] = [FakeDevice()]  # comes back as stock
    assert U.main(["rollback", "--address", "X", "--yes"]) == 0
    assert dev.control == [b"ROLLBACK"]
    # stock firmware / no valid other bank: refused
    fake_cli["dev"] = dev2 = FakeDevice()
    assert U.main(["rollback", "--address", "X", "--yes"]) == 1 and dev2.control == []
    fake_cli["dev"] = dev3 = FakeDevice(boot_status=bs_bytes(other_valid=0))
    assert U.main(["rollback", "--address", "X", "--yes"]) == 1 and dev3.control == []


def test_cli_backward_compat_and_help(tmp_path):
    a = U.parse_args(["--image", write_img(tmp_path), "--dry-run"])
    assert a.cmd == "upload" and a.bank == "safe"
    with pytest.raises(SystemExit):
        U.parse_args(["status"])


# --------------------------------------------------------------------------
# Plan validation (guard)


def good_events(img_bytes=NEW, chunk=100, block=240, bank_sel=0, reboot=True):
    s = P.SuotaSession(P.parse_image(img_bytes), bank_sel, chunk, block)
    return s, P.simulate_events(s, reboot)


def W(char, data, response=True):
    return P.Write(char, data, response, char)


def test_validator_accepts_good_plans():
    for chunk, block in ((100, 240), (20, 64), (244, 240), (244, 512)):
        s, ev = good_events(chunk=chunk, block=block)
        g = P.validate_writes(ev, s.image, 0)
        assert g.end_acked and g.rebooted
    s, ev = good_events(reboot=False)
    assert not P.validate_writes(ev, s.image).rebooted
    # SERVICE_EXIT is always allowed
    P.validate_writes(ev[:7] + [W("MEM_DEV", P.u32(P.CMD_SERVICE_EXIT))], s.image, complete=False)


def _drop(ev, pred, which=0):
    idx = [i for i, e in enumerate(ev) if pred(e)][which]
    return ev[:idx] + ev[idx + 1:]


def _is_w(char, data=None):
    return lambda e: isinstance(e, P.Write) and e.char == char and (data is None or e.data == data)


def _replace(ev, pred, new, which=0):
    idx = [i for i, e in enumerate(ev) if pred(e)][which]
    return ev[:idx] + [new] + ev[idx + 1:]


IMG_END_W = P.u32(P.CMD_IMG_END)


@pytest.mark.parametrize("mutate,msg", [
    (lambda ev: _replace(ev, _is_w("MEM_DEV"), W("MEM_DEV", P.u32(0x13000003))), "invalid MEM_DEV"),
    (lambda ev: _replace(ev, _is_w("MEM_DEV"), W("MEM_DEV", P.u32(0x12000000))), "not allowed"),
    (lambda ev: [W("MEM_DEV", P.u32(0x13000000))] + ev, "only once"),
    (lambda ev: _replace(ev, _is_w("MEM_DEV"), W("MEM_DEV", P.u32(0xFC000000))), "not allowed"),
    (lambda ev: _replace(ev, _is_w("GPIO_MAP"), W("GPIO_MAP", P.u32(0x05060301))), "GPIO_MAP"),
    (lambda ev: _drop(ev, _is_w("GPIO_MAP")), "GPIO_MAP"),
    (lambda ev: _replace(ev, _is_w("PATCH_LEN"), W("PATCH_LEN", P.u16(600))), "receiver buffer"),
    (lambda ev: _replace(ev, _is_w("PATCH_LEN"), W("PATCH_LEN", P.u16(32))), "first block"),
    (lambda ev: _drop(ev, _is_w("PATCH_LEN"), -1), "PATCH_LEN must be rewritten"),
    (lambda ev: _drop(ev, lambda e: e == P.ST_CMP_OK, 2), "acknowledged"),
    (lambda ev: _drop(ev, lambda e: e == P.ST_CMP_OK, -2), "IMAGE END before"),
    (lambda ev: _drop(ev, lambda e: e == P.ST_CMP_OK, -1), "REBOOT before"),
    (lambda ev: _drop(ev, _is_w("PATCH_DATA"), -1), "IMAGE END before"),
    (lambda ev: _replace(ev, _is_w("PATCH_DATA"), W("PATCH_DATA", b"\x70\x51" + bytes(98), False)), "does not match"),
    (lambda ev: _replace(ev, _is_w("PATCH_DATA"), P.Write("PATCH_DATA", ev[4].data, True, "x")), "without-response"),
    (lambda ev: _replace(ev, _is_w("MEM_DEV", IMG_END_W), W("MEM_DEV", IMG_END_W[:3])), "4-byte"),
    (lambda ev: ev[:6] + [W("MEM_DEV", P.u32(P.CMD_SERVICE_EXIT)), W("PATCH_LEN", P.u16(240))], "after SERVICE_EXIT"),
    (lambda ev: ev + [W("MEM_DEV", P.u32(P.CMD_REBOOT))], "after SERVICE_EXIT or REBOOT"),
    (lambda ev: ev[:5] + [W("PATCH_LEN", P.u16(240))] + ev[5:], "in flight"),
    (lambda ev: ev[:-1] + [P.Write("CONTROL", b"ROLLBACK", True, "x")], "unexpected characteristic"),
])
def test_validator_catches_malformed(mutate, msg):
    s, ev = good_events(chunk=100, block=240)  # PATCH_LEN, then 100+100+40 per block
    assert ev[0].char == "MEM_DEV" and ev[2].char == "GPIO_MAP" and ev[3].char == "PATCH_LEN"
    with pytest.raises(P.PlanError, match=msg):
        P.validate_writes(mutate(ev), s.image)


def test_validator_bank_mismatch_and_incomplete():
    s, ev = good_events(bank_sel=1)
    with pytest.raises(P.PlanError, match="planned bank"):
        P.validate_writes(ev, s.image, bank=2)
    with pytest.raises(P.PlanError, match="incomplete"):
        P.validate_writes(ev[:10], s.image)


def test_invalid_bank_never_sent():
    with pytest.raises(ValueError):
        P.SuotaSession(P.parse_image(NEW), 3)
    dev = FakeDevice(bank1=bank(STOCK_A, 1), bank2=bank(STOCK_B, 0))
    sess = session_for(NEW, dev)
    sess.mem_dev = 0x13000003  # tampered: no such bank
    with pytest.raises(P.PlanError, match="invalid MEM_DEV"):
        P.validate_session(sess)
    with pytest.raises(P.PlanError, match="invalid MEM_DEV"):
        upload(dev, sess)
    assert all(not (n == "MEM_DEV" and d[3] == 0x13) for n, d in dev.log)
    assert dev.log == [("MEM_DEV", P.u32(P.CMD_SERVICE_EXIT))]


def test_guard_stops_tampered_gpio_map_at_runtime():
    dev = FakeDevice()
    sess = session_for(NEW, dev)
    sess.gpio_map = 0x01020304
    with pytest.raises(P.PlanError, match="GPIO_MAP"):
        upload(dev, sess)
    assert dev.gpio is None and dev.exited


def test_dry_run_runs_the_guard(tmp_path, monkeypatch):
    f = tmp_path / "x.img"
    f.write_bytes(NEW)
    real = P.SuotaSession.__init__

    def bad_init(self, *a, **k):
        real(self, *a, **k)
        self.gpio_map = 0x0
    monkeypatch.setattr(P.SuotaSession, "__init__", bad_init)
    rc, out = run_cli(["--image", str(f), "--dry-run"])
    assert rc == 2 and "GPIO_MAP" not in out.split("DRY RUN")[-1]


# --------------------------------------------------------------------------
# XOR-only last block (SDK receiver bug ii)


def multiple_image(n):
    return make_image(bytes((i * 13) & 0xFF for i in range(n - 64)))


@pytest.mark.parametrize("file_len,pd,mtu,block", [
    (244 * 30, 244, 247, 240),   # chunk 244 raises the block to 244
    (240 * 30, 20, 23, 240),     # small MTU: block 240
    (244 * 7 * 61, 244, 247, 244),
    (512 * 20, 244, 247, 512),
])
def test_xor_only_last_block_avoided(file_len, pd, mtu, block):
    raw = multiple_image(file_len)
    chunk = P.effective_chunk_size(pd, mtu)
    b0 = P.effective_block_size(block, chunk, file_len + 1)
    assert P.last_block_xor_only(file_len, b0)
    dev = FakeDevice(pd=pd, mtu=mtu)
    sess = session_for(raw, dev, block=block)
    assert sess.block_size < b0 and sess.block_size >= P.HEADER_SIZE
    assert sess.chunk_size <= sess.block_size
    assert len(sess.blocks[-1]) >= 2
    assert sess.plan_notes and "XOR" in sess.plan_notes[0]
    upload(dev, sess)
    assert bytes(dev.banks[1]["data"]) == raw and not dev.zero_len_write


def test_unadjusted_xor_only_plan_refused():
    raw = multiple_image(244 * 10)
    dev = FakeDevice()
    sess = session_for(raw, dev)
    sess.block_size = 244
    sess.blocks = [sess.payload[i:i + 244] for i in range(0, len(sess.payload), 244)]
    assert sess.blocks[-1] == sess.payload[-1:]
    with pytest.raises(P.PlanError, match="only the XOR byte"):
        P.validate_session(sess)
    with pytest.raises(P.PlanError, match="only the XOR byte"):
        upload(dev, sess)
    assert not dev.zero_len_write and dev.exited


def test_xor_only_refused_when_strict():
    with pytest.raises(P.PlanError, match="strict-block-size"):
        P.plan_block_size(244, 244, 244 * 10, adjust=False)
    assert P.plan_block_size(244, 244, 244 * 10 + 5, adjust=False) == (244, 244, [])
    # nothing in 64..66 works: search upward
    b, c, notes = P.plan_block_size(66, 20, _lcm_64_to(66), adjust=True)
    assert b == 67 and c == 20 and "66 -> 67" in notes[0]
    # tiny image: 128 B with block 64 -> 65
    assert P.plan_block_size(64, 1, 128)[0] == 65


def test_xor_only_no_valid_size(monkeypatch):
    monkeypatch.setattr(P, "RECEIVER_BUFFER", 66)
    with pytest.raises(P.PlanError, match="no block size"):
        P.plan_block_size(66, 20, _lcm_64_to(66), adjust=True)


def _lcm_64_to(hi):
    import math
    v = 1
    for b in range(64, hi + 1):
        v = v * b // math.gcd(v, b)
    return v


def test_xor_only_cli_strict_and_auto(tmp_path):
    f = tmp_path / "m.img"
    f.write_bytes(multiple_image(244 * 20))
    rc, out = run_cli(["--image", str(f), "--dry-run", "--block-size", "244", "--strict-block-size"])
    assert rc == 2
    rc, out = run_cli(["--image", str(f), "--dry-run", "--block-size", "244"])
    assert rc == 0 and "block size 244 -> 243" in out
    assert "PATCH_LEN  [  2 B] f300" in out


# --------------------------------------------------------------------------
# Image size and bank capacity


def test_size_limit_with_unknown_layout():
    ok = P.parse_image(synth(P.STOCK_CODE_SIZE))
    big = P.parse_image(synth(P.STOCK_CODE_SIZE + 1))
    for st in (None, P.parse_boot_status(bs_bytes(running=1, other_valid=0))):
        assert any("stock" in n for n in P.check_upload(ok, 0, st))
        with pytest.raises(P.BankPolicyError, match="exceeds the stock"):
            P.check_upload(big, 0, st)
        with pytest.raises(P.BankPolicyError, match="exceeds the stock"):
            P.check_upload(big, 2, st)


@pytest.mark.skipif(not os.path.exists(STOCK_IMG), reason="stock image not present")
def test_stock_image_passes_size_limit():
    img = P.parse_image(open(STOCK_IMG, "rb").read())
    assert img.info.code_size == P.STOCK_CODE_SIZE
    P.check_upload(img, 0, None)


def test_bank_window():
    assert P.bank_window(0x8000, 0x20000) == 0x17000            # 64 + 0x16000, rounded up
    assert P.bank_window(0x20000, 0x8000) == 0x16000            # Xiaomi data from 0x36000
    assert P.bank_window(0x4000, 0x1F000) == 0x17000            # the real layout: ours
    assert P.bank_window(0x1F000, 0x4000) == 0x17000            # ... stock bank (0x36000)
    assert P.bank_window(0x30000, 0x8000) == 0x6000
    assert P.bank_window(0x39000, 0x8000) == 0                  # inside the Xiaomi data
    assert P.bank_window(0x4B000, 0x8000) == 0
    assert P.bank_window(0x5F000, 0x8000) == 0
    assert P.bank_window(0x8000, 0x8000 + 0x10800) == 0x10000   # rounded down to 4 KB
    assert P.bank_window(0x8100, 0x20000) == 0                  # unaligned: no SUOTA


@pytest.mark.parametrize("off1,off2,msg", [
    (0, 0x20000, "0/missing"),
    (0x8000, 0, "0/missing"),
    (0x1000, 0x20000, "bootloader"),
    (0x1FFF, 0x20000, "bootloader"),
    (0x8000, 0x80000, "read limit"),
    (0x20000, 0x20000, "overlap"),
    (0x20000, 0x2003F, "overlap"),
    (0x8000, 0x35FC1, "protected"),
    (0x8000, 0x37000, "protected"),
    (0x38000, 0x8000, "protected"),
    (0x8000, 0x39000, "protected"),
    (0x4B000, 0x8000, "protected"),
])
def test_bad_bank_offsets_refused(off1, off2, msg):
    st = P.parse_boot_status(bs2_bytes(off1=off1, off2=off2, gflags=0x41))
    with pytest.raises(P.BankPolicyError, match=msg):
        P.check_upload(P.parse_image(NEW), 0, st)


def test_real_layout_offsets():
    # the unit's product header: 0x4000 / 0x1F000 (Xiaomi 0x18B0-byte bootloader)
    assert P.bank_offsets_error(0x4000, 0x1F000) is None
    assert P.bank_offsets_error(0x2000, 0x35FC0) is None
    st = P.parse_boot_status(bs2_bytes(running=1, off1=0x4000, off2=0x1F000, gflags=0x41))
    notes = P.check_upload(P.parse_image(NEW), 0, st)
    assert any("fits bank 1 at 0x04000" in n for n in notes)


def test_unaligned_bank_no_suota():
    # accepted by the firmware (rollback works) but no SUOTA window
    assert P.bank_offsets_error(0x8100, 0x20000) is None
    st = P.parse_boot_status(bs2_bytes(running=1, off1=0x8100, off2=0x20000, gflags=0x41))
    with pytest.raises(P.BankPolicyError, match="not 4 KB aligned"):
        P.check_upload(P.parse_image(NEW), 0, st)


def test_bootloader_code_limit():
    with pytest.raises(P.BankPolicyError, match="overwrites the loader"):
        P.check_upload(P.parse_image(synth(P.MAX_CODE_SIZE + 1)), 0, None)
    st = P.parse_boot_status(bs2_bytes(running=2, off1=0x8000, off2=0x20000, gflags=0x41))
    with pytest.raises(P.BankPolicyError, match="overwrites the loader"):
        P.check_upload(P.parse_image(synth(P.MAX_CODE_SIZE + 1)), 2, st)


def test_capacity_check_fmt2():
    # running bank 2 at 0x20000: window 0x16000 = 90112 B
    st = P.parse_boot_status(bs2_bytes(running=2, off1=0x8000, off2=0x20000, gflags=0x41))
    # an image filling the window exactly ends on a sector boundary (the receiver would erase
    # the protected sector 0x36000 after it): refused; one byte less fits
    with pytest.raises(P.BankPolicyError, match="multiple of 4096"):
        P.check_upload(P.parse_image(synth(0x16000 - 64)), 2, st)
    fits = P.parse_image(synth(0x16000 - 65))
    notes = P.check_upload(fits, 2, st)
    assert any("fits bank 2" in n and "1 B spare" in n for n in notes)
    with pytest.raises(P.BankPolicyError, match="does not fit bank 2"):
        P.check_upload(P.parse_image(synth(0x16000 - 63)), 2, st)
    # format 2: larger than stock is fine when the window allows it
    assert P.check_upload(P.parse_image(synth(P.STOCK_CODE_SIZE + 1000)), 2, st)
    # explicit other bank: both the requested and the (forced) running bank must fit
    st1 = P.parse_boot_status(bs2_bytes(running=1, off1=0x30000, off2=0x8000, gflags=0x41))
    with pytest.raises(P.BankPolicyError, match="does not fit bank 1"):
        P.check_upload(P.parse_image(synth(0x7000)), 2, st1)  # bank 1 window 0x6000


def test_predict_target_banks():
    f2 = P.parse_boot_status(bs2_bytes(running=2))
    assert P.predict_target_banks(0, f2) == (2,)
    assert P.predict_target_banks(1, f2) == (1, 2)
    assert P.predict_target_banks(0, None) == () and P.predict_target_banks(1, None) == (1,)
    f1 = P.parse_boot_status(bs_bytes(running=1, rid=2, oid=1))
    assert P.predict_target_banks(0, f1) == (2,)  # other bank is older
    f1 = P.parse_boot_status(bs_bytes(running=1, rid=1, oid=2))
    assert P.predict_target_banks(0, f1) == (1,)
    f1 = P.parse_boot_status(bs_bytes(running=1, other_valid=0))
    assert P.predict_target_banks(0, f1) == (2,)
    assert P.predict_target_banks(0, P.parse_boot_status(bs_bytes(running=0))) == (1, 2)
    # format 2, other bank holds nothing bootable: forced into the other (free) bank
    f2 = P.parse_boot_status(bs2_bytes(running=2, other_valid=0))
    assert P.predict_target_banks(0, f2) == (1,) and P.predict_target_banks(2, f2) == (1, 2)
    f2 = P.parse_boot_status(bs2_bytes(running=1, gflags=0x81, off1=0x4000, off2=0x1F000))
    assert P.predict_target_banks(0, f2) == (2,)


def test_free_other_bank_upload_keeps_running():
    st = P.parse_boot_status(bs2_bytes(running=2, other_valid=0, gflags=0x01))
    notes = P.check_upload(P.parse_image(NEW), 0, st)
    assert any("nothing bootable" in n for n in notes)
    assert not any("overwriting the running bank" in n for n in notes)


# --------------------------------------------------------------------------
# Running-bank rule (needs a CRC-verified fallback)


def test_guard_flags_bits_6_7():
    st = P.parse_boot_status(bs2_bytes(gflags=0x41))
    assert st.other_crc_ok and not st.other_crc_failed and "verified OK" in st.describe()
    st = P.parse_boot_status(bs2_bytes(gflags=0x81))
    assert st.other_crc_failed and "FAILED" in st.describe() and "other bank CRC FAILED" in st.describe()
    st = P.parse_boot_status(bs2_bytes(gflags=0x01))
    assert st.other_crc_ok is False and "not verified yet" in st.describe()
    assert P.parse_boot_status(bs_bytes()).other_crc_ok is None


@pytest.mark.parametrize("status,msg", [
    (bs_bytes(running=2, rid=2, oid=1), "format 1"),
    (bs2_bytes(running=2, gflags=0x01), "re-run"),
    (bs2_bytes(running=2, gflags=0x00), "within a few seconds of boot"),
    (bs2_bytes(running=2, gflags=0xC1), "FAILED its CRC"),
    (bs2_bytes(running=2, gflags=0x81), "no fallback"),
])
def test_running_bank_refused_without_verified_fallback(status, msg):
    st = P.parse_boot_status(status)
    with pytest.raises(P.BankPolicyError, match=msg):
        P.check_upload(P.parse_image(NEW), 2, st)


@pytest.mark.parametrize("status,why", [
    (bs2_bytes(running=2, gflags=0x81), "FAILED its CRC"),
    (bs2_bytes(running=2, gflags=0x01, other_valid=0), "holds no valid image"),
    (bs_bytes(running=2, other_valid=0), "holds no valid image"),
])
def test_cli_safe_refused_names_what_works(fake_cli, tmp_path, capsys, status, why):
    """The other bank holds nothing bootable: `safe` is refused, and the options that the message
    names are accepted and leave the running bank alone."""
    argv = ["--address", "X", "--image", write_img(tmp_path), "--yes"]
    fake_cli["dev"] = dev = FakeDevice(boot_status=status)
    assert U.main(argv) == 2 and dev.log == []
    err = capsys.readouterr().err
    assert why in err and "Use --bank 1 or --bank auto" in err
    for option in ("1", "auto"):
        fake_cli["dev"] = dev = FakeDevice(bank2=bank(STOCK_B, 2), boot_status=status)
        assert U.main([*argv, "--bank", option]) == 0
        assert bytes(dev.banks[1]["data"]) == NEW and bytes(dev.banks[2]["data"]) == STOCK_B


def test_running_bank_allowed_with_bit6():
    st = P.parse_boot_status(bs2_bytes(running=2, gflags=0x41))
    notes = P.check_upload(P.parse_image(NEW), 2, st)
    assert any("CRC-verified" in n for n in notes)
    # format 1, auto into the other (older) bank: not the running bank -> allowed
    st1 = P.parse_boot_status(bs_bytes(running=1, rid=2, oid=1))
    assert P.check_upload(P.parse_image(NEW), 0, st1)


@pytest.mark.parametrize("status", [bs_bytes(running=2, rid=2, oid=1), bs2_bytes(running=2, gflags=0x01),
                                    bs2_bytes(running=2, gflags=0xC1)])
def test_cli_running_bank_refused_nothing_written(fake_cli, tmp_path, capsys, status):
    dev = FakeDevice(boot_status=status)
    fake_cli["dev"] = dev
    assert U.main(["--address", "X", "--image", write_img(tmp_path), "--yes"]) == 2
    assert dev.log == [] and "RUNNING bank 2" in capsys.readouterr().err


def test_cli_size_refused_on_stock(fake_cli, tmp_path, capsys):
    dev = FakeDevice()
    fake_cli["dev"] = dev
    img = write_img(tmp_path, synth(P.STOCK_CODE_SIZE + 1))
    assert U.main(["--address", "X", "--image", img, "--yes"]) == 2
    assert dev.log == [] and "exceeds the stock" in capsys.readouterr().err
    assert U.main(["--address", "X", "--image", write_img(tmp_path, synth(P.STOCK_CODE_SIZE)), "--yes"]) == 0


def test_cli_dry_run_boot_status(tmp_path):
    img = write_img(tmp_path)
    rc, out = run_cli(["--image", img, "--dry-run", "--dry-run-boot-status", bs2_bytes(running=2, gflags=0x41).hex()])
    assert rc == 0 and "02000013" in out and "fits bank 2" in out
    rc, _ = run_cli(["--image", img, "--dry-run", "--dry-run-boot-status", bs2_bytes(running=2, gflags=0x01).hex()])
    assert rc == 2
    with pytest.raises(SystemExit):
        U.parse_args(["--image", img, "--address", "X", "--dry-run-boot-status", "00"])


# --------------------------------------------------------------------------
# Rollback verification


def stock_dev():
    return FakeDevice()  # no vendor service, advertises "LYWSD02"


def test_rollback_att_error_returns_1(fake_cli, capsys):
    dev = FakeDevice(boot_status=bs2_bytes(), rollback_mode="att")
    fake_cli["dev"] = dev
    assert U.main(["rollback", "--address", "X", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "rejected ROLLBACK" in out and "0x80" in out and fake_cli["connects"] == 1


def test_rollback_drop_then_stock_returns_0(fake_cli, capsys):
    fake_cli["dev"] = FakeDevice(boot_status=bs2_bytes(), rollback_mode="drop")
    fake_cli["queue"] = [ConnectionError("not yet"), stock_dev()]
    assert U.main(["rollback", "--address", "X", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "link dropped" in out and "VERIFIED" in out and "'LYWSD02'" in out


def test_rollback_drop_then_still_ours_fails(fake_cli, capsys):
    fake_cli["dev"] = FakeDevice(boot_status=bs2_bytes(), rollback_mode="drop")
    fake_cli["queue"] = [FakeDevice(boot_status=bs2_bytes())]
    assert U.main(["rollback", "--address", "X", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "running bank: 2" in out.split("FAILED")[-1]


def test_rollback_drop_cannot_reconnect_is_uncertain(fake_cli, capsys):
    fake_cli["dev"] = FakeDevice(boot_status=bs2_bytes(), rollback_mode="drop")
    fake_cli["no_reconnect"] = True
    assert U.main(["rollback", "--address", "X", "--yes", "--verify-timeout", "0"]) == 4
    assert "UNCERTAIN" in capsys.readouterr().out


def test_rollback_clean_write_verified(fake_cli, capsys):
    dev = FakeDevice(boot_status=bs2_bytes(), rollback_mode="ok")
    fake_cli["dev"] = dev
    fake_cli["queue"] = [stock_dev()]
    assert U.main(["rollback", "--address", "X", "--yes"]) == 0
    assert dev.control == [b"ROLLBACK"] and "accepted" in capsys.readouterr().out


def test_rollback_clean_write_no_reset_still_ours(fake_cli, capsys):
    dev = FakeDevice(boot_status=bs2_bytes(), rollback_mode="ignore")
    fake_cli["dev"] = dev
    fake_cli["queue"] = [FakeDevice(boot_status=bs2_bytes())]
    assert U.main(["rollback", "--address", "X", "--yes"]) == 1
    assert dev.disconnects == 1 and "did not drop" in capsys.readouterr().out


@pytest.fixture
def rollback(fake_cli, monkeypatch, simulated_time, capsys):
    """ROLLBACK, then three attempts to reconnect that find ``later`` (devices or exceptions; the
    last one repeats): (exit code, output, attempts)."""
    monkeypatch.setattr(U, "ROLLBACK_FIRST_DELAY", 3.0)
    monkeypatch.setattr(U, "ROLLBACK_RETRY_DELAY", 3.0)

    def run_it(*later, status=bs2_bytes()):
        fake_cli["dev"] = FakeDevice(boot_status=status)
        fake_cli["queue"] = [*later, *[later[-1]] * 3]
        rc = U.main(["rollback", "--address", "X", "--yes", "--verify-timeout", "10"])
        return rc, capsys.readouterr().out, fake_cli["connects"] - 1
    return run_it


def ours(**kw):
    return FakeDevice(boot_status=bs2_bytes(**kw))


class Unreadable(FakeDevice):
    """The list of services is that of our firmware, but BOOT_STATUS cannot be read or is no
    BOOT_STATUS: stock has something else, or nothing, at that handle."""

    def __init__(self, value=None):
        super().__init__(services={P.SERVICE_UUID, P.VENDOR_SERVICE_UUID}, name="LYWSD02-open")
        self.boot_status = value


GONE = ConnectionError("not found")


def our_name():
    return FakeDevice(services=set(), name="LYWSD02-rec")       # all from before the rollback


NOT_SHOWN = {               # each makes a new device
    "wrong version": lambda: FakeDevice(revisions=(b"1.1.2_0085", b"0085")),
    "the version is only a part": lambda: FakeDevice(revisions=(b"1.1.2_10097", b"10097")),
    "more than padding after the NUL": lambda: FakeDevice(revisions=(b"1.1.2_0097\0" + b"85", b"0097\0" + b"85")),
    "more than padding after 0xFF": lambda: FakeDevice(revisions=(b"1.1.2_0097\xff" + b"85", b"0097\xff\0" + b"8")),
    "unreadable versions": lambda: FakeDevice(revisions=(None, None)),
    "no Xiaomi service": lambda: FakeDevice(services={P.SERVICE_UUID}),
    "empty list of services": lambda: FakeDevice(services=set()),
    "empty list and our name": our_name,
    "BOOT_STATUS cannot be read": Unreadable,
    "BOOT_STATUS malformed": lambda: Unreadable(b"\x02\x01"),
}


@pytest.mark.parametrize("name", NOT_SHOWN)
def test_rollback_unclear_is_retried_then_uncertain(rollback, name):
    rc, out, attempts = rollback(NOT_SHOWN[name]())
    assert rc == 4 and attempts == 3, "it must try again until the time is up"
    assert "UNCERTAIN after 10 s" in out and "VERIFIED" not in out and "FAILED" not in out
    assert "could not reconnect" not in out
    assert ("BOOT_STATUS cannot be read" if name.startswith("BOOT") else "'0097'") in out
    assert ("version 'unreadable'" in out) == (name.startswith(("unreadable", "empty")))


@pytest.mark.parametrize("name", NOT_SHOWN)
def test_rollback_unclear_first_then_stock(rollback, name):
    rc, out, attempts = rollback(NOT_SHOWN[name](), stock_dev())
    assert rc == 0 and attempts == 2 and "VERIFIED" in out and "UNCERTAIN" not in out


@pytest.mark.parametrize("name", NOT_SHOWN)
def test_rollback_unclear_first_then_still_ours(rollback, name):
    rc, out, attempts = rollback(NOT_SHOWN[name](), ours())
    assert rc == 1 and attempts == 2 and "FAILED: the device still runs the open firmware" in out


def test_rollback_reset_pending(rollback):
    pending = ours(reason=7)
    rc, out, attempts = rollback(pending, stock_dev())
    assert rc == 0 and attempts == 2 and "reset pending" in out and "VERIFIED" in out
    rc, out, attempts = rollback(pending)
    assert rc == 1 and attempts == 3 and "FAILED after 10 s" in out.splitlines()[-1]
    # seen once, then nothing more: it may have reset since
    rc, out, attempts = rollback(pending, GONE)
    assert rc == 4 and attempts == 3 and "UNCERTAIN after 10 s: could not reconnect" in out
    rc, out, attempts = rollback(pending, our_name())
    assert rc == 4 and attempts == 3 and "UNCERTAIN after 10 s: no vendor service" in out
    assert "FAILED" not in out


def test_rollback_never_verified_without_an_expected_version(rollback):
    status = bytearray(bs2_bytes())
    status[5:21] = bytes(16)
    for revisions in ((b"", b""), (b"1.1.2_", b"0097")):
        rc, out, _ = rollback(FakeDevice(revisions=revisions), status=bytes(status))
        assert rc == 4 and "VERIFIED" not in out


def test_rollback_stock_at_once(rollback):
    rc, out, attempts = rollback(stock_dev())
    assert rc == 0 and attempts == 1
    assert "VERIFIED" in out and "1.1.2_0097" in out and "Xiaomi service found" in out
    # one revision is enough, and a name that the host remembers from before says nothing
    assert rollback(FakeDevice(revisions=(b"1.1.2_0097", None), name="LYWSD02-open"))[0] == 0
    for padding in (b"\0", b"\0" * 12, b"\0" + b"\xff" * 11):
        assert rollback(FakeDevice(revisions=(None, b"0097" + padding)))[0] == 0


def test_rollback_failed_disconnect_does_not_undo_the_answer(rollback, monkeypatch):
    real = U.connect_transport

    @contextlib.asynccontextmanager
    async def ct(a):
        async with real(a) as t:
            yield t
        if t.control == []:
            raise ConnectionError("disconnect failed")
    monkeypatch.setattr(U, "connect_transport", ct)
    assert rollback(stock_dev())[::2] == (0, 1) and rollback(ours())[::2] == (1, 1)


def test_rollback_compares_the_bytes_of_the_version(rollback):
    status = bytearray(bs2_bytes())
    status[5:21] = TWINS[0].ljust(16, b"\0")
    for ours_, other in (TWINS, (TWINS[0], TWINS[0] + b" ")):
        for prefix in (b"", b"1.1.2_"):
            rc, out, _ = rollback(FakeDevice(revisions=(prefix + other, other)), status=bytes(status))
            assert rc == 4 and "VERIFIED" not in out and "00?97" in out
            rc, out, _ = rollback(FakeDevice(revisions=(prefix + ours_, ours_)), status=bytes(status))
            assert rc == 0 and "VERIFIED" in out and "00?97" in out


@pytest.fixture
def slow(fake_cli, monkeypatch, simulated_time, capsys):
    """ROLLBACK with no time to verify it, and a clock that is slow to answer: what it waits for
    before and after its answer -> (exit code, output)."""
    def run_it(before, after):
        @contextlib.asynccontextmanager
        async def ct(a):
            fake_cli["connects"] += 1
            if fake_cli["connects"] == 1:
                yield FakeDevice(boot_status=bs2_bytes())
                return
            await before
            yield stock_dev()
            await after
        monkeypatch.setattr(U, "connect_transport", ct)
        rc = U.main(["rollback", "--address", "X", "--yes", "--verify-timeout", "0"])
        return rc, capsys.readouterr().out
    return run_it


def test_rollback_attempt_that_hangs_is_given_up(slow):
    rc, out = slow(asyncio.sleep(60), None)
    assert rc == 4 and "UNCERTAIN" in out and "TimeoutError" in out


def test_rollback_late_answer_counts(slow):
    rc, out = slow(asyncio.sleep(15), asyncio.sleep(0))     # after the timeout, within the last attempt
    assert rc == 0 and "VERIFIED" in out
    rc, out = slow(asyncio.sleep(0), asyncio.sleep(60))     # the answer is there, the disconnect hangs
    assert rc == 0 and "VERIFIED" in out.splitlines()[-1]


async def stuck(seconds=1000):
    """A Bluetooth library that does not answer for so long, not even to a cancellation."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while loop.time() < end:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(end - loop.time())


def test_rollback_one_verdict(slow, simulated_time):
    """An attempt that was given up gets its answer while the program ends."""
    after = []

    async def answered():
        after.append(simulated_time[-1].time())
    rc, out = slow(stuck(U.ROLLBACK_LAST_ATTEMPT + U.CLOSE_TIMEOUT + 5), answered())
    assert rc == 4 and len(after) == 1 and simulated_time.passed() == after[0]
    assert "UNCERTAIN after 0 s" in out and "VERIFIED" not in out


@pytest.fixture
def ends_in_time(simulated_time):
    """Calls something with a limit for the whole; it must not wait for stuck()."""
    def call(function, *a, limit=30):
        try:
            return function(*a)
        finally:
            assert simulated_time.passed() < limit + 1
    return call


REVISIONS = P.FW_REV_UUID, P.SW_REV_UUID


class HangingClient:
    """BleakClient of a clock that takes ROLLBACK. Afterwards the reads named in ``reads_hang``
    wait until they are cancelled; the connect may get stuck, the disconnects named in ``hang`` do."""
    hang, reads_hang, connects, disconnects, connect_hangs, mode = (), (), 0, 0, False, "ok"

    def __init__(self, dev, timeout):
        cls = type(self)
        cls.connects += 1
        self.dev = FakeDevice(boot_status=bs2_bytes(), rollback_mode=cls.mode) if cls.connects == 1 else stock_dev()
        self.mtu_size = 247

    services = property(lambda self: [types.SimpleNamespace(uuid=u, characteristics=[]) for u in
                                      (P.VENDOR_SERVICE_UUID, P.XIAOMI_SERVICE_UUID) if self.dev.has_service(u)])
    is_connected = property(lambda self: self.dev.is_connected())

    async def connect(self):
        if type(self).connects > 1 and type(self).connect_hangs:
            await stuck()

    async def disconnect(self):
        cls = type(self)
        cls.disconnects += 1
        n = cls.disconnects
        if n in cls.hang:
            await stuck()
        await asyncio.sleep(0.01)
        cls.ended.append(n)

    async def read_gatt_char(self, uuid):
        if type(self).connects > 1 and uuid in type(self).reads_hang:
            await asyncio.sleep(3600)
        return await self.dev.read(uuid)

    async def write_gatt_char(self, uuid, data, response):
        await self.dev.write(uuid, data, response)


@pytest.fixture
def hanging(monkeypatch, capsys, ends_in_time):
    """rollback with the real connect_transport() -> (exit code, stdout)."""
    class Scanner:
        @staticmethod
        async def find_device_by_filter(match, timeout):
            dev = types.SimpleNamespace(address="X", name="LYWSD02")
            return dev if match(dev, types.SimpleNamespace(local_name=None)) else None

    def run_it(limit=30, **kw):
        client = type("Client", (HangingClient,), {**kw, "ended": []})
        monkeypatch.setitem(sys.modules, "bleak", types.SimpleNamespace(BleakScanner=Scanner, BleakClient=client))
        for name in ("ROLLBACK_DROP_WAIT", "ROLLBACK_FIRST_DELAY", "ROLLBACK_RETRY_DELAY"):
            monkeypatch.setattr(U, name, 0.0)
        rc = ends_in_time(U.main, ["rollback", "--address", "X", "--yes", "--verify-timeout", "0"],
                          limit=limit)
        assert client.connects == 2
        assert client.ended == [n + 1 for n in range(client.disconnects) if n + 1 not in client.hang]
        return rc, capsys.readouterr().out
    return run_it


@pytest.mark.parametrize("hang", [(), (1,), (2,), (1, 2)])
def test_rollback_ends_although_nothing_answers(hanging, hang):
    """A read hangs until the time is up, and then the disconnect of any connection."""
    rc, out = hanging(hang=hang, reads_hang=REVISIONS, limit=40)
    assert rc == 4 and "UNCERTAIN after 0 s" in out and "VERIFIED" not in out


@pytest.mark.parametrize("hang", [(), (1,), (2,), (1, 2)])
def test_rollback_answer_stands_although_the_disconnect_hangs(hanging, hang):
    rc, out = hanging(hang=hang)
    assert rc == 0 and "VERIFIED" in out.splitlines()[-1]


@pytest.mark.parametrize("hangs,version", [(REVISIONS[1:], "1.1.2_0097"), (REVISIONS[:1], "0097")])
def test_rollback_one_revision_is_enough(hanging, hangs, version):
    """No answer for the other one."""
    rc, out = hanging(reads_hang=hangs)
    assert rc == 0 and "VERIFIED" in out and f"version '{version}'" in out


def test_rollback_clock_that_does_not_reset_and_no_disconnect_ends(hanging):
    assert hanging(hang=(1, 2, 3), reads_hang=REVISIONS, mode="ignore", limit=60)[0] == 4
    assert hanging(hang=(1, 2, 3), mode="ignore", limit=40)[0] == 0


def test_rollback_connect_that_hangs_while_it_is_given_up_ends(hanging):
    rc, out = hanging(connect_hangs=True, limit=40)
    assert rc == 4 and "UNCERTAIN after 0 s: could not reconnect" in out


def test_rejected_rollback_ends_although_nothing_answers(fake_cli, ends_in_time, capsys):
    dev = ours()
    dev.rollback_mode, read = "att", dev.read

    async def first_only(uuid):
        return await (stuck() if dev.control else read(uuid))
    dev.read = first_only
    fake_cli["dev"] = dev
    assert ends_in_time(U.main, ["rollback", "--address", "X", "--yes"]) == 1
    assert "rejected ROLLBACK" in capsys.readouterr().out


@pytest.mark.parametrize("step,rc", [("REBOOT", 0), ("unsubscribe", 0), ("SERVICE_EXIT", 1)])
def test_upload_result_stands_although_the_last_steps_hang(fake_cli, tmp_path, ends_in_time, capsys, step, rc):
    class Stuck(FakeDevice):
        async def write(self, uuid, data, response):
            last = {"REBOOT": P.CMD_REBOOT, "SERVICE_EXIT": P.CMD_SERVICE_EXIT}.get(step)
            if last is not None and data == P.u32(last):
                await stuck()
            await super().write(uuid, data, response)

        async def stop_notify(self, uuid):
            if step == "unsubscribe":
                await stuck()
    fake_cli["dev"] = Stuck(fail_write_at=9 if rc else None)
    assert ends_in_time(U.main, ["--address", "X", "--image", write_img(tmp_path), "--yes"]) == rc
    captured = capsys.readouterr()
    assert ("upload failed" in captured.err) if rc else ("SUCCESS" in captured.out)


@pytest.mark.parametrize("tool,argv", [(U, ["status", "--address", "X"]), (R, []),
                                       (D, ["--address", "X", "--region", "otp"])],
                         ids=["suota_upload", "recover", "dump"])
def test_program_ends_although_a_task_does_not(monkeypatch, ends_in_time, tool, argv):
    tasks = []

    async def amain(a):
        tasks.append(asyncio.ensure_future(stuck()))
        await asyncio.sleep(0)
        return 7
    monkeypatch.setattr(tool, "amain", amain)
    assert ends_in_time(tool.main, argv) == 7 and not tasks[0].done()


def test_ctrl_c_still_cleans_up():
    done = []

    def ctrl_c():
        raise KeyboardInterrupt

    async def connected():
        asyncio.get_running_loop().call_soon(ctrl_c)
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0.01)           # the disconnect
            done.append(True)
    with pytest.raises(KeyboardInterrupt):
        U.run(connected())
    assert done == [True]


def test_give_up_after(ends_in_time):
    done = []

    async def work(seconds, cleanup=0.0):
        try:
            await asyncio.sleep(seconds)
            return "result"
        finally:
            await asyncio.sleep(cleanup)
            done.append(cleanup)

    async def fails():
        raise ValueError("its own error")

    async def scenario():
        assert await U.give_up_after(3600, work(0)) == "result"
        with pytest.raises(ValueError, match="its own error"):
            await U.give_up_after(3600, fails())
        with pytest.raises(asyncio.TimeoutError):               # it has cleaned up when this returns
            await U.give_up_after(0.01, work(3600, 0.02), cleanup=3600)
        assert done == [0, 0.02]
        with pytest.raises(asyncio.TimeoutError):               # or is left behind
            await U.give_up_after(0.01, stuck(), cleanup=0.01)
        wait = asyncio.ensure_future(U.give_up_after(3600, work(3600)))
        await asyncio.sleep(0.01)
        wait.cancel()                                           # the wait itself is cancelled
        await asyncio.wait({wait})
        await asyncio.sleep(0.01)
        assert wait.cancelled() and done == [0, 0.02, 0]
    ends_in_time(U.run, scenario())


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-1", "1e999", "soon"])
@pytest.mark.parametrize("parse,argv,option", [
    (U.parse_args, ["rollback", "--address", "X"], "--verify-timeout"),
    (U.parse_args, ["rollback", "--address", "X"], "--connect-timeout"),
    (R.build_parser().parse_args, [], "--verify-timeout"),
    (R.build_parser().parse_args, [], "--connect-timeout"),
    (R.build_parser().parse_args, [], "--timeout"),
    (D.build_parser().parse_args, ["--address", "X", "--region", "flash"], "--connect-timeout")])
def test_a_time_limit_must_be_a_time(capsys, parse, argv, option, value):
    with pytest.raises(SystemExit) as e:
        parse([*argv, f"{option}={value}"])
    assert e.value.code == 2 and f"argument {option}" in capsys.readouterr().err
    assert getattr(parse([*argv, f"{option}=0"]), option[2:].replace("-", "_")) == 0


ESCAPE = b"\x1b]0;x\x07\x9b2J"


def test_no_control_characters_from_the_device(fake_cli, tmp_path, capsys):
    """Versions and names come from the device or an image: they must not steer the terminal."""
    status = bytearray(bs2_bytes(gflags=0x41))
    status[5:21] = ESCAPE.ljust(16, b"\0")
    fake_cli["dev"] = FakeDevice(boot_status=bytes(status))
    assert U.main(["status", "--address", "X"]) == 0
    name = ESCAPE.decode("latin-1")
    fake_cli["then"] = FakeDevice(revisions=(ESCAPE, ESCAPE), name=name)
    assert U.main(["rollback", "--address", "X", "--yes", "--verify-timeout", "0"]) == 0
    fake_cli["then"] = FakeDevice(services=set(), name="LYWSD02-open" + name)
    fake_cli["dev"] = FakeDevice(boot_status=bytes(status))
    assert U.main(["rollback", "--address", "X", "--yes", "--verify-timeout", "0"]) == 4
    img = write_img(tmp_path, synth(1500, version=ESCAPE))
    fake_cli["dev"] = FakeDevice(bank2=bank(STOCK_B, 2), boot_status=bytes(status))
    assert U.main(["--address", "X", "--image", img, "--yes"]) == 0
    text = "".join(capsys.readouterr())
    assert text.count("?]0;x?") >= 6 and [c for c in text if not c.isprintable() and c != "\n"] == []


@pytest.mark.parametrize("rid,oid,auto", [(0, 0xFF, 2), (0xFF, 0, 1), (5, 3, 2), (3, 5, 1), (0xFF, 0xFF, 1)])
def test_auto_follows_sdk_find_old_img(rid, oid, auto):
    # running bank 1 holds rid, other bank 2 holds oid; the receiver overwrites `auto`
    st = P.parse_boot_status(bs_bytes(running=1, rid=rid, oid=oid))
    assert P.receiver_auto_bank(st) == auto
    assert P.predict_target_banks(0, st) == (auto,)
    if auto == 2:  # would overwrite the valid other bank
        with pytest.raises(P.BankPolicyError):
            P.resolve_bank("auto", st)
    else:
        assert P.resolve_bank("auto", st)[0] == 0


# --------------------------------------------------------------------------
# write allowlist (fafafa01 is never written)

def test_bleak_transport_finds_characteristics():
    """In any service: images up to 0.1.0 declared the vendor service with a 2-byte UUID."""
    for service in (P.VENDOR_SERVICE_UUID, "00005999-0000-1000-8000-00805f9b34fb"):
        chars = [types.SimpleNamespace(uuid=u) for u in (P.BOOT_STATUS_UUID, P.DUMP_REQ_UUID.upper())]
        client = types.SimpleNamespace(services=[
            types.SimpleNamespace(uuid=P.SERVICE_UUID, characteristics=[]),
            types.SimpleNamespace(uuid=service, characteristics=chars)])
        t = U.BleakTransport(client)
        assert t.has_service(P.VENDOR_SERVICE_UUID)
        assert t.has_characteristic(P.BOOT_STATUS_UUID) and t.has_characteristic(P.DUMP_REQ_UUID)
        assert not t.has_characteristic(D.DUMP_DATA_UUID)


def test_write_allowlist_refuses_fafafa01_and_unknown():
    import pytest as _pt
    for u in ("fafafa01-0000-1000-8000-00805f9b34fb", "FAFAFA01-1234-5678-9abc-def012345678"):
        with _pt.raises(ValueError, match="fafafa01"):
            P.check_write_target(u)
    for u in ("ebe0ccb7-7a0a-4b0c-8a1a-6ff2997da3a6", P.CHAR_UUIDS["MEM_INFO"],
              P.BOOT_STATUS_UUID, "6e440006-572f-4b2f-aa76-156672495999"):
        with _pt.raises(ValueError):
            P.check_write_target(u)
    for k in ("MEM_DEV", "GPIO_MAP", "PATCH_LEN", "PATCH_DATA"):
        P.check_write_target(P.CHAR_UUIDS[k])
    P.check_write_target(P.CONTROL_UUID)
    P.check_write_target(P.DUMP_REQ_UUID.upper())


def test_bleak_transport_write_checks_target():
    import asyncio
    import suota_upload as U

    class _C:
        def __init__(self):
            self.writes = []

        async def write_gatt_char(self, uuid, data, response):
            self.writes.append(uuid)

    t = U.BleakTransport.__new__(U.BleakTransport)
    t.c = _C()
    import pytest as _pt
    with _pt.raises(ValueError):
        asyncio.run(t.write("fafafa01-0000-1000-8000-00805f9b34fb", b"\x00", True))
    assert t.c.writes == []
    asyncio.run(t.write(P.CONTROL_UUID, b"ROLLBACK", True))
    assert t.c.writes == [P.CONTROL_UUID]


# --------------------------------------------------------------------------
# rules for the first flash through the stock receiver


@pytest.mark.parametrize("code", [4096 - 64, 2 * 4096 - 64, 16 * 4096 - 64])
def test_image_end_sector_aligned_refused(code):
    """(64 + code) % 4096 == 0: the image ends on a sector boundary."""
    img = P.parse_image(synth(code))
    assert P.image_end_sector_aligned(len(img.data))
    with pytest.raises(P.BankPolicyError, match="multiple of 4096"):
        P.check_upload(img, 0, None)
    with pytest.raises(P.BankPolicyError, match="multiple of 4096"):
        P.check_upload(img, 2, P.parse_boot_status(bs_bytes(running=1, other_valid=0)))
    # and the write guard refuses the very first write, whatever the plan
    s = P.SuotaSession(img, 0, chunk_size=100, block_size=240)
    with pytest.raises(P.PlanError, match="4 KB boundary"):
        P.validate_session(s)


@pytest.mark.parametrize("code", [4096 - 65, 4096 - 63, 4032 + 1])
def test_image_end_not_aligned_ok(code):
    img = P.parse_image(synth(code))
    assert not P.image_end_sector_aligned(len(img.data))
    P.check_upload(img, 0, None)


def test_xor_only_block_never_planned():
    """The file length is a multiple of the block size -> the payload's last block
    is the XOR byte alone.  (Here a 4032 B file = 16 x 252 B blocks.)"""
    img = P.parse_image(synth(4032 - 64))
    file_len = len(img.data)
    blk = next(b for b in range(256, 64, -1) if file_len % b == 0)
    assert P.last_block_xor_only(file_len, blk)
    with pytest.raises(P.PlanError, match="XOR"):
        P.plan_block_size(blk, blk, file_len, adjust=False)
    b, c, notes = P.plan_block_size(blk, blk, file_len)
    assert b != blk and not P.last_block_xor_only(file_len, b) and notes


def test_last_patch_len_is_exact_remainder():
    """Every block, the last one included, is announced with exactly the bytes it carries:
    the receiver writes the whole PATCH_LEN block, so a longer last PATCH_LEN would write
    past the image end."""
    s, ev = good_events(chunk=100, block=240)
    total = len(s.image.payload)
    lens = [int.from_bytes(e.data, "little") for e in ev if isinstance(e, P.Write) and e.char == "PATCH_LEN"]
    assert total % 240 and lens[0] == 240 and lens[-1] == total % 240
    assert sum(240 for _ in range(total // 240)) + lens[-1] == total
    # a last PATCH_LEN one byte too long is refused before anything is sent
    idx = [i for i, e in enumerate(ev) if _is_w("PATCH_LEN")(e)][-1]
    bad = ev[:idx] + [W("PATCH_LEN", P.u16(total - (total // 240) * 240 + 1))] + ev[idx + 1:]
    with pytest.raises(P.PlanError, match="exceeds the remaining"):
        P.validate_writes(bad, s.image)


@pytest.mark.parametrize("cut", ["after_start", "after_header", "mid_image"])
def test_img_end_never_without_full_transfer(cut):
    """IMG_END before every block was acknowledged is never sent."""
    s, ev = good_events(chunk=100, block=240)
    end = next(i for i, e in enumerate(ev) if _is_w("MEM_DEV", IMG_END_W)(e))
    if cut == "after_start":
        head = ev[:2]                      # MEM_DEV, IMG_STARTED
    elif cut == "after_header":
        first_ok = next(i for i, e in enumerate(ev) if e == P.ST_CMP_OK)
        head = ev[:first_ok + 1]
    else:
        head = ev[:end - 4]
    with pytest.raises(P.PlanError, match="IMAGE END before"):
        P.validate_writes(head + [W("MEM_DEV", IMG_END_W)], s.image, complete=False)


def test_size_limit_exact_boundary():
    """bug 5: > 70556 B code is refused without BOOT_STATUS fmt 2; 70556 itself passes."""
    P.check_upload(P.parse_image(synth(P.STOCK_CODE_SIZE)), 0, None)
    with pytest.raises(P.BankPolicyError, match="exceeds the stock"):
        P.check_upload(P.parse_image(synth(P.STOCK_CODE_SIZE + 1)), 0, None)


def test_status_name_locked():
    assert "LOCKED" in P.status_name(0x19)
