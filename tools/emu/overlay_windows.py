#!/usr/bin/env python3
"""Overlay the real ROM words read past the hardware patch unit onto the ROM dump.

The dump was read by our firmware with its patch_func entries active, so 10 function windows and one
data word show patch-unit replacements (see README.md, "ROM mode in detail"). `atom_swd.py
patchread` re-reads those addresses with PATCH_VALID_REG = 0 into rom_patch_windows.txt; lines are
`address word kind [option]`, grouped under `# attempt N ... PATCH_VALID xxxxxxxx` headers.
Only `rom` lines of the last attempt that read PATCH_VALID 00000000 and completed are used.
tools/emu/rommodel.py imports real_words() and overlay().

Usage: overlay_windows.py <rom.bin (modified in place)> <rom_patch_windows.txt>"""
import struct
import sys

ROM_BASE = 0x07F00000


def real_words(win_path):
    """[(address, word)] from the last complete attempt with PATCH_VALID = 0; ValueError if none."""
    blocks, cur = [], None
    with open(win_path) as f:
        for line in f:
            line = line.strip()
            if line.startswith('# attempt'):
                if 'read failed' in line:
                    if cur is not None:
                        cur['ok'] = False
                    continue
                cur = {'valid0': 'PATCH_VALID 00000000' in line, 'ok': True, 'words': []}
                blocks.append(cur)
            elif line and not line.startswith('#') and cur is not None:
                p = line.split()
                if len(p) >= 3 and p[2] == 'rom':
                    cur['words'].append((int(p[0], 16), int(p[1], 16)))
    good = [b for b in blocks if b['valid0'] and b['ok'] and b['words']]
    if not good:
        raise ValueError('no complete attempt with PATCH_VALID = 0')
    return good[-1]['words']


def overlay(rom, words):
    """Write the words into rom (bytearray of the 128 KB ROM); return how many changed."""
    changed = 0
    for a, v in words:
        o = a - ROM_BASE
        if struct.unpack_from('<I', rom, o)[0] != v:
            struct.pack_into('<I', rom, o, v)
            changed += 1
    return changed


if __name__ == '__main__':
    rom_p, win_p = sys.argv[1:3]
    try:
        words = real_words(win_p)
    except ValueError as ex:
        sys.exit(str(ex))
    rom = bytearray(open(rom_p, 'rb').read())
    changed = overlay(rom, words)
    open(rom_p, 'wb').write(rom)
    print(f'overlay: {len(words)} words read, {changed} replaced')
