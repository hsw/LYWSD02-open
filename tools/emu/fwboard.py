# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""Board setup shared by the tests: our firmware (fw/out/lywsd02-open.elf, or the MINIMAL
recovery build lywsd02-rec.elf via LYWSD02_ELF) on an emulated DA14585 with the SPI
flash model on the SDK flash pins (CS = P0_3) and the other devices of the clock (devices.py).

How the SDK init problem is handled: instead of running main() (which needs the BLE
ROM), each emulated boot
  1. picks the bank with bootloader_model (flash reads through the SPI model) and copies
     that bank's payload to SysRAM 0x07FC0000, as the secondary bootloader does; a fresh
     Unicorn instance means all other RAM is zero, which is what the C startup leaves
     for .bss and the retained (zero-initialised) sections;
  2. calls the firmware's own periph_init() (patch_func stubbed: it only programs the
     ROM patch unit). periph_init runs spi_flash_configure_env(512 KB) and
     spi_initialize() exactly as on every wake-up, so no driver global is poked by hand;
     on its first call of a boot it also runs app_boot_early(): app_diag_early() and
     boot_guard_boot() (the attempt is recorded there, before kernel/BLE init);
  3. calls the functions under test in the order of user_app_init() and the timers.
Stubbed SysRAM functions (when present in the build; the MINIMAL / NO_PRINTF builds have
no arch_printf and no HAL): arch_printf (captured), patch_func (off mode only),
hal_delay_us/hal_delay_ms (recorded as markers, the fake clock advances).
ROM mode (rommodel): the app's arch_rom_init() runs right after the load (system_init
order: before periph_init), and patch_func() runs natively inside periph_init.

