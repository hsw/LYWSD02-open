# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The devices of the emulated clock (devices.py, panel.py), seen through our firmware (FULL).

The other suites rely on them, so this one tests the models: what a test sets there must
reach the firmware through its real drivers, and a fault must look to it as it says. The boot
harness is test_recovery.py's (kernel-timer model, the real app_main_periph_init after the
recovery window, the real minute tick).

Checks:
  clock    the RTC runs on the clock of the harness and takes the time that the firmware
           sets; every boot has new chips. On a plain new_emu() they follow Emu.now_us;
  sensor   temperature and humidity reach the firmware's readings;
  battery  battery_mv reaches DIAG within one step of the ADC over 2.0 to 3.6 V, through the
           ADC driver of the SDK with its offset calibration; no other input has a voltage;
  bus      one transfer to each chip: absent() no answer, without a wait; dead_bus() the
           timeout of our HAL; after repair() the chips answer as before;
  faults   the same two from the boot on and in the middle of a run: no time and no readings,
           the battery is still measured, and all is back at the first minute tick after
           repair(). DIAG's RTC byte says what the start of the peripherals found;
  busy     the panel's BUSY line: by default every refresh wait of a WF or LN panel ends by it,
           in the times of devices.Wave and none by the time limit; W2, W3 and A1 keep their
           fixed waits and never arm the wake-up. A power-off does not end a slow refresh. A boot
           that finds the line low, because the panel still runs the refresh that a reset
           interrupted, ends its first job, or gives it up (A1, longer than 3 s) and shows the
           next one. A refused advertising start is reported before a later change of the line, a
           reset at the moment of a change loses its message, and a timer due then can still
           cancel another one. A line that gets stuck later counts from the next refresh on. How
           the waits end when the line does something else: test_eink_busy.py, on A1
           test_eink_panels.py;
  picture  what panel.Screen reads is what the driver was told to show: every digit in every
           place, temperatures, humidity, every sign on and off, through our renderer and the
           wire. An error in the font or the segment map of the driver would show;
  wire     a word, a waveform, a pass or a power-off that is missing, a word that is damaged or
           sent to a pin that is not driven is an error; an update that is cut off leaves the old
           picture;
  face     the whole firmware: its picture follows the RTC, the sensor, the battery, the unit
           and a connection, one update a minute, and the event log stays short.

Meant for images without BATT_PCT=1: the percentage on the panel is not expected in `face`.
On a MINIMAL image (no RTC, sensor, battery or display code) the test passes with 0 checks.

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_devices.py
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sys
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from devices import (ADC_ATTN3X, ADC_EN, ADC_SE, ADC_SEL_SHIFT, ADC_STEP_MV, ADC_VBAT3V,
                     BATTERY_MV, BUSY_PIN, BUSY_PORT, START, Wave)
from emu_core import GPIO_PORT_BASE, dwarf_lookup, pack_struct
from fwboard import build_id, elf_payload, fcall, is_minimal, new_emu, our_elf
from panel import A1, LN, PINS, W2, W3, WF, PanelError, Picture, Screen, read_picture
from test_eink_busy import COUNTERS, jobs, waits
from test_recovery import PERIPH_T, RESULTS, SURVIVE_MS, Unit, check, finish
from test_rtc import epoch

MINUTE = 60_000
NEW_T = dt.datetime(2027, 12, 31, 23, 58, 30)
GP_ADC_OFFP_REG, GP_ADC_OFFN_REG = 0x50001504, 0x50001506
NO_OFFSET = 0x200
I2C_NO_ANSWER, I2C_TIMEOUT = -2, -1     # hal_da14585.c: HAL_I2C_ENACK, HAL_I2C_EIO
I2C_TIMEOUT_US = 2000                   # ... HAL_I2C_TIMEOUT_US, for the first byte
RTC_NO_ANSWER = 0xFF                    # DIAG byte 8: APP_DIAG_RTC_NO_ANSWER
RTC_FAIL, RTC_OK = 0, 2                 # rtc_state_t
# ms, partial and full: the refresh waits of WF as measured on the clock; whole updates of the
# types with fixed waits
MEASURED = [1_200], [2_450, 1_500]
LN_WAITS = [1_200], [2_900]             # LN, not measured: devices.Wave
FIXED = {W2: (2_700, 8_600), W3: (2_700, 8_600), A1: (1_700, 3_700)}
RAW_LEN, FRAME_LEN = 30, 17             # eink.h: raw state and frame, bytes
# ... bytes of the raw state: the time is in 0 to 3; signs that are on or off; the face
CELL_HINT, CELLS_PERCENT, CELLS_HUMIDITY = 0x04, (0x06, 0x07, 0x08), (0x09, 0x0A)
COLON_A, COLON_B, SIGN_HUMIDITY, SIGN_PERCENT, FACE = 0x0F, 0x10, 0x19, 0x1A, 0x1D
BLANK, L, H, MINUS = 10, 11, 12, 13     # ... glyphs that are not digits
ADV_REFUSED = 0x0C                      # a status that an advertising start can end with


