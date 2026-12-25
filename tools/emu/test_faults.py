# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""A clock with a broken device: what is left goes on, and the way to another firmware stays open.

The boot harness is test_recovery.py's, the client is test_rtc.py's, the upload is
test_suota_fw.py's, the picture is panel.Screen's (panel type WF). The faults (devices.py):

  RTC silent       the chip does not answer on the I2C bus; the same for the sensor, and for both;
  dead bus         the I2C controller does not finish a transfer: each one costs the time-out;
  BUSY stuck low   or high: the line of the panel does not move.

Scenarios, each for every fault from the boot on, the first one also for a silent RTC and a silent
sensor in the middle of a run:
  life      the boot survives at the usual time. The picture and the advertisement show what is
            left: "--:--" without the RTC, no temperature, humidity and face without the sensor. A
            client connects, gets T/RH notifications if there is a measurement, reads its values
            and DIAG, and leaves. No timer stays behind. After the repair all is back with the next
            minute tick;
  upload    a client uploads an image across a minute tick with its display refresh: the image is
            valid and the bootloader takes it, nothing else in the flash changed, and the reset
            when the client leaves changes nothing at all;
  rollback  ROLLBACK after the peripherals started brings the other firmware back;
  cycles    and so do three power cycles, each cut in the 15 s after the peripherals started. The
            digit for the user counts down on the panel.
An upload, a rollback and the power cycles have a unit each: an upload ends the boot guard's
count. Every scenario first proves that the broken part was in use: the peripherals started, and
each chip was addressed, or a refresh ran with the line as it is.

There is no watchdog here, so "no reset" says little about a wait that is too long. The minute
tick, the steps of its display job and the connection tick therefore have a budget each: the time
that the kernel, and with it the connection, waits for them.

