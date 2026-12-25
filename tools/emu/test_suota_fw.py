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
The lock and the message formats sit in front of that, so those scenarios send messages:
TaskRx to the application's SUOTAR handlers, Gatt to the profile task (a client's writes) and
to the GAPC handlers. In ROM mode scenario_client() runs the whole stack with a connected
client (fwboard.Client).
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

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)                # also under python -I
sys.path.append(os.path.join(HERE, "..", "ble"))

from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1,
                               UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R12)

from bootloader_model import select_boot_bank
from emu_core import RET_MAGIC, SYSRAM_BASE, ChipReset, EmuError, dwarf_lookup, pack_struct
from flashmodel import JEDEC_W25X20CL
from fwboard import (BOOT_END, ELF_PATH, EMU_LAYOUT, IMG_PATH, LLID_START, Client, MainLoop, Stack,
                     build_id, count_insns, default_handler, elf_payload, fcall, is_minimal,
                     msg_handler, new_emu, our_elf, stock_image, suota_window, system_init_native)
from fwstatus import decode_boot_status, decode_diag
from suota_proto import parse_image, with_other_timestamp
from test_boot_guard import (BANK_A, BANK_B, HWCFG, PRODUCT_HDR, PROTECTED, Device,
                             build_flash, real_dump_flash)
from test_rom import booted_emu

VERBOSE = "-v" in sys.argv
WIN = suota_window(BANK_B, BANK_A)         # our bank's SUOTA window
STOCK_WIN = suota_window(BANK_A, BANK_B)   # the other bank's (when it holds nothing bootable)
GPIO_MAP_BOARD = 0x05060300
NOT_ONE = -1                     # see one_status()
ST = {NOT_ONE: "not one status",
      0x02: "CMP_OK", 0x03: "SRV_EXIT", 0x04: "CRC_ERR", 0x06: "EXT_MEM_WRITE_ERR",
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
STATUS_WRITES = {0x01, 0x11, 0x31, 0x50}        # WRSR, its variants, volatile write enable
TIMESTAMP = 28                   # offset in an image header
MARKS = slice(33, 64)            # reserved bytes of an image header; the boot guard's marks
CLK_RADIO_REG, BLE_ENABLE = 0x50000008, 0x0080
ATT_ERR_LEN = 0x0D               # invalid attribute value length
ATT_ERR_NOT_SUPPORTED = 0x06     # request not supported
PASSED_ON = 0x5A                 # result of the ROM's ATT handler where a stub stands for it
CALL_REGS = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R12,
             UC_ARM_REG_LR)     # what a call may change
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


def one_status(statuses: list[int]) -> list[int]:
    """The answer to one step of an upload. An uploader takes exactly one status for it: with none it
    waits in vain, a second one it takes for the answer to its next step. Then NOT_ONE is added."""
    return statuses if len(statuses) == 1 else statuses + [NOT_ONE]


class Receiver:
    """The SUOTA receiver of our firmware in the emulator `e`: what a client writes to it, its
    answers, and what the flash got."""

    def __init__(self, e, flash, win=WIN, kept=None, boot_end=BOOT_END):
        self.e, self.flash = e, flash
        self.initial = bytes(flash.data)
        self.win = win               # window of the upload target bank
        # the bank that must survive: stock, or ours when the target is the other bank
        self.kept = kept or (BANK_A, BANK_A + 0x12000)
        self.boot_end = boot_end
        self.status: list[int] = []
        self.mem_info: list[int] = []
        e.stub(e.elf.addr("suotar_send_status_update_req"), "status",
               lambda em: self.status.append(em.arg(0) & 0xFF))
        e.stub(e.elf.addr("suotar_send_mem_info_update_req"), "mem_info",
               lambda em: self.mem_info.append(em.arg(0)))
        self.st_addr = e.elf.addr("suota_state")
        self.pd = e.elf.addr("suota_all_pd")
        self.log0 = len(flash.log)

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
        """The uploader's sequence, which stops at any status but the expected one; returns the
        statuses of the whole session, see one_status()."""
        out = one_status(self.mem_dev(0x13000000 | bank, wrapped))
        if out != [0x10]:
            return out
        self.gpio_map(GPIO_MAP_BOARD)
        data = img + bytes([xor_all(img)])
        pos = 0
        nblk = 0
        while pos < len(data):
            if stop_after is not None and nblk >= stop_after:
                return out
            chunk = data[pos:pos + block]
            st = one_status(self.block(chunk, wrapped))
            out += st
            pos += len(chunk)
            nblk += 1
            if st != [0x02]:
                return out
        if img_end:
            out += one_status(self.mem_dev(0xFE000000, wrapped))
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


class Rx(Receiver):
    """Our firmware booted (POR) on a flash, SUOTA receiver initialised; with checked=True
    (default) the background CRC check of the banks has run to the end, as on a device
    that has been up for a few seconds."""

    def __init__(self, name, flash=None, payload=None, win=WIN, kept=None, our_bank=2,
                 boot_end=BOOT_END, checked=True):
        self.name = name
        flash = flash or build_flash()
        if payload is None:
            d = select_boot_bank(flash)
            assert d.bank == our_bank, d
            payload = d.payload
        e = new_emu(payload, flash, power_on=True)
        super().__init__(e, flash, win, kept, boot_end)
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


class RunRx(Receiver):
    """The same receiver in a running boot, a test_recovery.Run `r` with a client: the clock goes
    on with everything else it does between the blocks."""
    BLOCK_MS = 250                      # from one block to the next: 512 bytes, 2 KB/s

    def __init__(self, r):
        super().__init__(r.e, r.dev.flash)
        self.r = r
        self.blocks: list[int] = []     # t of every block
        r.call("app_suotar_init")       # what app init does: mem_dev = INVAL

    def block(self, data, wrapped=True):
        self.blocks.append(self.r.now)
        out = super().block(data, wrapped)
        self.r.run_until(self.r.now + self.BLOCK_MS)
        return out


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


