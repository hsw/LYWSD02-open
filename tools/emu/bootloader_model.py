# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""Python model of the Xiaomi secondary bootloader's bank selection (flash 0x0000).

It follows the behaviour described in docs/behaviour.md, "Secondary bootloader", and
test_bootloader.py compares it with the real bootloader. All flash reads go through the flash
model's SPI command interface, so a part left in deep power-down reads as 0xFF.

  0. 0xAB (release from deep power-down) before anything else, then REMS
     (0x90) to size the part: ID 0xEF10 -> 0x20000, anything else -> 0x40000.
     FlashRead() clamps every read to that size: len = size - addr when
     addr + len > size (an address above it underflows: modelled as a loader crash; at
     exactly `size` it reads nothing, and that bank does not count as valid);
  1. product header at 0x38000: 'p' 'R' (bytes 2..3 not checked), offset1, offset2
     (u32 LE, not checked at all); a bad signature -> loadActiveImage() returns -1 and
     main() retries forever with the watchdog frozen (a hang, no boot);
  2. image header of each bank: 'p' 'Q' + validflag 0xAA -> imageid, code_size, CRC,
     encryption;
  3. both valid -> findlatest(id1, id2): (0xFF, 0) -> bank 2, (0, 0xFF) -> bank 1,
     else id1 >= id2 -> bank 1, else bank 2; one valid -> that one; none -> returns 0
     with nothing loaded: Start_run_user_application() remaps SysRAM, which still holds
     the bootloader itself -> it runs again (a reboot loop, no boot);
  4. load code_size bytes from offset + 64 to SysRAM 0x07FC0000 (code_size > 0x16000
     overwrites the loader at 0x07FD6000: a crash, no boot; the real one survives the
     first few overwritten bytes, the model does not try to say how many), AES-decrypt if
     encryption != 0 (key in the bootloader; not modelled: counted as a failure), CRC32
     (zlib); on a CRC failure, if BOTH headers were valid, try the other bank once; if that
     fails too -> -1 -> retry forever (hang). If only ONE header was valid, a CRC failure is
     ignored and the corrupt image is started anyway (`crc_ok` False);
  5. start: a reset into SysRAM. A bank with code_size 0 loaded nothing: the bootloader
     restarts itself, as in 3. If the first word of SysRAM (the stack pointer) has no bit of
     0x07FC0000 set, the reset goes to the boot ROM instead (a reboot loop). Code shorter
     than that word leaves its other bytes as they were: from the bank loaded before, or
     from the bootloader itself. In the same way the CRC of a code that is cut off at the
     read limit counts what SysRAM held after its last byte: the bank loaded before, else
     unknown RAM, which counts as a failed CRC.

`rom_releases_dpd` (default True, as the bootloader does): False models a loader that
does not send 0xAB, to show what a flash left in deep power-down would do.
`sdk_u16_read_len`: the SDK 6.0.12 FlashRead() truncates the length to 16 bits; the
Xiaomi one does not (32-bit loop counter): off by default.