Meant for images without BATT_PCT=1: the percentage on the panel is not expected here.
MINIMAL image: it never touches the I2C block, the ADC or a pin of the panel (one check).

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_faults.py
"""
from __future__ import annotations

import os
import struct
import sys
from dataclasses import dataclass, replace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from bootloader_model import select_boot_bank
from devices import ADC_STEP_MV, BATTERY_MV, DRF_STEPS, Wave
from fwboard import build_id, count_insns, is_minimal
from fwstatus import decode_bthome, decode_diag
from panel import Picture, Screen
from test_battery import measured, percentage
from test_eink_busy import COUNTERS
from test_recovery import (LONGEST_JOB_MS, NORMAL_SLOTS, PERIPH_T, RESULTS, SURVIVE_MS, Unit, check,
                           finish)
from test_rtc import (CLEAN_CB, IDX, MINUTE_CB, NO_TIME, Bench, epoch, load_ids, local,
                      record)
from test_suota_fw import RunRx, make_image, st_names

TZ = 2
BLOCKED_MS = {"minute tick": 20, "display step": 70, "connection tick": 10}     # budgets
CYCLES_PER_INSN, CYCLES_PER_MS = 1.8, 16_000    # Cortex-M0 at 16 MHz, the high end
RTC_NO_ANSWER = 0xFF                    # DIAG byte 8
BLOCK_BYTES = 512
PERCENT = percentage(measured(BATTERY_MV))


@dataclass(frozen=True)
class Fault:
    name: str
    method: str = ""                    # of devices.Devices
    stuck: str | None = None            # devices.Wave
    rtc: bool = True                    # this one still answers
    sensor: bool = True


NO_RTC = Fault("RTC silent", "no_rtc", rtc=False)
NO_SENSOR = Fault("sensor silent", "no_sensor", sensor=False)
FAULTS = (NO_RTC, NO_SENSOR, Fault("both silent", "absent", rtc=False, sensor=False),
          Fault("dead bus", "dead_bus", rtc=False, sensor=False),
          Fault("BUSY stuck low", stuck="low"), Fault("BUSY stuck high", stuck="high"))


class Watch:
    """What a boot `r` with this fault does with its devices from now on."""

    def __init__(self, r, f: Fault):
        self.r, self.f = r, f
        self.dev = r.e.devices
        self.addressed: set[int] = set()        # I2C addresses the firmware tried
        for func in ("hal_i2c_write", "hal_i2c_read", "hal_i2c_write_read"):
            r.e.probe(r.e.elf.addr(func), lambda em: self.addressed.add(em.arg(0) & 0xFF))
        self.log0, self.steps0 = len(self.dev.i2c.log), len(r.panel.steps)
        self.arms0, self.posted0 = r.panel.arm_calls, r.panel.posted

    def used(self) -> tuple[bool, str]:
        """The broken part was in use: the peripherals started, both chips were addressed and only
        the good ones answered; a refresh ran, and the line did what it still can."""
        d, m, f = self.dev, self.r.panel, self.f
        answered = {a for a, kind, _ in d.i2c.log[self.log0:] if kind != "n"}
        good = {c.addr for c, ok in ((d.rtc, f.rtc), (d.sensor, f.sensor)) if ok}
        refreshes = sum(step in DRF_STEPS for _, step, _ in m.steps[self.steps0:])
        arms, wakes = m.arm_calls - self.arms0, m.posted - self.posted0
        line = (arms, wakes) == ((0 if f.stuck == "high" else refreshes),
                                 0 if f.stuck else refreshes)
        return (self.r.periph_at is not None and self.addressed == {d.rtc.addr, d.sensor.addr}
                and answered == good and refreshes > 0 and line,
                f"peripherals at {self.r.periph_at}, addressed {sorted(self.addressed)}, answers"
                f" {sorted(answered)}, {refreshes} refreshes, {arms} arms, {wakes} wake-ups")


class Clock(Bench):
    """A power-on boot with a client and a picture; the fault is there from the boot on or comes
    with break_it()."""

    def __init__(self, name: str, f: Fault, boot: bool = True):
        super().__init__(f"{name}-{f.name}".replace(" ", "-"), record(TZ, False),
                         fault=f.method if boot else "", wave=Wave(stuck=f.stuck if boot else None))
        self.f, self.dev, self.screen = f, self.e.devices, Screen(self.r)
        self.watch = Watch(self.r, f)

    def break_it(self):
        getattr(self.dev, self.f.method)()
        self.watch = Watch(self.r, self.f)

    def repair(self):
        self.dev.repair()
        if self.f.stuck:
            self.r.panel.wave.stuck = None
            self.r.panel.set_busy(True)

    def picture(self) -> Picture | str:
        return self.screen.seen()

    def idle(self) -> bool:
        """Only the timers of an idle clock run: the next minute, the end of the clean run. The
        panel is switched off."""
        return sorted(name for _, name in self.timers()) == [MINUTE_CB, CLEAN_CB] \
            and not self.screen.powered

    def blocked(self, until: int) -> dict[int, float]:
        """Run on; time -> how long the kernel was busy with what was due then, ms."""
        r, e, out = self.r, self.e, {}
        while True:
            line = r.panel.next_event()
            t = min([due for due, _, _ in r.timers.values()] + ([] if line is None else [line]))
            if t > until:
                r.run_until(until)
                return out
            us = e.now_us                       # the busy waits
            _, n = count_insns(e, lambda t=t: r.run_until(t))
            out[t] = n * CYCLES_PER_INSN / CYCLES_PER_MS + (e.now_us - us) / 1000

    def next_tick(self) -> int:
        """When the next minute tick is due; a minute from now if none is."""
        return next((t for t, name in self.timers() if name == MINUTE_CB), self.r.now + 60_000)

    def minute(self) -> tuple[int, dict[int, float]]:
        """The next minute tick with its display job: (when, blocked())."""
        t = self.next_tick()
        return t, self.blocked(t + LONGEST_JOB_MS)

    def advert(self) -> tuple[int, bytes]:
        """(when, data) of the last update of the advertisement."""
        return self.r.adv_updates[-1] if self.r.adv_updates else (0, b"")


def within(what: str, times: list[float]) -> bool:
    return 0 < max(times, default=0) <= BLOCKED_MS[what]


def scenario_life(f: Fault, boot: bool):
    name = f"{f.name}, " + ("from the boot on" if boot else "in the middle of a run")
    print(f"\n== life: {name} ==")
    b = Clock("life" if boot else "run", f, boot)
    r, dev = b.r, b.dev

    def face(rtc: bool, sensor: bool) -> Picture:
        """What the panel shows after a minute tick with these chips."""
        shown = Picture(local(dev.rtc.now(), TZ), "20.1 C", "58 %", "(^_^)")
        if not rtc:
            shown = replace(shown, time=NO_TIME)
        return shown if sensor else replace(shown, temperature="", humidity="", face="")

    def advert(adv: bytes, sensor: bool) -> bool:
        """It carries the battery, and the sensor's values only if they were measured."""
        got = decode_bthome(adv)
        return got.keys() == {"packet", "percent", "mv"} | ({"temperature", "humidity"} if sensor
                                                            else set()) \
            and got["percent"] == PERCENT \
            and abs(got["mv"] - BATTERY_MV) <= ADC_STEP_MV and (not sensor or (
                got["temperature"], got["humidity"]) == (2010, 5800))

    r.run_until(PERIPH_T + 5_000)
    first, want = b.picture(), replace(face(f.rtc or not boot, f.sensor or not boot), hint="3")
    r.run_until(PERIPH_T + SURVIVE_MS - 10)
    early = r.survived()
    r.run_until(PERIPH_T + SURVIVE_MS)
    at_25 = r.survived()
    r.run_until(r.now + LONGEST_JOB_MS)         # the full refresh at the end of the window
    if not boot:
        good = b.picture()
        known = b.utc()
        b.break_it()
    ticks, last = len(b.ticks), decode_bthome(b.advert()[1])
    t, spent = b.minute()
    ok, seen = b.watch.used()
    check(f"life: {name}: the broken part was in use", ok, seen)
    if boot:
        check("life: ... the first picture after 5 s", first == want, f"{first}")
        check("life: ... survived at the usual time",
              r.periph_at == PERIPH_T and not early and at_25,
              f"peripherals at {r.periph_at}, {r.dev.counters()[2]}")
    else:
        check("life: ... before it the picture is whole", good == replace(want, hint=""), f"{good}")
    check("life: ... the minute tick comes and the panel shows what is left",
          b.ticks[ticks:] == [t] and b.picture() == face(f.rtc, f.sensor),
          f"ticks {b.ticks[ticks:]}, {b.picture()}")
    at, adv = b.advert()
    check("life: ... the advertisement goes on with the values that are left",
          at == t + 100 and advert(adv, f.sensor)
          and decode_bthome(adv)["packet"] == last["packet"] + 1,
          f"at {at}: {decode_bthome(adv)}")
    tick, steps = spent.pop(t, 0), list(spent.values())
    check("life: ... the kernel does not wait long for the tick and the steps of its display job",
          within("minute tick", [tick]) and within("display step", steps),
          f"{tick:.1f} ms, " + " ".join(f"{ms:.1f}" for ms in steps) + " ms")
    check("life: ... no timer is left behind, the panel is off", b.idle(),
          f"{b.timers()}, powered: {b.screen.powered}")

    t = r.now
    b.connect()
    spent = b.blocked(t + 3_000)
    check("life: ... a client: three connection ticks, none of them long",
          list(spent) == [t + 1_000, t + 2_000, t + 3_000]
          and within("connection tick", list(spent.values())),
          ", ".join(f"{ms:.1f} ms at +{at - t}" for at, ms in spent.items()))
    th = struct.pack("<hB", 2010, 58)
    check("life: ... with each of them a T/RH notification, none without the sensor",
          b.notified == [(at, IDX["ENV_IDX_TH_VAL"], th) for at in spent if f.sensor],
          str([(at - t, v.hex()) for at, _, v in b.notified]))
    # present behaviour: without an answer from the RTC the last known time, 0 if there never was
    # one; without the sensor 0.00 deg C and 0 %, also after good values: the format has no
    # "invalid", so a read cannot be told from a real measurement
    utc = epoch(dev.rtc.now()) if f.rtc else 0 if boot else known
    zone = 0 if boot and not f.rtc else TZ
    want = (struct.pack("<Ib", utc, zone),
            th if f.sensor else bytes(3), b"\xff", bytes([PERCENT]))
    got = tuple(b.read(f"ENV_IDX_{v}_VAL") for v in ("TIME", "TH", "UNITS", "BATT"))
    check("life: ... it reads the clock, the measurement, the unit and the battery", got == want,
          " ".join(v.hex() for v in got))
    d = decode_diag(b.read("CTRL_IDX_DIAG_VAL"))
    refreshes = sum(s in DRF_STEPS for _, s, _ in r.panel.steps)
    ends = {"low": "cap_end", "high": "not_armed"}.get(f.stuck, "busy_end")
    waits = {k: d[k] for k in COUNTERS}
    check("life: ... and DIAG, which names the fault: RTC, how the refresh waits ended",
          d["rtc_vl"] == (RTC_NO_ANSWER if boot and not f.rtc else 0)
          and waits == {**dict.fromkeys(waits, 0), ends: refreshes}
          and abs(d["batt_mv"] - BATTERY_MV) <= ADC_STEP_MV and d["mode_name"] == "normal"
          and d["crash_count"] == 0 and {"periph", "survived"} <= set(d["progress_names"]),
          f"RTC {d['rtc_vl']:#x}, {waits}, {d['batt_mv']} mV, {d['progress_names']}")
    n = len(r.adv_starts)
    b.disconnect()
    starts = r.adv_starts[n:]
    check("life: ... it leaves: advertising starts again with the same values, no timer is left",
          starts == [(r.now, NORMAL_SLOTS, adv)] and b.idle(), f"{starts}, {b.timers()}")

    b.repair()
    b.minute()
    at, adv = b.advert()
    after = r.diag()
    check("life: ... repaired: all is back with the next minute tick",
          b.picture() == face(True, True) and advert(adv, True) and b.idle() and b.tick_aligned()
          and after["busy_end"] > d["busy_end"]
          and [after[k] for k in ("cap_end", "not_armed")] == [d["cap_end"], d["not_armed"]],
          f"{b.picture()}, {decode_bthome(adv)}")
    finish(b.u)


