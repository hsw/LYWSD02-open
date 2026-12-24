#!/usr/bin/env python3
"""Check the RAM layout of a linked DA14585 firmware ELF (run by `make`).

1. Retention: every allocated RAM section (code, data, .bss, heaps, retention areas)
   and the stack lie in RAM blocks that are retained in extended sleep.
   --retain all: the build retains every block (CFG_CUSTOM_SCATTER_FILE with
   CFG_RETAIN_RAM_1/2/3_BLOCK, enforced by an #error in app/app_diag.c).
   --retain auto: model SDK 6.0.12 arch_main.c without CFG_CUSTOM_SCATTER_FILE, which
   sizes retention from the code end only (.bss and the heaps that follow it are ignored).
   With --retain all the automatic result is also printed, for information.
2. Uninit retention area: retention_mem_area_uninit
   [__retention_mem_area_uninit_start__, __retention_mem_area_uninit_end__) is not
   cleared by the startup zero table and not overwritten by the copy table (SDK 6.0.12's
   linker script zeroes it; fw/sdk-edits/03 restores the 6.0.24 layout).
3. ...and it survives the boot path of a reset: it lies above the loaded image (the
   secondary bootloader copies the image to 0x07FC0000), above .bss and the heap, below
   the stack (no overlap), and below 0x07FD4000, where the SDK 6.0.12 secondary
   bootloader runs from (utilities/secondary_bootloader/startup/bootloader_585.sct:
   ER_2 0x07FD4000, 16 KB, code + data + stack) on every reset (fw/sdk-edits/03
   places it directly below the stack).

usage: check_ram_layout.py --retain all|auto ELF
Exit status 0 = OK, 1 = violation.
"""
import argparse
import struct
import sys

RAM_BLOCKS = [  # DA14585 (sdk/platform/arch/main/arch_ram.h)
    ("RAM1", 0x07FC0000, 0x07FC8000),
    ("RAM2", 0x07FC8000, 0x07FCC000),
    ("RAM3", 0x07FCC000, 0x07FD0000),
    ("RAM4", 0x07FD0000, 0x07FD8000),   # always retained (ROM data, retention data)
]
RAM_LO, RAM_HI = RAM_BLOCKS[0][1], RAM_BLOCKS[-1][2]
SHF_ALLOC = 0x2
# SDK 6.0.12 secondary bootloader execution region (bootloader_585.sct ER_2)
BOOTLOADER_RAM = (0x07FD4000, 0x07FD8000)
SHT_SYMTAB = 2


class Elf:
    def __init__(self, path):
        self.data = open(path, "rb").read()
        d = self.data
        if d[:4] != b"\x7fELF" or d[4] != 1 or d[5] != 1:
            raise SystemExit(f"{path}: not a little-endian ELF32 file")
        shoff, = struct.unpack_from("<I", d, 0x20)
        shentsize, shnum, shstrndx = struct.unpack_from("<HHH", d, 0x2E)
        raw = [struct.unpack_from("<IIIIIIIIII", d, shoff + i * shentsize) for i in range(shnum)]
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

    def words(self, name):
        s = self.section(name)
        if s is None:
            return []
        return list(struct.unpack_from(f"<{s['size'] // 4}I", self.data, s["off"]))

    def sym(self, name):
        if name not in self.symbols:
            raise SystemExit(f"symbol {name} not found")
        return self.symbols[name]


def blocks_of(lo, hi):
    return {n for (n, b, e) in RAM_BLOCKS if lo < e and hi > b}


def auto_retention(elf):
    """SDK 6.0.12 arch_main.c init_retention_mode() without CFG_CUSTOM_SCATTER_FILE."""
    code_size = elf.sym("__code_area_end__") - RAM_LO
    if code_size <= 0x8000:
        mode = {"RAM1"}
    elif code_size <= 0xC000:
        mode = {"RAM1", "RAM2"}
    else:
        mode = {"RAM1", "RAM2", "RAM3", "RAM4"}
    ret_base = elf.sym("__ret_data_start__")   # RET_MEM_BASE (RET_DATA starts there)
    if ret_base >= 0x07FD0000:
        mode |= {"RAM4"}
    elif ret_base >= 0x07FCC000:
        mode |= {"RAM3", "RAM4"}
    elif ret_base >= 0x07FC8000:
        mode |= {"RAM2", "RAM3", "RAM4"}
    else:
        mode |= {"RAM1", "RAM2", "RAM3", "RAM4"}
    return mode, code_size


def regions(elf):
    """(name, lo, hi) of everything in RAM that must keep its contents across sleep."""
    out = []
    for s in elf.sections:
        if s["flags"] & SHF_ALLOC and s["size"] and RAM_LO <= s["addr"] < RAM_HI:
            out.append((s["name"], s["addr"], s["addr"] + s["size"]))
    out.append(("stack", elf.sym("__StackLimit"), elf.sym("__StackTop")))
    return out


