# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The REAL SDK SUOTA receiver of our ELF against the flash model: flash firewall
(fw/app/flash_fw.c), SUOTA session guard (fw/app/suota_guard.c) and the DUMP handlers
(fw/app/app_dump.c).

The receiver is driven the way app_suotar_task.c drives it: MEM_DEV writes call
app_suotar_read_mem(mem_dev, &mem_info); GPIO_MAP / PATCH_LEN set suota_state.gpio_map /
.new_patch_len; a complete PATCH_DATA block is copied to suota_all_pd with
suota_block_idx = its length and app_suotar_img_hdlr() runs. Two entry points per call:
  wrapped  __wrap_app_suotar_read_mem / __wrap_app_suotar_img_hdlr: what the SUOTAR task
           of our firmware reaches (GNU ld --wrap), i.e. SUOTA layer + firewall;
  real     app_suotar_read_mem / app_suotar_img_hdlr by their plain names: the SDK code
           without the SUOTA layer, so only the flash firewall is in front of the flash.
Everything else runs for real: the SUOTAR_START/END status hook (user_app.c: guard stop,
bank forcing, firewall window), app_read_image_headers, app_flash_write_data (with the
SDK's SUOTAR_SPI_DELATE_SECTOR_ERASE), app_set_image_valid_flag, the spi_flash driver.
Stubbed: suotar_send_status_update_req / suotar_send_mem_info_update_req (they allocate
kernel messages; recorded instead), user_app_adv_start (advertising).

Flash layout as in test_boot_guard.py: stock at 0x08000, ours at 0x20000 (window
[0x20000, 0x36000)), product header 0x38000, hw record 0x38400, Xiaomi regions;
LYWSD02_EMU_LAYOUT=xiaomi: stock at 0x1F000, ours at 0x4000 (window [0x4000, 0x1B000)).
After every scenario: the bank that is not the upload target (normally stock), the
bootloader area, the product header, the hw record and the protected regions are
byte-identical to the start, and no erase/program touched anything outside the target
bank's window. The free-bank scenarios upload into the other bank (it holds nothing
bootable) and check that our bank stays untouched; the real-layout scenario uploads on
the unit's dumped flash (skipped without the dump).

Run: LYWSD02_ELF=<elf> uv run --script tools/emu/test_suota_fw.py [-v]
  (reading the dump: uv run --with unicorn==2.1.4 --with pyelftools python -I <this file>)