test_bootloader.py is the exception: there the clock's own bootloader loads the image, and
the firmware is entered at its reset vector (new_emu(rom_init=False)).
"""
from __future__ import annotations

import hashlib
import os
import struct
import zlib
from pathlib import Path
from typing import Callable

from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R2, UC_ARM_REG_SP
from unicorn.unicorn_const import UC_HOOK_CODE

import rommodel
from bootloader_model import CODE_OFFSET
from devices import Devices
from emu_core import (POR_TIMER_REG, REPO, RET_MAGIC, SYSRAM_BASE, SYSRAM_SIZE, Emu, ElfImage,
                      dwarf_lookup)
from flashmodel import Da14585Spi, SpiNorFlash, wire_cs

# LYWSD02_ELF / LYWSD02_IMG override the build under test (e.g. a frozen copy)
ELF_PATH = Path(os.environ.get("LYWSD02_ELF", REPO / "fw/out/lywsd02-open.elf")).resolve()
IMG_PATH = Path(os.environ.get("LYWSD02_IMG", ELF_PATH.with_suffix(".img")))
STOCK_IMG_PATH = Path(os.environ.get("STOCK_IMG", REPO / "stock/chameleon_plus_wf.img"))

# Bank offsets of the synthetic flash of the test benches: the stock image in bank 1
# (product header offset1), ours in bank 2 (offset2). test_bootloader.py puts the lower
# offset first instead, so there ours is bank 1 in the xiaomi layout.
#   LYWSD02_EMU_LAYOUT=sdk (default): 0x08000 / 0x20000, the SDK's 32 KB-bootloader layout;
#   LYWSD02_EMU_LAYOUT=xiaomi: the offsets of the real product header (0x4000, 0x1F000;
#     the Xiaomi bootloader is 0x18B0 bytes), ours at 0x4000, stock at 0x1F000 (the real
#     unit has the same offsets with ours in bank 1: see REAL_DUMP_PATH scenarios).
EMU_LAYOUT = os.environ.get("LYWSD02_EMU_LAYOUT", "sdk")
if EMU_LAYOUT == "xiaomi":
    STOCK_OFF, OUR_OFF = 0x1F000, 0x04000
elif EMU_LAYOUT == "sdk":
    STOCK_OFF, OUR_OFF = 0x08000, 0x20000
else:
    raise SystemExit(f"LYWSD02_EMU_LAYOUT={EMU_LAYOUT!r}: use sdk or xiaomi")
BOOT_END = min(0x6000, STOCK_OFF, OUR_OFF)      # bootloader placeholder [0, BOOT_END)
# flash dump of a real unit (first 256 KB; private, not in git): skipped when absent
REAL_DUMP_PATH = Path(os.environ.get("LYWSD02_DUMP")
                      or REPO / "dumps/flash_00000000_00040000.bin")
# the clock's own secondary bootloader (private, not in git): test_bootloader.py
BOOTLOADER_PATH = Path(os.environ.get("LYWSD02_BOOTLOADER")
                       or REPO / "dumps/bootloader_00000000_000018b0.bin")
PROTECTED_STARTS = (0x36000, 0x49000, 0x4C000)
POR_RESET_VALUE = 0x18        # POR_TIMER_REG after a power-on reset


def suota_window(off: int, other: int) -> tuple[int, int]:
    """SUOTA window of the bank at `off` (independent copy of ffw_suota_window(): up to the
    other bank, a protected region, 0x40000 or off + 0x17000, sector aligned)."""
    lim = min([0x40000, off + 0x17000] + [x for x in (other, *PROTECTED_STARTS) if x > off])
    return off, lim & ~0xFFF


CRC_BREAK_OFF = 0x1000        # code byte that with_header(break_crc=True) changes


def make_image(code: bytes, imageid: int, version: bytes, crc: int | None = None,
               encryption: int = 0) -> bytes:
    """A valid Dialog image header, then the code. crc: another CRC than the right one."""
    head = struct.pack("<2sBBII16sIB", b"pQ", 0xAA, imageid, len(code),
                       zlib.crc32(code) if crc is None else crc, version, 0, encryption)
    return head.ljust(CODE_OFFSET, b"\xff") + code


def stock_image() -> bytes:
    """The image in the other bank: the stock firmware if the user has put a copy at
    STOCK_IMG_PATH, else a stand-in with a valid Dialog header (same size and version
    string, pseudo-random code). The guard, the SUOTA checks and the bootloader model only
    look at the header, the CRC and the size, so the checks are the same."""
    if STOCK_IMG_PATH.is_file():
        return STOCK_IMG_PATH.read_bytes()
    code = b"".join(hashlib.sha256(b"stand-in %d" % i).digest() for i in range(70556 // 32 + 1))[:70556]
    return make_image(code, 0xFF, b"0097")


def with_header(img: bytes, valid: int | None = None, imageid: int | None = None,
                break_crc: bool = False) -> bytes:
    """The image with another valid flag, another image id or code that fails its CRC;
    everything that is not named stays as it is."""
    out = bytearray(img)
    if valid is not None:
        out[2] = valid
    if imageid is not None:
        out[3] = imageid
    if break_crc:
        out[CODE_OFFSET + CRC_BREAK_OFF] ^= 0x01
    return bytes(out)


_elf_cache: dict[Path, ElfImage] = {}


def our_elf() -> ElfImage:
    if ELF_PATH not in _elf_cache:
        _elf_cache[ELF_PATH] = ElfImage.load(ELF_PATH)
    return _elf_cache[ELF_PATH]


def elf_payload(elf: ElfImage) -> bytes:
    """The SysRAM image the ELF describes, from 0x07FC0000 (what the .bin holds)."""
    end = max(a + len(d) for a, d in elf.segments)
    buf = bytearray(end - SYSRAM_BASE)          # objcopy -O binary fills gaps with 0
    for a, d in elf.segments:
        buf[a - SYSRAM_BASE:a - SYSRAM_BASE + len(d)] = d
    return bytes(buf)


FLASH_PINS = ((0, 0), (0, 3), (0, 5), (0, 6))       # SPI bus and CS#


def fast_reads(e: Emu, elf: ElfImage, flash: SpiNorFlash):
    """Most of a boot's run time is the guard's CRC check of both banks, byte by byte through
    the SPI registers. So of a sequence of reads, each going on where the last one ended, only
    the first runs in the SDK's driver; the next ones copy the bytes and leave the same marks
    (opcodes, chip select edges). The driver runs again as soon as anything is different: the
    chip sleeps or is busy, another command came between, or the pins or the SPI set-up changed.
    Off: e.fast_reads = False, or LYWSD02_EMU_FAST_READS=off."""
    a = elf.addr("spi_flash_read_data") & ~1
    e.fast_reads = os.environ.get("LYWSD02_EMU_FAST_READS", "on") != "off"
    e.fast_read_count = 0
    last = [None]
    marks = [0x05, 0x03]                            # the driver reads the status first

    def hook(_uc, addr, _size, _ud):
        if addr != a:
            return
        buf, src, n, got = (e.arg(i) for i in range(4))
        state = (src, len(flash.opcodes), e.spi.ctrl, [e.gpio.mode[p] for p in FLASH_PINS])
        prev, end = last[0], src + n
        last[0] = (end, len(flash.opcodes) + 2, *state[2:])
        if not (e.fast_reads and state == prev and flash.opcodes[-2:] == marks and n
                and end <= flash.size and not (flash.dpd or flash.busy_left or flash.selected)):
            return
        e.write(buf, bytes(flash.data[src:end]))
        e.w32(got, n)
        flash.opcodes += marks
        flash.cs_transactions += 2
        e.events += [("gpio", 0, 3, 0), ("gpio", 0, 3, 1)] * 2
        e.fast_read_count += 1
        e._return(0)
    e.uc.hook_add(UC_HOOK_CODE, hook, begin=a, end=a)


def new_emu(payload: bytes, flash: SpiNorFlash | None, elf: ElfImage | None = None,
            power_on: bool = True, rom_init: bool = True) -> Emu:
    """The clock with all its devices working (Emu.devices, devices.py) and this flash.
    rom_init=False: leave arch_rom_init() to the firmware (a run from its reset vector)."""
    elf = elf or our_elf()
    e = Emu()
    if elf.has("__StackTop"):
        # the image's own stack (below RET_DATA): the default lies inside the retained
        # sections of current builds, and emulated calls would overwrite them
        e.stack_top = elf.addr("__StackTop")
    e.load_raw(SYSRAM_BASE, payload)
    e.devices = Devices(e)
    if power_on:
        e.regs[POR_TIMER_REG] = POR_RESET_VALUE
    if elf.has("arch_printf"):
        e.stub_printf(elf.addr("arch_printf"))
    if e.rom is None:
        e.stub(elf.addr("patch_func"), "patch_func", lambda _e: None)
    # ROM mode: patch_func runs natively (periph_init calls it) and programs the patch
    # unit model; arch_rom_init runs below, as system_init does before periph_init

    def delay_us(em: Emu):
        us = em.arg(0)
        em.events.append(("delay_us", us))
        em.now_us += us
    def delay_ms(em: Emu):
        ms = em.arg(0)
        em.events.append(("delay_us", ms * 1000))
        em.now_us += ms * 1000
    if elf.has("hal_delay_us"):
        e.stub(elf.addr("hal_delay_us"), "hal_delay_us", delay_us)
    if elf.has("hal_delay_ms"):
        e.stub(elf.addr("hal_delay_ms"), "hal_delay_ms", delay_ms)
    if elf.has("platform_reset_func"):          # SDK jump-table reset (SysRAM)
        e.stub(elf.addr("platform_reset_func"), "platform_reset_func",
               lambda em: em.request_reset("platform_reset_func()"))
    if flash is not None:
        e.attach_spi(Da14585Spi(flash))
        wire_cs(e, flash)
        if elf.has("spi_flash_read_data"):
            fast_reads(e, elf, flash)
        # every emulated reset records whether the flash is left in deep power-down
        e.dpd_at_reset = []
        e.reset_listeners.append(lambda how: e.dpd_at_reset.append((how, flash.dpd)))
    e.elf = elf
    if rom_init and e.rom is not None and elf.has("arch_rom_init"):
        # the app's own arch_rom_init(): zeroes the BLE EM + ROM variables up to
        # 0x07FD8000 and sets rom_func_addr_table, rom_cfg_table, gap_cfg_user, ...
        e.call(elf.addr("arch_rom_init"))
    return e


def build_id() -> str:
    """Path + md5 of the ELF and image under test."""
    return (f"{ELF_PATH} md5 {hashlib.md5(ELF_PATH.read_bytes()).hexdigest()}, "
            f"{IMG_PATH.name} md5 {hashlib.md5(IMG_PATH.read_bytes()).hexdigest()}")


def fcall(e: Emu, name: str, *args: int) -> int:
    return e.call(e.elf.addr(name), *args)


def msg_handler(e: Emu, structs: dict, table: int, size: int, msg_id: int) -> int:
    """The function for a message in a handler table of `size` bytes. structs: from the DWARF,
    with ke_msg_handler."""
    m = structs["ke_msg_handler"]
    entry, = (a for a in range(table, table + size, m["__size__"][0])
              if e.u16(a + m["id"][0]) == msg_id)
    return e.u32(entry + m["func"][0])


def default_handler(e: Emu, structs: dict, name: str, msg_id: int) -> int:
    """The same in the default handler `name` of a profile task (ke_state_handler)."""
    m, at = structs["ke_state_handler"], e.elf.addr(name)
    size = e.u16(at + m["msg_cnt"][0]) * structs["ke_msg_handler"]["__size__"][0]
    return msg_handler(e, structs, e.u32(at + m["msg_table"][0]), size, msg_id)


def count_insns(e: Emu, fn: Callable[[], int]) -> tuple[int, int]:
    """Run fn() (one or more Emu.call()s) and count the instructions it executes, ROM
    included; returns (fn's result, count). The code hook is removed afterwards (it slows
    the emulation down). Every flash read runs in the driver meanwhile."""
    n = [0]

    def hook(_uc, _addr, _size, _ud):
        n[0] += 1
    h = e.uc.hook_add(UC_HOOK_CODE, hook, begin=1, end=0)
    fast, e.fast_reads = getattr(e, "fast_reads", False), False
    try:
        r = fn()
    finally:
        e.fast_reads = fast
        e.uc.hook_del(h)
    return r, n[0]


def is_minimal(elf: ElfImage | None = None) -> bool:
    """MINIMAL (recovery) build: no application core."""
    return not (elf or our_elf()).has("app_main_periph_init")


def sym(e: Emu, name: str) -> int:
    """Address of a (possibly static) data symbol."""
    return e.elf.addr(name)


# ------------------------------------------------------------------------------------
# ROM mode: the SDK boot path and the main-loop scheduler, run natively
# ------------------------------------------------------------------------------------

# SysRAM SDK functions that system_init() reaches and that need hardware the bench does
# not model (each polls a status bit that never changes in the register file).
SYSINIT_STUBS = {
    "set_xtal16m_trim_value": "clock: XTAL16M trim settling polls the oscillator status; "
                              "no clock model",
    "hw_otpc_manual_read_on": "OTP: the OTP controller mode switch polls OTPC_STAT; no OTP "
                              "controller model",
    "hw_otpc_disable": "OTP: OTP controller power-down; no OTP controller model",
    "init_rand_seed_from_trng": "TRNG: polls the TRNG FIFO; no TRNG model (the seed stays)",
    "get_rc16m_count": "RF/clock: counts RC16M against XTAL16M with the reference counter "
                       "(polls); returns 0",
    "rf_calibration_585": "RF: radio calibration (polls the RF block); no radio model",
}


def stub_sysinit(e: Emu) -> dict[str, str]:
    """Stub SYSINIT_STUBS. Returns the stubs used: name -> reason."""
    used = {}
    for name, why in SYSINIT_STUBS.items():
        if e.elf.has(name):
            e.stub(e.elf.addr(name), name, lambda _e: 0)
            used[name] = why
    return used


def system_init_native(e: Emu) -> dict[str, str]:
    """ROM mode: run the SDK's own system_init() natively: watchdog, GPIO, reset cause,
    arch_rom_init, periph_init (patch_func, boot guard), ble_init (rwip_init: kernel,
    heaps, BLE host and controller init), app_init, user_app_init (real app_easy_timer
    -> ke_timer_set), lld_sleep_init. Returns the stubs used: name -> reason."""
    if e.rom is None:
        raise RuntimeError("system_init_native needs ROM mode")
    used = stub_sysinit(e)
    fcall(e, "system_init")
    return used


class MainLoop:
    """ROM mode: the main loop's BLE part. Each step runs the ROM scheduler
    (rwip_schedule: kernel events, messages, timers), advances the fake clock to the next
    armed BLE timer target (at most step_us, at least one 625 us slot), and delivers the
    BLE interrupt by calling the app's rwble_isr() when INTSTAT is set. No sleep: the
    app's sleep decision (rwip_sleep / arch_goto_sleep) is not run."""

    def __init__(self, e: Emu, step_us: int = 10_000):
        self.e = e
        self.step_us = step_us
        self.rwip_schedule = e.rom.names["rwip_schedule"] | 1
        self.isr = e.elf.addr("rwble_isr")
        self.steps = 0
        self.isr_calls = 0

    def run_until(self, t_us: int, stop: Callable[[Emu], bool] | None = None):
        e = self.e
        while e.now_us < t_us:
            e.call(self.rwip_schedule)
            if stop and stop(e):
                return
            nt = e.ble.next_target_us()
            nxt = min(t_us, e.now_us + self.step_us)
            if nt is not None:
                nxt = min(nxt, max(nt, e.now_us + 625))
            e.now_us = max(nxt, e.now_us + 1)
            e.ble.tick()
            if e.ble.intstat():
                self.isr_calls += 1
                e.call(self.isr)
            self.steps += 1


