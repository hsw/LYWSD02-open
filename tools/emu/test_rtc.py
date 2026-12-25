# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""RTC (BM8563) time and settings (FULL).

The boot harness is test_recovery.py's (kernel-timer model, the real
app_main_periph_init after the recovery window, the real minute tick). On top, the I2C
master model with i2cmodel.Bm8563, whose time runs on the kernel-timer clock and which
logs every register write, and with the SHTC3, so that the display shows a temperature
with its unit. "The display shows" = time and unit in the frame of the display job.

Checks:
  model    the RTC model itself, driven through the master's registers: a burst that is
           valid only as a whole (31 January while the model is in November), the VL bit,
           a refused transfer, a NACK after some bytes;
  boot     a valid settings record is used and still there afterwards, a valid time is
           shown and the minute tick follows it; neither the record nor the time registers
           are written;
  store    a record that is not good is written once, with the defaults or, if only a
           register outside the settings is wrong, with the same settings;
  retry    no answer or a refused store at boot: no time is shown, the next minute tick
           tries again.
Connections and disconnections go through the SDK's message handlers of the application
task and the callbacks of user_app.c. A client's write goes through the SDK's handler of
the profile task (CUSTS1), found in its message table; the answer is the ATT status in the
confirmation that the handler sends. Its messages and the ones of the application are
delivered in their order, each to the task it is sent to. Not run: the stack's ATT layer and
its attribute database (ROM). In its place stands a table of the values that the profile task
stores, and a read here gets the table after all messages sent so far. So the tests show
which messages are sent, where and in which order, but not what the stack does with a read
that it has already when they are sent.

On a MINIMAL image (no RTC code) the test passes with 0 checks.