"""
from __future__ import annotations

import hashlib
import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from bootloader_model import select_boot_bank
from emu_core import dwarf_lookup
from flashmodel import JEDEC_W25X20CL
from fwboard import (BOOT_END, ELF_PATH, EMU_LAYOUT, IMG_PATH, build_id, count_insns,
                     elf_payload, fcall, is_minimal, new_emu, our_elf, suota_window)
from fwstatus import decode_boot_status, decode_diag
from test_boot_guard import (BANK_A, BANK_B, HWCFG, PRODUCT_HDR, PROTECTED, build_flash,
                             real_dump_flash)

VERBOSE = "-v" in sys.argv
WIN = suota_window(BANK_B, BANK_A)         # our bank's SUOTA window
STOCK_WIN = suota_window(BANK_A, BANK_B)   # the other bank's (when it holds nothing bootable)
GPIO_MAP_BOARD = 0x05060300
ST = {0x02: "CMP_OK", 0x03: "SRV_EXIT", 0x04: "CRC_ERR", 0x06: "EXT_MEM_WRITE_ERR",
      0x08: "INVAL_MEM_TYPE", 0x09: "APP_ERROR", 0x10: "IMG_STARTED", 0x11: "INVAL_IMG_BANK",
      0x12: "INVAL_IMG_HDR", 0x13: "INVAL_IMG_SIZE", 0x15: "SAME_IMG_ERR", 0x19: "LOCKED",
      0x20: "NOT_READY", 0xFD: "-3 (firewall)"}
ST_NOT_READY = 0x20
# instruction budgets (16 MHz Cortex-M0, CPI ~1.4-1.8): the MEM_DEV start must not block
# the kernel (the link supervision timer is a kernel timer), each background CRC step
# must stay far below any supervision timeout
MEM_DEV_BUDGET = 50_000          # ~5 ms
CHECK_STEP_BUDGET = 400_000      # ~40 ms
OP_ERASE, OP_PROGRAM, OP_READ = 1, 2, 6
RESULTS: list[tuple[str, bool, str]] = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


LAYOUT: dict = {}


def layout():
    if not LAYOUT:
        s, _ = dwarf_lookup(ELF_PATH, ("app_suotar.c",), structs=("app_suota_state",))
        LAYOUT.update(s["app_suota_state"])
    return LAYOUT


class Rx:
    """Our firmware booted (POR) on a flash, SUOTA receiver initialised; with checked=True
    (default) the background CRC check of the banks has run to the end, as on a device
    that has been up for a few seconds."""

    def __init__(self, name, flash=None, payload=None, win=WIN, kept=None, our_bank=2,
                 boot_end=BOOT_END, checked=True):
        self.name = name
        self.flash = flash or build_flash()
        self.initial = bytes(self.flash.data)
        self.win = win               # window of the upload target bank
        # the bank that must survive: stock, or ours when the target is the other bank
        self.kept = kept or (BANK_A, BANK_A + 0x12000)
        self.boot_end = boot_end
        if payload is None:
            d = select_boot_bank(self.flash)
            assert d.bank == our_bank, d
            payload = d.payload
        e = new_emu(payload, self.flash, power_on=True)
        self.e = e
        self.status: list[int] = []
        self.mem_info: list[int] = []
        e.stub(e.elf.addr("suotar_send_status_update_req"), "status",
               lambda em: self.status.append(em.arg(0) & 0xFF))
        e.stub(e.elf.addr("suotar_send_mem_info_update_req"), "mem_info",
               lambda em: self.mem_info.append(em.arg(0)))
        e.stub(e.elf.addr("user_app_adv_start"), "user_app_adv_start", lambda em: None)
        # app_easy_timer: recorded (callback addresses, run by run_timers())
        self.timers: list[int] = []
        self.timer_calls = 0

        def timer(em):
            self.timers.append(em.arg(1))
            self.timer_calls += 1
            return self.timer_calls             # a valid (non-zero) handle
        e.stub(e.elf.addr("app_easy_timer"), "app_easy_timer", timer)
        fcall(e, "periph_init")              # app_diag_early + boot_guard_boot
        fcall(e, "app_suotar_init")          # what app init does: mem_dev = INVAL
        self.st_addr = e.elf.addr("suota_state")
        self.pd = e.elf.addr("suota_all_pd")
        if checked:
            fcall(e, "app_guard_check_start")    # what the 1 s guard timer does
            self.run_timers()
        self.log0 = len(self.flash.log)
        self.refused0 = self.refused()

    def run_timers(self, count=False, limit=1000) -> list[int]:
        """Fire the pending app_easy_timer callbacks (the background CRC check re-arms its
        timer until it is done); with count=True return the instructions of each call."""
        insns = []
        n = 0
        while self.timers and n < limit:
            cb = self.timers.pop(0)
            if count:
                insns.append(count_insns(self.e, lambda: self.e.call(cb))[1])
            else:
                self.e.call(cb)
            n += 1
        assert not self.timers, f"{self.name}: timers still pending after {limit} calls"
        return insns

    # ---- receiver state ---------------------------------------------------------------
    def field(self, name):
        off, n = layout()[name]
        return int.from_bytes(self.e.read(self.st_addr + off, n), "little")

    def set_field(self, name, v):
        off, n = layout()[name]
        self.e.write(self.st_addr + off, (v & ((1 << 8 * n) - 1)).to_bytes(n, "little"))

    def refused(self):
        return self.e.u16(self.e.elf.addr("ffw_refused"))

    def diag(self):
        buf = self.e.alloc(40)
        fcall(self.e, "app_diag_get", buf)
        return decode_diag(self.e.read(buf, 34))

    def boot_status(self):
        buf = self.e.alloc(64)
        fcall(self.e, "boot_guard_status", buf)
        return decode_boot_status(self.e.read(buf, 34))

    # ---- SUOTA characteristic writes ---------------------------------------------------
    def mem_dev(self, v, wrapped=True):
        mi = self.e.alloc(4)
        self.e.w32(mi, 0xDEADBEEF)
        n = len(self.status)
        fcall(self.e, "__wrap_app_suotar_read_mem" if wrapped else "app_suotar_read_mem", v, mi)
        return self.status[n:]

    def gpio_map(self, v):
        self.set_field("gpio_map", v)

    def block(self, data: bytes, wrapped=True):
        """One complete PATCH_DATA block (PATCH_LEN = len(data))."""
        self.set_field("new_patch_len", len(data))
        self.e.write(self.pd, data)
        self.set_field("suota_block_idx", len(data))
        n = len(self.status)
        fcall(self.e, "__wrap_app_suotar_img_hdlr" if wrapped else "app_suotar_img_hdlr")
        return self.status[n:]

    def upload(self, img: bytes, block=512, wrapped=True, bank=0, stop_after=None,
               img_end=True):
        """The uploader's sequence; returns the statuses of the whole session."""
        out = list(self.mem_dev(0x13000000 | bank, wrapped))
        if 0x10 not in out:
            return out
        self.gpio_map(GPIO_MAP_BOARD)
        data = img + bytes([xor_all(img)])
        pos = 0
        nblk = 0
        while pos < len(data):
            if stop_after is not None and nblk >= stop_after:
                return out
            chunk = data[pos:pos + block]
            st = self.block(chunk, wrapped)
            out += st
            pos += len(chunk)
            nblk += 1
            if st and st[-1] != 0x02:
                return out
        if img_end:
            out += self.mem_dev(0xFE000000, wrapped)
        return out

    # ---- checks ------------------------------------------------------------------------
    def ops(self):
        return [op for op in self.flash.log[self.log0:] if op.kind in ("program", "erase", "wrsr")]

    def outside_window(self):
        return [op for op in self.ops()
                if op.kind == "wrsr" or op.addr < self.win[0] or op.addr + op.length > self.win[1]]

    def protected_intact(self):
        cur, ini = self.flash.data, self.initial
        bad = []
        for lo, hi in PROTECTED + [(0, self.boot_end), self.kept,
                                   (PRODUCT_HDR, PRODUCT_HDR + 12), (HWCFG, HWCFG + 9)]:
            if cur[lo:hi] != ini[lo:hi]:
                bad.append(f"{lo:#x}-{hi:#x}")
        diff = [i for i in range(len(cur))
                if cur[i] != ini[i] and not self.win[0] <= i < self.win[1]]
        if diff:
            bad.append(f"{len(diff)} bytes outside the window, first {diff[0]:#x}")
        return bad

    def finish(self):
        bad = self.protected_intact()
        out = self.outside_window()
        check(f"{self.name}: kept bank {self.kept[0]:#x}, bootloader, product header, hw record,"
              f" protected regions byte-identical; no erase/program outside "
              f"[{self.win[0]:#x}, {self.win[1]:#x})",
              not bad and not out, "; ".join(bad) + "; ".join(str(o) for o in out[:3]))
        if VERBOSE:
            for line in self.e.printf:
                print(f"      | {line}")
            for op in self.ops():
                print(f"      flash: {op} {op.sent[:16].hex()}")


def xor_all(b: bytes) -> int:
    x = 0
    for c in b:
        x ^= c
    return x


