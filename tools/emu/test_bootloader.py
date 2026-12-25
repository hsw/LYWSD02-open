# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The clock's own secondary bootloader starts our image, from the reset vector on.

The other suites pick the bank with a Python model (bootloader_model.py) and enter the
firmware at periph_init(). This one closes both gaps:

1. Bootloader: the real code runs from its reset vector, reads the flash through the SPI
   controller, checks the headers and the CRC, copies an image to SysRAM and resets the
   core. For every flash state below, the outcome (the bank it starts, or the way it fails)
   must be the expected one and the one the model names.
2. Start-up: the core then resets with the RAM the bootloader left behind (its own code and
   stack included), and our image runs from its own vector table: Reset_Handler, main,
   system_init, periph_init, the boot guard. In ROM mode it goes on through the BLE
   start-up and user_app_init to the first round of the main loop.
3. Reset loop: a power-on, then watchdog resets, on one flash and one SysRAM, until the
   boot guard rolls back and the real bootloader starts the other bank. SysRAM and
   POR_TIMER_REG go from one boot to the next, as each run leaves them.

The bootloader is not in this repository. It comes from your own clock: the file
LYWSD02_BOOTLOADER, or else the start of the flash dump (LYWSD02_DUMP). With neither, the
test prints SKIP and passes 0/0; if LYWSD02_BOOTLOADER is set, the file must exist.