class Kernel:
    """The kernel's messages for handlers that are called directly: each gets a buffer, `sent`
    has (message id, destination, parameters) in the order of sending. Ids and message
    layouts come from the DWARF."""

    FILES = ("app_suotar_task.c", "suotar_task.c", "app_task.c", "app_gatt.c")
    IDS = ("SUOTAR_PATCH_MEM_DEV_IND", "SUOTAR_GPIO_MAP_IND", "SUOTAR_PATCH_LEN_IND",
           "SUOTAR_PATCH_DATA_IND", "TASK_ID_SUOTAR", "TASK_APP", "TASK_GATTC", "TASK_GAPC",
           "GATTC_WRITE_REQ_IND", "GATTC_WRITE_CFM", "GAPC_CMP_EVT", "GAPC_DISCONNECT_IND",
           "GAPC_DISCONNECT_CMD", "GAPC_DISCONNECT", "GAPC_UPDATE_PARAMS", "GAPC_ENCRYPT",
           "APP_CONNECTED", "SUOTA_IDX_PATCH_MEM_DEV_VAL", "SUOTA_IDX_GPIO_MAP_VAL",
           "SUOTA_IDX_PATCH_LEN_VAL", "SUOTA_IDX_PATCH_STATUS_NTF_CFG", "CUSTS1_ATT_INFO_REQ",
           "CUSTS1_ATT_INFO_RSP")
    STRUCTS = ("suotar_patch_mem_dev_ind", "suotar_gpio_map_ind", "suotar_patch_len_ind",
               "suotar_patch_data_ind", "suotar_env_tag", "gattc_write_req_ind",
               "gattc_write_cfm", "gapc_cmp_evt", "gapc_disconnect_ind", "ke_msg_handler",
               "ke_state_handler", "app_env_tag", "custs1_att_info_req", "custs1_att_info_rsp")
    SIZE = 64                           # of a message buffer
    dwarf = None

    def __init__(self, e):
        if Kernel.dwarf is None:
            Kernel.dwarf = dwarf_lookup(ELF_PATH, self.FILES, self.STRUCTS, self.IDS)
        self.e, (self.structs, self.ids) = e, Kernel.dwarf
        self.sent: list[tuple[int, int, bytes]] = []
        self.state = 0                  # of every task
        self.args = e.alloc(self.SIZE)
        free, allocated = [e.alloc(self.SIZE) for _ in range(4)], {}

        def alloc(em):
            assert em.arg(3) <= self.SIZE
            buf = free.pop()
            em.write(buf, bytes(em.arg(3)))
            allocated[buf] = em.arg(0) & 0xFFFF, em.arg(1) & 0xFFFF, em.arg(3)
            return buf

        def send(em):
            mid, dst, n = allocated.pop(em.arg(0))
            free.append(em.arg(0))
            self.sent.append((mid, dst, em.read(em.arg(0), n)))
        e.rom_impl("ke_msg_alloc", alloc)
        e.rom_impl("ke_msg_send", send)
        e.rom_impl("ke_state_get", lambda _em: self.state)
        e.rom_impl("ke_state_set", lambda _em: None)

    def param(self, struct_name: str, tail: bytes = b"", **values) -> int:
        """A message's parameters in memory, valid until the next call; the tail follows the
        last named member."""
        m = self.structs[struct_name]
        data = pack_struct(m, values)
        if tail:
            data = data[:max(m[k][0] + m[k][1] for k in values)] + tail
        # what a handler reads past the end is not zero
        self.e.write(self.args, data.ljust(self.SIZE, b"\xa5"))
        return self.args

    def get(self, struct_name: str, data: bytes, member: str) -> int:
        off, n = self.structs[struct_name][member]
        return int.from_bytes(data[off:off + n], "little")


class TaskRx(Rx):
    """The same receiver, but each write is a message to app_suotar_process_handler(), the
    application's side of the SUOTAR task: the secure lock is checked there."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.kernel = Kernel(self.e)
        # connected
        env, m = self.e.elf.addr("app_env"), self.kernel.structs["app_env_tag"]
        self.e.w8(env + m["conidx"][0], 0)

    def message(self, msg: str, struct_name: str, tail=b"", **values) -> list[int]:
        """The statuses that one message leads to."""
        k, e = self.kernel, self.e
        param = k.param(struct_name, tail, char_code=1, **values)
        sp = e.stack_top - 16
        e.w32(sp, sp + 8)               # 5th argument: where the result goes
        n = len(self.status)
        e.call(e.elf.addr("app_suotar_process_handler"), k.ids[msg], param, k.ids["TASK_APP"],
               k.ids["TASK_ID_SUOTAR"], sp=sp)
        return self.status[n:]

    def mem_dev(self, v, wrapped=True):
        return self.message("SUOTAR_PATCH_MEM_DEV_IND", "suotar_patch_mem_dev_ind", mem_dev=v)

    def gpio_map(self, v):
        return self.message("SUOTAR_GPIO_MAP_IND", "suotar_gpio_map_ind", gpio_map=v)

    def patch_len(self, n):
        return self.message("SUOTAR_PATCH_LEN_IND", "suotar_patch_len_ind", len=n)

    def patch_data(self, data):
        return self.message("SUOTAR_PATCH_DATA_IND", "suotar_patch_data_ind", tail=data,
                            len=len(data))

    def block(self, data, wrapped=True):
        out = self.patch_len(len(data)) if self.field("new_patch_len") != len(data) else []
        for i in range(0, len(data), 20):
            out += self.patch_data(data[i:i + 20])
        return out


class Gatt(TaskRx):
    """Also what lies before and beside: a client's writes at the SUOTAR profile task, the
    connection's events at the application."""
    HDL = 0x40                          # any first handle for the service

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        e, k = self.e, self.kernel
        m = k.structs["suotar_env_tag"]
        self.env = e.alloc(m["__size__"][0])
        e.write(self.env, pack_struct(m, {"prf_env": k.ids["TASK_APP"], "suota_shdl": self.HDL}))
        e.stub(e.elf.addr("prf_env_get"), "prf_env_get", lambda _em: self.env)
        e.rom_impl("attmdb_att_set_value", lambda _em: 0)
        e.rom_impl("gapc_get_conhdl", lambda _em: 0)

    def write(self, attribute: str, value: bytes) -> tuple[int, int]:
        """A write request: (ATT status, number of messages to the application)."""
        k, e = self.kernel, self.e
        k.state, n = 0, len(k.sent)     # SUOTAR_IDLE
        msg = k.ids["GATTC_WRITE_REQ_IND"]
        e.call(default_handler(e, k.structs, "suotar_default_handler", msg), msg,
               k.param("gattc_write_req_ind", value, handle=self.HDL + k.ids[attribute],
                       offset=0, length=len(value)),
               k.ids["TASK_ID_SUOTAR"], k.ids["TASK_GATTC"])
        new = k.sent[n:]
        answer, = (d for i, _, d in new if i == k.ids["GATTC_WRITE_CFM"])
        return k.get("gattc_write_cfm", answer, "status"), len(new) - 1

    def ntf_cfg(self) -> int:
        off, n = self.kernel.structs["suotar_env_tag"]["ntf_cfg"]
        return int.from_bytes(self.e.read(self.env + off, n), "little")

    def gapc(self, msg: str, struct_name: str, **values) -> str:
        """A message of the connection for the application: what came of it."""
        k, e = self.kernel, self.e
        k.state = k.ids["APP_CONNECTED"]
        table = "app_gap_process_handlers"
        func = msg_handler(e, k.structs, e.elf.addr(table), e.elf.size(table), k.ids[msg])
        try:
            with e.reset_expected():
                e.call(func, k.ids[msg], k.param(struct_name, **values), k.ids["TASK_APP"],
                       k.ids["TASK_GAPC"], max_insns=200_000)
        except EmuError:                # a fatal assert waits for the watchdog
            return "hang"
        return "reset" if e.resets else "ok"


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


def scenario_bank_choice():
    print("\n== verified image in the other bank: whatever bank the peer asks for, ours is written ==")
    for bank in (0, 1, 2):
        rx = Rx(f"bank-{bank}")
        img = make_image(5000, seed=f"bank{bank}")
        n = len(rx.flash.opcodes)
        sts = rx.upload(img, block=240, bank=bank)
        d = select_boot_bank(rx.flash)
        check(f"peer asks for bank {bank}: the image lands in our own bank 2 and boots, the other"
              " one is not touched", sts[-1] == 0x02 and rx.field("suota_image_bank") == 2
              and d.bank == 2 and d.headers[2].version == "9.9.9-emu" and d.headers[1].valid
              and not rx.outside_window(), f"{st_names(sts[-1:])}, {d}")
        ops = set(rx.flash.opcodes[n:])
        check(f"... no status register write in {len(rx.flash.opcodes) - n} flash commands, nothing"
              " refused", not ops & STATUS_WRITES and rx.refused() == rx.refused0,
              " ".join(f"{o:02X}" for o in sorted(ops)))
        rx.finish()