def make_image(code_len: int, version=b"9.9.9-emu", seed="img") -> bytes:
    code = bytearray()
    i = 0
    while len(code) < code_len:
        code += hashlib.sha256(f"{seed}{i}".encode()).digest()
        i += 1
    code = bytes(code[:code_len])
    hdr = bytearray(b"\xff" * 64)
    hdr[0:2] = b"pQ"
    hdr[2] = 0xAA
    hdr[3] = 0x00
    struct.pack_into("<II", hdr, 4, code_len, zlib.crc32(code) & 0xFFFFFFFF)
    hdr[12:28] = version.ljust(16, b"\0")
    struct.pack_into("<I", hdr, 28, 0x12345678)
    hdr[32] = 0
    return bytes(hdr) + code


def st_names(sts):
    return ",".join(ST.get(s, f"{s:#04x}") for s in sts)


# ------------------------------------------------------------------------------------
# scenarios
# ------------------------------------------------------------------------------------

def scenario_positive():
    print("\n== positive control: valid upload through the real receiver (wrapped entry) ==")
    rx = Rx("positive")
    img = make_image(5000)
    sts = rx.upload(img, block=240)
    erases = [op for op in rx.ops() if op.kind == "erase"]
    check("upload completes: IMG_STARTED ... CMP_OK, IMG_END -> CMP_OK", sts[0] == 0x10 and
          sts[-1] == 0x02 and all(s == 0x02 for s in sts[1:]), st_names(sts))
    check("erases/programs only inside our bank window",
          not rx.outside_window() and erases and erases[0].addr == BANK_B,
          f"{len(rx.ops())} ops, first erase {erases[0].addr:#x}" if erases else "no erase")
    d = select_boot_bank(rx.flash)
    check("bootloader_model boots the new image from bank 2 (CRC ok)",
          d.bank == 2 and d.headers[2].version == "9.9.9-emu", str(d))
    check("firewall refused nothing; session window closed after IMG_END",
          rx.refused() == rx.refused0 and fcall(rx.e, "flash_fw_suota_active") == 0,
          f"refused {rx.refused()}")
    bs = rx.boot_status()
    check("guard stopped for the session (reason 6 SUOTA), other bank CRC re-verified (bit6)",
          bs["reason"] == 6 and bs["flags"] & 0x40, f"{bs['reason_name']} {bs['flag_names']}")
    rx.finish()


def scenario_bad_bank():
    print("\n== a bank number that does not exist ==")
    for v in (3, 0xFFFF):
        rx = Rx(f"bad-bank-real-{v}")                 # the SDK receiver behind the firewall only
        s = rx.mem_dev(0x13000000 | v, wrapped=False)
        rx.mem_dev(0xFE000000, wrapped=False)
        check(f"bank {v:#x}, firewall only: refused (INVAL_IMG_BANK), nothing reaches the flash",
              s == [0x11] and not rx.ops(), st_names(s))
        rx.finish()
        rx = Rx(f"bad-bank-wrapped-{v}")
        s1 = rx.mem_dev(0x13000000 | v)
        s2 = rx.mem_dev(0xFE000000)
        check(f"bank {v:#x}, wrapper: refused (INVAL_IMG_BANK), receiver state reset",
              s1 == [0x11] and rx.field("mem_dev") == 0x14 and rx.field("mem_base_add") == 0,
              f"{st_names(s1)}, mem_dev {rx.field('mem_dev'):#x}")
        check("wrapper: IMG_END without a session refused (APP_ERROR); no flash op attempted",
              s2 == [0x09] and not rx.ops() and rx.refused() == rx.refused0, st_names(s2))
        rx.finish()


def scenario_end_without_data():
    print("\n== IMG_END without any image data ==")
    for bank in (1, 2):
        rx = Rx(f"no-data-real-{bank}")
        rx.mem_dev(0x13000000 | bank, wrapped=False)
        rx.mem_dev(0xFE000000, wrapped=False)
        check(f"bank {bank}, firewall only: nothing reaches the flash", not rx.ops())
        rx.finish()
        rx = Rx(f"no-data-wrapped-{bank}")
        s0 = rx.mem_dev(0x13000000 | bank)
        s1 = rx.mem_dev(0xFE000000)
        check(f"wrapper, bank {bank}: refused (APP_ERROR), no flash op attempted",
              s0 == [0x10] and s1 == [0x09] and rx.refused() == rx.refused0 and not rx.ops(),
              st_names(s0 + s1))
        rx.finish()


def locked(rx):
    """suota_guard.c sg_locked (static, retention RAM)."""
    return rx.e.read(rx.e.elf.addr("sg_locked"), 1)[0]


def scenario_lock():
    print("\n== secure lock (SDK 6.0.24 feature, missing in 6.0.12): after a completed image only REBOOT ==")
    rx = Rx("lock")
    img = make_image(3000, seed="lock")
    sts = rx.upload(img, block=240)
    n_ops = len(rx.ops())
    s1 = rx.mem_dev(0x13000000)
    s2 = rx.mem_dev(0x13000002)
    s3 = rx.mem_dev(0xFE000000)
    s4 = rx.mem_dev(0xFF000000)
    check("upload completes, then every MEM_DEV except REBOOT gets LOCKED (0x19), no session, "
          "no flash op", sts[-1] == 0x02 and s1 == s2 == s3 == s4 == [0x19]
          and len(rx.ops()) == n_ops and fcall(rx.e, "flash_fw_suota_active") == 0
          and locked(rx) == 1,
          f"{st_names(sts[-1:])} then {st_names(s1 + s2 + s3 + s4)}")
    d = select_boot_bank(rx.flash)
    check("the completed image stays valid in bank 2", d.bank == 2 and d.headers[2].version == "9.9.9-emu",
          str(d))
    rx.finish()

    rx = Rx("lock-crc-error")
    img = make_image(3000, seed="lock2")
    bad = bytearray(img + bytes([xor_all(img) ^ 0x5A]))
    out = rx.mem_dev(0x13000000)
    rx.gpio_map(GPIO_MAP_BOARD)
    for pos in range(0, len(bad), 240):
        out += rx.block(bytes(bad[pos:pos + 240]))
    out += rx.mem_dev(0xFE000000)
    s1 = rx.mem_dev(0x13000000)
    check("IMG_END with a CRC error does not lock: a new session starts (IMG_STARTED)",
          out[-1] == 0x04 and s1 == [0x10] and locked(rx) == 0,
          f"{st_names(out[-1:])} then {st_names(s1)}")
    rx.mem_dev(0xFF000000)
    rx.finish()