Run: uv run --script tools/emu/test_bootloader.py [-v]
"""
from __future__ import annotations

import copy
import os
import random
import struct
import sys
import zlib
from dataclasses import dataclass, field
from typing import NamedTuple

from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I
from bootloader_model import CODE_OFFSET, MAX_CODE_SIZE, PRODUCT_HEADER_POSITION, select_boot_bank
from emu_core import (POR_TIMER_REG, RET_MAGIC, SYS_CTRL_REG, SYSRAM_BASE, SYSRAM_SIZE, Emu,
                      EmuError, PollingLoop)
from flashmodel import Da14585Spi, SpiNorFlash, wire_cs
from fwboard import (BOOTLOADER_PATH, CRC_BREAK_OFF, ELF_PATH, IMG_PATH, OUR_OFF,
                     POR_RESET_VALUE, REAL_DUMP_PATH, STOCK_OFF, build_id, elf_payload,
                     make_image, new_emu, our_elf, stock_image, stub_sysinit, with_header)
from fwstatus import BG_REASON, RESET

VERBOSE = "-v" in sys.argv
CLK_CTRL_REG = 0x5000000A
RUNNING_AT_XTAL16M = 0x80
REMAP_ADR0 = 3                   # field of SYS_CTRL_REG, a reset keeps it: what is at address 0
REMAP_ROM, REMAP_SYSRAM = 0, 2
READ_LIMIT = 0x40000             # the bootloader reads nothing at or above it
READ_COMMANDS = {0x03, 0x05, 0x90, 0xAB}   # read, status, flash id, wake-up
POR_MARK = 0x2A                  # neither the reset value of POR_TIMER_REG nor the firmware's
LOADER_INSNS = 30_000_000        # a full load with its CRC takes a small part of this
START_INSNS = 60_000_000         # our start-up, in ROM mode with the BLE start-up
TIMEOUT_S = 100                  # wall clock, for a CPU that waits without executing (WFI)
RAM_NOISE = random.Random(585).randbytes(SYSRAM_SIZE)
BANKS = sorted((STOCK_OFF, OUR_OFF))
OUR_BANK = BANKS.index(OUR_OFF) + 1
STOCK_BANK = 3 - OUR_BANK
OURS, STOCK = f"bank {OUR_BANK}", f"bank {STOCK_BANK}"
LOADER_HEADER = 8                # 'pP', 4 bytes, code size (u16 BE); the code follows
LOADER_MAX = 0x4000              # the lowest bank offset in use
# boot_guard_logic.h: BG_FAILED_BOOTS, BG_HDR_VALIDFLAG, BG_ATTEMPTS_OFF, BG_ARRAY_BYTES
FAILED_BOOTS = 3
VALID_FLAG_OFF = 2
ATTEMPTS_OFF, ATTEMPTS_BYTES = 33, 15

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' -- ' + detail if detail else ''}")
    return bool(ok)


def load_bootloader() -> bytes | None:
    """Header and code of the clock's bootloader; None if there is no private input. Stops the
    test if an input is not what it should be."""
    if os.environ.get("LYWSD02_BOOTLOADER") and not BOOTLOADER_PATH.is_file():
        raise SystemExit("FAILED: LYWSD02_BOOTLOADER is set, but there is no such file")
    for path in (BOOTLOADER_PATH, REAL_DUMP_PATH):
        if path.is_file():
            data = path.read_bytes()
            size = LOADER_HEADER + int.from_bytes(data[6:8], "big")
            if data[:2] != b"pP" or not 0x100 < size <= min(len(data), LOADER_MAX):
                raise SystemExit(f"FAILED: {path.name}: no bootloader at its start")
            print(f"bootloader: {size} bytes from {path.name}")
            return data[:size]
    return None


# ------------------------------------------------------------------------------------
# flash states
# ------------------------------------------------------------------------------------

class BootFlash(SpiNorFlash):
    """Records the array reads, and calls on_retry at the third read of the product header:
    the bootloader has then made two full rounds without starting anything."""

    def __post_init__(self):
        super().__post_init__()
        self.reads: list[tuple[int, int]] = []        # (address, length)
        self.on_retry = None

    def _finish(self):
        if len(self._cmd) > 4 and self._cmd[0] == 0x03 and not self.dpd:
            self.reads.append((self._addr(), len(self._cmd) - 4))
            if self.on_retry and self.header_reads() == 3:
                self.on_retry()
        super()._finish()

    def header_reads(self) -> int:
        return sum(a == PRODUCT_HEADER_POSITION for a, _ in self.reads)

    def banks(self) -> list[int]:
        return list(struct.unpack_from("<II", self.data, PRODUCT_HEADER_POSITION + 4))

    def code(self, off: int) -> bytes:
        """The code of the bank at `off`, as far as the bootloader can read it."""
        if off >= READ_LIMIT:
            return b""
        size = struct.unpack_from("<I", self.data, off + 4)[0]
        return bytes(self.data[off + CODE_OFFSET:min(off + CODE_OFFSET + size, READ_LIMIT)])

    def retry_kind(self) -> str:
        """What the bootloader loaded in the two rounds before on_retry."""
        starts = [i for i, (a, _) in enumerate(self.reads) if a == PRODUCT_HEADER_POSITION]
        loaded = []                                   # per round and bank: all, part, none
        for first, end in zip(starts, starts[1:]):
            got = {x for a, n in self.reads[first:end] for x in range(a, a + n)}
            for off in self.banks():
                code = range(off + CODE_OFFSET, off + CODE_OFFSET + len(self.code(off)))
                n = len(got.intersection(code))
                loaded.append("none" if n == 0 else "all" if n == len(code) else "part")
        return {("none",): "retry", ("all",): "retry-crc"}.get(tuple(set(loaded)), "retry-part")


def make_flash(loader: bytes, ours: bytes, stock: bytes, our_off: int = OUR_OFF,
               product_header: bool = True, dpd: bool = False,
               rems: int | None = None) -> BootFlash:
    """Both images in the bank order of the layout; our_off moves our bank."""
    f = bytearray(b"\xff" * 0x80000)
    f[:len(loader)] = loader
    f[our_off:our_off + len(ours)] = ours
    f[STOCK_OFF:STOCK_OFF + len(stock)] = stock
    if product_header:
        offs = (our_off, STOCK_OFF) if OUR_BANK == 1 else (STOCK_OFF, our_off)
        struct.pack_into("<2sHII", f, PRODUCT_HEADER_POSITION, b"pR", 0, *offs)
    flash = BootFlash(size=len(f), data=f, rems=rems)
    flash.dpd = dpd
    return flash


def made_up(size: int, imageid: int = 0, crc: int | None = None, encryption: int = 0,
            sp: int = SYSRAM_BASE) -> bytes:
    """A valid image of `size` code bytes: a stack pointer (another one for every size), then
    only undefined instructions, so that a bootloader overwritten by them stops at once."""
    code = (struct.pack("<I", sp + size) + b"\xde" * size)[:size]
    return make_image(code, imageid, b"made up", crc, encryption)


# ------------------------------------------------------------------------------------
# the bootloader
# ------------------------------------------------------------------------------------

def where(e: Emu) -> str:
    """Where the CPU stopped. Messages name addresses only: the text of an EmuError can hold
    a word of the RAM or of a register, and the log of the public CI is public."""
    at = e.reg(UC_ARM_REG_PC)
    return f"{at:#x} ({e.symbolize(at)})"


def core_reset(e: Emu, code: bytes) -> int:
    """Reset the core into `code`: the registers as its vector table sets them. Returns the
    address to run from."""
    sp, pc = struct.unpack_from("<II", code)
    e.uc.reg_write(UC_ARM_REG_SP, sp)
    e.uc.reg_write(UC_ARM_REG_LR, 0xFFFFFFFF)
    if not pc & 1:                                 # a fault on the chip; Emu.run() would hide it
        raise EmuError("reset vector without the Thumb bit")
    return pc


def started(loader: bytes, flash: BootFlash, ram: bytes) -> str:
    """What a core reset into SysRAM starts, by the code that lies there."""
    codes = {f"bank {bank}": flash.code(off) for bank, off in enumerate(flash.banks(), 1)}
    codes["restart"] = loader[LOADER_HEADER:]
    match = [name for name, code in codes.items() if code and ram.startswith(code)]
    return match[0] if len(match) == 1 else "unknown"


def run_bootloader(loader: bytes, flash: BootFlash, ram: bytes = RAM_NOISE,
                   por: int = POR_RESET_VALUE) -> tuple[str, bytes, Emu]:
    """Run it from its reset vector, with `ram` as the SysRAM before the reset (noise: SysRAM
    is not zero after a power-on) and `por` in POR_TIMER_REG. The mask ROM is always trapped
    here, so rom_calls holds every ROM function it calls. Returns the outcome, the SysRAM it
    leaves and its Emu:
      "bank N"     it reset the core into the code of bank N
      "restart"    ... into itself: nothing was loaded
      "unknown"    ... into something else
      "reset"      it reset the chip with the ROM at address 0: the boot ROM starts over
      "retry"      it reads the product header again and again
      "retry-crc"  the same, after loading all the code of both banks each time
      "retry-part" ... or only some of it
      "crash"      CPU fault in the middle of a flash read, which overwrites the bootloader
      "fault"      any other CPU fault
      "hang"       anything else that does not end"""
    e = Emu(rom=None)
    e.regs[POR_TIMER_REG] = por
    e.status_bits[CLK_CTRL_REG] = RUNNING_AT_XTAL16M
    e.map_remap0()
    e.load_raw(SYSRAM_BASE, ram)
    e.load_raw(SYSRAM_BASE, loader[LOADER_HEADER:])   # as the boot ROM does
    e.attach_spi(Da14585Spi(flash))
    wire_cs(e, flash)
    flash.reads.clear()
    retry = []

    def on_retry():
        retry.append(True)
        e.uc.emu_stop()
    flash.on_retry = on_retry
    try:
        with e.reset_expected():
            how = e.run(core_reset(e, loader[LOADER_HEADER:]), RET_MAGIC, LOADER_INSNS, TIMEOUT_S)
    except PollingLoop:
        how = "hang"
    except EmuError:
        reading = flash.selected and flash._cmd[:1] == b"\x03" and len(flash._cmd) > 4
        how = "crash" if reading else "fault"
        if VERBOSE:
            print(f"    {how} at {where(e)}")
    flash.on_retry = None
    flash.set_cs(1)          # a reset lets go of the pin: a command under way ends, and counts
    left = e.read(SYSRAM_BASE, SYSRAM_SIZE)
    if retry:
        how = flash.retry_kind()
    elif how == "reset":
        remap = e.regs.get(SYS_CTRL_REG, REMAP_ROM) & REMAP_ADR0
        if remap == REMAP_SYSRAM:
            how = started(loader, flash, left)
        elif remap != REMAP_ROM:
            how = "unknown"
    return how, left, e


class Case(NamedTuple):
    name: str
    flash: BootFlash
    want: str
    model: str | None = None      # what the model says where it knowingly differs


def flash_states(loader: bytes, ours: bytes, stock: bytes) -> list[Case]:
    def flash(a, b, **kw):
        return make_flash(loader, a, b, **kw)
    new = with_header(ours, imageid=0)             # as an upload over stock (0xFF) leaves it
    bad = with_header(new, break_crc=True)
    stock = with_header(stock, imageid=0xFF)
    off = 0x39000                                  # a bank that can reach the read limit
    room = READ_LIMIT - off - CODE_OFFSET
    # cut off at the read limit: the rest of what its CRC counts is the code loaded before it
    cut = room + 0x100
    head = made_up(cut)[CODE_OFFSET:][:room]
    crc = zlib.crc32(head + stock[CODE_OFFSET:][room:cut])
    return [
        Case("ours newer than stock", flash(new, stock), OURS),
        Case("flash left in deep power-down", flash(new, stock, dpd=True), OURS),
        Case("no product header", flash(new, stock, product_header=False), "retry"),
        # valid flag, signature
        Case("ours invalidated (rollback)", flash(with_header(new, valid=0), stock), STOCK),
        Case("ours with a half-cleared valid flag",
             flash(with_header(new, valid=0xA8), stock), STOCK),
        Case("ours with a damaged signature", flash(b"p\0" + new[2:], stock), STOCK),
        Case("our bank erased", flash(b"", stock), STOCK),
        Case("upload cut off: half the code, no header yet",
             flash(b"\xff" * CODE_OFFSET + ours[CODE_OFFSET:len(ours) // 2], stock), STOCK),
        Case("only ours valid", flash(new, with_header(stock, valid=0)), OURS),
        Case("no valid image",
             flash(with_header(new, valid=0), with_header(stock, valid=0)), "restart"),
        # CRC
        Case("ours with a bad CRC, stock good", flash(bad, stock), STOCK),
        Case("stock newer with a bad CRC, ours good",
             flash(with_header(ours, imageid=4), with_header(stock, imageid=5, break_crc=True)), OURS),
        Case("only ours valid, bad CRC", flash(bad, with_header(stock, valid=0)), OURS),
        Case("both valid, both with a bad CRC",
             flash(bad, with_header(stock, break_crc=True)), "retry-crc"),
        Case("plain code marked as encrypted", flash(made_up(0x400, encryption=1), stock), STOCK),
        # image ids
        Case("stock newer",
             flash(with_header(ours, imageid=4), with_header(stock, imageid=5)), STOCK),
        Case("ours newer by one",
             flash(with_header(ours, imageid=5), with_header(stock, imageid=4)), OURS),
        Case("same image id",
             flash(with_header(ours, imageid=7), with_header(stock, imageid=7)), "bank 1"),
        Case("image id 0 follows 255",
             flash(with_header(ours, imageid=0xFF), with_header(stock, imageid=0)), STOCK),
        Case("image id 1 does not follow 255", flash(with_header(ours, imageid=1), stock), STOCK),
        Case("image ids are unsigned",
             flash(with_header(ours, imageid=0x80), with_header(stock, imageid=0x7F)), OURS),
        # code size
        Case("no code", flash(made_up(0), stock), "restart"),
        Case("no code, wrong CRC", flash(made_up(0, crc=1), stock), STOCK),
        Case("ours with a bad CRC, no code in the other bank",
             flash(with_header(bad, imageid=1), made_up(0)), OURS),
        Case("code without a stack pointer in SysRAM", flash(made_up(0x400, sp=0), stock), "reset"),
        # one byte does not replace the whole stack pointer that was there
        Case("one byte of code", flash(made_up(1), stock), OURS),
        Case("one byte of code, loaded after a bad bank without a stack pointer",
             flash(made_up(0x400, imageid=1, crc=1, sp=0), made_up(1)), "reset"),
        Case("largest code", flash(made_up(MAX_CODE_SIZE), stock), OURS),
        Case("code 4 KB too large", flash(made_up(MAX_CODE_SIZE + 0x1000), stock), "crash"),
        # the first bytes it overwrites are not needed any more; the model draws the line at
        # MAX_CODE_SIZE, the limit the firmware and the build use
        Case("code 16 bytes too large (the model is stricter)",
             flash(made_up(MAX_CODE_SIZE + 16), stock), OURS, model="crash"),
        # read limit
        Case("code up to the read limit", flash(made_up(room), stock, our_off=off), OURS),
        Case("code one byte over the read limit", flash(made_up(room + 1), stock, our_off=off), STOCK),
        Case("code over the read limit after a bad bank, CRC right with the rest of that bank",
             flash(made_up(cut, imageid=4, crc=crc),
                   with_header(stock, imageid=5, break_crc=True), our_off=off), OURS),
        Case("code over the read limit, CRC right if the RAM behind it were zero",
             flash(made_up(cut, crc=zlib.crc32(head.ljust(cut, b"\0"))), stock, our_off=off), STOCK),
        Case("header at the read limit", flash(made_up(0x400), stock, our_off=READ_LIMIT), STOCK),
        Case("header above the read limit",
             flash(made_up(0x400), stock, our_off=READ_LIMIT + 0x1000), "crash"),
        Case("flash id of a 1-Mbit part (read limit below the product header)",
             flash(new, stock, rems=0xEF10), "crash"),
        Case("flash id of a 2-Mbit part", flash(new, stock, rems=0xEF11), OURS),
    ]


def bank_selection(loader: bytes, ours: bytes, stock: bytes):
    """Every flash state on the real bootloader and on the model."""
    print("== bootloader: real code against the model ==")
    elf = our_elf()
    kept = slice(*(elf.addr(f"__retention_mem_area_uninit_{x}__") - SYSRAM_BASE
                   for x in ("start", "end")))
    wrote, rom, por, loaded, touched, starts = [], [], [], [], [], 0

    def both(name: str, flash: BootFlash) -> tuple[str, str, bytes, Emu]:
        """The real bootloader, and the model on a copy of the flash as it was before."""
        before = copy.deepcopy(flash)
        got, ram, e = run_bootloader(loader, flash, por=POR_MARK)
        # any other command counts as a write, also one that the flash refused or slept through
        others = sum(op not in READ_COMMANDS for op in flash.opcodes)
        if others or flash.data != before.data:
            wrote.append(f"{name}: {others} other commands"
                         + (", data changed" if flash.data != before.data else ""))
        if e.regs[POR_TIMER_REG] != POR_MARK:
            por.append(name)
        rom.extend(f"{name}: {r.names[0]}" for r in e.rom_calls)
        d = select_boot_bank(before)
        model = f"bank {d.bank}" if d.bank else d.failure
        if d.bank and got == model and ram[:d.headers[d.bank].code_size] != d.payload:
            loaded.append(name)
        return got, model, ram, e

    for c in flash_states(loader, ours, stock):
        got, model, ram, e = both(c.name, c.flash)
        if got == OURS and ram.startswith(ours[CODE_OFFSET:CODE_OFFSET + CRC_BREAK_OFF]):
            starts += 1
            if ram[kept] != RAM_NOISE[kept]:
                touched.append(c.name)
        check(f"{c.name}: {c.want}", got == c.want and model == (c.model or c.want),
              f"bootloader {got}, model {model}")

    ids = (0, 1, 2, 0x7F, 0x80, 0xFE, 0xFF)
    differ = []
    for a in ids:
        for b in ids:
            flash = make_flash(loader, made_up(0x40, imageid=a), made_up(0x44, imageid=b))
            got, model, _, _ = both(f"image ids {a}/{b}", flash)
            if got != model or not got.startswith("bank"):
                differ.append(f"{a}/{b}: bootloader {got}, model {model}")
    check(f"{len(ids) ** 2} pairs of image ids: same bank as the model", not differ,
          "; ".join(differ[:4]))
    check("it leaves the code in SysRAM that the model names, to the last byte", not loaded,
          "; ".join(loaded[:4]))
    check("the bootloader sends only read commands to the flash", not wrote, "; ".join(wrote[:4]))
    check("the bootloader calls no ROM function", not rom, "; ".join(rom[:4]))
    check("it keeps the value of POR_TIMER_REG", not por, "; ".join(por[:4]))
    check(f"it leaves the reset mark and the crash record alone ({starts} starts of ours)",
          starts > 0 and not touched, "; ".join(touched[:4]))


# ------------------------------------------------------------------------------------
# our image
# ------------------------------------------------------------------------------------

# _mainCRTStartup: the C library takes over, right after the copy and zero tables
MARKS = ["SystemInit", "_mainCRTStartup", "main", "system_init", "periph_init", "boot_guard_boot"]


def null_writes(e: Emu) -> list[str]:
    """Writes through a NULL pointer: by the code, and by the Python stand-ins of off mode."""
    dest = {"__aeabi_memcpy": 0, "__aeabi_memset": 0, "__aeabi_memclr": 0, "_memset": 0,
            "__aeabi_uwrite4": 1}                  # which argument is the destination
    helpers = [(c, c.args[i]) for c in e.rom_calls for name, i in dest.items()
               if any(n.startswith(name) for n in c.names)]
    return ([f"{a:#x} from {e.symbolize(pc)}" for a, _, _, pc in e.remap0_writes]
            + [f"{a:#x} by {c.names[0]} from {e.symbolize(c.lr)}" for c, a in helpers
               if a < SYSRAM_SIZE])


@dataclass
class Start:
    """One start-up of our image."""
    emu: Emu
    sp: int                                        # its vector table
    pc: int
    zeroed: list[tuple[int, int]]                  # (address, length) the startup code clears
    noisy: list[bool]                              # which of them held anything before
    dirty: list[str] | None = None                 # which still did when the C library takes over
    seen: list[str] = field(default_factory=list)  # marks(), in the order they were reached
    how: str = ""                                  # "reached", "reset", "hang", "error", ...


def marks(e: Emu) -> list[str]:
    return MARKS + (["user_app_init"] if e.rom is not None else [])


def start_up(ram: bytes, flash: BootFlash, por: int) -> Start:
    """Our image from its own vector table, in the RAM and with the POR_TIMER_REG the
    bootloader left, up to the main loop (off mode: to the end of periph_init, the BLE start-up
    needs the real ROM)."""
    elf = our_elf()
    e = new_emu(ram, flash, elf, power_on=False, rom_init=False)
    e.regs[POR_TIMER_REG] = por
    e.regs[SYS_CTRL_REG] = REMAP_SYSRAM            # started() looked at the same field
    e.map_remap0()
    stub_sysinit(e)
    # the zero table of the startup code: (address, length in words) pairs
    table, end = elf.addr("__zero_table_start__"), elf.addr("__zero_table_end__")
    zeroed = [(a, 4 * n) for a, n in struct.iter_unpack("<II", e.read(table, end - table))]
    s = Start(e, *struct.unpack_from("<II", ram), zeroed, [any(e.read(a, n)) for a, n in zeroed])

    def at_mark(name: str):
        if name == "_mainCRTStartup" and s.dirty is None:
            s.dirty = [f"{a:#x}+{n:#x}" for a, n in zeroed if any(e.read(a, n))]
        if name not in s.seen:
            s.seen.append(name)
    for name in marks(e):
        e.probe(elf.addr(name), lambda _e, n=name: at_mark(n))

    def run(start: int, stop: int) -> str:
        with e.reset_expected():                   # check_start() and the caller judge it
            return e.run(start, stop, START_INSNS, TIMEOUT_S)
    try:
        pc = core_reset(e, ram)
        if e.rom is not None:
            s.how = run(pc, e.rom.names["rwip_schedule"])
            # only the main loop, which is inlined in main(), counts: not a call on the way there
            caller = (e.reg(UC_ARM_REG_LR) & ~1) - (elf.addr("main") & ~1)
            if s.how == "reached" and not 0 <= caller < elf.size("main"):
                s.how = f"rwip_schedule called by {e.symbolize(e.reg(UC_ARM_REG_LR))}"
        else:
            s.how = run(pc, elf.addr("periph_init"))
            if s.how == "reached":                 # ... and on to its return address
                s.how = run(e.reg(UC_ARM_REG_PC), e.reg(UC_ARM_REG_LR))
    except PollingLoop:
        s.how = "polling loop"
    except EmuError:
        s.how = "error"
    if VERBOSE:
        print("   ", *e.printf[:20], sep="\n    ")
    return s


def check_start(s: Start, power_on: bool):
    """The checks of one start-up that must reach its end."""
    elf, e = our_elf(), s.emu
    check("vector table: Reset_Handler and the image's stack",
          s.pc == elf.addr("Reset_Handler") | 1 and s.sp == elf.addr("__StackTop"),
          f"sp {s.sp:#x}, pc {s.pc:#x}")
    check(f"reaches {'the main loop' if e.rom is not None else 'the end of periph_init'}",
          s.how == "reached", f"{s.how} at {where(e)}")
    check("in order: " + ", ".join(marks(e)), s.seen == marks(e), ", ".join(s.seen))
    missing = [x for x in ("bss", "ret_data")
               if (elf.addr(f"__{x}_start__"), elf.addr(f"__{x}_end__") - elf.addr(f"__{x}_start__"))
               not in s.zeroed]
    # after a power-on all of it held noise; after a reset the previous boot's data
    noise = (all(v for v, (_, n) in zip(s.noisy, s.zeroed) if n) if power_on else any(s.noisy))
    check("startup code clears .bss and the retained data",
          s.dirty == [] and not missing and noise,
          f"dirty {s.dirty}, not in the table {missing}, held data before {s.noisy}")


def check_guard(e: Emu, flash: BootFlash, power_on: bool, attempts: int):
    """What the boot guard and the diagnostics made of this reset; `attempts`: the attempt bits
    used after it."""
    def u8(name):
        return e.u8(e.elf.addr(name))

    def show(v):                                   # anything else can be left-over RAM
        return str(v) if v <= FAILED_BOOTS + 1 else "out of range"
    cause, want = u8("diag_reset"), 1 if power_on else 2
    check(f"reset cause: {RESET[want]}", cause == want, RESET.get(cause, "?"))
    crashes = u8("crash_count")
    check(f"crash counter {attempts}", crashes == attempts, show(crashes))
    reason, bank = u8("bg_reason"), u8("bg_own_plus1")
    check(f"boot guard active, own bank {OUR_BANK}", reason == 0 and bank == OUR_BANK,
          f"{BG_REASON.get(reason, '?')}, bank {show(bank)}")
    ops, off = flash.writes(), OUR_OFF + ATTEMPTS_OFF
    # an unused attempt bit is 1 in the flash
    used = (int.from_bytes(flash.data[off:off + ATTEMPTS_BYTES], "little")
            ^ ((1 << 8 * ATTEMPTS_BYTES) - 1))
    if power_on:
        ok, what = not ops, "nothing written to the flash yet"
    else:
        ok = ([(op.kind, op.addr, op.length) for op in ops]
              == [("program", off + (attempts - 1) // 8, 1)])
        what = f"attempt {attempts} recorded, one byte written"
    check(what, ok and used == (1 << attempts) - 1,
          f"{used.bit_count()} attempt bits used, " + ("; ".join(map(str, ops)) or "no writes"))


def reset_loop(loader: bytes, ours: bytes, stock: bytes):
    """Power-on, FAILED_BOOTS watchdog resets, rollback: one flash, one SysRAM, one
    POR_TIMER_REG (only a power-on resets it, docs/behaviour.md)."""
    flash = make_flash(loader, with_header(ours, imageid=0), with_header(stock, imageid=0xFF))
    ram, por = RAM_NOISE, POR_RESET_VALUE

    def boot(title: str) -> Start | None:
        nonlocal ram, por
        print(f"== {title}: bootloader, then our image from its reset vector ==")
        flash.log.clear()
        got, ram, e = run_bootloader(loader, flash, ram, por)
        if not check(f"the bootloader starts {OURS}", got == OURS, got):
            return None
        s = start_up(ram, flash, e.regs[POR_TIMER_REG])
        ram, por = s.emu.read(SYSRAM_BASE, SYSRAM_SIZE), s.emu.regs[POR_TIMER_REG]
        null = null_writes(s.emu)
        check("no write through a NULL pointer", not null, "; ".join(null[:3]))
        return s

    for n in range(FAILED_BOOTS + 1):
        power_on = n == 0
        s = boot("power-on" if power_on else f"watchdog reset {n}")
        if s is None:
            return
        check_start(s, power_on)
        check_guard(s.emu, flash, power_on, n)
    s = boot(f"watchdog reset {FAILED_BOOTS + 1}")
    if s is None:
        return
    ops = flash.writes()
    # with SysRAM still at address 0 the reset would start our image again, not the boot ROM
    remap = s.emu.regs[SYS_CTRL_REG] & REMAP_ADR0
    check("rollback: our valid flag cleared, then a reset into the boot ROM",
          s.how == "reset" and remap == REMAP_ROM
          and [(op.addr, op.length, op.after) for op in ops]
          == [(OUR_OFF + VALID_FLAG_OFF, 1, b"\0")],
          f"{s.how} at {where(s.emu)}, REMAP_ADR0 {remap}, "
          + ("; ".join(map(str, ops)) or "no writes"))
    got, _, _ = run_bootloader(loader, flash, ram, por)
    check(f"the bootloader then starts {STOCK} and writes nothing",
          got == STOCK and flash.writes() == ops, f"{got}, {len(flash.writes()) - len(ops)} writes")


def main() -> int:
    loader = load_bootloader()
    if loader is None:
        print(f"SKIP: no bootloader ({BOOTLOADER_PATH.name}) and no flash dump\n0/0 checks passed")
        return 0
    print(f"build under test: {build_id()}")
    ours, stock = IMG_PATH.read_bytes(), stock_image()
    # the image runs, the probes come from the ELF
    code = elf_payload(our_elf())
    check("the image holds the code of the ELF, and its header the right size",
          ours[CODE_OFFSET:] == code and struct.unpack_from("<I", ours, 4)[0] == len(code),
          f"{IMG_PATH.name}, {ELF_PATH.name}")
    bank_selection(loader, ours, stock)
    reset_loop(loader, ours, stock)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    for name, _, detail in failed:
        print(f"FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