def scenario_header_marks():
    print("\n== reserved bytes of an uploaded header: no boot guard marks from outside ==")
    ours = bytearray(IMG_PATH.read_bytes())
    ours[TIMESTAMP] ^= 1                  # another timestamp: not the image in the flash
    for name, marks in (("byte 33 = 0x00", b"\x00" + b"\xff" * 30),
                        ("all attempts used, none survived", b"\x00" * 15 + b"\xff" * 16)):
        img = bytes(ours[:MARKS.start]) + marks + bytes(ours[MARKS.stop:])
        rx = Rx(f"marks-{marks.count(0)}")
        sts = rx.upload(img)
        hdr = bytes(rx.flash.data[BANK_B:BANK_B + 64])
        want = bytearray(img[:64])
        want[2], want[3], want[MARKS] = 0xAA, hdr[3], b"\xff" * 31
        check(f"{name}: stored as 0xFF, the other header bytes as sent", sts[-1] == 0x02
              and hdr == bytes(want), f"{st_names(sts[-1:])}, marks {hdr[MARKS].hex()}")
        rx.finish()
        dev = Device(rx.name, rx.flash)
        b = dev.boot(20.0, "sw")
        check(f"{name}: the image starts and stays, no rollback, this is its first attempt",
              b.ran_ours and not b.rollback_reset and dev.counters()[:2] == (1, 1),
              f"bank {b.bank}, rollback {b.rollback_reset}, attempts, survived {dev.counters()}")


def scenario_encrypted():
    print("\n== an encrypted image: we could not check its CRC, and its padding length would be lost ==")
    for flag in (0x01, 0xFF):
        rx = Rx(f"encrypted-{flag:02x}")
        img = bytearray(make_image(3000, seed="encrypted"))
        img[32] = flag
        sts = rx.upload(bytes(img), block=240)
        check(f"header byte 32 = {flag:#04x}: refused at the header block (INVAL_IMG_HDR), nothing"
              " erased, session closed", sts == [0x10, 0x12] and not rx.ops()
              and fcall(rx.e, "flash_fw_suota_active") == 0, st_names(sts))
        rx.finish()


def scenario_versions():
    print("\n== versions are not compared ==")
    for name, version in (("lower", b"0.0.0.1"), ("not x.y.z.k", b"0097"),
                          ("16 characters, no end", b"no-version-at-al")):
        rx = Rx(f"version-{version.decode()}")
        sts = rx.upload(make_image(3000, version=version, seed="version"), block=240)
        d = select_boot_bank(rx.flash)
        check(f"version {version.decode()} ({name}): accepted and boots", sts[-1] == 0x02
              and d.bank == 2 and bytes(rx.flash.data[BANK_B + 12:BANK_B + 28])
              == version.ljust(16, b"\0"), f"{st_names(sts[-1:])}, bank {d.bank}")
        rx.finish()


def scenario_same_image():
    print("\n== the image that is in the target bank already ==")
    img = bytearray(IMG_PATH.read_bytes())
    img[TIMESTAMP] ^= 1                 # our image, but not the one in the flash
    rx = Rx("same-image-first")
    sts = rx.upload(bytes(img))
    check("our image with another time stamp, same version: accepted", sts[-1] == 0x02,
          st_names(sts[-1:]))
    rx.finish()
    rx.flash.power_cycle()
    rx = Rx("same-image", rx.flash)     # it boots
    sts = rx.upload(bytes(img))
    check("after its first boot the same image again: refused at the header block (SAME_IMG_ERR 0x15),"
          " no erase, no program", sts == [0x10, 0x15] and not rx.ops() and rx.refused() == rx.refused0,
          f"{st_names(sts[:3])}, {len(rx.ops())} operations")
    img[TIMESTAMP] ^= 2
    sts = rx.upload(bytes(img), stop_after=2)
    check("... with another time stamp it is accepted again, in the same connection", sts == [0x10, 0x02, 0x02]
          and any(op.kind == "erase" for op in rx.ops()), st_names(sts))
    rx.finish()


def scenario_damaged_copy():
    print("\n== the other bank: a good header, one flipped bit in the code, and its image again ==")
    image = parse_image(stock_image())
    ours = IMG_PATH.stat().st_size
    rx = Rx("damaged-copy", build_flash(other_crc_ok=False), win=STOCK_WIN, kept=(BANK_B, BANK_B + ours))
    bs = rx.boot_status()
    check("BOOT_STATUS: the other bank is valid with this version, its CRC failed (bit7)",
          bs["other_valid"] and bs["other_version"] == image.info.version and bs["flags"] & 0x80,
          f"{bs['other_version']}, {bs['flag_names']}")
    sts = rx.upload(image.data)
    check("the exact copy: refused at the header block (SAME_IMG_ERR 0x15), no erase, no program",
          sts == [0x10, 0x15] and not rx.ops() and rx.refused() == rx.refused0,
          f"{st_names(sts[:3])}, {len(rx.ops())} operations")
    # the uploader goes on in the same connection
    s1, s2 = rx.mem_dev(0xFF000000), rx.mem_dev(0x13000000)
    check("... SERVICE_EXIT, then a new start: NOT_READY until the banks are checked again",
          s1 == [0x03] and s2 == [ST_NOT_READY] and not rx.ops(), f"{st_names(s1)}, {st_names(s2)}")
    rx.run_timers()
    sts = rx.upload(with_other_timestamp(image).data)
    got = bytes(rx.flash.data[BANK_A:BANK_A + len(image.data)])
    check("the copy with another build time: accepted, and the bank holds the code of the image",
          sts[0] == 0x10 and set(sts[1:]) == {0x02} and got[64:] == image.data[64:]
          and [i for i in range(4, 33) if got[i] != image.data[i]] == [TIMESTAMP], st_names(sts[-1:]))
    d = select_boot_bank(rx.flash)
    check("... the bootloader starts it from that bank, ours stays valid", d.bank == 1 and d.crc_ok
          and d.payload == image.data[64:] and d.headers[2].valid, str(d))
    rx.finish()


