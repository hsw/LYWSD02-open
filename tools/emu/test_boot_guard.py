# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""Boot-guard test bench: runs OUR firmware's boot guard (fw/out/lywsd02-open.elf) in
Unicorn against the SPI flash model, across emulated boots that share one flash.

Flash layout used (fwboard.EMU_LAYOUT; LYWSD02_EMU_LAYOUT=xiaomi runs every scenario
with the real offsets 0x4000/0x1F000 instead of 0x8000/0x20000):
  0x00000  secondary bootloader (placeholder pattern, never executed)
  0x08000  bank 1 = bank A: the stock image, or a stand-in (fwboard.stock_image(), id 0xFF)
           (xiaomi: 0x1F000)
  0x20000  bank 2 = bank B: our image (fw/out/lywsd02-open.img), imageid 0x00 as SUOTA
           gives it (stock id 0xFF + 1), so the bootloader prefers it (xiaomi: 0x4000)
  0x36000-0x38FFF, 0x49000-0x4AFFF, 0x4C000-0x5EFFF  Xiaomi data (pseudo-random pattern),
           product header 'pR' at 0x38000, hw-config record at 0x38400

One emulated boot = bootloader_model picks a bank and loads its payload into SysRAM
-> periph_init() (its first call runs app_diag_early() + boot_guard_boot(), which arms
at once after a non-power-on reset) -> [uptime >= 1 s] boot_guard_arm() ->
[uptime >= 15 s] boot_guard_survived(). Fault injection: `hang="before_guard"` stops the
CPU inside periph_init before the guard runs (set_pad_functions never returns);
`hang="after_guard"` stops it right after periph_init returned (the next instruction is
SDK init that is not emulated); the next boot is then a watchdog reset (reset_kind
"wdog": not a power-on reset, the flash keeps its state). The same file runs against
the FULL and the MINIMAL build (LYWSD02_ELF). The power-cycle gesture is
a sequence of boots with a given uptime; between boots the flash keeps its array, and
its deep power-down state too unless the boot is a power-on.

Invariants checked after every scenario:
  (a) programs only touch our own bank's 64-byte header (validflag or bytes 33..62),
      only clear bits, and there is no erase / status-register write;
  (d) the stock bank, the product header, the protected Xiaomi regions and the
      bootloader are byte-identical to the start;
  no command is sent to the flash while it is in deep power-down (it would be ignored;
      a status read there is reported as a warning);
  at every emulated reset (SW_RESET write / platform_reset) the flash is awake
      (a reset with the flash in deep power-down is reported as a FINDING).

The real-layout scenario builds its flash from the dump of a real unit (REAL_DUMP_PATH,
not in git; skipped when absent): ours in bank 1 at 0x4000 with imageid 5, stock 0097 in
bank 2 at 0x1F000 with imageid 4, the real bootloader bytes, product header, hw record
and MIBLE area.

Run: uv run --script tools/emu/test_boot_guard.py [-v]
  (reading the dump: uv run --with unicorn==2.1.4 --with pyelftools python -I <this file>)