class Bench:
    """One power-on boot and what the application has read from its devices."""

    def __init__(self, name: str, fault: str = "", ptype: int = WF):
        self.u = Unit(f"devices-{name}", fault, hwcfg=bytes([0xF2, ptype << 4]) + bytes(7))
        self.boot()
        s, _ = dwarf_lookup(self.e.elf.path, ("app_main.c",), structs=("app_readings_t",))
        self.rd = s["app_readings_t"]
        s, _ = dwarf_lookup(self.e.elf.path, ("eink.c",), structs=("eink_job_t",))
        self.job = s["eink_job_t"]

    def boot(self, kind: str = "power"):
        self.r = self.u.boot(kind)
        self.e = self.r.e
        self.dev = self.e.devices

    def minutes(self, n: int):
        """n minutes on, to the end of the display job of the last tick."""
        self.r.run_until(self.r.now + n * MINUTE)

    def time(self) -> tuple[int, int]:
        """(state, UTC) of the last RTC read, at a minute tick or at the start."""
        elf = self.e.elf
        return self.e.u8(elf.addr("rtc_state")), self.e.u32(elf.addr("last_utc"))

    def readings(self) -> tuple[bool, float, float]:
        """(valid, deg C, % RH)"""
        e, rd = self.e, self.e.elf.addr("rd")
        t = e.u16(rd + self.rd["t_centi_c"][0])
        return (bool(e.u8(rd + self.rd["th_valid"][0])), (t - 0x10000 if t >= 0x8000 else t) / 100,
                e.u16(rd + self.rd["rh_centi"][0]) / 100)

    def has(self, temp_c: float, rh: float) -> bool:
        """The readings are valid and these, to 0.01."""
        ok, t, h = self.readings()
        return ok and abs(t - temp_c) < 0.0101 and abs(h - rh) < 0.0101

    def busy_line(self) -> bool:
        return bool(self.e.gpio.inputs[BUSY_PORT] >> BUSY_PIN & 1)

    def refresh_waits(self) -> tuple[int, ...]:
        """DIAG: ended by BUSY, by the time limit (A1: given up), BUSY high at the start."""
        d = self.r.diag()
        return tuple(d[k] for k in COUNTERS)

    def shown(self) -> bool:
        """No job runs, and as far as the driver knows the frame of the last one is on the
        panel."""
        e, job, elf = self.e, self.r.panel.job, self.e.elf
        frame, prev = (e.read(job + self.job[f][0], self.job["full"][0] - self.job["frame"][0])
                       for f in ("frame", "prev"))
        return not e.u8(elf.addr("eink_busy")) and frame == prev != bytes(len(frame))

    def set_sensor(self, temp_c: float, rh: float):
        self.dev.sensor.temp_c, self.dev.sensor.rh = temp_c, rh


