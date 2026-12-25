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

usage: check_flash_wrap.py --objdump OBJDUMP --nm NM --map MAP ELF FN... [-- FN:USER[:ENTRY]...]
Functions after `--` are checked the same way (the SUOTA receiver entry points, and the
ROM's ATT handler: its address must not be in the SDK's jump table), and every image must
have them and use their wrapper: a missing <fn> or __wrap_<fn> is a violation, and so is a
USER, a function or a table, that neither calls __wrap_<fn> nor holds its address. With ENTRY,
the enumerator of --entries (a C header) for an entry of the table USER, that very entry must
hold it. An SDK that renames or bypasses one would otherwise pass with nothing in front of it.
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
    """name -> address (Thumb bit cleared), name -> size of the symbols in code sections, which
    are functions and constant tables. ROM functions are absolute symbols (A), without a size."""
    out, sizes = {}, {}
    for line in run([nm, "-n", "-S", elf]).splitlines():
        parts = line.split()        # address, size if known, type, name
        if len(parts) >= 3 and parts[-2] in "TtWwA" and parts[-1] not in out:
            out[parts[-1]] = int(parts[0], 16) & ~1
            sizes[parts[-1]] = int(parts[1], 16) if len(parts) == 4 else 0
    return out, sizes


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


def entry_index(header, name):
    """The value of an enumerator that is counted from 0. Refused if that is not plain to see:
    it has a value of its own, or another value or a preprocessor line is in front of it."""
    text = re.sub(r"/\*.*?\*/|//[^\n]*", "", header, flags=re.S)
    m = re.search(r"\{([^{}]*?)\b" + name + r"\b\s*(=?)", text)
    before = re.sub(r"^\s*\w+\s*=\s*0\s*,", ",", m.group(1)) if m else "#"
    if "#" in before or "=" in before or m.group(2):
        raise SystemExit(f"--entries: cannot tell the number of {name}")
    return before.count(",")


def main(argv):
    # by hand: argparse drops the "--"
    argv, needed = (argv[:argv.index("--")], argv[argv.index("--") + 1:]) if "--" in argv else (argv, None)
    ap = argparse.ArgumentParser()
    ap.add_argument("--objdump", default="arm-none-eabi-objdump")
    ap.add_argument("--nm", default="arm-none-eabi-nm")
    ap.add_argument("--map", required=True)
    ap.add_argument("--sdk-source", help="spi_flash.c, to list mutating entry points not wrapped")
    ap.add_argument("--entries", help="header with the enumerators ENTRY")
    ap.add_argument("elf")
    ap.add_argument("funcs", nargs="+")
    a = ap.parse_args(argv)
    if needed == []:
        ap.error("no functions after --")
    if not all(re.fullmatch(r"\w+:\w+(:\w+)?", n) for n in needed or []):
        ap.error("after --: FN:USER[:ENTRY]")
    needed = {fn: rest for fn, *rest in (n.split(":") for n in needed or [])}
    if any(len(rest) > 1 for rest in needed.values()) and not a.entries:
        ap.error("an ENTRY needs --entries")
    funcs = a.funcs + list(needed)

    syms, sizes = symbols(a.nm, a.elf)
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
    for f, (user, *entry) in needed.items():
        if f not in real:
            bad.append(f"{f}: not linked, but every image needs it behind its wrapper")
        elif "__wrap_" + f in syms:
            wrap, lo = syms["__wrap_" + f], syms.get(user, 0)
            if entry:
                at = lo + 4 * entry_index(open(a.entries, errors="replace").read(), entry[0])
                if (at, wrap | 1) not in [(x, w) for _, x, w in words] or at >= lo + sizes.get(user, 0):
                    bad.append(f"{f}: entry {entry[0]} of {user} does not hold __wrap_{f}")
            elif not any(caller == user and target == wrap for caller, _, target in branches) and not any(
                    w == wrap | 1 and lo <= at < lo + sizes.get(user, 0) for _, at, w in words):
                bad.append(f"{f}: {user} does not use __wrap_{f}")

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
    sys.exit(main(sys.argv[1:]))
