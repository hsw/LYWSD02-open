# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""RTC (BM8563) time and settings (FULL).

The boot harness is test_recovery.py's (kernel-timer model, the real
app_main_periph_init after the recovery window, the real minute tick), with its chips
(devices.py): i2cmodel.Bm8563, whose time runs on the kernel-timer clock and which logs
every register write, and the SHTC3, so that the display shows a temperature with its
unit. "The display shows" = time and unit in the frame of the display job.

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
           tries again;
  lost     VL set, or registers that hold no valid time: the display shows no time, the
           time registers are not written, a clock write puts it right;
  write    a clock write is answered with success only if the RTC then has that time and
           the time zone; after a refused write the display follows what the RTC has, the
           minute tick is not put off, and the same write works once the fault is gone. A
           write that leaves no valid date: the ticks stay a minute apart. Writes twice a
           second for minutes, refused or accepted: every minute tick and measurement comes;
  units    the same for a units write; a store that failed half-way is repaired by writing
           the old value again, or by any clock write;
  late     a write to an RTC that did not work at boot: refused, or the record is read
           first, so the setting that was not sent is kept;
  back     an RTC that answers again outside the minute tick (at a connection, at the 1 s
           connection tick): the display shows the time and the unit at once, with one
           update, and the units value in the database follows. One failed read that the
           display never showed starts none. On three panel types with different sequences
           (WF, LN, A1). With a panel that is not driven, connection ticks leave the minute
           tick alone;
  dropped  the same, but the update that shows the time is lost (no free timer; A1: BUSY stays
           low): the connection ticks do not try again, the next minute tick does;
  connect  a new connection puts the current time into the attribute database at once, not
           only with the first connection tick; before the peripherals are up it does
           nothing. After an accepted write the database gets the complete value.