--type N: every scenario on a clock with this panel type (default: 0, WF).

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_rtc.py [-v] [--type N]
"""
from __future__ import annotations

import datetime as dt
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

import i2cmodel as im
from emu_core import dwarf_lookup, pack_struct
from fwboard import build_id, is_minimal, our_elf
from i2cmodel import Bm8563, DwI2c, Shtc3
from test_recovery import ATT_ERR_APP_ERROR, PERIPH_T, RESULTS, Unit, check, finish

SEC, YEAR = 0x02, 0x08                  # the time registers
SET_REG, SET_LAST = 0x09, 0x0F          # the settings record (fw/app/app_logic.h)
SET_LEN = SET_LAST - SET_REG + 1
CTRL1, CTRL2 = 0x00, 0x01
RAW_DEG_F, RAW_DEG_C, MINUS = 0x1B, 0x1C, 13    # eink.h: EINK_S_DEG_*, EINK_GLYPH_MINUS
NO_TIME = "--:--"
RTC_FAIL, RTC_UNSET, RTC_OK = 0, 1, 2   # rtc_state_t
IMPLEMENTED = bytes.fromhex("ffbfbf878383ff")   # bits the chip has in 0x09..0x0F
START = dt.datetime(2026, 12, 24, 12, 34, 20)
# a client writes here: the boot's display updates are over, 12:35:15 in the RTC
WRITE_T = PERIPH_T + 45_000 - 10
NEW_T = dt.datetime(2027, 1, 31, 23, 59, 30)    # ... and sets this time
CONN_TICK_MS = 1000
MEASURE = 0x7866                        # the SHTC3 command
CUSTS1_TASK, CUSTS1_HDL = 20, 0x30      # any task number and first handle for the profile
WF, LN, A1 = 0, 1, 6                    # panel types; 4 is not driven
PTYPE = int(sys.argv[sys.argv.index("--type") + 1]) if "--type" in sys.argv else WF
IDX: dict[str, int] = {}                # attribute indexes, message and task ids, from DWARF


def record(tz: int, fahrenheit: bool) -> bytes:
    """The settings record as the firmware stores it in registers 0x09..0x0F."""
    return bytes([0x80 | 0x15 << 2 | int(fahrenheit), 0x80 | (tz ^ 0x2A) & 0x3F, 0x80, 0x80,
                  0x00, 0x03, tz & 0xFF])


def epoch(t: dt.datetime) -> int:
    return int(t.replace(tzinfo=dt.timezone.utc).timestamp())


def local(t: dt.datetime, tz: int) -> str:
    return (t + dt.timedelta(hours=tz)).strftime("%H:%M")


class Bench:
    """One power-on boot with RTC and SHTC3 on the bus; the peripherals start at PERIPH_T."""

    def __init__(self, name: str, rec: bytes, start: dt.datetime = START, vl: bool = False,
                 ptype: int = PTYPE):
        self.u = Unit(f"rtc-{name}", fast_flash=True, hwcfg=bytes([0xF2, ptype << 4]) + bytes(7))
        r = self.r = self.u.boot()
        e = self.e = r.e
        if ptype == A1:
            self.busy(True)
        rtc = self.rtc = Bm8563(start, clock=lambda: float(r.now))
        rtc.regs[SET_REG:SET_LAST + 1] = rec
        rtc.vl = vl
        self.bus = DwI2c(rtc, Shtc3(clock=lambda: float(r.now)), status_stop=False)
        e.attach_i2c(self.bus)
        s, _ = dwarf_lookup(e.elf.path, ("app_main.c",), structs=("app_settings_t",))
        self.set_t = s["app_settings_t"]
        s, _ = dwarf_lookup(e.elf.path, ("eink.c",), structs=("eink_job_t",))
        job = s["eink_job_t"]
        # DISP_JOB: eink_job, or tjob.base (offset 0) in the EINK_TEST image
        self.frame = e.elf.addr("eink_job" if e.elf.has("eink_job") else "tjob") + job["frame"][0]
        self.frame_len = job["full"][0] - job["frame"][0]
        self.prev = self.frame + job["prev"][0] - job["frame"][0]
        self.raw, self.scratch = bytes(30), e.alloc(64)

        def rendered(em):
            self.raw = em.read(em.arg(0), len(self.raw))
        e.probe(e.elf.addr("eink_raw_render"), rendered)
        self.ticks: list[int] = []      # t of every minute tick
        e.probe(e.elf.addr("minute_timer_cb"), lambda _em: self.ticks.append(r.now))
        self.updates: list[int] = []    # t of every display update
        e.probe(e.elf.addr("eink_job_start"), lambda _em: self.updates.append(r.now))
        self._profile()

    def quiet(self) -> bool:
        """No I2C transfer, not even one without an answer, and no other peripheral access."""
        return not self.bus.log and not self.r.periph_access

    def record(self) -> bytes:
        return bytes(self.rtc.regs[SET_REG:SET_LAST + 1])

    def stored(self) -> bytes:
        """Every byte written to the settings registers so far, checked to be in order."""
        w = self.rtc.written(SET_REG, SET_LAST)
        assert [r for r, _ in w] == [SET_REG + i % SET_LEN for i in range(len(w))], w
        return bytes(v for _, v in w)

    def settings(self) -> tuple[int, bool]:
        """(time zone, Fahrenheit) the application works with."""
        a = self.e.elf.addr("settings")
        tz = self.e.u8(a + self.set_t["tz_hours"][0])
        return tz - 256 if tz > 127 else tz, bool(self.e.u8(a + self.set_t["fahrenheit"][0]))

    def state(self) -> int:
        return self.e.u8(self.e.elf.addr("rtc_state"))

    def utc(self) -> int:
        return self.e.u32(self.e.elf.addr("last_utc"))

    def fault(self, reg: int | None = None, after: int | None = None):
        """Writes that start at `reg` get a NACK after `after` bytes; no answer at all without
        arguments."""
        self.rtc.refuse = reg is None
        self.rtc.nack = None if reg is None else (reg, after)

    def heal(self):
        self.rtc.refuse, self.rtc.nack = False, None
        self.rtc.refuse_readback = self.rtc.refuse_once = False

    def write(self, attribute: str, value: bytes) -> int:
        """A client's write; the ATT status it is answered with."""
        e, handle = self.e, CUSTS1_HDL + IDX[attribute]
        m, buf = self.msg["gattc_write_req_ind"], self.param
        e.write(buf, bytes(m["value"][0]) + value)
        e.write(buf + m["handle"][0], struct.pack("<H", handle))
        e.write(buf + m["length"][0], struct.pack("<H", len(value)))
        self.answers.clear()
        self._custs1("GATTC_WRITE_REQ_IND")
        self._deliver()
        (to, status), = self.answers            # one answer, for this attribute
        assert to == handle
        return status

    def read(self, attribute: str) -> bytes:
        """The stored value, once every message sent so far is handled; empty if there is
        none."""
        self._deliver()
        return self.values.get(CUSTS1_HDL + IDX[attribute], b"")

    def write_time(self, t: dt.datetime, tz: int | None = None) -> int:
        """A client's clock write, 5 bytes or 4 without a time zone; the ATT status."""
        return self.write("ENV_IDX_TIME_VAL", struct.pack("<I", epoch(t))
                          + (b"" if tz is None else bytes([tz & 0xFF])))

    def write_units(self, fahrenheit: bool) -> int:
        return self.write("ENV_IDX_UNITS_VAL", b"\x01" if fahrenheit else b"\xff")

    def tick_ms(self) -> int:
        """Time to the next minute tick."""
        return self.r.timers[self.e.u8(self.e.elf.addr("minute_timer"))][0] - self.r.now

    def tick_aligned(self) -> bool:
        """One minute tick is due, just after the full minute of the RTC."""
        cb = self.e.elf.addr("minute_timer_cb") & ~1
        return [t[2] & ~1 for t in self.r.timers.values()].count(cb) == 1 and \
            0 <= self.tick_ms() - (60 - self.rtc.now().second) * 1000 <= 100

    def _profile(self):
        """The profile task as after its creation, the kernel's messages, and the stored
        values. `sent` gets (t, attribute, value) of every value that the application sends
        to the profile task to store, and (t, -message id, b"") of every other message."""
        e, size = self.e, 128
        self.sent: list[tuple[int, int, bytes]] = []
        self.queue: list[tuple[int, int, bytes]] = []   # (message id, destination, parameters)
        self.answers: list[tuple[int, int]] = []        # (handle, status)
        self.values: dict[int, bytes] = {}              # by handle
        self.param = e.alloc(size)
        self.msg, _ = dwarf_lookup(e.elf.path, ("custs1_task.c",), structs=(
            "custs1_env_tag", "custs1_val_set_req", "gattc_write_req_ind", "gattc_write_cfm",
            "ke_msg_handler", "ke_state_handler"))
        s, _ = dwarf_lookup(e.elf.path, ("prf.c",), structs=("prf_task_env",))
        env = e.alloc(self.msg["custs1_env_tag"]["__size__"][0])
        e.write(env, pack_struct(self.msg["custs1_env_tag"], {      # prf_env: two task numbers
            "prf_env": IDX["TASK_APP"] | CUSTS1_TASK << 16, "shdl": CUSTS1_HDL,
            "max_nb_att": e.u16(e.elf.addr("custs1_att_max_nb"))}))
        e.write(e.elf.addr("prf_env"), pack_struct(s["prf_task_env"], {
            "env": env, "task": CUSTS1_TASK, "id": IDX["TASK_ID_CUSTS1"]}))
        buf, ids = e.alloc(size), []

        def alloc(em):                  # (id, destination, source, parameter length)
            assert em.arg(3) <= size
            ids.append((em.arg(0) & 0xFFFF, em.arg(1) & 0xFFFF, em.arg(3)))
            return buf

        def send(_em):
            msg, to, n = ids[-1]
            self.queue.append((msg, to, e.read(buf, n)))
            if msg == IDX["CUSTS1_VAL_SET_REQ"]:
                m = self.msg["custs1_val_set_req"]
                self.sent.append((self.r.now, e.u16(buf + m["handle"][0]),
                                  e.read(buf + m["value"][0], e.u16(buf + m["length"][0]))))
            else:
                self.sent.append((self.r.now, -msg, b""))

        def store(em):                  # (handle, length, offset, value); 0 = no error
            assert em.arg(2) == 0
            self.values[em.arg(0)] = em.read(em.arg(3), em.arg(1))
            return 0
        e.rom_impl("ke_msg_alloc", alloc)
        e.rom_impl("ke_msg_send", send)
        e.rom_impl("attmdb_att_set_value", store)
        if e.rom is None:               # it leads to the SDK's function, which looks in prf_env
            e.rom_impl("prf_get_task_from_id", lambda em:
                       CUSTS1_TASK if em.arg(0) == IDX["TASK_ID_CUSTS1"] else 0xFF)
        self.r.call("app_gatt_db_ready")

    def _custs1(self, msg: str):
        """The message with the parameters in self.param for the profile task."""
        e, h, m = self.e, self.msg["ke_state_handler"], self.msg["ke_msg_handler"]
        default = e.elf.addr("custs1_default_handler")
        table, n = e.u32(default + h["msg_table"][0]), e.u16(default + h["msg_cnt"][0])
        entry, = (a for a in range(table, table + n * m["__size__"][0], m["__size__"][0])
                  if e.u16(a + m["id"][0]) == IDX[msg])
        e.call(e.u32(entry + m["func"][0]), IDX[msg], self.param, CUSTS1_TASK,
               IDX["TASK_GATTC"])

    def _deliver(self):
        """The messages sent so far reach their tasks (connection index 0), first in, first
        out. One for another task does nothing here, like one that nobody checks."""
        while self.queue:
            msg, to, data = self.queue.pop(0)
            self.e.write(self.param, data)
            if (msg, to) == (IDX["CUSTS1_VAL_SET_REQ"], CUSTS1_TASK):
                self._custs1("CUSTS1_VAL_SET_REQ")
            elif (msg, to) == (IDX["CUSTS1_VAL_WRITE_IND"], IDX["TASK_APP"]):
                self.r.call("user_catch_rest_hndl", msg, self.param, IDX["TASK_APP"], CUSTS1_TASK)
            elif (msg, to) == (IDX["GATTC_WRITE_CFM"], IDX["TASK_GATTC"]):
                m = self.msg["gattc_write_cfm"]
                self.answers.append((self.e.u16(self.param + m["handle"][0]),
                                     self.e.u8(self.param + m["status"][0])))

    def _gapc(self, handler: str, state: int, param: int):
        """A message of the connection (index 0) for the SDK's application task."""
        self.e.rom_impl("ke_state_get", lambda _em: state)
        self.e.rom_impl("ke_state_set", lambda _em: None)
        self.r.call(handler, 0, param, 0, IDX["TASK_ID_GAPC"])

    def connect(self):
        """A client connects. What the application sends meanwhile is not delivered yet."""
        e = self.e
        s, _ = dwarf_lookup(e.elf.path, ("user_app.c",), structs=("gapc_connection_req_ind",))
        m = s["gapc_connection_req_ind"]
        buf = e.alloc(m["__size__"][0])
        e.write(buf, bytes(m["__size__"][0]))
        for k, v in (("con_interval", 24), ("sup_to", 500)):    # 30 ms, 5 s
            e.write(buf + m[k][0], struct.pack("<H", v))
        self._gapc("gapc_connection_req_ind_handler", IDX["APP_CONNECTABLE"], buf)

    def disconnect(self):
        self._gapc("gapc_disconnect_ind_handler", IDX["APP_CONNECTED"], self.e.alloc(8))

    def busy(self, high: bool):
        """The panel's BUSY line; only A1 needs it high = idle."""
        g = self.e.gpio.inputs
        g[0] = g[0] | 0x80 if high else g[0] & ~0x80

    def on_panel(self) -> bool:
        """The frame of the last display job is on the panel, as far as the driver knows."""
        return self.e.read(self.prev, self.frame_len) == self.e.read(self.frame, self.frame_len)

    def updating(self) -> bool:
        """A display update runs."""
        return self.e.u8(self.e.elf.addr("eink_busy")) != 0

    def shown(self) -> tuple[str, str]:
        """(time, unit) in the frame of the last display job, e.g. ("12:35", "F")."""
        raw, e, buf = self.raw, self.e, self.scratch
        e.write(buf, raw)
        self.r.call("eink_raw_render", buf, buf + 32)
        if e.read(buf + 32, self.frame_len) != e.read(self.frame, self.frame_len):
            return "not the job's frame", ""
        h1, h0, m1, m0 = ("-" if d == MINUS else str(d) for d in raw[:4])
        return f"{h1}{h0}:{m1}{m0}", "F" * (raw[RAW_DEG_F] == 1) + "C" * (raw[RAW_DEG_C] == 1)

    def redrawn(self, time: str, unit: str) -> bool:
        """A display update runs and shows this."""
        return self.updating() and self.shown() == (time, unit)


