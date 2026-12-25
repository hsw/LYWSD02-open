"""Decoders for what our firmware says (host side, no Unicorn). The vendor-service values
BOOT_STATUS (6e440002, format 1 = 22 B, format 2 = 34 B; fw/app/boot_guard.h) and
DIAG (6e440004, format 1 = 12 B, format 2 = 24 B, format 3 = 28 B, format 4 = 34 B;
fw/app/app_logic.h
app_diag_encode): each format is a strict prefix of the next (only byte 0 differs). And the
BTHome v2 advertisement."""
from __future__ import annotations

import struct

BG_SF = {0x01: "active", 0x02: "armed", 0x04: "survived", 0x08: "por", 0x10: "low_vbat",
         0x20: "rollback_failed", 0x40: "other_crc_ok", 0x80: "other_crc_bad"}
BG_REASON = {0: "active", 1: "no layout", 2: "own unknown", 3: "other invalid",
             4: "counters full", 5: "counters bad", 6: "suota", 7: "rolled back"}

FFW_OP = {0: "none", 1: "erase", 2: "program", 3: "chip erase", 4: "register write",
          5: "write enable", 6: "read beyond 0x80000"}
DISP = {0: "pending", 1: "driven", 2: "skipped: panel type", 3: "skipped: no record",
        4: "none (MINIMAL)"}
APP_DISP_PENDING, APP_DISP_DRIVEN, APP_DISP_SKIP_TYPE, APP_DISP_SKIP_NOREC, APP_DISP_NONE = range(5)
BUILD = {0x01: "minimal", 0x02: "dev_debug", 0x04: "deep_pd", 0x08: "printf", 0x10: "dump",
         0x20: "recovery_test", 0x40: "eink_test", 0x80: "batt_pct"}
PROG = {0x01: "early_guard", 0x02: "db_ready", 0x04: "advertising", 0x08: "periph",
        0x10: "survived", 0x20: "stack_reset", 0x40: "guard_timer"}
# 0x20 APP_PROG_STACK_RESET: BLE stack reset seen (GAPM_SET_DEV_CONFIG complete), boot
#      timers re-armed; 0x40 APP_PROG_GUARD_TIMER: the guard timer fired (arm step ran)
RESET = {0: "unknown", 1: "power-on", 2: "watchdog/fault", 3: "software"}
# DIAG fmt 3 bytes 24..27 (fw/app/recovery_logic.h)
RC_MODE = {0: "normal", 1: "window", 2: "held", 3: "debounce", 4: "safe"}
RC_FLAGS = {0x01: "crash_rec_valid", 0x02: "safe_at_boot", 0x04: "hold_seen",
            0x08: "resumed", 0x10: "clean", 0x20: "survive_due"}
# BTHome object id -> name, format
BTHOME = {0x00: ("packet", "<B"), 0x01: ("percent", "<B"), 0x02: ("temperature", "<h"),
          0x03: ("humidity", "<H"), 0x0C: ("mv", "<H")}


def _bits(v: int, names: dict[int, str]) -> list[str]:
    return [n for b, n in names.items() if v & b]


def decode_boot_status(st: bytes) -> dict:
    """Raises ValueError on a malformed value."""
    if len(st) < 22 or st[0] not in (1, 2):
        raise ValueError(f"BOOT_STATUS: bad format/length {st.hex()}")
    d = {
        "fmt": st[0], "own_bank": st[1], "own_imageid": st[2], "other_valid": st[3],
        "other_imageid": st[4], "other_version": st[5:21].split(b"\0")[0].decode("latin-1"),
        "gesture": bool(st[21] & 1), "ever_survived": bool(st[21] & 2),
    }
    if st[0] == 2:
        if len(st) < 34:
            raise ValueError(f"BOOT_STATUS fmt 2 too short: {len(st)}")
        off1, off2 = struct.unpack_from("<II", st, 22)
        d.update(off1=off1, off2=off2, flags=st[30], flag_names=_bits(st[30], BG_SF),
                 reason=st[31], reason_name=BG_REASON.get(st[31], "?"), used=st[32],
                 streak=st[33])
    return d


def decode_diag(d: bytes) -> dict:
    if len(d) < 12 or d[0] not in (1, 2, 3, 4):
        raise ValueError(f"DIAG: bad format/length {d.hex()}")
    out = {
        "fmt": d[0], "jedec": int.from_bytes(d[1:4], "big"),
        "size": struct.unpack_from("<I", d, 4)[0], "rtc_vl": d[8], "reset": d[9],
        "reset_name": RESET.get(d[9], "?"), "batt_mv": struct.unpack_from("<H", d, 10)[0],
    }
    if d[0] >= 2:
        if len(d) < 24:
            raise ValueError(f"DIAG fmt {d[0]} too short: {len(d)}")
        last = struct.unpack_from("<I", d, 14)[0]
        out.update(refused=struct.unpack_from("<H", d, 12)[0],
                   last_addr=None if last == 0xFFFFFFFF else last, last_op=d[18],
                   last_op_name=FFW_OP.get(d[18], "?"), hw0=d[19], hw1=d[20],
                   panel_type=d[20] >> 4, display=d[21], display_name=DISP.get(d[21], "?"),
                   build=d[22], build_names=_bits(d[22], BUILD), progress=d[23],
                   progress_names=_bits(d[23], PROG))
    if d[0] >= 3:
        if len(d) < 28:
            raise ValueError(f"DIAG fmt {d[0]} too short: {len(d)}")
        out.update(mode=d[24], mode_name=RC_MODE.get(d[24], "?"), crash_count=d[25],
                   rc_flags=d[26], rc_flag_names=_bits(d[26], RC_FLAGS), crash_at_boot=d[27])
    if d[0] >= 4:
        if len(d) < 34:
            raise ValueError(f"DIAG fmt 4 too short: {len(d)}")
        # e-ink refresh waits: ended by the BUSY wake / armed, ended by the ceiling timer /
        # BUSY already high at DRF (nothing armed)
        busy_end, cap_end, not_armed = struct.unpack_from("<3H", d, 28)
        out.update(busy_end=busy_end, cap_end=cap_end, not_armed=not_armed)
    return out


def decode_bthome(adv: bytes) -> dict[str, int]:
    """The objects of a BTHome v2 advertisement that consists of its service data only, each one
    once and in the order of their ids; none if there is no advertisement."""
    if not adv:
        return {}
    if adv[0] != len(adv) - 1 or adv[1:5] != b"\x16\xd2\xfc\x40":
        raise ValueError(f"BTHome: not only service data {adv.hex()}")
    out, i, last = {}, 5, -1
    while i < len(adv):
        if adv[i] <= last:
            raise ValueError(f"BTHome: object {adv[i]:02X} after {last:02X} in {adv.hex()}")
        last = adv[i]
        name, fmt = BTHOME.get(adv[i], ("", ""))
        value = adv[i + 1:i + 1 + struct.calcsize(fmt)]
        if not name or len(value) < struct.calcsize(fmt):
            raise ValueError(f"BTHome: object {adv[i]:02X} unknown or cut off in {adv.hex()}")
        out[name], = struct.unpack(fmt, value)
        i += 1 + len(value)
    return out