def scenario_slow_erase():
    print("\n== the flash is busy with an erase for 500 status reads ==")
    rx = Rx("slow-erase")
    # the receiver runs the scheduler while the flash is busy, if the radio is on
    rx.e.regs[CLK_RADIO_REG] = rx.e.regs.get(CLK_RADIO_REG, 0) | BLE_ENABLE
    scheduled, polls = [], []
    rx.e.rom_impl("rwip_schedule", lambda _em: scheduled.append(1))
    rx.flash.erase_polls = 500
    rx.flash.on_erase_poll = lambda: polls.append(1)
    img = make_image(9000, seed="slow")
    sts = rx.upload(img)
    erases = sum(op.kind == "erase" for op in rx.ops())
    d = select_boot_bank(rx.flash)
    check("upload completes and boots; every erase is waited for", sts[-1] == 0x02 and d.bank == 2
          and erases > 1 and len(polls) == 500 * erases, f"{erases} erases, {len(polls)} busy reads")
    check("the kernel's scheduler never runs inside the receiver", not scheduled,
          f"{len(scheduled)} times")
    rx.finish()

    rx = Rx("slow-erase-disconnect")
    rx.flash.erase_polls = 500
    polls = []
    rx.flash.on_erase_poll = lambda: polls.append(1)
    rx.upload(img, stop_after=1)
    base = rx.field("mem_base_add")
    fcall(rx.e, "user_app_disconnect", rx.e.alloc(8))       # it arrived during the erase
    check("a disconnect after a block with an erase: the block went to our bank, flash in deep"
          " power-down, nothing refused or ignored", len(polls) >= 500 and base == BANK_B
          and rx.flash.dpd and rx.refused() == rx.refused0 and not
          [op for op in rx.flash.log[rx.log0:] if op.kind == "ignored" and "busy" in op.detail],
          f"base {base:#x}, dpd {rx.flash.dpd}, refused +{rx.refused() - rx.refused0}")
    rx.finish()


def scenario_lock():
    print("\n== secure lock: after a completed image only REBOOT, until the reboot ==")
    rx = TaskRx("lock")
    img = make_image(3000, seed="lock")
    sts = rx.upload(img, block=240)
    n_ops, n_msg = len(rx.ops()), len(rx.kernel.sent)
    fields = "mem_dev", "gpio_map", "new_patch_len", "suota_block_idx", "suota_img_idx"
    before = [rx.field(f) for f in fields]
    check("upload through the task's handlers completes and locks", sts[-1] == 0x02
          and rx.field("suota_secure_lock") == 1, st_names(sts[-1:]))
    for name, fn in (("MEM_DEV, a new session", lambda: rx.mem_dev(0x13000000)),
                     ("MEM_DEV, bank 2", lambda: rx.mem_dev(0x13000002)),
                     ("IMG_END", lambda: rx.mem_dev(0xFE000000)),
                     ("EXIT", lambda: rx.mem_dev(0xFF000000)),
                     ("GPIO_MAP", lambda: rx.gpio_map(0x20212223)),
                     ("PATCH_LEN", lambda: rx.patch_len(20)),
                     ("PATCH_DATA", lambda: rx.patch_data(img[:20]))):
        st = fn()
        check(f"locked: {name} -> LOCKED (0x19), nothing starts", st == [0x19]
              and len(rx.ops()) == n_ops and fcall(rx.e, "flash_fw_suota_active") == 0
              and [rx.field(f) for f in fields] == before, st_names(st))
    st = rx.mem_dev(0xFD000000)
    check("locked: REBOOT passes and asks for the disconnect", st == []
          and rx.field("reboot_requested") == 1
          and [m[0] for m in rx.kernel.sent[n_msg:]] == [rx.kernel.ids["GAPC_DISCONNECT_CMD"]],
          st_names(st))
    d = select_boot_bank(rx.flash)
    check("the completed image stays valid in bank 2", d.bank == 2 and d.headers[2].version == "9.9.9-emu",
          str(d))
    rx.finish()

    rx = TaskRx("lock-crc-error")
    img = make_image(3000, seed="lock2")
    bad = bytearray(img + bytes([xor_all(img) ^ 0x5A]))
    out = rx.mem_dev(0x13000000)
    rx.gpio_map(GPIO_MAP_BOARD)
    for pos in range(0, len(bad), 240):
        out += rx.block(bytes(bad[pos:pos + 240]))
    out += rx.mem_dev(0xFE000000)
    s1 = rx.mem_dev(0x13000000)
    check("IMG_END with a CRC error does not lock: a new session starts (IMG_STARTED)",
          out[-1] == 0x04 and s1 == [0x10] and rx.field("suota_secure_lock") == 0,
          f"{st_names(out[-1:])} then {st_names(s1)}")
    rx.mem_dev(0xFF000000)
    rx.finish()

    rx = TaskRx("lock-flag-error")
    rx.upload(img, block=240, img_end=False)
    rx.flash.busy_left = 1000           # the driver refuses to write to a busy flash
    s1 = rx.mem_dev(0xFE000000)
    rx.flash.busy_left = 0
    check("valid flag not written: an error, the image is not valid, no lock", len(s1) == 1
          and s1 != [0x02] and rx.flash.data[BANK_B + 2] != 0xAA
          and rx.field("suota_secure_lock") == 0, st_names(s1))
    sts = rx.upload(img, block=240)
    d = select_boot_bank(rx.flash)
    check("... a new upload is allowed, completes and boots", sts[0] == 0x10 and sts[-1] == 0x02
          and d.bank == 2, f"{st_names(sts[:1] + sts[-1:])}, bank {d.bank}")
    rx.finish()


def scenario_write_lengths():
    print("\n== writes of a wrong length at the profile task ==")
    rx = Gatt("lengths")
    for attribute, size in (("SUOTA_IDX_PATCH_MEM_DEV_VAL", 4), ("SUOTA_IDX_GPIO_MAP_VAL", 4),
                            ("SUOTA_IDX_PATCH_LEN_VAL", 2), ("SUOTA_IDX_PATCH_STATUS_NTF_CFG", 2)):
        got = [rx.write(attribute, (b"\x01\x00\x00\x13" + bytes(4))[:n]) for n in range(size + 2)]
        name = attribute.removeprefix("SUOTA_IDX_")
        want = [(ATT_ERR_LEN, 0)] * (size + 2)
        want[size] = (0, 0 if attribute.endswith("NTF_CFG") else 1)
        check(f"{name}: only {size} bytes are accepted, every other length is refused and the"
              " application hears nothing", got == want, str(got))
        if attribute.endswith("NTF_CFG"):
            rx.write(attribute, b"\x00\x00")
            rx.write(attribute, b"\x01")
            check(f"{name}: a refused write leaves the configuration alone", rx.ntf_cfg() == 0,
                  f"{rx.ntf_cfg():#x}")
    check("nothing started", rx.field("mem_dev") == 0x14 and not rx.ops())
    rx.finish()


def scenario_connection_errors():
    print("\n== commands of the connection that end with an error ==")
    rx = Gatt("connection-errors")
    ids = rx.kernel.ids
    sts = rx.upload(make_image(3000, seed="reboot"), block=240)
    rx.mem_dev(0xFD000000)
    ok = sts[-1] == 0x02 and rx.field("reboot_requested") == 1
    for operation, status in (("GAPC_UPDATE_PARAMS", 0x43), ("GAPC_ENCRYPT", 0x9C),
                              ("GAPC_DISCONNECT", 0x43), ("GAPC_DISCONNECT", 0x9C)):
        if rx.e.resets:
            break
        got = rx.gapc("GAPC_CMP_EVT", "gapc_cmp_evt", operation=ids[operation], status=status)
        check(f"{operation} ends with {status:#04x}: no reset", ok and got == "ok", got)
    got = rx.gapc("GAPC_DISCONNECT_IND", "gapc_disconnect_ind", reason=0x13)
    check("the planned reboot follows the disconnect indication, flash awake", got == "reset"
          and len(rx.e.dpd_at_reset) == 1 and not rx.e.dpd_at_reset[0][1], f"{got}, {rx.e.resets}")
    rx.finish()


