# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""I2C master (DA14585 DesignWare block at 0x50001300) and two slaves, for the bench.

Opt-in: Emu.attach_i2c(DwI2c(...)). Without it the I2C registers stay a plain register
file (what test_recovery.py expects: our HAL sees "no answer").

Master model:
  * every command completes at once: STATUS reads ACTIVITY = MST_ACTIVITY = 0,
    TFNF = TFE = 1, RFNE = RX FIFO not empty; TXFLR = 0, RXFLR = RX FIFO level;
  * DATA_CMD write: bit 8 set = read command (the addressed slave's next byte goes to the
    RX FIFO), else a data byte to the slave; DATA_CMD read pops the RX FIFO;
  * a transfer (START ... STOP) ends at a STATUS read (the stock drivers poll for idle
    after each transfer), an ENABLE write or a TAR write; a read after writes in the same
    transfer is a repeated START. Our HAL polls STATUS (TFNF) before every byte and
    enables / disables the controller around every transaction: build the model with
    status_stop=False for it, so only ENABLE / TAR writes end a transfer;
  * TX_ABRT_SOURCE bit 0 (7-bit address NACK) when TAR names no slave; reading
    CLR_TX_ABRT clears it;
  * the other registers are a register file.
Not modelled: timing, clock stretching, interrupts, DMA, slave mode, 10-bit addresses.

Slaves:
  * Bm8563 (0x51): 16 registers, auto-incrementing pointer (the first byte of a write
    transfer); time registers 2..8 in BCD run from a start time on the bench's fake
    clock (Emu.now_us);
  * Shtc3 (0x70): 16-bit commands; 0x7CA2 (stock: measure, T first, clock stretching)
    loads 6 bytes T, CRC, RH, CRC (CRC-8 0x31, init 0xFF) from a set temperature and
    humidity at once. 0x7866 (ours: the same without clock stretching) does the same,
    but with a `clock` (ms) the result is ready only 12.1 ms (datasheet max) after the
    command: an earlier read returns 0xFF bytes (a CRC error for the driver; the real
    sensor NACKs). 0x3517 wakes, 0xB098 sleeps, 0xEFC8 reads the ID (0x0807). With a
    clock, `log` records (t_ms, "cmd", command) and (t_ms, "read", ready).