def scenario_img_end_base():
    print("\n== IMG_END requires mem_base_add = our window start ==")
    rx = Rx("img-end-base")
    img = make_image(3000, seed="base")
    sts = rx.upload(img, block=240, img_end=False)
    rx.set_field("mem_base_add", 2)          # as if the header never reached our bank
    s1 = rx.mem_dev(0xFE000000)
    check("complete transfer but a wrong mem_base_add: IMG_END refused (APP_ERROR), no program",
          sts[-1] == 0x02 and s1 == [0x09] and not rx.outside_window()
          and rx.refused() == rx.refused0 and locked(rx) == 0,
          f"{st_names(s1)}, refused +{rx.refused() - rx.refused0}")
    rx.finish()


def scenario_aligned_end():
    end = WIN[1]
    size = WIN[1] - WIN[0] - 64                   # image ending exactly at the window end
    print(f"\n== an image that ends exactly at the end of our window, {end:#x} ==")
    # sdk: 0x20000 + 0x16000 = 0x36000, the start of a protected region; xiaomi: 0x4000 +
    # 0x17000 = 0x1B000, the window's 64 + 0x16000 bound. Whatever the receiver asks for
    # around that boundary, nothing from it on may change.
    img = make_image(size, seed="ii")
    nblk = (size + 64) // 512                 # data blocks; block nblk+1 = XOR byte only
    rx = Rx("aligned-real")
    sts = rx.upload(img, block=512, wrapped=False, stop_after=nblk, img_end=False)
    r_iii = rx.refused() - rx.refused0
    d_iii = rx.diag()
    sts += rx.block(bytes([xor_all(img)]), wrapped=False)
    r_ii = rx.refused() - rx.refused0 - r_iii
    d_ii = rx.diag()
    check(f"firewall only, last data block: no erase from {end:#x} on", r_iii == 1 and d_iii["last_addr"] == end
          and d_iii["last_op"] == OP_ERASE, f"refused {r_iii}, last {d_iii['last_addr']:#x}")
    check(f"firewall only, XOR-only block: no erase from {end:#x} on", r_ii == 1 and d_ii["last_addr"] == end
          and d_ii["last_op"] == OP_ERASE, f"refused {r_ii}, statuses {st_names(sts[-2:])}")
    check(f"{end:#x} sector (after our window) untouched", not rx.outside_window())
    rx.finish()

    rx = Rx("aligned-wrapped")
    sts = rx.upload(img, block=512)
    if size <= 0x16000:
        d = select_boot_bank(rx.flash)
        check("wrapper: XOR-only block handled without flash access (no 2nd refusal); upload"
              " completes (CMP_OK), nothing outside the window",
              sts[-1] == 0x02 and rx.refused() - rx.refused0 == 1 and not rx.outside_window(),
              f"{len(sts)} statuses, refused +{rx.refused() - rx.refused0}")
        check(f"the {size // 1024} KB image ending at {end:#x} boots from bank 2", d.bank == 2, str(d))
    else:
        check(f"wrapper: a {size}-byte image (> 0x16000, the bootloader could not load it)"
              " refused at its header block (INVAL_IMG_SIZE), nothing erased",
              sts == [0x10, 0x13] and not rx.ops(), st_names(sts))
    rx.finish()

    # inside the window: sector-aligned end at our bank + 0x2000 (an erase inside it is allowed)
    rx = Rx("aligned-inside")
    rx.upload(make_image(0x2000 - 64, seed="ii2"), block=512, wrapped=False, img_end=False)
    er = [op.addr for op in rx.ops() if op.kind == "erase"]
    check(f"firewall only, image end {BANK_B + 0x2000:#x}: an erase inside our bank is allowed", BANK_B + 0x2000 in er,
          " ".join(hex(a) for a in er))
    rx.finish()


def scenario_oversize():
    print("\n== image the bootloader could not load (code_size > 0x16000) ==")
    big = make_image(0x16000 + 1, seed="big")
    for name, flash, win in (("oversize", None, WIN),):
        rx = Rx(name, flash, win=win)
        sts = rx.upload(big, block=240)
        check("wrapper: header block refused (INVAL_IMG_SIZE 0x13) before any erase; session"
              " closed, window closed", sts == [0x10, 0x13] and not rx.ops()
              and fcall(rx.e, "flash_fw_suota_active") == 0, st_names(sts))
        d = select_boot_bank(rx.flash)
        check("our bank still boots", d.bank == 2 and d.crc_ok, str(d))
        rx.finish()
    rx = Rx("max-size")
    if WIN[1] - WIN[0] - 64 >= 0x16000:
        img = make_image(0x16000, seed="max")
        sts = rx.upload(img, block=512)
        d = select_boot_bank(rx.flash)
        check("an image of exactly 0x16000 bytes is accepted and boots", sts[-1] == 0x02
              and d.bank == 2 and d.headers[2].code_size == 0x16000, f"{st_names(sts[-1:])}; {d}")
    else:
        print(f"    (window {WIN[0]:#x}-{WIN[1]:#x} is shorter than 64 + 0x16000: skipped)")
    rx.finish()