Connections and disconnections go through the SDK's message handlers of the application
task and the callbacks of user_app.c. A client's write goes through the SDK's handler of
the profile task (CUSTS1), found in its message table; the answer is the ATT status in the
confirmation that the handler sends. Its messages and the ones of the application are
delivered in their order, each to the task it is sent to. Not run: the stack's ATT layer and
its attribute database (ROM). In its place stands a table of the values that the profile task
stores (our own attribute table says which attributes have one), and a read here gets the
table after all messages sent so far. So the tests show which messages are sent, where and in
which order, but not what the stack does with a read that it has already when they are sent.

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
from devices import Wave
from emu_core import dwarf_lookup, pack_struct
from fwboard import build_id, default_handler, is_minimal, msg_handler, our_elf
from i2cmodel import Bm8563, DwI2c
from panel import A1, LN, WF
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
# timers of an idle clock: the next minute, the end of the clean run
MINUTE_CB, CLEAN_CB = "minute_timer_cb", "rc_timer_cb"
MEASURE = 0x7866                        # the SHTC3 command
CUSTS1_TASK, CUSTS1_HDL = 20, 0x30      # any task number and first handle for the profile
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
                 ptype: int = PTYPE, **unit):
        """unit: options of the Unit (fault, wave, battery_mv)."""
        self.u = Unit(f"rtc-{name}", hwcfg=bytes([0xF2, ptype << 4]) + bytes(7), **unit)
        r = self.r = self.u.boot()
        e = self.e = r.e
        rtc = self.rtc = e.devices.rtc
        rtc.base = start
        rtc.regs[SET_REG:SET_LAST + 1] = rec
        rtc.vl = vl
        self.bus = e.devices.i2c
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

    def timers(self) -> list[tuple[int, str]]:
        """The running timers of the application: (when due, callback), the next one first."""
        names = {self.e.elf.addr(n) & ~1: n for n in (MINUTE_CB, CLEAN_CB)}
        return sorted((t, names.get(cb & ~1, hex(cb))) for t, _, cb in self.r.timers.values())

    def tick_aligned(self) -> bool:
        """One minute tick is due, just after the full minute of the RTC."""
        return [name for _, name in self.timers()].count(MINUTE_CB) == 1 and \
            0 <= self.tick_ms() - (60 - self.rtc.now().second) * 1000 <= 100

    def _profile(self):
        """The profile task as after its creation, the kernel's messages, and the stored
        values. `sent` gets (t, attribute, value) of every value that the application sends
        to the profile task to store, and (t, -message id, b"") of every other message.
        `notified` gets (t, attribute, value) of every value it sends there as a notification
        for the client (connection index 0), whether or not the client has asked for them."""
        e, size = self.e, 128
        self.sent: list[tuple[int, int, bytes]] = []
        self.notified: list[tuple[int, int, bytes]] = []
        self.queue: list[tuple[int, int, bytes]] = []   # (message id, destination, parameters)
        self.answers: list[tuple[int, int]] = []        # (handle, status)
        self.values: dict[int, bytes] = {}              # by handle
        self.param = e.alloc(size)
        self.msg, _ = dwarf_lookup(e.elf.path, ("custs1_task.c",), structs=(
            "custs1_env_tag", "custs1_val_set_req", "custs1_val_ntf_ind_req", "gattc_write_req_ind",
            "gattc_write_cfm", "ke_msg_handler", "ke_state_handler", "attm_elmt", "attm_att_desc"))
        s, _ = dwarf_lookup(e.elf.path, ("prf.c",), structs=("prf_task_env",))
        env = e.alloc(self.msg["custs1_env_tag"]["__size__"][0])
        e.write(env, pack_struct(self.msg["custs1_env_tag"], {      # prf_env: two task numbers
            "prf_env": IDX["TASK_APP"] | CUSTS1_TASK << 16, "shdl": CUSTS1_HDL,
            "max_nb_att": e.u16(e.elf.addr("custs1_att_max_nb"))}))
        e.write(e.elf.addr("prf_env"), pack_struct(s["prf_task_env"], {
            "env": env, "task": CUSTS1_TASK, "id": IDX["TASK_ID_CUSTS1"]}))
        free, allocated = [e.alloc(size) for _ in range(4)], {}

        def alloc(em):                  # (id, destination, source, parameter length)
            assert em.arg(3) <= size
            buf = free.pop()
            allocated[buf] = em.arg(0) & 0xFFFF, em.arg(1) & 0xFFFF, em.arg(3)
            return buf

        def send(em):                   # (what alloc() returned): anything else is a KeyError
            buf = em.arg(0)
            msg, to, n = allocated.pop(buf)
            free.append(buf)
            self.queue.append((msg, to, e.read(buf, n)))
            if msg == IDX["CUSTS1_VAL_SET_REQ"]:
                m = self.msg["custs1_val_set_req"]
                self.sent.append((self.r.now, e.u16(buf + m["handle"][0]),
                                  e.read(buf + m["value"][0], e.u16(buf + m["length"][0]))))
            else:
                self.sent.append((self.r.now, -msg, b""))
            m = self.msg["custs1_val_ntf_ind_req"]
            if (msg, to) == (IDX["CUSTS1_VAL_NTF_REQ"], CUSTS1_TASK) \
                    and e.u8(buf + m["conidx"][0]) == 0 and e.u8(buf + m["notification"][0]) == 1:
                self.notified.append((self.r.now, e.u16(buf + m["handle"][0]),
                                      e.read(buf + m["value"][0], e.u16(buf + m["length"][0]))))

        def store(em):                  # (handle, length, offset, value); 0 = no error
            assert em.arg(2) == 0
            self.values[em.arg(0)] = em.read(em.arg(3), em.arg(1))
            return 0

        d, _ = dwarf_lookup(e.elf.path, ("user_custs1_def.c",), structs=("attm_desc_128",))
        d, table = d["attm_desc_128"], e.elf.addr("custs1_att_db")
        elmt, att = self.msg["attm_elmt"], self.msg["attm_att_desc"]
        desc = e.alloc(att["__size__"][0])

        def attribute(em):              # (handle, element): its description in the database
            i = em.arg(0) - CUSTS1_HDL
            assert 0 <= i < e.u16(e.elf.addr("custs1_att_max_nb"))
            # only the flag that the application, not the database, has the value; the other
            # bits of the word are a place in the database
            rd_ind = e.u16(table + i * d["__size__"][0] + d["max_length"][0]) & 0x8000
            e.write(desc + att["info"][0], struct.pack("<H", rd_ind))
            e.w32(em.arg(1) + elmt["info"][0], desc)
            e.w8(em.arg(1) + elmt["service"][0], 0)
            return 0
        e.rom_impl("attmdb_get_attribute", attribute)
        e.rom_impl("ke_msg_alloc", alloc)
        e.rom_impl("ke_msg_send", send)
        e.rom_impl("attmdb_att_set_value", store)
        if e.rom is None:               # it leads to the SDK's function, which looks in prf_env
            e.rom_impl("prf_get_task_from_id", lambda em:
                       CUSTS1_TASK if em.arg(0) == IDX["TASK_ID_CUSTS1"] else 0xFF)
        self.r.call("app_gatt_db_ready")

    def _custs1(self, msg: str):
        """The message with the parameters in self.param for the profile task."""
        self.e.call(default_handler(self.e, self.msg, "custs1_default_handler", IDX[msg]), IDX[msg],
                    self.param, CUSTS1_TASK, IDX["TASK_GATTC"])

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

    def _gapc(self, msg: str, state: int, param: int):
        """A message of the connection (index 0) for the SDK's application task."""
        table = "app_gap_process_handlers"
        func = msg_handler(self.e, self.msg, self.e.elf.addr(table), self.e.elf.size(table), IDX[msg])
        self.e.rom_impl("ke_state_get", lambda _em: state)
        self.e.rom_impl("ke_state_set", lambda _em: None)
        self.r.call(func, 0, param, 0, IDX["TASK_ID_GAPC"])

    def connect(self):
        """A client connects. What the application sends meanwhile is not delivered yet."""
        e = self.e
        s, _ = dwarf_lookup(e.elf.path, ("user_app.c",), structs=("gapc_connection_req_ind",))
        m = s["gapc_connection_req_ind"]
        buf = e.alloc(m["__size__"][0])
        e.write(buf, bytes(m["__size__"][0]))
        for k, v in (("con_interval", 24), ("sup_to", 500)):    # 30 ms, 5 s
            e.write(buf + m[k][0], struct.pack("<H", v))
        self._gapc("GAPC_CONNECTION_REQ_IND", IDX["APP_CONNECTABLE"], buf)

    def disconnect(self):
        self._gapc("GAPC_DISCONNECT_IND", IDX["APP_CONNECTED"], self.e.alloc(8))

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