class Host:
    """ROM mode: the kernel's messages at the BLE host of the running firmware."""
    IDS: tuple[str, ...] = ()               # enumerators of the system library: self.ids
    KE_MSG_HDR = 12                         # next, id, destination, source, length

    def __init__(self, e: Emu, loop: MainLoop):
        self.e, self.loop = e, loop
        _, self.ids = dwarf_lookup(e.elf.path, ("system_library_585_586.c",), enumerators=self.IDS)
        self.rom = e.rom.names

    def run(self, ms: int = 50):
        self.loop.run_until(self.e.now_us + 1000 * ms)

    def message(self, mid: str, dst: int, src: int, param: bytes) -> int:
        """A new message with these parameters; the address of its parameters."""
        p = self.e.call(self.rom["ke_msg_alloc"] | 1, self.ids[mid], dst, src, len(param))
        self.e.write(p, param)
        return p

    def header(self, param: int) -> tuple[int, int, int, int]:
        """Id, destination, source and length of the message with its parameters at `param`."""
        return struct.unpack("<4H", self.e.read(param - self.KE_MSG_HDR + 4, 8))

    def sent_pdu(self, param: int, n: int) -> tuple[int, bytes]:
        """Channel and PDU (the ROM's unpacked form) of an L2CC_PDU_SEND_REQ."""
        return self.e.u16(param + 4), self.e.read(param + 6, n - 6)     # after: offset, length, channel

    def disconnect_message(self) -> int:
        """Disconnection Complete, the peer ended the connection: the argument for the ROM's
        hci_send_2_host()."""
        return self.message("HCI_EVENT", 0, 0x05, struct.pack("<BxHBx", 0, 0, 0x13))

    def disconnected(self):
        """The peer ended the connection: the event is queued, not yet handled."""
        self.e.call(self.rom["hci_send_2_host"] | 1, self.disconnect_message())


