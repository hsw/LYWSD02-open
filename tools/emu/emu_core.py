# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""Shared Unicorn harness for the DA14585 (ARM Cortex-M0, Thumb).

What is emulated
  * the CPU (Unicorn / QEMU, Cortex-M0 model) running code in SysRAM 0x07FC0000-0x07FD7FFF;
  * peripherals at 0x50000000-0x5000FFFF through a Unicorn MMIO map: GPIO (P0..P3 data,
    set, reset and mode registers, with edge listeners), the SPI controller (via
    flashmodel.Da14585Spi), SYS_CTRL_REG (a software reset ends the run, see ChipReset),
    SYS_STAT_REG (every power domain reports "up"), GP_ADC_CTRL_REG (a conversion is over at
    once, its result comes from attach_adc(), else 0); every other register is a plain register file
    that accepts writes and reads back the last value written, plus the bits a test
    declares as always set (Emu.status_bits, e.g. a clock-ready flag);
  * the mask ROM, in one of two modes (rommodel.rom_config(), env LYWSD02_ROM):
    - off (no verified dump): 0x07F00000-0x07FBFFFF is NOT available: a code hook traps
      every instruction fetch in that range, runs a Python stub for the ROM symbol (a
      few are emulated: integer division, memcpy/memset/memclr/memcmp, 64-bit helpers;
      the rest are logged and return 0) and returns to LR;
    - rom: the verified 128 KB dump runs natively at 0x07F00000 (read-only + exec).
      Stubs (rommodel.ROM_STUBS / TRAMP_STUBS, each with its reason) are BKPT #0x5A in
      the in-emulator copy, handled in UC_HOOK_INTR; jump-table trampolines and patch
      hooks are dispatched the same way. The BLE core (0x40000000) and the patch unit
      (0x40080000) get register models. 0x07F20000-0x07FBFFFF stays trapped as in off
      mode (OTP window, RET_MAGIC).
  * the I2C master and two slaves (attach_i2c, i2cmodel.py) and the ADC input (attach_adc):
    fwboard.new_emu() connects them (devices.py). On a bare Emu the I2C registers are plain;
  * opt-in: SysRAM shown at address 0 as after boot (map_remap0), else address 0 is unmapped;
  * a guard in both modes: an MMIO register (outside the SPI flash controller) read
    POLL_LIMIT times with the same value and no MMIO write in between raises PollingLoop; a call that runs
    out of its instruction budget raises EmuError. Both name the PC and its symbol;
  * optional ROM-entry trace: LYWSD02_ROM_TRACE=1 (stderr) or =<file>.

Functions in SysRAM can be stubbed the same way (Emu.stub), e.g. arch_printf, delays,
app_easy_timer. Emu.call() runs one function with arguments and returns r0.

