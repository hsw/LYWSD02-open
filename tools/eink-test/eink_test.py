#!/usr/bin/env python3
"""Host tool for the e-ink test image (fw: make EINK_TEST=1, version x.y.z-einktest).

Writes raw e-ink jobs to the EINK_TEST characteristic 6e440007 and reads its status.
Format (fw/app/app_logic.h, docs/behaviour.md "e-ink test image"):
    [0] mode   1 partial, 2 full (stock two-pass), 3 clear, 4 read, 5 select
    [1] flags  bit0 NO_RESET, bit1 NO_PON, bit2 PLANE2 (partial); bit3 RELEASE,
               bit4 DEEP_SLEEP (DSLP 07 A5 after the final POF), bit5 SAMPLE (P0_7 from
               DRF to POF), bit6 SAMPLE_FLG (also read FLG 0x71), bit7 FLG_DUMMY (any mode)
    [2] pad    partial: 18th byte of each plane (stock 0xFF); full/clear: 0xFF
    [3..19]    17-byte frame, segment k = bit 0x80 >> (k & 7) of byte k >> 3, 1 = on
    [20..36]   17-byte plane-2 frame (partial with PLANE2 only)
    read:      [4, rflags (bit0 dummy bit, bit1 9-bit words), cmd, n 1..8]
    select:    [5, page]: the read value shows the status (0) or sample page 1..3

Commands (see README.md for the experiment procedures):
    frame  --segs 12,40,41 [--partial|--full|--clear] [--no-reset] [--no-pon]
           [--pad 00] [--plane2 <34 hex digits> | --plane2-segs ..] [--release]
           [--deep-sleep]
    walk   --start N --batch 8 --delay S [--end 136] [--partial] [--no-label] [--step]
           [--deep-sleep]
    toggle --seg N (--reset|--no-reset) [--pad ..] [--plane2-prev] [--release]
           [--no-pon] [--cycles 2] [--no-base] [--delay S] [--step] [--deep-sleep]
    read   --cmd 70 --n 2 [--dummy-bit] [--nine-bit]
    probe  [--n 4] [--no-init]      every read-list opcode in every framing, as a table
    status
frame / walk / toggle also take --sample [--sample-flg [--flg-dummy]]: P0_7 (and FLG)
every 50 ms from DRF to POF, printed as a timeline after each job.
Every command takes --dry-run (print the bytes, no Bluetooth) and --address / --name.

Variants of the partial update (a test partial writes 1C only when asked):
    --no-reset (pins kept driven)  = stock's minute update (no RST pulse after boot)
    --reset --plane2-prev          = our production firmware (one RST pulse per update,
                                     1C = the frame on the panel before 18, pins kept
                                     driven)
    --reset --release              = old production, before the 1C fix (OFF transitions
                                     are lost: docs/eink-controller.md section 6)
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time

UUID_BASE = "-572f-4b2f-aa76-156672495999"
EINK_UUID = "6e440007" + UUID_BASE
DIAG_UUID = "6e440004" + UUID_BASE
DEFAULT_NAME = "LYWSD02-open"

FRAME_LEN = 17
SEGMENTS = 136
PARTIAL, FULL, CLEAR, READ, SELECT = 1, 2, 3, 4, 5
MODE_NAME = {PARTIAL: "partial", FULL: "full", CLEAR: "clear", READ: "read", SELECT: "select"}
NO_RESET, NO_PON, PLANE2, RELEASE, DEEP_SLEEP = 0x01, 0x02, 0x04, 0x08, 0x10
SAMPLE, SAMPLE_FLG, FLG_DUMMY = 0x20, 0x40, 0x80
ALL_FLAGS = 0xFF
SAMPLE_FLAGS = SAMPLE | SAMPLE_FLG | FLG_DUMMY
FULL_FLAGS = RELEASE | DEEP_SLEEP | SAMPLE_FLAGS     # what full / clear accept
FLAG_NAME = {NO_RESET: "no_reset", NO_PON: "no_pon", PLANE2: "plane2", RELEASE: "release",
             DEEP_SLEEP: "deep_sleep", SAMPLE: "sample", SAMPLE_FLG: "sample_flg",
             FLG_DUMMY: "flg_dummy"}
R_DUMMY, R_NINE = 0x01, 0x02
READ_MAX = 8
FRAMINGS = ((0, "plain"), (R_DUMMY, "dummy bit"), (R_NINE, "9-bit words"))
# The firmware's read list (fw/app/app_logic.c app_eink_read_cmd_ok): opcodes that are reads
# in a known controller family. Nothing else is ever sent by a read.
READ_LIST = (
    (0x70, "REV", "UC81xx", "revision (LUT / chip version)"),
    (0x71, "FLG", "UC81xx", "status flags (bit0 often BUSY_N)"),
    (0x40, "TSC", "UC81xx", "temperature sensor value"),
    (0x2D, "display option", "SSD16xx", "OTP display option; may be undefined on this controller"),
    (0x2E, "user ID", "SSD16xx", "10-byte user ID; may be undefined on this controller"),
    (0x2F, "status", "SSD16xx", "status bits; may be undefined on this controller"),
)
READ_CMDS = {c for c, *_ in READ_LIST}
SAMPLE_MS = 50
EV_PER_PAGE, PAGES = 8, 3         # 24 events (fw APP_EINK_EV_MAX)
REFRESH_WAIT_MS = {PARTIAL: 2500, FULL: 4100, CLEAR: 4100}   # DRF -> POF per pass

ATT_BUSY, ATT_NOT_READY = 0x82, 0x83
ATT_TEXT = {0x0D: "invalid length", 0x80: "bad parameters", ATT_BUSY: "busy",
            ATT_NOT_READY: "not ready (recovery window / held / safe mode, or panel not driven)"}
STATE_NAME = {0: "no test job yet (clock face running)", 1: "job running",
              2: "idle (clock face suspended until reset)"}
RESULT_NAME = {0: "none", 1: "done", 2: "rejected: busy", 3: "rejected: bad request",
               4: "rejected: not ready", 5: "aborted (no kernel timer)", 6: "running",
               7: "rejected: panel in deep sleep, the job needs a reset (drop --no-reset; "
                  "a read needs a job with a reset first)",
               8: "rejected: read before a test job drove the pins (run a job without "
                  "--release first, e.g. frame --clear)"}
RES_REJ_DSLP, RES_REJ_PANEL = 7, 8
DIAG_BUILD_EINK_TEST = 0x40

# Job duration on the device (driver timers), for timeouts and dry-run plans.
JOB_S = {PARTIAL: 2.7, FULL: 8.6, CLEAR: 8.6, READ: 0.0, SELECT: 0.0}

# Label cells for walk (fw/drivers/eink/eink_font.c), segment lines for a..g: the clock
# digits (cells 0-3), the humidity digits (cells 8, 9), the temperature digits (10-12).
CELL_SEG = {
    0: (112, 99, 88, 106, 125, 126, 114),
    1: (109, 97, 77, 83, 84, 98, 82),
    2: (110, 95, 74, 43, 78, 96, 80),
    3: (111, 93, 63, 44, 73, 94, 81),
    8: (70, 66, 65, 68, 75, 76, 72),
    9: (52, 49, 48, 55, 58, 59, 50),
    10: (37, 36, 11, 10, 9, 38, 25),
    11: (34, 33, 14, 13, 12, 35, 22),
    12: (28, 26, 18, 17, 16, 32, 23),
}
# label positions, tried in order: (cells for the batch start, cell for the frame kind)
LABELS = (((0, 1, 2, 3), 9),        # clock "0040", humidity units = kind
          ((10, 11, 12), 8))        # temperature "040", humidity tens = kind
# 7-segment glyphs, bit 6 = a ... bit 0 = g
DIGIT = {0: 0b1111110, 1: 0b0110000, 2: 0b1101101, 3: 0b1111001, 4: 0b0110011,
         5: 0b1011011, 6: 0b1011111, 7: 0b1110000, 8: 0b1111111, 9: 0b1111011}


# ---- encoding (pure) -------------------------------------------------------------------

def parse_segs(text: str) -> list[int]:
    """'12,40,41' or '0-7,20' -> sorted unique segment indices."""
    out: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = (int(x, 0) for x in part.split("-", 1))
            if a > b:
                raise ValueError(f"bad range {part}")
            out.update(range(a, b + 1))
        else:
            out.add(int(part, 0))
    bad = [s for s in out if not 0 <= s < SEGMENTS]
    if bad:
        raise ValueError(f"segment out of range 0..{SEGMENTS - 1}: {bad}")
    return sorted(out)


def frame_from_segs(segs) -> bytes:
    f = bytearray(FRAME_LEN)
    for s in segs:
        if not 0 <= s < SEGMENTS:
            raise ValueError(f"segment {s} out of range")
        f[s >> 3] |= 0x80 >> (s & 7)
    return bytes(f)


def segs_from_frame(f: bytes) -> list[int]:
    return [k for k in range(SEGMENTS) if f[k >> 3] & (0x80 >> (k & 7))]


def parse_hex_frame(text: str) -> bytes:
    h = re.sub(r"[\s:]", "", text)
    b = bytes.fromhex(h)
    if len(b) != FRAME_LEN:
        raise ValueError(f"a frame is {FRAME_LEN} bytes ({2 * FRAME_LEN} hex digits), got {len(b)}")
    return b


def encode_job(mode: int, flags: int = 0, pad: int = 0xFF, frame: bytes = bytes(FRAME_LEN),
               plane2: bytes | None = None) -> bytes:
    """The EINK_TEST write value; raises ValueError for what the firmware would refuse."""
    if mode not in (PARTIAL, FULL, CLEAR):
        raise ValueError(f"bad mode {mode}")
    if flags & ~ALL_FLAGS:
        raise ValueError(f"bad flags {flags:#x}")
    if flags & SAMPLE_FLG and not flags & SAMPLE:
        raise ValueError("--sample-flg needs --sample")
    if flags & FLG_DUMMY and not flags & SAMPLE_FLG:
        raise ValueError("--flg-dummy needs --sample-flg")
    if not 0 <= pad <= 0xFF:
        raise ValueError("pad is one byte")
    if mode != PARTIAL:
        if flags & ~FULL_FLAGS:
            raise ValueError("no-reset / no-pon / plane2 apply to partial updates only")
        if pad != 0xFF:
            raise ValueError("the pad byte applies to partial updates only (full/clear use stock pads)")
        if plane2 is not None:
            raise ValueError("plane2 applies to partial updates only")
    if mode == CLEAR:
        return bytes([mode, flags, pad])
    if len(frame) != FRAME_LEN:
        raise ValueError(f"frame must be {FRAME_LEN} bytes")
    if plane2 is not None:
        if len(plane2) != FRAME_LEN:
            raise ValueError(f"plane2 must be {FRAME_LEN} bytes")
        flags |= PLANE2
    elif flags & PLANE2:
        raise ValueError("PLANE2 flag without a plane-2 frame")
    return bytes([mode, flags, pad]) + frame + (plane2 if plane2 is not None else b"")


def encode_read(cmd: int, n: int, rflags: int = 0) -> bytes:
    if cmd not in READ_CMDS:
        raise ValueError(f"opcode {cmd:#04x} is not on the read list "
                         f"({', '.join(f'{c:02X}' for c in sorted(READ_CMDS))})")
    if not 1 <= n <= READ_MAX:
        raise ValueError(f"n must be 1..{READ_MAX}")
    if rflags & ~(R_DUMMY | R_NINE):
        raise ValueError(f"bad read flags {rflags:#x}")
    return bytes([READ, rflags, cmd, n])


def encode_select(page: int) -> bytes:
    if not 0 <= page <= PAGES:
        raise ValueError(f"page 0..{PAGES}")
    return bytes([SELECT, page])


def framing_name(rflags: int) -> str:
    return {0: "plain", R_DUMMY: "dummy bit", R_NINE: "9-bit words",
            R_DUMMY | R_NINE: "dummy bit + 9-bit words"}[rflags & 3]


def describe_job(v: bytes) -> str:
    if v[0] == READ:
        return f"read cmd={v[2]:02X} n={v[3]} framing={framing_name(v[1])}"
    if v[0] == SELECT:
        return f"select page {v[1]}"
    mode, flags, pad = v[0], v[1], v[2]
    fl = ",".join(n for b, n in FLAG_NAME.items() if flags & b) or "-"
    s = f"{MODE_NAME.get(mode, mode)} flags={fl} pad={pad:02X}"
    if len(v) >= 20:
        segs = segs_from_frame(v[3:20])
        s += f" frame segs={segs if len(segs) <= 24 else str(len(segs)) + ' segs'}"
    if len(v) == 37:
        s += f" plane2 segs={segs_from_frame(v[20:37])}"
    return s


STATUS_LEN = {1: 9, 2: 10, 3: 25}


def decode_status(st: bytes) -> dict:
    """Format 3 (25 bytes, current), 2 (10 bytes, deep-sleep option) or 1 (9 bytes)."""
    if not st or st[0] not in STATUS_LEN or len(st) < STATUS_LEN[st[0]]:
        raise ValueError(f"unknown EINK_TEST status {st.hex()}")
    f = st[0]
    d = {"format": f, "state": st[1], "state_name": STATE_NAME.get(st[1], "?"),
         "result": st[2], "result_name": RESULT_NAME.get(st[2], "?"), "accepted": st[3],
         "completed": st[4], "rejected": st[5], "mode": st[6], "flags": st[7], "pad": st[8],
         "panel_dslp": bool(st[9] & 1) if f >= 2 else None,
         "pins_driven": bool(st[9] & 2) if f >= 3 else None,
         "read": None, "ev_count": None, "smp_flags": None, "smp_taken": None}
    if f >= 3:
        d["read"] = {"cmd": st[10], "rflags": st[11], "n": st[12],
                     "data": bytes(st[13:13 + min(st[12], READ_MAX)])}
        d["ev_count"], d["smp_flags"] = st[21], st[22]
        d["smp_taken"] = st[23] | st[24] << 8
    return d


def decode_page(v: bytes, page: int) -> tuple[int, list[tuple[int, int, int]]]:
    """A sample page: (events stored in all, [(t_ms, info, flg)] on this page)."""
    if len(v) < 2 + 4 * EV_PER_PAGE or v[0] != 0x10 + page:
        raise ValueError(f"not sample page {page}: {v.hex()}")
    count = v[1]
    out = []
    for i in range(EV_PER_PAGE):
        if (page - 1) * EV_PER_PAGE + i >= count:
            break
        o = v[2 + 4 * i: 6 + 4 * i]
        out.append((o[0] | o[1] << 8, o[2], o[3]))
    return count, out


def format_timeline(events, taken: int, smp_flags: int, mode: int) -> list[str]:
    """Sample events as text; t is ms since the pass's DRF (fixed waits for comparison)."""
    wait = REFRESH_WAIT_MS.get(mode)
    notes = [n for b, n in ((1, "event buffer FULL, later changes lost"),
                            (2, "no free timer, sampling cut short")) if smp_flags & b]
    lines = [f"samples: {taken} taken every {SAMPLE_MS} ms, {len(events)} events"
             + (f"; fixed DRF->POF wait {wait} ms per pass" if wait else "")
             + ("; " + "; ".join(notes) if notes else "")]
    for t, info, flg in events:
        tag = " ".join(x for b, x in ((4, "first (at DRF)"), (8, "last (before POF)"))
                       if info & b)
        lines.append(f"  pass {2 if info & 0x10 else 1}  t={t:5d} ms  P0_7={info & 1}"
                     + (f"  FLG={flg:02X}" if info & 2 else "") + (f"  {tag}" if tag else ""))
    return lines


