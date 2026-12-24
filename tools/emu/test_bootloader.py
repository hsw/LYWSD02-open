# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The clock's own secondary bootloader starts our image, from the reset vector on.

The other suites pick the bank with a Python model (bootloader_model.py) and enter the
firmware at periph_init(). This one closes both gaps:

1. Bootloader: the real code runs from its reset vector, reads the flash through the SPI
   controller, checks the headers and the CRC, copies an image to SysRAM and resets the
   core. For every flash state below, what it starts must be what the model says.
2. Start-up: the core then resets with the RAM the bootloader left behind (its own code and
   stack included), and our image runs from its own vector table: Reset_Handler, main,
   system_init, periph_init, the boot guard. In ROM mode it goes on through the BLE
   start-up and user_app_init to the first round of the main loop.

The bootloader is not in this repository. It comes from your own clock: the file
LYWSD02_BOOTLOADER, or else the start of the flash dump (LYWSD02_DUMP). Without both the test
prints SKIP and passes 0/0.

    uv run --script tools/emu/test_bootloader.py [-v]
"""
from __future__ import annotations

import random
import struct
import sys

from unicorn import UcError
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP

import fwboard as B
from bootloader_model import PRODUCT_HEADER_POSITION, select_boot_bank
from emu_core import RET_MAGIC, SYS_CTRL_REG, SYSRAM_BASE, SYSRAM_SIZE, Emu, EmuError
from flashmodel import Da14585Spi, SpiNorFlash, wire_cs

VERBOSE = "-v" in sys.argv[1:]
CLK_CTRL_REG = 0x5000000A
RUNNING_AT_XTAL16M = 0x80
REMAP_SYSRAM = 2                 # SYS_CTRL_REG.REMAP_ADR0: SysRAM at address 0
LOADER_INSNS = 30_000_000        # a full load with its CRC takes a small part of this
START_INSNS = 60_000_000
RAM_NOISE = random.Random(585).randbytes(SYSRAM_SIZE)
BANKS = sorted((B.STOCK_OFF, B.OUR_OFF))
OUR_BANK = BANKS.index(B.OUR_OFF) + 1
STOCK_BANK = 3 - OUR_BANK

results: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' -- ' + detail if detail else ''}")
    return bool(ok)


def load_bootloader() -> bytes | None:
    """'pP', 4 bytes, code size (u16 BE), code."""
    for path in (B.BOOTLOADER_PATH, B.REAL_DUMP_PATH):
        if path.is_file():
            data = path.read_bytes()
            size = 8 + int.from_bytes(data[6:8], "big")
            if data[:2] != b"pP" or not 0x100 < size <= min(len(data), 0x4000):
                raise SystemExit(f"{path}: no bootloader at its start")
            print(f"bootloader: {size} bytes from {path.name}")
            return data[:size]
    return None


def make_flash(loader: bytes, ours: bytes, stock: bytes, product_header: bool = True) -> SpiNorFlash:
    f = bytearray(b"\xff" * 0x80000)
    f[:len(loader)] = loader
    f[B.OUR_OFF:B.OUR_OFF + len(ours)] = ours
    f[B.STOCK_OFF:B.STOCK_OFF + len(stock)] = stock
    if product_header:
        f[PRODUCT_HEADER_POSITION:PRODUCT_HEADER_POSITION + 12] = b"pR\0\0" + struct.pack("<II", *BANKS)
    return SpiNorFlash(size=len(f), data=f)


def run_bootloader(loader: bytes, flash: SpiNorFlash) -> tuple[str, bytes]:
    """Run it from its reset vector. Returns ("started", SysRAM) when it resets the core with
    SysRAM at address 0, else ("hang", SysRAM)."""
    e = Emu()
    e.status_bits[CLK_CTRL_REG] = RUNNING_AT_XTAL16M
    e.map_remap0()
    e.load_raw(SYSRAM_BASE, RAM_NOISE)             # SysRAM is not zero after a power-on
    e.load_raw(SYSRAM_BASE, loader[8:])            # as the boot ROM does
    e.attach_spi(Da14585Spi(flash))
    wire_cs(e, flash)
    sp, pc = struct.unpack_from("<II", loader, 8)
    how = run(e, sp, pc, RET_MAGIC, LOADER_INSNS)
    if how == "reset" and e.regs.get(SYS_CTRL_REG, 0) & 3 == REMAP_SYSRAM:
        how = "started"
    return how, e.read(SYSRAM_BASE, SYSRAM_SIZE)


def run(e: Emu, sp: int, pc: int, until: int, insns: int) -> str:
    """Core reset into (sp, pc): "reset", "reached" (until) or "hang"."""
    e.uc.reg_write(UC_ARM_REG_SP, sp)
    e.uc.reg_write(UC_ARM_REG_LR, 0xFFFFFFFF)
    e.reset_requested = False
    try:
        e.uc.emu_start(pc | 1, until & ~1, count=insns)
    except UcError as ex:
        at = e.reg(UC_ARM_REG_PC)
        raise EmuError(f"{ex} at pc={at:#x} ({e.symbolize(at)})") from ex
    e._raise_pending()
    if e.reset_requested:
        return "reset"
    return "reached" if e.reg(UC_ARM_REG_PC) == until & ~1 else "hang"


def with_header(img: bytes, valid: int = 0xAA, imageid: int | None = None, break_crc: bool = False) -> bytes:
    out = bytearray(img)
    out[2] = valid
    if imageid is not None:
        out[3] = imageid
    if break_crc:
        out[64 + 0x1000] ^= 0x01
    return bytes(out)


def bank_selection(loader: bytes, ours: bytes, stock: bytes) -> bytes:
    """Every flash state on the real bootloader and on the model. Returns the SysRAM of the
    normal case (ours just uploaded, stock in the other bank)."""
    print("== bootloader: real code against the model ==")
    o, s = OUR_BANK, STOCK_BANK
    new = with_header(ours, imageid=0)             # as an upload over stock (0xFF) leaves it
    cases = [
        ("ours newer than stock", new, stock, {}, o),
        ("ours invalidated (rollback)", with_header(new, valid=0), stock, {}, s),
        ("ours with a bad CRC, stock good", with_header(new, break_crc=True), stock, {}, s),
        ("stock newer", with_header(ours, imageid=4), with_header(stock, imageid=5), {}, s),
        ("ours newer by one", with_header(ours, imageid=5), with_header(stock, imageid=4), {}, o),
        ("same image id: bank 1", with_header(ours, imageid=7), with_header(stock, imageid=7), {}, 1),
        ("only ours valid", new, with_header(stock, valid=0), {}, o),
        ("only ours valid, bad CRC", with_header(new, break_crc=True), with_header(stock, valid=0), {}, o),
        ("both valid, both with a bad CRC", with_header(new, break_crc=True),
         with_header(stock, break_crc=True), {}, None),
        ("image id wraps from 255 to 0, stock newer", with_header(ours, imageid=0xFF),
         with_header(stock, imageid=0), {}, s),
        ("our bank erased", b"\xff" * len(ours), stock, {}, s),
        ("upload cut off: half the code, no header yet",
         b"\xff" * 64 + ours[64:len(ours) // 2], stock, {}, s),
        ("flash left in deep power-down", new, stock, {"dpd": True}, o),
        ("no valid image", with_header(new, valid=0), with_header(stock, valid=0), {}, None),
        ("no product header", new, stock, {"product_header": False}, None),
    ]
    normal = b""
    for name, a, b, opt, want in cases:
        flash = make_flash(loader, a, b, opt.get("product_header", True))
        before = bytes(flash.data)
        flash.dpd = opt.get("dpd", False)
        how, ram = run_bootloader(loader, flash)
        got = None
        if how == "started":
            for bank, img in ((o, a), (s, b)):
                if ram.startswith(img[64:]):
                    got = bank
        # the model reads the same flash (it only looks, so the state is still the same)
        flash.dpd = opt.get("dpd", False)
        model = select_boot_bank(flash).bank
        check(f"{name}: starts {'bank %d' % want if want else 'nothing'}", got == want == model,
              f"bootloader {got} ({how}), model {model}")
        check(f"{name}: flash unchanged", bytes(flash.data) == before)
        if not normal:
            normal = ram
    return normal


def start_up(ram: bytes, flash: SpiNorFlash, power_on: bool):
    """Our image from its own vector table, in the RAM the bootloader left."""
    print(f"== start-up from the reset vector ({'power-on' if power_on else 'watchdog reset'}) ==")
    elf = B.our_elf()
    sp, pc = struct.unpack_from("<II", ram)
    check("vector table: Reset_Handler and the image's stack",
          pc & ~1 == elf.addr("Reset_Handler") & ~1 and sp == elf.addr("__StackTop"), f"sp {sp:#x}, pc {pc:#x}")
    e = B.new_emu(ram, flash, elf, power_on=power_on, rom_init=False)
    e.map_remap0()
    for name in B.SYSINIT_STUBS:
        if elf.has(name):
            e.stub(elf.addr(name), name, lambda _e: 0)
    seen: list[str] = []
    marks = ["SystemInit", "main", "system_init", "periph_init", "boot_guard_boot"]
    if e.rom is not None:
        marks.append("user_app_init")
    for name in marks:
        e.probe(elf.addr(name), lambda _e, n=name: n in seen or seen.append(n))
    # the zero table of the startup code: (address, length) pairs; SystemInit runs right after it
    dirty: list[str] = []
    table = [struct.unpack("<II", e.read(a, 8))
             for a in range(elf.addr("__zero_table_start__"), elf.addr("__zero_table_end__"), 8)]
    e.probe(elf.addr("SystemInit"), lambda em: dirty.extend(
        f"{a:#x}+{n:#x}" for a, n in table if any(em.read(a, n))))
    noisy = sum(any(e.read(a, n)) for a, n in table if n)
    if e.rom is not None:
        what, how = "the main loop", run(e, sp, pc, e.rom.names["rwip_schedule"], START_INSNS)
    else:                                          # the BLE start-up needs the real ROM
        what, how = "the end of periph_init", run(e, sp, pc, elf.addr("periph_init"), START_INSNS)
        if how == "reached":
            e.uc.emu_start(e.reg(UC_ARM_REG_PC) | 1, e.reg(UC_ARM_REG_LR) & ~1, count=START_INSNS)
            e._raise_pending()
            how = "reset" if e.reset_requested else "reached" if len(seen) == len(marks) else "hang"
    at = e.reg(UC_ARM_REG_PC)
    if VERBOSE:
        print("   ", *e.printf[:20], sep="\n    ")
    check(f"reaches {what}", how == "reached", f"{how} at {at:#x} ({e.symbolize(at)})")
    check("in order: " + ", ".join(marks), seen == marks, ", ".join(seen))
    check(f"startup code clears its {len(table)} areas ({noisy} held noise)", noisy > 0 and not dirty,
          ", ".join(dirty))
    check("no write through a NULL pointer", not e.remap0_writes, str(e.remap0_writes[:3]))


def main() -> int:
    loader = load_bootloader()
    if loader is None:
        print(f"SKIP: no bootloader ({B.BOOTLOADER_PATH.name}) and no flash dump\n0/0 checks passed")
        return 0
    print(B.build_id())
    ours, stock = B.IMG_PATH.read_bytes(), B.stock_image()
    ram = bank_selection(loader, ours, stock)
    for power_on in (True, False):
        start_up(ram, make_flash(loader, with_header(ours, imageid=0), stock), power_on)
    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
