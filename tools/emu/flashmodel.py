# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""SPI NOR flash model behind the DA14585 SPI controller registers.

SpiNorFlash   the flash chip: byte-level SPI slave (chip select + one byte in/out per
              clocked byte), deep power-down, write-enable latch, AND-semantics page
              program, sector/block erase, an operation log.
Da14585Spi    the SPI controller registers at 0x50001200 (SPI_CTRL_REG, SPI_RX_TX_REG0/1,
              SPI_CLEAR_INT_REG, SPI_CTRL_REG1) as the SDK spi_58x.c driver uses them:
              8/16/32-bit words, shifted MSB first; a write to SPI_RX_TX_REG0 starts the
              transfer, completes instantly and sets SPI_INT_BIT.
Chip select is a GPIO (P0_3 on this board): connect it with `wire_cs(emu, flash)`.

Commands: 9F JEDEC ID, 90 REMS, AB release from deep power-down (+ RES ID), B9 deep
power-down, 05 RDSR, 06 WREN, 04 WRDI, 01 WRSR (logged, value stored), 02 page program,
20/52/D8 erase 4K/32K/64K, 60/C7 chip erase, 03 read, 0B fast read. In deep power-down
every command except AB is ignored (and logged) and MISO is not driven (reads 0xFF).
While a program or an erase runs (counted in status reads) every command except 05 is ignored
in the same way, deep power-down included.
Programs and erases take effect when CS goes high, like a real part.