"""
from __future__ import annotations

import hashlib
import os
import struct
import sys
import zlib
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from bootloader_model import select_boot_bank
from emu_core import REPO, SYSRAM_BASE, SYSRAM_SIZE, dwarf_lookup
from flashmodel import JEDEC_UNKNOWN_4MBIT, JEDEC_W25X20CL, FlashOp, SpiNorFlash
from emu_core import EmuError
from fwboard import (BOOT_END, ELF_PATH, EMU_LAYOUT, IMG_PATH, OUR_OFF,
                     REAL_DUMP_PATH, STOCK_OFF, build_id, stock_image, elf_payload, fcall,
                     is_minimal, new_emu, our_elf, with_header)
from fwstatus import (APP_DISP_DRIVEN, APP_DISP_NONE, APP_DISP_PENDING, APP_DISP_SKIP_NOREC,
                      APP_DISP_SKIP_TYPE, decode_boot_status, decode_diag)

VERBOSE = "-v" in sys.argv

BANK_A = STOCK_OFF          # stock (bank 1)
BANK_B = OUR_OFF            # ours (bank 2)
PRODUCT_HDR = 0x38000
HWCFG = 0x38400
PROTECTED = [(0x36000, 0x39000), (0x49000, 0x4B000), (0x4B000, 0x4C000), (0x4C000, 0x5F000)]  # + 0x4B000 production record
HDR_ALLOWED = {2} | set(range(33, 63))    # validflag + attempts[15] + survived[15]
ATT_ERR_APP_ERROR = 0x80

# assumption for (e): the boot ROM / bootloader sends 0xAB before reading the flash
ASSUME_ROM_RELEASES_DPD = True


def pattern(seed: str, n: int) -> bytes:
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(f"{seed}:{i}".encode()).digest()
        i += 1
    return bytes(out[:n])


def build_flash(jedec=JEDEC_UNKNOWN_4MBIT, *, other_valid=True, other_crc_ok=True,
                our_reserved: bytes | None = None, hwcfg: bytes | None = None) -> SpiNorFlash:
    size = 0x40000 if jedec == JEDEC_W25X20CL else 0x80000
    f = SpiNorFlash(size=size, jedec=jedec)
    d = f.data
    d[0:BOOT_END] = pattern("bootloader", BOOT_END)
    for lo, hi in PROTECTED:
        if hi <= size:
            d[lo:hi] = pattern(f"xiaomi{lo:x}", hi - lo)
    d[PRODUCT_HDR:PRODUCT_HDR + 0x400] = b"\xff" * 0x400
    d[PRODUCT_HDR:PRODUCT_HDR + 12] = b"pR\x00\x01" + struct.pack("<II", BANK_A, BANK_B)
    d[HWCFG:HWCFG + 9] = hwcfg if hwcfg is not None else \
        bytes([0xF2, 0x00, 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77])   # byte1 0x00: panel WF

    stock = with_header(stock_image(), valid=None if other_valid else 0x00,
                        break_crc=not other_crc_ok)
    d[BANK_A:BANK_A + len(stock)] = stock

    ours = bytearray(with_header(IMG_PATH.read_bytes(), imageid=0x00))   # SUOTA: other + 1
    if our_reserved is not None:
        ours[33:64] = our_reserved
    d[BANK_B:BANK_B + len(ours)] = ours
    return f


@dataclass
class Boot:
    n: int
    uptime_s: float
    reset_kind: str
    bank: int | None
    ran_ours: bool = False
    rollback_reset: bool = False
    hung: str | None = None
    printf: list[str] = field(default_factory=list)
    status: bytes = b""
    cycles_left: int | None = None
    dpd_at_end: bool | None = None
    emu: object = None


class Device:
    """One unit: a persistent flash and a sequence of emulated boots."""

    def __init__(self, name: str, flash: SpiNorFlash, our_bank: int = 2,
                 our_off: int = BANK_B, stock_off: int = BANK_A, boot_end: int = BOOT_END):
        self.name = name
        self.flash = flash
        self.our_bank, self.our_off, self.stock_off, self.boot_end = \
            our_bank, our_off, stock_off, boot_end
        self.initial = bytes(flash.data)
        self.boots: list[Boot] = []
        self.payload_checked = False
        self.dpd_violations: list[str] = []
        self.dpd_status_reads: list[str] = []
        self.emus: list = []

    def boot(self, uptime_s: float, reset_kind: str = "power",
             rom_releases_dpd: bool = ASSUME_ROM_RELEASES_DPD, hang: str | None = None) -> Boot:
        """reset_kind: "power" (battery: POR, flash power-cycled), "sw" (software reset),
        "wdog" (watchdog after a hang: not a POR, flash state kept)."""
        f = self.flash
        if reset_kind == "power":
            f.power_cycle()
        log_start = len(f.log)
        d = select_boot_bank(f, rom_releases_dpd=rom_releases_dpd)
        b = Boot(len(self.boots) + 1, uptime_s, reset_kind, d.bank)
        self.boots.append(b)
        if d.bank != self.our_bank:
            return b
        if not self.payload_checked:
            assert d.payload == elf_payload(our_elf())[:len(d.payload)], \
                "our bank's payload differs from the ELF: rebuild fw/out (stale .img?)"
            self.payload_checked = True
        e = new_emu(d.payload, f, power_on=(reset_kind == "power"))
        self.emus.append(e)
        b.emu, b.ran_ours = e, True
        fw_log_start = len(f.log)
        if hang == "before_guard":
            # a fault/hang in pad setup, before app_boot_early(): the CPU stops there
            def _hang(em):
                em.hung = True
                em.uc.emu_stop()
            e.stub(e.elf.addr("set_pad_functions"), "set_pad_functions(hang)", _hang)
            try:
                fcall(e, "periph_init")
            except EmuError:
                pass
            b.hung = hang
            b.printf = list(e.printf)
            b.dpd_at_end = f.dpd
            self.collect_dpd(b.n, fw_log_start)
            return b
        with e.reset_expected():         # the rollback
            fcall(e, "periph_init")      # runs app_diag_early() + boot_guard_boot()
        if hang == "after_guard" and not e.reset_requested:
            # fault right after the guard: nothing else of this boot runs
            b.hung = hang
            b.status = self.status(e)
            b.printf = list(e.printf)
            b.dpd_at_end = f.dpd
            self.collect_dpd(b.n, fw_log_start)
            return b
        if e.reset_requested:
            b.rollback_reset = True
        else:
            if uptime_s >= 1.0:
                fcall(e, "boot_guard_arm")
            if uptime_s >= 15.0:
                fcall(e, "boot_guard_survived")
            # boot_guard_cycles_left() feeds the display hint: not linked in MINIMAL
            b.cycles_left = (fcall(e, "boot_guard_cycles_left")
                             if uptime_s < 15.0 and e.elf.has("boot_guard_cycles_left") else None)
            b.status = self.status(e)
        b.printf = list(e.printf)
        b.dpd_at_end = f.dpd
        self.collect_dpd(b.n, fw_log_start)
        return b

    def collect_dpd(self, n, start):
        """Commands our code sent while the flash was in deep power-down."""
        for op in self.flash.log[start:]:
            if op.kind != "ignored":
                continue
            if op.detail.startswith("cmd 05 "):
                self.dpd_status_reads.append(f"boot {n}: {op}")
            else:
                self.dpd_violations.append(f"boot {n}: {op}")

    @staticmethod
    def status(e) -> bytes:
        buf = e.alloc(64)
        e.write(buf, b"\xee" * 64)
        fcall(e, "boot_guard_status", buf)
        raw = e.read(buf, 64)
        n = 64
        while n > 0 and raw[n - 1] == 0xEE:
            n -= 1
        return raw[:max(n, 22)]

    def resets(self) -> list[tuple[str, bool]]:
        return [r for e in self.emus for r in e.dpd_at_reset]

    def header(self) -> bytes:
        return bytes(self.flash.data[self.our_off:self.our_off + 64])

    def counters(self) -> tuple[int, int, str]:
        """(attempts used, survived count, bit picture) from our header."""
        h = self.header()
        att = int.from_bytes(h[33:48], "little")
        srv = int.from_bytes(h[48:63], "little")
        used = next((i for i in range(120) if att >> i & 1), 120)
        pic = "".join("S" if not srv >> i & 1 else "x" for i in range(used))
        return used, pic.count("S"), pic

    def next_bank(self, rom_releases_dpd=ASSUME_ROM_RELEASES_DPD, power_cycle=False):
        if power_cycle:
            self.flash.power_cycle()
        saved_dpd = self.flash.dpd
        n = len(self.flash.log)
        d = select_boot_bank(self.flash, rom_releases_dpd=rom_releases_dpd)
        # this probe must not change the device state seen by later boots
        del self.flash.log[n:]
        self.flash.dpd = saved_dpd
        return d

    # ---- invariants --------------------------------------------------------------------
    def check_invariants(self) -> list[str]:
        errs = []
        for op in self.flash.writes():
            if op.kind != "program":
                errs.append(f"(a) forbidden {op}")
                continue
            for k in range(op.length):
                a = op.addr + k
                o = self.our_off
                if not (o <= a < o + 64) or (a - o) not in HDR_ALLOWED:
                    errs.append(f"(a) program outside our header fields: {op}")
                    break
            for x, y in zip(op.before, op.after):
                if y & ~x:
                    errs.append(f"(a) program set bits: {op}")
        cur = self.flash.data
        diff = [i for i in range(len(cur)) if cur[i] != self.initial[i]]
        outside = [i for i in diff if not (self.our_off <= i < self.our_off + 64)]
        if outside:
            errs.append(f"(d) bytes changed outside our header: {len(outside)}, first {outside[0]:#x}")
        for lo, hi in PROTECTED + [(self.stock_off, self.stock_off + 0x12000),
                                   (0, self.boot_end)]:
            if cur[lo:hi] != self.initial[lo:hi]:
                errs.append(f"(d) region {lo:#x}-{hi:#x} modified")
        errs += [f"flash accessed in deep power-down: {v}" for v in self.dpd_violations]
        return errs


# ------------------------------------------------------------------------------------
# scenarios
# ------------------------------------------------------------------------------------

RESULTS: list[tuple[str, bool, str]] = []
WARNINGS: list[str] = []
FINDINGS: list[str] = []


def status_check(name: str, st: bytes, pred, extra=None):
    """BOOT_STATUS assertions on bytes 1..21 hold for format 1 and 2 (format 1 is a
    strict prefix). For format 2 the extension is decoded and checked too: bank offsets
    from the product header, reason/flags consistent; `extra(decoded)` adds checks."""
    try:
        d = decode_boot_status(st)
    except ValueError as ex:
        check(name, False, str(ex))
        return
    ok = pred(st)
    detail = st.hex()
    if d["fmt"] == 2:
        ok = ok and d["off1"] in (0, BANK_A) and d["off2"] in (0, BANK_B)
        ok = ok and (bool(d["flags"] & 1) == (d["reason"] == 0))
        if extra is not None:
            ok = ok and extra(d)
        detail = (f"fmt 2: bank {d['own_bank']} offs {d['off1']:#x}/{d['off2']:#x} "
                  f"reason {d['reason_name']} flags {d['flag_names']} used {d['used']} "
                  f"streak {d['streak']}")
    check(name, ok, detail)


def check(name: str, cond: bool, detail: str = ""):
    RESULTS.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" -- {detail}" if detail else ""))


def finish(dev: Device):
    rs = dev.resets()
    if rs:
        bad = [how for how, dpd in rs if dpd]
        check(f"{dev.name}: flash awake at every reset ({len(rs)} reset(s))", not bad,
              f"FINDING: reset with the flash in deep power-down via {', '.join(bad)}" if bad else
              ", ".join(how for how, _ in rs))
        if bad:
            FINDINGS.append(f"{dev.name}: reset via {', '.join(bad)} with the flash in deep power-down")
    errs = dev.check_invariants()
    check(f"{dev.name}: invariants (a)/(d)/no command in DPD", not errs, "; ".join(errs[:4]))
    for w in dev.dpd_status_reads:
        msg = (f"{dev.name}: status read (RDSR) sent while the flash is in deep power-down: {w}"
               " -> spi_flash_power_down() sees BUSY (MISO undriven = 0xFF) and returns"
               " SPI_FLASH_ERR_BUSY without sending B9 (flash is already asleep: benign)")
        WARNINGS.append(msg)
        print(f"  [WARN] {msg}")
    if VERBOSE:
        for b in dev.boots:
            print(f"    boot {b.n}: uptime {b.uptime_s}s {b.reset_kind} -> bank {b.bank}"
                  f"{' ROLLBACK-RESET' if b.rollback_reset else ''}")
            for line in b.printf:
                print(f"      | {line}")
        for op in dev.flash.log:
            print(f"      flash: {op} {op.sent[:16].hex()}")


def scenario_fast_reads():
    print("\n== the short cut for flash reads (fwboard.fast_reads) changes nothing ==")
    runs, before = [], os.environ.get("LYWSD02_EMU_FAST_READS")
    for mode in ("off", "on"):
        os.environ["LYWSD02_EMU_FAST_READS"] = mode
        dev = Device(f"fast-reads-{mode}", build_flash())
        runs.append((dev, dev.boot(20).emu))
    if before is None:
        del os.environ["LYWSD02_EMU_FAST_READS"]
    else:
        os.environ["LYWSD02_EMU_FAST_READS"] = before

    def ram(e) -> bytes:                        # without the stack: old frames differ
        lo, hi = (e.elf.addr(n) - SYSRAM_BASE for n in ("__StackLimit", "__StackTop"))
        r = e.read(SYSRAM_BASE, SYSRAM_SIZE)
        return r[:lo] + r[hi:]
    (d0, e0), (d1, e1) = runs
    n = d0.flash.opcodes.count(0x03)
    check("one boot without it, one with more than 90 % of the reads cut short",
          e0.fast_read_count == 0 and e1.fast_read_count > 0.9 * n, f"{e1.fast_read_count} of {n}")
    check("the same flash contents and operations",
          d0.flash.data == d1.flash.data and d0.flash.log == d1.flash.log)
    check("the same commands on the bus", d0.flash.opcodes == d1.flash.opcodes
          and d0.flash.cs_transactions == d1.flash.cs_transactions, f"{len(d1.flash.opcodes)}")
    check("the same pin changes and delays", e0.events == e1.events, f"{len(e1.events)}")
    check("the same SysRAM", ram(e0) == ram(e1))


def scenario_survive():
    print("\n== boot-time arm (1 s) and survived (15 s) ==")
    dev = Device("survive", build_flash())
    b = dev.boot(0.5)
    check("boot < 1 s programs nothing", not dev.flash.writes(), f"writes {len(dev.flash.writes())}")
    bd = b.emu.read(b.emu.elf.addr("dev_bdaddr"), 6)   # OTP blank: from the flash unique ID
    check("BD address = flash UID bytes 2..7, byte 2 MSB (stock rule)",
          bd == bytes.fromhex("f6e5d4c3b2a1"), bd.hex())
    b = dev.boot(5)
    used, srv, pic = dev.counters()
    h = dev.header()
    check("arm at 1 s programs attempt bit 0 (hdr[33] FF->FE)", h[33] == 0xFE and used == 1,
          f"hdr[33]={h[33]:02x}")
    if not is_minimal():
        check("cycles_left during the window = 3 (fresh)", b.cycles_left == 3, str(b.cycles_left))
    b = dev.boot(20)
    used, srv, pic = dev.counters()
    h = dev.header()
    check("survived at 15 s programs survived bit 1 (hdr[48] FF->FD)",
          h[48] == 0xFD and used == 2 and pic == "xS", f"hdr[48]={h[48]:02x} bits {pic}")
    status_check("BOOT_STATUS: running bank 2, other valid, gesture armed, survived flag", b.status,
                 lambda st: st[1] == 2 and st[3] == 1 and st[21] == 0x03,
                 lambda d: d["reason"] == 0 and d["flags"] & 0x0E == 0x0E and d["used"] == 1)
    progs = [op for op in dev.flash.writes()]
    check("each arm/survive is one single-byte page program",
          all(op.length == 1 for op in progs) and len(progs) == 3, f"{len(progs)} programs")
    check("flash in deep power-down after each boot path", all(x.dpd_at_end for x in dev.boots if x.ran_ours))
    finish(dev)
    return dev


def scenario_rollback_gesture():
    print("\n== 3 unconfirmed boots -> rollback ==")
    dev = Device("gesture", build_flash())
    dev.boot(20)                                       # a normal boot first
    for _ in range(3):
        dev.boot(5)
    used, srv, pic = dev.counters()
    check("3 quick cycles recorded (attempt without survived)", pic.endswith("xxx"), pic)
    b = dev.boot(5)
    check("4th boot rolls back and resets (does not reach arm)", b.rollback_reset,
          " / ".join(x for x in b.printf if "guard" in x))
    h = dev.header()
    check("our validflag programmed AA -> 00", h[2] == 0x00, f"{h[2]:02x}")
    check("rollback left the flash awake for the reset (no DPD)", not dev.flash.dpd)
    d = dev.next_bank(rom_releases_dpd=False)
    check("(b) bootloader selects the stock bank after rollback (even without a ROM 0xAB)",
          d.bank == 1 and d.headers[1].version == "0097", str(d))
    d2 = dev.boot(5)
    check("next boot runs stock (our code does not run)", d2.bank == 1 and not d2.ran_ours)
    finish(dev)
    return dev


def scenario_bounce():
    print("\n== bouncy insertions (reset before 1 s) do not count ==")
    dev = Device("bounce", build_flash())
    dev.boot(5)
    dev.boot(5)
    n_before = len(dev.flash.writes())
    for _ in range(6):
        b = dev.boot(0.3)
        assert not b.rollback_reset
    check("(c) 6 bounces program nothing", len(dev.flash.writes()) == n_before)
    used, srv, pic = dev.counters()
    check("(c) counters unchanged by bounces: 2 failed attempts", pic == "xx", pic)
    b = dev.boot(5)
    check("(c) boot after 2 quick cycles + 6 bounces does not roll back", not b.rollback_reset)
    b = dev.boot(0.2)
    check("3rd quick cycle counted -> the next boot rolls back", b.rollback_reset)
    check("(b) stock bank next", dev.next_bank().bank == 1)
    finish(dev)


def scenario_streak_reset():
    print("\n== a survived boot resets the streak ==")
    dev = Device("streak", build_flash())
    dev.boot(5)
    dev.boot(5)
    dev.boot(20)
    dev.boot(5)
    b = dev.boot(5)
    check("2 + survived + 2 quick cycles: no rollback", not b.rollback_reset, dev.counters()[2])
    b = dev.boot(5)
    check("3rd quick cycle in a row: not yet (it is counted at 1 s)", not b.rollback_reset,
          dev.counters()[2])
    b = dev.boot(0.1)
    check("next insertion rolls back", b.rollback_reset, dev.counters()[2])
    finish(dev)


def gatt_write(e, att_idx: int, value: bytes) -> int:
    buf = e.alloc(len(value) + 4)
    e.write(buf, value)
    return fcall(e, "app_gatt_validate_write", att_idx, 0, len(value), buf)


def gatt_reset(e):
    """What the 500 ms reset timer does after a ROLLBACK/REBOOT write."""
    name = "reset_timer_cb" if e.elf.has("reset_timer_cb") else "boot_guard_reset"
    with e.reset_expected():
        fcall(e, name)
    return e.reset_requested


def scenario_gatt(idx):
    print("\n== GATT ROLLBACK ==")
    dev = Device("gatt", build_flash())
    b = dev.boot(20)
    rc = gatt_write(b.emu, idx, b"ROLLBACK")
    check("validate_write(ROLLBACK) accepted (0)", rc == 0, f"rc={rc:#x}; " +
          " / ".join(x for x in b.emu.printf if "rollback" in x.lower()))
    check("our validflag AA -> 00", dev.header()[2] == 0x00)
    check("flash awake before the reset", not dev.flash.dpd)
    check("reset timer callback issues a software reset", gatt_reset(b.emu))
    check("(b) bootloader selects stock", dev.next_bank(rom_releases_dpd=False).bank == 1)
    finish(dev)

    print("\n== GATT ROLLBACK with an invalid other bank ==")
    dev = Device("gatt-invalid", build_flash(other_valid=False))
    b = dev.boot(20)
    rc = gatt_write(b.emu, idx, b"ROLLBACK")
    check("ROLLBACK refused with ATT 0x80", rc == ATT_ERR_APP_ERROR, f"rc={rc:#x}")
    check("nothing programmed", not dev.flash.writes())
    finish(dev)

    print("\n== GATT ROLLBACK with a CRC-broken other bank ==")
    dev = Device("gatt-badcrc", build_flash(other_crc_ok=False))
    b = dev.boot(20)
    writes_before = len(dev.flash.writes())
    rc = gatt_write(b.emu, idx, b"ROLLBACK")
    check("ROLLBACK refused (CRC mismatch, rc -3 -> ATT 0x80)", rc == ATT_ERR_APP_ERROR,
          f"rc={rc:#x}; " + " / ".join(x for x in b.emu.printf if "rollback" in x.lower()))
    check("validflag untouched", dev.header()[2] == 0xAA and len(dev.flash.writes()) == writes_before)
    check("flash back in deep power-down after the refused rollback", dev.flash.dpd)
    finish(dev)


def scenario_other_invalid():
    print("\n== invalid other bank: guard disarmed ==")
    dev = Device("other-invalid", build_flash(other_valid=False))
    b = dev.boot(20)
    check("survived boot programs nothing", not dev.flash.writes())
    status_check("BOOT_STATUS: other invalid, gesture not armed", b.status,
                 lambda st: st[3] == 0 and st[21] & 1 == 0,
                 lambda d: d["reason"] == 3 and not d["flags"] & 0x02)
    for _ in range(5):
        b = dev.boot(5)
    check("5 quick cycles: nothing programmed, no rollback",
          not dev.flash.writes() and not any(x.rollback_reset for x in dev.boots))
    if not is_minimal():
        check("cycles_left = 0 (no boot-screen hint)", b.cycles_left == 0, str(b.cycles_left))
    rc = fcall(b.emu, "boot_guard_rollback")
    check("boot_guard_rollback() returns -2", rc == 0xFFFFFFFE, f"{rc:#x}")
    finish(dev)


def scenario_bad_crc_gesture():
    print("\n== CRC-broken other bank + gesture: rollback refused, own image kept ==")
    dev = Device("badcrc-gesture", build_flash(other_crc_ok=False))
    for _ in range(3):
        dev.boot(5)
    b = dev.boot(5)
    check("4th boot does not reset (rollback refused) and keeps our bank valid",
          not b.rollback_reset and dev.header()[2] == 0xAA,
          " / ".join(x for x in b.printf if "guard" in x))
    check("bootloader still boots our bank", dev.next_bank().bank == 2)
    finish(dev)


def reserved(used: int, survived_mask_unset: set[int] = frozenset()) -> bytes:
    """reserved[0..30] with `used` attempt bits programmed; survived programmed for all
    used bits except those in survived_mask_unset."""
    att = ((1 << 120) - 1) & ~((1 << used) - 1)
    srv = (1 << 120) - 1
    for i in range(used):
        if i not in survived_mask_unset:
            srv &= ~(1 << i)
    return att.to_bytes(15, "little") + srv.to_bytes(15, "little") + b"\xff"


def scenario_exhausted():
    print("\n== exhausted bit arrays ==")
    dev = Device("exhausted", build_flash(our_reserved=reserved(120)))
    b = dev.boot(20)
    check("all 120 used: survived boot programs nothing", not dev.flash.writes())
    status_check("BOOT_STATUS gesture bit clear, survived bit set", b.status,
                 lambda st: st[21] == 0x02, lambda d: d["reason"] == 4)
    for _ in range(4):
        b = dev.boot(5)
    check("4 quick cycles: no program, no rollback (fail safe)",
          not dev.flash.writes() and not any(x.rollback_reset for x in dev.boots))
    finish(dev)

    dev = Device("exhausted-failing", build_flash(our_reserved=reserved(120, {117, 118, 119})))
    b = dev.boot(5)
    check("full arrays whose last 3 attempts failed: no rollback", not b.rollback_reset
          and not dev.flash.writes(), " / ".join(x for x in b.printf if "guard" in x))
    finish(dev)

    dev = Device("nearly-full", build_flash(our_reserved=reserved(118)))
    for _ in range(4):
        dev.boot(5)
    used, _, pic = dev.counters()
    check("118 used + 4 quick cycles: bits 118/119 programmed, then counting stops, no rollback",
          used == 120 and not any(x.rollback_reset for x in dev.boots) and len(dev.flash.writes()) == 2,
          f"used {used}, writes {len(dev.flash.writes())}, tail {pic[-4:]}")
    finish(dev)

    # attempt bits 4..7 programmed but 0..3 erased: not a state we could have produced
    dev = Device("garbage", build_flash(our_reserved=bytes([0x0F]) + b"\xff" * 30))
    for _ in range(4):
        dev.boot(5)
    check("non-prefix attempts (state BAD): never touched, no rollback",
          not dev.flash.writes() and not any(x.rollback_reset for x in dev.boots))
    finish(dev)


def read_diag(e) -> dict:
    buf = e.alloc(40)
    e.write(buf, b"\xee" * 40)
    fcall(e, "app_diag_get", buf)
    raw = e.read(buf, 40)
    return decode_diag(raw[:34]) | {"raw": raw[:34], "past_end": raw[34:]}


def scenario_diag():
    print("\n== DIAG format 4: JEDEC, firewall counters, hw record, build, progress, e-ink waits ==")
    minimal = is_minimal()
    for jedec, size in ((JEDEC_UNKNOWN_4MBIT, 0x80000), (JEDEC_W25X20CL, 0x40000)):
        dev = Device(f"diag-{jedec:06x}", build_flash(jedec))
        b = dev.boot(20)
        e = b.emu
        dg = read_diag(e)
        check(f"DIAG fmt 4 for {jedec:06x}: id and size {size:#x}",
              dg["fmt"] == 4 and dg["jedec"] == jedec and dg["size"] == size, dg["raw"].hex())
        check(f"DIAG {jedec:06x}: 34 bytes written, nothing past them; e-ink wait counters 0"
              " (no display job yet; MINIMAL: always 0)",
              dg["past_end"] == b"\xee" * 6 and dg["busy_end"] == dg["cap_end"]
              == dg["not_armed"] == 0, dg["raw"].hex() + " | " + dg["past_end"].hex())
        check(f"DIAG {jedec:06x}: no firewall refusal in a normal boot, last addr none",
              dg["refused"] == 0 and dg["last_addr"] is None and dg["last_op"] == 0,
              f"refused {dg['refused']} last {dg['last_addr']} op {dg['last_op_name']}")
        want_disp = APP_DISP_PENDING        # set by user_app_init / periph init, not run here
        check(f"DIAG {jedec:06x}: build flags (MINIMAL bit = {minimal}), early-guard progress bit,"
              " display state pending",
              bool(dg["build"] & 1) == minimal and not dg["build"] & 2 and dg["progress"] & 1
              and dg["display"] == want_disp,
              f"build {dg['build_names']} progress {dg['progress_names']} display {dg['display_name']}")
        has_log = e.elf.has("arch_printf")
        check(f"DIAG {jedec:06x}: UART log bit = arch_printf linked ({has_log}; only UART_LOG=1"
              " builds log)", bool(dg["build"] & 0x08) == has_log, dg["build_names"])
        check(f"guard works on the {jedec:06x} part (bank 2 identified, bits programmed)",
              len(dev.flash.writes()) == 2 and dev.counters()[2] == "S", b.status.hex())
        cfg = e.elf.addr("spi_flash_cfg_env")
        chip = e.u32(cfg + 8)
        check(f"driver chip_size stays 0x80000 on the {jedec:06x} part", chip == 0x80000, f"{chip:#x}")
        finish(dev)

    print("\n== hardware record 0x38400 -> display decision (read-only) ==")
    def typed(t: int) -> bytes:
        return bytes([0xF2, t << 4]) + bytes(7)
    cases = [("type 0 (WF), byte1 0x00", None, APP_DISP_DRIVEN),
             ("type 1 (LN), byte1 0x10", typed(1), APP_DISP_DRIVEN),
             ("type 6 (A1), byte1 0x60", typed(6), APP_DISP_DRIVEN),
             ("type 4, byte1 0x40", typed(4), APP_DISP_SKIP_TYPE),
             ("blank record (all FF)", b"\xff" * 9, APP_DISP_SKIP_NOREC),
             ("blank record (all 00)", b"\x00" * 9, APP_DISP_SKIP_NOREC)]
    for name, rec, want in cases:
        dev = Device(f"hwcfg-{want}", build_flash(hwcfg=rec))
        b = dev.boot(20)
        n0 = len(dev.flash.log)
        got = fcall(b.emu, "app_diag_read_hwcfg")
        ops = [op for op in dev.flash.log[n0:] if op.kind in ("program", "erase", "wrsr")]
        dg = read_diag(b.emu)
        exp_rec = (rec if rec is not None else bytes([0xF2, 0x00]))[:2]
        check(f"hwcfg {name}: app_diag_read_hwcfg() = {want}, DIAG bytes 19/20 = record, no write",
              got == want and bytes([dg["hw0"], dg["hw1"]]) == exp_rec and not ops,
              f"got {got}, diag hw {dg['hw0']:02x} {dg['hw1']:02x}")
        finish(dev)


def scenario_dpd():
    print("\n== (e) deep power-down and the next boot ==")
    print("    assumption: the boot ROM / bootloader sends 0xAB before reading (flagged)")
    dev = Device("dpd", build_flash())
    b = dev.boot(20)
    check("after a normal boot our code leaves the flash in deep power-down", dev.flash.dpd)
    rc = gatt_write(b.emu, IDX["CTRL_IDX_CMD_VAL"], b"REBOOT")
    check("REBOOT accepted", rc == 0)
    check("REBOOT: the reset timer callback issues a software reset", gatt_reset(b.emu))
    print(f"    flash in deep power-down at the REBOOT reset: {dev.flash.dpd}")
    with_ab = dev.next_bank(rom_releases_dpd=True)
    without = dev.next_bank(rom_releases_dpd=False)
    check("SW reset -> next boot OK if ROM sends 0xAB (assumption)", with_ab.bank == 2, str(with_ab))
    print(f"    without a ROM 0xAB: {without}")
    without = (dev.flash.dpd, without)
    pc = dev.next_bank(rom_releases_dpd=False, power_cycle=True)
    check("power-on (battery) reset clears DPD: boots even without a 0xAB", pc.bank == 2)
    b2 = dev.boot(20, reset_kind="sw")
    check("our code re-releases the flash itself (app_flash_open sends AB first)",
          b2.ran_ours and not dev.dpd_violations)
    finish(dev)
    return without



# ------------------------------------------------------------------------------------
# fault injection
# ------------------------------------------------------------------------------------

def scenario_hang_before_guard():
    print("\n== (fault a) hang/fault BEFORE boot_guard_boot (inside periph_init) ==")
    dev = Device("hang-before", build_flash())
    dev.boot(20)                                   # one good boot
    n0 = len(dev.flash.writes())
    b = dev.boot(5, hang="before_guard")           # power-on boot that hangs in pad setup
    for _ in range(5):
        b = dev.boot(5, reset_kind="wdog", hang="before_guard")
    check("6 boots hanging before the guard (1 POR + 5 watchdog): nothing programmed",
          len(dev.flash.writes()) == n0 and all(x.hung == "before_guard" for x in dev.boots[1:]),
          f"writes {len(dev.flash.writes()) - n0}")
    check("... and no rollback: such hangs are NOT counted (residual risk, see README)",
          not any(x.rollback_reset for x in dev.boots) and dev.next_bank().bank == 2,
          dev.counters()[2])
    finish(dev)


def scenario_hang_after_guard():
    print("\n== (fault b/e) hang right AFTER boot_guard_boot, before any timer ==")
    # non-POR boots: the attempt is armed inside periph_init, so the hang counts
    dev = Device("hang-after-sw", build_flash())
    dev.boot(20)
    b = dev.boot(0.0, reset_kind="sw", hang="after_guard")
    used, _, pic = dev.counters()
    check("non-POR boot + fault right after boot_guard_boot: attempt already recorded",
          pic == "Sx" and b.hung == "after_guard", pic)
    st = decode_boot_status(b.status)
    check("BOOT_STATUS of that boot: armed flag, not POR", st["fmt"] != 2 or
          (st["flags"] & 0x02 and not st["flags"] & 0x08), str(st.get("flag_names")))
    for _ in range(2):
        dev.boot(0.0, reset_kind="wdog", hang="after_guard")
    pic = dev.counters()[2]
    check("3 watchdog-reset boots hanging after the guard: 3 failed attempts", pic == "Sxxx", pic)
    b = dev.boot(0.0, reset_kind="wdog", hang="after_guard")
    check("next (watchdog) boot rolls back inside periph_init, before the hang point",
          b.rollback_reset and dev.header()[2] == 0x00, " / ".join(b.printf))
    d = dev.next_bank()
    check("(e) bootloader_model picks the stock bank", d.bank == 1, str(d))
    finish(dev)

    # POR boot: the 1 s debounce does not arm at boot; the hang ends in a watchdog reset,
    # which is not a POR, so from the next boot on every hang is counted
    dev = Device("hang-after-por", build_flash())
    dev.boot(20)
    b = dev.boot(0.0, reset_kind="power", hang="after_guard")
    check("POR boot + fault right after boot_guard_boot: not armed yet (debounce)",
          dev.counters()[2] == "S", dev.counters()[2])
    chain = []
    for _ in range(3):
        x = dev.boot(0.0, reset_kind="wdog", hang="after_guard")
        chain.append(dev.counters()[2])
    check("POR hang -> watchdog resets: each following hang counted", chain == ["Sx", "Sxx", "Sxxx"],
          " -> ".join(chain))
    b = dev.boot(0.0, reset_kind="wdog", hang="after_guard")
    check("4th watchdog boot rolls back; bootloader_model picks stock",
          b.rollback_reset and dev.next_bank().bank == 1)
    resets_dpd = [x.dpd_at_end for x in dev.boots if x.hung == "after_guard"]
    print(f"    flash in deep power-down at the hang (-> watchdog reset): {resets_dpd}; the boot ROM "
          "wakes it (hardware-verified 2026-12-19, docs/install.md)")
    finish(dev)


def scenario_power_loss_mid_program():
    print("\n== (fault c) power loss in the middle of a header program ==")
    # rollback interrupted: validflag AA -> 00 only partly done
    for partial in (0xAA, 0xA8, 0x2A, 0x88, 0x0A, 0x00):
        dev = Device(f"pl-validflag-{partial:02x}",
                     build_flash(our_reserved=reserved(3, {0, 1, 2})))
        dev.flash.data[BANK_B + 2] = partial
        dev.initial = bytes(dev.flash.data)
        d = dev.next_bank()
        if partial == 0xAA:
            b = dev.boot(0.0, reset_kind="power")
            check("validflag program lost (still AA): our image boots, the guard rolls back again",
                  d.bank == 2 and b.rollback_reset and dev.header()[2] == 0x00)
        else:
            check(f"validflag partially programmed AA -> {partial:02x}: bootloader picks stock",
                  d.bank == 1, str(d))
        finish(dev)

    # attempt bit: a single-bit program either took or not; a marginal bit may read 1
    dev = Device("pl-attempt-lost", build_flash(our_reserved=reserved(1)))
    dev.flash.data[BANK_B + 33] = 0xFF            # attempt bit 1 lost? (bit 0 used + survived)
    dev.flash.data[BANK_B + 48] = 0xFF            # its survived bit lost too
    dev.initial = bytes(dev.flash.data)
    dev.boot(5)
    used, _, pic = dev.counters()
    check("attempt bit lost by a power cut: the next boot reuses that bit (under-count only)",
          pic == "x" and used == 1, pic)
    finish(dev)

    # survived program cut: that boot counts as failed (attempt without survived)
    dev = Device("pl-survived-lost", build_flash())
    dev.boot(5)                                    # attempt 0 programmed, power cut at survive
    dev.boot(20)
    pic = dev.counters()[2]
    check("survived program lost: that boot counts as one failed boot, next survived resets the streak",
          pic == "xS", pic)
    finish(dev)

    # a bit pattern a cut program cannot produce, but a weak bit could read: non-prefix
    dev = Device("pl-nonprefix", build_flash(our_reserved=bytes([0xFD]) + b"\xff" * 30))
    for _ in range(4):
        b = dev.boot(5)
    can = fcall(b.emu, "boot_guard_can_rollback")
    st = decode_boot_status(b.status)
    check("non-prefix attempt bits (weak bit): state BAD -> no writes, no rollback (fail-safe)",
          not dev.flash.writes() and not any(x.rollback_reset for x in dev.boots)
          and st.get("reason", 5) == 5, str(st.get("reason_name")))
    check("... GATT ROLLBACK still possible in that state", can == 1, str(can))
    finish(dev)


def scenario_reset_after_survived():
    print("\n== (fault d) reset right after the survived mark ==")
    dev = Device("reset-after-survived", build_flash())
    dev.boot(15.0)                                 # survived exactly at 15 s ...
    b = dev.boot(0.0, reset_kind="sw", hang="after_guard")   # ... then an immediate reset
    pic1 = dev.counters()[2]
    dev.boot(20)
    pic2 = dev.counters()[2]
    check("survived boot stays confirmed; the reset's boot (non-POR) is counted as an attempt",
          pic1 == "Sx", pic1)
    check("a normal boot afterwards survives: streak back to 0, no rollback",
          pic2 == "SxS" and not any(x.rollback_reset for x in dev.boots), pic2)
    finish(dev)


def scenario_survive_gating():
    print("\n== survived only once BLE is up (guard_timer_cb, db_ok / adv_started) ==")
    for ble_up in (False, True):
        dev = Device(f"gating-{'up' if ble_up else 'down'}", build_flash())
        b = dev.boot(0.0)                          # POR boot: periph_init only
        e = b.emu
        timers = []

        def fake_timer(em, timers=timers):
            timers.append((em.arg(0), em.arg(1)))
            return len(timers)
        e.stub(e.elf.addr("app_easy_timer"), "app_easy_timer", fake_timer)
        e.w8(e.elf.addr("db_ok"), 1 if ble_up else 0)
        e.w8(e.elf.addr("adv_started"), 1 if ble_up else 0)
        fcall(e, "guard_timer_cb")                 # 1 s: arm
        armed = dev.counters()[2]
        n = 0
        while not e.reset_requested and n < 80:
            with e.reset_expected():               # the deadline, if BLE never comes up
                fcall(e, "guard_timer_cb")
            n += 1
            if ble_up and dev.counters()[2] == "S":
                break
        wait_ms = e.u32(e.elf.addr("guard_wait_ms"))
        pic = dev.counters()[2]
        # the background CRC check the 1 s callback started: its timer re-arms itself
        check_cb = e.elf.addr("check_timer_cb") | 1
        steps = 0
        while steps < 1000 and not e.reset_requested:
            pend = [t for t in timers if t[1] | 1 == check_cb]
            if not pend:
                break
            timers.remove(pend[0])
            e.call(pend[0][1])
            steps += 1
        if ble_up:
            st = decode_boot_status(dev.status(e))
            dg = read_diag(e)
            check("BLE up: arm at 1 s, survived at the 15 s callback", armed == "x" and pic == "S"
                  and n == 1, f"{armed} -> {pic} after {n} callbacks")
            check("... survived progress bit, other bank CRC verified by the background check "
                  "the 1 s callback started (flag bit6)",
                  dg["progress"] & 0x10 and st["fmt"] == 2 and st["flags"] & 0x40
                  and not st["flags"] & 0x80 and steps > 1,
                  f"{dg['progress_names']} {st.get('flag_names')}, {steps} check steps")
        else:
            check("BLE never up: no survived bit; reset at the 60 s deadline", armed == "x"
                  and pic == "x" and e.reset_requested and wait_ms >= 60000,
                  f"{pic}, wait {wait_ms} ms, {n} callbacks, reset {e.reset_requested}")
            dev.boot(20)
            check("... the deadline boot counted as failed (attempt without survived)",
                  dev.counters()[2] == "xS", dev.counters()[2])
        finish(dev)

def real_dump_flash(ours: bytes | None) -> SpiNorFlash | None:
    """The real unit's flash (dump: first 256 KB, the rest erased), our image under test
    written over bank 1 (0x4000) with the dumped header's imageid 5 when `ours` is given.
    Built at run time; None when the dump is absent."""
    if not REAL_DUMP_PATH.is_file():
        return None
    raw = REAL_DUMP_PATH.read_bytes()
    data = bytearray(raw[:0x80000]) + b"\xff" * max(0, 0x80000 - len(raw))
    if ours is not None:
        img = bytearray(ours)
        img[3] = data[0x4003]                        # imageid as on the unit (5)
        data[0x4000:0x4000 + len(img)] = img
    return SpiNorFlash(size=0x80000, data=data)


def scenario_real_dump(idx):
    print("\n== real layout from the unit's flash dump: bank 1 @ 0x4000 ours, bank 2 @ 0x1F000 stock ==")
    if real_dump_flash(None) is None:
        print(f"  [SKIP] {REAL_DUMP_PATH} not found")
        return
    ours = IMG_PATH.read_bytes()
    mk = lambda: Device("real-dump", real_dump_flash(ours), our_bank=1, our_off=0x4000,
                        stock_off=0x1F000, boot_end=0x4000)
    dev = mk()
    b = dev.boot(20)
    st = decode_boot_status(b.status) if b.status else {}
    check("build under test boots from bank 1 (imageid 5 >= 4)", b.ran_ours and b.bank == 1)
    check("guard active: own bank 1, offsets 0x4000/0x1F000, other = stock 0097 valid",
          st.get("reason") == 0 and st.get("own_bank") == 1 and st.get("off1") == 0x4000
          and st.get("off2") == 0x1F000 and st.get("other_valid") == 1
          and st.get("other_version") == "0097",
          f"reason {st.get('reason_name')} bank {st.get('own_bank')} "
          f"offs {st.get('off1', 0):#x}/{st.get('off2', 0):#x} other {st.get('other_version')!r}")
    check("attempt + survived bits programmed in our header only", dev.counters()[2] == "S",
          dev.counters()[2])
    rc = gatt_write(b.emu, idx, b"ROLLBACK")
    check("GATT ROLLBACK accepted (other bank CRC verified)", rc == 0, f"rc={rc:#x}")
    check("our validflag at 0x4002: AA -> 00", dev.header()[2] == 0x00)
    check("reset after ROLLBACK", gatt_reset(b.emu))
    d = dev.next_bank()
    check("bootloader then boots the stock bank 2 @ 0x1F000 (0097)", d.bank == 2 and
          d.headers[2].version == "0097" and d.crc_ok, str(d))
    finish(dev)

    print("\n== real layout: power-cycle gesture (3 quick boots) rolls back to stock ==")
    dev = mk()
    dev.boot(20)                     # a normal boot first
    for _ in range(3):
        dev.boot(5)                  # counted at 1 s, never survived
    b = dev.boot(5)
    check("4th boot after 3 failed ones rolls back", b.rollback_reset, dev.counters()[2])
    check("bootloader then boots stock", dev.next_bank().bank == 2)
    finish(dev)

# ------------------------------------------------------------------------------------

IDX: dict[str, int] = {}


def main():
    print(f"build under test: {build_id()}")
    print(f"  layout {EMU_LAYOUT}: stock bank 1 @ {BANK_A:#x}, ours bank 2 @ {BANK_B:#x}")
    elf = our_elf()
    for name in ("periph_init", "boot_guard_boot", "boot_guard_arm", "boot_guard_survived",
                 "boot_guard_rollback", "app_flash_open", "app_diag_early", "app_gatt_validate_write"):
        print(f"  {name:26} {elf.addr(name):#010x}")
    _, enums = dwarf_lookup(ELF_PATH, ("app_gatt.c",), enumerators=("CTRL_IDX_CMD_VAL",))
    IDX.update(enums)
    print(f"  CTRL_IDX_CMD_VAL = {IDX['CTRL_IDX_CMD_VAL']} (from DWARF)")
    stock = stock_image()
    assert zlib.crc32(stock[64:]) & 0xFFFFFFFF == struct.unpack_from("<I", stock, 8)[0]

    scenario_fast_reads()
    scenario_survive()
    scenario_rollback_gesture()
    scenario_bounce()
    scenario_streak_reset()
    scenario_gatt(IDX["CTRL_IDX_CMD_VAL"])
    scenario_other_invalid()
    scenario_bad_crc_gesture()
    scenario_exhausted()
    scenario_diag()
    without = scenario_dpd()
    scenario_hang_before_guard()
    scenario_hang_after_guard()
    scenario_power_loss_mid_program()
    scenario_reset_after_survived()
    scenario_survive_gating()
    scenario_real_dump(IDX["CTRL_IDX_CMD_VAL"])

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    dpd_at_reboot, nb = without
    if dpd_at_reboot:
        print("(e) report: the flash is still in deep power-down when REBOOT resets the chip (and"
              " after any watchdog reset following a DPD); a power-on reset clears it. The next"
              " boot then works only if the boot ROM / bootloader sends 0xAB first (assumption)."
              f" Without that: {nb}.")
    else:
        print("(e) report: the flash is awake at the REBOOT reset; the next boot does not depend"
              f" on a ROM 0xAB ({nb}). Watchdog resets after a DPD still would.")
    for w in FINDINGS:
        print(f"FINDING: {w}")
    for w in WARNINGS:
        print(f"WARNING: {w}")
    print(f"build under test: {build_id()}")
    for name, ok, detail in failed:
        print(f"FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