class Master:
    """The bus driven by hand, the way our HAL does it: enable, one transfer, disable."""

    def __init__(self, bus: DwI2c, addr: int):
        self.bus, self.addr = bus, addr

    def xfer(self, out: bytes, n: int = 0) -> tuple[bytes, int]:
        """Write `out`, then read n bytes. Returns (the bytes read, abort source)."""
        b = self.bus
        b.write(im.TAR, self.addr)
        b.write(im.ENABLE, 1)
        for x in out:
            b.write(im.DATA_CMD, x)
        for _ in range(n):
            b.write(im.DATA_CMD, 0x100)
        got = bytes(b.read(im.DATA_CMD) for _ in range(n))
        abort = b.read(im.TX_ABRT_SOURCE)
        b.read(im.CLR_TX_ABRT)
        b.write(im.ENABLE, 0)
        return got, abort


def scenario_model():
    print("\n== model: the RTC model itself ==")
    now = [0.0]
    rtc = Bm8563(dt.datetime(2026, 11, 15, 8, 0, 0), clock=lambda: now[0])
    rtc.vl = True
    m = Master(DwI2c(rtc, status_stop=False), rtc.addr)

    def regs(first: int, n: int) -> bytes:
        return m.xfer(bytes([first]), n)[0]

    now[0] = 5_000
    check("model: the time runs, VL is bit 7 of the seconds",
          regs(SEC, 7) == bytes.fromhex("85000815001126"), regs(SEC, 7).hex())
    m.xfer(bytes([0x00, 0x00, 0x00]))
    check("model: a write to other registers leaves the time and VL alone",
          regs(SEC, 1) == b"\x85" and not rtc.written(SEC, YEAR))
    # 2027-01-31 (a Sunday): with the old month, day 31 does not exist
    m.xfer(bytes([SEC]) + bytes.fromhex("30592331000127"))
    check("model: 31 January set while it is November, in one burst; VL cleared",
          regs(SEC, 7) == bytes.fromhex("30592331000127")
          and rtc.now() == dt.datetime(2027, 1, 31, 23, 59, 30), regs(SEC, 7).hex())
    now[0] += 30_000
    check("model: ... and it runs on from there", rtc.now() == dt.datetime(2027, 2, 1),
          str(rtc.now()))
    m.xfer(bytes([SEC]) + bytes.fromhex("00000031000227"))
    now[0] += 10_000
    check("model: 31 February is held as written", regs(SEC, 7) == bytes.fromhex("00000031000227"),
          regs(SEC, 7).hex())
    m.xfer(bytes([SEC]) + bytes.fromhex("00000001010227"))

    t0, n0 = rtc.now(), len(rtc.writes)
    rtc.refuse = True
    aborts = [m.xfer(bytes([SEC, 0x11]))[1], m.xfer(bytes([SEC]), 1)[1]]
    rtc.refuse = False
    check("model: a refused transfer: address NACK, nothing changes",
          aborts == [1, 1] and rtc.now() == t0 and len(rtc.writes) == n0, f"aborts {aborts}")

    old = bytes(range(0x11, 0x18))
    m.xfer(bytes([SET_REG]) + old)
    rtc.nack = SET_REG, 4
    _, abort = m.xfer(bytes([SET_REG]) + record(3, True))
    got = regs(SET_REG, SET_LEN)
    check("model: NACK after 4 bytes (pointer + 3): data NACK, only 3 registers change",
          abort == 8 and got == record(3, True)[:3] + old[3:], f"abort {abort}, {got.hex()}")
    _, abort = m.xfer(bytes([SEC]) + bytes.fromhex("00301202020227"))
    check("model: ... a transfer that starts at another register is taken",
          abort == 0 and rtc.now() == dt.datetime(2027, 2, 2, 12, 30), f"abort {abort}, {rtc.now()}")
    rtc.nack = None
    rtc.refuse_readback = True
    aborts = [m.xfer(bytes([SEC]) + bytes.fromhex("00301202020227"))[1],
              m.xfer(bytes([SEC]), 7)[1] & 1, m.xfer(bytes([SEC]), 7)[1]]
    rtc.refuse_readback = False
    check("model: only the transfer after a time write is refused", aborts == [0, 1, 0],
          f"aborts {aborts}")
    _, abort = m.xfer(bytes([SET_REG]) + record(3, True))
    check("model: ... and without the fault the record is written",
          abort == 0 and regs(SET_REG, SET_LEN) == record(3, True))