def scenario_upload(f: Fault):
    print(f"\n== upload: {f.name} ==")
    b = Clock("upload", f)
    r = b.r
    r.run_until(PERIPH_T + SURVIVE_MS + LONGEST_JOB_MS)
    tick = b.next_tick()
    r.run_until(tick - 3_000)
    b.connect()
    n, rx = len(b.screen.updates), RunRx(r)
    sts = rx.upload(make_image(16_000), block=BLOCK_BYTES)
    ok, seen = b.watch.used()
    check(f"upload: {f.name}: the broken part was in use", ok, seen)
    # the refresh as the panel got it, not the steps of the job
    updates = [(t - r.panel.wave.rise[kind], t) for t, kind, _ in b.screen.updates[n:]
               if kind == "partial"]
    start, end = updates[0] if len(updates) == 1 else (0, 0)
    during = [t for t in rx.blocks if start < t < end]
    check("upload: ... a minute tick and a refresh fall into it, blocks arrive during the refresh",
          rx.blocks[0] < tick < start < end < rx.blocks[-1] and during and b.ticks[-1] == tick
          and not b.screen.powered,
          f"blocks {rx.blocks[0]}..{rx.blocks[-1]}, tick {tick}, refresh {start}..{end}, "
          f"powered: {b.screen.powered}")
    d = select_boot_bank(rx.flash, rom_releases_dpd=False)
    check("upload: ... it completes, the image is valid and selected",
          # IMG_STARTED, then CMP_OK for each block and for IMG_END
          sts == [0x10] + [0x02] * (len(rx.blocks) + 1) and d.bank == 2
          and d.headers[2].version == "9.9.9-emu", f"{st_names(sts[-1:])}, {d}")
    check("upload: ... nothing outside our bank was written or refused",
          rx.ops() and not rx.outside_window() and not rx.protected_intact() and not rx.refused(),
          f"{len(rx.ops())} operations, {rx.protected_intact()}, refused {rx.refused()}")
    uploaded, n = bytes(rx.flash.data), len(rx.ops())
    rx.mem_dev(0xFD000000)                      # REBOOT: at the disconnect
    before = list(r.e.resets)
    with r.e.reset_expected():
        b.disconnect()
    check("upload: ... the client leaves: a reset, with the flash awake",
          not before and [dpd for _, dpd in r.e.dpd_at_reset] == [False], f"{r.e.dpd_at_reset}")
    ops = rx.ops()[n:]
    check("upload: ... which, with the request for it, left the flash as it was after the upload",
          not ops and bytes(rx.flash.data) == uploaded, f"{len(ops)} operations {ops[:2]}")


