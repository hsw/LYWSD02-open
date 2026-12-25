# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The DA14585 mask ROM in the bench: dump selection and verification, ROM symbols,
jump-table trampolines, patch hooks, the stub table, and the register models of the BLE
core and the ROM patch unit.

ROM mode (LYWSD02_ROM):
  * unset: dumps/rom_00000000_00020000.bin if it exists, else off;
  * a path: that dump;
  * off: no ROM; the bench traps every ROM fetch and fakes a few helpers (emu_core).
A dump is used only if six of its words match a hash (ROM_CHECK); otherwise the bench
falls back to off mode and says why.

The dump is read here and mapped read-only + exec at 0x07F00000 inside each Unicorn
instance; only that in-emulator copy is patched (BKPT #0x5A at stub entries, the patch
unit's data patches). Nothing is written back to disk.

What the dump is: a read by our MINIMAL image (an SDK 6.0.12 build) over BLE while its
patch unit was active, so it shows the ROM through that patch unit. The ten patch-hook
stubs (`push {r0,r1}; movs r0,#0xC0; ldr r0,[r0,#N]; str r0,[sp,#4]; pop {r0,pc}`) at the
entries that build's patch_func() patches are the patch unit's substitution, not ROM
bytes. The word at 0x07F1BF8C was that build's data patch; its real value is known
(DUMP_DATA_PATCH) and always restored.

The real words there were read over SWD with PATCH_VALID = 0 (`atom_swd.py patchread`,
dumps/rom_patch_windows.txt). If that file exists (LYWSD02_ROM_WINDOWS=<path>|off
overrides it), they are overlaid on the dump: then the windows hold real ROM code, a patch
hook is installed only when the firmware enables that entry, and any patch set (the stock
image's too) can run. Without the file the real bytes are unknown: the ten windows are
hooks from the start, and running one whose entry the firmware did not enable fails. An
SDK 6.0.24 build patches the same ten in the same slots and eight more, whose ROM bytes
the dump does show: those are hooks only while the firmware enables them.
"""
from __future__ import annotations

import hashlib
import os
import re
import struct
import sys
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent

ROM_BASE = 0x07F00000
ROM_LEN = 0x20000                      # 128 KB mask ROM
ROM_DUMP_DEFAULT = REPO / "dumps/rom_00000000_00020000.bin"
ROM_WINDOWS_DEFAULT = REPO / "dumps/rom_patch_windows.txt"
# the user's own copy of the Dialog SDK, as in fw/Makefile
SDK_ROOT = Path(os.environ.get("SDK_ROOT", REPO / "sdk/dialog-6.0.24"))
ROM_SYMBOLS_LDS = SDK_ROOT / "sdk/common_project_files/misc/da14585_symbols.lds"
ROM_SYMBOLS_TXT = ROM_SYMBOLS_LDS.with_suffix(".txt")

# identifies a dump: SHA-256 over the 32-bit words at these offsets (the patch unit doesn't
# change them, so the firmware that made the dump doesn't matter)
ROM_CHECK = ((0x0, 0x4, 0x100, 0x1000, 0x8000, 0x10000),
             "f009367e9cbb4f055c64f7388b5068ed30cfa2f463c230450167634296dea456")

ROM_CODE = (0x07F02000, 0x07F1E16E)    # BLE/library code; const data follows to 0x07F1F953
TRAMP_RANGE = (0x07F026B0, 0x07F029F0)  # jump-table trampolines
ROM_FUNC_ADDR_TABLE_PTR = 0x07FD7654   # uint32_t *rom_func_addr_table (set by arch_rom_init)
ROM_CFG_TABLE_PTR = 0x07FD7658         # uint32_t *rom_cfg_table
ROM_RAM = (0x07FD7600, 0x07FD8000)     # ROM variables (no scatter-load: the app zeroes it)
# the ROM's pointer to the application's own message handlers (my_custom_msg_handlers), and
# its value without a data patch; the dump shows the one of the firmware that made it
DUMP_DATA_PATCH = (0x07F1BF8C, 0x07FC2758)
PATCH_TABLE = 0x07FC00C0               # address 0xC0 seen through the remap of 0 to SysRAM

BKPT_STUB = b"\x5a\xbe"                # BKPT #0x5A: handled in UC_HOOK_INTR (intno 7)
_HOOK_RE = re.compile(rb"\x03\xb4\xc0\x20.[\x68-\x6f]\x01\x90\x01\xbd", re.S)


# ------------------------------------------------------------------------------------
# dump selection
# ------------------------------------------------------------------------------------

@dataclass
class RomImage:
    path: Path
    data: bytes
    md5: str
    syms: dict[int, str] = field(default_factory=dict)       # entry (even) -> name
    names: dict[str, int] = field(default_factory=dict)      # name -> entry (even)
    tramps: dict[int, tuple[str, int]] = field(default_factory=dict)  # entry -> (name, slot)
    slot_names: dict[int, str] = field(default_factory=dict)
    hooks: dict[int, int] = field(default_factory=dict)      # patch-hook stub -> table offset
    real_windows: bool = False         # windows overlaid with the real ROM words
    windows_note: str = ""
    _sorted: list[int] = field(default_factory=list)

    def symbolize(self, addr: int) -> str | None:
        """'name+0xoff' for an address inside ROM code, else None."""
        a = addr & ~1
        if not (ROM_CODE[0] <= a < ROM_CODE[1]) or not self._sorted:
            return None
        i = bisect_right(self._sorted, a) - 1
        if i < 0:
            return None
        base = self._sorted[i]
        off = a - base
        return self.syms[base] + (f"+{off:#x}" if off else "")

    def u32(self, addr: int) -> int:
        return struct.unpack_from("<I", self.data, addr - ROM_BASE)[0]

    def bytes_known(self, addr: int) -> bool:
        """False for the entry of a window that only shows the patch unit's stub."""
        return self.real_windows or addr not in self.hooks


def _verify(data: bytes) -> str | None:
    if len(data) != ROM_LEN:
        return f"size {len(data)} B, expected {ROM_LEN}"
    offs, want = ROM_CHECK
    if hashlib.sha256(b"".join(data[o:o + 4] for o in offs)).hexdigest() != want:
        return "not a DA14585 ROM dump (the check words differ)"
    return None


def _load_symbols(img: RomImage):
    """Code symbols: the entries of the SDK da14585_symbols.txt inside ROM code that are
    marked T, or D at an odd address (bit 0 cleared). SDK 6.0.24 marks three functions it
    patches as D; the real data, some of it at odd addresses too, lies outside ROM_CODE.
    Entries the SDK comments out with ';' (the app brings its own version) are ROM code
    too; the active ones are taken first, so they win."""
    syms: dict[int, str] = {}
    pat = re.compile(r"(;?)\s*(0x[0-9a-fA-F]+)\s+([TD])\s+([\w$]+)")
    found = [m for m in map(pat.match, ROM_SYMBOLS_TXT.read_text().splitlines()) if m]
    for m in sorted(found, key=lambda m: m.group(1)):
        a = int(m.group(2), 16)
        if ROM_CODE[0] <= a < ROM_CODE[1] and (m.group(3) == "T" or a & 1):
            syms.setdefault(a & ~1, m.group(4))
            img.names.setdefault(m.group(4), a & ~1)
    img.syms = syms
    img._sorted = sorted(syms)


def _decode_trampolines(img: RomImage):
    """Each trampoline loads &rom_func_addr_table from a literal (ldr rX,[pc,#imm]),
    dereferences it (ldr rX,[rX]), adds 0, 0x80 or 0x100 (adds rX,#imm8, up to twice),
    loads the slot (ldr rX,[rX,#off]) and branches; some save registers or re-push
    stack arguments around that. Slot = total byte offset / 4. Instructions that do not
    touch rX are skipped."""
    for a, name in img.syms.items():
        if not (TRAMP_RANGE[0] <= a <= TRAMP_RANGE[1]):
            continue
        h = struct.unpack_from("<12H", img.data, a - ROM_BASE)
        rt = None
        for k in range(6):
            if h[k] & 0xF800 == 0x4800:
                lit = ((a + 2 * k + 4) & ~3) + 4 * (h[k] & 0xFF)
                if img.u32(lit) == ROM_FUNC_ADDR_TABLE_PTR:
                    rt = (h[k] >> 8) & 7
                    break
        if rt is None:
            continue
        deref, off, slot = False, 0, None
        ldr_rt = 0x6800 | rt << 3 | rt
        for x in h[k + 1:]:
            if not deref and x == ldr_rt:
                deref = True
            elif deref and x & 0xFF00 == 0x3000 | rt << 8:
                off += x & 0xFF
            elif deref and x & 0xF83F == ldr_rt:
                slot = (off + 4 * ((x >> 6) & 0x1F)) // 4
                break
        if slot is not None:
            img.tramps[a] = (name, slot)


def _find_hooks(img: RomImage):
    """Patch-hook stubs in the dump (see the module doc): entry -> offset from 0xC0."""
    for m in _HOOK_RE.finditer(img.data):
        if m.start() % 2 == 0:
            ldr = img.data[m.start() + 4] | img.data[m.start() + 5] << 8
            img.hooks[ROM_BASE + m.start()] = 4 * ((ldr >> 6) & 0x1F)


def _undo_data_patch(img: RomImage):
    """The real word where the dump shows the data patch of the build that made it."""
    addr, word = DUMP_DATA_PATCH
    rom = bytearray(img.data)
    struct.pack_into("<I", rom, addr - ROM_BASE, word)
    img.data = bytes(rom)


def _overlay_windows(img: RomImage):
    """Replace the patch-unit substitutions by the real ROM words (see the module doc)."""
    env = os.environ.get("LYWSD02_ROM_WINDOWS", "")
    if env.lower() == "off":
        img.windows_note = "real window bytes off (LYWSD02_ROM_WINDOWS=off)"
        return
    path = Path(env) if env else ROM_WINDOWS_DEFAULT
    if not path.exists():
        img.windows_note = f"real window bytes unknown ({path.name} not found)"
        return
    import overlay_windows as ov
    try:
        words = ov.real_words(path)
    except ValueError as ex:
        img.windows_note = f"real window bytes unknown ({path.name}: {ex})"
        return
    rom = bytearray(img.data)
    changed = ov.overlay(rom, words)
    left = [a for a in img.hooks if _HOOK_RE.match(bytes(rom), a - ROM_BASE)]
    if left:
        img.windows_note = (f"real window bytes NOT used: {path.name} leaves "
                            f"{len(left)} stub(s), e.g. {left[0]:#x}")
        return
    img.data = bytes(rom)
    img.real_windows = True
    img.windows_note = f"real window bytes from {path.name} ({changed} words replaced)"


_ROM_CFG: tuple[str, RomImage | None, str] | None = None


def rom_config() -> tuple[str, RomImage | None, str]:
    """('rom', image, line) or ('off', None, line) for this process (cached)."""
    global _ROM_CFG
    if _ROM_CFG is not None:
        return _ROM_CFG
    env = os.environ.get("LYWSD02_ROM", "")
    if env.lower() == "off":
        _ROM_CFG = ("off", None, "ROM mode: off (LYWSD02_ROM=off): ROM fetches trapped, "
                    "Python stubs")
        return _ROM_CFG
    path = Path(env) if env else ROM_DUMP_DEFAULT
    if not path.exists():
        why = f"{path} not found" if env else "no dump at the default path"
        _ROM_CFG = ("off", None, f"ROM mode: off ({why}): ROM fetches trapped, Python stubs")
        return _ROM_CFG
    data = path.read_bytes()
    bad = _verify(data)
    if bad:
        _ROM_CFG = ("off", None, f"ROM mode: off: REFUSED {path} ({bad}); falling back to "
                    "trapped ROM + Python stubs")
        return _ROM_CFG
    img = RomImage(path.resolve(), data, hashlib.md5(data).hexdigest())
    _load_symbols(img)
    _decode_trampolines(img)
    _find_hooks(img)
    _undo_data_patch(img)
    _overlay_windows(img)
    _ROM_CFG = ("rom", img, f"ROM mode: native ({img.path}, md5 {img.md5}, contents ok; "
                f"{len(img.syms)} code symbols, {len(img.tramps)} trampolines, "
                f"{len(img.hooks)} patch-unit windows, {img.windows_note})")
    return _ROM_CFG


_announced = False


def announce():
    """Print the ROM mode line once per process."""
    global _announced
    if not _announced:
        _announced = True
        print(f"emu: {rom_config()[2]}", flush=True)


# ------------------------------------------------------------------------------------
# stub policy
# ------------------------------------------------------------------------------------

# ROM functions that do not run natively: name -> reason. Each gets BKPT #0x5A at its
# entry in the in-emulator ROM copy; the handler (emu_core) sets r0 and returns to LR.
ROM_STUBS: dict[str, str] = {
    # sleep
    "platform_sleep": "sleep: WFI and the power-down/wake-up sequence; no sleep or "
                      "low-power clock model",
    "BLE_WAKEUP_LP_Handler": "sleep: wake-up IRQ handler; no NVIC or sleep model",
    "lld_sleep_enter": "sleep: programs the BLE core deep-sleep timer; the core never sleeps",
    "lld_sleep_wakeup": "sleep: deep-sleep wake-up compensation; the core never sleeps",
    "platform_reset_func": "reset: cpsid + SW_RESET; the bench ends the run as a reset",
    # RF
    "modulationGainCalibration_func": "RF: radio calibration, polls the RF block; no radio model",
    "DCoffsetCalibration_func": "RF: radio calibration, polls the RF block; no radio model",
    "PllLF_IFF_MIX_CapCalibration_func": "RF: radio calibration, polls the RF block; no "
                                         "radio model",
    # UART / external interface (BLE_APP_PRESENT builds never use GTL/H4TL)
    "uart_init_func": "UART: no UART model (the ROM driver polls LSR and needs its IRQ)",
    "uart_flow_on_func": "UART: no UART model",
    "uart_flow_off_func": "UART: no UART model (polls the transmitter)",
    "uart_finish_transfers_func": "UART: no UART model (polls the transmitter)",
    "uart_read_func": "UART: no UART model",
    "uart_write_func": "UART: no UART model",
    "UART_Handler_func": "UART: no UART model",
    "gtl_eif_init_func": "UART: GTL transport over the UART",
    "gtl_eif_write": "UART: GTL transport over the UART",
    "h4tl_write": "UART: H4 transport over the UART",
    # PRNG with a fixed SysRAM state
    "xorshift64star": "writes its state to the fixed SysRAM address 0x07FC2768 (inside "
                      "the app image); emulated in Python with a private state",
}

# Jump-table trampolines that are stubbed even when the app's table points at an
# implementation (SDK code in SysRAM or ROM that needs hardware the bench does not
# model): trampoline name -> reason. Every other trampoline branches to its slot.
TRAMP_STUBS: dict[str, str] = {
    "rf_reinit": "RF: radio re-init after wake-up; no radio model",
    "modulationGainCalibration": "RF: radio calibration; no radio model",
    "DCoffsetCalibration": "RF: radio calibration; no radio model",
    "PllLF_IFF_MIX_CapCalibration": "RF: radio calibration; no radio model",
    "lld_sleep_compensate": "sleep: deep-sleep compensation; the core never sleeps",
    "uart_init": "UART: no UART model", "uart_flow_on": "UART: no UART model",
    "uart_flow_off": "UART: no UART model", "uart_finish_transfers": "UART: no UART model",
    "uart_read": "UART: no UART model", "uart_write": "UART: no UART model",
    "UART_Handler": "UART: no UART model",
    "gtl_init": "UART: GTL transport", "gtl_eif_init": "UART: GTL transport",
    "gtl_eif_read_start": "UART: GTL transport", "gtl_eif_read_hdr": "UART: GTL transport",
    "gtl_eif_read_payl": "UART: GTL transport", "gtl_eif_tx_done": "UART: GTL transport",
    "gtl_eif_rx_done": "UART: GTL transport",
    "h4tl_init": "UART: H4 transport", "h4tl_read_start": "UART: H4 transport",
    "h4tl_read_hdr": "UART: H4 transport", "h4tl_read_payl": "UART: H4 transport",
    "h4tl_read_next_out_of_sync": "UART: H4 transport", "h4tl_out_of_sync": "UART: H4 transport",
    "h4tl_tx_done": "UART: H4 transport", "h4tl_rx_done": "UART: H4 transport",
    "platform_reset": "reset: the bench ends the run as a reset",
}


# ------------------------------------------------------------------------------------
# BLE core registers (0x40000000), ROM mode only
# ------------------------------------------------------------------------------------

BLE_BASE = 0x40000000
BLE_RWBLECNTL, BLE_INTCNTL, BLE_INTSTAT, BLE_INTRAWSTAT, BLE_INTACK = 0x00, 0x0C, 0x10, 0x14, 0x18
BLE_BASETIMECNT, BLE_FINETIMECNT, BLE_DEEPSLCNTL = 0x1C, 0x20, 0x30
BLE_AESCNTL, BLE_GROSSTIMTGT, BLE_FINETIMTGT, BLE_SAMPLECLK = 0xC0, 0xF4, 0xF8, 0xFC

INT_CSCNT, INT_RX, INT_SLP, INT_EVENT, INT_CRYPT = 0x001, 0x002, 0x004, 0x008, 0x010
INT_ERROR, INT_GROSSTGTIM, INT_FINETGTIM, INT_SW = 0x020, 0x040, 0x080, 0x200

RWBLECNTL_SELFCLEAR = 0xF7000000        # soft resets (31..29), SWINT_REQ (28), aborts (26..24)
SWINT_REQ = 0x10000000
SLOT_US = 625
BASETIME_MASK = (1 << 27) - 1
GROSS_MASK = (1 << 23) - 1             # GROSSTIMTGT: BASETIMECNT >> 4 (10 ms)


class BleCore:
    """Register model of the RW BLE core: enough for the kernel timer and the init path.

    * a register file of 32-bit words (any access width);
    * RWBLECNTL: the soft-reset, SWINT_REQ and abort bits clear themselves; SWINT_REQ
      raises the SW interrupt;
    * INTCNTL / INTRAWSTAT / INTSTAT (= raw & mask) / INTACK (write 1 to clear raw);
    * SAMPLECLK.SAMP latches BASETIMECNT (625 us slots of Emu.now_us, 27 bits) and
      FINETIMECNT (us left in the slot, 624..0), then reads back 0;
    * GROSSTIMTGT (23 bits, 10 ms units = BASETIMECNT >> 4; the kernel timer) and
      FINETIMTGT (27 bits, slots; the event scheduler): a write arms the target; tick()
      raises GROSSTGTIM / FINETGTIM once when the counter reaches it;
    * AESCNTL.AES_START clears itself and raises CRYPT. The AES result is NOT computed
      (no AES engine): the output buffer keeps whatever it held;
    * DEEPSLCNTL: SOFT_WAKEUP_REQ clears itself; DEEP_SLEEP_STAT reads 0 (the core never
      sleeps).
    Not modelled: the event scheduler, exchange-memory descriptors, the radio, RX/TX,
    deep sleep, the white-list and resolving-list engines."""

    def __init__(self, emu):
        self.emu = emu
        self.words: dict[int, int] = {}
        self.raw = 0
        self.gross_armed = False
        self.fine_armed = False
        self.sampled = (0, 0)
        self.raised: list[tuple[int, int]] = []     # (bit, now_us)

    def slots(self) -> int:
        return (self.emu.now_us // SLOT_US) & BASETIME_MASK

    def _targets(self):
        """(armed, target, counter now, counter mask, us per unit) per timer target."""
        slots = self.emu.now_us // SLOT_US
        return ((self.gross_armed, self.words.get(BLE_GROSSTIMTGT, 0) & GROSS_MASK,
                 (slots >> 4) & GROSS_MASK, GROSS_MASK, 16 * SLOT_US),
                (self.fine_armed, self.words.get(BLE_FINETIMTGT, 0) & BASETIME_MASK,
                 slots & BASETIME_MASK, BASETIME_MASK, SLOT_US))

    def tick(self):
        """Raise the timer interrupts whose target the counter has reached."""
        (ga, gt, gn, gm, _), (fa, ft, fn, fm, _) = self._targets()
        if ga and ((gn - gt) & gm) <= gm // 2:
            self.gross_armed = False
            self.raise_int(INT_GROSSTGTIM)
        if fa and ((fn - ft) & fm) <= fm // 2:
            self.fine_armed = False
            self.raise_int(INT_FINETGTIM)

    def next_target_us(self) -> int | None:
        """Fake-clock time (us) at which the next armed target fires, or None."""
        best = None
        for armed, tgt, now, mask, unit in self._targets():
            if armed:
                d = (tgt - now) & mask
                if d > mask // 2:
                    d = 0
                t = (self.emu.now_us // unit + d) * unit
                best = t if best is None else min(best, t)
        return best

    def raise_int(self, bit: int):
        self.raw |= bit
        self.raised.append((bit, self.emu.now_us))

    def intstat(self) -> int:
        return self.raw & self.words.get(BLE_INTCNTL, 0)

    def _get(self, word: int) -> int:
        if word == BLE_INTSTAT:
            return self.intstat()
        if word == BLE_INTRAWSTAT:
            return self.raw
        if word == BLE_INTACK:
            return 0
        if word == BLE_BASETIMECNT:
            return self.sampled[0]
        if word == BLE_FINETIMECNT:
            return self.sampled[1]
        if word == BLE_DEEPSLCNTL:
            return self.words.get(word, 0) & ~0x8000
        return self.words.get(word, 0)

    def _set(self, word: int, v: int):
        v &= 0xFFFFFFFF
        if word == BLE_INTACK:
            self.raw &= ~v
            return
        if word in (BLE_INTSTAT, BLE_INTRAWSTAT, BLE_BASETIMECNT, BLE_FINETIMECNT):
            return                                   # read-only
        if word == BLE_RWBLECNTL:
            if v & SWINT_REQ:
                self.raise_int(INT_SW)
            v &= ~RWBLECNTL_SELFCLEAR
        elif word == BLE_SAMPLECLK:
            if v & 1:
                self.sampled = (self.slots(), SLOT_US - 1 - self.emu.now_us % SLOT_US)
            v &= ~1
        elif word == BLE_AESCNTL:
            if v & 1:
                self.raise_int(INT_CRYPT)
            v &= ~1
        elif word == BLE_DEEPSLCNTL:
            v &= ~0x10
        elif word == BLE_GROSSTIMTGT:
            self.gross_armed = True
        elif word == BLE_FINETIMTGT:
            self.fine_armed = True
        self.words[word] = v

    def read(self, off: int, size: int) -> int:
        word, sh = off & ~3, (off & 3) * 8
        return (self._get(word) >> sh) & ((1 << (8 * size)) - 1)

    def write(self, off: int, size: int, value: int):
        word, sh = off & ~3, (off & 3) * 8
        if size == 4:
            self._set(word, value)
            return
        mask = ((1 << (8 * size)) - 1) << sh
        cur = self.words.get(word, 0)
        self._set(word, (cur & ~mask) | ((value << sh) & mask))


# ------------------------------------------------------------------------------------
# ROM patch unit (0x40080000), ROM mode only
# ------------------------------------------------------------------------------------

PATCH_BASE = 0x40080000
PATCH_VALID_OFF = 0x00
PATCH_ENTRY0_OFF = 0x20                # entry n: ADDR at 0x20 + 8n, DATA at 0x24 + 8n
PATCH_CODE_ENTRIES = 20                # 0..19 code (halfword address), 20..21 data (word)
PATCH_ENTRIES = 22


class PatchUnit:
    """PATCH_VALID_REG + 22 (ADDR, DATA) entries, as patch_func() programs them
    (memcpy of patch_orig_table, then ADDR20/DATA20, then PATCH_VALID). On a write to
    PATCH_VALID the owner applies the valid entries: data entries replace the ROM word
    at ADDR in the in-emulator copy; code entries make ADDR a patch hook through
    0xC0 + 4n (the hardware's push/movs/ldr/str/pop substitution)."""

    def __init__(self, on_valid):
        self.words: dict[int, int] = {}
        self.on_valid = on_valid

    def entry(self, n: int) -> tuple[int, int]:
        return (self.words.get(PATCH_ENTRY0_OFF + 8 * n, 0),
                self.words.get(PATCH_ENTRY0_OFF + 8 * n + 4, 0))

    def read(self, off: int, size: int) -> int:
        word, sh = off & ~3, (off & 3) * 8
        return (self.words.get(word, 0) >> sh) & ((1 << (8 * size)) - 1)

    def write(self, off: int, size: int, value: int):
        word, sh = off & ~3, (off & 3) * 8
        mask = ((1 << (8 * size)) - 1) << sh
        self.words[word] = (self.words.get(word, 0) & ~mask) | ((value << sh) & mask)
        if word == PATCH_VALID_OFF:
            self.on_valid(self.words[word] & 0x3FFFFF)


if __name__ == "__main__":
    mode, img, line = rom_config()
    print(line)
    if img:
        for a, (n, s) in sorted(img.tramps.items()):
            print(f"  tramp {a:#010x} {n:36s} slot {s:3d} {img.slot_names.get(s, '?')}")
        for a, off in sorted(img.hooks.items()):
            print(f"  hook  {a:#010x} {img.syms.get(a, '?'):36s} 0xC0+{off:#x}")
    sys.exit(0 if mode == "rom" else 1)
