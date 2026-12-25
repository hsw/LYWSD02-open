"""Property-based fuzzing of tools/ble/suota_proto.py (hypothesis). No BLE.

Run (from tools/ble so that suota_proto imports):
  uv run --with hypothesis --with pytest python -I -m pytest -q fw/qa/fuzz/fuzz_suota_proto.py

Properties:
  P1 parse_boot_status: any bytes -> BootStatus or BootStatusError, never another
     exception; describe() never raises; round trip with the C layout (bg_status_encode).
  P2 parse_image: any bytes -> Image or ImageError.
  P3 chunk planning: effective_chunk_size >= 1 and <= link MTU - 3; a full session over
     CMP_OK statuses sends exactly the payload, chunks <= chunk size, blocks <= 512,
     the first block holds the 64-byte header, PATCH_LEN precedes every size change.
  P4 resolve_bank: with a valid other bank and no --allow-overwrite-other, the bank the
     receiver will actually write (SDK app_find_old_img for bank 0) is never the other
     (valid) bank; with an unknown running bank nothing is written. Only a bank that failed
     its CRC, next to a known running bank, is not protected.
"""
import os
import struct
import sys
import zlib

from hypothesis import HealthCheck, given, settings, strategies as st

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..",
                                "tools", "ble"))
import suota_proto as P  # noqa: E402

MAX = int(os.environ.get("HYPOTHESIS_MAX_EXAMPLES", "2000"))
CFG = settings(max_examples=MAX, deadline=None, suppress_health_check=list(HealthCheck))


# ------------------------------------------------------------------------------ P1/P2
@CFG
@given(st.binary(max_size=64))
def test_boot_status_parse_total(data):
    try:
        s = P.parse_boot_status(data)
    except P.BootStatusError:
        return
    s.describe()
    assert s.running_bank in (0, 1, 2)
    assert s.other_bank in (0, 1, 2)


def bg_status_encode(own, own_id, other_valid, other_id, ver, gesture, survived, off1, off2,
                     flags, reason, used, streak):
    """Python copy of boot_guard_logic.c bg_status_encode (format 2)."""
    known = own != 0
    out = bytearray(34)
    out[0] = 2
    out[1] = own
    out[2] = own_id if known else 0
    out[3] = 1 if (known and other_valid) else 0
    out[4] = other_id if known else 0
    out[5:21] = ver if known else bytes(16)
    out[21] = (1 if gesture else 0) | (2 if survived else 0)
    out[22:26] = struct.pack("<I", off1)
    out[26:30] = struct.pack("<I", off2)
    out[30] = (flags & ~1 & 0xFF) | (1 if reason == 0 else 0)
    out[31] = reason
    out[32] = used
    out[33] = streak
    return bytes(out)


@CFG
@given(own=st.integers(0, 2), own_id=st.integers(0, 255), other_valid=st.booleans(),
       other_id=st.integers(0, 255), ver=st.binary(min_size=16, max_size=16),
       gesture=st.booleans(), survived=st.booleans(), off1=st.integers(0, 2**32 - 1),
       off2=st.integers(0, 2**32 - 1), flags=st.integers(0, 255), reason=st.integers(0, 255),
       used=st.integers(0, 255), streak=st.integers(0, 255))
def test_boot_status_roundtrip(own, own_id, other_valid, other_id, ver, gesture, survived,
                               off1, off2, flags, reason, used, streak):
    raw = bg_status_encode(own, own_id, other_valid, other_id, ver, gesture, survived, off1, off2,
                           flags, reason, used, streak)
    s = P.parse_boot_status(raw)
    assert s.fmt == 2 and s.running_bank == own
    assert s.other_valid == (own != 0 and other_valid)
    assert (s.offset1, s.offset2) == (off1, off2)
    assert s.reason == reason and s.attempts_used == used and s.fail_streak == streak
    assert s.guard_active == (reason == 0)
    s.describe()


@CFG
@given(st.binary(max_size=300))
def test_parse_image_total(data):
    try:
        img = P.parse_image(data)
    except P.ImageError:
        return
    assert img.info.code_size + 64 == len(data)
    assert len(img.payload) == len(data) + 1


