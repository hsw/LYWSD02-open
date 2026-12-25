#!/usr/bin/env python3
"""Check the RAM layout of a linked DA14585 firmware ELF (run by `make`).

1. Areas: every allocated section lies inside the system RAM and none overlaps another.
   Nothing above the initialised data has contents: the .bin would reach up to it.
   (Retention in extended sleep needs no check here: the build retains every RAM block,
   CFG_RETAIN_RAM_1/2/3_BLOCK, enforced by an #error in app/app_diag.c.)
2. Stack: the symbols give the bounds of its section, at least STACK_SIZE bytes, its top 8-byte
   aligned, above the heap, and the vector table starts with it. A start-up file whose stack section the linker script does not
   place links without a message and leaves size 0.
3. Start-up tables: the lengths are in 32-bit words (CMSIS __cmsis_start). The zero table
   has exactly .bss and RET_DATA, the copy table exactly .data, with the bounds that these
   sections have in the ELF file, and the source of the copy is where the image has .data (its
   load address); the linker script's symbols for them, which the tables are made from, must
   agree. A length in bytes would clear four times as much. The code reads from
   __zero_table_start__ to __zero_table_end__ (__copy_table_*__ likewise): these are the bounds
   of the table's section, which holds whole entries only.
4. Uninit retention area: [__retention_mem_area_uninit_start__,
   __retention_mem_area_uninit_end__) is touched by neither table and survives the boot path
   of a reset: it lies above the loaded image (the secondary bootloader copies the image to
   0x07FC0000), .bss and the heap, does not overlap the stack, and ends at or below
   0x07FD4000, where the SDK 6.0.12 secondary bootloader runs from
   (utilities/secondary_bootloader/startup/bootloader_585.sct: ER_2 0x07FD4000, 16 KB,
   code + data + stack) on every reset. fw/sdk-edits/03 places it there.
5. Fault handlers: HardFault_Handler and NMI_Handler start with "movs r0, #4". They pass the
   stack pointer on in plain assembler, so a prologue that the compiler puts in front (C
   start-up file) would shift the frame that the handlers behind them read.

usage: check_ram_layout.py --stack-size N ELF
Exit status 0 = OK, 1 = violation. Tests: test_check_ram_layout.py
"""
import argparse
import struct
import sys

RAM_LO, RAM_HI = 0x07FC0000, 0x07FD8000     # DA14585 system RAM, 96 KB
SHF_ALLOC = 0x2
# SDK 6.0.12 secondary bootloader execution region (bootloader_585.sct ER_2)
BOOTLOADER_RAM = (0x07FD4000, 0x07FD8000)
SHT_SYMTAB, SHT_NOBITS = 2, 8
PT_LOAD = 1
VECTORS = "ER_IROM1"                        # output section of the vector table
MOVS_R0_4 = 0x2004