def scenario_boot():
    print("\n== boot: a valid record and a valid time are used and kept ==")
    for tz, f in ((-5, True), (14, False)):
        name = f"boot tz {tz:+d} {'F' if f else 'C'}"
        b = Bench(f"boot{tz:+d}", record(tz, f))
        r = b.r
        r.run_until(PERIPH_T - 10)
        check(f"{name}: no peripheral access in the recovery window", b.quiet(),
              f"{b.bus.log[:3]} {r.periph_access[:3]}")
        r.run_until(PERIPH_T)
        check(f"{name}: the record is used", b.settings() == (tz, f), str(b.settings()))
        check(f"{name}: the time is used", b.state() == RTC_OK and b.utc() == epoch(b.rtc.now()),
              f"state {b.state()}, utc {b.utc()}, RTC {epoch(b.rtc.now())}")
        r.run_until(PERIPH_T + 1_000)           # the frame with the first measurement
        check(f"{name}: the display shows both", b.shown() == (local(START, tz), "F" if f else "C"),
              str(b.shown()))
        check(f"{name}: the record is still in the RTC, it was not written",
              b.record() == record(tz, f) and not b.stored(),
              f"{b.record().hex()}, written {b.stored().hex()}")
        check(f"{name}: the control registers were cleared once",
              b.rtc.written(CTRL1, CTRL2) == [(CTRL1, 0), (CTRL2, 0)],
              str(b.rtc.written(CTRL1, CTRL2)))
        # a second read could fail alone, and a good record would be written
        reads = [x for x, y in zip(b.bus.log, b.bus.log[1:])
                 if x == (b.rtc.addr, "w", SET_REG) and y[1] == "r"]
        check(f"{name}: the record was read once", len(reads) == 1, str(len(reads)))
        # RTC 12:34:30 at PERIPH_T: the ticks come just after 12:35:00 and 12:36:00
        for minute in (35, 36):
            r.run_until(PERIPH_T + 30_500 + (minute - 35) * 60_000)
            want = START.replace(minute=minute, second=0)
            check(f"{name}: minute tick at 12:{minute}:00",
                  b.state() == RTC_OK and b.utc() == epoch(want), f"utc {b.utc()} want {epoch(want)}")
        check(f"{name}: the time registers were never written",
              not b.rtc.written(SEC, YEAR)
              and b.rtc.now() == START + dt.timedelta(milliseconds=r.now),
              str(b.rtc.written(SEC, YEAR)))
        finish(b.u)