"""
from __future__ import annotations

import datetime as _dt

I2C_BASE = 0x50001300
CON, TAR, DATA_CMD = 0x00, 0x04, 0x10
CLR_TX_ABRT, ENABLE, STATUS, TXFLR, RXFLR, TX_ABRT_SOURCE = 0x54, 0x6C, 0x70, 0x74, 0x78, 0x80
ENABLE_STATUS = 0x9C


class I2cSlave:
    addr = 0

    def start(self):
        """START (or repeated START) addressed to this slave."""

    def write(self, b: int, first: bool):
        """A data byte; first = the first byte of a write transfer."""

    def read(self) -> int:
        return 0xFF


def _bcd(v: int) -> int:
    return (v // 10) << 4 | (v % 10)


def _unbcd(v: int) -> int:
    return (v >> 4) * 10 + (v & 0xF)


class Bm8563(I2cSlave):
    addr = 0x51

    def __init__(self, emu, start: _dt.datetime = _dt.datetime(2026, 12, 19, 12, 34, 0)):
        self.emu = emu
        self.regs = bytearray(16)
        self.ptr = 0
        self.base = start
        self.base_us = 0
        self.writes: list[tuple[int, int]] = []      # (register, value)

    def now(self) -> _dt.datetime:
        return self.base + _dt.timedelta(microseconds=self.emu.now_us - self.base_us)

    def _time_regs(self) -> bytes:
        t = self.now()
        return bytes([_bcd(t.second), _bcd(t.minute), _bcd(t.hour), _bcd(t.day),
                      (t.weekday() + 1) % 7, _bcd(t.month), _bcd(t.year % 100)])

    def write(self, b: int, first: bool):
        if first:
            self.ptr = b & 0xF
            return
        self.writes.append((self.ptr, b))
        if 2 <= self.ptr <= 8:
            tr = bytearray(self._time_regs())
            tr[self.ptr - 2] = b
            try:
                self.base = _dt.datetime(2000 + _unbcd(tr[6]), _unbcd(tr[5] & 0x1F),
                                         _unbcd(tr[3] & 0x3F), _unbcd(tr[2] & 0x3F),
                                         _unbcd(tr[1] & 0x7F), _unbcd(tr[0] & 0x7F))
                self.base_us = self.emu.now_us
            except ValueError:
                pass                                 # partial update: invalid until done
        else:
            self.regs[self.ptr] = b
        self.ptr = (self.ptr + 1) & 0xF

    def read(self) -> int:
        p = self.ptr
        self.ptr = (p + 1) & 0xF
        if 2 <= p <= 8:
            return self._time_regs()[p - 2]
        return self.regs[p]


def crc8_sht(data: bytes) -> int:
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


class Shtc3(I2cSlave):
    addr = 0x70

    MEAS_MS = 12.1

    def __init__(self, temp_c: float = 20.1, rh: float = 58.0, clock=None):
        self.temp_c, self.rh = temp_c, rh
        self.cmd: list[int] = []
        self.out: list[int] = []
        self.commands: list[int] = []
        self.clock = clock
        self.ready_at: float | None = None
        self.log: list[tuple[float, str, int]] = []
        self.first_read = False

    def start(self):
        self.cmd = []
        self.first_read = True

    def _result(self) -> list[int]:
        t = round((self.temp_c + 45) * 65535 / 175)
        h = round(self.rh * 65535 / 100)
        tb, hb = t.to_bytes(2, "big"), h.to_bytes(2, "big")
        return [*tb, crc8_sht(tb), *hb, crc8_sht(hb)]

    def write(self, b: int, first: bool):
        if first:
            self.cmd = []
        self.cmd.append(b)
        if len(self.cmd) == 2:
            c = self.cmd[0] << 8 | self.cmd[1]
            self.commands.append(c)
            if self.clock is not None:
                self.log.append((self.clock(), "cmd", c))
            if c == 0x7CA2:
                self.out = self._result()
            elif c == 0x7866:
                self.out = self._result()
                self.ready_at = None if self.clock is None else self.clock() + self.MEAS_MS
            elif c == 0xEFC8:
                ib = (0x0807).to_bytes(2, "big")
                self.out, self.ready_at = [*ib, crc8_sht(ib)], None

    def read(self) -> int:
        ready = self.ready_at is None or self.clock() >= self.ready_at
        if self.first_read:
            self.first_read = False
            if self.clock is not None:
                self.log.append((self.clock(), "read", int(ready)))
        if not ready:
            return 0xFF
        return self.out.pop(0) if self.out else 0xFF


class DwI2c:
    def __init__(self, *slaves: I2cSlave, status_stop: bool = True):
        self.slaves = {s.addr: s for s in slaves}
        self.status_stop = status_stop
        self.regs: dict[int, int] = {}
        self.rx: list[int] = []
        self.in_xfer = False
        self.last_write = False
        self.abort = 0
        self.log: list[tuple[int, str, int]] = []   # (slave address, "w"/"r", byte)

    def _slave(self) -> I2cSlave | None:
        return self.slaves.get(self.regs.get(TAR, 0) & 0x7F)

    def _stop(self):
        self.in_xfer = False

    def read(self, off: int) -> int:
        if off == STATUS:
            if self.status_stop:
                self._stop()
            return 0x06 | (0x08 if self.rx else 0)
        if off == RXFLR:
            return len(self.rx)
        if off == TXFLR:
            return 0
        if off == DATA_CMD:
            return self.rx.pop(0) if self.rx else 0
        if off == TX_ABRT_SOURCE:
            return self.abort
        if off == CLR_TX_ABRT:
            self.abort = 0
            return 0
        if off == ENABLE_STATUS:
            return self.regs.get(ENABLE, 0) & 1
        return self.regs.get(off, 0)

    def write(self, off: int, value: int):
        if off in (ENABLE, TAR):
            self._stop()
        if off == DATA_CMD:
            self._data_cmd(value)
            return
        self.regs[off] = value & 0xFFFF

    def _data_cmd(self, v: int):
        s = self._slave()
        is_read = bool(v & 0x100)
        new = not self.in_xfer or (is_read and self.last_write)
        if s is None:
            self.abort |= 1
            if is_read:
                self.rx.append(0xFF)
            self.in_xfer, self.last_write = True, not is_read
            return
        if new:
            s.start()
        if is_read:
            b = s.read() & 0xFF
            self.rx.append(b)
            self.log.append((s.addr, "r", b))
        else:
            s.write(v & 0xFF, first=not self.in_xfer or not self.last_write)
            self.log.append((s.addr, "w", v & 0xFF))
        self.in_xfer, self.last_write = True, not is_read
