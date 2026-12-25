# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""I2C master (DA14585 DesignWare block at 0x50001300) and two slaves, for the bench.

devices.py connects them to every emulated clock. Without a model, Emu.attach_i2c(None), the
I2C registers are a plain register file: the controller never answers and our HAL runs into
its timeouts (slow to emulate). Without slaves every address is refused at once.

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
  * TX_ABRT_SOURCE bit 0 (7-bit address NACK) when TAR names no slave or one that
    refuses, bit 3 (data NACK) when the slave does not take a byte: the rest of that
    transfer does not reach the slave. Reading CLR_TX_ABRT clears both;
  * the other registers are a register file.
Not modelled: timing, clock stretching, interrupts, DMA, slave mode, 10-bit addresses.

`log` holds (slave address, kind, byte) of every byte written ("w") or read ("r"), and of
every try that got no answer to the address ("n").

Slaves (`refuse`, a fault, off by default: no answer to the address):
  * Bm8563 (0x51): 16 registers, auto-incrementing pointer (the first byte of a write
    transfer); time registers 2..8 in BCD run from a start time on `clock` (ms). A
    transfer sees them frozen, and what it wrote takes effect together at its end; a set
    that is no valid time is held as written.
    `vl` is bit 7 of the seconds register, cleared by writing it as 0. `writes` logs
    (register, value) of every byte taken. Fault `nack` = (register, n): of a write
    transfer that starts at this register only the first n bytes, the pointer included,
    are taken. Fault `refuse_readback`: the first transfer after a write to the time
    registers gets no answer. Not modelled: STOP, alarms, timer, the century bit and a
    weekday that does not fit the date;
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
    refuse = False                      # fault: NACK the address

    def start(self):
        """START (or repeated START) addressed to this slave."""

    def stop(self):
        """The transfer ended."""

    def takes(self, n: int) -> bool:
        """Is the next written byte acknowledged? n = bytes written in this transfer so far."""
        return True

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

    def __init__(self, start: _dt.datetime, clock):
        self.clock = clock
        self.regs = bytearray(16)
        self.ptr = 0
        self.base = start
        self.base_ms = clock()
        self.vl = False
        self.held: bytes | None = None               # time registers that hold no valid time
        self.xfer: bytearray | None = None           # time registers as this transfer sees them
        self.time_written = False
        self.start_reg = 0                           # the pointer this transfer began with
        self.nack: tuple[int, int] | None = None
        self.refuse_readback = False                 # fault, see above
        self.refuse_once = False                     # it refuses the transfer that comes now
        self.writes: list[tuple[int, int]] = []      # (register, value)

    def now(self) -> _dt.datetime:
        return self.base + _dt.timedelta(milliseconds=self.clock() - self.base_ms)

    def written(self, first: int, last: int) -> list[tuple[int, int]]:
        """The logged writes to registers first..last."""
        return [w for w in self.writes if first <= w[0] <= last]

    def _time_regs(self) -> bytes:
        t = self.now()
        r = self.held or bytes([_bcd(t.second), _bcd(t.minute), _bcd(t.hour), _bcd(t.day),
                                (t.weekday() + 1) % 7, _bcd(t.month), _bcd(t.year % 100)])
        return bytes([r[0] & 0x7F | (0x80 if self.vl else 0)]) + r[1:]

    def _set_time(self, r: bytes):
        """The time registers after a transfer that wrote to them."""
        self.vl = self.vl and bool(r[0] & 0x80)
        v = [r[6], r[5] & 0x1F, r[3] & 0x3F, r[2] & 0x3F, r[1] & 0x7F, r[0] & 0x7F]
        try:
            if any(x & 0xF > 9 or x >> 4 > 9 for x in v):
                raise ValueError("not BCD")
            y, *rest = map(_unbcd, v)
            self.base = _dt.datetime(2000 + y, *rest)
            self.base_ms = self.clock()
            self.held = None
        except ValueError:
            self.held = bytes(r)

    def start(self):
        if self.xfer is None:
            self.xfer = bytearray(self._time_regs())
            self.time_written = False

    def stop(self):
        if self.refuse_once:
            self.refuse_once = self.refuse = False
        if self.xfer is not None and self.time_written:
            self._set_time(self.xfer)
            self.refuse_once = self.refuse = self.refuse_readback
        self.xfer = None

    def takes(self, n: int) -> bool:
        # n = 0 is the register pointer: the start register is not known yet
        return self.nack is None or n == 0 or self.start_reg != self.nack[0] or n < self.nack[1]

    def write(self, b: int, first: bool):
        if first:
            self.ptr = self.start_reg = b & 0xF
            return
        self.writes.append((self.ptr, b))
        if 2 <= self.ptr <= 8:
            self.xfer[self.ptr - 2] = b
            self.time_written = True
        else:
            self.regs[self.ptr] = b
        self.ptr = (self.ptr + 1) & 0xF

    def read(self) -> int:
        p = self.ptr
        self.ptr = (p + 1) & 0xF
        if 2 <= p <= 8:
            return self.xfer[p - 2]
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
        self.sent = 0                               # bytes the slave took in this transfer
        self.nacked = False                         # it did not take one: transfer over
        self.abort = 0
        self.log: list[tuple[int, str, int]] = []   # (slave address, "w"/"r"/"n", byte)

    def _slave(self) -> I2cSlave | None:
        return self.slaves.get(self.regs.get(TAR, 0) & 0x7F)

    def _stop(self):
        s = self._slave()
        if self.in_xfer and s is not None:
            s.stop()
        self.in_xfer = self.nacked = False
        self.sent = 0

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
        absent = s is None or s.refuse
        if absent:
            self.abort |= 1
            self.log.append((self.regs.get(TAR, 0) & 0x7F, "n", v & 0xFF))
        elif not is_read and not self.nacked and not s.takes(self.sent):
            self.abort |= 8
            self.nacked = True
        if absent or self.nacked:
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
            self.sent += 1
        self.in_xfer, self.last_write = True, not is_read