Not modelled: interrupts/NVIC, SysTick, the BLE core (off mode; see rommodel.BleCore), the radio, clocks, sleep, the
watchdog countdown (writes are accepted), UART output (arch_printf is stubbed instead).
"""
from __future__ import annotations

import ctypes
import os
import re
import struct
import sys
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable

from unicorn import (UC_ARCH_ARM, UC_HOOK_BLOCK, UC_HOOK_CODE, UC_HOOK_INTR,
                     UC_HOOK_MEM_INVALID, UC_HOOK_MEM_WRITE, UC_MODE_MCLASS, UC_MODE_THUMB,
                     UC_PROT_ALL, UC_PROT_EXEC, UC_PROT_READ, Uc, UcError)
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1,
                               UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP,
                               UC_CPU_ARM_CORTEX_M0)

import rommodel
from rommodel import (BKPT_STUB, PATCH_BASE, PATCH_CODE_ENTRIES, PATCH_ENTRIES, PATCH_TABLE,
                      ROM_LEN, ROM_STUBS, ROM_SYMBOLS_LDS, TRAMP_STUBS, BleCore, PatchUnit, RomImage)

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent

ROM_BASE, ROM_SIZE = 0x07F00000, 0x000C0000      # mask ROM + OTP window, all trapped
SYSRAM_BASE, SYSRAM_SIZE = 0x07FC0000, 0x00018000
PERIPH_BASE, PERIPH_SIZE = 0x50000000, 0x00010000
BLE_BASE, BLE_SIZE = 0x40000000, 0x00010000      # BLE core registers: plain RAM
SCS_BASE, SCS_SIZE = 0xE000E000, 0x00001000      # SysTick/NVIC/SCB: plain RAM

# Return address used by Emu.call(): inside the trapped ROM range, never a real symbol.
RET_MAGIC = 0x07FBFFF0

SYS_CTRL_REG = 0x50000012
SYS_STAT_REG = 0x50000014
POR_TIMER_REG = 0x50000042
GP_ADC_CTRL_REG, GP_ADC_START = 0x50001500, 0x0002
GP_ADC_CTRL2_REG, GP_ADC_RESULT_REG = 0x50001502, 0x5000150A
SPI_REGS = 0x50001200
I2C_REGS = 0x50001300
GPIO_REGS = 0x50003000
WATCHDOG_REG = 0x50003100

SW_RESET = 0x8000

# GPIO port register blocks (offset from 0x50003000). P3 sits at 0x80 on the DA14585.
GPIO_PORT_BASE = {0: 0x00, 1: 0x20, 2: 0x40, 3: 0x80}
GPIO_PORT_PINS = {0: 8, 1: 6, 2: 10, 3: 8}
MODE_BITS = 0x031F      # Pxy_MODE: direction and pull (bits 8, 9), function (bits 0..4)



class EmuError(RuntimeError):
    pass


class ChipReset(Exception):
    """The firmware reset the chip and the test did not expect it (Emu.reset_expected), or
    the test ran code on a chip that had been reset. Not an EmuError: a suite that takes
    those as a crash of the firmware must not take this as one."""


class PollingLoop(EmuError):
    """An MMIO register polled without progress (see Emu.poll_limit)."""


# Reads of one register returning one value, with no MMIO write in between, before the
# guard calls it a polling loop. The tests' legitimate loops stay far below this; a real
# hang reaches it within a few million instructions instead of the whole budget.
POLL_LIMIT = 200_000


# ------------------------------------------------------------------------------------
# symbols
# ------------------------------------------------------------------------------------

def load_rom_symbols(path: Path = ROM_SYMBOLS_LDS) -> dict[int, list[str]]:
    """ROM address (Thumb bit cleared) -> names, from the SDK da14585_symbols.lds."""
    out: dict[int, list[str]] = {}
    for line in path.read_text().splitlines():
        m = re.match(r"\s*([\w$]+)\s*=\s*(0x[0-9a-fA-F]+)\s*;", line)
        if m:
            out.setdefault(int(m.group(2), 16) & ~1, []).append(m.group(1))
    return out


@dataclass
class ElfImage:
    """Loadable segments + symbols of an ELF (our firmware)."""
    path: Path
    segments: list[tuple[int, bytes]]
    symbols: dict[str, list[tuple[int, int, str]]]   # name -> [(value, size, type)]

    @classmethod
    def load(cls, path: Path) -> "ElfImage":
        from elftools.elf.elffile import ELFFile
        with open(path, "rb") as f:
            elf = ELFFile(f)
            segs = []
            for seg in elf.iter_segments():
                if seg["p_type"] == "PT_LOAD" and seg["p_filesz"]:
                    segs.append((seg["p_paddr"], seg.data()))
            syms: dict[str, list[tuple[int, int, str]]] = {}
            for s in elf.get_section_by_name(".symtab").iter_symbols():
                if s.name:
                    syms.setdefault(s.name, []).append(
                        (s["st_value"], s["st_size"], s["st_info"]["type"]))
        return cls(path, segs, syms)

    def addr(self, name: str) -> int:
        """Unique symbol value (functions keep their Thumb bit)."""
        v = self.symbols.get(name)
        if not v:
            raise KeyError(f"symbol {name} not in {self.path.name}")
        vals = {x[0] for x in v}
        if len(vals) != 1:
            raise KeyError(f"symbol {name} is ambiguous: {[hex(x) for x in vals]}")
        return v[0][0]

    def has(self, name: str) -> bool:
        return name in self.symbols

    def size(self, name: str) -> int:
        return self.symbols[name][0][1]


def load_stock_functions(tsv: Path = HERE / "stock_symbols.tsv") -> dict[str, int]:
    """The few stock entry points test_eink_diff.py needs (name -> address, even)."""
    out: dict[str, int] = {}
    for line in tsv.read_text().splitlines():
        if line and not line.startswith("#"):
            addr, name = line.split("\t")[:2]
            out[name] = int(addr, 16)
    return out


# ------------------------------------------------------------------------------------
# GPIO
# ------------------------------------------------------------------------------------

class Gpio:
    """Px_DATA / Px_SET_DATA / Px_RESET_DATA / Pxy_MODE for ports 0..3.

    Output levels are the data latch. Listeners get (port, pin, level) on every change of
    a latched level (after a DATA, SET or RESET write); mode writes are reported to
    mode listeners. Reads of Px_DATA return the latch for output pins and `inputs` for
    the others."""

    def __init__(self, emu: "Emu"):
        self.emu = emu
        self.latch = {p: 0 for p in GPIO_PORT_BASE}
        self.mode = {(p, i): 0x0200 for p in GPIO_PORT_BASE for i in range(GPIO_PORT_PINS[p])}
        self.inputs = {p: 0 for p in GPIO_PORT_BASE}
        self.listeners: list[Callable[[int, int, int], None]] = []
        self.mode_listeners: list[Callable[[int, int, int], None]] = []

    def decode(self, off: int):
        for port, base in GPIO_PORT_BASE.items():
            rel = off - base
            if 0 <= rel < 6 + 2 * GPIO_PORT_PINS[port]:
                return port, rel
        return None, None

    @staticmethod
    def drives(mode: int) -> bool:
        """A pin in this mode (Pxy_MODE) has the level of its latch: it is an output, and its
        function (bits 0..4) is GPIO, not a peripheral."""
        return mode & MODE_BITS == 0x0300

    def is_output(self, port: int, pin: int) -> bool:
        return self.drives(self.mode[(port, pin)])

    def _set_latch(self, port: int, new: int):
        old = self.latch[port]
        self.latch[port] = new & 0xFFFF
        changed = old ^ new
        for pin in range(GPIO_PORT_PINS[port]):
            if changed & (1 << pin):
                for cb in self.listeners:
                    cb(port, pin, (new >> pin) & 1)

    def read(self, off: int) -> int | None:
        port, rel = self.decode(off)
        if port is None:
            return None
        if rel == 0:
            v = 0
            for pin in range(GPIO_PORT_PINS[port]):
                src = self.latch[port] if self.is_output(port, pin) else self.inputs[port]
                v |= src & (1 << pin)
            return v
        if rel in (2, 4):
            return 0
        pin = (rel - 6) // 2
        return self.mode[(port, pin)]

    def write(self, off: int, value: int) -> bool:
        port, rel = self.decode(off)
        if port is None:
            return False
        if rel == 0:
            self._set_latch(port, value)
        elif rel == 2:
            self._set_latch(port, self.latch[port] | value)
        elif rel == 4:
            self._set_latch(port, self.latch[port] & ~value)
        else:
            pin = (rel - 6) // 2
            self.mode[(port, pin)] = value & 0xFFFF
            for cb in self.mode_listeners:
                cb(port, pin, value & 0xFFFF)
        return True

    def level(self, port: int, pin: int) -> int:
        return (self.latch[port] >> pin) & 1


# ------------------------------------------------------------------------------------
# emulator
# ------------------------------------------------------------------------------------

@dataclass
class RomCall:
    addr: int
    names: list[str]
    lr: int
    args: tuple[int, int, int, int]


@dataclass
class Emu:
    rom_symbols: dict[int, list[str]] = field(default_factory=load_rom_symbols)
    strict_rom: bool = False           # unknown ROM call -> error instead of "return 0"
    max_insns: int = 20_000_000
    rom: RomImage | None | bool = True # True: per LYWSD02_ROM; False/None: off; or an image
    poll_limit: int = POLL_LIMIT
    timeout_s: float | None = None     # wall-clock limit per call() or run(); None: none

    def __post_init__(self):
        rommodel.announce()
        if self.rom is True:
            self.rom = rommodel.rom_config()[1]
        elif self.rom is False:
            self.rom = None
        uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M0)
        self.uc = uc
        self.ble: BleCore | None = None
        self.patch_unit: PatchUnit | None = None
        self._bkpt: dict[int, tuple[str, Callable[[], None]]] = {}
        self.rom_stub_reasons: dict[str, str] = {}
        self.tramp_calls: dict[str, int] = {}      # trampoline -> dispatch count (rom mode)
        if self.rom is not None:
            # the dump, read-only + exec; the rest of the window trapped as in off mode
            uc.mem_map(ROM_BASE, ROM_LEN, UC_PROT_READ | UC_PROT_EXEC)
            uc.mem_write(ROM_BASE, self.rom.data)
            uc.mem_map(ROM_BASE + ROM_LEN, ROM_SIZE - ROM_LEN)
            uc.mem_write(ROM_BASE + ROM_LEN, b"\xab\xbe" * ((ROM_SIZE - ROM_LEN) // 2))
        else:
            uc.mem_map(ROM_BASE, ROM_SIZE)
            # fill the ROM window with BKPT #0xAB so that a missed trap cannot run silently
            uc.mem_write(ROM_BASE, b"\xab\xbe" * (ROM_SIZE // 2))
        # SysRAM in a host buffer, so that map_remap0() can show it at address 0 too
        self._sysram = ctypes.create_string_buffer(SYSRAM_SIZE)
        uc.mem_map_ptr(SYSRAM_BASE, SYSRAM_SIZE, UC_PROT_ALL, ctypes.addressof(self._sysram))
        self.remap0_writes: list[tuple[int, int, int, int]] | None = None
        if self.rom is not None:
            self.ble = BleCore(self)
            uc.mmio_map(BLE_BASE, BLE_SIZE, self._ble_read, None, self._ble_write, None)
            self.patch_unit = PatchUnit(self._apply_patches)
            uc.mmio_map(PATCH_BASE, 0x1000, self._patch_read, None, self._patch_write, None)
        else:
            uc.mem_map(BLE_BASE, BLE_SIZE)
        uc.mem_map(SCS_BASE, SCS_SIZE)
        self.regs: dict[int, int] = {}            # plain peripheral register file
        self.unknown_regs: dict[int, int] = {}    # register -> access count (not modelled)
        self.status_bits: dict[int, int] = {}     # register -> bits the hardware keeps set
        self.gpio = Gpio(self)
        self.spi = None                           # flashmodel.Da14585Spi, attach_spi()
        self.i2c = None                           # i2cmodel.DwI2c, attach_i2c()
        self.adc = None                           # (ctrl, ctrl2) -> result, attach_adc()
        self.events: list[tuple] = []             # ordered trace: gpio edges, markers
        self.rom_calls: list[RomCall] = []
        self.printf: list[str] = []
        self.stubs: dict[int, tuple[str, Callable[["Emu"], int | None]]] = {}
        self.reset_requested = False              # the last run ended with a chip reset
        self.resets: list[str] = []               # every reset, never cleared
        self._reset_ok = False                    # reset_expected()
        self.reset_listeners: list[Callable[[str], None]] = []
        self.now_us = 0                           # fake clock, advanced by stubs
        # optional peripheral access trace: (kind "r"/"w", addr, value) per MMIO access
        # outside the SPI flash controller and GPIO model (set to a list to enable)
        self.mmio_log: list[tuple[str, int, int]] | None = None
        self._poll_v: dict[int, int] = {}         # guard: register -> last value read
        self._poll_n: dict[int, int] = {}         # guard: register -> same-value reads
        self._pending_error: EmuError | None = None
        uc.mmio_map(PERIPH_BASE, PERIPH_SIZE, self._mmio_read, None, self._mmio_write, None)
        trap_begin = ROM_BASE + (ROM_LEN if self.rom is not None else 0)
        uc.hook_add(UC_HOOK_CODE, self._rom_hook, begin=trap_begin, end=ROM_BASE + ROM_SIZE - 1)
        uc.hook_add(UC_HOOK_MEM_INVALID, self._invalid_hook)
        self._rom_impl = self._default_rom_impl()
        self.rom_trace: list[tuple[str, int, tuple]] | None = None
        self._trace_out = None
        tr = os.environ.get("LYWSD02_ROM_TRACE", "")
        if tr:
            self.rom_trace = []
            self._trace_out = sys.stderr if tr == "1" else open(tr, "a")
            if self.rom is not None:
                uc.hook_add(UC_HOOK_BLOCK, self._trace_block, begin=rommodel.ROM_CODE[0],
                            end=rommodel.ROM_CODE[1] - 1)
        if self.rom is not None:
            uc.hook_add(UC_HOOK_INTR, self._intr_hook)
            self._install_rom_stubs()
        self.gpio.listeners.append(lambda port, pin, lvl: self.events.append(
            ("gpio", port, pin, lvl)))
        self.gpio.mode_listeners.append(lambda port, pin, m: self.events.append(
            ("mode", port, pin, m)))

    # ---- memory helpers -------------------------------------------------------------
    def write(self, addr: int, data: bytes):
        self.uc.mem_write(addr, bytes(data))

    def read(self, addr: int, n: int) -> bytes:
        return bytes(self.uc.mem_read(addr, n))

    def u8(self, a): return self.read(a, 1)[0]
    def u16(self, a): return struct.unpack("<H", self.read(a, 2))[0]
    def u32(self, a): return struct.unpack("<I", self.read(a, 4))[0]
    def w8(self, a, v): self.write(a, bytes([v & 0xFF]))
    def w32(self, a, v): self.write(a, struct.pack("<I", v & 0xFFFFFFFF))

    def cstr(self, addr: int, limit: int = 256) -> str:
        out = bytearray()
        while len(out) < limit:
            b = self.read(addr + len(out), 1)[0]
            if b == 0:
                break
            out.append(b)
        return out.decode("latin-1")

    def reg(self, r): return self.uc.reg_read(r)
    def arg(self, i: int) -> int:
        if i < 4:
            return self.uc.reg_read((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)[i])
        return self.u32(self.uc.reg_read(UC_ARM_REG_SP) + 4 * (i - 4))

    # ---- loading --------------------------------------------------------------------
    def load_elf(self, img: ElfImage):
        for addr, data in img.segments:
            self.write(addr, data)

    def load_raw(self, addr: int, data: bytes):
        self.write(addr, data)

    # ---- peripherals ----------------------------------------------------------------
    def attach_spi(self, spi):
        self.spi = spi

    def map_remap0(self):
        """Show SysRAM at address 0 as well, as the chip does after boot
        (SYS_CTRL_REG.REMAP_ADR0 = SysRAM): a NULL-pointer access then lands in SysRAM
        (0x07FC0000 + addr) instead of stopping the run. Opt-in (stock: see
        rommodel.py); every write through the alias is recorded in remap0_writes as
        (addr, size, value, pc). Unicorn does not invalidate translated blocks at
        0x07FC0000 for a write through the alias, so code that has already run must not be
        replaced that way."""
        self.uc.mem_map_ptr(0, SYSRAM_SIZE, UC_PROT_ALL, ctypes.addressof(self._sysram))
        self.remap0_writes = []

        def on_write(uc, access, addr, size, value, _ud):
            self.remap0_writes.append((addr, size, value, uc.reg_read(UC_ARM_REG_PC)))
        self.uc.hook_add(UC_HOOK_MEM_WRITE, on_write, begin=0, end=SYSRAM_SIZE - 1)

    def attach_i2c(self, i2c):
        """Route the I2C registers (0x50001300-0x500013FF) to a model (i2cmodel.DwI2c);
        without one they are plain registers."""
        self.i2c = i2c

    def attach_adc(self, result: Callable[[int, int], int]):
        """result(GP_ADC_CTRL_REG, GP_ADC_CTRL2_REG) gives the result of each conversion."""
        self.adc = result

    def _poll_guard(self, addr: int, value: int):
        """Per register: reads returning the same value since the last MMIO write (a loop
        that polls several registers is caught too). The PC (exact inside an MMIO
        callback) is read only for the report: a reg_read per access would cost ~50%
        runtime on the flash-heavy suites."""
        if self._poll_v.get(addr) == value:
            n = self._poll_n[addr] = self._poll_n[addr] + 1
            if n >= self.poll_limit:
                # raised by call()/run_until() after the stop: an exception inside an MMIO
                # callback would only be printed by the Unicorn binding
                pc = self.uc.reg_read(UC_ARM_REG_PC)
                self._poll_v.clear()
                self._poll_n.clear()
                self._pending_error = PollingLoop(
                    f"MMIO polling loop: pc={pc:#x} ({self.symbolize(pc)}) read {addr:#x} "
                    f"= {value:#x} {self.poll_limit} times with no MMIO write")
                self.uc.emu_stop()
        else:
            self._poll_v[addr] = value
            self._poll_n[addr] = 1

    def probe(self, addr: int, fn: Callable[["Emu"], None]):
        """Call fn(emu) whenever execution reaches `addr` (Thumb bit ignored); the code
        runs on unchanged (an observation point, unlike stub())."""
        a = addr & ~1

        def hook(uc, address, size, _ud):
            if address == a:
                fn(self)
        self.uc.hook_add(UC_HOOK_CODE, hook, begin=a, end=a)

    def _mmio_read(self, uc, off, size, _ud):
        addr = PERIPH_BASE + off
        if self.spi is not None and SPI_REGS <= addr < SPI_REGS + 0x10:
            return self.spi.read(addr - SPI_REGS)     # modelled device: not guarded
        if self.i2c is not None and I2C_REGS <= addr < I2C_REGS + 0x100:
            v = self.i2c.read(addr - I2C_REGS)
            if self.mmio_log is not None:
                self.mmio_log.append(("r", addr, v))
            self._poll_guard(addr, v)
            return v
        v = self._mmio_read_value(addr, size)
        self._poll_guard(addr, v)
        return v

    def _mmio_read_value(self, addr, size):
        if GPIO_REGS <= addr < GPIO_REGS + 0x100:
            v = self.gpio.read(addr - GPIO_REGS)
            if v is not None:
                if self.mmio_log is not None and addr - GPIO_REGS in GPIO_PORT_BASE.values():
                    self.mmio_log.append(("r", addr, v))    # Px_DATA: the levels of the pins
                return v
        if addr == SYS_STAT_REG:
            return 0x00FF            # every power domain up, XTAL settled
        def reg16(a):
            return self.regs.get(a, 0) | self.status_bits.get(a, 0)
        if self.mmio_log is not None:
            self.mmio_log.append(("r", addr, reg16(addr)))
        if addr not in self.regs and addr not in self.status_bits:
            self.unknown_regs[addr] = self.unknown_regs.get(addr, 0) + 1
        return reg16(addr) | (reg16(addr + 2) << 16 if size == 4 else 0)

    def _mmio_write(self, uc, off, size, value, _ud):
        if self._poll_v:
            self._poll_v.clear()
            self._poll_n.clear()
        addr = PERIPH_BASE + off
        if self.spi is not None and SPI_REGS <= addr < SPI_REGS + 0x10:
            self.spi.write(addr - SPI_REGS, value & 0xFFFF)
            return
        if self.i2c is not None and I2C_REGS <= addr < I2C_REGS + 0x100:
            if self.mmio_log is not None:
                self.mmio_log.append(("w", addr, value))
            self.i2c.write(addr - I2C_REGS, value & 0xFFFF)
            return
        if GPIO_REGS <= addr < GPIO_REGS + 0x100:
            n = len(self.events)
            if self.gpio.write(addr - GPIO_REGS, value):
                if self.mmio_log is not None and len(self.events) == n:
                    self.mmio_log.append(("w", addr, value))    # no change: not in events
                return
        if self.mmio_log is not None:
            self.mmio_log.append(("w", addr, value))
        # the register is the upper half of its word: a wider or narrower write reaches it too
        word = (value & ((1 << 8 * size) - 1)) << 8 * (addr & 3)
        if addr & ~3 == SYS_CTRL_REG & ~3 and word >> 16 & SW_RESET:
            self.request_reset("SYS_CTRL_REG.SW_RESET")
        if addr == GP_ADC_CTRL_REG:
            if value & GP_ADC_START and self.adc is not None:
                self.regs[GP_ADC_RESULT_REG] = self.adc(value, self.regs.get(GP_ADC_CTRL2_REG, 0))
            value &= ~GP_ADC_START      # done; else the driver polls until its timeout
        if size == 4:
            self.regs[addr] = value & 0xFFFF
            self.regs[addr + 2] = (value >> 16) & 0xFFFF
        else:
            self.regs[addr] = value & 0xFFFF

    def request_reset(self, how: str):
        """The firmware resets the chip: record it for good, notify listeners (e.g. record
        the flash state), stop the run. It then raises ChipReset, or returns with
        reset_requested set if the test expects a reset."""
        self.reset_requested = True
        self.resets.append(how)
        for cb in self.reset_listeners:
            cb(how)
        self.uc.emu_stop()

    # ---- ROM trap -------------------------------------------------------------------
    def _return(self, r0: int | None = None, r1: int | None = None):
        if r0 is not None:
            self.uc.reg_write(UC_ARM_REG_R0, r0 & 0xFFFFFFFF)
        if r1 is not None:
            self.uc.reg_write(UC_ARM_REG_R1, r1 & 0xFFFFFFFF)
        self.uc.reg_write(UC_ARM_REG_PC, self.uc.reg_read(UC_ARM_REG_LR) | 1)

    def _rom_hook(self, uc, addr, size, _ud):
        if addr == RET_MAGIC:
            uc.emu_stop()
            return
        names = self.rom_symbols.get(addr, [f"rom_{addr:08x}"])
        call = RomCall(addr, names, uc.reg_read(UC_ARM_REG_LR),
                       tuple(self.arg(i) for i in range(4)))
        self.rom_calls.append(call)
        self._trace(names[0], call.lr, call.args, "trap")
        if any(n.startswith("platform_reset") for n in names):
            self.request_reset(f"ROM {names[0]}()")
            return
        for n in names:
            if n in self._rom_impl:
                res = self._rom_impl[n](self)
                if isinstance(res, tuple):
                    self._return(*res)
                else:
                    self._return(res)
                return
        if self.strict_rom:
            uc.emu_stop()
            raise EmuError(f"unhandled ROM call {names} from {call.lr:#x}")
        self._return(0)

    def _invalid_hook(self, uc, access, addr, size, value, _ud):
        pc = uc.reg_read(UC_ARM_REG_PC)
        raise EmuError(f"invalid memory access {access} at {addr:#x} (size {size}) "
                       f"pc={pc:#x} ({self.symbolize(pc)})")

    # ---- symbols ---------------------------------------------------------------------
    def symbolize(self, addr: int) -> str:
        """Symbol of a code address: ROM (rommodel symbols in ROM mode, the SDK .lds in
        off mode) or the firmware ELF (Emu.elf, set by fwboard)."""
        a = addr & ~1
        if ROM_BASE <= a < ROM_BASE + ROM_SIZE:
            if self.rom is not None:
                s = self.rom.symbolize(a)
                if s:
                    return f"ROM {s}"
            names = self.rom_symbols.get(a)
            return f"ROM {names[0]}" if names else "ROM ?"
        elf = getattr(self, "elf", None)
        if elf is not None:
            if not hasattr(self, "_elf_funcs"):
                funcs = sorted({(v & ~1, n) for n, lst in elf.symbols.items()
                                for (v, sz, t) in lst if t == "STT_FUNC"})
                self._elf_funcs = ([f[0] for f in funcs], [f[1] for f in funcs])
            addrs, names = self._elf_funcs
            i = bisect_right(addrs, a) - 1
            if i >= 0:
                off = a - addrs[i]
                return names[i] + (f"+{off:#x}" if off else "")
        return "?"

    # ---- ROM mode: BLE core, patch unit, stubs, trampolines --------------------------
    def _ble_read(self, uc, off, size, _ud):
        v = self.ble.read(off, size)
        self._poll_guard(BLE_BASE + off, v)
        return v

    def _ble_write(self, uc, off, size, value, _ud):
        if self._poll_v:
            self._poll_v.clear()
            self._poll_n.clear()
        self.ble.write(off, size, value)

    def _patch_read(self, uc, off, size, _ud):
        return self.patch_unit.read(off, size)

    def _patch_write(self, uc, off, size, value, _ud):
        self.patch_unit.write(off, size, value)

    def _apply_patches(self, valid: int):
        """PATCH_VALID written (patch_func()): data entries replace the ROM word in the
        in-emulator copy; code entries become patch hooks through 0xC0 + 4n."""
        self.patch_valid = valid
        # undo the previous patch set first: hooks (where the ROM bytes are known), data words
        for a in [a for a, (what, _) in self._bkpt.items()
                  if what.startswith("patch hook") and self.rom.bytes_known(a)]:
            self._rom_write(a, self.rom.data[a - ROM_BASE:a - ROM_BASE + 2])
            del self._bkpt[a]
        for a in self._data_patched:
            self._rom_write(a, self.rom.data[a - ROM_BASE:a - ROM_BASE + 4])
        self._data_patched.clear()
        for n in range(PATCH_ENTRIES):
            if not valid & (1 << n):
                continue
            addr, data = self.patch_unit.entry(n)
            a = ROM_BASE | (addr & 0x1FFFE) | (addr & 0x80000)
            if n >= PATCH_CODE_ENTRIES:
                a &= ~3
                if ROM_BASE <= a < ROM_BASE + ROM_LEN:
                    self._rom_write(a, struct.pack("<I", data))
                    self._data_patched.add(a)
                    self.events.append(("rom_data_patch", a, data))
            elif ROM_BASE <= a < ROM_BASE + ROM_LEN and a not in self._bkpt:
                self._add_hook(a, 4 * n)

    def _rom_write(self, a: int, data: bytes):
        """Write into the in-emulator ROM copy after code may have run there: Unicorn keeps
        translated blocks, so drop the ones covering the change."""
        self.uc.mem_write(a, data)
        self.uc.ctl_remove_cache(a, a + len(data))

    def _patch_entry_active(self, a: int, n: int) -> bool:
        valid = getattr(self, "patch_valid", 0)
        if not valid & (1 << n):
            return False
        addr = self.patch_unit.entry(n)[0]
        return ROM_BASE | (addr & 0x1FFFE) | (addr & 0x80000) == a

    def _add_hook(self, a: int, off: int):
        """Patch hook at ROM address a, table slot 0xC0 + off. Active (branch to the
        slot, which the remap of address 0 puts at 0x07FC00C0 + off) only if the patch
        unit has entry off/4 valid for this address. Otherwise the hook removes itself and
        the ROM code runs; if its bytes are unknown (the dump shows the patch unit's
        substitution, and there are no real window bytes) the run fails."""
        name = self.rom.symbolize(a) or f"{a:#x}"
        n = off // 4

        def hook():
            if not self._patch_entry_active(a, n):
                if self.rom.bytes_known(a):
                    self._rom_write(a, self.rom.data[a - ROM_BASE:a - ROM_BASE + 2])
                    del self._bkpt[a]
                    self.uc.reg_write(UC_ARM_REG_PC, a | 1)
                    return
                raise EmuError(
                    f"unknown ROM bytes: {name} at {a:#x} is a patch-unit window in the "
                    f"dump, but the firmware did not patch entry {n} here (patch_func() "
                    f"not run, or a different patch set); the original code is unknown")
            tgt = self.u32(PATCH_TABLE + off)
            t = tgt & ~1
            if not (tgt & 1 and (SYSRAM_BASE <= t < SYSRAM_BASE + SYSRAM_SIZE
                                 or rommodel.ROM_CODE[0] <= t < rommodel.ROM_CODE[1])):
                raise EmuError(f"ROM patch hook {name}: 0xC0+{off:#x} (= {PATCH_TABLE + off:#x})"
                               f" holds {tgt:#x}, not a Thumb code address")
            self.patch_hook_calls[name] = self.patch_hook_calls.get(name, 0) + 1
            self.uc.reg_write(UC_ARM_REG_PC, tgt)
        self._rom_write(a, BKPT_STUB)
        self._bkpt[a] = (f"patch hook {name}", hook)

    def _install_rom_stubs(self):
        img = self.rom
        self.patch_valid = 0
        self.patch_hook_calls: dict[str, int] = {}
        self._data_patched: set[int] = set()
        if not img.real_windows:
            # real bytes unknown: the windows are hooks from the start (see _add_hook)
            for a, off in img.hooks.items():
                self._add_hook(a, off)
        for a, (name, slot) in img.tramps.items():
            self.uc.mem_write(a, BKPT_STUB)
            self._bkpt[a] = (f"trampoline {name}", lambda n=name, s=slot: self._tramp(n, s))
        for name, reason in ROM_STUBS.items():
            fn = self._special_rom_stub(name)
            self.rom_stub(name, fn, reason)

    def _special_rom_stub(self, name: str):
        if name.startswith("platform_reset"):
            return lambda e: e.request_reset(f"ROM {name}()") or "stop"
        if name == "xorshift64star":
            state = [0x2545F4914F6CDD1D]

            def xs(e):
                x = state[0]
                x ^= x >> 12
                x ^= (x << 25) & 0xFFFFFFFFFFFFFFFF
                x ^= x >> 27
                state[0] = x
                v = (x * 0x2545F4914F6CDD1D) & 0xFFFFFFFFFFFFFFFF
                return v & 0xFFFFFFFF, v >> 32
            return xs
        return lambda e: 0

    def rom_stub(self, name: str, fn: Callable[["Emu"], int | tuple | None], reason: str):
        """ROM mode: replace ROM function `name` by fn(emu) -> r0 (or (r0, r1), None, or
        "stop" after request_reset) with BKPT #0x5A at its entry."""
        a = self.rom.names.get(name)
        if a is None:
            raise KeyError(f"ROM symbol {name} unknown")
        self.rom_stub_reasons[name] = reason

        def handler(fn=fn, name=name, a=a):
            call = RomCall(a, [name], self.uc.reg_read(UC_ARM_REG_LR),
                           tuple(self.arg(i) for i in range(4)))
            self.rom_calls.append(call)
            self._trace(name, call.lr, call.args, "stub")
            res = fn(self)
            if res == "stop":
                return
            if isinstance(res, tuple):
                self._return(*res)
            else:
                self._return(res)
        self.uc.mem_write(a, BKPT_STUB)
        self._bkpt[a] = (f"stub {name}", handler)

    def rom_tables(self) -> tuple[int, int]:
        """(rom_func_addr_table, rom_cfg_table) pointers as the app set them (0 = unset)."""
        return self.u32(rommodel.ROM_FUNC_ADDR_TABLE_PTR), self.u32(rommodel.ROM_CFG_TABLE_PTR)

    def _tramp(self, name: str, slot: int):
        tbl = self.u32(rommodel.ROM_FUNC_ADDR_TABLE_PTR)
        tgt = 0
        if SYSRAM_BASE <= tbl < SYSRAM_BASE + SYSRAM_SIZE - 4 * slot:
            tgt = self.u32(tbl + 4 * slot)
        lr = self.uc.reg_read(UC_ARM_REG_LR)
        if name in TRAMP_STUBS or not tgt:
            why = TRAMP_STUBS.get(name) or ("rom_func_addr_table not set (arch_rom_init "
                                            "not run)" if not tbl else "NULL slot")
            self.rom_stub_reasons.setdefault(f"{name} (trampoline)", why)
            call = RomCall(self.rom.names.get(name, 0), [name], lr,
                           tuple(self.arg(i) for i in range(4)))
            self.rom_calls.append(call)
            self._trace(name, lr, call.args, "stub")
            if name == "platform_reset":
                self.request_reset("ROM platform_reset()")
                return
            if self.strict_rom and name not in TRAMP_STUBS:
                raise EmuError(f"trampoline {name}: {why} (from {self.symbolize(lr)})")
            self._return(0)
            return
        self.tramp_calls[name] = self.tramp_calls.get(name, 0) + 1
        self._trace(name, lr, tuple(self.arg(i) for i in range(4)), "jt")
        self.uc.reg_write(UC_ARM_REG_PC, tgt | 1)

    def _intr_hook(self, uc, intno, _ud):
        pc = uc.reg_read(UC_ARM_REG_PC)
        if intno == 7:                              # EXCP_BKPT
            h = self._bkpt.get(pc & ~1)
            if h is not None:
                h[1]()
                return
        uc.emu_stop()
        raise EmuError(f"CPU exception {intno} at pc={pc:#x} ({self.symbolize(pc)}), "
                       f"lr={uc.reg_read(UC_ARM_REG_LR):#x}")

    def _trace(self, name: str, lr: int, args: tuple, kind: str):
        if self.rom_trace is None:
            return
        self.rom_trace.append((name, lr, args))
        print(f"rom-trace {kind:5s} {name}({', '.join(f'{x:#x}' for x in args)}) "
              f"from {self.symbolize(lr)}", file=self._trace_out)

    def _trace_block(self, uc, addr, size, _ud):
        name = self.rom.syms.get(addr)
        if name is not None and addr not in self._bkpt:
            self._trace(name, uc.reg_read(UC_ARM_REG_LR),
                        tuple(self.arg(i) for i in range(4)), "entry")

    def _default_rom_impl(self):
        def udiv(e):
            n, d = e.arg(0), e.arg(1)
            if d == 0:
                return 0, n
            return n // d, n % d

        def sdiv(e):
            n, d = e.arg(0), e.arg(1)
            n = n - (1 << 32) if n & 0x80000000 else n
            d = d - (1 << 32) if d & 0x80000000 else d
            if d == 0:
                return 0, n
            q = abs(n) // abs(d)
            if (n < 0) != (d < 0):
                q = -q
            return q, n - q * d

        def memcpy(e):
            dst, src, n = e.arg(0), e.arg(1), e.arg(2)
            if n:
                e.write(dst, e.read(src, n))
            return dst

        def aeabi_memset(e):          # (dst, n, c)
            dst, n, c = e.arg(0), e.arg(1), e.arg(2)
            if n:
                e.write(dst, bytes([c & 0xFF]) * n)
            return dst

        def memset_std(e):            # (dst, c, n)
            dst, c, n = e.arg(0), e.arg(1), e.arg(2)
            if n:
                e.write(dst, bytes([c & 0xFF]) * n)
            return dst

        def memclr(e):
            dst, n = e.arg(0), e.arg(1)
            if n:
                e.write(dst, bytes(n))
            return dst

        def memcmp(e):
            a, b, n = e.read(e.arg(0), e.arg(2)), e.read(e.arg(1), e.arg(2)), e.arg(2)
            for x, y in zip(a, b):
                if x != y:
                    return (x - y) & 0xFFFFFFFF
            return 0

        def uread4(e):
            return e.u32(e.arg(0))

        def uwrite4(e):
            e.w32(e.arg(1), e.arg(0))
            return e.arg(0)

        def llsl(e):
            v = (e.arg(0) | (e.arg(1) << 32)) << (e.arg(2) & 63)
            return v & 0xFFFFFFFF, (v >> 32) & 0xFFFFFFFF

        def lmul(e):
            v = (e.arg(0) | (e.arg(1) << 32)) * (e.arg(2) | (e.arg(3) << 32))
            return v & 0xFFFFFFFF, (v >> 32) & 0xFFFFFFFF

        def switch8(e):
            # Keil __ARM_common_switch8: byte table after the BL (LR-1): n, off[0..n];
            # index in r3, clamped to n; target = table + 2*off[index]
            tbl = e.reg(UC_ARM_REG_LR) & ~1
            n = e.u8(tbl)
            idx = min(e.reg(UC_ARM_REG_R3), n)
            target = tbl + 2 * e.u8(tbl + 1 + idx)
            e.uc.reg_write(UC_ARM_REG_LR, target | 1)   # _return() jumps to LR
            return None

        impl = {
            "__ARM_common_switch8": switch8,
            "__aeabi_uidiv": udiv, "__aeabi_uidivmod": udiv,
            "__aeabi_idiv": sdiv, "__aeabi_idivmod": sdiv,
            "__aeabi_memcpy": memcpy, "__aeabi_memcpy4": memcpy, "__aeabi_memcpy8": memcpy,
            "__aeabi_memset": aeabi_memset, "__aeabi_memset4": aeabi_memset,
            "__aeabi_memset8": aeabi_memset, "_memset$wrapper": memset_std,
            "__aeabi_memclr": memclr, "__aeabi_memclr4": memclr, "__aeabi_memclr8": memclr,
            "memcmp": memcmp, "__aeabi_uread4": uread4, "__aeabi_uwrite4": uwrite4,
            "__aeabi_llsl": llsl, "__aeabi_lmul": lmul,
        }
        return impl

    def rom_impl(self, name: str, fn: Callable[["Emu"], int | tuple | None]):
        """Emulate ROM function `name` with fn(emu) -> r0 (or (r0, r1), or None). In ROM
        mode this replaces the native function (rom_stub)."""
        self._rom_impl[name] = fn
        if self.rom is not None:
            self.rom_stub(name, fn, "test override (Emu.rom_impl)")

    # ---- SysRAM function stubs ------------------------------------------------------
    def stub(self, addr: int, name: str, fn: Callable[["Emu"], int | tuple | None]):
        """Replace the function at `addr` (Thumb bit ignored): fn(emu) runs instead and
        the function returns to LR with r0 = fn's result (if not None)."""
        a = addr & ~1
        self.stubs[a] = (name, fn)

        def hook(uc, address, size, _ud, fn=fn):
            if address != a:
                return
            res = fn(self)
            if isinstance(res, tuple):
                self._return(*res)
            else:
                self._return(res)
        self.uc.hook_add(UC_HOOK_CODE, hook, begin=a, end=a)

    def stub_printf(self, addr: int):
        """arch_printf/printf-like stub: formats into self.printf."""
        def fn(e: "Emu"):
            fmt = e.cstr(e.arg(0))
            e.printf.append(c_format(e, fmt, 1).rstrip("\r\n"))
            return 0
        self.stub(addr, "printf", fn)

    # ---- running --------------------------------------------------------------------
    @contextmanager
    def reset_expected(self):
        """The code run inside this block may reset the chip; anywhere else a reset raises
        ChipReset. Nothing runs on this Emu after a reset: the next boot is a new one."""
        self._reset_ok = True
        try:
            yield
        finally:
            self._reset_ok = False

    def _start(self, start: int, stop: int, max_insns: int | None, timeout_s: float | None,
               what: str = "") -> int:
        """Run from `start` until PC == stop, a stop request or a limit; return the PC."""
        uc = self.uc
        if self.resets:
            raise ChipReset(f"{what}the chip was reset before: {self.resets[0]}")
        self.reset_requested = False
        t = timeout_s if timeout_s is not None else self.timeout_s
        try:
            uc.emu_start(start | 1, stop & ~1, timeout=int(t * 1e6) if t else 0,
                         count=max_insns or self.max_insns)
        except UcError as ex:
            if not self.resets:              # what runs on after a reset does not count
                pc = uc.reg_read(UC_ARM_REG_PC)
                raise EmuError(f"{what}{ex} at pc={pc:#x} ({self.symbolize(pc)})") from ex
        if self.resets and not self._reset_ok:
            raise ChipReset(f"{what}the firmware reset the chip: {self.resets[0]}")
        self._raise_pending()
        return uc.reg_read(UC_ARM_REG_PC)

    def call(self, addr: int, *args: int, sp: int | None = None, max_insns: int | None = None,
             timeout_s: float | None = None) -> int:
        """Call the Thumb function at `addr` with up to 4 integer args; return r0.
        If the code resets the chip, the run stops: ChipReset, or inside reset_expected()
        reset_requested is set (the caller checks it). timeout_s: wall-clock limit
        (Emu.timeout_s by default; None = none), for a CPU that waits without executing (WFI)."""
        if len(args) > 4:
            raise ValueError("max 4 args")
        uc = self.uc
        if sp is None:
            sp = self.stack_top
        uc.reg_write(UC_ARM_REG_SP, sp)
        for r, v in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3), args):
            uc.reg_write(r, v & 0xFFFFFFFF)
        uc.reg_write(UC_ARM_REG_LR, RET_MAGIC | 1)
        pc = self._start(addr, RET_MAGIC, max_insns, timeout_s,
                         f"call {addr:#x} ({self.symbolize(addr)}): ")
        if pc != RET_MAGIC and not self.reset_requested:
            raise EmuError(f"call {addr:#x} ({self.symbolize(addr)}) did not return: "
                           f"instruction budget {max_insns or self.max_insns} used up at "
                           f"pc={pc:#x} ({self.symbolize(pc)})")
        return uc.reg_read(UC_ARM_REG_R0)

    def _raise_pending(self):
        if self._pending_error is not None:
            err, self._pending_error = self._pending_error, None
            raise err

    def run(self, start: int, stop: int, max_insns: int | None = None,
            timeout_s: float | None = None) -> str:
        """Run from `start` with the registers as they are. Returns "reached" (PC == stop),
        "reset" (the code reset the chip) or "hang" (budget or wall-clock limit used up)."""
        # Unicorn looks for the stop address when it translates a block: drop one that was
        # translated by an earlier run, which would run past it
        self.uc.ctl_remove_cache(stop & ~1, (stop & ~1) + 2)
        pc = self._start(start, stop, max_insns, timeout_s)
        if self.reset_requested:
            return "reset"
        return "reached" if pc == stop & ~1 else "hang"

    def run_until(self, start: int, stop: int, max_insns: int | None = None):
        """Run from `start` until PC == stop (e.g. Keil __scatterload until main)."""
        self.uc.reg_write(UC_ARM_REG_SP, self.stack_top)
        self.uc.reg_write(UC_ARM_REG_LR, RET_MAGIC | 1)
        if self.run(start, stop, max_insns) != "reached":
            raise EmuError(f"run_until {stop:#x} stopped at {self.uc.reg_read(UC_ARM_REG_PC):#x}")

    stack_top: int = 0x07FD45F0

    def alloc(self, size: int, align: int = 8) -> int:
        """Scratch memory for arguments: grows down from 0x07FD7F00 (BLE exchange RAM,
        unused while emulating; 0x07FD7600 in ROM mode)."""
        if not hasattr(self, "_heap"):
            # ROM mode: below the ROM variables (0x07FD7600-0x07FD7FFF: rand seed, ke_env,
            # the jump-table pointers ...), which native ROM code uses
            self._heap = 0x07FD7600 if self.rom is not None else 0x07FD7F00
        self._heap = (self._heap - size) & ~(align - 1)
        if self._heap < 0x07FD6000:
            raise EmuError("scratch heap exhausted")
        return self._heap


