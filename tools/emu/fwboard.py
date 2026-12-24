# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""Board setup shared by the tests: our firmware (fw/out/lywsd02-open.elf, or the MINIMAL
recovery build lywsd02-rec.elf via LYWSD02_ELF) on an emulated DA14585 with the SPI
flash model on the SDK flash pins (CS = P0_3).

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

from bootloader_model import CODE_OFFSET
from emu_core import REPO, SYSRAM_BASE, POR_TIMER_REG, Emu, ElfImage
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


def new_emu(payload: bytes, flash: SpiNorFlash | None, elf: ElfImage | None = None,
            power_on: bool = True, rom_init: bool = True) -> Emu:
    """rom_init=False: leave arch_rom_init() to the firmware (a run from its reset vector)."""
    elf = elf or our_elf()
    e = Emu()
    if elf.has("__StackTop"):
        # the image's own stack (below RET_DATA): the default lies inside the retained
        # sections of current builds, and emulated calls would overwrite them
        e.stack_top = elf.addr("__StackTop")
    e.load_raw(SYSRAM_BASE, payload)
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
        # every emulated reset records whether the flash is left in deep power-down
        e.resets = []
        e.reset_listeners.append(lambda how: e.resets.append((how, flash.dpd)))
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


def count_insns(e: Emu, fn: Callable[[], int]) -> tuple[int, int]:
    """Run fn() (one or more Emu.call()s) and count the instructions it executes, ROM
    included; returns (fn's result, count). The code hook is removed afterwards (it slows
    the emulation down)."""
    from unicorn import UC_HOOK_CODE
    n = [0]

    def hook(_uc, _addr, _size, _ud):
        n[0] += 1
    h = e.uc.hook_add(UC_HOOK_CODE, hook, begin=1, end=0)
    try:
        r = fn()
    finally:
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


def stub_sysinit(e: Emu, extra_stubs: dict[str, str] | None = None) -> dict[str, str]:
    """Stub SYSINIT_STUBS (and extra_stubs). Returns the stubs used: name -> reason."""
    used = {}
    for name, why in {**SYSINIT_STUBS, **(extra_stubs or {})}.items():
        if e.elf.has(name):
            e.stub(e.elf.addr(name), name, lambda _e: 0)
            used[name] = why
    return used


def system_init_native(e: Emu, extra_stubs: dict[str, str] | None = None) -> dict[str, str]:
    """ROM mode: run the SDK's own system_init() natively: watchdog, GPIO, reset cause,
    arch_rom_init, periph_init (patch_func, boot guard), ble_init (rwip_init: kernel,
    heaps, BLE host and controller init), app_init, user_app_init (real app_easy_timer
    -> ke_timer_set), lld_sleep_init. Returns the stubs used: name -> reason."""
    if e.rom is None:
        raise RuntimeError("system_init_native needs ROM mode")
    used = stub_sysinit(e, extra_stubs)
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
        while e.now_us < t_us and not e.reset_requested:
            e.call(self.rwip_schedule)
            if e.reset_requested or (stop and stop(e)):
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
