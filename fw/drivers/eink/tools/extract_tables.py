#!/usr/bin/env python3
"""Extract the LYWSD02 segment e-ink tables from the stock firmware image.

Usage:  python3 -I extract_tables.py <chameleon_plus_wf.img> <out_dir>

Reads the stock image (64-byte header, code loaded at 0x07FC0000) and writes
<out_dir>/eink_lut.c (waveform sets, linked into the firmware) and
<out_dir>/eink_stock_ref.c (stock copy of the font / wiring / icon tables, used only by
the host check against the hand-authored eink_font.c).  Everything emitted is either
a copy of the data in that image or read from it bit by bit.  The addresses below fit one
firmware build only, so the script first compares the SHA-256 of the whole image and
refuses any other file.

Source firmware: 1.1.2_0097 (chameleon_plus_wf.img).
"""
import hashlib
import os
import sys

BASE = 0x07FC0000
HDR = 64

# --- rodata locations (all inside the loaded image) ---------------------------------
FONT_ADDR = 0x07FD0384          # 18 glyph masks, bit7=a ... bit1=g, bit0 unused
CELLMAP_ADDR = FONT_ADDR + 0x12  # 13 cells x 7 segments (a..g) -> segment index 0..135
N_GLYPHS = 18
N_CELLS = 13
# Waveform sets: 90 bytes (6 x 15) each, for panel types 0, 2 and 3
LUT_SRC_REF = 0x07FD032A
LUT_SETS = [(0, LUT_SRC_REF - 0xB4), (2, LUT_SRC_REF - 0x5A), (3, LUT_SRC_REF)]
# Panel type 1: single 15-byte tables, one per LUT register, in the order they are sent
LUT_LN = [("partial", 0x07FD0146, (0x20, 0x23, 0x24, 0x25, 0x26)),
          ("full, pass 1", 0x07FD01DC, (0x20, 0x23, 0x26))]

IMAGE_SHA256 = "674401d81d98481353b3bf2f192dcc08fa778648e3b7970953e5cc159b2043d0"

# Simple on/off icons: state byte S[idx]==1 sets bit(s) in the 17-byte frame.  Each entry:
# (state index, where that index is stored, [(where the frame offset is stored, where the bit
# mask is stored)]).
ICONS = [
    (0x05, 0x07FCBB60, [(0x07FCBC18, 0x07FCBC1A), (0x07FCBC22, 0x07FCBC24)]),
    (0x0B, 0x07FCBB90, [(0x07FCBC30, 0x07FCBC32), (0x07FCBC3A, 0x07FCBC3C)]),
    (0x0F, 0x07FCBC0C, [(0x07FCBC56, 0x07FCBC0E)]),
    (0x10, 0x07FCBC5C, [(0x07FCBC64, 0x07FCBC66)]),
    (0x11, 0x07FCBC6E, [(0x07FCBC76, 0x07FCBC78)]),
    (0x12, 0x07FCBC80, [(0x07FCBC88, 0x07FCBC8A)]),
    (0x13, 0x07FCBC92, [(0x07FCBC9A, 0x07FCBC9C)]),
    (0x15, 0x07FCBCE8, [(0x07FCBD94, 0x07FCBD96)]),
    (0x16, 0x07FCBCFA, [(0x07FCBDA2, 0x07FCBDA4)]),
    (0x17, 0x07FCBD0C, [(0x07FCBDB0, 0x07FCBDB2)]),
    (0x18, 0x07FCBD1C, [(0x07FCBDBE, 0x07FCBDC0)]),
    (0x19, 0x07FCBD2E, [(0x07FCBDCC, 0x07FCBCA6)]),
    (0x1A, 0x07FCBD3C, [(0x07FCBDD6, 0x07FCBD3E)]),
    (0x1B, 0x07FCBD5C, [(0x07FCBDE0, 0x07FCBDE2)]),
    (0x1C, 0x07FCBD6E, [(0x07FCBDEE, 0x07FCBC0E)]),
]
# S[0x14] (battery): value 0 -> only (0x1e, 0x40); value 1 -> (0x1d, 0x10)+(0x1e, 0x40); 10 -> none.
BATTERY = (0x14, 0x07FCBCA4, (0x07FCBCCC, 0x07FCBC0E), (0x07FCBCD2, 0x07FCBCA6))