class Elf:
    def __init__(self, path):
        with open(path, "rb") as f:
            self.data = f.read()
        d = self.data
        if d[:4] != b"\x7fELF" or d[4] != 1 or d[5] != 1:
            raise SystemExit(f"{path}: not a little-endian ELF32 file")
        shoff, = struct.unpack_from("<I", d, 0x20)
        shentsize, shnum, shstrndx = struct.unpack_from("<HHH", d, 0x2E)
        raw = [struct.unpack_from("<IIIIIIIIII", d, shoff + i * shentsize) for i in range(shnum)]
        phoff, = struct.unpack_from("<I", d, 0x1C)
        phentsize, phnum = struct.unpack_from("<HH", d, 0x2A)
        self.segments = [struct.unpack_from("<IIIII", d, phoff + i * phentsize) for i in range(phnum)]
        strtab = raw[shstrndx]
        self.sections = []
        for (name, typ, flags, addr, off, size, link, _info, _align, entsize) in raw:
            self.sections.append(dict(name=self._str(strtab[4], name), type=typ, flags=flags,
                                      addr=addr, off=off, size=size, link=link, entsize=entsize))
        self.symbols = {}
        for s in self.sections:
            if s["type"] != SHT_SYMTAB:
                continue
            stroff = self.sections[s["link"]]["off"]
            for i in range(s["size"] // 16):
                name, value, _size, _info, _other, _shndx = struct.unpack_from("<IIIBBH", d, s["off"] + i * 16)
                n = self._str(stroff, name)
                if n:
                    self.symbols.setdefault(n, value)

    def _str(self, off, idx):
        d = self.data
        end = d.index(b"\0", off + idx)
        return d[off + idx:end].decode("ascii", "replace")

    def section(self, name):
        for s in self.sections:
            if s["name"] == name:
                return s
        return None

    def load_address(self, s):
        """Where the image has the contents of a section, None if no segment holds them."""
        for typ, off, _vaddr, paddr, filesz in self.segments:
            if typ == PT_LOAD and off <= s["off"] and s["off"] + s["size"] <= off + filesz:
                return paddr + s["off"] - off
        return None

    def words(self, name):
        s = self.section(name)
        if s is None:
            return []
        return list(struct.unpack_from(f"<{s['size'] // 4}I", self.data, s["off"]))

    def halfword(self, addr):
        """The 16 bits at an address of the image, None if there is nothing."""
        for s in self.sections:
            if s["flags"] & SHF_ALLOC and s["type"] != SHT_NOBITS and s["addr"] <= addr < s["addr"] + s["size"] - 1:
                return struct.unpack_from("<H", self.data, s["off"] + addr - s["addr"])[0]
        return None

    def sym(self, name):
        if name not in self.symbols:
            raise SystemExit(f"symbol {name} not found")
        return self.symbols[name]


def span(lo, hi):
    return f"[0x{lo:08X}, 0x{hi:08X})"


def entries(elf, section, n):
    """The whole entries of a start-up table, n words each."""
    w = elf.words(section)
    return [tuple(w[i:i + n]) for i in range(0, len(w) - n + 1, n)]


def zero_table(elf):
    return entries(elf, ".zero.table", 2)


def check_areas(elf):
    bad = []
    areas = sorted((s["addr"], s["addr"] + s["size"], s["name"])
                   for s in elf.sections if s["flags"] & SHF_ALLOC and s["size"])
    for lo, hi, name in areas:
        if lo < RAM_LO or hi > RAM_HI:
            bad.append(f"{name} {span(lo, hi)} is not inside the RAM {span(RAM_LO, RAM_HI)}")
    for (lo, hi, name), (lo2, hi2, name2) in zip(areas, areas[1:]):
        if lo2 < hi:
            bad.append(f"{name2} {span(lo2, hi2)} overlaps {name} {span(lo, hi)}")
    end = elf.sym("__code_area_end__")
    for s in elf.sections:
        if s["flags"] & SHF_ALLOC and s["size"] and s["type"] != SHT_NOBITS and s["addr"] + s["size"] > end:
            bad.append(f"{s['name']} at 0x{s['addr']:08X} has contents above __code_area_end__ "
                       f"0x{end:08X}: it would extend the .bin")
    return bad


def check_stack(elf, stack_size):
    lo, hi = elf.sym("__StackLimit"), elf.sym("__StackTop")
    bad = []
    s = elf.section(".stack_dummy") or dict(addr=0, size=0)
    if (lo, hi) != (s["addr"], s["addr"] + s["size"]):
        bad.append(f"the symbols of the stack say {span(lo, hi)}, the section .stack_dummy is "
                   + span(s["addr"], s["addr"] + s["size"]))
    if hi - lo < stack_size:
        bad.append(f"stack {span(lo, hi)} has {hi - lo} bytes, STACK_SIZE is {stack_size}")
    if hi % 8:
        bad.append(f"__StackTop 0x{hi:08X} is not 8-byte aligned")
    if lo < elf.sym("__HeapLimit"):
        bad.append(f"stack {span(lo, hi)} starts below __HeapLimit 0x{elf.sym('__HeapLimit'):08X}")
    vectors = elf.words(VECTORS)
    if not vectors:
        bad.append(f"no vector table (section {VECTORS})")
    elif vectors[0] != hi:
        bad.append(f"the vector table starts with 0x{vectors[0]:08X}, not with __StackTop 0x{hi:08X}")
    return bad


def check_tables(elf):
    """Both tables, and the symbols of the areas, against the sections; lengths in words."""
    def area(name, section):
        s = elf.section(section) or dict(addr=0, size=0)
        lo, hi = s["addr"], s["addr"] + s["size"]
        symbols = elf.sym(f"__{name}_start__"), elf.sym(f"__{name}_end__")
        if symbols != (lo, hi):
            bad.append(f"the symbols of {name} say {span(*symbols)}, the section {section} is {span(lo, hi)}")
        if lo % 4 or hi % 4:
            bad.append(f"{name} {span(lo, hi)} is not word aligned")
        return lo, (hi - lo) // 4

    bad = []
    data = area("data", ".data")
    load = elf.load_address(elf.section(".data") or dict(off=0, size=0))
    if load is None:
        return bad + ["no segment of the file loads .data"]
    if elf.sym("__etext") != load:
        bad.append(f"__etext is 0x{elf.sym('__etext'):08X}, the image has .data at 0x{load:08X}")
    for what, got, want in (
            ("zero table", zero_table(elf), [area("bss", ".bss"), area("ret_data", "RET_DATA")]),
            ("copy table", entries(elf, ".copy.table", 3), [(load, *data)])):
        if sorted(got) != sorted(want):
            show = lambda t: "; ".join(", ".join(f"0x{x:X}" for x in e) for e in t) or "empty"
            bad.append(f"{what} is {show(got)}; expected {show(want)} (addresses, length in words)")
    for name, entry in (("zero", 8), ("copy", 12)):
        read = elf.sym(f"__{name}_table_start__"), elf.sym(f"__{name}_table_end__")
        s = elf.section(f".{name}.table") or dict(addr=0, size=0)
        if read != (s["addr"], s["addr"] + s["size"]):
            bad.append(f"the start-up code reads the {name} table from {span(*read)}, the section is "
                       + span(s["addr"], s["addr"] + s["size"]))
        if s["size"] % entry:
            bad.append(f"the {name} table has {s['size']} bytes, not a multiple of {entry}")
    return bad


def check_uninit(elf):
    lo = elf.sym("__retention_mem_area_uninit_start__")
    hi = elf.sym("__retention_mem_area_uninit_end__")
    bad = []
    if hi <= lo:
        bad.append(f"retention_mem_area_uninit {span(lo, hi)} is empty")
    touched = [("zero", dst, n) for dst, n in zero_table(elf)]
    touched += [("copy", dst, n) for _src, dst, n in entries(elf, ".copy.table", 3)]
    for what, dst, n in touched:
        if n and dst < hi and dst + 4 * n > lo:
            bad.append(f"{what} table entry {span(dst, dst + 4 * n)} overwrites "
                       f"retention_mem_area_uninit {span(lo, hi)}")
    # survives the reset boot path (the bootloader's RAM, our own image, stack, heap)
    if lo < BOOTLOADER_RAM[1] and hi > BOOTLOADER_RAM[0]:
        bad.append(f"retention_mem_area_uninit {span(lo, hi)} overlaps the SDK 6.0.12 "
                   f"secondary bootloader RAM {span(*BOOTLOADER_RAM)}: overwritten at every reset")
    s_lo, s_hi = elf.sym("__StackLimit"), elf.sym("__StackTop")
    if lo < s_hi and hi > s_lo:
        bad.append(f"retention_mem_area_uninit {span(lo, hi)} overlaps the stack {span(s_lo, s_hi)}")
    for sym in ("__code_area_end__", "__bss_end__", "__HeapLimit"):
        if lo < elf.sym(sym):
            bad.append(f"retention_mem_area_uninit starts at 0x{lo:08X}, below {sym} 0x{elf.sym(sym):08X}")
    return bad


def check_handlers(elf):
    bad = []
    for name in ("HardFault_Handler", "NMI_Handler"):
        got = elf.halfword(elf.sym(name) & ~1)
        if got != MOVS_R0_4:
            bad.append(f"{name} starts with {'nothing' if got is None else f'0x{got:04X}'}, not with "
                       f"0x{MOVS_R0_4:04X} (movs r0, #4): a prologue shifts the stack frame it reads")
    return bad


def check(elf, stack_size):
    """All violations of the layout, as text; empty = OK."""
    return (check_areas(elf) + check_stack(elf, stack_size) + check_tables(elf) + check_uninit(elf)
            + check_handlers(elf))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--stack-size", type=lambda s: int(s, 0), required=True)
    ap.add_argument("elf")
    a = ap.parse_args(argv)
    elf = Elf(a.elf)
    bad = check(elf, a.stack_size)

    print(f"ram layout: code end 0x{elf.sym('__code_area_end__'):08X}, .bss end "
          f"0x{elf.sym('__bss_end__'):08X}, heap limit 0x{elf.sym('__HeapLimit'):08X}, stack "
          + span(elf.sym("__StackLimit"), elf.sym("__StackTop")))
    print("ram layout: uninit area "
          + span(elf.sym("__retention_mem_area_uninit_start__"), elf.sym("__retention_mem_area_uninit_end__"))
          + f", bootloader RAM from 0x{BOOTLOADER_RAM[0]:08X}; zero table "
          + ", ".join(span(dst, dst + 4 * n) for dst, n in zero_table(elf)))
    if bad:
        for b in bad:
            print("RAM LAYOUT VIOLATION: " + b, file=sys.stderr)
        return 1
    print("ram layout check: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