def scenario_lost():
    print("\n== lost: VL set or no valid time, it is only flagged ==")
    for name, held in (("VL set", None), ("registers all 0", bytes(7))):
        b = Bench(f"lost-{name.replace(' ', '-')}", record(2, False), vl=held is None)
        b.rtc.held = held
        b.r.run_until(PERIPH_T + 3 * 60_000)
        check(f"lost: {name}: no time is shown, the settings are used",
              b.state() == RTC_UNSET and b.settings() == (2, False)
              and b.shown() == (NO_TIME, "C"), f"{b.state()} {b.settings()} {b.shown()}")
        check("lost: ... the time registers were never written",
              not b.rtc.written(SEC, YEAR) and b.rtc.vl == (held is None) and b.rtc.held == held,
              str(b.rtc.written(SEC, YEAR)))
        check("lost: ... one minute tick per minute", len(b.ticks) in (2, 3), str(b.ticks))
        b.r.run_until(b.r.now + 10_000)         # no display update runs
        rc, new = b.write_time(START), local(START, 2)
        check("lost: ... a clock write puts it right", rc == 0 and b.rtc.now() == START
              and b.state() == RTC_OK and b.tick_aligned() and b.redrawn(new, "C"),
              f"rc {rc:#x}, {b.rtc.now()}, {b.shown()}")
        finish(b.u)


def write_again(b: Bench):
    """The fault is gone: the refused clock write, NEW_T and UTC-7, is accepted now."""
    rc = b.write_time(NEW_T, -7)
    ok = rc == 0 and b.rtc.now() == NEW_T and not b.rtc.vl and b.state() == RTC_OK \
        and b.utc() == epoch(NEW_T) and b.settings() == (-7, True) \
        and b.record() == b.stored() == record(-7, True) and b.tick_aligned() and b.updating()
    seen = f"rc {rc:#x}, {b.rtc.now()}, state {b.state()}, {b.settings()}, tick in {b.tick_ms()} ms"
    b.r.run_until(b.r.now + 10_000)     # the refused write's display update can come first
    check("write: ... the same write works afterwards",
          ok and b.shown() == (local(NEW_T, -7), "F"), f"{seen}, {b.shown()}")


def scenario_write():
    print("\n== write: a clock write is answered with what the RTC took ==")
    new = NEW_T
    b = Bench("write", record(2, True), vl=True)
    b.r.run_until(WRITE_T)
    check("write: before it: no valid time, no display update runs",
          b.state() == RTC_UNSET and not b.updating(), f"state {b.state()}")
    rc = b.write_time(new, -7)
    check("write: accepted; time, VL and time zone are in the RTC",
          rc == 0 and b.rtc.now() == new and not b.rtc.vl and b.record() == record(-7, True)
          and b.stored() == record(-7, True), f"rc {rc:#x}, {b.rtc.now()}, {b.record().hex()}")
    check("write: ... and used: time, time zone, minute tick, display update",
          b.state() == RTC_OK and b.utc() == epoch(new) and b.settings() == (-7, True)
          and b.tick_aligned() and b.redrawn(local(new, -7), "F"),
          f"state {b.state()}, {b.settings()}, tick in {b.tick_ms()} ms, {b.shown()}")
    b.r.run_until(b.r.now + 30_500)
    check("write: the next tick comes at the new full minute",
          b.utc() == epoch(new) + 30, f"utc {b.utc()} want {epoch(new) + 30}")
    n = len(b.stored())
    rcs = [b.write_time(new, -7), b.write_time(new)]
    check("write: the same time zone, or none: the record is not written",
          rcs == [0, 0] and len(b.stored()) == n and b.settings() == (-7, True), f"rc {rcs}")
    finish(b.u)