def scenario_clock():
    print("\n== clock: the RTC runs with the harness and takes a new time ==")
    b = Bench("clock")
    r, dev = b.r, b.dev
    r.run_until(PERIPH_T)
    check("clock: at the start of the peripherals: START + the time since the reset",
          b.time() == (RTC_OK, epoch(START) + PERIPH_T // 1000) and r.diag()["rtc_vl"] == 0,
          f"{b.time()}, DIAG {r.diag()['rtc_vl']:#x}")
    got = []
    for minute in (1, 2, 3):
        r.run_until(minute * MINUTE + 5_000)
        got.append(b.time())
    check("clock: ... and at every minute tick",
          got == [(RTC_OK, epoch(START) + 60 * m) for m in (1, 2, 3)], str(got))
    rc, t0 = r.call("app_main_set_time", epoch(NEW_T), 0, 0), r.now
    check("clock: the firmware sets another time: the RTC has it",
          rc == 0 and dev.rtc.now() == NEW_T, f"rc {rc}, {dev.rtc.now()}")
    r.run_until(t0 + 2 * MINUTE)
    check("clock: ... and runs on from there, into the next year",
          b.time() == (RTC_OK, epoch(dt.datetime(2028, 1, 1)))
          and dev.rtc.now() == NEW_T + dt.timedelta(minutes=2), f"{b.time()}, {dev.rtc.now()}")
    b.u.end(r)
    r2 = b.u.boot("sw")
    check("clock: the next boot has new chips, START again",
          r2.e.devices is not dev and r2.e.devices.rtc.now() == START, str(r2.e.devices.rtc.now()))
    finish(b.u)

    e = new_emu(elf_payload(our_elf()), None)       # no harness, no flash
    buf, lost, out = e.alloc(32), e.alloc(4), e.alloc(4)
    e.now_us += 90_000_000
    rc = fcall(e, "bm8563_get", buf, lost), fcall(e, "bm8563_to_epoch", buf, out)
    check("clock: without a harness the time of the RTC is Emu.now_us",
          rc == (0, 0) and e.u32(out) == epoch(START) + e.now_us // 1_000_000,
          f"rc {rc}, {e.u32(out) - epoch(START)} s, {e.now_us} us")
    rcs = [fcall(e, "shtc3_start")]
    for us in (5_000, 10_000):
        e.now_us += us
        rcs.append(fcall(e, "shtc3_fetch", buf, buf + 4))
    check("clock: ... and so does the sensor: a result only 12.1 ms after the command",
          rcs[0] == 0 != rcs[1] and rcs[2] == 0, str(rcs))


def scenario_sensor():
    print("\n== sensor: its values are the firmware's readings ==")
    b = Bench("sensor")
    b.r.run_until(PERIPH_T + 5_000)
    check("sensor: the values it starts with", b.has(b.dev.sensor.temp_c, b.dev.sensor.rh),
          str(b.readings()))
    bad = []
    for want in ((-12.34, 5.0), (0.0, 0.0), (23.45, 47.11), (59.99, 100.0)):
        b.set_sensor(*want)
        b.minutes(1)
        if not b.has(*want):
            bad.append(f"{want}: {b.readings()}")
    check("sensor: new values are read at the next minute tick, to 0.01", not bad, "; ".join(bad))
    finish(b.u)


def scenario_battery():
    print("\n== battery: battery_mv is what DIAG says ==")
    b = Bench("battery")
    r, e, dev = b.r, b.e, b.dev
    r.run_until(PERIPH_T + 5_000)
    got = {BATTERY_MV: r.diag()["batt_mv"]}
    for mv in (*range(2_000, 3_600, 53), 3_600):
        dev.battery_mv = mv
        b.minutes(1)
        got[mv] = r.diag()["batt_mv"]
    off = {mv: v for mv, v in got.items() if abs(v - mv) > ADC_STEP_MV}
    check(f"battery: {len(got)} voltages from {min(got)} to {max(got)} mV, each within one step "
          f"({ADC_STEP_MV:.1f} mV)", not off, str(off))
    offsets = [e.regs.get(a) for a in (GP_ADC_OFFP_REG, GP_ADC_OFFN_REG)]
    check("battery: the driver's calibration with a muted input finds no offset",
          offsets == [NO_OFFSET] * 2, str(offsets))
    # the SDK's driver can also measure VBAT1V, the input of the boost converter: not wired
    raw = [fcall(e, "adc_get_vbat_sample", vbat1v) for vbat1v in (0, 1)]
    on = ADC_EN | ADC_SE | ADC_VBAT3V << ADC_SEL_SHIFT
    check("battery: another input, no attenuator, not single-ended, ADC off: 0",
          raw[0] > 2_000 and raw[1] == 0 and dev.adc_result(on, ADC_ATTN3X) > 1_000
          and not any((dev.adc_result(on, 0), dev.adc_result(on & ~ADC_SE, ADC_ATTN3X),
                       dev.adc_result(on & ~ADC_EN, ADC_ATTN3X))), f"driver {raw}")
    finish(b.u)


def scenario_bus():
    print("\n== bus: what a transfer finds ==")
    b = Bench("bus")
    r, e, dev = b.r, b.e, b.dev
    r.run_until(PERIPH_T + 5_000)
    buf = e.alloc(8)
    # a write and a read for each chip: the RTC's time registers, the sensor's id
    parts = ((dev.rtc.addr, b"\x02", 7), (dev.sensor.addr, b"\xef\xc8", 3))

    def transfers() -> tuple[set[int], list[int], list[bytes]]:
        """The results, the time that each of the four took (us), the bytes read."""
        rcs, took, data = set(), [], []
        for addr, cmd, n in parts:
            e.write(buf, cmd.ljust(8, b"\0"))
            for func, size in (("hal_i2c_write", len(cmd)), ("hal_i2c_read", n)):
                t0, rc = e.now_us, r.call(func, addr, buf, size)
                rcs.add(rc - (1 << 32) if rc >> 31 else rc)
                took.append(e.now_us - t0)
            data.append(e.read(buf, n))
        return rcs, took, data
    good = transfers()
    check("bus: both chips answer: the RTC with its time, the sensor with its id",
          good[0] == {0} and good[2] == [bytes.fromhex("15001224041226"), b"\x08\x07\x21"],
          f"{good[0]}, {[d.hex() for d in good[2]]}")
    for fault, rc, wait in (("absent", I2C_NO_ANSWER, 0),
                            ("dead_bus", I2C_TIMEOUT, I2C_TIMEOUT_US)):
        getattr(dev, fault)()
        rcs, took, _ = transfers()
        check(f"bus: {fault}(): every transfer fails with {rc}, {wait} us later than a good one",
              rcs == {rc} and [t - g for t, g in zip(took, good[1])] == [wait] * 4,
              f"{rcs}, {took} us, good {good[1]}")
        dev.repair()
        check("bus: ... and after repair() all is as before", transfers() == good, str(transfers()))
    finish(b.u)


def scenario_faults():
    for fault in ("absent", "dead_bus"):
        for boot in (True, False):
            name = f"{fault}() " + ("from the boot on" if boot else "in the middle of a run")
            print(f"\n== faults: {name} ==")
            b = Bench(f"{fault}-{'boot' if boot else 'run'}", fault if boot else "")
            r, dev = b.r, b.dev
            r.run_until(MINUTE + 5_000)
            if not boot:
                check(f"faults: {name}: all is well before it",
                      b.time()[0] == RTC_OK and b.readings()[0], f"{b.time()}, {b.readings()}")
                getattr(dev, fault)()
            dev.battery_mv, old = 2_700, b.time()[1]
            b.set_sensor(-3.21, 65.43)
            b.minutes(2)
            vl = RTC_NO_ANSWER if boot else 0
            mv, byte = r.diag()["batt_mv"], r.diag()["rtc_vl"]
            check(f"faults: {name}: no time, no readings; the battery is measured",
                  b.time() == (RTC_FAIL, old) and not b.readings()[0]
                  and abs(mv - 2_700) <= ADC_STEP_MV and byte == vl,
                  f"{b.time()}, {b.readings()}, {mv} mV, DIAG {byte:#x}")
            dev.repair()
            b.minutes(1)
            # the tick was a minute after the last one, with or without a time to align it to
            now = epoch(START) + r.now // 1000
            check("faults: ... repair(): time and readings are back at the next minute tick",
                  b.time()[0] == RTC_OK and now - 60 <= b.time()[1] <= now and b.has(-3.21, 65.43),
                  f"{b.time()}, now {now}, {b.readings()}")
            check(f"faults: ... DIAG's RTC byte stays {vl:#x}: written at the start only",
                  r.diag()["rtc_vl"] == vl, f"{r.diag()['rtc_vl']:#x}")
            finish(b.u)


def scenario_busy():
    print("\n== busy: the panel's BUSY line ==")
    b = Bench("busy")
    r, m = b.r, b.r.panel
    at_boot = b.busy_line()
    r.run_until(PERIPH_T + 100 + 1_190)
    during = b.busy_line()
    r.run_until(4 * MINUTE + 5_000)
    js = jobs(m.steps)
    n = {full: [waits(j) for j in js if j[0][2] == full] for full in (0, 1)}
    check("busy: high, low while a refresh runs, high again",
          (at_boot, during, b.busy_line()) == (True, False, True), f"{at_boot} {during}")
    check("busy: every refresh wait ends in the time measured on the clock",
          len(n[0]) == 5 and len(n[1]) == 1 and all(w == MEASURED[f] for f in n for w in n[f]),
          str(n))
    check("busy: ... by BUSY, says DIAG, and none by the time limit",
          b.refresh_waits() == (7, 0, 0) and b.shown(), str(b.refresh_waits()))
    finish(b.u)
    b.u.wave.rise["partial"] = 1
    check("busy: each unit has a wave of its own", Unit("devices-other").wave == Wave())

    b = Bench("busy-ln", ptype=LN)
    b.r.run_until(3 * MINUTE + 5_000)
    got = [(j[0][2], waits(j)) for j in jobs(b.r.panel.steps)]
    want = [(1, LN_WAITS[1])] * 2 + [(0, LN_WAITS[0])] * (len(got) - 2)
    check("busy: panel type LN: every refresh wait ends on BUSY too, one in a full",
          len(got) == 5 and got == want and b.shown() and b.refresh_waits() == (5, 0, 0),
          f"{got}, DIAG {b.refresh_waits()}")
    finish(b.u)

    b = Bench("busy-late-glitch")
    b.u.wave.glitch = b.u.wave.rise["partial"] - 20
    b.r.run_until(PERIPH_T + 100 + 1_200 + 50)  # the pulse would have ended 20 ms ago
    check("busy: a false pulse 20 ms before the refresh ends: the line stays high after it",
          b.busy_line() and b.refresh_waits() == (1, 0, 0), f"DIAG {b.refresh_waits()}")
    finish(b.u)

    b = Bench("busy-slow", ptype=LN)
    b.u.wave.rise["ln full"] = 4_000
    drf, low = PERIPH_T + 100, []
    for t in (3_550, 3_950, 4_050):             # the power-off comes at 3.5 s, no job after it
        b.r.run_until(drf + t)
        low.append(not b.busy_line())
    check("busy: a refresh longer than the time limit goes on after the power-off",
          b.r.panel.steps[-1][:2] == (drf + 3_600, 3) and low == [True, True, False],
          f"{b.r.panel.steps}, low {low}")
    finish(b.u)

    for ptype in FIXED:
        b = Bench(f"busy-type{ptype}", ptype=ptype)
        r, m = b.r, b.r.panel
        lows = 0
        for t in range(PERIPH_T, 2 * MINUTE + 5_000, 500):
            r.run_until(t)
            lows += not b.busy_line()
        # the first update, the full one at the end of the boot-guard window, two minutes
        first = int(ptype == A1)
        want = [(full, FIXED[ptype][full]) for full in (first, 1, 0, 0)]
        got = [(j[0][2], j[-1][0] - j[0][0]) for j in jobs(m.steps)]
        check(f"busy: panel type {ptype}: fixed waits, the wake-up never armed, DIAG counts none",
              got == want and b.shown() and m.arm_calls == m.disarm_calls == 0
              and b.refresh_waits() == (0, 0, 0),
              f"{got}, {m.arm_calls} arms, DIAG {b.refresh_waits()}")
        check("busy: ... and the line " + ("stays high" if first else "was low meanwhile"),
              (lows == 0) == bool(first), f"{lows} times low")
        finish(b.u)


def scenario_busy_reset():
    print("\n== busy: a reset during a refresh, the next boot finds the line low ==")
    for name, ptype, rest in (("WF", WF, 900), ("A1", A1, 1_700), ("A1, too long", A1, 10_000)):
        b = Bench(f"busy-reset-{ptype}-{rest}", ptype=ptype)
        b.r.run_until(PERIPH_T + 100 + 300)     # 300 ms after the start of the refresh
        t, step, _ = b.r.panel.steps[-1]
        running = (t, step) == (PERIPH_T + 100, 1)
        b.u.end(b.r)
        b.boot("sw")
        r, m = b.r, b.r.panel
        m.set_busy(False)
        m.events.append((rest, "rise"))
        # else the first job comes after the recovery window: the refresh is over by then
        rc = r.command(b"RESUME")
        r.run_until(100)
        start, low = m.steps[0][0], not b.busy_line()
        check(f"busy: {name}: the first job starts while the line is low",
              running and rc == 0 and low, f"rc {rc}, start {start}, low {low}")
        r.run_until(9_000)
        js, got = jobs(m.steps), b.refresh_waits()
        length = js[0][-1][0] - js[0][0][0]
        if ptype == WF:
            check("busy: ... and ends as usual, by BUSY",
                  len(js) == 1 and b.shown() and waits(js[0]) == MEASURED[js[0][0][2]]
                  and got == (len(waits(js[0])), 0, 0), f"{js}, DIAG {got}")
        elif rest < 3_000:
            late = length - FIXED[A1][1]        # looks every 50 ms from 100 ms after the start
            check("busy: ... and ends, as much later as it had to wait for BUSY",
                  len(js) == 1 and b.shown() and 0 <= start + 100 + late - rest < 50
                  and got == (0, 0, 0), f"{length} ms, DIAG {got}")
        else:
            check("busy: ... and is given up after 3 s, says DIAG",
                  len(js) == 1 and length == 3_100 and not b.shown()
                  and not b.e.u8(b.e.elf.addr("eink_busy")) and got == (0, 1, 0),
                  f"{length} ms, DIAG {got}")
            r.run_until(rest + SURVIVE_MS)
            js = jobs(m.steps)
            check("busy: ... the next update shows the time, as a full refresh",
                  len(js) == 2 and js[1][0][2] == 1 and b.shown()
                  and b.refresh_waits() == (0, 1, 0), str(js[1:]))
        finish(b.u)


def scenario_order():
    print("\n== busy: a refused advertising start comes before a later change of the line ==")
    b = Bench("order")
    r = b.r
    r.run_until(PERIPH_T + 200)
    ends: list[int] = []
    b.e.probe(b.e.elf.addr("user_app_adv_undirect_complete"), lambda _em: ends.append(r.now))
    r.refuse, r.refused = ADV_REFUSED, True
    r.run_until(PERIPH_T + 1_500)
    check("busy: the application hears of it at once, not after the refresh",
          ends[:1] == [PERIPH_T + 200] and b.refresh_waits() == (1, 0, 0),
          f"{ends}, DIAG {b.refresh_waits()}")
    finish(b.u)

    b = Bench("reset-at-edge")
    r, m, elf = b.r, b.r.panel, b.e.elf
    m.wave.race = True
    r.run_until(PERIPH_T + 200)
    edge = m.next_event()
    r.run_until(edge - 500)
    r.call("app_easy_timer", 50, elf.addr("reset_timer_cb"))
    with b.e.reset_expected():
        r.run_until(edge + 1_000)
    check("busy: a timer resets the chip when BUSY rises, before the message: it is lost",
          len(b.e.resets) == 1 and r.now == edge and len(m.queue) == 1 and m.posted == 0,
          f"{b.e.resets} at {r.now}, edge {edge}, {len(m.queue)} waiting, {m.posted} posted")
    finish(b.u)

    b = Bench("timers-at-edge")
    r, m = b.r, b.r.panel
    m.wave.race = True
    r.run_until(PERIPH_T + 200)
    edge = m.next_event()
    r.run_until(edge - 500)
    ran: list[tuple[int, int]] = []             # (when, messages delivered by then)

    def callback(_em):
        ran.append((r.now, m.posted))
        if len(ran) == 1:
            del r.timers[second]                # what app_easy_timer_cancel does
            _, seq, cb = r.timers[third]        # ... and app_easy_timer_modify
            r.timers[third] = (edge + 300, seq, cb)
    func = b.e.elf.addr("reset_timer_cb")       # any function that nothing else calls here
    b.e.stub(func, "reset_timer_cb", callback)
    _, second, third = (r.call("app_easy_timer", 50, func) for _ in range(3))
    r.run_until(edge + 1_000)
    check("busy: a timer that is due when BUSY rises cancels one and sets another again: only "
          "the first runs before the message", ran == [(edge, 0), (edge + 300, 1)],
          f"{ran}, edge {edge}")
    finish(b.u)


def scenario_busy_later():
    print("\n== busy: the line gets stuck in the middle of a run ==")
    b = Bench("busy-later")
    r = b.r
    r.run_until(PERIPH_T + SURVIVE_MS + 9_000)
    got = [b.refresh_waits()]
    for stuck in ("low", "high", "low", None):
        r.panel.wave.stuck = stuck
        b.minutes(1)
        got.append(b.refresh_waits())
    check("busy: stuck low, high, low, good again: each refresh finds the line as it is then",
          got == [(3, 0, 0), (3, 1, 0), (3, 1, 1), (3, 2, 1), (4, 2, 1)], f"DIAG {got}")
    finish(b.u)


class Easel:
    """The driver alone draws what a test wants, on the panel of a boot whose timers stand still
    from here on: only step() lets the time pass. The renderer, the job and the wire are the
    real ones."""

    def __init__(self, name: str):
        self.b = Bench(name)
        self.r, self.e = self.b.r, self.b.e
        self.r.run_until(PERIPH_T + 5_000)      # the first update is over
        self.screen = Screen(self.r)
        s, _ = dwarf_lookup(self.e.elf.path, ("eink.c",), structs=("eink_state_t",))
        self.state = s["eink_state_t"]
        size = self.state["__size__"][0], RAW_LEN, FRAME_LEN, self.b.job["__size__"][0]
        self.buf = [self.e.alloc(n) for n in size]
        self.e.write(self.buf[3], bytes(size[3]))

    def render(self, raw: dict[int, int] | None = None, **state) -> bytes:
        """The frame of a state (eink_state_t); raw: bytes of the raw state to replace."""
        s, r, f, _ = self.buf
        self.e.write(s, pack_struct(self.state, state))
        fcall(self.e, "eink_state_to_raw", s, r)
        for at, v in (raw or {}).items():
            self.e.w8(r + at, v)
        fcall(self.e, "eink_raw_render", r, f)
        return self.e.read(f, FRAME_LEN)

    def start(self, full: bool = False, **state):
        """What display_start() does, without the first step."""
        self.render(**state)
        fcall(self.e, "eink_init", 0)
        fcall(self.e, "eink_job_start", self.buf[3], self.buf[2], int(full))

    def step(self, wait: int | None = None) -> int:
        """The next step of the job, then its wait, or another one; the wait, 0 at the end."""
        ms = fcall(self.e, "eink_job_step", self.buf[3])
        if ms == 0:
            fcall(self.e, "eink_release_pins")
        self.r.now += ms if wait is None else wait
        return ms

    def draw(self, *waits: int | None, full: bool = False, **state):
        """An update; with waits only so many steps."""
        self.start(full, **state)
        if waits:
            for wait in waits:
                self.step(wait)
            self.screen.cut_off()
        else:
            while self.step():
                pass


def scenario_picture():
    print("\n== picture: Screen reads what the driver shows ==")
    p = Easel("picture")
    drawn = 0

    def differ(cases: list[tuple[dict, Picture]]) -> str:
        """Draws them, every fourth one with a full refresh; what is not read back."""
        nonlocal drawn
        bad = []
        for what, want in cases:
            p.draw(full=drawn % 4 == 3, **what)
            drawn += 1
            got = p.screen.seen()
            if got != want:
                bad.append(f"{what}: {got}")
        return "; ".join(bad[:3])

    # ten pictures, each with different digits side by side: no two places can be mixed up
    digits = []
    for k in range(10):
        d = [(k + i) % 10 for i in range(13)]
        h, m, rh = (10 * d[i] + d[i + 1] for i in (0, 2, 7))
        t = 100 * d[4] + 10 * d[5] + d[6]
        # the battery percentage ends at 100, the hint has no 0: these digits go in directly
        raw = {CELL_HINT: d[12], **dict(zip(CELLS_PERCENT, d[9:12]))}
        digits.append((dict(show_clock=1, hour=h, minute=m, show_temp=1, temp_dc=t, show_humidity=1,
                            humidity=rh, show_batt_pct=1, raw=raw),
                       Picture(f"{h:02}:{m:02}", f"{t / 10:.1f} C", f"{rh} %",
                               percent="{}{}{} %".format(*d[9:12]), hint=str(d[12]))))
    bad = differ(digits)
    check("picture: every digit in every place", not bad, bad)

    temps = [(0, 0, "0.0 C"), (0, -1, "-0.1 C"), (0, -50, "-5.0 C"), (0, -99, "-9.9 C"),
             (0, -100, "L"), (0, 99, "9.9 C"), (0, 100, "10.0 C"), (0, 599, "59.9 C"),
             (1, -200, "-4.0 F"), (1, 0, "32.0 F"), (1, 377, "99.8 F"), (1, 378, "100.0 F"),
             (1, 433, "109.9 F"), (1, 600, "140.0 F")]
    bad = differ([(dict(show_temp=1, fahrenheit=f, temp_dc=t), Picture(temperature=text))
                  for f, t, text in temps])
    check("picture: temperatures: minus sign, both units, 100 deg F and more, L below -9.9",
          not bad, bad)
    bad = differ([(dict(show_humidity=1, humidity=h), Picture(humidity=text))
                  for h, text in ((0, "0 %"), (7, "7 %"), (10, "10 %"), (99, "99 %"),
                                  (100, "99 %"))]
                 + [(dict(show_batt_pct=1, batt_pct=n), Picture(percent=f"{n} %"))
                    for n in (0, 7, 10, 99, 100)])
    check("picture: humidity (100 is shown as 99) and battery percentage", not bad, bad)

    # each sign alone, and everything but this one
    on = dict(show_clock=1, hour=9, minute=5, show_temp=1, temp_dc=201, show_humidity=1,
              humidity=58, face=1, battery=1, ble_icon=1, show_batt_pct=1, batt_pct=87, hint=3)
    all_on = Picture("09:05", "20.1 C", "58 %", "(^_^)", "low", "87 %", True, "3")
    signs = [(("show_clock", "hour", "minute"), "time"), (("show_temp", "temp_dc"), "temperature"),
             (("show_humidity", "humidity"), "humidity"), (("face",), "face"),
             (("battery",), "battery"), (("show_batt_pct", "batt_pct"), "percent"),
             (("ble_icon",), "ble"), (("hint",), "hint")]
    cases = [(on, all_on), ({}, Picture())]
    for keys, name in signs:
        cases += [({k: on[k] for k in keys}, replace(Picture(), **{name: getattr(all_on, name)})),
                  ({**on, **dict.fromkeys(keys, 0)},
                   replace(all_on, **{name: getattr(Picture(), name)}))]
    cases += [({**on, "face": i}, replace(all_on, face=text))
              for i, text in ((2, "(-_-)"), (3, "(-^-)"), (4, r"(\_/)"))]
    cases.append(({**on, "battery": 2}, replace(all_on, battery="full")))
    bad = differ(cases)
    check("picture: every sign on and off, alone and among all the others", not bad, bad)
    ups = p.screen.updates
    check("picture: one entry in updates for each, partial or full",
          [u[1] for u in ups] == ["full" if i % 4 == 3 else "partial" for i in range(drawn)],
          f"{len(ups)} of {drawn}")

    # what no clock means
    lines = {"a dead line": (0,), "a sign of the overlay": (87,), "half of a 1": (39,),
             "one dot of the colon": (91,), "the filling of the battery alone": (107,),
             "a percent sign alone": (41,), "a decimal point alone": (15,), "both units": (19, 29),
             "a part of a digit": (112,), "a part of the face": (24,),
             "a digit without its unit": (34, 33, 14, 13, 12, 35)}
    colon = {COLON_A: 1, COLON_B: 1}
    raws = {"L in the clock": {0: L, 1: 1, 2: 1, 3: 1, **colon},
            "a minus in the humidity": {**dict(zip(CELLS_HUMIDITY, (MINUS, 5))), SIGN_HUMIDITY: 1},
            "-- without the rest of --:--": {0: MINUS, 1: MINUS, **colon},
            "three digits and a minus": {0: 1, 1: 2, 2: MINUS, 3: 4, **colon},
            "a letter H": {CELL_HINT: H},
            "a gap in the percentage": {**dict(zip(CELLS_PERCENT, (1, BLANK, 5))), SIGN_PERCENT: 1},
            "all lines of the face": {FACE: 4}}
    frames = {n: bytes(sum(0x80 >> (k & 7) for k in ks if k >> 3 == i) for i in range(FRAME_LEN))
              for n, ks in lines.items()} | {n: p.render(raw=v) for n, v in raws.items()}
    taken = []
    for name, frame in frames.items():
        try:
            taken.append(f"{name}: {read_picture(frame)}")
        except PanelError:
            pass
    check(f"picture: {len(frames)} combinations that no clock means are errors, not spaces",
          not taken, "; ".join(taken))

    # one line more or less never gives the same picture
    same = []
    for what in (on, {**on, "fahrenheit": 1, "temp_dc": 378}):
        frame = p.render(**what)
        for k in range(8 * FRAME_LEN):
            other = bytearray(frame)
            other[k >> 3] ^= 0x80 >> (k & 7)
            try:
                if read_picture(bytes(other)) == read_picture(frame):
                    same.append(k)
            except PanelError:
                pass
    check("picture: each of the 136 lines counts: with one of them wrong it is another picture or"
          " an error", not same, f"lines {same}" if same else "")

    # Screen must not share an error with the driver: spoil the driver's tables
    def missed(addr: int, value: bytes) -> bool:
        """With this in the table all of the ten pictures are still read as they should be."""
        old = p.e.read(addr, len(value))
        p.e.write(addr, value)
        try:
            return all(read_picture(p.render(**what)) == want for what, want in digits)
        except PanelError:
            return False
        finally:
            p.e.write(addr, old)
    font, cells = p.e.elf.addr("eink_font"), p.e.elf.addr("map_wf")
    unseen = [f"glyph {g} segment {'abcdefg'[i]}" for g in range(10) for i in range(7)
              if missed(font + g, bytes([p.e.u8(font + g) ^ 0x80 >> i]))]
    for at in range(cells, cells + 13 * 7, 7):
        lines7 = p.e.read(at, 7)
        for i in range(7):                      # two lines of a digit mixed up
            swapped = bytearray(lines7)
            swapped[i - 1], swapped[i] = lines7[i], lines7[i - 1]
            if missed(at, bytes(swapped)):
                unseen.append(f"cell {(at - cells) // 7} segment {'abcdefg'[i]}")
    check("picture: each of 161 errors in the driver's font and cell map shows",
          missed(font, p.e.read(font, 1)) and not unseen, "; ".join(unseen))
    finish(p.b.u)


def scenario_wire():
    print("\n== wire: damaged words, updates that are cut off ==")
    p = Easel("wire")
    old, new = (dict(show_clock=1, hour=12, minute=m) for m in (34, 56))
    was, now = Picture("12:34"), Picture("12:56")
    pin = {name: port_pin for port_pin, name in PINS.items()}
    cs, rst, sda, scl = pin["CS"], pin["RST"], pin["SDA"], pin["SCL"]

    def words(ev: list) -> list[list[int]]:
        """The indexes of the events of each word, from CS low to CS high."""
        low = [i for i, x in enumerate(ev) if x == ("gpio", *cs, 0)]
        return [[*range(i, ev.index(("gpio", *cs, 1), i) + 1)] for i in low]

    def lose(word: int, n: int = 1):
        def edit(ev):
            w = words(ev)[word:][:n]
            del ev[w[0][0]:w[-1][-1] + 1]
        return edit

    def clock(ev, word: int, bit: int) -> int:
        """Where the clock edge of this bit is (0: command or data)."""
        return [i for i in words(ev)[word] if ev[i] == ("gpio", *scl, 1)][bit]

    def lose_clock(ev):
        i = clock(ev, -5, 4)
        del ev[next(k for k in range(i, len(ev)) if ev[k] == ("gpio", *scl, 0))], ev[i]

    def more_clocks(ev):
        i = clock(ev, -5, 4)
        ev[i:i] = [("gpio", *scl, 1), ("gpio", *scl, 0)]

    def join_words(ev):
        w = words(ev)
        del ev[w[-4][0]], ev[w[-5][-1]]

    def flip(word: int, bit: int):
        def edit(ev):
            i = clock(ev, word, bit)
            level = next((x[3] for x in reversed(ev[:i]) if x[:3] == ("gpio", *sda)), 0)
            ev[i:i + 1] = [("gpio", *sda, 1 - level), ev[i], ("gpio", *sda, level)]
        return edit

    def cs_not_driven(ev):
        ev.insert(0, ("mode", *cs, 0))

    def sda_of_a_peripheral(ev):
        ev.insert(0, ("mode", *sda, 0x0305))    # an output, but not of the GPIO latch

    def reset_not_driven(ev):
        ev[:] = [x for x in ev if x[:3] != ("mode", *rst)]
    # what the panel got before the step: 0 a reset, 1 another one and 04, 2 the settings, the
    # waveforms, the old image and at the end 18, its 18 data words and 12, 3 the power-off
    cases = [("a byte of the image is missing", 2, lose(-5), "command 18 with 17 data"),
             ("a byte of a waveform is missing", 2, lose(20), "with 14 data"),
             ("a command is missing", 2, lose(-20), "command 1C with 36 data"),
             ("the power-on is missing", 1, lose(-1), "without a power-on"),
             ("the power-on is sent as data", 1, flip(-1, 0), "data word 04 without a command"),
             ("another data byte in the power-off", 3, flip(-1, 8), "power-off with the data word 02"),
             ("the refresh is missing", 2, lose(-1), "power-off without a refresh"),
             ("the panel settings are missing", 2, lose(0, 2), "without the settings 00"),
             ("a waveform is missing", 2, lose(29, 16), "without the settings 23"),
             ("all waveforms are missing", 2, lose(13, 80), "the settings 20 23 24 25 26"),
             ("the refresh mode is missing", 2, lose(5, 2), "without its mode or an image"),
             ("the image is missing", 2, lose(-20, 19), "without its mode or an image"),
             ("the old image is missing", 2, lose(-39, 19), "without its mode or an image"),
             ("a bit is missing", 2, lose_clock, "a word of 8 bits"),
             ("a bit too much", 2, more_clocks, "a word of 10 bits"),
             ("two words in one", 2, join_words, "a word of 18 bits"),
             ("another command", 2, flip(-1, 8), "command 13 with 0"),
             ("an unknown refresh mode", 2, flip(6, 8), "unknown kind"),
             ("CS is not driven", 2, cs_not_driven, "only these pins driven: BS=1"),
             ("SDA belongs to a peripheral", 2, sda_of_a_peripheral, "driven: CS BS=1 RST=1 SCL"),
             ("RST is not driven", 0, reset_not_driven, "a reset with only"),
             ("a line that is not connected", 2, flip(-19, 1), r"lines \[0\]"),
             ("half a digit", 2, flip(-19 + 109 // 8, 1 + 109 % 8), "hour units: no digit")]
    for name, step, edit, error in cases:
        p.draw(**old)
        good = p.screen.seen()
        says = ""
        try:
            p.start(**new)
            for k in range(4):
                if k == step:                   # Screen has looked at everything before this
                    before = len(p.e.events)
                    sent = p.e.events[p.screen.start:]
                    edit(sent)
                    p.e.events[p.screen.start:] = sent
                    p.r.ev0 += len(p.e.events) - before
                p.step()
            p.screen.read()
        except PanelError as ex:
            says = str(ex)
        check(f"wire: {name}: an error", good == was and re.search(error, says), says)
        p.screen.cut_off()
    # the waveform of a partial takes 1200 ms from step 1 on, those of a full 2450 and 1500
    partial, (full1, full2) = MEASURED[0][0], MEASURED[1]
    tables = [*range(9, 57)]                    # of a full refresh, after 00, 01, 03 and 30
    # the first pass with its power-on and power-off
    pass1, no_pass = {0: [-1], 1: None, 2: None}, "second pass, but not after"
    for name, given_up, lost, error in (
            ("the first pass of a full refresh is missing", (), pass1, no_pass),
            ("... also after an update with this picture that was given up after its first pass",
             (None, full1), pass1, no_pass),
            ("... or after the power-off", (None, full1, None), {**pass1, 0: None}, no_pass),
            ("the first pass has no waveforms", (), {1: tables}, "the settings 20 23 26"),
            ("the second pass has no waveforms", (), {4: tables}, "the settings 20 23 26")):
        p.draw(**old)
        if given_up:
            p.draw(*given_up, full=True, **new)
        good = bool(given_up) == ("are black" in str(p.screen.seen()))
        says = ""
        try:
            p.start(full=True, **new)
            for k in range(7):
                p.step()
                if k in lost:                   # all that it sent, or these words
                    sent = p.e.events[p.screen.start:]
                    w = words(sent)
                    drop = {i for n in lost[k] for i in w[n]} if lost[k] else range(len(sent))
                    p.e.events[p.screen.start:] = [x for i, x in enumerate(sent) if i not in drop]
            p.screen.read()
        except PanelError as ex:
            says = str(ex)
        check(f"wire: {name}: an error", good and error in says, says)
        p.screen.cut_off()
    for name, full, step in (("a partial refresh", False, 2), ("the first pass", True, 2),
                             ("the second pass", True, 5)):
        p.draw(**old)
        says = ""
        try:
            p.start(full, **new)
            for k in range(7 if full else 4):
                p.step()
                if k == step:
                    del p.e.events[p.screen.start:]
            p.draw(**old)
        except PanelError as ex:
            says = str(ex)
        check(f"wire: the power-off after {name} is missing: an error at the next reset",
              "no power-off before it" in says, says)
        p.screen.cut_off()
    p.draw(**new)
    got = p.screen.seen()
    check("wire: ... and the next good update is read again", got == now, str(got))

    p.draw(**old)
    n = len(p.screen.updates)
    p.draw(None, partial - 1, **new)
    got = [p.screen.seen()]
    p.draw(10_000, **old)                       # begins with a reset; nothing after its step 0
    got.append(p.screen.seen())
    check("wire: a reset 1 ms before the end of the refresh: the old picture stays, also when the"
          " next update ends before its image", got == [was, was], "; ".join(map(str, got)))
    p.start(**new)
    for wait in (None, partial - 1, 0):
        p.step(wait)
    got = [p.screen.seen()]
    p.r.now += 1
    got.append(p.screen.seen())
    says = ""
    try:
        p.draw(**old)
    except PanelError as ex:
        says = str(ex)
    check("wire: a power-off 1 ms before the end of the refresh: the busy panel ignores it, the"
          " picture changes and the next reset is an error", got == [was, now]
          and "no power-off before it" in says, f"{'; '.join(map(str, got))}; {says}")
    p.screen.cut_off()
    p.draw(**old)
    n = len(p.screen.updates)
    p.draw(None, partial, **new)
    check("wire: an update that is given up while the refresh runs: the panel goes on alone",
          p.screen.seen() == now and len(p.screen.updates) == n + 1 and p.screen.powered,
          str(p.screen.seen()))
    p.draw(None, partial // 2, **old)
    p.e.gpio.write(GPIO_PORT_BASE[rst[0]] + 4, 1 << rst[1])
    p.r.now += partial
    check("wire: a reset in the middle of the refresh that does not end: the old picture stays",
          p.screen.seen() == now and not p.screen.powered, str(p.screen.seen()))
    p.start(**old)
    p.step()
    p.step(partial // 2)
    rise = p.r.panel.wave.rise
    rise["partial"] = 2 * partial               # from the next refresh on
    p.r.now += partial // 2
    got = p.screen.seen()
    rise["partial"] = partial
    p.screen.cut_off()
    check("wire: another time for a refresh does not change the one that runs", got == was,
          str(got))
    p.draw(**new)
    n = len(p.screen.updates) - 1
    got = []
    p.draw(None, full1 - 1, full=True, **old)
    for more in ((), (None, None, full2 - 1)):
        for wait in more:
            p.step(wait)
        got.append(p.screen.seen())
        p.r.now += 1
        got.append(p.screen.seen())
    check("wire: a full refresh: the old picture, the negative, which is an error, the new one",
          got[0] == now and got[3] == was and all("are black" in str(x) for x in got[1:3])
          and [u[1] for u in p.screen.updates[n:]] == ["partial", "full"],
          "; ".join(str(x)[:40] for x in got))
    finish(p.b.u)


def scenario_face():
    print("\n== face: the picture of the whole firmware ==")
    b = Bench("face")
    r, dev, s = b.r, b.dev, Screen(b.r)
    nothing = str(s.seen())
    check("face: nothing to read before the first update", nothing == "no picture yet", nothing)
    want = Picture("12:00", "20.1 C", "58 %", "(^_^)", hint="3")

    def shows(name: str, until: int, **change):
        """At this time the picture is the last one with this change."""
        nonlocal want
        r.run_until(until)
        want, got = replace(want, **change), s.read()
        check(f"face: {name}", got == want, f"{got}" + ("" if got == want else f", not {want}"))

    def minute(name: str, **change):
        """... after the next minute tick, with the time of the RTC."""
        shows(name, (r.now // MINUTE + 1) * MINUTE + 5_000, **{
            "time": f"{START + dt.timedelta(milliseconds=(r.now // MINUTE + 1) * MINUTE):%H:%M}",
            **change})
    shows("the first update, with the digit of the boot guard", PERIPH_T + 5_000)
    shows("... which goes when the guard's window ends", PERIPH_T + SURVIVE_MS + 9_000, hint="")
    minute("the next minute")
    b.set_sensor(-5.04, 100.0)
    minute("frost, humidity 100", temperature="-5.0 C", humidity="99 %", face="(-^-)")
    b.set_sensor(-12.0, 5.0)
    minute("below -9.9 deg C, one digit of humidity", temperature="L", humidity="5 %")
    b.set_sensor(38.0, 47.0)
    r.call("app_main_set_units", 1)
    minute("Fahrenheit, 100 and more", temperature="100.4 F", humidity="47 %")
    r.call("app_main_connected")
    minute("a client is connected", ble=True)
    r.call("app_main_disconnected")
    dev.absent()
    minute("no RTC, no sensor, no client", time="--:--", temperature="", humidity="", face="",
           ble=False)
    dev.repair()
    b.set_sensor(22.0, 47.0)
    minute("all back", temperature="71.6 F", humidity="47 %", face="(^_^)")
    dev.battery_mv = 2_400
    r.run_until(r.now + 5 * MINUTE)
    minute("a weak battery", battery="low")
    eink_cb = b.e.elf.addr("eink_timer_cb") & ~1
    r.no_timer = lambda cb: cb & ~1 == eink_cb      # the update ends after its first step
    before = want.time
    minute("no timer for the update: the old picture stays", time=before)
    s.cut_off()                                 # present behaviour: and the panel has power
    r.no_timer = lambda cb: False
    minute("... and the next update is right again")

    # an hour without a look at it
    n, t0 = len(s.updates), START + dt.timedelta(milliseconds=r.now)
    r.run_until(r.now + 60 * MINUTE)
    kept = len(b.e.events), len(r.periph_access)
    got = [(read_picture(f).time, kind) for _, kind, f in s.updates[n:]]
    times = [t0 + dt.timedelta(minutes=i + 1) for i in range(60)]
    check("face: an hour: one update a minute, each with its time, full ones at :00 and :30",
          got == [(f"{t:%H:%M}", "partial" if t.minute % 30 else "full") for t in times],
          f"{len(got)} updates, full: {[t for t, kind in got if kind == 'full']}")
    check("face: ... and less than one update's events are kept in the log",
          max(kept) < 10_000, str(kept))
    finish(b.u)

    for ptype in (W2, W3, LN, A1):
        b = Bench(f"face-type{ptype}", ptype=ptype)
        s = Screen(b.r)
        try:                                    # the error can come during the job
            b.r.run_until(PERIPH_T + 9_000)
            got = s.read()
        except PanelError as ex:
            got = str(ex)
        if ptype in (W2, W3):
            check(f"face: panel type {ptype} has the glass of WF",
                  got == Picture("12:00", "20.1 C", "58 %", "(^_^)", hint="3"), str(got))
        else:
            check(f"face: panel type {ptype} has other words and lines: an error",
                  isinstance(got, str) and got != "no picture yet", str(got))
        finish(b.u)


def main():
    print(f"build under test: {build_id()}")
    if is_minimal():
        print("  (no RTC, sensor, battery or display code in this build)")
        print("\n0/0 checks passed")
        return 0
    scenario_clock()
    scenario_sensor()
    scenario_battery()
    scenario_bus()
    scenario_faults()
    scenario_busy()
    scenario_busy_reset()
    scenario_order()
    scenario_busy_later()
    scenario_picture()
    scenario_wire()
    scenario_face()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