CLI: `uv run --script tools/emu/bootloader_model.py <flash dump>` prints the decision.
"""
from __future__ import annotations

import struct
import sys
import zlib
from dataclasses import dataclass, field

from flashmodel import SpiNorFlash

PRODUCT_HEADER_POSITION = 0x38000
CODE_OFFSET = 64


@dataclass
class ImageHeader:
    raw: bytes

    @property
    def signature_ok(self): return self.raw[0] == 0x70 and self.raw[1] == 0x51
    @property
    def validflag(self): return self.raw[2]
    @property
    def imageid(self): return self.raw[3]
    @property
    def code_size(self): return struct.unpack_from("<I", self.raw, 4)[0]
    @property
    def crc(self): return struct.unpack_from("<I", self.raw, 8)[0]
    @property
    def version(self): return self.raw[12:28].split(b"\0")[0].decode("latin-1")
    @property
    def encryption(self): return self.raw[32]
    @property
    def valid(self): return self.signature_ok and self.validflag == 0xAA


SP_MASK = 0x07FC0000             # a stack pointer in SysRAM has at least one of these bits
MAX_CODE_SIZE = 0x16000          # loader runs at 0x07FD6000, image goes to 0x07FC0000
REMS_SMALL = 0xEF10              # the only ID the loader sizes as 0x20000


@dataclass
class BootDecision:
    bank: int | None                 # 1 / 2, None = nothing boots (hang / reboot loop)
    offset: int | None = None
    payload: bytes = b""             # code_size bytes of SysRAM: after a read that was cut off,
                                     # the end is from the bank loaded before (none: zero)
    reason: str = ""
    headers: dict = field(default_factory=dict)
    offsets: tuple = ()
    steps: list[str] = field(default_factory=list)
    crc_ok: bool = True              # False: started although its CRC failed
    dev_size: int = 0x40000
    failure: str = ""                # bank None: "restart" (the loader runs again), "retry"
                                     # (product header), "retry-crc" (both banks), "crash",
                                     # "reset" (back to the boot ROM)

    def fail(self, failure: str, reason: str) -> "BootDecision":
        self.bank, self.failure, self.reason = None, failure, reason
        return self

    def __str__(self):
        if self.bank is None:
            return f"NO BOOT: {self.reason}"
        h = self.headers[self.bank]
        return (f"bank {self.bank} @ {self.offset:#x} (imageid {h.imageid:#04x}, "
                f"version '{h.version}', {h.code_size} B): {self.reason}")


def findlatest(id1: int, id2: int) -> int:
    if id1 == 0xFF and id2 == 0:
        return 2
    if id2 == 0xFF and id1 == 0:
        return 1
    return 1 if id1 >= id2 else 2


class _LoaderCrash(Exception):
    pass


def select_boot_bank(flash: SpiNorFlash, rom_releases_dpd: bool = True,
                     sdk_u16_read_len: bool = False) -> BootDecision:
    d = BootDecision(bank=None)
    if rom_releases_dpd:
        flash.release_dpd()
        d.steps.append("0xAB release from deep power-down")
    elif flash.dpd:
        d.steps.append("flash is in deep power-down and nobody releases it")
    r = flash.transaction(b"\x90\x00\x00\x00", 2)
    rems = r[0] << 8 | r[1]
    d.dev_size = 0x20000 if rems == REMS_SMALL else 0x40000
    d.steps.append(f"REMS {rems:04x} -> read limit {d.dev_size:#x}")

    def read(addr, n):
        if sdk_u16_read_len:
            n &= 0xFFFF
        if addr + n > d.dev_size:
            if addr > d.dev_size:
                raise _LoaderCrash(f"read at {addr:#x} past {d.dev_size:#x}: length underflow")
            n = d.dev_size - addr
        return flash.spi_read(addr, n)

    try:
        return _select(d, read)
    except _LoaderCrash as ex:
        return d.fail("crash", f"loader crash: {ex}")


def _select(d: BootDecision, read) -> BootDecision:
    ph = read(PRODUCT_HEADER_POSITION, 12)
    if ph[0] != 0x70 or ph[1] != 0x52:
        return d.fail("retry", f"product header signature {ph[:2].hex()} != 7052 (retries forever)")
    off1, off2 = struct.unpack_from("<II", ph, 4)
    d.offsets = (off1, off2)
    h1, h2 = (ImageHeader(read(off, 64).ljust(64, b"\0")) for off in (off1, off2))
    d.headers = {1: h1, 2: h2}
    status = (1 if h1.valid else 0) + (2 if h2.valid else 0)
    d.steps.append(f"bank1 @ {off1:#x}: valid={h1.valid} id={h1.imageid:#04x}; "
                   f"bank2 @ {off2:#x}: valid={h2.valid} id={h2.imageid:#04x}")
    if status == 0:
        return d.fail("restart", "no valid image header (restarts itself from SysRAM)")
    active = findlatest(h1.imageid, h2.imageid) if status == 3 else status
    d.steps.append(f"findlatest -> bank {active}")
    # SysRAM as the loads leave it; before any load only the first word matters, the
    # bootloader's own stack pointer (the rest is not modelled: zero)
    ram = bytearray(struct.pack("<I", SP_MASK).ljust(MAX_CODE_SIZE, b"\0"))
    known = 0                                        # how much of it the loads have written

    def try_bank(b):
        nonlocal known
        h, off = (h1, off1) if b == 1 else (h2, off2)
        if h.code_size > MAX_CODE_SIZE:
            raise _LoaderCrash(f"bank {b}: code_size {h.code_size} > {MAX_CODE_SIZE:#x} "
                               "overwrites the loader")
        code = read(off + CODE_OFFSET, h.code_size)
        ram[:len(code)] = code
        known = max(known, len(code))
        crc = zlib.crc32(ram[:h.code_size]) & 0xFFFFFFFF      # truncated read: stale RAM
        ok = crc == h.crc and h.code_size <= known and not h.encryption
        d.steps.append(f"bank {b}: CRC {crc:#010x} vs header {h.crc:#010x}"
                       f"{', encrypted (AES not modelled)' if h.encryption else ''}"
                       f"{', over unknown RAM' if h.code_size > known else ''}"
                       f" -> {'OK' if ok else 'FAIL'}")
        return ok, code

    def start(b, code, reason, crc_ok=True):
        """Bank b's code is in SysRAM: the bootloader resets the core into it."""
        if not code:
            return d.fail("restart", f"bank {b}: no code to load (restarts itself from SysRAM)")
        if not int.from_bytes(ram[:4], "little") & SP_MASK:
            return d.fail("reset", f"bank {b}: no stack pointer at the start of the code "
                                   "(resets for ever)")
        d.bank, d.offset = b, (off1, off2)[b - 1]
        d.payload = bytes(ram[:d.headers[b].code_size])
        d.reason, d.crc_ok = reason, crc_ok
        return d

    ok, code = try_bank(active)
    if ok:
        return start(active, code, "selected bank, CRC ok")
    if status != 3:
        return start(active, code, "CRC FAILED, started anyway (the only valid header)", False)
    other = 3 - active
    ok, other_code = try_bank(other)
    if ok and not other_code:          # nothing loaded over it: the first code is still there
        return start(active, code, f"CRC FAILED, started anyway (bank {other} has no code)", False)
    if ok:
        return start(other, other_code, f"fallback: bank {active} failed CRC")
    return d.fail("retry-crc", "both banks failed CRC (retries forever)")


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    data = bytearray(open(argv[1], "rb").read())
    if len(data) < 0x80000:
        data += b"\xff" * (0x80000 - len(data))
    f = SpiNorFlash(size=len(data), data=data)
    d = select_boot_bank(f)
    for s in d.steps:
        print(" ", s)
    print(d)
    return 0 if d.bank else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