def scenario_readback():
    print("\n== write: the answer follows the time that is read back ==")
    new, old_rec = NEW_T, record(2, True)
    # What the RTC has after the time write, and the answer
    for name, off, vl, want in (("0 s off", 0, False, 0), ("1 s ahead", 1, False, 0),
                                ("2 s ahead", 2, False, ATT_ERR_APP_ERROR),
                                ("1 s behind", -1, False, ATT_ERR_APP_ERROR),
                                ("VL still set", 0, True, ATT_ERR_APP_ERROR)):
        b = Bench(f"readback-{name.replace(' ', '-')}", old_rec)
        b.r.run_until(WRITE_T)
        rtc, orig, tick = b.rtc, b.rtc._set_time, b.tick_ms()

        def set_time(regs, rtc=rtc, orig=orig, off=off, vl=vl):
            orig(regs)
            rtc.base += dt.timedelta(seconds=off)
            rtc.vl = vl
        rtc._set_time = set_time
        rc = b.write_time(new, -7)
        rec, aligned = old_rec if want else record(-7, True), b.tick_aligned()
        check(f"write: read back {name}: {'refused' if want else 'accepted'}",
              rc == want and b.state() == (RTC_UNSET if vl else RTC_OK), f"rc {rc:#x}")
        check(f"write: ... time zone {'kept' if want else 'stored'}",
              b.record() == rec and b.settings() == (2 if want else -7, True)
              and len(b.stored()) == (0 if want else SET_LEN),
              f"{b.settings()}, {b.record().hex()}")
        time = NO_TIME if vl else local(rtc.now(), 2 if want else -7)
        check("write: ... the display follows the RTC, the minute tick "
              + ("is not put off" if want else "too"),
              (b.tick_ms() == tick if want else aligned) and b.redrawn(time, "F"),
              f"tick in {b.tick_ms()} ms, {b.shown()}")
        if want:
            rtc._set_time = orig
            write_again(b)
        finish(b.u)


def scenario_write_faults():
    print("\n== write: transfers that fail during a clock write ==")
    new, old_rec = NEW_T, record(2, True)
    for name, fault in (("no answer", ()), ("only the read-back is refused", None),
                        ("time write refused", (SEC, 1)),
                        ("time write fails after 3 registers", (SEC, 4)),
                        ("time zone store refused", (SET_REG, 1))):
        b = Bench(f"write-{name.replace(' ', '-')}", old_rec)
        b.r.run_until(WRITE_T)
        before, tick = b.rtc.now(), b.tick_ms()
        if fault is None:
            b.rtc.refuse_readback = True
        else:
            b.fault(*fault)
        rc = b.write_time(new, -7)
        check(f"write: {name}: refused, the time zone is kept",
              rc == ATT_ERR_APP_ERROR and b.record() == old_rec and not b.stored()
              and b.settings() == (2, True), f"rc {rc:#x}, {b.settings()}")
        if not fault:
            check("write: ... no time is shown, the minute tick is not put off",
                  b.state() == RTC_FAIL and b.tick_ms() == tick and b.redrawn(NO_TIME, "F")
                  and b.rtc.now() == (before if fault == () else new),
                  f"{b.rtc.now()}, state {b.state()}, tick in {b.tick_ms()} ms, {b.shown()}")
        else:
            now = {(SEC, 1): before, (SET_REG, 1): new,
                   (SEC, 4): before.replace(hour=23, minute=59, second=30)}[fault]
            check(f"write: ... the display follows the RTC, now {now}, the minute tick is not "
                  "put off",
                  b.rtc.now().replace(microsecond=0) == now.replace(microsecond=0)
                  and b.utc() == epoch(b.rtc.now()) and b.tick_ms() == tick
                  and b.redrawn(local(now, 2), "F"),
                  f"{b.rtc.now()}, utc {b.utc()}, tick in {b.tick_ms()} ms, {b.shown()}")
            b.r.run_until(b.r.now + tick)
            check("write: ... and follows the RTC from the next one on", b.tick_aligned(),
                  f"{b.rtc.now()}, tick in {b.tick_ms()} ms")
        b.heal()
        write_again(b)
        finish(b.u)


def scenario_no_date():
    print("\n== write: a clock write that leaves no valid date ==")
    # 31 January over November, broken off after the day: 31 November. The firmware read the
    # time last at second 59, with the connection tick: nothing may be aligned to that.
    b = Bench("write-no-date", record(2, True), start=START.replace(month=11))
    b.connect()
    b.r.run_until(WRITE_T + 44_000)
    last = b.utc() % 60
    b.fault(SEC, 5)
    rc = b.write_time(NEW_T, -7)
    check("write: a write that leaves 31 November: refused, no time is shown",
          rc == ATT_ERR_APP_ERROR and last == 59 and b.rtc.held is not None
          and b.state() == RTC_UNSET and b.redrawn(NO_TIME, "F"),
          f"rc {rc:#x}, second {last}, state {b.state()}, {b.shown()}")
    b.heal()
    b.disconnect()
    n = len(b.ticks)
    b.r.run_until(b.r.now + 3 * 60_000 + 10_000)
    t = b.ticks[n:]
    check("write: ... the minute ticks stay 60 s apart",
          len(t) == 4 and {y - x for x, y in zip(t, t[1:])} == {60_000}, str(t[:5]))
    write_again(b)
    finish(b.u)