Run this file to self-test the model: `uv run --script tools/emu/flashmodel.py`.
"""
from __future__ import annotations

from dataclasses import dataclass, field

JEDEC_UNKNOWN_4MBIT = 0x856013   # Puya P25Q40H: 4 Mbit, not in the SDK auto-detect table
JEDEC_W25X20CL = 0xEF3012        # Winbond W25X20CL: 2 Mbit, in the SDK table

KNOWN_PARTS = {
    JEDEC_UNKNOWN_4MBIT: dict(name="unknown 4-Mbit (P25Q40H ID)", rems=0x8512, res=0x12),
    JEDEC_W25X20CL: dict(name="W25X20CL", rems=0xEF11, res=0x11),
}

PAGE = 256
UNDRIVEN = 0xFF                  # MISO not driven (CS high, command phase, deep power-down)


@dataclass
class FlashOp:
    kind: str                    # program / erase / wrsr / ignored / refused / power
    addr: int = 0
    length: int = 0
    detail: str = ""
    before: bytes = field(default=b"", repr=False)  # program: bytes before (for the AND check)
    after: bytes = field(default=b"", repr=False)
    sent: bytes = field(default=b"", repr=False)    # program: the bytes on the bus, the last 256 at most

    def __str__(self):
        """Addresses and lengths, never the data: failure messages end up in public CI logs."""
        if self.kind in ("program", "erase"):
            return f"{self.kind:7} {self.addr:#07x}..{self.addr + self.length - 1:#07x} ({self.length} B) {self.detail}".rstrip()
        return f"{self.kind:7} {self.detail}"


@dataclass
class SpiNorFlash:
    size: int = 0x80000
    jedec: int = JEDEC_UNKNOWN_4MBIT
    rems: int | None = None
    res_id: int | None = None
    busy_polls: int = 1          # status reads that still report BUSY after a write op
    erase_polls: int | None = None  # the same after an erase, if it is to take longer
    uid: int = 0x0102A1B2C3D4E5F6  # 0x4B unique ID, synthetic, wire byte 0 = bits 63..56
    data: bytearray = field(default=None)
    log: list[FlashOp] = field(default_factory=list)

    def __post_init__(self):
        part = KNOWN_PARTS.get(self.jedec, {})
        if self.rems is None:
            self.rems = part.get("rems", 0xFFFF)
        if self.res_id is None:
            self.res_id = part.get("res", 0xFF)
        if self.data is None:
            self.data = bytearray(b"\xff" * self.size)
        self.selected = False
        self.dpd = False
        self.wel = False
        self.busy_left = 0
        self.status_extra = 0     # WRSR-written bits (BP etc.), not enforced
        self._cmd = bytearray()
        self._resp_pos = 0
        self.cs_transactions = 0
        self.opcodes: list[int] = []      # first byte of every CS transaction, in order
        self.on_erase_poll = None         # called at every status read during an erase
        self.erasing = False           # what it is busy with, if it is

    # ---- pin level interface ------------------------------------------------------------
    def set_cs(self, level: int):
        """level 0 = selected (CS# low)."""
        sel = level == 0
        if sel and not self.selected:
            self._cmd = bytearray()
        elif not sel and self.selected:
            self._finish()
            self.cs_transactions += 1
        self.selected = sel

    def xfer(self, mosi: int) -> int:
        """Clock one byte while selected; returns the MISO byte."""
        if not self.selected:
            return UNDRIVEN
        self._cmd.append(mosi & 0xFF)
        return self._respond(len(self._cmd) - 1)

    # ---- protocol ------------------------------------------------------------------------
    def _status(self) -> int:
        busy = 1 if self.busy_left > 0 else 0
        if busy and self.erasing and self.on_erase_poll:
            self.on_erase_poll()
        if self.busy_left > 0:
            self.busy_left -= 1
        return busy | (0x02 if self.wel else 0) | (self.status_extra & 0xFC)

    def _addr(self) -> int:
        c = self._cmd
        return ((c[1] << 16) | (c[2] << 8) | c[3]) % self.size

    def _respond(self, i: int) -> int:
        """MISO for byte index i of the current transaction (0 = opcode)."""
        op = self._cmd[0]
        if self.dpd:
            if op == 0xAB and i >= 4:
                return self.res_id
            return UNDRIVEN
        if i == 0 or (self.busy_left > 0 and op != 0x05):
            return UNDRIVEN
        if op == 0x9F:
            j = (self.jedec >> 16, (self.jedec >> 8) & 0xFF, self.jedec & 0xFF)
            return j[(i - 1) % 3]
        if op == 0x90:
            if i < 4:
                return UNDRIVEN
            first = self._cmd[3] & 1
            ids = (self.rems >> 8, self.rems & 0xFF)
            return ids[(i - 4 + first) % 2]
        if op == 0xAB:
            return self.res_id if i >= 4 else UNDRIVEN
        if op == 0x4B:                            # read unique ID: 4 dummy bytes, 8 ID bytes
            if 5 <= i < 13:
                return (self.uid >> (8 * (12 - i))) & 0xFF
            return UNDRIVEN
        if op == 0x05:
            return self._status()
        if op == 0x03:
            if i < 4:
                return UNDRIVEN
            return self.data[(self._addr() + i - 4) % self.size]
        if op == 0x0B:
            if i < 5:
                return UNDRIVEN
            return self.data[(self._addr() + i - 5) % self.size]
        return UNDRIVEN

    def _finish(self):
        c = self._cmd
        if not c:
            return
        op = c[0]
        self.opcodes.append(op)
        if self.dpd:
            if op == 0xAB:
                self.dpd = False
                self.log.append(FlashOp("power", detail="AB: released from deep power-down"))
            else:
                self.log.append(FlashOp("ignored", detail=f"cmd {op:02X} ({len(c)} B) ignored in deep power-down"))
            return
        if self.busy_left > 0 and op != 0x05:
            self.log.append(FlashOp("ignored", detail=f"cmd {op:02X} ({len(c)} B) ignored while busy"))
            return
        if op == 0xB9:
            self.dpd = True
            self.log.append(FlashOp("power", detail="B9: deep power-down"))
        elif op == 0xAB:
            pass                                  # already awake: no-op
        elif op == 0x06:
            self.wel = True
        elif op == 0x04:
            self.wel = False
        elif op == 0x01:
            if self.wel and len(c) >= 2:
                self.status_extra = c[1] & 0xFC
                self.log.append(FlashOp("wrsr", detail=f"WRSR ({len(c) - 1} B)"))
                self.busy_left, self.erasing = self.busy_polls, False
            else:
                self.log.append(FlashOp("refused", detail="WRSR without WEL"))
            self.wel = False
        elif op == 0x02:
            self._page_program(c)
        elif op in (0x20, 0x52, 0xD8, 0x60, 0xC7):
            self._erase(c)
        elif op in (0x03, 0x0B, 0x05, 0x9F, 0x90, 0x4B):
            pass
        else:
            self.log.append(FlashOp("ignored", detail=f"unsupported cmd {op:02X} ({len(c)} B)"))

    def _page_program(self, c: bytearray):
        if len(c) < 4:
            self.log.append(FlashOp("refused", detail="PP without address"))
            return
        addr = self._addr()
        payload = bytes(c[4:])
        if not self.wel:
            self.log.append(FlashOp("refused", addr, len(payload), "PP without WEL"))
            return
        if len(payload) > PAGE:                    # only the last 256 bytes are kept
            payload = payload[-PAGE:]
        page = addr & ~(PAGE - 1)
        before = bytearray()
        after = bytearray()
        for k, b in enumerate(payload):
            a = page | ((addr + k) & (PAGE - 1))   # wraps inside the page
            before.append(self.data[a])
            self.data[a] &= b                      # NOR: program clears bits only
            after.append(self.data[a])
        wrap = (addr & (PAGE - 1)) + len(payload) > PAGE
        self.log.append(FlashOp("program", addr, len(payload),
                                "(WRAPPED in page)" if wrap else "",
                                bytes(before), bytes(after), payload))
        self.wel = False
        self.busy_left, self.erasing = self.busy_polls, False

    def _erase(self, c: bytearray):
        op = c[0]
        if not self.wel:
            self.log.append(FlashOp("refused", detail=f"erase {op:02X} without WEL"))
            return
        if op in (0x60, 0xC7):
            start, n = 0, self.size
        else:
            if len(c) < 4:
                self.log.append(FlashOp("refused", detail=f"erase {op:02X} without address"))
                return
            n = {0x20: 0x1000, 0x52: 0x8000, 0xD8: 0x10000}[op]
            start = self._addr() & ~(n - 1)
        self.data[start:start + n] = b"\xff" * n
        self.log.append(FlashOp("erase", start, n, f"cmd {op:02X}"))
        self.wel = False
        self.busy_left = self.busy_polls if self.erase_polls is None else self.erase_polls
        self.erasing = True

    # ---- host-side helpers (drive the SPI protocol, as a ROM/bootloader would) ----------
    def transaction(self, out: bytes, n_in: int = 0) -> bytes:
        self.set_cs(0)
        for b in out:
            self.xfer(b)
        got = bytes(self.xfer(0) for _ in range(n_in))
        self.set_cs(1)
        return got

    def release_dpd(self):
        """CS toggle + AB, like spi_flash_release_from_power_down()."""
        self.set_cs(0)
        self.set_cs(1)
        self.transaction(b"\xab")

    def spi_read(self, addr: int, n: int) -> bytes:
        return self.transaction(bytes([0x03, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF]), n)

    def power_cycle(self):
        """Power removed and restored: volatile state is lost, the array is kept."""
        self.dpd = False
        self.wel = False
        self.busy_left = 0
        self.selected = False
        self._cmd = bytearray()

    def writes(self) -> list[FlashOp]:
        return [op for op in self.log if op.kind in ("program", "erase", "wrsr")]


class Da14585Spi:
    """SPI controller registers (offsets from 0x50001200), master mode only."""
    CTRL, RXTX0, RXTX1, CLR_INT, CTRL1 = 0x0, 0x2, 0x4, 0x6, 0x8
    SPI_INT_BIT = 0x2000
    SPI_TXH = 0x0800

    def __init__(self, device: SpiNorFlash):
        self.dev = device
        self.ctrl = 0
        self.ctrl1 = 0
        self.tx1 = 0
        self.rx = 0
        self.int_bit = False
        self.words = 0

    def word_bits(self) -> int:
        return {0: 8, 1: 16, 2: 32, 3: 9}[(self.ctrl >> 7) & 3]

    def read(self, off: int) -> int:
        if off == self.CTRL:
            return (self.ctrl & ~(self.SPI_INT_BIT | self.SPI_TXH)) | (self.SPI_INT_BIT if self.int_bit else 0)
        if off == self.RXTX0:
            return self.rx & 0xFFFF
        if off == self.RXTX1:
            return (self.rx >> 16) & 0xFFFF
        if off == self.CTRL1:
            return self.ctrl1 & ~0x0008           # SPI_BUSY never set
        return 0

    def write(self, off: int, value: int):
        if off == self.CTRL:
            self.ctrl = value
        elif off == self.RXTX1:
            self.tx1 = value
        elif off == self.RXTX0:
            self._transfer(value)
        elif off == self.CLR_INT:
            self.int_bit = False
        elif off == self.CTRL1:
            self.ctrl1 = value

    def _transfer(self, low: int):
        bits = self.word_bits()
        if bits == 9:
            raise NotImplementedError("9-bit SPI words are not modelled")
        word = ((self.tx1 << 16) | low) if bits == 32 else low
        nbytes = bits // 8
        rx = 0
        for k in reversed(range(nbytes)):              # MSB first
            rx = (rx << 8) | self.dev.xfer((word >> (8 * k)) & 0xFF)
        self.rx = rx
        self.int_bit = True
        self.words += 1


def wire_cs(emu, flash: SpiNorFlash, port: int = 0, pin: int = 3):
    """Connect the flash CS# to a GPIO output latch of the emulator."""
    def on_edge(p, i, level):
        if (p, i) == (port, pin):
            flash.set_cs(level)
    emu.gpio.listeners.append(on_edge)
    flash.set_cs(emu.gpio.level(port, pin) if emu.gpio.latch[port] else 1)


# ------------------------------------------------------------------------------------
# self-test
# ------------------------------------------------------------------------------------

def _selftest():
    def wait(polls=1):
        for busy in [1] * polls + [0]:
            assert f.transaction(b"\x05", 1)[0] & 1 == busy

    f = SpiNorFlash(size=0x80000)
    assert f.transaction(b"\x9f", 3) == bytes.fromhex("856013")
    assert f.transaction(b"\x90\x00\x00\x00", 2) == bytes.fromhex("8512")
    f.transaction(b"\x06")
    f.transaction(b"\x02\x00\x01\x00" + bytes([0x0F, 0xF0]))
    assert f.spi_read(0x100, 1) == b"\xff" and f.log[-1].kind == "ignored"      # still busy
    wait()
    assert f.data[0x100:0x102] == bytes([0x0F, 0xF0])
    f.transaction(b"\x06")
    f.transaction(b"\x02\x00\x01\x00" + bytes([0xF3, 0x3F]))          # AND semantics
    wait()
    assert f.data[0x100:0x102] == bytes([0x03, 0x30])
    f.transaction(b"\x02\x00\x01\x00\x00")                           # no WEL: refused
    assert f.data[0x100] == 0x03 and f.log[-1].kind == "refused"
    assert f.spi_read(0x100, 2) == bytes([0x03, 0x30])
    f.transaction(b"\xb9")
    assert f.dpd and f.spi_read(0x100, 2) == b"\xff\xff"
    assert f.transaction(b"\x9f", 3) == b"\xff\xff\xff"
    f.transaction(b"\x06")
    f.transaction(b"\x20\x00\x00\x00")
    assert f.data[0x100] == 0x03                                      # ignored in DPD
    f.release_dpd()
    assert not f.dpd and f.spi_read(0x100, 1) == b"\x03"
    f.transaction(b"\x06")
    f.erase_polls = 3
    f.transaction(b"\x20\x00\x01\x23")
    f.transaction(b"\xb9")
    assert not f.dpd                                                  # ignored while busy
    wait(3)
    assert f.data[0:0x1000] == b"\xff" * 0x1000
    assert [op.kind for op in f.writes()] == ["program", "program", "erase"]

    w = SpiNorFlash(size=0x40000, jedec=JEDEC_W25X20CL)
    assert w.transaction(b"\x9f", 3) == bytes.fromhex("ef3012")
    assert w.transaction(b"\x90\x00\x00\x01", 2) == bytes.fromhex("11ef")

    spi = Da14585Spi(f)
    f.set_cs(0)
    spi.write(spi.CTRL, 2 << 7)              # 32-bit word: 03 + 24-bit address
    spi.write(spi.RXTX1, 0x0300)
    spi.write(spi.RXTX0, 0x0100)
    assert spi.read(spi.CTRL) & spi.SPI_INT_BIT
    spi.write(spi.CTRL, 0)                   # 8-bit
    spi.write(spi.RXTX0, 0)
    assert spi.read(spi.RXTX0) == 0xFF     # erased above
    f.set_cs(1)
    print("flashmodel self-test: OK")
    for op in f.log:
        print("  ", op)


if __name__ == "__main__":
    _selftest()