def c_format(emu: Emu, fmt: str, first_arg: int) -> str:
    """Minimal printf for logs (%d %i %u %x %X %c %s %p %%, flags/width, l/h)."""
    out, ai = [], first_arg
    i = 0
    while i < len(fmt):
        ch = fmt[i]
        if ch != "%":
            out.append(ch)
            i += 1
            continue
        m = re.match(r"%([-0 +#]*)(\d*)(?:\.(\d+))?(hh|h|ll|l)?([diuxXcsp%])", fmt[i:])
        if not m:
            out.append(ch)
            i += 1
            continue
        flags, width, prec, _len, conv = m.groups()
        i += m.end()
        if conv == "%":
            out.append("%")
            continue
        v = emu.arg(ai)
        ai += 1
        if conv in "di":
            v = v - (1 << 32) if v & 0x80000000 else v
            s = str(v)
        elif conv == "u":
            s = str(v)
        elif conv in "xX":
            s = format(v, conv)
        elif conv == "p":
            s = f"0x{v:08x}"
        elif conv == "c":
            s = chr(v & 0xFF)
        else:
            s = emu.cstr(v)
        if width:
            w = int(width)
            if "-" in flags:
                s = s.ljust(w)
            elif "0" in flags and conv not in "sc":
                s = s.rjust(w, "0")
            else:
                s = s.rjust(w)
        out.append(s)
    return "".join(out)