def job_resets(v: bytes) -> bool:
    """The job pulses RST first (full, clear, a partial without NO_RESET)."""
    return v[0] in (FULL, CLEAR) or (v[0] == PARTIAL and not v[1] & NO_RESET)


def label_segs(number: int, kind: int, pos: int = 0) -> list[int]:
    """Label position pos (LABELS): number with leading zeros on its digit cells, the frame
    kind on its own cell."""
    cells, kcell = LABELS[pos]
    out: list[int] = []
    digits = [(number // 10 ** p) % 10 for p in range(len(cells) - 1, -1, -1)]
    for cell, d in zip(cells, digits):
        out += [CELL_SEG[cell][i] for i in range(7) if DIGIT[d] & (0x40 >> i)]
    out += [CELL_SEG[kcell][i] for i in range(7) if DIGIT[kind % 10] & (0x40 >> i)]
    return out


def all_label_segs(pos: int) -> set[int]:
    cells, kcell = LABELS[pos]
    return {s for c in (*cells, kcell) for s in CELL_SEG[c]}


def walk_frames(start: int, batch: int, end: int = SEGMENTS, label: bool = True):
    """Yield (batch_start, kind, test_segs, all_segs, label_shown): per batch one frame with
    every segment of the batch lit (kind 0), then for each bit j of the offset in the batch a
    frame with the segments whose offset has bit j set (kind j + 1). A segment's offset is
    read from the photos as the bits of the frames it is lit in; offset 0 is lit only in
    kind 0. The label shows the batch start and the kind: on the clock digits + humidity
    units digit, or, if any of those cells' segments is in the batch, on the temperature
    digits + humidity tens digit; none if both overlap (label_shown = 0, else 1 or 2)."""
    if batch < 1:
        raise ValueError("batch >= 1")
    if not 0 <= start < end <= SEGMENTS:
        raise ValueError("need 0 <= start < end <= 136")
    nbits = (batch - 1).bit_length()
    for b0 in range(start, end, batch):
        segs = list(range(b0, min(b0 + batch, end)))
        kinds = [(0, segs)] + [(j + 1, [s for s in segs if ((s - b0) >> j) & 1])
                               for j in range(nbits)]
        pos = next((i for i in range(len(LABELS)) if not all_label_segs(i) & set(segs)),
                   None) if label else None
        for kind, ts in kinds:
            lab = label_segs(b0, kind, pos) if pos is not None else []
            yield b0, kind, ts, sorted(set(ts) | set(lab)), 0 if pos is None else pos + 1


# ---- device I/O --------------------------------------------------------------------------

class DryRun:
    def __init__(self):
        self.t = 0.0
        self.n = 0
        self.dslp = False       # firmware model: panel in deep sleep after DEEP_SLEEP
        self.driven = False     # firmware model: pins driven by a test job (reads allowed)

    async def write_job(self, v: bytes, wait: bool = True) -> bool:
        self.n += 1
        print(f"[{self.t:7.1f} s] write #{self.n} {EINK_UUID[:8]} ({len(v)} B): {v.hex()}")
        print(f"            {describe_job(v)}")
        if v[0] == SELECT:
            return True
        if self.dslp and not job_resets(v):
            print("            the firmware would refuse this (ATT 0x80, result 7): "
                  "panel in deep sleep after DSLP, only a job with a reset wakes it")
            return False
        if v[0] == READ:
            if not self.driven:
                print("            the firmware would refuse this (ATT 0x80, result 8): "
                      "no test job has driven the pins yet")
                return False
            return True
        if job_resets(v):
            self.dslp = False
        if v[1] & DEEP_SLEEP:
            self.dslp = True
        self.driven = not v[1] & RELEASE
        if wait:
            self.t += JOB_S[v[0]]
        return True

    async def panel_state(self) -> tuple[bool, bool]:
        return self.driven, self.dslp

    async def read(self, cmd: int, n: int, rflags: int) -> bytes | None:
        await self.write_job(encode_read(cmd, n, rflags))
        return None

    async def samples(self, mode: int):
        print(f"[{self.t:7.1f} s] then select pages 1..k, read each, select 0 "
              "(dry run: no timeline)")

    async def pause(self, s: float, why: str):
        if s > 0:
            print(f"[{self.t:7.1f} s] pause {s:g} s ({why})")
            self.t += s

    async def step(self, why: str):
        print(f"[{self.t:7.1f} s] wait for Enter ({why})")

    async def status(self):
        print("dry run: no status read")


class Device:
    def __init__(self, client):
        self.c = client

    @classmethod
    async def open(cls, args):
        from bleak import BleakClient, BleakScanner   # only needed without --dry-run
        if args.address:
            target = args.address
        else:
            print(f"scanning for '{args.name}' ({args.scan_timeout:g} s) ...")
            dev = await BleakScanner.find_device_by_name(args.name, timeout=args.scan_timeout)
            if dev is None:
                raise SystemExit(f"'{args.name}' not found; give --address")
            target = dev
        client = BleakClient(target, timeout=30.0)
        await client.connect()
        d = cls(client)
        await d.check()
        return d

    async def close(self):
        await self.c.disconnect()

    async def check(self):
        diag = bytes(await self.c.read_gatt_char(DIAG_UUID))
        if len(diag) < 23 or not diag[22] & DIAG_BUILD_EINK_TEST:
            raise SystemExit(f"not an EINK_TEST image (DIAG byte 22 = "
                             f"{diag[22]:#04x}): refusing" if len(diag) > 22 else
                             f"short DIAG {diag.hex()}: refusing")
        if self.c.services.get_characteristic(EINK_UUID) is None:
            raise SystemExit("EINK_TEST characteristic 6e440007 not found: refusing")
        mtu = getattr(self.c, "mtu_size", 23)
        if mtu < 37 + 3:
            raise SystemExit(f"ATT MTU {mtu} < 40: a 37-byte job does not fit one write")
        print(f"connected; EINK_TEST image (DIAG build {diag[22]:#04x}), MTU {mtu}")

    async def read_status(self) -> dict:
        return decode_status(bytes(await self.c.read_gatt_char(EINK_UUID)))

    async def panel_state(self) -> tuple[bool, bool]:
        st = await self.read_status()
        return bool(st["pins_driven"]), bool(st["panel_dslp"])

    async def read(self, cmd: int, n: int, rflags: int) -> bytes:
        await self.write_job(encode_read(cmd, n, rflags))
        st = await self.read_status()
        r = st["read"]
        if r is None or (r["cmd"], r["rflags"], r["n"]) != (cmd, rflags, n):
            raise SystemExit(f"unexpected read result {r}")
        return r["data"]

    async def samples(self, mode: int):
        st = await self.read_status()
        events = []
        count = st["ev_count"] or 0
        try:
            for page in range(1, (count + EV_PER_PAGE - 1) // EV_PER_PAGE + 1):
                await self.c.write_gatt_char(EINK_UUID, encode_select(page), response=True)
                _, ev = decode_page(bytes(await self.c.read_gatt_char(EINK_UUID)), page)
                events += ev
        finally:
            await self.c.write_gatt_char(EINK_UUID, encode_select(0), response=True)
        for line in format_timeline(events, st["smp_taken"], st["smp_flags"], mode):
            print(line)

    async def status(self):
        st = await self.read_status()
        print(f"status: {st['state_name']}; last result {st['result_name']}; accepted "
              f"{st['accepted']}, completed {st['completed']}, rejected {st['rejected']}; last "
              f"job {MODE_NAME.get(st['mode'], st['mode'])} flags {st['flags']:#04x} pad {st['pad']:02X}"
              + {True: "; panel in DEEP SLEEP (next job needs a reset)", False: "; panel awake",
                 None: ""}[st["panel_dslp"]]
              + {True: "; pins driven (reads allowed)", False: "; pins not driven by a test "
                 "job (reads refused)", None: ""}[st["pins_driven"]])
        r = st["read"]
        if r and r["n"]:
            print(f"last read: cmd {r['cmd']:02X} ({framing_name(r['rflags'])}) -> "
                  f"{r['data'].hex(' ')}")

    async def write_job(self, v: bytes, wait: bool = True, busy_timeout: float = 15.0):
        print(f"write ({len(v)} B): {v.hex()}  [{describe_job(v)}]")
        t0 = time.monotonic()
        before = await self.read_status()
        while True:
            try:
                await self.c.write_gatt_char(EINK_UUID, v, response=True)
                break
            except Exception as ex:            # bleak raises backend-specific errors
                code = att_code(str(ex))
                if code == ATT_BUSY and time.monotonic() - t0 < busy_timeout:
                    await asyncio.sleep(1.0)
                    continue
                if code == 0x80:
                    res = (await self.read_status())["result"]
                    if res in (RES_REJ_DSLP, RES_REJ_PANEL):
                        raise SystemExit("write refused: " + RESULT_NAME[res])
                raise SystemExit(f"write refused: ATT {code:#04x} "
                                 f"{ATT_TEXT.get(code, '')} ({ex})" if code is not None
                                 else f"write failed: {ex}")
        if v[0] == SELECT:
            return
        if v[0] == READ:                        # done inside the write
            st = await self.read_status()
            if st["accepted"] == before["accepted"] or st["result"] != 1:
                raise SystemExit(f"read not done: {st['result_name']}")
            return
        if not wait:
            return
        deadline = time.monotonic() + JOB_S[v[0]] + 10.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            st = await self.read_status()
            if st["state"] != 1 and st["accepted"] != before["accepted"]:
                if st["result"] != 1:
                    raise SystemExit(f"job ended with: {st['result_name']}")
                return
        raise SystemExit("job did not finish in time")

    async def pause(self, s: float, why: str):
        if s > 0:
            print(f"pause {s:g} s ({why})")
            await asyncio.sleep(s)

    async def step(self, why: str):
        await asyncio.get_running_loop().run_in_executor(
            None, input, f"{why}: photograph, then press Enter ")


def att_code(msg: str) -> int | None:
    """ATT error code from a bleak error text (CoreBluetooth 'Code=130', BlueZ/WinRT '0x82')."""
    m = re.search(r"CBATTErrorDomain Code=(\d+)", msg) or re.search(r"Code=(\d+)", msg)
    if m:
        return int(m.group(1))
    m = re.search(r"0x([0-9a-fA-F]{2})\b", msg)
    return int(m.group(1), 16) if m else None


# ---- commands --------------------------------------------------------------------------------

def sample_flags(a) -> int:
    return (SAMPLE if a.sample or a.sample_flg or a.flg_dummy else 0) | \
        (SAMPLE_FLG if a.sample_flg or a.flg_dummy else 0) | (FLG_DUMMY if a.flg_dummy else 0)


async def run_job(dev, a, v: bytes):
    await dev.write_job(v)
    if v[1] & SAMPLE:
        await dev.samples(v[0])


def job_from_frame_args(a) -> bytes:
    flags = (NO_RESET if a.no_reset else 0) | (NO_PON if a.no_pon else 0) | \
            (RELEASE if a.release else 0) | (DEEP_SLEEP if a.deep_sleep else 0) | sample_flags(a)
    if a.clear:
        return encode_job(CLEAR, flags)
    segs = parse_segs(a.segs) if a.segs else []
    p2 = None
    if a.plane2 is not None:
        p2 = parse_hex_frame(a.plane2)
    elif a.plane2_segs is not None:
        p2 = frame_from_segs(parse_segs(a.plane2_segs))
    mode = PARTIAL if a.partial else FULL
    return encode_job(mode, flags, int(a.pad, 16), frame_from_segs(segs), p2)


async def cmd_frame(dev, a):
    await run_job(dev, a, job_from_frame_args(a))


async def cmd_walk(dev, a):
    mode = PARTIAL if a.partial else FULL
    n = 0
    for b0, kind, ts, segs, shown in walk_frames(a.start, a.batch, a.end, not a.no_label):
        n += 1
        where = {0: "" if a.no_label else ", no label (both label places overlap the batch)",
                 1: ", label on the clock digits", 2: ", label on the temperature digits"}[shown]
        what = (f"frame {n}: batch {b0}..{min(b0 + a.batch, a.end) - 1}, "
                + ("all" if kind == 0 else f"bit {kind - 1}") + f", lit {ts}" + where)
        print(what)
        await run_job(dev, a, encode_job(mode, (DEEP_SLEEP if a.deep_sleep else 0) | sample_flags(a),
                                         0xFF, frame_from_segs(segs)))
        if a.step:
            await dev.step(what)
        else:
            await dev.pause(a.delay, "photograph")


async def cmd_toggle(dev, a):
    on, off = frame_from_segs([a.seg]), bytes(FRAME_LEN)
    ds = (DEEP_SLEEP if a.deep_sleep else 0) | sample_flags(a)
    flags = (0 if a.reset else NO_RESET) | (NO_PON if a.no_pon else 0) | \
            (RELEASE if a.release else 0) | ds
    pad = int(a.pad, 16)
    shown = None
    if not a.no_base:
        await run_job(dev, a, encode_job(FULL, (RELEASE if a.release else 0) | ds, 0xFF, off))
        shown = off
        if a.step:
            await dev.step("base: full refresh, all off")
        else:
            await dev.pause(a.delay, "photograph the base")
    seq = [on, off] * a.cycles
    for i, f in enumerate(seq):
        p2 = None
        if a.plane2_prev:
            p2 = shown if shown is not None else off
        await run_job(dev, a, encode_job(PARTIAL, flags, pad, f, p2))
        shown = f
        what = f"partial {i + 1}/{len(seq)}: segment {a.seg} {'ON' if f == on else 'OFF'}"
        if a.step:
            await dev.step(what)
        else:
            print(what)
            await dev.pause(a.delay, "photograph")


async def cmd_status(dev, a):
    await dev.status()


def parse_opcode(text: str) -> int:
    try:
        v = int(text, 16)
    except ValueError:
        raise ValueError(f"opcode in hex, e.g. 70: {text!r}") from None
    if not 0 <= v <= 0xFF:
        raise ValueError("opcode is one byte")
    return v


def read_flags(a) -> int:
    return (R_DUMMY if a.dummy_bit else 0) | (R_NINE if a.nine_bit else 0)


async def cmd_read(dev, a):
    op = parse_opcode(a.opcode)
    data = await dev.read(op, a.n, read_flags(a))
    if data is not None:
        print(f"read {op:02X} ({framing_name(read_flags(a))}): {data.hex(' ')}")


async def ensure_driven(dev, a):
    """Reads need the pins driven by a test job and the panel out of deep sleep: a clear
    (full refresh of an all-off frame, with a reset) gives both."""
    driven, dslp = await dev.panel_state()
    if driven and not dslp:
        return
    if a.no_init:
        raise SystemExit("reads are refused now (" + ("panel in deep sleep" if dslp else
                         "no test job has driven the pins") + "); run frame --clear first")
    print("init: clear (full refresh of an all-off frame, with a reset) so reads are allowed")
    await dev.write_job(encode_job(CLEAR))


def probe_table(results: dict, n: int) -> list[str]:
    """Markdown rows: one per opcode, hex per framing (paste into docs/eink-controller.md)."""
    head = "| cmd | name (family) | " + " | ".join(f for _, f in FRAMINGS) + " |"
    lines = [head, "|" + "---|" * (2 + len(FRAMINGS))]
    for cmd, name, fam, _ in READ_LIST:
        cells = []
        for rfl, _ in FRAMINGS:
            d = results.get((cmd, rfl))
            cells.append("--" if d is None else f"`{d.hex(' ')}`")
        lines.append(f"| `{cmd:02X}` | {name} ({fam}) | " + " | ".join(cells) + " |")
    return lines


async def cmd_probe(dev, a):
    await ensure_driven(dev, a)
    results = {}
    for cmd, name, fam, _ in READ_LIST:
        for rfl, fname in FRAMINGS:
            results[(cmd, rfl)] = await dev.read(cmd, a.n, rfl)
    print(f"\nprobe, {a.n} bytes per read (paste into docs/eink-controller.md):\n")
    for line in probe_table(results, a.n):
        print(line)
    print("\nSSD16xx rows may be undefined on this UC81xx-like controller. All-00 = no answer "
          "(SDA pull-down).")


def add_sample_args(p):
    p.add_argument("--sample", action="store_true",
                   help="record P0_7 every 50 ms from DRF to POF, print the timeline")
    p.add_argument("--sample-flg", action="store_true",
                   help="also read FLG (0x71) at each sample (implies --sample)")
    p.add_argument("--flg-dummy", action="store_true",
                   help="FLG reads with the dummy-bit framing (implies --sample-flg)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dry-run", action="store_true", help="print the bytes, no Bluetooth")
    common.add_argument("--address", help="device address (macOS: CoreBluetooth UUID)")
    common.add_argument("--name", default=DEFAULT_NAME, help="advertised name to scan for")
    common.add_argument("--scan-timeout", type=float, default=30.0)
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("frame", parents=[common], help="one job with the given segments")
    f.add_argument("--segs", default="", help="e.g. 12,40,41 or 0-7")
    g = f.add_mutually_exclusive_group()
    g.add_argument("--partial", action="store_true")
    g.add_argument("--full", action="store_true", help="(default)")
    g.add_argument("--clear", action="store_true", help="full refresh of an all-off frame")
    f.add_argument("--no-reset", action="store_true",
                   help="partial: no RST pulse before it (stock's minute update)")
    f.add_argument("--no-pon", action="store_true", help="partial: no PON (0x04)")
    f.add_argument("--pad", default="FF", help="partial: pad byte in hex (default FF)")
    g2 = f.add_mutually_exclusive_group()
    g2.add_argument("--plane2", help="partial: write 0x1C first with this frame (34 hex digits)")
    g2.add_argument("--plane2-segs", help="partial: same, frame given as segments")
    f.add_argument("--release", action="store_true",
                   help="release the pins to inputs after the job (production keeps them "
                        "driven)")
    f.add_argument("--deep-sleep", action="store_true",
                   help="DSLP 07 A5 after the final POF; the next job must reset the panel")
    add_sample_args(f)

    w = sub.add_parser("walk", parents=[common], help="segment map walk, binary-coded batches")
    w.add_argument("--start", type=int, default=0)
    w.add_argument("--end", type=int, default=SEGMENTS, help="exclusive (default 136)")
    w.add_argument("--batch", type=int, default=8)
    w.add_argument("--delay", type=float, default=5.0, help="seconds per frame after the refresh")
    w.add_argument("--partial", action="store_true", help="partial updates (default: full)")
    w.add_argument("--no-label", action="store_true", help="no batch label on the clock digits")
    w.add_argument("--step", action="store_true", help="wait for Enter after each frame")
    w.add_argument("--deep-sleep", action="store_true", help="DSLP after every frame")
    add_sample_args(w)

    t = sub.add_parser("toggle", parents=[common], help="experiment (6)/(7): one segment on/off")
    t.add_argument("--seg", type=int, required=True)
    g3 = t.add_mutually_exclusive_group(required=True)
    g3.add_argument("--reset", action="store_true",
                    help="RST pulse before each partial (production; add --plane2-prev for "
                         "its 1C plane)")
    g3.add_argument("--no-reset", action="store_true",
                    help="no RST pulse (without --release: stock's minute update)")
    t.add_argument("--pad", default="FF", help="pad byte in hex (experiment 7: 00 vs FF)")
    t.add_argument("--plane2-prev", action="store_true",
                   help="write 0x1C with the previous frame before each partial (production "
                        "does, after its reset)")
    t.add_argument("--release", action="store_true",
                   help="release the pins to inputs after every job (production keeps them "
                        "driven)")
    t.add_argument("--no-pon", action="store_true", help="no PON before each partial")
    t.add_argument("--cycles", type=int, default=2, help="on/off pairs (default 2)")
    t.add_argument("--no-base", action="store_true", help="skip the full refresh first")
    t.add_argument("--delay", type=float, default=5.0)
    t.add_argument("--step", action="store_true", help="wait for Enter after each update")
    t.add_argument("--deep-sleep", action="store_true",
                   help="DSLP after every job (needs --reset: only a reset wakes the panel)")
    add_sample_args(t)

    r = sub.add_parser("read", parents=[common], help="read back one controller register")
    r.add_argument("--cmd", dest="opcode", required=True,
                   help="opcode in hex, from the read list: " +
                   ", ".join(f"{c:02X} {nm}" for c, nm, *_ in READ_LIST))
    r.add_argument("--n", type=int, default=1, help=f"bytes to read, 1..{READ_MAX}")
    r.add_argument("--dummy-bit", action="store_true", help="one extra clock before the data")
    r.add_argument("--nine-bit", action="store_true", help="one extra clock before every byte")

    pr = sub.add_parser("probe", parents=[common],
                        help="experiment (9): every read-list opcode in every framing")
    pr.add_argument("--n", type=int, default=4, help=f"bytes per read, 1..{READ_MAX}")
    pr.add_argument("--no-init", action="store_true",
                    help="do not run a clear first when reads are refused")

    sub.add_parser("status", parents=[common], help="read the EINK_TEST status")
    return p


async def amain(a) -> int:
    if a.cmd == "frame":
        job_from_frame_args(a)          # validate before connecting
    if a.cmd == "read":
        encode_read(parse_opcode(a.opcode), a.n, read_flags(a))
    if a.cmd == "probe" and not 1 <= a.n <= READ_MAX:
        raise ValueError(f"n must be 1..{READ_MAX}")
    if a.cmd == "toggle" and not 0 <= a.seg < SEGMENTS:
        raise SystemExit("segment out of range")
    if a.cmd == "toggle" and a.deep_sleep and a.no_reset:
        raise ValueError("--deep-sleep needs --reset: after DSLP only a reset pulse wakes the "
                         "panel (the firmware refuses NO_RESET jobs then)")
    dev = DryRun() if a.dry_run else await Device.open(a)
    try:
        await {"frame": cmd_frame, "walk": cmd_walk, "toggle": cmd_toggle,
               "status": cmd_status, "read": cmd_read, "probe": cmd_probe}[a.cmd](dev, a)
        if not a.dry_run:
            await dev.status()
    finally:
        if not a.dry_run:
            await dev.close()
    return 0


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return asyncio.run(amain(a))
    except ValueError as ex:
        print(f"error: {ex}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