class Client(Host):
    """ROM mode: a central connected to the running firmware (conidx 0), after
    system_init_native() and a MainLoop run that got to advertising. The ROM's ATT server, the
    SDK's profile tasks and the application run natively. What is below ATT does not: the
    connection and its end are HCI events put in where the controller hands them to the host,
    a request is the message the L2CAP task sends to GATTC when a PDU has arrived, and a PDU
    that ATT hands to L2CAP is taken here and confirmed at once as sent.

    PDUs that go in are in the ROM's unpacked form (l2cc_pdu.h): the fields are aligned and a
    value has its length in front. Those that come out are kept in the same form."""

    IDS = ("HCI_LE_EVENT", "HCI_EVENT", "L2CC_PDU_RECV_IND", "L2CC_PDU_SEND_REQ",
           "L2CC_PDU_SEND_RSP", "TASK_GATTC", "TASK_L2CC")
    ATT_CHANNEL = 0x0004
    ERROR_RSP, NOTIFICATION = 0x01, 0x1B

    def __init__(self, e: Emu, loop: MainLoop):
        super().__init__(e, loop)
        self.out: list[bytes] = []          # PDUs sent, without the notifications
        self.notified: list[tuple[int, bytes]] = []             # (handle, value)
        e.probe(self.rom["ke_msg_send"], self._l2cap)

    def _l2cap(self, e: Emu):
        param = e.arg(0)
        mid, dst, src, n = self.header(param)
        if mid != self.ids["L2CC_PDU_SEND_REQ"]:
            return
        channel, pdu = self.sent_pdu(param, n)
        if channel != self.ATT_CHANNEL:
            pass                            # the clock's request for other connection parameters
        elif pdu[0] == self.NOTIFICATION:
            handle, size = struct.unpack_from("<HH", pdu, 2)
            self.notified.append((handle, pdu[6:6 + size]))
        else:
            self.out.append(pdu)
        # the same message goes back as the confirmation: status, code of the PDU
        e.write(param - self.KE_MSG_HDR + 4,
                struct.pack("<4H", self.ids["L2CC_PDU_SEND_RSP"], src, dst, n))
        e.write(param, struct.pack("<BB", 0, pdu[0]))

    def connect(self):
        """LE Enhanced Connection Complete: we are the slave, interval 30 ms, timeout 5 s."""
        event = struct.pack("<BBHBB6s6s6sHHHBx", 0x0A, 0, 0, 1, 0, bytes(range(1, 7)), bytes(6),
                            bytes(6), 24, 0, 500, 0)
        self.e.call(self.rom["hci_send_2_host"] | 1, self.message("HCI_LE_EVENT", 0, 0x3E, event))
        self.run()

    def post(self, pdu: bytes):
        """A PDU has arrived: queued, not yet handled."""
        self.e.call(self.rom["ke_msg_send"] | 1, self.message(
            "L2CC_PDU_RECV_IND", self.ids["TASK_GATTC"], self.ids["TASK_L2CC"],
            struct.pack("<5H", 0, 0, 0, len(pdu), 4) + pdu))

    def request(self, pdu: bytes, ms: int = 50) -> bytes | None:
        """The answer to a request, None if there is none."""
        self.out.clear()
        self.post(pdu)
        self.run(ms)
        assert len(self.out) <= 1, self.out
        return self.out[0] if self.out else None

    def attributes(self) -> dict[int, bytes]:
        """handle -> UUID (2 or 16 bytes, LSB first) of the whole database."""
        found, h = {}, 1
        while (r := self.request(struct.pack("<BxHH", 0x04, h, h)))[0] != self.ERROR_RSP:
            size, = struct.unpack_from("<H", r, 2)      # handle and UUID
            found[h], h = r[6:4 + size], h + 1
        return found

    @staticmethod
    def write_req(handle: int, value: bytes, command: bool = False) -> bytes:
        return struct.pack("<BxHH", 0x52 if command else 0x12, handle, len(value)) + value

    @staticmethod
    def error(answer: bytes | None) -> int | None:
        """The ATT status of an answer: 0 for a good one, None for no answer."""
        return None if answer is None else answer[4] if answer[0] == Client.ERROR_RSP else 0

    def write(self, handle: int, value: bytes) -> int | None:
        """A write request; its ATT status, None without an answer."""
        return self.error(self.request(self.write_req(handle, value)))

    def prepare(self, handle: int, offset: int, value: bytes) -> int | None:
        return self.error(self.request(struct.pack("<BxHHH", 0x16, handle, offset, len(value)) + value))