# S[0x1d] (comfort face): value -> set of lit bits, as (frame byte, mask).
FACE_CASES = {
    0: [(2, 0x08), (2, 0x04), (3, 0x02), (3, 0x01)],
    1: [(2, 0x08), (2, 0x04), (3, 0x10)],
    2: [(2, 0x04), (3, 0x10), (3, 0x80)],
    3: [(2, 0x08), (2, 0x04), (3, 0x01)],
    4: [(2, 0x08), (2, 0x04), (3, 0x80), (3, 0x10), (3, 0x02), (3, 0x01)],
}


def die(msg):
    sys.stderr.write("extract_tables: " + msg + "\n")
    sys.exit(1)


def main():
    if len(sys.argv) != 3:
        die("usage: extract_tables.py <stock.img> <out_dir>")
    img_path, out_dir = sys.argv[1], sys.argv[2]
    with open(img_path, "rb") as f:
        img = f.read()
    if hashlib.sha256(img).hexdigest() != IMAGE_SHA256:
        die("not the stock image of firmware 1.1.2_0097")
    code = img[HDR:]

    def rd(addr, n):
        off = addr - BASE
        if off < 0 or off + n > len(code):
            die("address 0x%08X out of image" % addr)
        return code[off:off + n]

    def hw(addr):
        b = rd(addr, 2)
        return b[0] | (b[1] << 8)

    def imm5(addr):
        return (hw(addr) >> 6) & 0x1F

    def imm8(addr):
        return hw(addr) & 0xFF

    def bit_to_seg(frame_off, mask):
        if mask == 0 or mask & (mask - 1):
            die("mask 0x%02x is not a single bit" % mask)
        return frame_off * 8 + (7 - (mask.bit_length() - 1))

    font = rd(FONT_ADDR, N_GLYPHS)
    cellmap = rd(CELLMAP_ADDR, N_CELLS * 7)
    if max(cellmap) >= 136:
        die("segment index out of range")

    icons = []
    for sidx, st_addr, bits in ICONS:
        if imm5(st_addr) != sidx:
            die("state index mismatch at 0x%08X" % st_addr)
        segs = []
        for la, ma in bits:
            frame_off = imm5(la) - 0x10
            segs.append(bit_to_seg(frame_off, imm8(ma)))
        icons.append((sidx, segs))

    s, st_addr, fill, outline = BATTERY
    if imm5(st_addr) != s:
        die("battery state index mismatch")
    batt_fill = bit_to_seg(imm5(fill[0]) - 0x10, imm8(fill[1]))
    batt_outline = bit_to_seg(imm5(outline[0]) - 0x10, imm8(outline[1]))

    face = {v: sorted(bit_to_seg(o, m) for o, m in bl) for v, bl in FACE_CASES.items()}

    luts = []
    for ptype, addr in LUT_SETS:
        luts.append((ptype, rd(addr, 90)))
    luts_ln = [(use, reg, rd(addr + 15 * i, 15))
               for use, addr, regs in LUT_LN for i, reg in enumerate(regs)]

    # every segment may be claimed only once
    used = {}
    for c in range(N_CELLS):
        for k in range(7):
            used.setdefault(cellmap[c * 7 + k], []).append("cell%d" % c)
    for sidx, segs in icons:
        for sg in segs:
            used.setdefault(sg, []).append("S[0x%02x]" % sidx)
    for sg in (batt_fill, batt_outline):
        used.setdefault(sg, []).append("battery")
    for sg in face[4]:
        used.setdefault(sg, []).append("face")
    dup = {k: v for k, v in used.items() if len(v) > 1}
    if dup:
        die("segment used twice: %r" % dup)
    unused = sorted(set(range(136)) - set(used))

    os.makedirs(out_dir, exist_ok=True)
    gen = ("/* GENERATED by tools/extract_tables.py from the stock LYWSD02 image\n"
           " * (firmware 1.1.2_0097). Do not edit by hand. */\n")

    c = []
    c.append(gen)
    c.append('#include "eink_tables.h"\n\n')
    c.append("/* Stock-derived copy of the hand-authored tables in eink_font.c, used ONLY by the\n"
             " * host check (make -C fw eink-check); never linked into the firmware. */\n\n")
    c.append("/* Glyph -> 7-segment mask, bit7=a bit6=b bit5=c bit4=d bit3=e bit2=f bit1=g.\n"
             " * Glyph >= 18 is rendered blank. */\n")
    names = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "blank", "L", "H", "-",
             "C", "F", "S(=5)", "t"]
    c.append("const uint8_t eink_font[EINK_N_GLYPHS] = {\n")
    for i, v in enumerate(font):
        c.append("    0x%02X, /* %2d '%s' */\n" % (v, i, names[i]))
    c.append("};\n\n")
    c.append("/* Cell -> physical segment index for segments a..g; segment k is bit\n"
             " * (0x80 >> (k & 7)) of frame[k >> 3]. */\n")
    c.append("const uint8_t eink_cell_seg[EINK_N_CELLS][7] = {\n")
    for i in range(N_CELLS):
        row = ", ".join("%3d" % x for x in cellmap[i * 7:i * 7 + 7])
        c.append("    { %s }, /* cell %2d */\n" % (row, i))
    c.append("};\n\n")
    c.append("/* On/off icons: state byte == 1 -> segment(s) lit. */\n")
    c.append("const uint8_t eink_icon_state_idx[EINK_N_ICONS] = { %s };\n"
             % ", ".join("0x%02X" % sidx for sidx, _ in icons))
    c.append("const uint8_t eink_icon_seg[EINK_N_ICONS][2] = {\n")
    for sidx, segs in icons:
        s2 = segs + [0xFF] * (2 - len(segs))
        c.append("    { %3d, %4s }, /* S[0x%02X] */\n"
                 % (s2[0], "0xFF" if s2[1] == 0xFF else "%d" % s2[1], sidx))
    c.append("};\n\n")
    c.append("/* S[0x14] battery icon: value 0 -> outline only, 1 -> outline+fill,\n"
             " * 10 -> off. Which segment is the outline is inferred (it is the one lit in the\n"
             " * stock low-battery state). */\n")
    c.append("const uint8_t eink_batt_seg_outline = %d;\n" % batt_outline)
    c.append("const uint8_t eink_batt_seg_fill = %d;\n\n" % batt_fill)
    c.append("/* S[0x1d] comfort face, values 0..4 (10 = off). */\n")
    c.append("const uint8_t eink_face_seg[5][6] = {\n")
    for v in range(5):
        row = face[v] + [0xFF] * (6 - len(face[v]))
        c.append("    { %s }, /* value %d */\n"
                 % (", ".join("0xFF" if x == 0xFF else "%4d" % x for x in row), v))
    c.append("};\n\n")
    lut_start = len(c)
    c.append("/* Waveform sets, 6 slices x 15 bytes each: slices 0..2 = set A, 3..5 = set B, which\n"
             " * the partial refresh uses too (docs/eink-controller.md, section 5). */\n")
    c.append("const uint8_t eink_lut_panel_type[EINK_N_LUT_SETS] = { %s };\n\n"
             % ", ".join(str(p) for p, _ in luts))
    c.append("const uint8_t eink_lut[EINK_N_LUT_SETS][EINK_LUT_SLICES][EINK_LUT_LEN] = {\n")
    for ptype, data in luts:
        c.append("    { /* panel type %d */\n" % ptype)
        for s_ in range(6):
            sl = data[s_ * 15:(s_ + 1) * 15]
            c.append("        { %s },\n" % ", ".join("0x%02X" % x for x in sl))
        c.append("    },\n")
    c.append("};\n\n")
    c.append("/* Panel type 1: one table per LUT register. */\n")
    c.append("const uint8_t eink_lut_ln[EINK_N_LUT_LN][EINK_LUT_LEN] = {\n")
    for use, reg, data in luts_ln:
        c.append("    { %s }, /* %s: 0x%02X */\n"
                 % (", ".join("0x%02X" % x for x in data), use, reg))
    c.append("};\n")
    c.append("\n/* segments the stock tables leave out: %s */\n"
             % ", ".join(str(x) for x in unused))

    ref = "".join(c[:lut_start])
    for n in ("eink_font[", "eink_cell_seg[", "eink_icon_", "eink_batt_seg_", "eink_face_seg["):
        ref = ref.replace("const uint8_t " + n, "const uint8_t stock_" + n)
    lut = "".join(c[:2]) + "".join(c[lut_start:])
    with open(os.path.join(out_dir, "eink_stock_ref.c"), "w") as f:
        f.write(ref)
    with open(os.path.join(out_dir, "eink_lut.c"), "w") as f:
        f.write(lut)
    print("ok: %d icons, unused segments %s" % (len(icons), unused))


if __name__ == "__main__":
    main()
