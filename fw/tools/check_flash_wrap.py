#!/usr/bin/env python3
"""Verify the flash firewall wiring of a linked firmware ELF (run by `make`).

For every function wrapped with `ld --wrap=<fn>`:
  * the real <fn> may be called (bl/b) only from functions of the object file that
    defines it (its own internal calls, which --wrap does not redirect) and from the
    object file that defines __wrap_<fn> (the firewall module);
  * no loaded section holds the address of the real <fn> (Thumb address | 1), so it
    cannot be called through a function pointer either;
  * if the real <fn> is linked at all, __wrap_<fn> exists.
It also prints, from the linker map / cross-reference table, which objects reference
each wrapper (the evidence that callers were redirected).

usage: check_flash_wrap.py --objdump OBJDUMP --nm NM --map MAP ELF FN... [-- FN...]
Functions after `--` are checked the same way (the SUOTA receiver entry points, and the
ROM's ATT handler: its address must not be in the SDK's jump table).
Exit status 0 = OK, 1 = violation.
"""
import argparse
import re
import struct
import subprocess
import sys


def run(cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def symbols(nm, elf):
    """name -> address for function symbols (Thumb bit cleared). ROM functions are absolute
    symbols (A)."""
    out = {}
    for line in run([nm, "-n", elf]).splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] in "TtWwA":
            out.setdefault(parts[2], int(parts[0], 16) & ~1)
    return out


def section_objects(map_text):
    """function name -> object file, from the '.text.<fn>' input sections of the map."""
    res = {}
    # " .text.<fn>" then (same or next line) "0x<addr> 0x<size> <object>"; the discarded
    # input sections come first in the map, the linked ones later (last one wins)
    pat = re.compile(r"^ \.text\.(\S+)[ \t]*\n?[ \t]+0x([0-9a-f]+)[ \t]+0x([0-9a-f]+)[ \t]+(\S+\.o)[ \t]*$",
                     re.M)
    for m in pat.finditer(map_text):
        res[m.group(1)] = m.group(4)
    return res


def cref(map_text):
    """symbol -> [defining object, referencing objects...] from the --cref table."""
    i = map_text.find("Cross Reference Table")
    if i < 0:
        return {}
    res, cur = {}, None
    for line in map_text[i:].splitlines()[3:]:
        if not line.strip():
            continue
        if not line.startswith(" "):
            parts = line.split()
            cur = parts[0]
            res[cur] = parts[1:2]
        elif cur:
            res[cur].append(line.strip())
    return res


def calls(objdump, elf):
    """[(caller function, insn address, target address)] for direct branches."""
    out, func = [], None
    fre = re.compile(r"^([0-9a-f]+) <([^>]+)>:$")
    bre = re.compile(r"^\s*([0-9a-f]+):\s+(?:[0-9a-f]{4}\s+)+\s*(b[a-z.]*)\s+([0-9a-f]+)\s+<")
    for line in run([objdump, "-d", elf]).splitlines():
        m = fre.match(line)
        if m:
            func = m.group(2)
            continue
        m = bre.match(line)
        if m:
            out.append((func, int(m.group(1), 16), int(m.group(3), 16)))
    return out


def loaded_words(elf):
    """(section name, address, 32-bit word) for every aligned word of SHF_ALLOC
    PROGBITS sections."""
    data = open(elf, "rb").read()
    if data[:4] != b"\x7fELF" or data[4] != 1 or data[5] != 1:
        raise SystemExit("not a little-endian ELF32 file")
    shoff, = struct.unpack_from("<I", data, 0x20)
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", data, 0x2E)
    secs = [struct.unpack_from("<IIIIIIIIII", data, shoff + i * shentsize) for i in range(shnum)]
    strtab = secs[shstrndx]

    def name(off):
        s = data[strtab[4] + off:]
        return s[:s.index(b"\0")].decode()

    for sh in secs:
        sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size = sh[:6]
        if sh_type != 1 or not (sh_flags & 2):      # PROGBITS, SHF_ALLOC
            continue
        blob = data[sh_offset:sh_offset + sh_size]
        start = (-sh_addr) & 3
        for o in range(start, len(blob) - 3, 4):
            yield name(sh_name), sh_addr + o, struct.unpack_from("<I", blob, o)[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--objdump", default="arm-none-eabi-objdump")
    ap.add_argument("--nm", default="arm-none-eabi-nm")
    ap.add_argument("--map", required=True)
    ap.add_argument("--sdk-source", help="spi_flash.c, to list mutating entry points not wrapped")
    ap.add_argument("elf")
    ap.add_argument("funcs", nargs="+")
    a = ap.parse_args()
    funcs = [f for f in a.funcs if f != "--"]

    syms = symbols(a.nm, a.elf)
    map_text = open(a.map).read()
    objs = section_objects(map_text)
    xref = cref(map_text)
    branches = calls(a.objdump, a.elf)
    words = list(loaded_words(a.elf))
    bad = []

    real = {f: syms[f] for f in funcs if f in syms}
    by_addr = {addr: f for f, addr in real.items()}
    for f in real:
        if "__wrap_" + f not in syms:
            bad.append(f"{f}: real function linked but __wrap_{f} missing")

    for caller, at, target in branches:
        f = by_addr.get(target)
        if f is None or caller == f:
            continue
        own_obj = objs.get(f)
        wrap_obj = objs.get("__wrap_" + f)
        if caller == "__wrap_" + f or (own_obj and objs.get(caller) == own_obj):
            continue
        if wrap_obj and objs.get(caller) == wrap_obj:
            continue    # the firewall module itself (e.g. a helper used by several wrappers)
        bad.append(f"{f}: direct branch from {caller} at 0x{at:08x}")

    thumb = {addr | 1: f for f, addr in real.items()}
    for sec, at, w in words:
        if w in thumb:
            bad.append(f"{thumb[w]}: address stored in {sec} at 0x{at:08x}")

    print(f"flash wrap check: {len(funcs)} wrapped functions, {len(real)} linked as real, "
          f"{len(branches)} direct branches scanned")
    for f in funcs:
        w = "__wrap_" + f
        refs = [r.rsplit("/", 1)[-1] for r in xref.get(w, [])[1:]]
        own = [c for c, _, t in branches if f in real and t == real[f] and c != f]
        state = "real linked" if f in real else "real not linked"
        print(f"  {f:40s} {state:16s} __wrap refs: {', '.join(refs) or '-'}"
              f"{'; real called by: ' + ', '.join(sorted(set(own))) if own else ''}")

    if a.sdk_source:
        src = open(a.sdk_source, errors="replace").read()
        defined = set(re.findall(r"^(?:int8_t|int32_t|void|uint32_t|bool)\s+(spi_flash_\w+)\s*\(", src, re.M))
        mutating = {d for d in defined if re.search(
            r"erase|program|write|fill|protect|power_mode|status_reg|config_reg|"
            # not spi_flash_power_down(), which our code uses; the deeper mode and the switch
            # of the supply pin are not for this board
            r"configure_env|auto_detect|enable|read_data|ultra_deep|power_pin", d)}
        missing = sorted(mutating - set(funcs))
        for m in missing:
            if m in syms:
                bad.append(f"{m}: mutating driver function linked but not wrapped")
            else:
                print(f"  note: {m} not wrapped (not linked)")

    if bad:
        print("FLASH WRAP CHECK FAILED:", file=sys.stderr)
        for b in bad:
            print("  " + b, file=sys.stderr)
        return 1
    print("flash wrap check: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
