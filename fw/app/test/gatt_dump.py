#!/usr/bin/env python3
"""Static check of the CUSTS1 GATT database in the linked firmware.

Reads custs1_att_db (struct attm_desc_128[]) and custs1_services from the image
(.bin loaded at 0x07FC0000, symbol addresses from arm-none-eabi-nm), prints the
attribute table and checks the expected services, UUIDs and permissions.
Usage: python3 -I gatt_dump.py <elf> <bin> [--expect-dump yes|no] [--expect-einktest yes|no]
(exit 1 on a mismatch)
The MINIMAL (recovery) image has only the control service; it is recognised by the
service index table (one service). The e-ink test image (make EINK_TEST=1) adds
EINK_TEST at the end of the control service; it is recognised by its UUID.
"""
import struct
import subprocess
import sys
import uuid

BASE = 0x07FC0000
REC = 20  # attm_desc_128: uuid*, uuid_size, perm(u32), max_length(u16), length(u16), value*

PERM_BITS = [(0x7, 0, "RD"), (0x38, 3, "WR"), (0x1C0, 6, "IND"), (0xE00, 9, "NTF")]
FLAG_BITS = [(1 << 15, "WRITE_COMMAND"), (1 << 17, "WRITE_REQ"), (1 << 14, "EKS")]

DECL = {0x2800: "Primary Service", 0x2803: "Characteristic", 0x2902: "CCCD"}

X = "-7a0a-4b0c-8a1a-6ff2997da3a6"
C = "-572f-4b2f-aa76-156672495999"
RI = 1 << 15   # PERM(RI) in max_length: read indication, value not stored
# (attribute UUID, perms, value, max_length or None)
ENV = [
    ("2800", "RD", "ebe0ccb0" + X, None),
    ("2803", "RD", None, None), ("ebe0ccb7" + X, "RD WR WRITE_COMMAND WRITE_REQ", None, None),
    ("2803", "RD", None, None), ("ebe0ccc1" + X, "RD NTF", None, None),
    ("2902", "RD WR WRITE_REQ", None, None),
    ("2803", "RD", None, None), ("ebe0ccbe" + X, "RD WR WRITE_COMMAND WRITE_REQ", None, None),
    ("2803", "RD", None, None), ("ebe0ccc4" + X, "RD", None, None),
]
CTRL = [
    ("2800", "RD", "6e440001" + C, None),
    ("2803", "RD", None, None), ("6e440002" + C, "RD", None, 34),          # BOOT_STATUS
    ("2803", "RD", None, None), ("6e440003" + C, "WR WRITE_REQ", None, 8),   # CONTROL
    ("2803", "RD", None, None), ("6e440004" + C, "RD", None, 34),          # DIAG fmt 4
]
DUMP = [   # MINIMAL and DIAG_DUMP=1 builds only (no authentication)
    ("2803", "RD", None, None), ("6e440005" + C, "WR WRITE_REQ", None, 7),   # DUMP_REQ
    ("2803", "RD", None, None), ("6e440006" + C, "RD NTF", None, RI | 240),  # DUMP_DATA
    ("2902", "RD WR WRITE_REQ", None, None),
]

EINK = [   # make EINK_TEST=1 test images only
    ("2803", "RD", None, None), ("6e440007" + C, "RD WR WRITE_REQ", None, 37),  # EINK_TEST
]
EINK_UUID = "6e440007" + C


def syms(elf):
    out = subprocess.run(["arm-none-eabi-nm", "-S", elf], check=True,
                         capture_output=True, text=True).stdout
    d = {}
    for line in out.splitlines():
        p = line.split()
        if len(p) == 4:
            d[p[3]] = (int(p[0], 16), int(p[1], 16))
        elif len(p) == 3:
            d[p[2]] = (int(p[0], 16), 0)
    return d


def perm_str(perm):
    s = []
    for mask, pos, name in PERM_BITS:
        v = (perm & mask) >> pos
        if v:
            s.append(name if v == 1 else "%s=%d" % (name, v))
    for mask, name in FLAG_BITS:
        if perm & mask:
            s.append(name)
    return " ".join(s)


def uuid_str(b):
    if len(b) == 2:
        return "%04x" % struct.unpack("<H", b)[0]
    return str(uuid.UUID(bytes=bytes(reversed(b))))


