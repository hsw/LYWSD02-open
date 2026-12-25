"""Dialog SUOTA (service 0xFEF5, v1.3) protocol logic, transport-agnostic.

Pure Python, no BLE and no I/O: image parsing, block/chunk planning,
command/status encoding and a notification-driven state machine
(:class:`SuotaSession`).  A runner (see ``suota_upload.py``) executes the
:class:`Write` actions the session returns and feeds SERV_STATUS
notifications back via :meth:`SuotaSession.on_status`.

The sequence follows the Dialog SUOTA Android reference app
(``SuotaManager`` / ``BluetoothManager`` / ``File``) and the receiver
(``app_suotar.c`` / ``app_suotar_task.c`` in the DA1458x SDK: 6.0.12, which the stock
receiver is like, and 6.0.24, which ours is built from):

1. enable notifications on SERV_STATUS (done by the runner)
2. write MEM_DEV  = 0x13000000 | bank        -> wait IMG_STARTED (0x10)
3. write GPIO_MAP                            (SPI pin map)
4. write PATCH_LEN = block size
5. stream the block as PATCH_DATA chunks     -> wait CMP_OK (0x02) per block
   (before a final *partial* block PATCH_LEN is rewritten)
6. write MEM_DEV  = 0xFE000000 (image end)   -> wait CMP_OK (CRC verified)
7. write MEM_DEV  = 0xFD000000 (reboot)      -> optional
On error: MEM_DEV = 0xFF000000 (service exit).
"""

from __future__ import annotations

import copy
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional, Sequence, Tuple, Union

# --------------------------------------------------------------------------
# GATT identifiers of the Dialog SUOTA service

SERVICE_UUID = "0000fef5-0000-1000-8000-00805f9b34fb"
CHAR_UUIDS = {
    "MEM_DEV": "8082caa8-41a6-4021-91c6-56f9b954cc34",
    "GPIO_MAP": "724249f0-5ec3-4b5f-8804-42345af08651",
    "MEM_INFO": "6c53db25-47a1-45fe-a022-7c92fb334fd4",
    "PATCH_LEN": "9d84b9a3-000c-49d8-9183-855b673fda31",
    "PATCH_DATA": "457871e8-d516-4ca1-9116-57d0b17b9cb2",
    "SERV_STATUS": "5f78df94-798c-46f5-990a-b3eb6a065c88",
    "VERSION": "64b4e8b5-0de5-401b-a21d-acc8db3b913a",
    "PD_SIZE": "42c3dfdd-77be-4d9c-8454-8f875267fb3b",
    "MTU": "b7de1eea-823d-43bb-a3af-c4903dfce23c",
}
# --------------------------------------------------------------------------
# Commands / status codes (suotar.h, app_suotar.h)

MEM_TYPE_SPI = 0x13  # external SPI flash image (SUOTAR_IMG_SPI_FLASH)
CMD_REBOOT = 0xFD000000
CMD_IMG_END = 0xFE000000
CMD_SERVICE_EXIT = 0xFF000000

# SPI pin map 0x05060300: MISO=P0_5, MOSI=P0_6, CS=P0_3, CLK=P0_0 (per-byte: MISO<<24|MOSI<<16|CS<<8|CLK)
GPIO_MAP_LYWSD02 = 0x05060300

ST_SRV_STARTED = 0x01
ST_CMP_OK = 0x02
ST_SRV_EXIT = 0x03
ST_IMG_STARTED = 0x10
ST_SAME_IMG = 0x15
ST_NOT_READY = 0x20  # open firmware: bank CRC check not finished in this boot (retry)

STATUS_NAMES = {
    0x01: "SRV_STARTED",
    0x02: "CMP_OK",
    0x03: "SRV_EXIT",
    0x04: "CRC_ERR (overall image CRC failed)",
    0x05: "PATCH_LEN_ERR (received length != PATCH_LEN)",
    0x06: "EXT_MEM_WRITE_ERR (SPI flash write/erase failed)",
    0x07: "INT_MEM_ERR (block larger than receiver buffer)",
    0x08: "INVAL_MEM_TYPE",
    0x09: "APP_ERROR",
    0x10: "IMG_STARTED",
    0x11: "INVAL_IMG_BANK",
    0x12: "INVAL_IMG_HDR (bad signature, encrypted image or first block < 64 bytes)",
    0x13: "INVAL_IMG_SIZE (image does not fit the bank)",
    0x14: "INVAL_PRODUCT_HDR (no product header in flash)",
    0x15: "SAME_IMG_ERR (target bank already holds this version+timestamp)",
    0x16: "EXT_MEM_READ_ERR",
    0x19: "LOCKED (open firmware: an image was completed in this boot; reboot to apply it)",
    0x20: "NOT_READY (open firmware: its background CRC check of the banks has not finished "
          "in this boot; nothing was written, retry in a few seconds)",
}

RECEIVER_BUFFER = 0x200  # SUOTA_OVERALL_PD_SIZE: max PATCH_LEN
HEADER_SIZE = 64  # CODE_OFFSET: first block must contain the whole header
HEADER_FIXED = 33  # its bytes from here on are reserved: the boot guard of our firmware uses them
TIMESTAMP_OFFSET = 28  # build time in the header
DEFAULT_BLOCK_SIZE = 240  # reference app default
DEFAULT_CHUNK_SIZE = 20  # reference default when PD_SIZE/MTU are unreadable
DEFAULT_MTU = 23


def printable(s: str) -> str:
    """Text from a device or an image, safe to print: control characters become '?'."""
    return "".join(c if c.isprintable() else "?" for c in s)


def version_bytes(raw: bytes) -> bytes:
    """A version from an image header, BOOT_STATUS (which repeats that field for the other bank) or
    Device Information, without the padding: only NUL and 0xFF up to the end are that. Compare
    these: two versions can look the same as text."""
    return bytes(raw).rstrip(b"\x00\xff")


def version_text(raw: bytes) -> str:
    """``version_bytes()`` to print."""
    return printable(version_bytes(raw).decode("ascii", "replace"))


def status_name(code: int) -> str:
    return STATUS_NAMES.get(code, f"UNKNOWN(0x{code:02x})")


# --------------------------------------------------------------------------
# Image parsing


class ImageError(ValueError):
    pass


