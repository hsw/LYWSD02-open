#!/usr/bin/env python3
"""Mark the functions of the mask ROM as functions.

The SDK lists the ROM's symbols as plain numbers in a linker script. binutils 2.44 warns about
every call to one, because it can't tell that it is a function. This writes an assembler file that
defines the same symbols as Thumb functions. The linker script still sets their values.

usage: rom_symbols.py da14585_symbols.lds out.s
"""
import re
import sys

ROM = range(0x07F00000, 0x07F20000)
# da14585_586.lib defines it too, and two definitions in objects are an error
SKIP = {"__ARM_common_switch8"}


def functions(text):
    """(name, value) of the Thumb functions, which have bit 0 set, in the linker script `text`."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    found = [(n, int(v, 16)) for n, v in re.findall(r"^\s*(\w+)\s*=\s*(0x[0-9a-fA-F]+)\s*;", text, re.M)]
    return [(n, v) for n, v in found if v in ROM and v & 1 and n not in SKIP]


def main():
    with open(sys.argv[1], encoding="utf-8", errors="replace") as f:
        funcs = functions(f.read())
    if not funcs:
        sys.exit(f"rom_symbols: no ROM functions in {sys.argv[1]}")
    with open(sys.argv[2], "w", encoding="ascii") as f:
        f.write(".syntax unified\n")
        for name, value in funcs:
            f.write(f".global {name}\n.type {name}, %function\n.set {name}, {value:#010x}\n")


if __name__ == "__main__":
    main()