def scenario_attribute_info():
    print("\n== attribute info requests (behind the refusal of prepared writes) ==")
    rx = Rx("attribute-info")
    k = Kernel(rx.e)
    good = []
    for i in range(256):
        n = len(k.sent)
        fcall(rx.e, "user_catch_rest_hndl", k.ids["CUSTS1_ATT_INFO_REQ"],
              k.param("custs1_att_info_req", conidx=0, att_idx=i), k.ids["TASK_APP"], 20)
        (mid, _, d), = k.sent[n:]
        if mid != k.ids["CUSTS1_ATT_INFO_RSP"] or k.get("custs1_att_info_rsp", d, "att_idx") != i \
                or k.get("custs1_att_info_rsp", d, "status") == 0:
            good.append(i)
    check("the answer is an error for each of the 256 attribute indexes", not good, str(good[:5]))
    rx.finish()


def scenario_att_filter():
    """The filter in front of the ROM's handler of ATT PDUs, called as the jump table calls it.
    What the whole stack makes of it is in scenario_prepared_writes(), which needs the ROM."""
    print("\n== ATT filter called directly ==")
    rx = Rx("att-filter")
    e = rx.e
    errors, passed = [], []
    e.rom_impl("atts_send_error", lambda em: errors.append(tuple(em.arg(i) & 0xFFFF for i in range(4))))

    def rom_handler(em):
        passed.append((em.arg(0), em.arg(1)))
        return PASSED_ON
    e.rom_impl("atts_l2cc_pdu_recv_handler_func", rom_handler)
    ind = e.alloc(40)

    def pdu(conidx: int, data: bytes, length: int):
        """What comes of a PDU of `length` bytes on the air: result, error answers, PDUs passed on."""
        errors.clear()
        passed.clear()
        # status, remaining length, offset; length, channel; the unpacked fields
        e.write(ind, struct.pack("<5H", 0, 0, 0, length, Client.ATT_CHANNEL) + data)
        return fcall(e, "__wrap_atts_l2cc_pdu_recv_handler_func", conidx, ind), errors[:], passed[:]

    prepare = struct.pack("<BxHHH", 0x16, 0x1234, 0, 18) + bytes(18)
    got = {(c, n): pdu(c, prepare, n) for c in (0, 2) for n in (5, 6, 7, 23)}
    bad = {k: r for k, r in got.items() if r != (0, [(k[0], 0x16, 0x1234, ATT_ERR_NOT_SUPPORTED)], [])}
    check("Prepare Write, with a value or without: consumed, answered once with \"request not supported\""
          " for its handle and connection, the ROM's handler does not see it", not bad, str(bad or ""))
    on = (PASSED_ON, [], [(0, ind)])
    bad = {n: r for n in range(1, 5) if (r := pdu(0, prepare, n)) != on}
    check("... too short for opcode, handle and offset: left to the ROM's handler", not bad, str(bad or ""))
    # every other opcode, Execute Write (0x18) and commands among them
    bad = [op for op in range(256) if op != 0x16 and pdu(0, bytes([op]) + prepare[1:], 23) != on]
    check("every other opcode: passed on unchanged, the handler's result returned", not bad,
          " ".join(hex(op) for op in bad[:5]))
    rx.finish()


class Live:
    """ROM mode: the whole firmware up and advertising, a client connected to it."""
    UUIDS = {"mem_dev": "8082caa8-41a6-4021-91c6-56f9b954cc34",
             "gpio_map": "724249f0-5ec3-4b5f-8804-42345af08651",
             "patch_len": "9d84b9a3-000c-49d8-9183-855b673fda31",
             "patch_data": "457871e8-d516-4ca1-9116-57d0b17b9cb2",
             "status": "5f78df94-798c-46f5-990a-b3eb6a065c88"}

    def __init__(self):
        self.flash = build_flash()
        self.e = e = new_emu(select_boot_bank(self.flash).payload, self.flash, power_on=True)
        system_init_native(e)
        loop = MainLoop(e)
        loop.run_until(5_000_000)       # the background CRC check of the banks is over
        self.client = Client(e, loop)
        self.client.connect()
        self.attributes = self.client.attributes()
        by_uuid = {v[::-1].hex(): h for h, v in self.attributes.items()}
        self.hdl = {k: by_uuid[u.replace("-", "")] for k, u in self.UUIDS.items()}
        self.statuses()

    def statuses(self) -> list[int]:
        """The notified SUOTA statuses since the last call."""
        n, self.client.notified = self.client.notified, []
        return [v[0] for h, v in n if h == self.hdl["status"]]

    def upload(self, img: bytes, stop=lambda: False) -> list[int]:
        """What an uploader sends, up to the first status that is not the expected one; the
        statuses, see one_status(). stop(): asked after every block."""
        c, h = self.client, self.hdl
        c.write(h["status"] + 1, b"\x01\x00")
        c.write(h["mem_dev"], struct.pack("<I", 0x13000000))
        out = one_status(self.statuses())
        if out != [0x10]:
            return out
        c.write(h["gpio_map"], struct.pack("<I", GPIO_MAP_BOARD))
        data = img + bytes([xor_all(img)])
        size = 0
        for pos in range(0, len(data), 240):
            chunk = data[pos:pos + 240]
            if size != len(chunk):
                size = len(chunk)
                c.write(h["patch_len"], struct.pack("<H", size))
            for i in range(0, size, 20):
                c.post(c.write_req(h["patch_data"], chunk[i:i + 20], command=True))
                c.run(1)
            c.run(20)
            st = one_status(self.statuses())
            out += st
            if stop() or st != [0x02]:
                return out
        c.write(h["mem_dev"], struct.pack("<I", 0xFE000000))
        return out + one_status(self.statuses())


def scenario_client():
    print("\n== the whole stack with a connected client ==")
    lv = Live()
    e, c, h = lv.e, lv.client, lv.hdl
    active, mem_dev = e.elf.addr("conn_active"), e.elf.addr("suota_state") + layout()["mem_dev"][0]
    check("connected, the SUOTA service is there", e.u8(active) == 1 and len(lv.attributes) > 20,
          f"{len(lv.attributes)} attributes")

    short = {k: c.write(h[k], b"\x13" * n) for k, n in (("mem_dev", 3), ("gpio_map", 3), ("patch_len", 1))}
    short["status configuration"] = c.write(h["status"] + 1, b"\x01")
    check("short writes are answered with the length error, no session", set(short.values())
          == {ATT_ERR_LEN} and not lv.statuses() and e.u8(mem_dev) == 0x14, str(short))