def check_retention(elf, mode, label):
    # the non-retained heap is retained dynamically when it is not empty
    # (arch_main.c ret_mode_for_non_ret_heap), so it is exempt here
    nr_lo = elf.symbols.get("__heap_mem_area_not_ret_start__")
    nr_hi = elf.symbols.get("__heap_mem_area_not_ret_end__")
    bad = []
    for (name, lo, hi) in regions(elf):
        need = blocks_of(lo, hi)
        if nr_lo is not None and nr_lo <= lo and hi <= nr_hi:
            continue
        missing = need - mode
        if missing:
            bad.append(f"{name} [0x{lo:08X}, 0x{hi:08X}) in {'/'.join(sorted(missing))}, not retained ({label})")
    return bad


def check_uninit(elf):
    lo = elf.sym("__retention_mem_area_uninit_start__")
    hi = elf.sym("__retention_mem_area_uninit_end__")
    bad = []
    z = elf.words(".zero.table")
    for i in range(0, len(z) - 1, 2):
        a, n = z[i], z[i + 1]
        if n and a < hi and a + n > lo:
            bad.append(f"zero table entry [0x{a:08X}, +0x{n:X}) clears retention_mem_area_uninit "
                       f"[0x{lo:08X}, 0x{hi:08X})")
    c = elf.words(".copy.table")
    for i in range(0, len(c) - 2, 3):
        _src, dst, n = c[i], c[i + 1], c[i + 2]
        if n and dst < hi and dst + n > lo:
            bad.append(f"copy table entry -> [0x{dst:08X}, +0x{n:X}) overwrites retention_mem_area_uninit")
    # survives the reset boot path (the bootloader's RAM, our own image, stack, heap)
    if lo < BOOTLOADER_RAM[1] and hi > BOOTLOADER_RAM[0]:
        bad.append(f"retention_mem_area_uninit [0x{lo:08X}, 0x{hi:08X}) overlaps the SDK 6.0.12 "
                   f"secondary bootloader RAM [0x{BOOTLOADER_RAM[0]:08X}, 0x{BOOTLOADER_RAM[1]:08X}): "
                   "overwritten at every reset")
    s_lo, s_hi = elf.sym("__StackLimit"), elf.sym("__StackTop")
    if lo < s_hi and hi > s_lo:
        bad.append(f"retention_mem_area_uninit [0x{lo:08X}, 0x{hi:08X}) overlaps the stack "
                   f"[0x{s_lo:08X}, 0x{s_hi:08X})")
    for sym in ("__code_area_end__", "__bss_end__", "__HeapLimit"):
        if lo < elf.sym(sym):
            bad.append(f"retention_mem_area_uninit starts at 0x{lo:08X}, below {sym} 0x{elf.sym(sym):08X}")
    return bad, lo, hi, z


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--retain", choices=("all", "auto"), required=True)
    ap.add_argument("elf")
    a = ap.parse_args()
    elf = Elf(a.elf)

    auto, code_size = auto_retention(elf)
    mode = {n for (n, _b, _e) in RAM_BLOCKS} if a.retain == "all" else auto
    bad = check_retention(elf, mode, f"retain {a.retain}")
    auto_bad = check_retention(elf, auto, "SDK automatic sizing")

    ubad, ulo, uhi, z = check_uninit(elf)
    bad += ubad

    names = lambda m: "+".join(sorted(m))
    print(f"ram layout: retained {names(mode)} ({a.retain}); code end 0x{elf.sym('__code_area_end__'):08X}, "
          f".bss end 0x{elf.sym('__bss_end__'):08X}, heap limit 0x{elf.sym('__HeapLimit'):08X}")
    print(f"ram layout: SDK automatic sizing would retain {names(auto)} (code size 0x{code_size:X}): "
          + ("would be OK" if not auto_bad else "would LOSE " + "; ".join(auto_bad)))
    zt = ", ".join(f"[0x{z[i]:08X}, +0x{z[i + 1]:X})" for i in range(0, len(z) - 1, 2))
    print(f"ram layout: uninit area [0x{ulo:08X}, 0x{uhi:08X}) (stack [0x{elf.sym('__StackLimit'):08X}, "
          f"0x{elf.sym('__StackTop'):08X}), bootloader RAM from 0x{BOOTLOADER_RAM[0]:08X}); zero table {zt}")
    if bad:
        for b in bad:
            print("RAM LAYOUT VIOLATION: " + b, file=sys.stderr)
        return 1
    print("ram layout check: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