def scenario_interrupted():
    print("\n== interrupted transfer (link lost mid-upload) ==")
    rx = Rx("interrupted")
    img = make_image(6000, seed="int")
    sts = rx.upload(img, block=512, stop_after=4)
    n_ops = len(rx.ops())
    pkt = make_image(600, seed="x")[:512]
    # what our firmware does on disconnect
    fcall(rx.e, "user_app_disconnect", rx.e.alloc(8))
    check("disconnect: receiver reset (mem_dev INVAL), firewall window closed, flash in deep power-down",
          rx.field("mem_dev") == 0x14 and fcall(rx.e, "flash_fw_suota_active") == 0 and rx.flash.dpd,
          f"img_idx was 4 blocks, mem_dev {rx.field('mem_dev'):#x}, dpd {rx.flash.dpd}")
    s = rx.block(pkt)
    check("wrapper: a late PATCH_DATA block after the disconnect: no session -> INVAL_MEM_TYPE,"
          " no flash op", s == [0x08] and len(rx.ops()) == n_ops, st_names(s))
    # stale SDK state (as stock would keep it) + real handler: only the firewall is left
    rx.set_field("mem_dev", 0x13)
    rx.set_field("mem_base_add", BANK_B)
    rx.set_field("suota_img_idx", 2048)
    rx.set_field("suota_image_len", len(img))
    rx.gpio_map(GPIO_MAP_BOARD)
    r0 = rx.refused()
    rx.block(pkt, wrapped=False)
    check("real handler with stale state after the session: firewall refuses its writes",
          rx.refused() > r0 and len(rx.ops()) == n_ops, f"refused +{rx.refused() - r0}")
    s = rx.mem_dev(0xFE000000)
    check("IMG_END after the disconnect refused", s == [0x09], st_names(s))
    check("our bank's header still not valid (bootloader keeps stock)",
          select_boot_bank(rx.flash).bank == 1)
    rx.finish()


def scenario_premature_end():
    print("\n== premature IMG_END ==")
    img = make_image(6000, seed="pre")
    rx = Rx("premature-wrapped")
    rx.upload(img, block=512, stop_after=3, img_end=False)
    s = rx.mem_dev(0xFE000000)
    check("wrapper: IMG_END before the whole image refused (APP_ERROR), validflag not set",
          s == [0x09] and rx.flash.data[BANK_B + 2] != 0xAA, st_names(s))
    rx.finish()
    rx = Rx("premature-real")
    rx.upload(img, block=512, stop_after=3, img_end=False, wrapped=False)
    crc = rx.field("crc_calc")
    s = rx.mem_dev(0xFE000000, wrapped=False)
    d = select_boot_bank(rx.flash)
    print(f"    real receiver: crc_calc {crc:#04x} -> {st_names(s)}; validflag "
          f"{rx.flash.data[BANK_B + 2]:#04x}; bootloader -> bank {d.bank}"
          " (inside our window the firewall allows a validflag write; the bootloader CRC check"
          " and the SUOTA layer are what stop a partial image)")
    check("real premature IMG_END: never boots a partial image (bootloader picks stock)",
          d.bank == 1, str(d))
    rx.finish()


def scenario_gpio_map():
    print("\n== GPIO map other than the board's SPI pins ==")
    bad = 0x20212223                            # P2_3/P2_2/P2_1/P2_0 (P2_0 = strap pin)
    rx = Rx("gpio-wrapped")
    rx.mem_dev(0x13000000)
    rx.gpio_map(bad)
    ev0 = len(rx.e.events)
    s = rx.block(make_image(600)[:512])
    modes = [ev for ev in rx.e.events[ev0:] if ev[0] == "mode" and ev[1] == 2]
    check("wrapper: block refused (INVAL_MEM_TYPE) before any P2 pin is reconfigured",
          s == [0x08] and not modes and not rx.ops(), f"{st_names(s)}, P2 mode changes {len(modes)}")
    rx.finish()
    rx = Rx("gpio-real")
    rx.mem_dev(0x13000000, wrapped=False)
    rx.gpio_map(bad)
    ev0 = len(rx.e.events)
    rx.block(make_image(600)[:512], wrapped=False)
    modes = sorted({(ev[1], ev[2]) for ev in rx.e.events[ev0:] if ev[0] == "mode" and ev[1] == 2})
    print(f"    real receiver reconfigures pins {['P%d_%d' % m for m in modes]} as SPI (the SUOTA"
          " layer's reason to refuse foreign maps)")
    rx.finish()


def scenario_not_ready():
    print("\n== MEM_DEV before this boot's background CRC check finished; instruction budgets ==")
    rx = Rx("not-ready", checked=False)
    bs0 = rx.boot_status()
    k0 = rx.timer_calls
    s = rx.mem_dev(0x13000000)
    check("MEM_DEV before the check: refused with NOT_READY (0x20), receiver reset, no flash "
          "op, background check started (one timer)", s == [ST_NOT_READY]
          and rx.field("mem_dev") == 0x14 and not rx.ops() and rx.timer_calls == k0 + 1
          and not bs0["flags"] & 0xC0, f"{st_names(s)}, timers +{rx.timer_calls - k0}, "
          f"flags {bs0['flag_names']}")
    s = rx.mem_dev(0x13000000)
    check("a second MEM_DEV while the check runs: NOT_READY again, no second timer",
          s == [ST_NOT_READY] and rx.timer_calls == k0 + 1, st_names(s))
    steps = rx.run_timers(count=True)
    other_len = struct.unpack_from("<I", rx.flash.data, BANK_A + 4)[0]
    bs = rx.boot_status()
    check(f"background check: {len(steps)} steps for the {other_len} B other bank, each < "
          f"{CHECK_STEP_BUDGET} instructions, then BOOT_STATUS bit6 (other CRC OK)",
          steps and max(steps) < CHECK_STEP_BUDGET and len(steps) >= other_len // 2048
          and bs["flags"] & 0x40 and not bs["flags"] & 0x80,
          f"max {max(steps) if steps else 0}, total {sum(steps)}, {bs['flag_names']}")
    sts, n = count_insns(rx.e, lambda: rx.mem_dev(0x13000000))
    check(f"MEM_DEV after the check: session starts (IMG_STARTED), the whole wrapper call "
          f"< {MEM_DEV_BUDGET} instructions", sts == [0x10] and n < MEM_DEV_BUDGET,
          f"{st_names(sts)}, {n} instructions")
    rx.mem_dev(0xFF000000)
    rx.finish()

    # the other bank's header changes after the check: its result no longer applies
    rx = Rx("not-ready-hdr")
    rx.flash.data[BANK_A + 12] ^= 0x01        # version string byte (header bytes 0..32)
    rx.initial = bytes(rx.flash.data)         # the reference for finish()
    k0 = rx.timer_calls
    s1 = rx.mem_dev(0x13000000)
    rx.run_timers()
    s2 = rx.mem_dev(0x13000000)
    check("other bank header changed after the check: NOT_READY and a new check; then the "
          "session starts", s1 == [ST_NOT_READY] and rx.timer_calls > k0 and s2 == [0x10],
          f"{st_names(s1)} then {st_names(s2)}")
    rx.mem_dev(0xFF000000)
    rx.finish()

    # an image header that is not CRC-checkable (empty other bank) needs no CRC of its
    # own, but then our bank's CRC decides (free other bank) and that one is missing
    rx = Rx("not-ready-free", build_flash(other_valid=False), win=STOCK_WIN,
            kept=(BANK_B, BANK_B + 0x10000), checked=False)
    s1 = rx.mem_dev(0x13000000)
    steps = rx.run_timers(count=True)
    s2 = rx.mem_dev(0x13000000)
    check("free other bank before the check: NOT_READY (our own CRC missing); after the "
          f"check ({len(steps)} steps, max {max(steps) if steps else 0} insns) the session "
          "goes into the free bank", s1 == [ST_NOT_READY] and s2 == [0x10]
          and rx.field("suota_image_bank") == 1 and steps and max(steps) < CHECK_STEP_BUDGET,
          f"{st_names(s1)} then {st_names(s2)}")
    rx.mem_dev(0xFF000000)
    rx.finish()