def scenario_prepared_writes():
    print("\n== prepared (long) writes are refused before anything is stored ==")
    read = struct.pack("<BxH", 0x0A, 3)         # the device name
    name = b"LYWSD02-rec" if is_minimal() else b"LYWSD02-open"
    name_rsp = struct.pack("<BxH", 0x0B, len(name)) + name

    def good_read(answer):
        """0 for a Read Response with the device name; anything else as it is."""
        return 0 if answer and answer.startswith(name_rsp) else answer and answer[:24]

    lv = Live()
    c, bad = lv.client, {}
    for i in lv.attributes:
        for off in (0, 2):
            got = c.prepare(i, off, b"\x01\x00"), good_read(c.request(read))
            if got != (ATT_ERR_NOT_SUPPORTED, 0):
                bad[i, off] = got
        if (None, None) in bad.values():
            break                       # nothing is answered any more in this connection
    check("every attribute, with and without an offset: \"request not supported\", and the next"
          " request is served", len(lv.attributes) > 20 and not bad,
          f"{len(lv.attributes)} attributes, {len(bad)} wrong, statuses {set(bad.values())}")

    # the application's own timers take memory too, so the measure is a connection that sends
    # reads at the same moments
    def in_use() -> list[int]:
        """Bytes in use in each of the kernel's heaps."""
        return [lv.e.call(lv.e.rom.names["ke_get_mem_usage"] | 1, heap) for heap in range(4)]

    def same(a, b) -> bool:             # within the rounding of a block, less than one request
        return all(abs(x - y) <= 16 for x, y in zip(a, b))

    used, wrong = {}, {}
    for kind, want in (("read", 0), ("prepared", ATT_ERR_NOT_SUPPORTED)):
        lv = Live()
        e, c, h = lv.e, lv.client, lv.hdl
        # the attribute behind Service Changed (0x2A05): the stack serves it by itself
        changed, = (i + 1 for i, u in lv.attributes.items() if u == b"\x05\x2a")
        got = [c.prepare(i, 0, b"\x01\x00") if kind == "prepared" else good_read(c.request(read))
               for _ in range(30) for i in (changed, h["mem_dev"])]
        wrong[kind] = sorted({st for st in got if st != want}, key=str)
        used[kind] = [in_use()]
        for _ in range(30):
            c.post(c.write_req(h["patch_data"], b"\x01", command=True))
            c.run(20)
        used[kind].append(in_use())
    (r1, r2), (p1, p2) = used["read"], used["prepared"]
    check("many in a row, to the Service Changed configuration and to MEM_DEV: all refused, as much"
          " memory in use as after as many good reads", not any(wrong.values()) and same(r1, p1),
          f"{r1}, {p1}, wrong answers {wrong}")
    check("... write commands after them are handled as they come", same(r2, p2)
          and good_read(c.request(read)) == 0 and not e.resets, f"{r2}, {p2}")
    check("... no SUOTA session started", e.u8(e.elf.addr("suota_state") + layout()["mem_dev"][0])
          == 0x14 and 0x10 not in lv.statuses())

    c.out.clear()
    c.post(read)
    c.post(struct.pack("<BxHHH", 0x16, changed, 0, 1) + b"\x01")
    c.run()
    check("queued behind a read: both are answered", sorted(map(c.error, c.out))
          == [0, ATT_ERR_NOT_SUPPORTED], str([a[:5] for a in c.out]))
    check("Execute Write with nothing prepared, both flags: a good answer",
          [c.error(c.request(bytes([0x18, flag]))) for flag in (0, 1)] == [0, 0])
    st = c.write(changed, b"\x02\x00")
    got = c.request(struct.pack("<BxH", 0x0A, changed))
    check("an ordinary write to the Service Changed configuration is stored", st == 0
          and got is not None and got[2:6] == b"\x02\x00\x02\x00", f"{st}, {got and got[:6]}")
    sts = lv.upload(make_image(3000, seed="client"))
    check("an upload in the same connection completes", sts[:1] == [0x10] and sts[-1:] == [0x02],
          st_names(sts))


def scenario_short_prepared_writes():
    """From the link layer up: L2CAP judges the length of a PDU, not the ATT server."""
    print("\n== prepared writes of every length, as packets of the link layer ==")
    s = Stack(booted_emu()[1])
    whole = struct.pack("<BHH", 0x16, 3, 0) + b"\x01\x00"

    def answer(pdu: bytes) -> list[bytes]:
        s.case(s.connected)
        s.packet(LLID_START, struct.pack("<HH", len(pdu), 4) + pdu)
        s.run(20)
        return s.answers[:]
    got = {n: answer(whole[:n]) for n in range(1, len(whole) + 1)}
    invalid = {n: [a[:2] + a[-1:] for a in got[n]] for n in range(1, 5)}
    check("shorter than opcode, handle and offset: an invalid PDU", all(a == [b"\x01\x16\x04"]
          for a in invalid.values()), str(invalid))
    refusal = [struct.pack("<BBHB", 0x01, 0x16, 3, ATT_ERR_NOT_SUPPORTED)]
    check("complete, with a value or without: refused, the answer names the request and the"
          " handle", all(got[n] == refusal for n in range(5, len(whole) + 1)),
          str({n: got[n] for n in range(5, len(whole) + 1)}))


def scenario_client_disconnect():
    print("\n== the client goes away during an erase ==")
    lv = Live()
    e, c = lv.e, lv.client
    active, mem_dev = e.elf.addr("conn_active"), e.elf.addr("suota_state") + layout()["mem_dev"][0]

    # the event comes in at a status read in the middle of the driver's wait: a call that
    # queues it is put in front, then the interrupted function goes on
    refused = e.u16(e.elf.addr("ffw_refused"))
    status_read = e.elf.addr("spi_flash_read_status_reg")
    trace, saved, nested = [], {}, []
    e.probe(e.elf.addr("user_app_disconnect"), lambda _em: trace.append("disconnect"))
    e.probe(e.elf.addr("__wrap_app_suotar_img_hdlr"), lambda _em: trace.append("block"))
    e.probe(e.rom.names["rwip_schedule"], lambda em: nested.append(em.reg(UC_ARM_REG_LR))
            if em.reg(UC_ARM_REG_LR) & ~1 != RET_MAGIC else None)
    message = c.disconnect_message()

    def arrive(em):
        while saved:                    # back from the call
            em.uc.reg_write(*saved.popitem())
        if "arrived" in trace or not (lv.flash.erasing and 0 < lv.flash.busy_left < 400):
            return
        saved.update({reg: em.reg(reg) for reg in CALL_REGS})
        trace.append("arrived")
        em.uc.reg_write(UC_ARM_REG_R0, message)
        em.uc.reg_write(UC_ARM_REG_LR, status_read | 1)
        em.uc.reg_write(UC_ARM_REG_PC, em.rom.names["hci_send_2_host"] | 1)
    e.probe(status_read, arrive)
    e.probe(e.elf.addr("suotar_send_mem_info_update_req"), lambda _em: trace.append("block done")
            if trace and trace[-1] != "block done" else None)
    lv.flash.erase_polls = 500
    lv.upload(make_image(3000, seed="client"), stop=lambda: "arrived" in trace)
    c.run(500)
    i = trace.index("arrived") if "arrived" in trace else 0
    check("the peer disconnects during an erase: handled after the block, the scheduler does not"
          " run inside it", trace[i:i + 3]
          == ["arrived", "block done", "disconnect"] and not nested, f"{trace[i:i + 4]}, nested {len(nested)}")
    check("... session closed, flash in deep power-down, nothing refused",
          e.u8(active) == 0 and e.u8(mem_dev) == 0x14 and lv.flash.dpd and not e.resets
          and e.u16(e.elf.addr("ffw_refused")) == refused,
          f"dpd {lv.flash.dpd}, refused +{e.u16(e.elf.addr('ffw_refused')) - refused}")