@dataclass(frozen=True)
class ImageInfo:
    signature: bytes
    valid_flag: int
    image_id: int
    code_size: int
    crc32: int
    version: str
    version_raw: bytes
    timestamp: int
    encryption: int
    file_size: int

    @property
    def timestamp_str(self) -> str:
        try:
            return datetime.fromtimestamp(self.timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        except (OverflowError, OSError, ValueError):
            return "invalid"


@dataclass(frozen=True)
class Image:
    info: ImageInfo
    data: bytes  # the file exactly as on disk (header + code)

    @property
    def payload(self) -> bytes:
        """What goes over the air: file + 1 trailing XOR checksum byte."""
        return self.data + bytes([xor_checksum(self.data)])


def xor_checksum(data: bytes) -> int:
    c = 0
    for b in data:
        c ^= b
    return c


def parse_image(data: bytes) -> Image:
    """Validate a Dialog single-image file (64-byte header + code); raise ImageError."""
    if len(data) < HEADER_SIZE + 1:
        raise ImageError(f"file too short ({len(data)} bytes) for a 64-byte header plus code")
    sig = data[0:2]
    if sig != b"\x70\x51":
        raise ImageError(f"bad signature {sig.hex()} (expected 7051); not a Dialog single image "
                         "(a product header 7052 or a raw .bin?)")
    valid = data[2]
    image_id = data[3]
    code_size, crc = struct.unpack_from("<II", data, 4)
    version_raw = bytes(data[12:28])
    timestamp = struct.unpack_from("<I", data, TIMESTAMP_OFFSET)[0]
    encryption = data[32]
    if code_size == 0:
        raise ImageError("header code_size is 0")
    if len(data) != HEADER_SIZE + code_size:
        raise ImageError(f"size mismatch: file is {len(data)} bytes, header says 64 + {code_size} = "
                         f"{HEADER_SIZE + code_size}")
    actual = zlib.crc32(data[HEADER_SIZE:]) & 0xFFFFFFFF
    if actual != crc:
        raise ImageError(f"CRC32 mismatch: header 0x{crc:08x}, computed 0x{actual:08x}")
    info = ImageInfo(sig, valid, image_id, code_size, crc, version_text(version_raw), version_raw,
                     timestamp, encryption, len(data))
    return Image(info, bytes(data))


def with_other_timestamp(img: Image) -> Image:
    """The same firmware with one bit of the header's build time changed. The receiver compares
    that field to recognise an image it has; the CRC does not cover it, and neither the
    bootloader nor the boot guard uses it."""
    data = bytearray(img.data)
    data[TIMESTAMP_OFFSET] ^= 1
    return parse_image(bytes(data))


# --------------------------------------------------------------------------
# Encoding helpers


def mem_dev_value(bank: int) -> int:
    """MEM_DEV for starting an SPI-flash image upload. bank: 0=auto(older), 1, 2."""
    if bank not in (0, 1, 2):
        raise ValueError("bank must be 0 (auto), 1 or 2")
    return (MEM_TYPE_SPI << 24) | bank


def u32(v: int) -> bytes:
    return struct.pack("<I", v)


def u16(v: int) -> bytes:
    return struct.pack("<H", v)


def effective_chunk_size(pd_size: Optional[int], mtu: Optional[int], link_mtu: Optional[int] = None) -> int:
    """Reference ``updateFileChunkSize``: min(PATCH_DATA size, MTU - 3).

    ``link_mtu`` is the ATT MTU actually negotiated by the host stack, if known.
    """
    pd = pd_size or DEFAULT_CHUNK_SIZE
    m = mtu or DEFAULT_MTU
    if link_mtu:
        m = min(m, link_mtu)
    return max(1, min(pd, m - 3))


def effective_block_size(requested: int, chunk: int, total: int) -> int:
    """Reference ``File.setFileBlockSize``: max(block, chunk), clamped to the data length."""
    if requested < HEADER_SIZE:
        raise ValueError(f"block size must be >= {HEADER_SIZE} (the first block carries the image header)")
    if requested > RECEIVER_BUFFER:
        raise ValueError(f"block size must be <= {RECEIVER_BUFFER} (receiver buffer)")
    return min(max(requested, chunk), total, RECEIVER_BUFFER)


def last_block_xor_only(file_len: int, block: int) -> bool:
    """True if the final PATCH_DATA block would carry only the trailing XOR byte.

    The payload is ``file_len + 1`` bytes; its last block holds just the XOR byte when
    ``file_len`` is a multiple of the block size.  Such a block is never sent.
    """
    return file_len % block == 0


def plan_block_size(requested: int, chunk: int, file_len: int,
                    adjust: bool = True) -> Tuple[int, int, List[str]]:
    """Pick (block size, chunk size, notes) so that the last block carries >= 1 image byte.

    Starts from :func:`effective_block_size`; if the last block would be XOR-only, walks the
    block size downward (never below the 64-byte header) and shrinks the chunk size to the
    block size when the block drops below it.  ``adjust=False`` refuses instead.
    """
    total = file_len + 1
    block = effective_block_size(requested, chunk, total)
    if not last_block_xor_only(file_len, block):
        return block, min(chunk, block), []
    why = (f"the image file ({file_len} B) is a multiple of block size {block}, so the last block would "
           "carry only the trailing XOR byte, which is not allowed")
    if not adjust:
        raise PlanError(f"{why}; pick another --block-size or drop --strict-block-size")
    # downward first (keeps blocks <= what was asked for), then upward for tiny images
    upper = min(RECEIVER_BUFFER, total)
    for b in list(range(block - 1, HEADER_SIZE - 1, -1)) + list(range(block + 1, upper + 1)):
        if not last_block_xor_only(file_len, b):
            note = f"block size {block} -> {b}: {why}"
            if b < chunk:
                note += f"; chunk size {chunk} -> {b}"
            return b, min(chunk, b), [note]
    raise PlanError(f"{why}; no block size in {HEADER_SIZE}..{upper} avoids it")


def split_block(block: bytes, chunk: int) -> List[bytes]:
    return [block[i:i + chunk] for i in range(0, len(block), chunk)]


# --------------------------------------------------------------------------
# State machine


@dataclass
class Write:
    char: str  # key of CHAR_UUIDS
    data: bytes
    response: bool
    desc: str
    kind: str = "ctl"  # ctl | data

    @property
    def uuid(self) -> str:
        return CHAR_UUIDS[self.char]


class SuotaError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


S_NEW, S_WAIT_START, S_WAIT_BLOCK, S_WAIT_END, S_UPLOADED, S_REBOOTING, S_FAILED = (
    "new", "wait_img_started", "wait_block_ack", "wait_end_ack", "uploaded", "rebooting", "failed")


class SuotaSession:
    """Notification-driven upload state machine (no I/O)."""

    def __init__(self, image: Image, bank: int = 0, chunk_size: int = DEFAULT_CHUNK_SIZE,
                 block_size: int = DEFAULT_BLOCK_SIZE, gpio_map: int = GPIO_MAP_LYWSD02,
                 adjust_block: bool = True):
        self.image = image
        self.bank = bank
        self.mem_dev = mem_dev_value(bank)
        self.gpio_map = gpio_map
        self.payload = image.payload
        self.block_size, self.chunk_size, self.plan_notes = plan_block_size(
            block_size, chunk_size, len(image.data), adjust_block)
        self.blocks = [self.payload[i:i + self.block_size] for i in range(0, len(self.payload), self.block_size)]
        self.state = S_NEW
        self.error: Optional[SuotaError] = None
        self.closed = False  # set by the runner: nothing of this session is still on its way
        self.block_idx = 0  # block currently in flight
        self.bytes_acked = 0

    # -- queries
    @property
    def failed(self) -> bool:
        return self.state == S_FAILED

    @property
    def uploaded(self) -> bool:
        return self.state in (S_UPLOADED, S_REBOOTING)

    @property
    def waiting(self) -> bool:
        return self.state in (S_WAIT_START, S_WAIT_BLOCK, S_WAIT_END)

    @property
    def total_blocks(self) -> int:
        return len(self.blocks)

    @property
    def not_ready(self) -> bool:
        """Refused at MEM_DEV with NOT_READY: nothing was written; :meth:`restart` may try
        the same session again once the firmware's CRC check has finished."""
        return (self.state == S_FAILED and self.error is not None
                and self.error.status == ST_NOT_READY and self.block_idx == 0
                and self.bytes_acked == 0)

    def restart(self) -> None:
        assert self.not_ready
        self.state = S_NEW
        self.error = None

    # -- action builders
    def _patch_len(self, n: int) -> Write:
        return Write("PATCH_LEN", u16(n), True, f"PATCH_LEN = {n}")

    def _block_writes(self, idx: int, with_len: bool) -> List[Write]:
        out: List[Write] = []
        blk = self.blocks[idx]
        if with_len:
            out.append(self._patch_len(len(blk)))
        chunks = split_block(blk, self.chunk_size)
        for j, c in enumerate(chunks):
            out.append(Write("PATCH_DATA", c, False,
                             f"block {idx + 1}/{len(self.blocks)} chunk {j + 1}/{len(chunks)} ({len(c)} B)", "data"))
        return out

    def abort_writes(self) -> List[Write]:
        return [Write("MEM_DEV", u32(CMD_SERVICE_EXIT), True, "MEM_DEV = SERVICE_EXIT (0xFF000000)")]

    def reboot_writes(self) -> List[Write]:
        return [Write("MEM_DEV", u32(CMD_REBOOT), True, "MEM_DEV = REBOOT (0xFD000000)")]

    # -- transitions
    def start(self) -> List[Write]:
        assert self.state == S_NEW
        self.state = S_WAIT_START
        return [Write("MEM_DEV", u32(self.mem_dev), True,
                      f"MEM_DEV = 0x{self.mem_dev:08x} (SPI flash, bank {self.bank or 'auto'})")]

    def _fail(self, msg: str, status: Optional[int] = None) -> List[Write]:
        self.state = S_FAILED
        self.error = SuotaError(msg, status)
        return []

    def on_status(self, code: int) -> List[Write]:
        """Feed one SERV_STATUS notification; returns the writes to perform next."""
        if self.state in (S_FAILED, S_UPLOADED, S_REBOOTING, S_NEW):
            return []
        if code == ST_SRV_STARTED:
            return []  # informational (patch mode); the image flow uses IMG_STARTED
        if self.state == S_WAIT_START:
            if code == ST_IMG_STARTED:
                self.state = S_WAIT_BLOCK
                self.block_idx = 0
                out = [Write("GPIO_MAP", u32(self.gpio_map), True, f"GPIO_MAP = 0x{self.gpio_map:08x}")]
                out += self._block_writes(0, with_len=True)
                return out
        elif self.state == S_WAIT_BLOCK:
            if code == ST_CMP_OK:
                self.bytes_acked += len(self.blocks[self.block_idx])
                self.block_idx += 1
                if self.block_idx >= len(self.blocks):
                    self.state = S_WAIT_END
                    return [Write("MEM_DEV", u32(CMD_IMG_END), True, "MEM_DEV = IMAGE END (0xFE000000)")]
                # PATCH_LEN is rewritten only when the (last) block has a different size
                relen = len(self.blocks[self.block_idx]) != len(self.blocks[self.block_idx - 1])
                return self._block_writes(self.block_idx, with_len=relen)
        elif self.state == S_WAIT_END:
            if code == ST_CMP_OK:
                self.state = S_UPLOADED
                return []
        # anything else is an error (or an unexpected status)
        where = f"block {self.block_idx + 1}/{len(self.blocks)}" if self.state == S_WAIT_BLOCK else self.state
        return self._fail(f"device reported {status_name(code)} [0x{code:02x}] while {where}", code)

    def on_reboot_sent(self) -> None:
        if self.state == S_UPLOADED:
            self.state = S_REBOOTING

    def on_timeout(self) -> None:
        self._fail(f"timeout waiting for device status in state {self.state}")

    def on_transport_error(self, exc: BaseException) -> None:
        self._fail(f"BLE transport error: {exc!r}")

    def on_plan_error(self, exc: "PlanError") -> None:
        self.state = S_FAILED
        self.error = exc


# --------------------------------------------------------------------------
# Plan validation: nothing reaches the receiver unless it passes this guard.
#
# The first flash of the open firmware goes through the stock receiver, so the rules are
# checked here, on the host: a valid bank only, a complete image before IMAGE END, no
# block without image data, the board's own flash pins in GPIO_MAP.


class PlanError(SuotaError):
    """A write (or a whole plan) violates the safe SUOTA sequence; nothing is sent."""


VALID_MEM_DEV_START = tuple((MEM_TYPE_SPI << 24) | b for b in (0, 1, 2))


class WriteGuard:
    """Stateful checker of the write sequence (pure).

    Call :meth:`check` before every write and :meth:`on_status` for every SERV_STATUS
    code the runner consumes.  Raises :class:`PlanError` on the first violation.
    """

    def __init__(self, image: Image, bank: Optional[int] = None):
        self.payload = image.payload
        self.file_len = len(image.data)
        self.bank = bank
        self.phase = "new"  # new, wait_start, started, blocks, wait_end, ended, closed
        self.gpio_done = False
        self.patch_len: Optional[int] = None
        self.pos = 0  # payload bytes sent so far
        self.block_end: Optional[int] = None  # end offset of the block being sent
        self.awaiting_ack = False  # a complete block has not been CMP_OK'd yet
        self.end_acked = False
        self.rebooted = False

    @staticmethod
    def _err(msg: str):
        raise PlanError(f"refusing to send: {msg}")

    def _need(self, cond: bool, msg: str) -> None:
        if not cond:
            self._err(msg)

    def check(self, w: Write) -> None:
        self._need(self.phase != "closed", f"{w.desc}: no write is allowed after SERVICE_EXIT or REBOOT")
        if w.char == "MEM_DEV":
            self._need(w.response and len(w.data) == 4, "MEM_DEV must be a 4-byte write with response")
            v = int.from_bytes(w.data, "little")
            if v == CMD_SERVICE_EXIT:
                self.phase = "closed"
                return
            if v >> 24 == MEM_TYPE_SPI:
                self._need(not image_end_sector_aligned(self.file_len),
                           f"image file ({self.file_len} B) ends on a 4 KB boundary, which is not "
                           "allowed")
                self._need(v in VALID_MEM_DEV_START,
                           f"invalid MEM_DEV 0x{v:08x}: only 0x13000000 | bank with bank 0, 1 or 2 is allowed")
                self._need(self.phase == "new", "MEM_DEV start may be sent only once, first")
                self._need(self.bank is None or (v & 0xFF) == self.bank,
                           f"MEM_DEV bank {v & 0xFF} differs from the planned bank {self.bank}")
                self.phase = "wait_start"
                return
            if v == CMD_IMG_END:
                self._need(self.phase == "blocks" and self.pos == len(self.payload)
                           and self.block_end is None and not self.awaiting_ack,
                           "IMAGE END before every block was sent and acknowledged (CMP_OK)")
                self.phase = "wait_end"
                return
            if v == CMD_REBOOT:
                self._need(self.phase == "ended", "REBOOT before the image end was acknowledged")
                self.phase = "closed"
                self.rebooted = True
                return
            self._err(f"MEM_DEV value 0x{v:08x} is not allowed")
        if w.char == "GPIO_MAP":
            self._need(w.response and len(w.data) == 4, "GPIO_MAP must be a 4-byte write with response")
            v = int.from_bytes(w.data, "little")
            self._need(v == GPIO_MAP_LYWSD02,
                       f"GPIO_MAP 0x{v:08x} != 0x{GPIO_MAP_LYWSD02:08x} (this board's SPI flash pins)")
            self._need(self.phase == "started" and not self.gpio_done,
                       "GPIO_MAP must be written once, after IMG_STARTED and before any PATCH_LEN")
            self.gpio_done = True
            return
        if w.char == "PATCH_LEN":
            self._need(w.response and len(w.data) == 2, "PATCH_LEN must be a 2-byte write with response")
            n = int.from_bytes(w.data, "little")
            self._need(self.phase in ("started", "blocks") and self.gpio_done,
                       "PATCH_LEN before IMG_STARTED/GPIO_MAP or after the image end")
            self._need(self.block_end is None and not self.awaiting_ack,
                       "PATCH_LEN while a block is in flight or not yet acknowledged")
            self._need(1 <= n <= RECEIVER_BUFFER, f"PATCH_LEN {n} outside 1..{RECEIVER_BUFFER} (receiver buffer)")
            if self.pos == 0:
                self._need(n >= HEADER_SIZE, f"first block {n} B < {HEADER_SIZE} B (must hold the image header)")
            self._need(self.pos + n <= len(self.payload),
                       f"PATCH_LEN {n} exceeds the remaining {len(self.payload) - self.pos} payload bytes")
            self.patch_len = n
            return
        if w.char == "PATCH_DATA":
            self._need(not w.response, "PATCH_DATA must be write-without-response")
            self._need(self.phase in ("started", "blocks") and self.gpio_done and self.patch_len,
                       "PATCH_DATA before IMG_STARTED/GPIO_MAP/PATCH_LEN or after the image end")
            self._need(not self.awaiting_ack, "PATCH_DATA before the previous block was acknowledged (CMP_OK)")
            if self.block_end is None:  # a new block starts
                end = self.pos + self.patch_len
                self._need(end <= len(self.payload),
                           f"block at {self.pos} of PATCH_LEN {self.patch_len} B runs past the payload "
                           f"({len(self.payload)} B): PATCH_LEN must be rewritten before a shorter last block")
                self._need(self.pos < self.file_len,
                           "final block would carry only the XOR byte; change the block size")
                self.block_end = end
                self.phase = "blocks"
            n = len(w.data)
            self._need(n > 0 and self.pos + n <= self.block_end,
                       f"PATCH_DATA chunk of {n} B crosses the block boundary at {self.block_end}")
            self._need(bytes(w.data) == self.payload[self.pos:self.pos + n],
                       f"PATCH_DATA at payload offset {self.pos} does not match the image")
            self.pos += n
            if self.pos == self.block_end:
                self.block_end = None
                self.awaiting_ack = True
            return
        self._err(f"write to unexpected characteristic {w.char}")

    def on_status(self, code: int) -> None:
        if self.phase == "wait_start" and code == ST_IMG_STARTED:
            self.phase = "started"
        elif self.awaiting_ack and code == ST_CMP_OK:
            self.awaiting_ack = False
        elif self.phase == "wait_end" and code == ST_CMP_OK:
            self.phase = "ended"
            self.end_acked = True

    def finish(self) -> None:
        """Raise unless the sequence is a complete, acknowledged upload."""
        self._need(self.end_acked and self.pos == len(self.payload),
                   "incomplete plan: the image end was never acknowledged")


Event = Union[Write, int]  # a write, or a SERV_STATUS code the receiver answers with


def validate_writes(events: Sequence[Event], image: Image, bank: Optional[int] = None,
                    complete: bool = True) -> WriteGuard:
    """Validate a whole write sequence (writes interleaved with expected statuses)."""
    g = WriteGuard(image, bank)
    for e in events:
        if isinstance(e, Write):
            g.check(e)
        else:
            g.on_status(e)
    if complete:
        g.finish()
    return g


def simulate_events(session: SuotaSession, reboot: bool = True) -> List[Event]:
    """Drive a copy of a fresh session against an ideal receiver; return writes + statuses."""
    if session.state != S_NEW:
        raise ValueError("session already started")
    s = copy.deepcopy(session)
    events: List[Event] = list(s.start())
    code = ST_IMG_STARTED
    for _ in range(len(s.blocks) + 3):
        events.append(code)
        events.extend(s.on_status(code))
        if s.failed:
            raise PlanError(f"plan simulation failed: {s.error}")
        if s.uploaded:
            break
        code = ST_CMP_OK
    else:
        raise PlanError("plan simulation did not terminate")
    if reboot:
        events.extend(s.reboot_writes())
    return events


def validate_session(session: SuotaSession, reboot: bool = True) -> None:
    """Pre-flight check of the whole plan; raises PlanError."""
    validate_writes(simulate_events(session, reboot), session.image, session.bank)


# --------------------------------------------------------------------------
# Vendor service of the open firmware: boot status + rollback control

# ---------------------------------------------------------------------------
# Write allowlist for every tool that goes through suota_upload's transports.
# fafafa01-... is a factory test function of the stock firmware that can erase data, so it
# is never written, whatever the payload; only the SUOTA characteristics, CONTROL and DUMP_REQ are writable.
FORBIDDEN_WRITE_PREFIXES = ("fafafa01",)
DUMP_REQ_UUID = "6e440005-572f-4b2f-aa76-156672495999"


def check_write_target(uuid: str) -> None:
    """Raise ValueError unless `uuid` is a characteristic our tools may write."""
    u = str(uuid).lower()
    if any(u.startswith(p) for p in FORBIDDEN_WRITE_PREFIXES):
        raise ValueError(f"refusing to write {u}: stock fafafa01 writes can erase flash")
    allowed = {CHAR_UUIDS[k] for k in ("MEM_DEV", "GPIO_MAP", "PATCH_LEN", "PATCH_DATA")}
    allowed |= {CONTROL_UUID, DUMP_REQ_UUID}
    if u not in allowed:
        raise ValueError(f"refusing to write {u}: not a SUOTA, CONTROL or DUMP_REQ characteristic")


# what stock firmware shows (docs/ble-api.md); ours has the two revisions, but not the service
XIAOMI_SERVICE_UUID = "0000fe95-0000-1000-8000-00805f9b34fb"
FW_REV_UUID = "00002a26-0000-1000-8000-00805f9b34fb"     # "1.1.2_0097"
SW_REV_UUID = "00002a28-0000-1000-8000-00805f9b34fb"     # "0097", as in the image header

VENDOR_SERVICE_UUID = "6e440001-572f-4b2f-aa76-156672495999"
BOOT_STATUS_UUID = "6e440002-572f-4b2f-aa76-156672495999"
CONTROL_UUID = "6e440003-572f-4b2f-aa76-156672495999"
BOOT_STATUS_LEN = 22        # format 1; format 2 extends it to BOOT_STATUS_V2_LEN
BOOT_STATUS_V2_LEN = 34
BOOT_STATUS_REASONS = {
    0: "active",
    1: "no flash layout (product header / banks unreadable)",
    2: "own bank unknown (RAM load?)",
    3: "other bank not bootable (header, size or encryption)",
    4: "counters full",
    5: "counters in an unknown state",
    6: "SUOTA started in this boot",
    7: "rolled back, reset pending",
}
GUARD_FLAG_NAMES = {
    0x01: "guard active",
    0x02: "attempt recorded",
    0x04: "survived recorded",
    0x08: "power-on boot",
    0x10: "low VBAT skip",
    0x20: "boot-time rollback failed",
    0x40: "other bank CRC OK",
    0x80: "other bank CRC FAILED",
}
GUARD_OTHER_CRC_OK = 0x40
GUARD_OTHER_CRC_FAILED = 0x80
CONTROL_ROLLBACK = b"ROLLBACK"
CONTROL_REBOOT = b"REBOOT"
# recovery window / safe mode (fw/app/recovery_logic.h, docs/behaviour.md)
CONTROL_HOLD = b"HOLD"        # only while the recovery window is open, else ATT 0x81
CONTROL_RESUME = b"RESUME"    # clear the crash counter, leave window / held / safe mode
ATT_ERR_WINDOW_CLOSED = 0x81


class BootStatusError(ValueError):
    pass


class BankPolicyError(ValueError):
    pass


@dataclass(frozen=True)
class BootStatus:
    running_bank: int  # 1/2, 0 = unknown
    running_imageid: int
    other_valid: bool
    other_imageid: int
    other_version_raw: bytes  # without padding
    gesture_armed: bool
    survived: bool
    fmt: int = 1
    # format 2 only (None for format 1)
    offset1: Optional[int] = None
    offset2: Optional[int] = None
    guard_flags: Optional[int] = None  # see GUARD_FLAG_NAMES
    reason: Optional[int] = None
    attempts_used: Optional[int] = None
    fail_streak: Optional[int] = None

    @property
    def other_version(self) -> str:
        return version_text(self.other_version_raw)

    @property
    def guard_active(self) -> Optional[bool]:
        return None if self.guard_flags is None else bool(self.guard_flags & 1)

    @property
    def other_crc_ok(self) -> Optional[bool]:
        """Format 2: the other bank passed its CRC check in this boot (None for format 1)."""
        return None if self.guard_flags is None else bool(self.guard_flags & GUARD_OTHER_CRC_OK)

    @property
    def other_crc_failed(self) -> Optional[bool]:
        return None if self.guard_flags is None else bool(self.guard_flags & GUARD_OTHER_CRC_FAILED)

    @property
    def other_bank(self) -> int:
        """The bank that is not running; 0 if the running bank is unknown."""
        return {1: 2, 2: 1}.get(self.running_bank, 0)

    def describe(self) -> str:
        rb = self.running_bank or "unknown"
        ob = self.other_bank or "unknown"
        other = (f"valid, version '{self.other_version}', imageid {self.other_imageid}"
                 if self.other_valid else "not valid")
        text = (f"running bank: {rb} (imageid {self.running_imageid})\n"
                f"other bank:   {ob} ({other})\n"
                f"gesture armed: {'yes' if self.gesture_armed else 'no'}, "
                f"survived: {'yes' if self.survived else 'no'}")
        if self.fmt >= 2:
            reason = BOOT_STATUS_REASONS.get(self.reason, f"code {self.reason}")
            text += (f"\nbank offsets: 0x{self.offset1:05x} / 0x{self.offset2:05x}\n"
                     f"guard: {'ACTIVE' if self.guard_active else 'inactive'} ({reason}), "
                     f"flags 0x{self.guard_flags:02x}, attempts used {self.attempts_used}, "
                     f"failed in a row {self.fail_streak}")
            names = [n for bit, n in GUARD_FLAG_NAMES.items() if self.guard_flags & bit]
            text += f"\nguard flags: {', '.join(names) or 'none'}"
            if self.other_crc_failed:
                crc = "FAILED (not a usable fallback)"
            elif self.other_crc_ok:
                crc = "verified OK in this boot"
            else:
                crc = ("not verified yet (the firmware checks it in the background from 1 s "
                       "after boot, about a second; re-run status)")
            text += f"\nother bank CRC: {crc}"
        return text


def parse_boot_status(data: bytes) -> BootStatus:
    """Format 1 (22 B) or format 2 (34 B; the first 22 bytes are the format-1 layout)."""
    if len(data) < BOOT_STATUS_LEN:
        raise BootStatusError(f"BOOT_STATUS too short: {len(data)} bytes, expected {BOOT_STATUS_LEN}")
    if data[0] not in (1, 2):
        raise BootStatusError(f"unsupported BOOT_STATUS format version {data[0]} (this tool knows 1, 2)")
    if data[0] == 2 and len(data) < BOOT_STATUS_V2_LEN:
        raise BootStatusError(f"BOOT_STATUS format 2 too short: {len(data)} bytes, "
                              f"expected {BOOT_STATUS_V2_LEN}")
    if data[1] > 2:
        raise BootStatusError(f"invalid running bank {data[1]}")
    if data[3] > 1:
        raise BootStatusError(f"invalid other-bank-valid flag {data[3]}")
    ver = version_bytes(data[5:21])
    flags = data[21]
    if data[0] == 1:
        return BootStatus(data[1], data[2], bool(data[3]), data[4], ver, bool(flags & 1), bool(flags & 2))
    return BootStatus(data[1], data[2], bool(data[3]), data[4], ver, bool(flags & 1), bool(flags & 2),
                      fmt=2,
                      offset1=int.from_bytes(data[22:26], "little"),
                      offset2=int.from_bytes(data[26:30], "little"),
                      guard_flags=data[30], reason=data[31],
                      attempts_used=data[32], fail_streak=data[33])


def sdk_find_old_img(id1: int, id2: int) -> int:
    """SDK ``app_find_old_img``: the bank auto mode overwrites when both banks are valid."""
    if id1 == 0xFF and id2 == 0xFF:
        return 1
    if id1 == 0xFF and id2 == 0:
        return 1
    if id2 == 0xFF and id1 == 0:
        return 2
    return 2 if id1 > id2 else 1


def receiver_auto_bank(status: BootStatus) -> int:
    """Bank the receiver picks for MEM_DEV bank 0 (auto); 0 if it cannot be predicted."""
    rb = status.running_bank
    if not rb:
        return 0
    if not status.other_valid:
        return status.other_bank
    ids = {rb: status.running_imageid, status.other_bank: status.other_imageid}
    return sdk_find_old_img(ids[1], ids[2])


def resolve_bank(requested: str, status: Optional[BootStatus], allow_overwrite_other: bool = False):
    """Map the --bank option to a MEM_DEV bank number (0 = receiver auto) and notes to print.

    requested: 'safe' | 'auto' | '1' | '2'. status: BOOT_STATUS of our firmware, or None
    when the device does not expose it (stock firmware).
    """
    notes: List[str] = []
    if requested not in ("safe", "auto", "1", "2"):
        raise BankPolicyError(f"bad bank {requested!r}")
    if requested == "safe":
        if status is None:
            notes.append("no BOOT_STATUS (stock firmware): 'safe' = auto; the receiver writes the "
                         "older/invalid bank and the running stock image stays")
            return 0, notes
        if status.running_bank == 0:
            raise BankPolicyError("running bank is unknown (BOOT_STATUS reports 0): cannot pick a safe bank; "
                                  "choose --bank 1|2 explicitly")
        if status.other_valid:
            notes.append(f"keeping other bank {status.other_bank}: version {status.other_version}")
        else:
            notes.append(f"other bank {status.other_bank} holds no valid image (nothing to keep)")
        notes.append(f"uploading into the RUNNING bank {status.running_bank}")
        return status.running_bank, notes
    # a failed CRC counts only with a known running bank: else nobody knows which bank is "the other"
    if status is None or not status.other_valid or (status.running_bank and other_bank_free(status)):
        return (0 if requested == "auto" else int(requested)), notes
    # BOOT_STATUS says the other bank holds a valid image
    if requested == "auto":
        # the receiver writes the older bank (SDK app_find_old_img); unsafe unless that is the running one
        if status.running_bank and receiver_auto_bank(status) == status.running_bank:
            return 0, notes
        if not allow_overwrite_other:
            raise BankPolicyError("--bank auto may overwrite the other (valid) bank "
                                  f"{status.other_bank or '?'} (version {status.other_version}); "
                                  "use --bank safe, or add --allow-overwrite-other")
        notes.append("WARNING: --allow-overwrite-other given")
        return 0, notes
    bank = int(requested)
    if bank != status.running_bank:  # the other bank, or running bank unknown
        if not allow_overwrite_other:
            raise BankPolicyError(f"bank {bank} is not the running bank and holds a valid image "
                                  f"(version {status.other_version}); add --allow-overwrite-other to overwrite it")
        notes.append(f"WARNING: overwriting valid bank {bank} (version {status.other_version}) "
                     "because --allow-overwrite-other was given")
    return bank, notes


# --------------------------------------------------------------------------
# Upload policy: image size vs. bank capacity, and the running-bank rule

STOCK_CODE_SIZE = 70556  # code size of the stock image 0097 (.img = 64 + 70556 = 70620 B)
FLASH_SIZE = 0x80000
FLASH_SECTOR = 0x1000
# Xiaomi secondary bootloader (flash 0x0000, docs/behaviour.md "Secondary
# bootloader"); the firmware's boot_guard_logic.h holds the same numbers:
BANK_MIN = 0x2000          # its code ends at 0x18B0: no bank header below this
BOOT_READ_LIMIT = 0x40000  # it sizes the part by REMS and clamps every read to 0x40000
MAX_CODE_SIZE = 0x16000    # 90112 B: a longer image overwrites the loader in SysRAM
# flash the firmware never lets a bank header or window into (inclusive): all Xiaomi
# data from the MIBLE DB to the end of flash (product header, hw record, config, bonds,
# production record 0x4B000, history)
PROTECTED_REGIONS = ((0x36000, 0x7FFFF),)


def bank_offsets_error(off1: Optional[int], off2: Optional[int]) -> Optional[str]:
    """Why BOOT_STATUS bank offsets are unusable, or None if the firmware accepts them
    (bg_layout_offsets_ok: no alignment rule; only SUOTA needs an aligned target bank)."""
    for name, off in (("offset1", off1), ("offset2", off2)):
        if not off:
            return f"{name} is 0/missing"
        if off < BANK_MIN:
            return f"{name} 0x{off:x} lies in the bootloader (below 0x{BANK_MIN:x})"
        for lo, hi in PROTECTED_REGIONS:
            if lo <= off + HEADER_SIZE - 1 and off <= hi:
                return f"{name} 0x{off:x} lies inside the protected region 0x{lo:05x}-0x{hi:05x}"
        if off > BOOT_READ_LIMIT - HEADER_SIZE:
            return f"{name} 0x{off:x} is beyond the bootloader's read limit 0x{BOOT_READ_LIMIT:x}"
    if abs(off1 - off2) < HEADER_SIZE:
        return f"bank headers at 0x{off1:x} and 0x{off2:x} overlap"
    return None


def bank_window(target_off: int, other_off: int) -> int:
    """Bytes available for an image (header + code) at ``target_off``, as the firmware computes
    it (ffw_suota_window): 0 for an unaligned bank; else up to the other bank, a protected
    region, the bootloader's read limit or bank + 0x17000 (64 + MAX_CODE_SIZE rounded up to a
    sector), rounded down to a sector."""
    if target_off % FLASH_SECTOR or target_off >= BOOT_READ_LIMIT:
        return 0
    for lo, hi in PROTECTED_REGIONS:
        if lo <= target_off <= hi:
            return 0
    cap = -(-(HEADER_SIZE + MAX_CODE_SIZE) // FLASH_SECTOR) * FLASH_SECTOR   # 0x17000
    limit = min(BOOT_READ_LIMIT, target_off + cap)
    if other_off > target_off:
        limit = min(limit, other_off)
    for lo, _hi in PROTECTED_REGIONS:
        if lo > target_off:
            limit = min(limit, lo)
    return max(0, (limit // FLASH_SECTOR) * FLASH_SECTOR - target_off)


def other_bank_free(status: BootStatus) -> bool:
    """Format 2: the other bank holds nothing bootable (invalid header, or CRC FAILED): the
    firmware then sends SUOTA into it and leaves the running bank alone."""
    return status.fmt >= 2 and (not status.other_valid or bool(status.other_crc_failed))


def is_damaged_copy(image: Image, status: Optional[BootStatus]) -> bool:
    """True if the other bank has a good header with the version of ``image`` but failed its CRC.
    The firmware sends an upload there, but the receiver compares only the headers: it refuses
    the intact copy with SAME_IMG_ERR, as an image that it has."""
    return (status is not None and status.running_bank != 0 and status.other_valid
            and other_bank_free(status) and status.other_version_raw == version_bytes(image.info.version_raw))


def predict_target_banks(bank: int, status: Optional[BootStatus]) -> Tuple[int, ...]:
    """Banks the upload may end up in (empty tuple = unknown, e.g. stock firmware + auto).

    Format-2 firmware forces every SUOTA upload into one bank whatever MEM_DEV asks: its
    running bank while the other bank is a CRC-verified fallback, the other bank when that
    one holds nothing bootable (boot_guard_self_ota_check / bg_suota_target). On format 1
    'auto' follows the receiver's choice.
    """
    if status is None:
        return (bank,) if bank else ()
    rb = status.running_bank
    forced = set()
    if status.fmt >= 2 and rb:
        forced = {status.other_bank if other_bank_free(status) else rb}
    if bank:
        return tuple(sorted({bank} | forced))
    if forced:
        return tuple(forced)
    auto = receiver_auto_bank(status)
    return (auto,) if auto else (1, 2)


SECTOR_SIZE = 0x1000


def image_end_sector_aligned(file_len: int) -> bool:
    """True if the image (header + code) ends on a 4 KB boundary of its bank.

    Bank offsets are 4 KB aligned, so this holds when ``file_len % 4096 == 0``.  Such an
    image is refused: the sector right after it (the next bank's header or a protected
    Xiaomi area) must not depend on how the receiver treats that boundary.
    """
    return file_len % SECTOR_SIZE == 0


def check_upload(image: Image, bank: int, status: Optional[BootStatus]) -> List[str]:
    """Refuse (BankPolicyError) uploads that may not fit or may destroy the only bootable image.

    Returns notes for the plan.
    """
    notes: List[str] = []
    code = image.info.code_size
    need = HEADER_SIZE + code
    if image_end_sector_aligned(need):
        raise BankPolicyError(
            f"image file ({need} B = 64 + {code}) is a multiple of 4096 B, so it would end on a "
            "sector boundary, which is not allowed; rebuild it with a different size and retry")
    if code > MAX_CODE_SIZE:
        raise BankPolicyError(
            f"image code size {code} B exceeds {MAX_CODE_SIZE} B: the secondary bootloader loads the "
            "code to SysRAM 0x07FC0000 and a longer image overwrites the loader itself (no boot)")
    targets = predict_target_banks(bank, status)
    if status is None or status.fmt < 2:
        if code > STOCK_CODE_SIZE:
            raise BankPolicyError(
                f"image code size {code} B exceeds the stock image's {STOCK_CODE_SIZE} B; the bank layout "
                "of this device is unknown (no BOOT_STATUS format 2), and only stock-sized images are "
                "proven to fit a bank")
        notes.append(f"size: code {code} B <= stock {STOCK_CODE_SIZE} B (bank layout unknown, stock limit)")
    else:
        err = bank_offsets_error(status.offset1, status.offset2)
        if err:
            raise BankPolicyError(f"BOOT_STATUS bank offsets are unusable ({err}); cannot check the "
                                  "bank capacity, refusing")
        offs = {1: status.offset1, 2: status.offset2}
        for t in targets or (1, 2):
            win = bank_window(offs[t], offs[3 - t])
            if win == 0 and offs[t] % FLASH_SECTOR:
                raise BankPolicyError(f"bank {t} at 0x{offs[t]:05x} is not 4 KB aligned: the firmware "
                                      "refuses SUOTA into it (rollback still works)")
            if need > win:
                raise BankPolicyError(f"image ({need} B = 64 + {code}) does not fit bank {t} at 0x{offs[t]:05x}: "
                                      f"window is {win} B")
            notes.append(f"size: {need} B fits bank {t} at 0x{offs[t]:05x} (window {win} B, "
                         f"{win - need} B spare)")
    rb = status.running_bank if status is not None else 0
    if status is not None and rb and other_bank_free(status) and status.other_bank in targets:
        notes.append(f"other bank {status.other_bank} holds nothing bootable: the firmware writes it "
                     f"and keeps the running bank {rb} (it refuses if bank {rb} fails its own CRC)")
    if rb and rb in targets:
        ob = status.other_bank
        if not status.other_valid or status.other_crc_failed:
            why = ("FAILED its CRC check in this boot (guard flag bit7)" if status.other_valid
                   else "holds no valid image")
            raise BankPolicyError(
                f"the upload would overwrite the RUNNING bank {rb}, but the other bank {ob} {why}: there is no "
                f"fallback image, refusing. Use --bank {ob} or --bank auto: both write bank {ob} and keep bank {rb}")
        if status.fmt < 2:
            raise BankPolicyError(
                f"the upload would overwrite the RUNNING bank {rb}, but this firmware (BOOT_STATUS format 1) "
                f"cannot report a CRC-verified fallback in bank {ob}; refusing (update via a firmware that "
                "reports BOOT_STATUS format 2)")
        if not status.other_crc_ok:
            raise BankPolicyError(
                f"the upload would overwrite the RUNNING bank {rb}, but the other bank {ob} is not (yet) "
                "reported CRC-verified (guard flag bit6). The firmware verifies it in the background "
                "within a few seconds of boot (older builds: after the survived mark, 15-25 s): "
                "wait and re-run `suota_upload.py status`, then retry")
        notes.append(f"overwriting the running bank {rb}; fallback bank {ob} is CRC-verified in this boot")
    return notes


# --------------------------------------------------------------------------
# DIAG (6e440004, fw/app/app_logic.h app_diag_encode) and the recovery advert

DIAG_UUID = "6e440004-572f-4b2f-aa76-156672495999"
DIAG_LENS = {1: 12, 2: 24, 3: 28, 4: 34}   # each format is a strict prefix of the next
RESET_CAUSES = {0: "unknown", 1: "power-on", 2: "watchdog/fault", 3: "software"}
RECOVERY_MODES = {0: "normal", 1: "window", 2: "held", 3: "debounce", 4: "SAFE"}
RECOVERY_FLAG_NAMES = {
    0x01: "crash record valid at boot",
    0x02: "safe mode at boot",
    0x04: "HOLD accepted",
    0x08: "RESUME received",
    0x10: "counter cleared after a clean run",
    0x20: "peripherals ran the survive time",
}
FFW_OPS = {0: "none", 1: "erase", 2: "program", 3: "chip erase", 4: "register write",
           5: "write enable", 6: "read beyond 0x80000"}
DISPLAY_STATES = {0: "pending", 1: "driven", 2: "skipped: panel type",   # 1, 2, 4: + (type)
                  3: "skipped: no hw record", 4: "none (MINIMAL), panel type"}


class DiagError(ValueError):
    pass


@dataclass(frozen=True)
class Diag:
    fmt: int
    jedec: int
    flash_size: int
    rtc_vl: int
    reset_cause: int
    batt_mv: int
    # format 2
    ffw_refused: Optional[int] = None
    ffw_last_addr: Optional[int] = None    # None: no refusal recorded
    ffw_last_op: Optional[int] = None
    hw0: Optional[int] = None
    hw1: Optional[int] = None
    display: Optional[int] = None
    build: Optional[int] = None
    progress: Optional[int] = None
    # format 3
    mode: Optional[int] = None             # RECOVERY_MODES
    crash_count: Optional[int] = None
    rc_flags: Optional[int] = None         # RECOVERY_FLAG_NAMES
    crash_at_boot: Optional[int] = None
    # format 4: e-ink refresh waits that could use BUSY, by how they ended
    eink_busy_end: Optional[int] = None    # the BUSY wake
    eink_cap_end: Optional[int] = None     # armed, but the ceiling timer came first; A1: given up
    eink_not_armed: Optional[int] = None   # BUSY already high at DRF: fixed wait

    @property
    def mode_name(self) -> str:
        return "?" if self.mode is None else RECOVERY_MODES.get(self.mode, f"code {self.mode}")

    @property
    def safe(self) -> bool:
        return self.mode == 4

    def describe(self) -> str:
        text = (f"DIAG format {self.fmt}: flash JEDEC {self.jedec:06x} size 0x{self.flash_size:x}, "
                f"reset cause: {RESET_CAUSES.get(self.reset_cause, self.reset_cause)}, "
                f"battery {self.batt_mv} mV, RTC VL {self.rtc_vl}")
        if self.fmt >= 2:
            last = "none" if self.ffw_last_addr is None else f"0x{self.ffw_last_addr:05x}"
            panel = f" ({self.hw1 >> 4})" if self.display in (1, 2, 4) else ""
            text += (f"\nflash firewall: {self.ffw_refused} refused, last {last} "
                     f"({FFW_OPS.get(self.ffw_last_op, self.ffw_last_op)}); display: "
                     f"{DISPLAY_STATES.get(self.display, self.display)}{panel}; build 0x{self.build:02x}, "
                     f"progress 0x{self.progress:02x}")
        if self.fmt >= 3:
            names = [n for b, n in RECOVERY_FLAG_NAMES.items() if self.rc_flags & b]
            text += (f"\nrecovery mode: {self.mode_name}; crash counter {self.crash_count} "
                     f"(at boot {self.crash_at_boot}); flags: {', '.join(names) or 'none'}")
        if self.fmt >= 4 and self.hw1 >> 4 == 6:       # A1 uses only this counter
            text += f"\ne-ink updates given up because BUSY stayed low: {self.eink_cap_end}"
        elif self.fmt >= 4:
            text += (f"\ne-ink refresh waits: {self.eink_busy_end} ended by BUSY, "
                     f"{self.eink_cap_end} by the timer (BUSY late or stuck low), "
                     f"{self.eink_not_armed} not armed (BUSY high at DRF)")
        return text


def parse_diag(data: bytes) -> Diag:
    """Format 1 (12 B), 2 (24 B), 3 (28 B) or 4 (34 B)."""
    data = bytes(data)
    if len(data) < 1 or data[0] not in DIAG_LENS:
        raise DiagError(f"unsupported DIAG format {data[:1].hex() or 'empty'} (this tool knows 1..4)")
    fmt = data[0]
    if len(data) < DIAG_LENS[fmt]:
        raise DiagError(f"DIAG format {fmt} too short: {len(data)} bytes, expected {DIAG_LENS[fmt]}")
    kw = dict(fmt=fmt, jedec=int.from_bytes(data[1:4], "big"),
              flash_size=struct.unpack_from("<I", data, 4)[0], rtc_vl=data[8],
              reset_cause=data[9], batt_mv=struct.unpack_from("<H", data, 10)[0])
    if fmt >= 2:
        last = struct.unpack_from("<I", data, 14)[0]
        kw.update(ffw_refused=struct.unpack_from("<H", data, 12)[0],
                  ffw_last_addr=None if last == 0xFFFFFFFF else last, ffw_last_op=data[18],
                  hw0=data[19], hw1=data[20], display=data[21], build=data[22], progress=data[23])
    if fmt >= 3:
        kw.update(mode=data[24], crash_count=data[25], rc_flags=data[26], crash_at_boot=data[27])
    if fmt >= 4:
        b, c, n = struct.unpack_from("<3H", data, 28)
        kw.update(eink_busy_end=b, eink_cap_end=c, eink_not_armed=n)
    return Diag(**kw)


@dataclass(frozen=True)
class RecoveryAdv:
    """Recovery Service Data in the advert (AD type 0x21, our vendor service UUID):
    [mode, crash counter]. Present only in window / held / debounce / safe mode."""
    mode: int
    crash_count: int

    @property
    def mode_name(self) -> str:
        return RECOVERY_MODES.get(self.mode, f"code {self.mode}")

    @property
    def safe(self) -> bool:
        return self.mode == 4


def parse_recovery_adv(service_data) -> Optional[RecoveryAdv]:
    """From a {uuid: bytes} service-data map (bleak AdvertisementData.service_data)."""
    for uuid, val in (service_data or {}).items():
        if str(uuid).lower() == VENDOR_SERVICE_UUID and len(val) >= 2 and 1 <= val[0] <= 4:
            return RecoveryAdv(val[0], val[1])
    return None


def parse_recovery_ad_bytes(adv: bytes) -> Optional[RecoveryAdv]:
    """The same from raw advertising data (a list of AD structures)."""
    uuid_le = bytes.fromhex(VENDOR_SERVICE_UUID.replace("-", ""))[::-1]
    i = 0
    while i + 1 < len(adv):
        n = adv[i]
        if n == 0:
            break
        if adv[i + 1] == 0x21 and n >= 19 and adv[i + 2:i + 18] == uuid_le:
            return parse_recovery_adv({VENDOR_SERVICE_UUID: adv[i + 18:i + 1 + n]})
        i += n + 1
    return None
