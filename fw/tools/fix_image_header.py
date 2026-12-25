#!/usr/bin/env python3
"""Make a freshly built .img fit the boot guard and SUOTA (run by `make` after mkimage).

    fix_image_header.py IMG

The boot guard counts the attempts and the good starts of an image in the header bytes
33..63 (app/boot_guard_logic.h): a cleared bit is a used mark, so a new image must have
0xFF there. mkimage of SDK 6.0.24 writes byte 33, the padding length of an encrypted image,
as 0x00. That reads as eight failed starts, and the image would be rolled back at its first
boot. This tool sets byte 33 to 0xFF, then refuses the file if any of the bytes 33..63 is
not 0xFF. Nothing else would notice: the CRC in the header covers the code only. An encrypted
image needs its byte 33, and we never build one: refused.

It writes the time stamp too, the current time in seconds (mkimage knows only minutes). The
SUOTA receiver takes an image with the version and time stamp of the one in the target bank
for the same image and refuses it, so a new image needs a new time stamp.

It also refuses an image file whose length is a multiple of 4096. The linker script adds a
word to such an image (sdk-edits/03), so this means that it no longer does. The SUOTA receiver
erases each sector just before it writes into it, and at such an end it erases the sector after
the image too; tools/ble does not upload such a file.

Exit status 0 = OK, 1 = refused, the file is unchanged. Tests: test_fix_image_header.py
"""
import struct
import sys
import time

HEADER_LEN = 64
TIME_STAMP = 28         # u32, little-endian
ENCRYPTION = 32         # flag, 0 = plain
PAD_BYTE = 33           # mkimage: encryption_pad
MARKS = range(33, 64)   # bytes the boot guard owns
SECTOR = 4096


def check(img):
    """What is wrong with the header, as text; empty = OK."""
    if len(img) <= HEADER_LEN or img[:2] != b"pQ":
        return ["not an image: no 64-byte header with the signature 'pQ' and code after it"]
    if img[ENCRYPTION]:
        return [f"header byte {ENCRYPTION} is 0x{img[ENCRYPTION]:02X}: the image is encrypted"]
    bad = [f"header byte {i} is 0x{img[i]:02X}, not 0xFF: the boot guard would read it as used marks"
           for i in MARKS if img[i] != 0xFF]
    if len(img) % SECTOR == 0:
        bad.append(f"the file has {len(img)} bytes, a multiple of {SECTOR}: a SUOTA receiver would "
                   "erase the sector after it too")
    return bad


def fix(img, now):
    """The image with the time stamp `now`, and with byte 33 set to 0xFF if it is 0."""
    if len(img) <= HEADER_LEN or img[ENCRYPTION]:
        return img              # check() refuses it
    new = bytearray(img)
    struct.pack_into("<I", new, TIME_STAMP, now)
    if new[PAD_BYTE] == 0:
        new[PAD_BYTE] = 0xFF
    return bytes(new)


def main(argv):
    if len(argv) != 2:
        sys.exit(__doc__)
    with open(argv[1], "rb") as f:
        img = f.read()
    img = fix(img, int(time.time()))
    bad = check(img)
    if bad:
        for b in bad:
            print("IMAGE HEADER: " + b, file=sys.stderr)
        return 1
    with open(argv[1], "wb") as f:
        f.write(img)
    print("image header check: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
