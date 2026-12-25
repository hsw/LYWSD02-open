#!/usr/bin/env python3
"""Write the hand-made seed / regression inputs into fw/qa/fuzz/seeds/<harness>/.

The byte layouts follow the harness readers (fuzz/*.c). Re-run after changing a
harness input format:  python3 -I fw/qa/tools/make_seeds.py
"""
import os
import struct
import sys

SEEDS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fuzz", "seeds")


def u16(v):
    return struct.pack("<H", v & 0xFFFF)


def u32(v):
    return struct.pack("<I", v & 0xFFFFFFFF)


def write(h, name, data):
    d = os.path.join(SEEDS, h)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)


# ---- boot_guard: ph[12] + hdr0[64] + hdr1[64] + probes + own sel + boots + ctl...
def img_hdr(valid=True, imageid=1, size=0x11000, enc=0, used=0, survived=None):
    h = bytearray(b"\xff" * 64)
    h[0:2] = b"pQ"
    h[2] = 0xAA if valid else 0x00
    h[3] = imageid
    h[4:8] = u32(size)
    h[8:12] = u32(0x12345678)
    h[12:28] = b"0.1.0".ljust(16, b"\0")
    h[32] = enc
    survived = range(used) if survived is None else survived
    for i in range(used):
        h[33 + i // 8] &= ~(1 << (i % 8)) & 0xFF
    for i in survived:
        h[48 + i // 8] &= ~(1 << (i % 8)) & 0xFF
    return bytes(h)


def ph(o1, o2):
    return b"pR\x00\x00" + u32(o1) + u32(o2)


def boot_guard():
    tail = bytes([0]) + bytes([0]) + bytes([6]) + bytes([0, 1, 0, 2, 0, 0])
    write("boot_guard", "fresh", ph(0x8000, 0x20000) + img_hdr(imageid=1) + img_hdr(imageid=0xFF) + tail)
    write("boot_guard", "two_failed", ph(0x8000, 0x20000) + img_hdr(used=4, survived=[0, 1]) +
          img_hdr(imageid=0) + tail)
    write("boot_guard", "rollback_due", ph(0x8000, 0x20000) + img_hdr(used=5, survived=[0, 1]) +
          img_hdr(imageid=0) + tail)
    write("boot_guard", "other_encrypted", ph(0x20000, 0x8000) + img_hdr(used=5, survived=[]) +
          img_hdr(enc=1) + tail)
    write("boot_guard", "full", ph(0x8000, 0x20000) + img_hdr(used=120) + img_hdr() + tail)
    write("boot_guard", "bad_counter", ph(0x8000, 0x20000) + img_hdr(used=3, survived=[5]) + img_hdr() + tail)
    write("boot_guard", "bank_in_protected", ph(0x37000, 0x8000) + img_hdr() + img_hdr() + tail)


# ---- gatt_write: mtu16, ready, n + {sel, [off16], len, bytes}...
# sel: att (5 bits) | 0x10 conn tick | 0x20 offset follows | 0x40 can_rollback (CMD) /
#      0x80 rollback fails (CMD), the RTC refuses (TIME, UNITS) and, after the write, a
#      DUMP_DATA read + ntf confirm
def w(att, data, off=None, flags=0):
    sel = att | flags | (0x20 if off is not None else 0)
    return bytes([sel]) + (u16(off) if off is not None else b"") + bytes([len(data)]) + data


ENV_TIME, ENV_UNITS, CTRL_CMD = 2, 7, 14
DUMP_REQ, DUMP_NTF_CFG = 18, 21


def gpre(mtu=247, ready=True):
    return u16(mtu) + bytes([1 if ready else 0])


def dump_req(region, off, length):
    return bytes([region]) + u32(off) + u16(length)


def gatt():
    t = u32(1766000000)
    write("gatt_write", "time5", gpre() + bytes([2]) + w(ENV_TIME, t + bytes([2])) + w(ENV_TIME, t))
    write("gatt_write", "time_not_ready", gpre(ready=False) + bytes([1]) + w(ENV_TIME, t))
    bad_len = (w(ENV_TIME, b"") + w(ENV_TIME, t[:3]) + w(ENV_TIME, t + bytes([2, 0])) +
               w(ENV_UNITS, b"") + w(ENV_UNITS, b"\x01\x00"))
    write("gatt_write", "bad_length", gpre() + bytes([5]) + bad_len)
    write("gatt_write", "bad_length_not_ready", gpre(ready=False) + bytes([5]) + bad_len)
    write("gatt_write", "bad_value", gpre() + bytes([3]) + w(ENV_TIME, u32(0)) +
          w(ENV_TIME, t + bytes([15])) + w(ENV_UNITS, b"\x02"))
    write("gatt_write", "units", gpre() + bytes([3]) + w(ENV_UNITS, b"\x01") +
          w(ENV_UNITS, b"\xff") + w(ENV_UNITS, b"\x00"))
    write("gatt_write", "rtc_refuses", gpre() + bytes([4]) +
          w(ENV_TIME, t + bytes([2]), flags=0x80) + w(ENV_UNITS, b"\x01", flags=0x80) +
          w(ENV_TIME, t + bytes([2])) + w(ENV_UNITS, b"\x01"))
    write("gatt_write", "rollback", gpre() + bytes([1]) + w(CTRL_CMD, b"ROLLBACK", flags=0x40))
    write("gatt_write", "rollback_denied", gpre() + bytes([1]) + w(CTRL_CMD, b"ROLLBACK"))
    write("gatt_write", "reboot", gpre() + bytes([1]) + w(CTRL_CMD, b"REBOOT"))
    write("gatt_write", "offset", gpre() + bytes([1]) + w(ENV_TIME, t, off=1))
    write("gatt_write", "dump_read", gpre(23) + bytes([2]) +
          w(DUMP_REQ, dump_req(0, 0x49000, 300), flags=0x80) + w(DUMP_REQ, dump_req(1, 0, 9), flags=0x80))
    write("gatt_write", "dump_ntf", gpre(517) + bytes([3]) + w(DUMP_NTF_CFG, b"\x01\x00") +
          w(DUMP_REQ, dump_req(0, 0x7FF00, 0x100), flags=0x80) +
          w(DUMP_REQ, dump_req(3, 0, 120), flags=0x80))
    write("gatt_write", "dump_range", gpre(185) + bytes([2]) +
          w(DUMP_REQ, dump_req(0, 0xFFFFFF00, 0x200), flags=0x80) +
          w(DUMP_REQ, dump_req(2, 0xFFFF, 2), flags=0x80))


def bthome():
    write("bthome", "full", bytes([1]) + u16(2345) + u16(4567) + bytes([1]) + u16(2950) +
          bytes([87, 7, 26]) + bytes([5, 3, 1, 0, 2, 0, 1, 0, 3, 0, 0]))
    write("bthome", "extreme", bytes([1]) + u16(0x8000) + u16(0xFFFF) + bytes([1]) + u16(0xFFFF) +
          bytes([255, 255, 39]))


def eink():
    write("eink", "clock", bytes([1, 12, 34, 1]) + u16(235) + bytes([0, 1, 45, 1, 0, 1]))
    write("eink", "neg_f", bytes([1, 23, 59, 1]) + u16(-123) + bytes([1, 1, 100, 3, 1, 1]))
    write("eink", "hot_f", bytes([1, 0, 0, 1]) + u16(940) + bytes([1, 1, 5, 3, 1, 0]))


# ---- suota_rx_guard, suota_rx_fw: sel, [flags per bank (+imageid)], own, code_size u32, seed, block u16, ops
def suota_prefix(own=1, code=5000, block_v=240 - 64, layout=0, seed=7):
    return (bytes([layout]) + bytes([3, 1]) + bytes([3, 0]) + bytes([own]) + u32(code - 1) +
            bytes([seed]) + u16(block_v))


START1 = bytes([1, 1])            # MEM_DEV = 0x13000001
GPIO = bytes([2])                 # GPIO_MAP = 0x05060300
REST = bytes([7, 20])             # upload the rest, 20-byte chunks
END = bytes([8, 0])               # MEM_DEV = 0xFE000000
REBOOT = bytes([8, 1])            # MEM_DEV = 0xFD000000
NEW_IMAGE = bytes([9]) + u32(2999)


def suota():
    seeds = {
        "ok_upload": suota_prefix() + START1 + GPIO + REST + END,       # a normal upload
        "bad_bank": suota_prefix() + bytes([0]) + u32(0x13000003) + END,
        "no_data": suota_prefix() + START1 + END,
        "short_last_block": suota_prefix(code=4032, block_v=256 - 64) + START1 + GPIO + REST + END,
        "aligned_end": suota_prefix(code=4032) + START1 + GPIO + REST + END,
        # a complete upload, then everything a second one needs: the receiver is locked
        "after_complete": suota_prefix() + START1 + GPIO + REST + END + NEW_IMAGE + START1 + GPIO +
                          REST + END + REBOOT,
        # the pins change between the last block and IMG_END
        "pins_at_end": suota_prefix() + START1 + GPIO + REST + bytes([132]) + u32(0x05060301) + END,
        "encrypted": suota_prefix(seed=0xE1) + START1 + GPIO + REST + END,     # flag 0xE1 in the header
    }
    for name, data in seeds.items():
        write("suota_rx_guard", name, data)
        write("suota_rx_fw", name, data)


def main():
    boot_guard()
    gatt()
    bthome()
    eink()
    suota()
    print(f"seeds written to {os.path.normpath(SEEDS)}")


if __name__ == "__main__":
    sys.exit(main())