def scenario_rollback(f: Fault):
    print(f"\n== rollback: {f.name} ==")
    b = Clock("rollback", f)
    r = b.r
    r.run_until(PERIPH_T + 5_000)
    b.connect()
    ok, seen = b.watch.used()
    check(f"rollback: {f.name}: the broken part was in use", ok, seen)
    t, rc = r.now, b.write("CTRL_IDX_CMD_VAL", b"ROLLBACK")
    with r.e.reset_expected():
        r.run_until(t + 2_000)
    d = b.u.dev.next_bank(rom_releases_dpd=False)
    check("rollback: ... the command is accepted, a reset 0.5 s later, the other firmware is next",
          rc == 0 and r.e.resets and r.now == t + 500 and d.bank == 1
          and [dpd for _, dpd in r.e.dpd_at_reset] == [False],
          f"rc {rc:#x}, reset {r.now - t} ms later, {d}")
    finish(b.u)


def scenario_cycles(f: Fault):
    print(f"\n== cycles: {f.name} ==")
    u = Unit(f"cycles-{f.name}".replace(" ", "-"), f.method, Wave(stuck=f.stuck))
    used, hints = [], []
    for _ in range(3):
        r = u.boot()
        watch, screen = Watch(r, f), Screen(r)
        r.run_until(PERIPH_T + 1_990)           # 12 s: too early for the survived mark
        used.append(watch.used())
        pic = screen.seen()
        hints.append(pic.hint if isinstance(pic, Picture) else pic)
    check(f"cycles: {f.name}: the broken part was in use in each of three boots of 12 s",
          all(ok for ok, _ in used), used[-1][1])
    check("cycles: ... the digit on the panel counts them down", hints == ["3", "2", "1"],
          str(hints))
    marks = u.dev.counters()[2]                 # x: an attempt that did not survive
    r = u.boot()
    check("cycles: ... none survived, the next power-on brings the other firmware back",
          marks == "xxx" and r.reset_at_boot and u.dev.next_bank(rom_releases_dpd=False).bank == 1,
          f"{marks}, {u.dev.next_bank(rom_releases_dpd=False)}")
    finish(u)


def scenario_minimal():
    print("\n== MINIMAL: no device is touched, from the reset on ==")
    u = Unit("minimal", "dead_bus")
    r = u.boot()
    r.run_until(60_000)
    r.connect()
    r.run_until(120_000)
    r.disconnect()
    # its early boot sets up the pins of the flash only, so nothing is allowed there either
    access = r.early_access + r.periph_access
    check("MINIMAL: dead bus: survived, a client comes and goes, no access to I2C, ADC or panel",
          r.survived() and not access, f"{r.dev.counters()[2]}, {access[:3]}")


def main():
    print(f"build under test: {build_id()}")
    if is_minimal():
        scenario_minimal()
    else:
        load_ids()
        for f in FAULTS:
            scenario_life(f, boot=True)
        for f in (NO_RTC, NO_SENSOR):
            scenario_life(f, boot=False)
        for f in FAULTS:
            scenario_upload(f)
            scenario_rollback(f)
            scenario_cycles(f)
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