# --------------------------------------------------------------------------------- P3
def make_image(code: bytes, image_id=0xFF) -> P.Image:
    hdr = bytearray(b"\xff" * 64)
    hdr[0:2] = b"\x70\x51"
    hdr[2] = 0xAA
    hdr[3] = image_id
    struct.pack_into("<II", hdr, 4, len(code), zlib.crc32(code) & 0xFFFFFFFF)
    hdr[12:28] = b"FZ".ljust(16, b"\0")
    struct.pack_into("<I", hdr, 28, 1700000000)
    hdr[32] = 0
    return P.parse_image(bytes(hdr) + code)


@CFG
@given(pd=st.one_of(st.none(), st.integers(-5, 600)), mtu=st.one_of(st.none(), st.integers(-5, 600)),
       link=st.one_of(st.none(), st.integers(-5, 600)))
def test_chunk_size(pd, mtu, link):
    c = P.effective_chunk_size(pd, mtu, link)
    assert c >= 1
    if link and link >= 4:
        assert c <= link - 3, (pd, mtu, link, c)
    if pd and pd > 0:
        assert c <= pd


@CFG
@given(code_len=st.integers(1, 3000), chunk=st.integers(1, 244), block=st.integers(64, 512))
def test_session_plan(code_len, chunk, block):
    img = make_image(bytes((i * 7) & 0xFF for i in range(code_len)))
    s = P.SuotaSession(img, bank=1, chunk_size=chunk, block_size=block)
    writes = s.start()
    sent = bytearray()
    blocks = []
    cur = None
    patch_len = None
    status = P.ST_IMG_STARTED
    for _ in range(100000):
        for w in writes:
            if w.char == "PATCH_LEN":
                patch_len = struct.unpack("<H", w.data)[0]
                assert 1 <= patch_len <= P.RECEIVER_BUFFER
            elif w.char == "PATCH_DATA":
                assert 1 <= len(w.data) <= chunk
                if cur is None:
                    cur = bytearray()
                cur += w.data
                assert patch_len is not None and len(cur) <= patch_len
                if len(cur) == patch_len:
                    blocks.append(bytes(cur))
                    sent += cur
                    cur = None
        if s.state == P.S_UPLOADED:
            break
        writes = s.on_status(status)
        status = P.ST_CMP_OK
        assert not s.failed, s.error
    assert s.uploaded
    assert cur is None
    assert bytes(sent) == img.payload
    assert len(blocks[0]) >= P.HEADER_SIZE
    assert all(len(b) <= P.RECEIVER_BUFFER for b in blocks)


# --------------------------------------------------------------------------------- P4
def sdk_find_old_img(id1, id2):
    """sdk app_suotar.c app_find_old_img(): bank the receiver overwrites for bank 0."""
    if id1 == 0xFF and id2 == 0xFF:
        return 1
    if id1 == 0xFF and id2 == 0:
        return 1
    if id2 == 0xFF and id1 == 0:
        return 2
    return 2 if id1 > id2 else 1


IMAGE_ID = st.one_of(st.sampled_from([0, 1, 2, 0xFE, 0xFF]), st.integers(0, 255))


@CFG
@given(running=st.integers(0, 2), run_id=IMAGE_ID, other_id=IMAGE_ID,
       flags=st.one_of(st.none(), st.integers(0, 255)),         # None: format 1 has no flags
       req=st.sampled_from(["safe", "auto", "1", "2"]))
def test_resolve_bank_never_overwrites_valid_other(running, run_id, other_id, flags, req):
    status = P.BootStatus(running_bank=running, running_imageid=run_id, other_valid=True,
                          other_imageid=other_id, other_version_raw=b"x", gesture_armed=False,
                          survived=True, fmt=1 if flags is None else 2, guard_flags=flags)
    free = running != 0 and flags is not None and bool(flags & P.GUARD_OTHER_CRC_FAILED)
    try:
        bank, _ = P.resolve_bank(req, status, allow_overwrite_other=False)
    except P.BankPolicyError:
        assert not free, f"--bank {req} refused, but the other bank failed its CRC"
        return
    assert running, f"--bank {req} accepted, but either bank may be the valid other one"
    if free:
        assert bank == {"safe": running, "auto": 0}.get(req) or str(bank) == req
        return
    other = 3 - running
    if bank == 0:
        id1, id2 = (run_id, other_id) if running == 1 else (other_id, run_id)
        target = sdk_find_old_img(id1, id2)
    else:
        target = bank
    assert target != other, (f"--bank {req}: running bank {running} (id {run_id}), valid other "
                             f"bank {other} (id {other_id}) -> receiver writes bank {target}")