def scenario_preconditions():
    print("\n== self-OTA preconditions at SUOTAR_START ==")
    # other bank holds nothing bootable (CRC broken / header invalid): it is FREE, the
    # session goes into it and our running bank (the way back) is never touched
    for name, kw in (("free-crc", dict(other_crc_ok=False)),
                     ("free-invalid", dict(other_valid=False))):
        rx = Rx(name, build_flash(**kw), win=STOCK_WIN, kept=(BANK_B, BANK_B + 0x10000))
        s = rx.mem_dev(0x13000002)
        bs = rx.boot_status()
        check(f"{name}: other bank not bootable -> session forced into it (bank 1), window "
              f"{STOCK_WIN[0]:#x}-{STOCK_WIN[1]:#x}", s == [0x10]
              and rx.field("suota_image_bank") == 1, f"{st_names(s)}, bank {rx.field('suota_image_bank')}")
        if "crc" in name:
            check("... BOOT_STATUS flag bit7 (other CRC bad)", bs["flags"] & 0x80
                  and not bs["flags"] & 0x40, bs["flag_names"])
        rx.mem_dev(0xFF000000)
        s = rx.mem_dev(0x13000000)
        if "crc" in name:
            # its window was open: the CRC result of that bank was dropped
            check(f"{name}: after that session a new MEM_DEV gets NOT_READY (the free bank's "
                  "CRC result was dropped when its window opened)", s == [ST_NOT_READY],
                  st_names(s))
        else:
            # an invalid header needs no CRC: the session starts at once
            check(f"{name}: a new MEM_DEV starts at once (invalid header: no CRC needed)",
                  s == [0x10], st_names(s))
            rx.mem_dev(0xFF000000)
        rx.run_timers()
        img = make_image(5000, seed=name)
        sts = rx.upload(img, block=240)
        d = select_boot_bank(rx.flash)
        erases = [op.addr for op in rx.ops() if op.kind == "erase"]
        check(f"{name}: upload into the free bank completes, only its window erased",
              sts[-1] == 0x02 and erases and erases[0] == BANK_A and not rx.outside_window(),
              f"{st_names(sts[-1:])}, first erase {erases[0] if erases else None}")
        # SUOTA writes imageid = other + 1 = 1 > 0 (ours): the bootloader takes the new one
        check(f"{name}: bootloader boots the new image from bank 1 (our bank still valid as"
              " the fallback)", d.bank == 1 and d.headers[1].version == "9.9.9-emu"
              and d.headers[2].valid, str(d))
        rx.finish()

    # free other bank but OUR bank no longer matches its CRC: no session (the free bank
    # would be the only candidate and ours is not a proven way back)
    fl = build_flash(other_valid=False)
    d0 = select_boot_bank(fl)
    pay = d0.payload
    fl.data[BANK_B + 64 + 0x10] ^= 0x01           # flash copy of our code broken, RAM copy fine
    rx = Rx("free-own-crc", fl, payload=pay)
    s = rx.mem_dev(0x13000000)
    check("free other bank, our bank's CRC broken: refused (APP_ERROR), no session, no erase",
          s == [0x09] and fcall(rx.e, "flash_fw_suota_active") == 0 and not rx.ops(), st_names(s))
    rx.finish()

    # running code matches neither bank (e.g. loaded over SWD): own bank unknown
    fl = build_flash()
    fl.data[BANK_B + 64 + 0x4000] ^= 0xFF          # inside .text: running code != bank 2
    rx = Rx("pre-own-unknown", fl, payload=elf_payload(our_elf()))
    s = rx.mem_dev(0x13000000)
    bs = rx.boot_status()
    check("own bank unknown: refused (APP_ERROR), no erase", s == [0x09] and not rx.ops()
          and bs["own_bank"] == 0, f"{st_names(s)} reason {bs['reason_name']}")
    rx.finish()

    rx = Rx("pre-bank1-forced")
    s = rx.mem_dev(0x13000001)
    check("MEM_DEV bank 1 (stock bank) accepted but forced to our bank 2",
          s == [0x10] and rx.field("suota_image_bank") == 2,
          f"{st_names(s)}, bank {rx.field('suota_image_bank')}")
    rx.mem_dev(0xFF000000)
    rx.finish()


