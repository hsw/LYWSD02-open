#!/usr/bin/env python3
"""Read-only memory dump from the open LYWSD02 firmware over BLE.

    uv run --with bleak python -I tools/ble/dump.py --address <MAC|uuid> --region flash|rom|otp|regs|0..3 \
        [--offset N] [--length N] [--out DIR] [--read-mode] [--retries N] [--force] [--connect-timeout S]

Only the recovery image (MINIMAL) and test builds with DIAG_DUMP=1 have the dump function, two
characteristics in the vendor service 6e440001-572f-4b2f-aa76-156672495999:
  DUMP_REQ  6e440005-... write (with response), exactly 7 bytes: region u8, offset u32 LE, length u16 LE
  DUMP_DATA 6e440006-... read + notify: status u8, offset u32 LE, data
Notify mode (default): the firmware streams the whole requested range; chunks are accepted
only in order, a gap or a timeout re-requests from the first missing offset.  --read-mode:
one request + one read per chunk.

The dump is written to ``<out>/<region>_<offset>_<length>.bin`` through a ``.part`` file plus
a ``.part.json`` sidecar: verified byte count + CRC32, the clock's address and, for the flash,
the headers of the images in its banks. An interrupted dump resumes from the verified prefix, after
a look at the clock; of another clock, or after an upload, it starts over.  Before the file gets
its name it is read back and compared with what the clock sent.  Dumps are private (the default
directory dumps/ is git-ignored): never publish them.

Exit codes: 0 done, 1 failed (retries exhausted, link lost for good), 2 refused (bad
arguments, no vendor service, no dump function in this image, BOOT_STATUS malformed (region flash),
device answered bad request / unknown region / out of range / not available, output exists without
--force, another run writes into the same directory).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import struct
import sys
import time
import zlib
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Callable, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python -I drops the script directory

import suota_proto as P  # noqa: E402
import suota_upload as U  # noqa: E402

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

DUMP_REQ_UUID = P.DUMP_REQ_UUID
DUMP_DATA_UUID = "6e440006-572f-4b2f-aa76-156672495999"

ST_OK, ST_BAD_REQUEST, ST_UNKNOWN_REGION, ST_OUT_OF_RANGE = 0, 1, 2, 3
ST_BUSY, ST_READ_ERROR, ST_NOT_AVAILABLE, ST_NO_REQUEST = 4, 5, 6, 0xFF
STATUS_NAMES = {
    ST_OK: "OK",
    ST_BAD_REQUEST: "bad request",
    ST_UNKNOWN_REGION: "unknown region",
    ST_OUT_OF_RANGE: "out of range",
    ST_BUSY: "busy (SUOTA session active?)",
    ST_READ_ERROR: "read error",
    ST_NOT_AVAILABLE: "region not available in this build",
    ST_NO_REQUEST: "no request yet",
}
RETRYABLE = (ST_BUSY, ST_READ_ERROR, ST_NO_REQUEST)

HDR_LEN = 5  # status + offset
MAX_VALUE = 240
MAX_DATA = MAX_VALUE - HDR_LEN  # 235 with MTU >= 243
MAX_REQ_LEN = 0xFFFF  # u16 length field
REQ_SPAN = 0x8000  # bytes asked for per request (a round number keeps re-requests readable)
REG_RECORD = 6

CHUNK_TIMEOUT = 5.0  # seconds without the expected chunk, or an answer to any request -> try again
BUSY_DELAY = 1.0
RECONNECT_DELAY = 3.0

RC_OK, RC_FAIL, RC_REFUSED = 0, 1, 2

DEFAULT_OUT = os.path.normpath(os.path.join(HERE, "..", "..", "dumps"))


@dataclass(frozen=True)
class Region:
    rid: int
    name: str
    size: Optional[int]  # None: unknown, read until status 3
    base: Optional[int]  # bus address of offset 0, for display


REGIONS = {
    0: Region(0, "flash", 0x80000, 0),
    1: Region(1, "rom", 0x20000, 0x07F00000),
    2: Region(2, "otp", 0x10000, 0x07F80000),
    3: Region(3, "regs", None, None),
}

REG_NAMES = {
    0x50003200: "CHIP_ID1",
    0x50003201: "CHIP_ID2",
    0x50003202: "CHIP_ID3",
    0x50003203: "CHIP_SWC",
    0x50003204: "CHIP_REVISION",
    0x50003205: "CHIP_CONFIG1",
    0x50003206: "CHIP_CONFIG2",
    0x50003207: "CHIP_CONFIG3",
    0x5000320A: "CHIP_TEST1",
    0x5000320B: "CHIP_TEST2",
    0x50000002: "CLK_FREQ_TRIM",
    0x5000000A: "CLK_CTRL",
    0x50000014: "SYS_STAT",
    0x50000016: "TRIM_CTRL",
    0x50000028: "BANDGAP",
    0x5000002A: "ANA_STATUS",
    0x50000042: "POR_TIMER",
}


class DumpError(Exception):
    def __init__(self, message: str, rc: int = RC_FAIL, status: Optional[int] = None):
        super().__init__(message)
        self.rc = rc
        self.status = status


class LinkLost(Exception):
    pass


# --------------------------------------------------------------------------
# Protocol (pure)


def parse_region(text: str) -> Region:
    t = text.strip().lower()
    for r in REGIONS.values():
        if t == r.name:
            return r
    try:
        return REGIONS[int(t, 0)]
    except (ValueError, KeyError):
        raise ValueError(f"unknown region {text!r} (flash, rom, otp, regs or 0..3)")


def encode_request(region: int, offset: int, length: int) -> bytes:
    if not 0 <= region <= 0xFF:
        raise ValueError("region must fit u8")
    if not 0 <= offset <= 0xFFFFFFFF:
        raise ValueError("offset must fit u32")
    if not 1 <= length <= MAX_REQ_LEN:
        raise ValueError(f"length must be 1..{MAX_REQ_LEN}")
    return struct.pack("<BIH", region, offset, length)


def parse_chunk(value: bytes) -> Tuple[int, int, bytes]:
    """(status, offset, data); raises ValueError on a value shorter than the 5-byte header."""
    if len(value) < HDR_LEN:
        raise ValueError(f"DUMP_DATA value too short ({len(value)} B)")
    if len(value) > MAX_VALUE:
        raise ValueError(f"DUMP_DATA value too long ({len(value)} B > {MAX_VALUE})")
    return value[0], int.from_bytes(value[1:5], "little"), bytes(value[5:])


def max_data_for_mtu(mtu: int) -> int:
    return min(mtu - 3, MAX_VALUE) - HDR_LEN


def status_name(st: int) -> str:
    return STATUS_NAMES.get(st, f"unknown status 0x{st:02x}")


def decode_regs(data: bytes) -> List[Tuple[int, int, str]]:
    out = []
    for i in range(0, len(data) - len(data) % REG_RECORD, REG_RECORD):
        addr, val = struct.unpack_from("<IH", data, i)
        out.append((addr, val, REG_NAMES.get(addr, "")))
    return out


def format_regs(data: bytes) -> str:
    lines = []
    for addr, val, name in decode_regs(data):
        extra = ""
        if name.startswith("CHIP_ID") and 0x20 <= val < 0x7F:
            extra = f"  '{chr(val)}'"
        lines.append(f"  0x{addr:08x}  {name or '?':14s} 0x{val:04x}{extra}")
    if len(data) % REG_RECORD:
        lines.append(f"  ({len(data) % REG_RECORD} trailing bytes ignored)")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Output file with resume


def _no_link(path: str, flags: int) -> int:
    """Opener of the files that are changed in place: a link in the output directory must not lead
    to another file."""
    # no more than that (hard links, Windows): who can write there can replace the dump itself
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o666)


class DumpFile:
    """``.part`` file + JSON sidecar recording the verified contiguous prefix."""

    def __init__(self, out_dir: str, region: Region, offset: int, length: Optional[int], address: str):
        self.address = address
        self.images: Optional[List[str]] = None  # region flash: see read_images()
        self.out_dir = out_dir
        self.region = region
        self.offset = offset
        self.length = length
        tag = f"{length:08x}" if length is not None else "all"
        self.base = os.path.join(out_dir, f"{region.name}_{offset:08x}_{tag}")
        self.part = self.base + ".bin.part"
        self.meta = self.base + ".bin.part.json"
        self.done = 0
        self.crc = 0
        self.fh = None

    def final_path(self, length: Optional[int] = None) -> str:
        n = self.length if self.length is not None else (self.done if length is None else length)
        return os.path.join(self.out_dir, f"{self.region.name}_{self.offset:08x}_{n:08x}.bin")

    @contextlib.contextmanager
    def locked(self):
        """Keeps other runs out of the output directory: two of them could end in the same file even
        if they begin with different ones (regs with and without --length). The system drops the lock
        when the process ends, however it ends. Windows cannot lock a directory: there it is a file
        in it, which stays."""
        fd = None
        try:
            try:
                os.makedirs(self.out_dir, mode=0o700, exist_ok=True)
                if fcntl:
                    fd = os.open(self.out_dir, os.O_RDONLY)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    fd = os.open(os.path.join(self.out_dir, ".lock"), os.O_RDWR | os.O_CREAT)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as e:
                raise DumpError(f"another run writes into {self.out_dir}, or it cannot be locked: {e}", RC_REFUSED)
            yield
        finally:
            if fd is not None:
                os.close(fd)

    def _meta(self, done: int, crc: int) -> dict:
        return {"region": self.region.name, "region_id": self.region.rid, "offset": self.offset,
                "length": self.length, "done": done, "crc32": crc,
                "address": self.address, "images": self.images,
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S")}

    def resume(self, log=print) -> int:
        """Load the verified prefix of an earlier run; returns bytes already done."""
        if not os.path.exists(self.part) or not os.path.exists(self.meta):
            return 0
        try:
            with open(self.meta) as f:
                m = json.load(f)
            same = (m.get("region_id") == self.region.rid and m.get("offset") == self.offset
                    and m.get("length") == self.length)
            address, images = m.get("address"), m.get("images")
            done = int(m.get("done", 0))
            crc = int(m.get("crc32", 0))
        except (OSError, ValueError, TypeError) as e:
            log(f"  ignoring unreadable progress file ({e}); starting over")
            return 0
        if not same:
            log("  progress file belongs to another request; starting over")
            return 0
        if str(address).lower() != self.address.lower():
            log("  the partial dump is of another clock, or does not say of which; starting over")
            return 0
        with open(self.part, "rb") as f:
            prefix = f.read(done)
        if len(prefix) != done or (zlib.crc32(prefix) & 0xFFFFFFFF) != crc:
            log("  partial file does not match its progress record; starting over")
            return 0
        self.done, self.crc, self.images = done, crc, images
        return done

    def start_over_if_changed(self, images: List[str]) -> bool:
        """Record the clock's images. True: the data so far comes from other ones (an upload in
        between), and was dropped."""
        changed = bool(self.done) and self.images != images
        if changed:
            self.close()
            self.done = self.crc = 0
        self.images = images
        return changed

    def _open(self):
        if self.fh is None:
            os.makedirs(self.out_dir, mode=0o700, exist_ok=True)
            mode = "r+b" if os.path.exists(self.part) else "wb"
            self.fh = open(self.part, mode, opener=_no_link)
            self.fh.truncate(self.done)  # drop anything past the verified prefix

    def append(self, data: bytes) -> None:
        """Counts ``data`` only when it and its progress record are written: after an error the
        same chunk comes again, and goes to the same place."""
        self._open()
        self.fh.seek(self.done)
        self.fh.write(data)
        self.fh.flush()
        done, crc = self.done + len(data), zlib.crc32(data, self.crc) & 0xFFFFFFFF
        tmp = self.meta + ".tmp"
        with open(tmp, "w", opener=_no_link) as f:
            json.dump(self._meta(done, crc), f)
        os.replace(tmp, self.meta)
        self.done, self.crc = done, crc

    def close(self) -> None:
        fh, self.fh = self.fh, None  # closed also if this fails
        if fh is not None:
            fh.close()

    def finalize(self, force: bool = False) -> str:
        self.close()
        final = self.final_path()
        if os.path.exists(final) and not force:
            raise DumpError(f"{final} exists (the dump is kept in {self.part}); use --force", RC_REFUSED)
        self._open()  # drops what is past the verified prefix; an empty dump gets its file here
        self.close()
        with open(self.part, "rb") as f:
            data = f.read()
        if (len(data) != self.done or zlib.crc32(data) & 0xFFFFFFFF != self.crc
                or self.length not in (None, self.done)):
            self.done = 0  # nothing to resume
            raise DumpError(f"{self.part} does not hold what the clock sent; run again to start over")
        os.replace(self.part, final)
        with contextlib.suppress(FileNotFoundError):
            os.remove(self.meta)
        return final


# --------------------------------------------------------------------------
# Dump engine


def _check_status(st: int, offset: int, auto_end: bool) -> Optional[str]:
    """None for OK; 'eof' when out-of-range ends an auto-length dump; 'retry' for transient
    statuses; raises DumpError for fatal ones."""
    if st == ST_OK:
        return None
    if st == ST_OUT_OF_RANGE and auto_end:
        return "eof"
    if st in RETRYABLE:
        return "retry"
    raise DumpError(f"device answered '{status_name(st)}' (status {st}) at offset 0x{offset:x}", RC_REFUSED, st)


class Dumper:
    """Reads one range into ``sink``, of which it uses only ``offset`` and ``append(data)``."""

    def __init__(self, t: U.Transport, region: Region, sink: DumpFile, start: int, end: Optional[int], *,
                 read_mode: bool = False, retries: int = 5, log: Callable[[str], None] = print,
                 progress: bool = True):
        self.t = t
        self.region = region
        self.sink = sink
        self.pos = start
        self.end = end  # None: read records until status 3
        self.read_mode = read_mode
        self.retries = retries
        self.log = log
        self.progress = progress
        self.q: "asyncio.Queue[bytes]" = asyncio.Queue()
        self.fails = 0
        self.eof = False
        self.last_pct = -1

    def _req_len(self) -> int:
        if self.end is None:
            return REG_RECORD
        return min(self.end - self.pos, REQ_SPAN)

    def _fail(self, why: str) -> None:
        self.fails += 1
        if self.fails > self.retries:
            raise DumpError(f"giving up at offset 0x{self.pos:x} after {self.retries} retries: {why}")
        self.log(f"  retry {self.fails}/{self.retries} at offset 0x{self.pos:x}: {why}")

    def _link_check(self, exc: Optional[BaseException] = None) -> None:
        if not self.t.is_connected():
            raise LinkLost(f"link lost at offset 0x{self.pos:x}" + (f" ({exc!r})" if exc else ""))

    def _accept(self, off: int, data: bytes, req_end: int) -> bool:
        """Append an in-order chunk; False if it is not the next expected one."""
        if off != self.pos or not data or len(data) > min(req_end - self.pos, MAX_DATA):
            return False
        self.sink.append(data)
        self.pos += len(data)
        self.fails = 0
        self._progress()
        return True

    def _progress(self) -> None:
        if self.end is None or not self.progress:
            return
        total = self.end - self.sink.offset
        pct = 100 * (self.pos - self.sink.offset) // total if total else 100
        if pct // 5 != self.last_pct // 5:
            self.last_pct = pct
            self.log(f"  {pct:3d}%  0x{self.pos:x}/0x{self.end:x}")

    async def _request(self, length: int) -> bool:
        try:
            await U.give_up_after(CHUNK_TIMEOUT, self.t.write(
                DUMP_REQ_UUID, encode_request(self.region.rid, self.pos, length), True))
            return True
        except Exception as e:  # noqa: BLE001
            self._link_check(e)
            self._fail(f"request write failed: {e!r}")
            return False

    async def run(self) -> int:
        if not self.read_mode:
            await U.give_up_after(CHUNK_TIMEOUT, self.t.start_notify(DUMP_DATA_UUID, self.q.put_nowait))
        try:
            while not self.eof and (self.end is None or self.pos < self.end):
                if self.read_mode:
                    await self._step_read()
                else:
                    await self._step_notify()
        finally:
            if not self.read_mode:
                with contextlib.suppress(Exception):
                    await U.give_up_after(CHUNK_TIMEOUT, self.t.stop_notify(DUMP_DATA_UUID))
        return self.pos

    async def _handle_status(self, st: int, off: int) -> bool:
        """True if the chunk is data (status OK); False if handled (eof/retry)."""
        verdict = _check_status(st, off, self.end is None)
        if verdict is None:
            return True
        if verdict == "eof":
            self.eof = True
            return False
        self._fail(f"device status '{status_name(st)}'")
        if st == ST_BUSY:
            await asyncio.sleep(BUSY_DELAY)
        return False

    async def _step_read(self) -> None:
        length = self._req_len()
        if not await self._request(length):
            return
        try:
            value = await U.give_up_after(CHUNK_TIMEOUT, self.t.read(DUMP_DATA_UUID))
        except Exception as e:  # noqa: BLE001
            self._link_check(e)
            self._fail(f"read failed: {e!r}")
            return
        try:
            st, off, data = parse_chunk(value)
        except ValueError as e:
            self._fail(str(e))
            return
        if not await self._handle_status(st, off):
            return
        if not self._accept(off, data, self.pos + length):
            self._fail(f"unexpected chunk (offset 0x{off:x}, {len(data)} B)")

    async def _step_notify(self) -> None:
        while not self.q.empty():  # stale values of an earlier request
            self.q.get_nowait()
        length = self._req_len()
        if not await self._request(length):
            return
        early = self.q.qsize()  # came while the request was on its way: also from the one before
        req_end = self.pos + length
        while self.pos < req_end:
            try:
                value = await asyncio.wait_for(self.q.get(), CHUNK_TIMEOUT)
            except asyncio.TimeoutError:
                self._link_check()
                self._fail("timeout waiting for a chunk")
                return
            early -= 1
            try:
                st, off, data = parse_chunk(value)
            except ValueError as e:
                self._fail(str(e))
                return
            if not await self._handle_status(st, off):
                return
            if self._accept(off, data, req_end):
                continue
            if early >= 0 or off + len(data) <= self.pos:
                continue  # of the request before, or a duplicate of data we already have
            self._fail(f"gap: expected offset 0x{self.pos:x}, got 0x{off:x} ({len(data)} B)")
            return


# --------------------------------------------------------------------------
# Runner


@contextlib.asynccontextmanager
async def connect(a):
    """The only place that touches real BLE (delegates to suota_upload); tests replace it."""
    async with U.connect_transport(a) as t:
        yield t


async def read_images(t: U.Transport, region: Region, retries: int, log=print) -> List[str]:
    """What the banks hold: their image headers (id, CRC, version, build time) up to the bytes that
    the boot guard changes. Empty if BOOT_STATUS does not say where the banks are."""
    try:
        bs = P.parse_boot_status(await U.give_up_after(CHUNK_TIMEOUT, t.read(P.BOOT_STATUS_UUID)))
    except P.BootStatusError as e:  # no fault of the link: another try gives the same
        raise DumpError(f"cannot find out which images the clock holds: {e}", RC_REFUSED)
    images = []
    for offset in (bs.offset1, bs.offset2):
        if offset:
            parts: List[bytes] = []
            await Dumper(t, region, SimpleNamespace(offset=offset, append=parts.append), offset,
                         offset + P.HEADER_FIXED, read_mode=True, retries=retries,
                         log=log, progress=False).run()
            images.append(b"".join(parts).hex())
    return images


async def run_dump(a, region: Region, sink: DumpFile, start: int, end: Optional[int], log=print) -> int:
    """Connect (and reconnect on link loss) until the range is dumped; returns the end position."""
    pos = start
    reconnects = 0

    async def changed(t: U.Transport) -> bool:
        """True, and back to the start, if the data so far comes from other images."""
        nonlocal pos
        if region.rid != 0 or not sink.start_over_if_changed(await read_images(t, region, a.retries, log)):
            return False
        log("  the images in the clock have changed since the dump began; starting over")
        pos = sink.offset
        return True

    while True:
        try:
            async with connect(a) as t:
                if not t.has_service(P.VENDOR_SERVICE_UUID):
                    raise DumpError("device has no open-firmware vendor service (stock firmware?)", RC_REFUSED)
                if not t.has_characteristic(DUMP_REQ_UUID):
                    raise DumpError("this image has no dump function, only the recovery image has it: see "
                                    "docs/install.md. If that one is running, turn this computer's Bluetooth "
                                    "off and on: it may remember the image before", RC_REFUSED)
                await changed(t)
                if region.rid == 0 and not sink.images:
                    log("  BOOT_STATUS names no banks: an upload during the dump would not be noticed")
                mtu = t.link_mtu()
                if mtu:
                    log(f"  link MTU {mtu}: up to {max_data_for_mtu(mtu)} data bytes per chunk")
                d = Dumper(t, region, sink, pos, end, read_mode=a.read_mode, retries=a.retries, log=log)
                try:
                    await d.run()
                finally:
                    pos = d.pos
                if not await changed(t):  # else also bytes from after an upload would be in the file
                    return pos
        except DumpError:
            raise
        except Exception as e:  # noqa: BLE001  (LinkLost, connect failures, bleak errors)
            reconnects += 1
            if reconnects > a.retries:
                raise DumpError(f"link lost {reconnects} times, giving up at offset 0x{pos:x}: {str(e) or repr(e)}")
            log(f"  connection problem ({str(e) or repr(e)}); reconnect {reconnects}/{a.retries} from offset 0x{pos:x}")
            await asyncio.sleep(RECONNECT_DELAY)


def hashes(path: str) -> Tuple[str, str]:
    md5, sha = hashlib.md5(), hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(65536), b""):
            md5.update(blk)
            sha.update(blk)
    return md5.hexdigest(), sha.hexdigest()


async def amain(a) -> int:
    try:
        region = parse_region(a.region)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return RC_REFUSED
    offset = a.offset
    length = a.length
    if offset < 0 or (length is not None and length <= 0):
        print("ERROR: offset must be >= 0 and length > 0", file=sys.stderr)
        return RC_REFUSED
    if region.size is not None:
        if offset >= region.size:
            print(f"ERROR: offset 0x{offset:x} is beyond {region.name} (0x{region.size:x} B)", file=sys.stderr)
            return RC_REFUSED
        if length is None:
            length = region.size - offset
        if offset + length > region.size:
            print(f"ERROR: 0x{offset:x}+0x{length:x} runs past {region.name} (0x{region.size:x} B)", file=sys.stderr)
            return RC_REFUSED
    sink = DumpFile(a.out, region, offset, length, a.address)
    if length is not None and os.path.exists(sink.final_path()) and not a.force:
        print(f"ERROR: {sink.final_path()} exists; use --force to dump again", file=sys.stderr)
        return RC_REFUSED
    try:
        with sink.locked():
            try:
                return await dump_to(a, region, sink)
            finally:  # under the lock: closing the file tries a failed write again
                with contextlib.suppress(OSError):  # the chunk of that write is not counted
                    sink.close()
    except DumpError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        if sink.done:
            print(f"Partial dump kept: {sink.part} (0x{sink.done:x} B); re-run to resume.", file=sys.stderr)
        return e.rc


async def dump_to(a, region: Region, sink: DumpFile) -> int:
    """Resume or start the dump, finish its file and print what it is."""
    offset, length = sink.offset, sink.length
    done = sink.resume()
    if done:
        print(f"Resuming {sink.part}: 0x{done:x} bytes already verified"
              + (" in an earlier run, nothing left to read; checking the clock" if done == length else ""))
    start = offset + done
    end = None if length is None else offset + length
    where = f"0x{offset:x}" + (f"..0x{end:x}" if end is not None else " until the end of the table")
    print(f"Dumping {region.name} {where} ({'read' if a.read_mode else 'notify'} mode) -> {sink.part}")
    await run_dump(a, region, sink, start, end)  # also if nothing is left: it checks the images
    path = sink.finalize(a.force)
    md5, sha = hashes(path)
    size = os.path.getsize(path)
    print(f"Done: {path}\n  size   {size} B (0x{size:x})\n  md5    {md5}\n  sha256 {sha}")
    if region.rid == 3:
        with open(path, "rb") as f:
            print("Registers:\n" + format_regs(f.read()))
    return RC_OK


def build_parser():
    ap = argparse.ArgumentParser(description="Read-only memory dump from the LYWSD02-open recovery image (BLE).")
    ap.add_argument("--address", required=True, help="BLE MAC (Linux/Windows) or CoreBluetooth UUID (macOS)")
    ap.add_argument("--region", required=True, help="flash | rom | otp | regs | 0..3")
    ap.add_argument("--offset", type=lambda s: int(s, 0), default=0, help="start offset in the region (default 0)")
    ap.add_argument("--length", type=lambda s: int(s, 0), default=None,
                    help="bytes to dump (default: to the end of the region; regs: until the table ends)")
    ap.add_argument("--out", default=DEFAULT_OUT, help="output directory (default: dumps/, git-ignored)")
    ap.add_argument("--read-mode", action="store_true", help="request + read per chunk instead of notifications")
    ap.add_argument("--retries", type=int, default=5, help="retries per chunk and reconnects (default 5)")
    ap.add_argument("--force", action="store_true", help="overwrite an existing complete dump")
    ap.add_argument("--connect-timeout", type=U.seconds, default=30.0)
    return ap


def main(argv=None) -> int:
    return U.run(amain(build_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