def scenario_store():
    print("\n== store: only a record that is not good is written, once ==")
    good = record(-7, True)
    cases = (
        # name, registers at boot, settings used, bytes written
        ("unimplemented bits read 1", bytes(g | ~m & 0xFF for g, m in zip(good, IMPLEMENTED)),
         (-7, True), b""),
        ("chip after power-on", bytes(SET_LEN), (0, False), record(0, False)),
        ("wrong check value", good[:1] + bytes([good[1] ^ 1]) + good[2:], (0, False),
         record(0, False)),
        ("CLKOUT and timer on", good[:4] + b"\x80\x83" + good[6:], (-7, True), good),
    )
    for i, (name, regs, want, written) in enumerate(cases):
        b = Bench(f"store{i}", regs)
        b.r.run_until(PERIPH_T + 60_000)
        check(f"store: {name}: settings {want}", b.settings() == want and b.state() == RTC_OK,
              f"{b.settings()}, state {b.state()}")
        check(f"store: {name}: record written {'once' if written else 'never'}",
              b.stored() == written, b.stored().hex())
        check(f"store: {name}: the time registers were never written",
              not b.rtc.written(SEC, YEAR), str(b.rtc.written(SEC, YEAR)))
        finish(b.u)


def scenario_retry():
    print("\n== retry: no answer or a refused store at boot ==")
    good = record(5, True)
    # name, record at boot, fault, settings and written bytes after the retry
    for name, regs, fault, want, written in (
            ("no answer", good, (), (5, True), b""),
            ("store refused", bytes(SET_LEN), (SET_REG, 1), (0, False), record(0, False)),
            ("control write refused", good, (CTRL1, 1), (5, True), b"")):
        b = Bench(f"retry-{name.replace(' ', '-')}", regs)
        b.fault(*fault)
        b.r.run_until(PERIPH_T)
        check(f"retry: {name}: no time, the record in the RTC is as it was",
              b.state() == RTC_FAIL and not b.stored() and b.record() == regs,
              f"state {b.state()}, writes {b.rtc.writes}")
        b.r.run_until(PERIPH_T + 10_000)        # past the first display update
        b.heal()
        b.r.run_until(PERIPH_T + 60_500)        # without a time the tick comes after 60 s
        check(f"retry: {name}: the next tick has the time",
              b.state() == RTC_OK and abs(b.utc() - epoch(b.rtc.now())) <= 1,
              f"state {b.state()}, utc {b.utc()}, RTC {epoch(b.rtc.now())}")
        check(f"retry: {name}: ... and the settings {want}, record written "
              f"{'once' if written else 'never'}",
              b.settings() == want and b.stored() == written,
              f"{b.settings()}, written {b.stored().hex()}")
        check(f"retry: {name}: the time registers were never written",
              not b.rtc.written(SEC, YEAR), str(b.rtc.written(SEC, YEAR)))
        finish(b.u)


def main():
    print(f"build under test: {build_id()}")
    if is_minimal():
        print("  (no RTC code in this build)")
        print("\n0/0 checks passed")
        return 0
    _, enums = dwarf_lookup(our_elf().path, ("app_gatt.c",),
                            enumerators=("ENV_IDX_TIME_VAL", "ENV_IDX_UNITS_VAL"))
    IDX.update(enums)
    _, enums = dwarf_lookup(our_elf().path, ("custs1_task.c",),
                            enumerators=("CUSTS1_VAL_SET_REQ", "CUSTS1_VAL_WRITE_IND",
                                         "GATTC_WRITE_REQ_IND", "GATTC_WRITE_CFM",
                                         "TASK_ID_CUSTS1", "TASK_GATTC", "TASK_APP"))
    IDX.update(enums)
    _, enums = dwarf_lookup(our_elf().path, ("app_task.c",),
                            enumerators=("GAPC_CONNECTION_CFM", "TASK_ID_GAPC",
                                         "APP_CONNECTABLE", "APP_CONNECTED"))
    IDX.update(enums)
    scenario_model()
    scenario_boot()
    scenario_store()
    scenario_retry()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