def scenario_real_dump():
    print("\n== real layout from the unit's flash dump: SUOTA into our bank 1 @ 0x4000 ==")
    fl = real_dump_flash(IMG_PATH.read_bytes())
    if fl is None:
        print("  [SKIP] flash dump not found")
        return
    stock_len = 64 + struct.unpack_from("<I", fl.data, 0x1F000 + 4)[0]
    win = suota_window(0x4000, 0x1F000)
    rx = Rx("real-dump", fl, win=win, kept=(0x1F000, 0x1F000 + stock_len), our_bank=1,
            boot_end=0x4000, checked=False)
    fcall(rx.e, "app_guard_check_start")
    steps = rx.run_timers(count=True)
    check(f"background CRC check of the 70 KB stock bank: {len(steps)} steps, each < "
          f"{CHECK_STEP_BUDGET} instructions", steps and max(steps) < CHECK_STEP_BUDGET,
          f"max {max(steps) if steps else 0}, total {sum(steps)}")
    bs = rx.boot_status()
    check("guard active on the real layout (own bank 1, offsets 0x4000/0x1F000)",
          bs["reason"] == 0 and bs["own_bank"] == 1 and bs["off1"] == 0x4000
          and bs["off2"] == 0x1F000, f"{bs['reason_name']} bank {bs['own_bank']}")
    s, n = count_insns(rx.e, lambda: rx.mem_dev(0x13000002))
    check(f"MEM_DEV bank 2 (stock) forced into our bank 1, window {win[0]:#x}-{win[1]:#x}, "
          f"< {MEM_DEV_BUDGET} instructions (was 8.4 M with the synchronous CRC: link loss)",
          s == [0x10] and rx.field("suota_image_bank") == 1 and n < MEM_DEV_BUDGET,
          f"{st_names(s)} bank {rx.field('suota_image_bank')}, {n} instructions")
    rx.mem_dev(0xFF000000)
    img = make_image(39796, version=b"0.1.1-emu", seed="real")
    sts = rx.upload(img, block=240)
    d = select_boot_bank(rx.flash)
    check("upload completes; erases/programs only in [0x4000, 0x1B000)",
          sts[-1] == 0x02 and not rx.outside_window(), st_names(sts[-1:]))
    check("bootloader boots the new image from bank 1 (imageid 5 >= stock 4), stock intact",
          d.bank == 1 and d.headers[1].version == "0.1.1-emu" and d.headers[1].imageid == 5
          and d.headers[2].version == "0097", str(d))
    check("product header 0x38000 never written", not [op for op in rx.ops()
          if op.addr < PRODUCT_HDR + 0x1000 and op.addr + op.length > PRODUCT_HDR])
    rx.finish()
    rx = Rx("real-dump-big", real_dump_flash(IMG_PATH.read_bytes()), win=win,
            kept=(0x1F000, 0x1F000 + stock_len), our_bank=1, boot_end=0x4000)
    sts = rx.upload(make_image(win[1] - win[0] - 64 + 1, seed="big"), block=240)
    check("an image longer than the window (would run into the stock bank) refused at the "
          "header block (INVAL_IMG_SIZE), nothing erased", sts == [0x10, 0x13] and not rx.ops(),
          st_names(sts))
    rx.finish()


def scenario_wrappers():
    print("\n== firewall wrappers called directly ==")
    rx = Rx("wrappers")
    e = rx.e
    r0 = rx.refused()
    rc = fcall(e, "__wrap_spi_flash_block_erase", BANK_B, 0x20) & 0xFF
    check("sector erase of our own bank outside a session: refused (-3)", rc == 0xFD and not rx.ops())
    buf = e.alloc(16)
    e.write(buf, b"\x00" * 16)
    rc = fcall(e, "__wrap_spi_flash_page_program", buf, BANK_B + 0x40, 16) & 0xFF
    check("16-byte program outside a session: refused", rc == 0xFD and not rx.ops())
    e.write(buf, b"\x00")
    rc = fcall(e, "__wrap_spi_flash_page_program", buf, BANK_A + 2, 1) & 0xFF
    check("1-byte program of the stock validflag: refused", rc == 0xFD and not rx.ops())
    got = e.alloc(4)
    e.write(got, b"\xff\xff\xff\xff")
    rc = fcall(e, "__wrap_spi_flash_write_data", buf, PRODUCT_HDR, 0, got) & 0xFF
    check("zero-length write_data: no-op (OK, nothing sent, never an erase)",
          rc == 0 and not rx.ops() and e.u16(got) == 0, f"rc {rc}")
    for addr, n in ((0x7FFFF, 2), (0x80000, 1), (0xFFFFFFF0, 0x20)):
        rc = fcall(e, "__wrap_spi_flash_read_data", buf, addr, n, got) & 0xFF
        check(f"read {addr:#x}+{n} beyond 0x80000 refused (driver length clamp underflow)",
              rc == 0xFD and e.u16(got) == 0)
    dg = rx.diag()
    check("DIAG: refusals counted, last = read beyond 0x80000 (op 6)",
          rx.refused() - r0 == 6 and dg["last_op"] == OP_READ, f"+{rx.refused() - r0} {dg['last_op_name']}")
    fcall(e, "app_flash_open")                  # wake the flash (it sleeps between accesses)
    rc = fcall(e, "__wrap_spi_flash_read_data", buf, 0x7FFF0, 16, got) & 0xFF
    check("read of the last 16 bytes allowed", rc == 0 and e.u16(got) == 16
          and e.read(buf, 16) == bytes(rx.flash.data[0x7FFF0:0x80000]), f"rc {rc}")
    fcall(e, "app_flash_close")
    cfg = e.elf.addr("spi_flash_cfg_env")
    small = e.alloc(12)
    e.write(small, struct.pack("<BxxxII", 1, 0xEF3012, 0x40000))
    fcall(e, "__wrap_spi_flash_configure_env", small)
    check("configure_env(chip_size 0x40000) keeps 0x80000", e.u32(cfg + 8) == 0x80000,
          f"{e.u32(cfg + 8):#x}")
    rx.finish()

    fl = build_flash(JEDEC_W25X20CL)
    rx = Rx("autodetect-w25x20", fl)
    e = rx.e
    fcall(e, "__wrap_spi_flash_auto_detect", e.alloc(4))
    check("auto_detect on W25X20CL (known 256 KB part) keeps chip_size 0x80000",
          e.u32(e.elf.addr("spi_flash_cfg_env") + 8) == 0x80000)
    names = sorted(n for n in e.elf.symbols if n.startswith("__wrap_spi_flash"))
    print(f"    linked wrappers: {', '.join(names)} (chip erase, status/config register,"
          " protection, power-mode, bare WREN wrappers are not linked: nothing references them;"
          " fw/tools/check_flash_wrap.py proves no code reaches the real functions)")
    rx.finish()