def main():
    elf, binf = sys.argv[1], sys.argv[2]
    want_dump = want_eink = None
    opts = sys.argv[3:]
    if len(opts) % 2:
        print("usage: gatt_dump.py <elf> <bin> [--expect-dump yes|no] [--expect-einktest yes|no]")
        return 2
    for k, v in zip(opts[::2], opts[1::2]):
        if k == "--expect-dump":
            want_dump = v == "yes"
        elif k == "--expect-einktest":
            want_eink = v == "yes"
        else:
            print(f"unknown option {k}")
            return 2
    img = open(binf, "rb").read()
    s = syms(elf)

    def mem(addr, n):
        off = addr - BASE
        return img[off:off + n]

    db_addr, db_size = s["custs1_att_db"]
    n = db_size // REC
    svc_addr, svc_size = s["custs1_services"]
    services = list(mem(svc_addr, svc_size))
    minimal = len(services) == 2

    def att_uuid(i):
        up, usz = struct.unpack("<IB", mem(db_addr + i * REC, 5))
        return uuid_str(mem(up, usz)) if usz in (2, 16) else ""
    eink = n >= 1 and att_uuid(n - 1) == EINK_UUID
    ctrl_n = n - (0 if minimal else len(ENV)) - (len(EINK) if eink else 0)
    dump = ctrl_n == len(CTRL) + len(DUMP)
    expected = (CTRL if minimal else ENV + CTRL) + (DUMP if dump else []) + (EINK if eink else [])
    print("custs1_att_db @0x%08x, %d attributes; service start indexes %s (%s image, DUMP %s, "
          "EINK_TEST %s)" % (db_addr, n, services, "MINIMAL" if minimal else "FULL",
                             "yes" if dump else "no", "yes" if eink else "no"))
    if minimal and eink:
        print("MISMATCH: the MINIMAL image must not carry EINK_TEST")
        ok_eink = False
    else:
        ok_eink = True
    if minimal and not dump:
        print("MISMATCH: the MINIMAL image must carry DUMP")
        ok_dump = False
    else:
        ok_dump = True
    ok = n == len(expected) and ok_dump and ok_eink
    for i in range(n):
        up, usz, perm, maxlen, length, vp = struct.unpack("<IB3xIHHI", mem(db_addr + i * REC, REC))
        svc_row = i in services[:-1]
        # A service row's uuid_size is the length of the SERVICE UUID (the value):
        # attm_svc_create_db_128() sets SVC_UUID_LEN from it; its uuid pointer is the
        # 16-bit 0x2800 declaration either way.
        u = uuid_str(mem(up, 2 if svc_row else usz))
        val = ""
        if vp and length:
            raw = mem(vp, length)
            val = uuid_str(raw) if length in (2, 16) and u == "2800" else raw.hex()
        name = DECL.get(int(u, 16), "") if len(u) == 4 else ""
        print("%2d  %-36s %-15s perm=%-30s max=%-3d len=%-3d usz=%-2d %s"
              % (i, u, name, perm_str(perm), maxlen, length, usz, val))
        if i < len(expected):
            eu, eperm, evalue, emax = expected[i]
            if (u != eu or perm_str(perm) != eperm or (evalue and val != evalue) or
                    (emax is not None and maxlen != emax)):
                print("    MISMATCH: expected %s %s %s max=%s" % (eu, eperm, evalue or "", emax))
                ok = False
            if eu == "2800":
                # the published service UUID = the first uuid_size bytes of the value:
                # a 128-bit service needs uuid_size 16 and a 16-byte value
                want_len = len(evalue.replace("-", "")) // 2 if evalue else 2
                if not svc_row or usz != want_len or length != want_len:
                    print("    MISMATCH: service row uuid_size %d, value length %d, expected "
                          "%d/%d (the stack would publish %s)"
                          % (usz, length, want_len, want_len,
                             uuid_str(raw[:usz]) if vp and length >= usz and usz in (2, 16)
                             else "?"))
                    ok = False
    if want_dump is not None and want_dump != dump:
        print("MISMATCH: DUMP %s, expected %s" % (dump, want_dump))
        ok = False
    if want_eink is not None and want_eink != eink:
        print("MISMATCH: EINK_TEST %s, expected %s" % (eink, want_eink))
        ok = False
    want = [0, n] if minimal else [0, len(ENV), n]
    if services != want:
        print("MISMATCH: service index table")
        ok = False
    print("GATT database check: %s" % ("OK" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