# Link layer
LLID_CONTINUE, LLID_START, LLID_CONTROL = 1, 2, 3
ALL_CHANNELS = b"\xff\xff\xff\xff\x1f"


class Stack(Host):
    """ROM mode: the firmware in `e` (booted, system_init not yet run) up to advertising, driven from
    the link layer up. There is no radio: what the receiver would leave behind is put in its place.
    case() goes back to a saved state (advertising, connected) and can switch ROM fixes off."""

    STATES = ("LLC_FREE", "LLC_CONNECTED", "LLC_MAP_UPD_WAIT_INSTANT", "LLC_STOPPING", "LLCP_WAIT_ACK")
    IDS = (*STATES, "LLM_ADVERTISING", "TASK_LLM", "TASK_LLC", "LLC_LLCP_TX_CFM", "TASK_GATTC",
           "L2CC_PDU_RECV_IND", "L2CC_PDU_SEND_REQ", "HCI_EVENT")
    # Members of structs that the image's DWARF does not describe (llc.h, l2cc.h, co_buf.h)
    LLC_DISC_REASON, L2CC_RECV, CO_BUF_RX_DESC, RX_DESC_SIZE = 0x4F, 0x04, 0x130, 10

    def __init__(self, e: Emu):
        system_init_native(e)
        super().__init__(e, MainLoop(e))
        self.loop.run_until(5_000_000)          # the background CRC check of the banks is over
        layout, _ = dwarf_lookup(e.elf.path, ("jump_table.c",), structs=("ea_elt_tag", "lld_evt_tag"))
        self.counter = layout["ea_elt_tag"]["env"][0] + layout["lld_evt_tag"]["counter"][0]
        self.all_fixes = e.patch_valid
        self.answers: list[bytes] = []          # what the ATT server hands to L2CAP
        self.requests: list[bytes] = []         # what L2CAP hands to the ATT server
        self.beyond: list[int] = []             # copies past the end of the packet's message
        self.calls: list[str] = []              # the watched functions that ran
        self.room = 0
        e.probe(self.rom["ke_msg_alloc"], self._alloc)
        e.probe(self.rom["ke_msg_send"], self._send)
        e.probe(self.rom["__aeabi_memcpy8"], self._copy)
        watched = {n: self.rom[n] for n in ("llc_terminate_ind_pdu_send", "llc_common_enc_change_evt_send")}
        watched |= {n: e.elf.addr(n) for n in ("PATCHED_llm_con_req_ind", "PATCHED_llc_ch_map_req_ind",
                                               "PATCHED_llc_data_ind_handler",
                                               "PATCHED_hci_acl_data_rx_handler")}
        for name, addr in watched.items():
            e.probe(addr, lambda _em, n=name: self.calls.append(n))
        self.advertising = self.save()
        # interval 1 s: the link is given up after six events without a packet, and none comes here
        self.connection_request(interval=800, timeout=3200)
        self.run(50)
        self.connected = self.save()

    # what the probes see -------------------------------------------------------------
    def _alloc(self, e):
        if e.arg(0) == self.ids["L2CC_PDU_RECV_IND"]:
            self.room = e.arg(3)

    def _send(self, e):
        mid, dst, _, n = self.header(e.arg(0))
        if mid == self.ids["L2CC_PDU_SEND_REQ"]:
            self.answers.append(self.sent_pdu(e.arg(0), n)[1][:5])
        elif mid == self.ids["L2CC_PDU_RECV_IND"] and dst & 0xFF == self.ids["TASK_GATTC"] & 0xFF:
            status, op, handle, size = struct.unpack("<B9xBxHH", e.read(e.arg(0), 16))
            self.requests.append(b"error" if status else
                                 struct.pack("<BH", op, handle) + e.read(e.arg(0) + 16, min(size, 32)))

    def _copy(self, e):
        """A copy that starts in the message of the packet and ends behind it is reported, not made."""
        at, n = e.arg(0), e.arg(2)
        l2cc = e.u32(e.elf.addr("l2cc_env"))
        msg = e.u32(l2cc + self.L2CC_RECV) if l2cc else 0
        if msg and self.room and msg <= at <= msg + self.room < at + n:
            self.beyond.append(at + n - msg - self.room)
            e.uc.reg_write(UC_ARM_REG_R2, 0)

    # states ------------------------------------------------------------------------------
    def save(self):
        e = self.e
        ble = {k: dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v
               for k, v in vars(e.ble).items() if k != "emu"}
        return e.read(SYSRAM_BASE, SYSRAM_SIZE), ble, dict(e.regs), e.now_us

    def case(self, state, off: int = 0):
        """Go on from a saved state, without the fixes in `off` (bits of PATCH_VALID)."""
        e = self.e
        ram, ble, regs, now = state
        e.write(SYSRAM_BASE, ram)
        for k, v in ble.items():
            setattr(e.ble, k, dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
        e.regs.clear()
        e.regs.update(regs)
        e.now_us = now
        e.patch_unit.write(rommodel.PATCH_VALID_OFF, 4, self.all_fixes & ~off)
        for seen in (self.answers, self.requests, self.beyond, self.calls):
            seen.clear()
        self.room = 0

    def state(self, task: str = "TASK_LLC") -> int:
        return self.e.call(self.rom["ke_state_get"] | 1, self.ids[task])

    def state_name(self) -> str:
        n = self.state()
        return next((s for s in self.STATES if self.ids[s] == n), str(n))

    @property
    def llc(self) -> int:
        return self.e.u32(self.e.elf.addr("llc_env"))

    def reason(self) -> int:
        return self.e.u8(self.llc + self.LLC_DISC_REASON)

    def app_connected(self) -> bool:
        return self.e.u8(self.e.elf.addr("conn_active")) != 0

    # what the receiver does -----------------------------------------------------------
    def receive(self, buf: int, header: int, pdu: bytes) -> int:
        """A PDU in receive buffer `buf`, old bytes (0xFF) behind it. Returns the descriptor."""
        e = self.e
        desc = e.u32(e.elf.addr("co_buf_env") + self.CO_BUF_RX_DESC) + self.RX_DESC_SIZE * buf
        e.write(desc + 4, struct.pack("<H", header | len(pdu) << 8))
        e.write(e.call(self.rom["co_buf_rx_buffer_get"] | 1, desc), pdu.ljust(40, b"\xff"))
        return desc

    def packet(self, llid: int, pdu: bytes, buf: int = 0):
        """A packet of the connection: queued for the link layer, not yet handled."""
        self.receive(buf, llid, pdu)
        self.e.call(self.rom["llc_cntl_rcv" if llid == LLID_CONTROL else "llc_data_rcv"] | 1, 0, buf)

    def connection_request(self, window=2, offset=4, interval=24, latency=0, timeout=500,
                           channels=ALL_CHANNELS, hop=7):
        """CONNECT_IND from a public address: addresses, access address, CRC start, the fields."""
        pdu = (bytes(range(1, 7)) + bytes(6) + b"\x12\x34\x56\x78" + b"abc"
               + struct.pack("<BHHHH", window, offset, interval, latency, timeout)
               + channels + bytes([hop | 1 << 5]))
        self.e.call(self.rom["llm_con_req_ind"] | 1, self.receive(0, 0x05, pdu))

    def schedule_until(self, n: int, act) -> bool:
        """One pass of the kernel, with act() just before it takes its n-th message, as an
        interrupt there would. False: there were not that many, act() did not run."""
        e, uc = self.e, self.e.uc
        uc.reg_write(UC_ARM_REG_SP, e.stack_top)
        uc.reg_write(UC_ARM_REG_LR, RET_MAGIC | 1)
        pc, take = self.loop.rwip_schedule, self.rom["ke_queue_extract"]
        for k in range(1, n + 1):
            e.run(pc, take)
            if uc.reg_read(UC_ARM_REG_PC) == RET_MAGIC:
                return False
            if k == n:
                before, top = uc.context_save(), e.stack_top
                e.stack_top = uc.reg_read(UC_ARM_REG_SP) - 8
                act()
                e.stack_top = top
                uc.context_restore(before)
            e.run(take | 1, RET_MAGIC, max_insns=1)         # past the stop address
            pc = uc.reg_read(UC_ARM_REG_PC) | 1
        return e.run(pc, RET_MAGIC) == "reached"

    def acknowledged(self):
        """The peer has acknowledged our link layer PDU."""
        self.e.call(self.rom["ke_msg_send"] | 1, self.message(
            "LLC_LLCP_TX_CFM", self.ids["TASK_LLC"], self.ids["TASK_LLC"], b""))