def scenario_dump():
    print("\n== DUMP handlers ==")
    if not our_elf().has("app_dump_request"):
        print("    (not in this build: DUMP is compiled for MINIMAL or DIAG_DUMP=1 only)")
        return
    rx = Rx("dump")
    e = rx.e
    req = e.alloc(8)
    out = e.alloc(256)
    op0 = len(rx.flash.opcodes)

    def request(region, off, n, raw=None):
        b = raw if raw is not None else struct.pack("<BIH", region, off, n)
        e.write(req, b)
        return fcall(e, "app_dump_request", req, len(b)) & 0xFF

    def chunks(cap=240):
        data, sts = b"", []
        for _ in range(4000):
            n = fcall(e, "app_dump_next", out, cap) & 0xFFFF
            if n == 0:
                break
            v = e.read(out, n)
            sts.append(v[0])
            data += v[5:]
        return sts, data

    st = request(0, 0x38000, 0x500)
    sts, data = chunks()
    check("flash 0x38000+0x500 (product header + hw record): data equals the flash",
          st == 0 and set(sts) == {0} and data == bytes(rx.flash.data[0x38000:0x38500]),
          f"{len(sts)} chunks")
    st = request(0, 0x7FF00, 0x100)
    sts, data = chunks(cap=20)
    check("flash last 256 bytes with a 23-byte MTU (15 B per chunk)", set(sts) == {0}
          and data == bytes(rx.flash.data[0x7FF00:0x80000]) and len(sts) == 18, f"{len(sts)} chunks")
    for region, off, n, want, name in ((0, 0x7FF00, 0x101, 3, "flash past 0x80000"),
                                       (0, 0x80000, 1, 3, "flash offset 0x80000"),
                                       (1, 0x1FFFF, 2, 3, "ROM past 128 KB"),
                                       (2, 0x10000, 1, 3, "OTP past 64 KB"),
                                       (4, 0, 1, 2, "region 4"),
                                       (0, 0, 0, 1, "length 0")):
        st = request(region, off, n)
        sts, data = chunks()
        check(f"{name}: status {want}, one error chunk without data", st == want and sts == [want]
              and not data, f"{st} {sts}")
    st = request(0, 0, 0, raw=b"\x00" * 6)
    check("6-byte request: status 1", st == 1)
    st = request(1, 0, 64)
    sts, data = chunks()
    check("ROM 0x07F00000: 64 bytes as mapped", set(sts) == {0} and data == e.read(0x07F00000, 64))
    st = request(2, 0xFE00, 64)
    sts, data = chunks()
    check("OTP header 0x07F8FE00 read (manual-read mode, controller back to standby)",
          st == 0 and set(sts) == {0} and data == e.read(0x07F8FE00, 64), f"{st} {sts}")
    st = request(3, 0, 600)
    sts, data = chunks()
    recs = [struct.unpack_from("<IH", data, i) for i in range(0, len(data), 6)]
    check("register table: records end with status 3 for a length past the table", st == 3)
    st = request(3, 0, 19 * 6)
    sts, data = chunks()
    recs = [struct.unpack_from("<IH", data, i)[0] for i in range(0, len(data), 6)]
    check("register table: 19 records (chip ID .. P2_DATA_REG, P20_MODE_REG)",
          st == 0 and recs[0] == 0x50003200 and 0x50003040 in recs and 0x50003046 in recs,
          ", ".join(f"{a:#x}" for a in recs[-3:]))
    ops = sorted(set(rx.flash.opcodes[op0:]))
    check("dump issued only read/JEDEC/status/power flash commands",
          set(ops) <= {0x03, 0x9F, 0x05, 0xAB, 0xB9} and not rx.ops(), " ".join(f"{o:02X}" for o in ops))
    rx.mem_dev(0x13000000)
    st = request(0, 0, 16)
    sts, _ = chunks()
    check("SUOTA session open: flash dump busy (status 4)", sts == [4], str(sts))
    rx.mem_dev(0xFF000000)
    rx.finish()


def main():
    print(f"build under test: {build_id()}")
    print(f"  {'MINIMAL' if is_minimal() else 'FULL'} build; suota_state layout {sorted(layout())}")
    print(f"  flash layout {EMU_LAYOUT}: stock @ {BANK_A:#x}, ours @ {BANK_B:#x}, window "
          f"{WIN[0]:#x}-{WIN[1]:#x}")
    scenario_positive()
    scenario_bad_bank()
    scenario_end_without_data()
    scenario_img_end_base()
    scenario_lock()
    scenario_aligned_end()
    scenario_oversize()
    scenario_interrupted()
    scenario_premature_end()
    scenario_gpio_map()
    scenario_not_ready()
    scenario_preconditions()
    scenario_wrappers()
    scenario_dump()
    scenario_real_dump()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    print(f"build under test: {build_id()}")
    for name, _, detail in failed:
        print(f"FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