def scenario_client_upload():
    print("\n== a client uploads an image and reboots ==")
    lv = Live()
    e, c, h = lv.e, lv.client, lv.hdl
    sts = lv.upload(make_image(3000, seed="client"))
    check("the upload completes", sts[:1] == [0x10] and sts[-1:] == [0x02],
          st_names(sts))
    c.write(h["mem_dev"], struct.pack("<I", 0x13000000))
    st = lv.statuses()
    check("... and locks the receiver", st == [0x19], st_names(st))
    c.write(h["mem_dev"], struct.pack("<I", 0xFD000000))
    c.run(200)
    check("REBOOT: no reset before the disconnect", not e.resets, str(e.resets))
    with e.reset_expected():
        c.disconnected()
        c.loop.run_until(e.now_us + 50_000, stop=lambda em: em.resets)
    d = select_boot_bank(lv.flash)
    check("the disconnect brings the reset, flash awake, and the new image boots", len(e.resets) == 1
          and not e.dpd_at_reset[0][1] and d.bank == 2 and d.headers[2].version == "9.9.9-emu",
          f"{e.resets}, {d}")
    ops = [op for op in lv.flash.log if op.kind in ("program", "erase", "wrsr")]
    outside = [op for op in ops if op.kind == "wrsr" or op.addr < WIN[0] or op.addr + op.length > WIN[1]]
    check("nothing written outside our bank's window", ops and not outside, f"{len(ops)} operations")


def scenario_client_abort():
    print("\n== a client aborts an upload before the boot is marked survived ==")
    lv = Live()
    e, c = lv.e, lv.client
    blocks = []
    lv.upload(make_image(3000, seed="client"), stop=lambda: len(blocks) == 3 or blocks.append(0))
    awake = not lv.flash.dpd
    ended = e.now_us
    # the connection was put in above the controller, which still advertises here and would refuse
    # the start at the disconnect: a boot without advertising is not marked survived
    e.stub(e.elf.addr("app_easy_gap_undirected_advertise_start"), "adv_start", lambda _em: None)
    c.disconnected()
    c.run(500)
    down = lv.flash.dpd
    checks = []
    e.probe(e.elf.addr("boot_guard_check_step"), lambda em: checks.append(em.now_us))
    c.loop.run_until(30_000_000)        # the guard timer, 15 s or 25 s after the reset
    check("awake during the upload, deep power-down after the disconnect and after the check that the"
          " guard timer starts", awake and down and ended < 15_000_000 and checks
          and lv.flash.dpd and not e.resets,
          f"dpd {not awake}, {down}, {lv.flash.dpd}; checks at {[t // 1000 for t in checks[:3]]} ms")