def scenario_write_often():
    print("\n== write: writes that repeat do not put the minute tick off ==")
    # "accepted", "read-back refused": a client that is right, it sends the time the RTC has
    # without any write. In the second case the time goes and comes back at the connection
    # tick, which aligns the minute tick each time.
    # "time zone refused": each write puts the RTC back to second 30, so a tick aligns the
    # next one to come 30 s later.
    # Each write asks for a display update, so one follows the other for minutes. A partial one
    # that takes 2.4 s, just within the longest wait, halves their number and the run time.
    slow = {**Wave().rise, "partial": 2_400}
    for name, fault, want, gap in (("refused", (SEC, 1), ATT_ERR_APP_ERROR, 60_000),
                                   ("time zone refused", (SET_REG, 1), ATT_ERR_APP_ERROR, 30_000),
                                   ("read-back refused", None, ATT_ERR_APP_ERROR, 60_000),
                                   ("accepted", None, 0, 60_000)):
        b = Bench(f"often-{name.replace(' ', '-')}", record(2, True), wave=Wave(slow))
        r, sht = b.r, b.e.devices.sensor
        r.run_until(WRITE_T)
        if fault:
            b.fault(*fault)
        elif want:
            b.connect()
            b.rtc.refuse_readback = True
        n, m, rcs = len(b.ticks), sht.commands.count(MEASURE), set()
        while r.now < WRITE_T + 5 * 60_000:
            t = NEW_T if fault else START + dt.timedelta(seconds=r.now // 1000)
            rcs.add(b.write_time(t, -7 if fault else None))
            r.run_until(r.now + 500)
        t = b.ticks[n:]
        check(f"often: {name} twice a second for 5 min: a tick and a measurement every "
              f"{gap // 1000} s",
              t and rcs == {want} and len(t) == sht.commands.count(MEASURE) - m
              and t[0] <= WRITE_T + 61_100 and r.now <= t[-1] + gap + 1_100
              and all(gap - 1_100 <= y - x <= gap + 1_100 for x, y in zip(t, t[1:])),
              f"rc {rcs}, ticks {t}, {sht.commands.count(MEASURE) - m} measurements")
        finish(b.u)

    # the worst case: the time was read late in a second, so the tick comes in second 1; the
    # next write comes just before it
    b = Bench("often-edge", record(2, True), start=START + dt.timedelta(milliseconds=970))
    b.r.run_until(PERIPH_T)
    due = b.r.now + b.tick_ms()
    b.r.run_until(due - 10)
    second, rc = b.rtc.now().second, b.write_time(b.rtc.now())
    check("often: ... also a write in second 1, just before the tick",
          rc == 0 and second == 1 and due == b.r.now + b.tick_ms(),
          f"rc {rc:#x}, second {second}, due {due}, now {b.r.now} + {b.tick_ms()}")

    # another time, at second 0: the tick that runs may stay, then it is right again
    b.r.run_until(due + 30_000)
    rc, tick = b.write_time(NEW_T.replace(second=0)), b.tick_ms()
    b.r.run_until(b.r.now + tick)
    check("often: a new time at second 0: a tick within a minute, aligned from then on",
          rc == 0 and tick <= 60_050 and b.tick_aligned(), f"rc {rc:#x}, {tick}, {b.tick_ms()}")
    finish(b.u)


def scenario_units():
    print("\n== units: a units write is answered with what the RTC took ==")
    b = Bench("units", record(3, True))
    b.r.run_until(WRITE_T)
    rc = b.write_units(True)
    check("units: the same value: accepted, nothing written, no display update",
          rc == 0 and not b.stored() and not b.updating(), f"rc {rc:#x}")
    rc = b.write_units(False)
    check("units: another value: accepted, stored, used, display update",
          rc == 0 and b.stored() == b.record() == record(3, False)
          and b.settings() == (3, False) and b.redrawn(local(b.rtc.now(), 3), "C"),
          f"rc {rc:#x}, {b.record().hex()}, {b.shown()}")
    finish(b.u)

    print("\n== units: a store that fails half-way, then the old value again ==")
    old = record(3, True)
    # registers the chip takes before the NACK: 0 to n - 1; SET_LEN: all
    for name, put_new, put_old, new, n in (
            ("units", lambda b: b.write_units(False), lambda b: b.write_units(True),
             record(3, False), SET_LEN + 1),
            ("time zone", lambda b: b.write_time(b.rtc.now(), -7),
             lambda b: b.write_time(b.rtc.now(), 3), record(-7, True), SET_LEN + 1),
            ("units, then a clock write without a time zone", lambda b: b.write_units(False),
             lambda b: b.write_time(b.rtc.now()), record(3, False), SET_LEN)):
        b = Bench(f"half-{name.replace(',', '').replace(' ', '-')}", old)
        b.r.run_until(WRITE_T)
        bad = []
        for k in range(n):
            b.fault(SET_REG, 1 + k)
            rc_new, half = put_new(b), b.record()
            b.heal()
            kept = b.settings() == (3, True)
            rc_old = put_old(b)
            want_rc = ATT_ERR_APP_ERROR if k < SET_LEN else 0
            if (rc_new, rc_old) != (want_rc, 0) or half != new[:k] + old[k:] \
                    or kept != (k < SET_LEN) or b.record() != old or b.settings() != (3, True):
                bad.append(f"{k}: rc {rc_new:#x} {rc_old:#x}, {half.hex()} -> {b.record().hex()}")
        check(f"units: {name}: refused, and the old record is back after 0 to 6 registers",
              not bad, "; ".join(bad))
        finish(b.u)


def scenario_late():
    print("\n== late: a write to an RTC that did not work at boot ==")
    old, new = record(-7, True), NEW_T
    for name, fault in (("no answer", ()), ("control write refused", (CTRL1, 1))):
        for what, put, settings in (
                ("clock write", lambda b: b.write_time(new), (-7, True)),
                ("clock + time zone write", lambda b: b.write_time(new, 5), (5, True)),
                ("units write C", lambda b: b.write_units(False), (-7, False)),
                ("units write F", lambda b: b.write_units(True), (-7, True))):
            b = Bench(f"late-{name}-{what}".replace(" ", "-"), old)
            b.fault(*fault)
            b.r.run_until(WRITE_T)
            rc = put(b)
            check(f"late: {name}, {what}: refused, nothing written",
                  rc == ATT_ERR_APP_ERROR and not b.rtc.writes and b.record() == old,
                  f"rc {rc:#x}, writes {b.rtc.writes}")
            b.heal()
            time = new if "clock" in what else b.rtc.now()
            rc = put(b)
            check(f"late: ... RTC back: accepted, the settings are {settings}",
                  rc == 0 and b.settings() == settings and b.record() == record(*settings),
                  f"rc {rc:#x}, {b.settings()}, {b.record().hex()}")
            check("late: ... the time is right, the display shows it and the settings",
                  b.rtc.now() == time and b.state() == RTC_OK
                  and b.redrawn(local(time, settings[0]), "F" if settings[1] else "C"),
                  f"{b.rtc.now()}, state {b.state()}, updating {b.updating()}, {b.shown()}")
            finish(b.u)


def scenario_back(ptype: int):
    print(f"\n== back: the RTC answers again outside the minute tick, panel type {ptype} ==")
    rec = record(-7, True)
    for name, boot, late in (("no answer since the boot, back at a connection", True, False),
                             ("no answer since the boot, back while connected", True, True),
                             ("no answer at a minute tick, back at a connection", False, False),
                             ("no answer at a minute tick, back while connected", False, True)):
        b = Bench(f"back{ptype}-{int(boot)}{int(late)}", rec, ptype=ptype)
        r = b.r
        if boot:
            b.fault()
        r.run_until(WRITE_T)
        b.fault()
        r.run_until(WRITE_T + 65_000)       # past a minute tick and its display update
        check(f"back: {name}: before it no time is shown",
              b.state() == RTC_FAIL and not b.updating()
              and b.shown() == (NO_TIME, "C" if boot else "F"), f"{b.state()} {b.shown()}")
        if late:
            b.connect()
            r.run_until(r.now + 2 * CONN_TICK_MS + 500)
        b.heal()
        if late:
            r.run_until(r.now + 500)        # the next connection tick
        else:
            b.connect()
        want = local(b.rtc.now(), -7), "F"
        check("back: ... the display shows the time and the unit now, the tick is aligned",
              b.settings() == (-7, True) and b.redrawn(*want) and b.tick_aligned(),
              f"{b.settings()}, {b.shown()}, want {want}, tick in {b.tick_ms()} ms")
        got = b.read("ENV_IDX_UNITS_VAL")
        check("back: ... and the units value in the database is the same unit", got == b"\x01",
              got.hex())
        r.run_until(r.now + 8_000)
        rc = b.write_units(True)
        check("back: ... it stays so, and a units write of that unit changes nothing",
              rc == 0 and not b.updating() and b.shown()[1] == "F" and not b.stored(),
              f"rc {rc:#x}, updating {b.updating()}, {b.shown()}")
        finish(b.u)

    # the read at the minute tick fails, the one with the measurement 100 ms later does not:
    # the update that runs has not sent its frame yet
    b = Bench(f"back{ptype}-measure", rec, ptype=ptype)
    b.r.run_until(WRITE_T)
    b.fault()
    b.r.run_until(b.r.now + b.tick_ms())
    n, state = len(b.updates), b.state()
    b.heal()
    b.r.run_until(b.r.now + 10_000)
    want = local(b.rtc.now(), -7), "F"
    check("back: during an update, before its frame is sent: that one shows the time, no second",
          state == RTC_FAIL and n == len(b.updates) and not b.updating()
          and b.shown() == want and b.on_panel() and b.tick_aligned(),
          f"state {state}, updates {b.updates[n - 1:]}, {b.shown()}, want {want}")
    finish(b.u)

    b = Bench(f"back{ptype}-glitch", rec, ptype=ptype)
    b.r.run_until(WRITE_T)                  # RTC second 14, the next tick is far
    b.connect()
    seen, updates = [], 0
    for i in range(20):
        (b.heal if i % 2 else b.fault)()
        b.r.run_until(b.r.now + CONN_TICK_MS)
        seen.append(b.state())
        updates += b.updating()
    check("back: every second read fails, the display shows the time: no display update",
          seen == [RTC_FAIL, RTC_OK] * 10 and not updates, f"{seen}, {updates}")
    finish(b.u)

    b = Bench(f"back{ptype}-vl", rec, vl=True, ptype=ptype)
    b.fault()
    b.r.run_until(WRITE_T)
    b.heal()
    rc = b.write_units(True)
    check("back: RTC back without a valid time, units write: the unit is shown",
          rc == 0 and b.state() == RTC_UNSET and b.redrawn(NO_TIME, "F"),
          f"rc {rc:#x}, state {b.state()}, {b.shown()}")
    finish(b.u)


def scenario_back_no_panel():
    b = Bench("back-no-panel", record(-7, True), ptype=4)      # a type that is not driven
    b.r.run_until(WRITE_T)
    tick = b.r.timers[b.e.u8(b.e.elf.addr("minute_timer"))]
    b.connect()
    b.r.run_until(b.r.now + 20 * CONN_TICK_MS)
    check("back: a panel that is not driven: connection ticks do not set the minute tick again",
          b.state() == RTC_OK and not b.updates
          and b.r.timers[b.e.u8(b.e.elf.addr("minute_timer"))] == tick,
          f"state {b.state()}, updates {b.updates}, timer {tick}")
    finish(b.u)


def scenario_dropped():
    print("\n== dropped: the update that shows the time again is lost ==")
    for name, ptype in (("no free timer", WF), ("no free timer", LN), ("BUSY stays low", A1)):
        b = Bench(f"dropped-{ptype}", record(-7, True), ptype=ptype)
        r, eink_cb = b.r, b.e.elf.addr("eink_timer_cb") & ~1
        b.fault()
        r.run_until(WRITE_T)                # RTC second 15
        b.connect()
        b.heal()
        if ptype == A1:
            r.panel.set_busy(False)
        else:
            r.no_timer = lambda cb, eink_cb=eink_cb: cb & ~1 == eink_cb
        n, t = len(b.updates), r.now
        r.run_until(t + 30 * CONN_TICK_MS)
        want = local(b.rtc.now(), -7), "F"
        check(f"dropped: type {ptype}, {name}: one update, never shown, no more in 30 s connected",
              b.updates[n:] == [t + CONN_TICK_MS] and not b.updating() and not b.on_panel()
              and b.shown() == want and b.tick_aligned(),
              f"{b.updates[n:]}, {b.shown()}, want {want}, on the panel: {b.on_panel()}")
        if ptype == A1:
            r.panel.set_busy(True)
        r.no_timer = lambda cb: False
        tick = r.now + b.tick_ms()
        r.run_until(tick + 10_000)
        want = local(b.rtc.now(), -7), "F"
        check("dropped: ... the next minute tick shows the time and the unit",
              b.updates[n + 1:] == [tick] and b.on_panel() and b.shown() == want
              and b.rtc.now().second == 10, f"{b.updates[n:]}, tick {tick}, {b.shown()}")
        finish(b.u)


def scenario_connect():
    print("\n== connect: the clock value is right from the start of a connection ==")
    b = Bench("connect", record(-5, True))
    r, sent = b.r, b.sent
    s, _ = dwarf_lookup(b.e.elf.path, ("app_main.c",), structs=("app_readings_t",))
    th_valid = s["app_readings_t"]["th_valid"][0]

    def clock() -> list[tuple[int, bytes]]:
        return [(t, v) for t, h, v in sent if h == IDX["ENV_IDX_TIME_VAL"]]

    def now() -> bytes:
        return struct.pack("<Ib", epoch(b.rtc.now()), -5)
    r.run_until(3_000)
    confirm = -IDX["GAPC_CONNECTION_CFM"]       # the SDK handler's own message
    n = len(sent)
    b.connect()
    check("connect: in the recovery window: no value sent, no peripheral access",
          [h for _, h, _ in sent[n:]] == [confirm] and b.quiet(),
          f"{sent[n:]} {b.bus.log[:3]} {r.periph_access[:3]}")
    r.run_until(r.now + 2 * CONN_TICK_MS)
    check("connect: ... no peripheral access with the connection tick either", b.quiet())
    b.disconnect()

    r.run_until(WRITE_T)
    b.connect()
    r.run_until(r.now + 2 * CONN_TICK_MS + 500)
    b.disconnect()
    last = clock()[-1:]
    r.run_until(r.now + 90_000)
    check("connect: without a connection the value is not refreshed", clock()[-1:] == last)
    n, t = len(sent), r.now
    b.connect()
    # queued right behind the confirmation of the connection: any message sent later is
    # handled after it
    check("connect: a new connection sends the current time and zone at once, nothing else",
          sent[n:] == [(t, confirm, b""), (t, IDX["ENV_IDX_TIME_VAL"], now())],
          f"{[(h, v.hex()) for _, h, v in sent[n:]]}, RTC {now().hex()}")
    check("connect: ... to the profile task, which stores it",
          b.read("ENV_IDX_TIME_VAL") == now(),
          f"{b.read('ENV_IDX_TIME_VAL').hex()}, RTC {now().hex()}")
    check("connect: ... although a T/RH notification could be sent",
          b.e.u8(b.e.elf.addr("rd") + th_valid) == 1)
    n = len(clock())
    r.run_until(t + CONN_TICK_MS)
    check("connect: ... and the tick refreshes it after 1 s",
          clock()[n:] == [(t + CONN_TICK_MS, now())], str(clock()[n:]))
    b.disconnect()

    want = now()
    b.fault()
    n = len(clock())
    b.connect()
    check("connect: no answer from the RTC: the last known time",
          [v for _, v in clock()[n:]] == [want] and b.state() == RTC_FAIL,
          f"{clock()[n:]}, want {want.hex()}")
    b.heal()
    r.run_until(r.now + CONN_TICK_MS)
    check("connect: ... RTC back: right again with the next tick",
          clock()[-1] == (r.now, now()) and b.state() == RTC_OK, str(clock()[-1]))

    for name, attribute, value, want in (
            ("a clock write without a time zone", "ENV_IDX_TIME_VAL", now()[:4], now()),
            ("a units write of 0x00", "ENV_IDX_UNITS_VAL", b"\x00", b"\xff")):
        rc, got = b.write(attribute, value), b.read(attribute)
        check(f"connect: {name}: a read gets the complete value {want.hex()}",
              rc == 0 and got == want, f"rc {rc:#x}, {got.hex()}")
    b.fault()
    old = b.read("ENV_IDX_UNITS_VAL")
    rc, got = b.write_units(True), b.read("ENV_IDX_UNITS_VAL")
    check("connect: a refused units write: a read gets the old value",
          rc == ATT_ERR_APP_ERROR and got == old == b"\xff", f"rc {rc:#x}, {got.hex()}")
    finish(b.u)


def load_ids():
    """Fill IDX, which Bench needs."""
    _, enums = dwarf_lookup(our_elf().path, ("app_gatt.c",),
                            enumerators=("ENV_IDX_TIME_VAL", "ENV_IDX_UNITS_VAL", "ENV_IDX_TH_VAL",
                                         "ENV_IDX_BATT_VAL", "CTRL_IDX_CMD_VAL",
                                         "CTRL_IDX_DIAG_VAL"))
    IDX.update(enums)
    _, enums = dwarf_lookup(our_elf().path, ("custs1_task.c",),
                            enumerators=("CUSTS1_VAL_SET_REQ", "CUSTS1_VAL_NTF_REQ",
                                         "CUSTS1_VAL_WRITE_IND", "GATTC_WRITE_REQ_IND",
                                         "GATTC_WRITE_CFM", "TASK_ID_CUSTS1", "TASK_GATTC",
                                         "TASK_APP"))
    IDX.update(enums)
    _, enums = dwarf_lookup(our_elf().path, ("app_task.c",),
                            enumerators=("GAPC_CONNECTION_REQ_IND", "GAPC_DISCONNECT_IND",
                                         "GAPC_CONNECTION_CFM", "TASK_ID_GAPC",
                                         "APP_CONNECTABLE", "APP_CONNECTED"))
    IDX.update(enums)


def main():
    print(f"build under test: {build_id()}")
    if is_minimal():
        print("  (no RTC code in this build)")
        print("\n0/0 checks passed")
        return 0
    load_ids()
    scenario_model()
    scenario_boot()
    scenario_store()
    scenario_retry()
    scenario_lost()
    scenario_write()
    scenario_readback()
    scenario_write_faults()
    scenario_no_date()
    scenario_write_often()
    scenario_units()
    scenario_late()
    for ptype in (PTYPE,) if "--type" in sys.argv else (WF, LN, A1):
        scenario_back(ptype)
    scenario_back_no_panel()
    scenario_dropped()
    scenario_connect()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
