# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The devices of the emulated clock (devices.py), seen through our firmware (FULL).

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
           repair(). DIAG's RTC byte says what the start of the peripherals found.

On a MINIMAL image (no RTC, sensor or battery code) the test passes with 0 checks.

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_devices.py
"""
from __future__ import annotations

import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from devices import ADC_ATTN3X, ADC_EN, ADC_SE, ADC_SEL_SHIFT, ADC_VBAT3V, BATTERY_MV, START
from emu_core import dwarf_lookup
from fwboard import build_id, elf_payload, fcall, is_minimal, new_emu, our_elf
from test_recovery import PERIPH_T, RESULTS, Unit, check, finish

MINUTE = 60_000
NEW_T = dt.datetime(2027, 12, 31, 23, 58, 30)
ADC_STEP_MV = 3600 / 1023
GP_ADC_OFFP_REG, GP_ADC_OFFN_REG = 0x50001504, 0x50001506
NO_OFFSET = 0x200
I2C_NO_ANSWER, I2C_TIMEOUT = -2, -1     # hal_da14585.c: HAL_I2C_ENACK, HAL_I2C_EIO
I2C_TIMEOUT_US = 2000                   # ... HAL_I2C_TIMEOUT_US, for the first byte
RTC_NO_ANSWER = 0xFF                    # DIAG byte 8: APP_DIAG_RTC_NO_ANSWER
RTC_FAIL, RTC_OK = 0, 2                 # rtc_state_t


def epoch(t: dt.datetime) -> int:
    return int(t.replace(tzinfo=dt.timezone.utc).timestamp())


class Bench:
    """One power-on boot and what the application has read from its devices."""

    def __init__(self, name: str, fault: str = ""):
        self.u = Unit(f"devices-{name}", fault)
        self.r = self.u.boot()
        self.e = self.r.e
        self.dev = self.e.devices
        s, _ = dwarf_lookup(self.e.elf.path, ("app_main.c",), structs=("app_readings_t",))
        self.rd = s["app_readings_t"]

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


def main():
    print(f"build under test: {build_id()}")
    if is_minimal():
        print("  (no RTC, sensor or battery code in this build)")
        print("\n0/0 checks passed")
        return 0
    scenario_clock()
    scenario_sensor()
    scenario_battery()
    scenario_bus()
    scenario_faults()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