# ------------------------------------------------------------------------------------
# DWARF helpers (our ELF only)
# ------------------------------------------------------------------------------------

@lru_cache(maxsize=None)                # a suite asks for the same names at every boot
def dwarf_lookup(elf_path: Path, cu_suffixes: tuple[str, ...], structs=(), enumerators=()):
    """Member offsets of typedef'd (or plain named) structs and values of enumerators, from the DWARF of
    the compile units whose name ends with one of cu_suffixes.
    Returns ({struct: {member: (offset, byte_size)}}, {enumerator: value})."""
    from elftools.elf.elffile import ELFFile
    want_s, want_e = set(structs), set(enumerators)
    s_out: dict[str, dict[str, tuple[int, int]]] = {}
    e_out: dict[str, int] = {}

    def type_size(die):
        seen = 0
        while die is not None and seen < 16:
            if "DW_AT_byte_size" in die.attributes:
                return die.attributes["DW_AT_byte_size"].value
            if "DW_AT_type" not in die.attributes:
                return None
            die = die.get_DIE_from_attribute("DW_AT_type")
            seen += 1
        return None

    with open(elf_path, "rb") as f:
        elf = ELFFile(f)
        dw = elf.get_dwarf_info()
        for cu in dw.iter_CUs():
            top = cu.get_top_DIE()
            name = top.attributes.get("DW_AT_name")
            if not name or not name.value.decode().endswith(cu_suffixes):
                continue
            for die in cu.iter_DIEs():
                if die.tag == "DW_TAG_enumerator":
                    n = die.attributes["DW_AT_name"].value.decode()
                    if n in want_e:
                        e_out[n] = die.attributes["DW_AT_const_value"].value
                elif die.tag in ("DW_TAG_typedef", "DW_TAG_structure_type"):
                    # typedef'd structs, or plain `struct name` (complete definitions)
                    n = die.attributes.get("DW_AT_name")
                    if not n or n.value.decode() not in want_s or n.value.decode() in s_out:
                        continue
                    if die.tag == "DW_TAG_typedef":
                        st = die.get_DIE_from_attribute("DW_AT_type")
                    elif "DW_AT_declaration" in die.attributes:
                        continue
                    else:
                        st = die
                    members = {}
                    for m in st.iter_children():
                        if m.tag != "DW_TAG_member":
                            continue
                        mname = m.attributes["DW_AT_name"].value.decode()
                        members[mname] = (m.attributes["DW_AT_data_member_location"].value,
                                          type_size(m))
                    members["__size__"] = (st.attributes["DW_AT_byte_size"].value, 0)
                    s_out[n.value.decode()] = members
    missing = (want_s - s_out.keys()) | (want_e - e_out.keys())
    if missing:
        raise KeyError(f"DWARF: not found: {sorted(missing)}")
    return s_out, e_out


def pack_struct(layout: dict[str, tuple[int, int]], values: dict[str, int]) -> bytes:
    size = layout["__size__"][0]
    buf = bytearray(size)
    for k, v in values.items():
        off, n = layout[k]
        buf[off:off + n] = (v & ((1 << (8 * n)) - 1)).to_bytes(n, "little")
    return bytes(buf)