def scenario_img_end_base():
    print("\n== IMG_END requires mem_base_add = our window start ==")
    rx = Rx("img-end-base")
    img = make_image(3000, seed="base")
    sts = rx.upload(img, block=240, img_end=False)
    rx.set_field("mem_base_add", 2)          # as if the header never reached our bank
    s1 = rx.mem_dev(0xFE000000)
    check("complete transfer but a wrong mem_base_add: IMG_END refused (APP_ERROR), no program",
          sts[-1] == 0x02 and s1 == [0x09] and not rx.outside_window()
          and rx.refused() == rx.refused0 and rx.field("suota_secure_lock") == 0,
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


def scenario_flash_idle():
    print("\n== flash power: awake while SUOTA needs it, in deep power-down after that ==")
    img = make_image(6000, seed="idle")

    def power_downs(rx, since):
        return [op for op in rx.flash.log[since:] if op.kind == "power" and "B9" in op.detail]

    def disconnect(rx):
        fcall(rx.e, "user_app_disconnect", rx.e.alloc(8))

    def check_banks(rx):                # as the guard timer and a NOT_READY answer do
        fcall(rx.e, "app_guard_check_start")
        rx.run_timers()

    rx = Rx("idle-own")
    sts = rx.mem_dev(0x13000000)
    n = len(rx.flash.log)               # confirming the boot, before the window opens, may end in one
    awake = [not rx.flash.dpd]
    rx.gpio_map(GPIO_MAP_BOARD)
    for i in range(4):
        sts += rx.block(img[512 * i:512 * (i + 1)])
        check_banks(rx)                 # a pending background step between two blocks
        awake.append(not rx.flash.dpd)
    check("upload into our bank, a background step after every block: never in deep power-down",
          sts == [0x10] + [0x02] * 4 and all(awake) and not power_downs(rx, n),
          f"{st_names(sts)}, awake {awake}")
    rx.mem_dev(0x13000000)
    rx.gpio_map(GPIO_MAP_BOARD)
    sts = rx.block(img[:512])
    check("... a MEM_DEV that starts it again: the same", sts == [0x02] and not rx.flash.dpd
          and not power_downs(rx, n), st_names(sts))
    disconnect(rx)
    down = rx.flash.dpd
    check_banks(rx)
    check("link lost: deep power-down, also after the next background check", down and rx.flash.dpd,
          f"dpd {down}, then {rx.flash.dpd}")
    rx.finish()

    # the other bank's CRC is broken: it is free. The link is lost before the first block, so its
    # header is still there and its CRC result is the one that is missing
    rx = Rx("idle-free", build_flash(other_crc_ok=False), win=STOCK_WIN,
            kept=(BANK_B, BANK_B + 0x10000))
    sts = rx.upload(img, stop_after=0)
    disconnect(rx)
    down = [rx.flash.dpd]
    s = rx.mem_dev(0x13000000)
    down.append(rx.flash.dpd)
    disconnect(rx)
    down.append(rx.flash.dpd)
    rx.run_timers()
    down.append(rx.flash.dpd)
    check("upload into the free bank aborted, the next MEM_DEV gets NOT_READY and that client leaves:"
          " deep power-down after each step", sts == [0x10] and s == [ST_NOT_READY] and all(down),
          f"{st_names(s)}, dpd {down}")
    rx.finish()

    for name, end in (("idle-end", 0xFE000000), ("idle-exit", 0xFF000000)):
        rx = Rx(name)
        rx.upload(img, img_end=False)
        n = len(rx.flash.log)
        s = rx.mem_dev(end)
        check_banks(rx)
        if rx.e.elf.has("app_dump_request"):
            req, out = rx.e.alloc(8), rx.e.alloc(64)
            rx.e.write(req, struct.pack("<BIH", 0, PRODUCT_HDR, 16))
            fcall(rx.e, "app_dump_request", req, 7)
            while fcall(rx.e, "app_dump_next", out, 64) & 0xFFFF:
                pass
        awake = not rx.flash.dpd and not power_downs(rx, n)
        disconnect(rx)
        check(f"MEM_DEV {end:#x}, then background check and DUMP: awake until the disconnect, then deep"
              " power-down", s == [0x02 if end == 0xFE000000 else 0x03] and awake and rx.flash.dpd,
              f"{st_names(s)}, awake {awake}, dpd {rx.flash.dpd}")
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
    rx = Rx("gpio-at-end")
    rx.upload(make_image(3000, seed="gpio"), block=240, img_end=False)
    rx.gpio_map(bad)
    ev0, n_ops = len(rx.e.events), len(rx.ops())
    s = rx.mem_dev(0xFE000000)
    modes = [ev for ev in rx.e.events[ev0:] if ev[0] == "mode" and ev[1] == 2]
    check("map changed after the last block: IMG_END refused (INVAL_MEM_TYPE), no P2 pin"
          " reconfigured, no valid flag", s == [0x08] and not modes and len(rx.ops()) == n_ops
          and rx.flash.data[BANK_B + 2] != 0xAA, f"{st_names(s)}, P2 mode changes {len(modes)}")
    rx.finish()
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
    rc = fcall(e, "__wrap_spi_flash_block_erase_no_wait", BANK_B, 0x20) & 0xFF
    check("sector erase of our own bank outside a session: refused (-3)", rc == 0xFD and not rx.ops())
    buf = e.alloc(16)
    e.write(buf, b"\x00" * 16)
    rc = fcall(e, "__wrap_spi_flash_page_program", buf, BANK_B + 0x40, 16) & 0xFF
    check("16-byte program outside a session: refused", rc == 0xFD and not rx.ops())
    e.write(buf, b"\x00")
    rc = fcall(e, "__wrap_spi_flash_page_program", buf, BANK_A + 2, 1) & 0xFF
    check("1-byte program of the stock validflag: refused", rc == 0xFD and not rx.ops())
    got = e.alloc(4)

    def sized(name, data, addr, n) -> tuple[int, int]:
        """read_data or write_data: the return code and all 32 bits of *actual_size."""
        e.w32(got, 0xFFFFFFFF)
        return fcall(e, f"__wrap_spi_flash_{name}", data, addr, n, got) & 0xFF, e.u32(got)

    rc, n = sized("write_data", buf, PRODUCT_HDR, 0)
    check("zero-length write_data: no-op (OK, nothing sent, never an erase)",
          rc == 0 and not rx.ops() and n == 0, f"rc {rc}, actual {n:#x}")
    # sizes have 32 bits: the low 16 of the last one alone would be a good read
    for addr, size in ((0x7FFFF, 2), (0x80000, 1), (0xFFFFFFF0, 0x20), (0x7FFF0, 0x10010)):
        rc, n = sized("read_data", buf, addr, size)
        check(f"read {addr:#x}+{size:#x} beyond 0x80000 refused (driver length clamp underflow)",
              rc == 0xFD and n == 0, f"rc {rc:#x}, actual {n:#x}")
    dg = rx.diag()
    check("DIAG: refusals counted, last = read beyond 0x80000 (op 6)",
          rx.refused() - r0 == 7 and dg["last_op"] == OP_READ, f"+{rx.refused() - r0} {dg['last_op_name']}")
    fcall(e, "app_flash_open")                  # wake the flash (it sleeps between accesses)
    rc, n = sized("read_data", buf, 0x7FFF0, 16)
    check("read of the last 16 bytes allowed", rc == 0 and n == 16
          and e.read(buf, 16) == bytes(rx.flash.data[0x7FFF0:0x80000]), f"rc {rc}")
    fcall(e, "app_flash_close")
    cfg = e.elf.addr("spi_flash_cfg_env")
    r0, n = rx.refused(), len(rx.flash.opcodes)
    rc = fcall(e, "__wrap_spi_flash_configure_memory_protection", 0) & 0xFF
    check("protection NONE: OK, no flash command, not counted", rc == 0 and rx.refused() == r0
          and len(rx.flash.opcodes) == n, f"rc {rc:#x}, refused +{rx.refused() - r0}")
    for k, v in enumerate((0x04, 0x1C, 0xFF), 1):
        rc = fcall(e, "__wrap_spi_flash_configure_memory_protection", v) & 0xFF
        check(f"protection {v:#04x}: refused (-3) and counted, no flash command", rc == 0xFD
              and rx.refused() == r0 + k and len(rx.flash.opcodes) == n,
              f"rc {rc:#x}, refused +{rx.refused() - r0}")
    small = e.alloc(12)
    e.write(small, struct.pack("<BxxxII", 1, 0xEF3012, 0x40000))
    fcall(e, "__wrap_spi_flash_configure_env", small)
    check("configure_env(chip_size 0x40000) keeps 0x80000", e.u32(cfg + 8) == 0x80000,
          f"{e.u32(cfg + 8):#x}")

    # the same for writes, which only a session allows; the data is the image in SysRAM
    rx.mem_dev(0x13000000)
    fcall(e, "app_flash_open")
    r0, n_ops = rx.refused(), len(rx.ops())
    for size in (0x10010, 0x10000):         # the low 16 bits: 16 bytes in the window, none
        rc, n = sized("write_data", SYSRAM_BASE, WIN[1] - 0x1000, size)
        check(f"write {WIN[1] - 0x1000:#x}+{size:#x} in a session, beyond the window: refused, nothing"
              " programmed", rc == 0xFD and n == 0 and len(rx.ops()) == n_ops, f"rc {rc:#x}, actual {n:#x}")
    rc, n = sized("write_data", SYSRAM_BASE, WIN[0], 0x10010)
    check(f"write {WIN[0]:#x}+0x10010 in a session, inside the window: programmed to the last byte",
          rc == 0 and n == 0x10010 and sum(op.length for op in rx.ops()[n_ops:]) == n
          and rx.refused() == r0 + 2, f"rc {rc:#x}, actual {n:#x}, refused +{rx.refused() - r0}")
    fcall(e, "app_flash_close")
    rx.mem_dev(0xFF000000)
    rx.finish()

    fl = build_flash(JEDEC_W25X20CL)
    rx = Rx("autodetect-w25x20", fl)
    e = rx.e
    fcall(e, "__wrap_spi_flash_auto_detect", e.alloc(4))
    check("auto_detect on W25X20CL (known 256 KB part) keeps chip_size 0x80000",
          e.u32(e.elf.addr("spi_flash_cfg_env") + 8) == 0x80000)
    names = sorted(n for n in e.elf.symbols if n.startswith("__wrap_spi_flash"))
    print(f"    linked wrappers: {', '.join(names)} (chip erase, status/config register,"
          " power-mode, bare WREN wrappers are not linked: nothing references them;"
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
    scenario_bank_choice()
    scenario_header_marks()
    scenario_encrypted()
    scenario_versions()
    scenario_same_image()
    scenario_damaged_copy()
    scenario_slow_erase()
    scenario_write_lengths()
    scenario_connection_errors()
    scenario_attribute_info()
    scenario_att_filter()
    scenario_bad_bank()
    scenario_end_without_data()
    scenario_img_end_base()
    scenario_lock()
    scenario_aligned_end()
    scenario_oversize()
    scenario_interrupted()
    scenario_flash_idle()
    scenario_premature_end()
    scenario_gpio_map()
    scenario_not_ready()
    scenario_preconditions()
    scenario_wrappers()
    scenario_dump()
    if new_emu(elf_payload(our_elf()), None).rom is None:
        print("\n  [SKIP] the whole stack with a client: needs the ROM dump")
    else:
        scenario_client()
        try:
            scenario_prepared_writes()
        except ChipReset as ex:
            check("prepared writes: no reset", False, str(ex))
        scenario_short_prepared_writes()
        scenario_client_disconnect()
        scenario_client_abort()
        scenario_client_upload()
    scenario_real_dump()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    print(f"build under test: {build_id()}")
    for name, _, detail in failed:
        print(f"FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
