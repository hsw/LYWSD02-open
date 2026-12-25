# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""An ordinary day of the clock: the right time and values every minute, for hours.

The boot harness is test_recovery.py's, the client is test_rtc.py's, the picture is panel.Screen's
(panel type WF). Temperature, humidity and battery change after every measurement, so a value
that is old, or read too early, is noticed. What the clock must say is computed here from the RTC
and from what the sensor and the battery were set to, by the rules in docs/behaviour.md and
docs/eink-controller.md, not by the firmware's own functions.

  day      4 h 30 min without a client, over midnight in the time zone and in UTC. After every
           minute the picture has the time and the values of this minute's measurement, by one
           update: full at :00 and :30, else partial, and one full when the boot guard's window
           ends. The advertisement gets the same values once a minute, with the next packet id (8
           bits: it starts again after 256 measurements). Nothing piles up: timers, jobs, messages,
           crashes; DIAG counts the refreshes that the panel saw. The RTC is slower than the
           kernel timers here, so the minute must be aligned to it again and again;
  client   a client reads the values, sets the time, the time zone and the unit, stays for some
           minutes and leaves. The panel follows each write at once, the minute tick follows the
           RTC, new values are advertised after the disconnect and not before. A time that is set
           one second before a full minute;
  missed   the sensor or the RTC misses a minute: no values, or "--:--", and all is right again in
           the next one. Present behaviour: an RTC that misses only the read of the minute tick is
           not noticed, the measurement 100 ms later reads it again; but a full refresh that was
           due with this tick is lost, and the next one comes half an hour later.

Meant for images without BATT_PCT=1. On a MINIMAL image (no clock) the test passes with 0 checks.

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_day.py
"""
from __future__ import annotations

import datetime as dt
import math
import os
import random
import struct
import sys
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from fwboard import build_id, is_minimal
from fwstatus import decode_bthome, decode_diag
from i2cmodel import I2cSlave
from panel import Picture, Screen
from test_battery import LOW_MV, SAMPLES, measured, percentage
from test_eink_busy import COUNTERS
from test_recovery import LONGEST_JOB_MS, PERIPH_T, RESULTS, SURVIVE_MS, check, finish
from test_rtc import MINUTE_CB, NO_TIME, Bench, epoch, load_ids, local, record

TZ = 2
# The minute tick is set to 50 ms after a full minute, from the whole seconds of the RTC. So it
# comes 50 ms later each time, until it finds second 1.
TICK_LATE_MS = 1_050
SLOW_PPM = 300                          # ticks that do not follow the RTC are 5 s off after a night
RESULT_MS = 100                         # from the tick to the result of the measurement
TENTH = Decimal("0.1")


@dataclass(frozen=True)
class Air:
    """What the next measurement finds."""
    t: int                              # 0.01 deg C
    rh: int                             # 0.01 %
    mv: int                             # battery


def temperature(centi: int, fahrenheit: bool) -> str:
    """On the panel: 0.1 deg C, rounded; deg F from this value, cut off after the tenth."""
    c = (Decimal(centi) / 100).quantize(TENTH, ROUND_HALF_UP) + 0     # + 0: no "-0.0"
    if fahrenheit:
        return f"{(c * 9 / 5 + 32).quantize(TENTH, ROUND_DOWN)} F"
    return "L" if c < Decimal("-9.9") else f"{c} C"


def percent(rh: int) -> int:
    return int((Decimal(rh) / 100).quantize(Decimal(1), ROUND_HALF_UP))


@dataclass
class Minute:
    """What the clock did from one full minute of the RTC on, until its display job was over."""
    utc: dt.datetime                    # in this minute
    ticks: list[int]                    # ms after the minute
    seen: Picture | str
    want: Picture
    updates: list[str]                  # of the panel: "partial", "full"
    adverts: list[tuple[int, dict[str, int]]]       # (ms after the minute, values)
    want_advert: dict[str, int]

    def kind(self) -> str:
        return "partial" if self.utc.minute % 30 else "full"


class Day(Bench):
    """A power-on boot with a changing room and a weaker battery every minute."""

    def __init__(self, name: str, start: dt.datetime, slow_ppm: int = 0):
        """slow_ppm: the RTC is so much slower than the clock of the kernel timers."""
        super().__init__(f"day-{name}", record(TZ, False), start=start)
        self.dev, self.screen = self.e.devices, Screen(self.r)
        self.rate = 1 - slow_ppm / 1e6
        self.rtc.clock = lambda: self.r.now * self.rate
        self.rnd = random.Random(name)
        self.tz, self.fahrenheit, self.ble = TZ, False, False
        self.measured: list[Air] = []
        self.shown = 0                  # updates of the panel looked at so far
        self.change()

    def change(self):
        """Other values for the next measurement, all of them different on the panel too."""
        old = self.measured[-1] if self.measured else Air(0, 0, 0)
        new = old
        while temperature(new.t, False) == temperature(old.t, False) \
                or percent(new.rh) == percent(old.rh) or measured(new.mv) == measured(old.mv):
            new = Air(self.rnd.randint(-1_100, 4_300), self.rnd.randint(0, 10_000),
                      2_980 - 2 * len(self.measured) + self.rnd.randint(-30, 30))
        self.air = new
        self.dev.sensor.temp_c, self.dev.sensor.rh = new.t / 100, new.rh / 100
        self.dev.battery_mv = new.mv

    def want_picture(self) -> Picture:
        """What the panel must show now: the time of the RTC and the last measurement."""
        air, rh = self.measured[-1], percent(self.measured[-1].rh)
        # the humidity has two digits; the face goes by the whole percent
        good = 1_900 <= air.t < 2_710 and 20 <= rh < 86
        last = [measured(a.mv) for a in self.measured[-SAMPLES:]]
        low = len(last) == SAMPLES and sum(last) // SAMPLES <= LOW_MV
        return Picture(local(self.rtc.now(), self.tz), temperature(air.t, self.fahrenheit),
                       f"{min(rh, 99)} %", "(^_^)" if good else "(-^-)", "low" if low else "",
                       ble=self.ble)

    def want_advert(self) -> dict[str, int]:
        """What the advertisement must have now."""
        air = self.measured[-1]
        mv = measured(air.mv)
        return {"packet": len(self.measured) % 256, "percent": percentage(mv),
                "temperature": air.t, "humidity": air.rh, "mv": mv}

    def new_updates(self) -> list[str]:
        """The updates of the panel since the last call."""
        kinds = [kind for _, kind, _ in self.screen.updates[self.shown:]]
        self.shown += len(kinds)
        return kinds

    def start(self) -> tuple[Picture | str, Picture]:
        """The first measurement and the end of the boot guard's window; what the panel shows
        in it, and what it must show."""
        self.r.run_until(PERIPH_T + 5_000)
        self.measured.append(self.air)
        self.change()
        first = self.screen.seen(), replace(self.want_picture(), hint="3")
        self.r.run_until(PERIPH_T + SURVIVE_MS + LONGEST_JOB_MS)
        return first

    def next_minute(self) -> int:
        """When the next full minute of the RTC begins, ms since the reset."""
        now = self.rtc.now()
        return self.r.now + math.ceil((60 - now.second - now.microsecond / 1e6) * 1_000 / self.rate)

    def minute(self, chip: I2cSlave | None = None, begin: int = 0, end: int = 0) -> Minute:
        """Run over the next full minute and its display job. chip: it does not answer from
        `begin` to `end`, in ms after the tick."""
        r = self.r
        at, ticks, adverts = self.next_minute(), len(self.ticks), len(r.adv_updates)
        if chip:
            tick = r.now + self.tick_ms()
            r.run_until(tick + begin)
            chip.refuse = True
            r.run_until(tick + end)
            chip.refuse = False
        r.run_until(at + LONGEST_JOB_MS)
        self.measured.append(self.air)
        self.change()
        return Minute(self.rtc.now(), [t - at for t in self.ticks[ticks:]], self.screen.seen(),
                      self.want_picture(), self.new_updates(),
                      [(t - at, decode_bthome(adv)) for t, adv in r.adv_updates[adverts:]],
                      self.want_advert())

    def gatt(self) -> tuple[bytes, ...]:
        """Time, T/RH, unit and battery as a client reads them."""
        return tuple(self.read(f"ENV_IDX_{v}_VAL") for v in ("TIME", "TH", "UNITS", "BATT"))

    def want_gatt(self) -> tuple[bytes, ...]:
        air = self.measured[-1]
        return (struct.pack("<Ib", epoch(self.rtc.now()), self.tz),
                struct.pack("<hB", air.t, percent(air.rh)),
                b"\x01" if self.fahrenheit else b"\xff", bytes([percentage(measured(air.mv))]))

    def follows(self, name: str):
        """A write just now: the panel shows the change after one update."""
        self.r.run_until(self.r.now + 5_000)
        kinds, seen = self.new_updates(), self.screen.seen()
        check(name, kinds == ["partial"] and seen == self.want_picture() and self.tick_aligned(),
              f"{kinds}, {seen}, tick in {self.tick_ms()} ms")

    def left_over(self) -> dict[str, object]:
        """What still runs or waits, but the minute timer; nothing in an idle clock."""
        r, timers = self.r, [name for _, name in self.timers()]
        flags = {n: self.e.u8(self.e.elf.addr(n)) for n in ("eink_busy", "eink_pending",
                                                            "eink_wake_armed", "meas_pending")}
        out = {"minute timers": timers.count(MINUTE_CB) - 1, "BUSY events": r.panel.events,
               "basic messages": r.panel.queue, "advertising": r.stop_pending or r.refused,
               "other timers": [name for name in timers if name != MINUTE_CB],
               "panel power": self.screen.powered, **flags}
        return {k: v for k, v in out.items() if v}


def wrong(minutes: list[Minute], what) -> str:
    """The first minutes for which what(minute) says something: what is wrong."""
    bad = [f"{m.utc:%H:%M} UTC: {text}" for m in minutes if (text := what(m))]
    return f"{len(bad)} minutes, " + "; ".join(bad[:3]) if bad else ""


def picture_wrong(m: Minute) -> str:
    return "" if m.seen == m.want else f"{m.seen}, not {m.want}"


def updates_wrong(m: Minute) -> str:
    on_time = len(m.ticks) == 1 and 0 <= m.ticks[0] <= TICK_LATE_MS
    return "" if on_time and m.updates == [m.kind()] else f"ticks {m.ticks}, {m.updates}"


def advert_wrong(m: Minute) -> str:
    """One new advertisement, with the result of the measurement."""
    want = [(t + RESULT_MS, m.want_advert) for t in m.ticks]
    return "" if m.adverts == want else f"{m.adverts}, not {want}"


def scenario_day():
    print("\n== day: 4 h 30 min over midnight, without a client ==")
    d = Day("night", dt.datetime(2026, 12, 31, 21, 12, 20), SLOW_PPM)
    r = d.r
    seen, want = d.start()
    check("day: the first picture, with the digit of the boot guard", seen == want, str(seen))
    kinds, seen = d.new_updates(), d.screen.seen()
    check("day: ... which goes with one full refresh at the end of the window",
          kinds == ["partial", "full"] and seen == d.want_picture(), f"{kinds}, {seen}")
    minutes, left = [], {}
    for n in range(1, 271):
        minutes.append(d.minute())
        if n in (60, 270):
            left[n] = d.left_over()
    first, last = minutes[0], minutes[-1]
    span = f"{first.want.time} to {last.want.time}"
    bad = wrong(minutes, picture_wrong)
    check(f"day: {span}, {len(minutes)} minutes: the picture has the time and the values of each",
          not bad, bad or f"{last.seen}")
    faces = {(m.want.face, m.want.battery) for m in minutes}
    check("day: ... over midnight here and in UTC; both faces, with and without the battery sign",
          len(faces) == 4 and first.want.time.startswith("23:")
          and (first.utc.day, last.utc.day) == (31, 1), f"{sorted(faces)}")
    bad = wrong(minutes, updates_wrong)
    late = [t for m in minutes for t in m.ticks]
    full = [m.want.time for m in minutes if m.updates == ["full"]]
    check("day: one tick and one update a minute, full at :00 and :30, else partial", not bad,
          bad or f"full at {', '.join(full)}; {min(late)} to {max(late)} ms after the minute")
    bad = wrong(minutes, advert_wrong)
    ids = [v["packet"] for m in minutes for _, v in m.adverts]
    check("day: one new advertisement a minute, with the values of this minute and the next "
          "packet id", not bad, bad)
    check("day: ... which goes on with 0 after 255", ids == [i % 256 for i in range(2, 272)],
          f"{ids[:1]} .. {ids[-1:]}")

    check("day: nothing left over after the first hour, nor after the last",
          left == {60: {}, 270: {}}, str(left))
    allocated, sent = r.messages()
    check("day: every message that was allocated was sent", allocated == sent > 270,
          f"{allocated} allocated, {sent} sent")
    diag = decode_diag(d.read("CTRL_IDX_DIAG_VAL"))
    refreshes = sum(2 if kind == "full" else 1 for _, kind, _ in d.screen.updates)
    waits = {k: diag[k] for k in COUNTERS}
    check("day: DIAG counts the refreshes that the panel saw, each ended by BUSY",
          waits == {"busy_end": refreshes, "cap_end": 0, "not_armed": 0} and refreshes > 270,
          f"{waits}, {refreshes} seen")
    crashes, refused, names = diag["crash_count"], diag["refused"], diag["rc_flag_names"]
    check("day: ... and no crash, no refused flash access",
          crashes == refused == 0 and diag["mode_name"] == "normal" and "clean" in names,
          f"{crashes}, {refused}, {names}")
    finish(d.u)


def scenario_client():
    print("\n== client: it reads the values, sets the clock and leaves ==")
    d = Day("client", dt.datetime(2026, 12, 24, 12, 41, 20))
    r = d.r
    d.start()
    before = [d.minute() for _ in range(3)]
    r.run_until(r.now + 6_000)                  # second 15
    starts, updates = len(r.adv_starts), len(r.adv_updates)
    d.new_updates()
    d.connect()
    d.ble = True
    got = d.gatt()
    check("client: it reads the time, the last measurement, the unit and the battery",
          got == d.want_gatt(), " ".join(v.hex() for v in got))
    r.run_until(r.now + 5_000)
    check("client: ... the connection alone does not update the panel", not d.new_updates())

    new = dt.datetime(2027, 3, 1, 4, 27, 38)
    d.tz = -7
    rc = d.write_time(new, d.tz)
    check("client: it sets another time and time zone: the RTC has them",
          rc == 0 and d.rtc.now() == new and d.record() == record(-7, False), f"rc {rc:#x}, "
          f"{d.rtc.now()}")
    d.follows("client: ... the panel follows with one update, the minute with the RTC")
    d.fahrenheit = True
    rc = d.write_units(True)
    check("client: it sets deg F", rc == 0 and d.record() == record(-7, True), f"rc {rc:#x}")
    d.follows("client: ... the panel follows with one update")
    got = d.gatt()
    check("client: ... it reads the new time and unit; T/RH stays in deg C", got == d.want_gatt(),
          " ".join(v.hex() for v in got))

    during = []
    for _ in range(4):                          # 4:28 to 4:31
        during.append(d.minute())
        got = d.gatt()
        check(f"client: {during[-1].want.time}, still connected: it reads the new measurement",
              got == d.want_gatt(), " ".join(v.hex() for v in got))
    bad = wrong(during, picture_wrong) or wrong(during, updates_wrong)
    check("client: ... the panel has the time, the values and the sign of the connection, one "
          "update a minute, full at :30", not bad, bad or str(during[-1].seen))
    check("client: ... nothing is advertised meanwhile",
          (len(r.adv_starts), len(r.adv_updates)) == (starts, updates),
          f"{r.adv_starts[starts:]}, {r.adv_updates[updates:]}")

    d.disconnect()
    got = [(t - r.now, decode_bthome(adv)) for t, _, adv in r.adv_starts[starts:]]
    check("client: it leaves: at once the last measurement is advertised, with its packet id",
          got == [(0, d.want_advert())]
          and d.want_advert()["packet"] == before[-1].want_advert["packet"] + 4, str(got))
    r.run_until(r.now + 5_000)
    seen, kinds = d.screen.seen(), d.new_updates()
    check("client: ... the panel stays as it is until the next minute",
          seen == d.want_picture() and not kinds, f"{kinds}, {seen}")
    d.ble = False
    after = [d.minute() for _ in range(31)]     # 4:32 to 5:02
    bad = wrong(after, picture_wrong) or wrong(after, updates_wrong) or wrong(after, advert_wrong)
    check("client: ... then the sign goes, and half an hour is like any other, in deg F", not bad,
          bad or str(after[-1].seen))

    # one second before a full minute: the tick comes while the update of the write runs
    d.connect()
    d.ble = True
    rc = d.write_time(new.replace(hour=9, minute=29, second=59))
    m = d.minute()
    check("client: 09:29:59 is set: the tick for 9:30 finds the display busy; its own update "
          "follows, a full one", rc == 0 and m.updates == ["partial", "full"]
          and len(m.ticks) == 1 and 0 <= m.ticks[0] <= TICK_LATE_MS and not picture_wrong(m),
          f"rc {rc:#x}, ticks {m.ticks}, {m.updates}, {m.seen}")
    d.disconnect()
    d.ble = False
    m = d.minute()
    bad = wrong([m], picture_wrong) or wrong([m], updates_wrong) or wrong([m], advert_wrong)
    check("client: ... the next minute is an ordinary one", not bad, bad or str(m.seen))
    allocated, sent = r.messages()
    check("client: nothing is left over, every message was sent",
          not d.left_over() and allocated == sent, f"{d.left_over()}, {allocated}, {sent}")
    finish(d.u)


def scenario_missed():
    print("\n== missed: the sensor or the RTC does not answer for a moment ==")
    d = Day("missed", dt.datetime(2026, 12, 24, 12, 24, 20))
    rtc, sensor = d.rtc, d.dev.sensor
    d.start()
    d.new_updates()

    def ordinary(name: str, minutes: list[Minute]):
        bad = wrong(minutes, picture_wrong) or wrong(minutes, updates_wrong) \
            or wrong(minutes, advert_wrong)
        check(f"missed: {name}", not bad, bad or str(minutes[-1].seen))
    ordinary("before it", [d.minute()])

    # the tick sends the command to measure, the result is read 100 ms later
    for name, begin, end in (("the command to measure", -10, 0),
                             ("the read of the result", 0, 2 * RESULT_MS)):
        m = d.minute(sensor, begin, end)
        m.want = replace(m.want, temperature="", humidity="", face="")
        del m.want_advert["temperature"], m.want_advert["humidity"]
        ordinary(f"the sensor does not answer to {name}: no values on the panel and in the "
                 "advertisement", [m])
        ordinary("... the next minute has them again", [d.minute()])

    def silent(name: str, end: int, time: str | None = None):
        """The RTC does not answer from just before a tick for a full refresh on."""
        m = d.minute(rtc, -10, end)
        m.want = replace(m.want, time=time or m.want.time)
        bad = picture_wrong(m) or advert_wrong(m)
        check(f"missed: {name}", m.utc.minute % 30 == 0 and not bad, f"{m.utc:%H:%M} UTC: "
              + (bad or str(m.seen)))
        check("missed: ... the full refresh of this minute is lost (present behaviour)",
              m.updates == ["partial"] and len(m.ticks) == 1, f"{m.updates}, ticks {m.ticks}")
    silent("the RTC is silent at :30: no time, but the values", 1_000, NO_TIME)
    ordinary("... the time is back in the next minute, with a partial update", [d.minute()])
    m = d.minute(rtc, -10, 1_000)
    m.want = replace(m.want, time=NO_TIME)
    ordinary("the RTC is silent in another minute: no time, but the values", [m])
    # the measurement reads the RTC too
    ordinary("... it misses only the read of the tick: nobody sees it",
             [d.minute(), d.minute(rtc, -10, 0)])
    ordinary("... up to the full hour", [d.minute() for _ in range(25)])
    silent("the RTC misses only the read of the tick at :00: the time is right", 0)
    ordinary("... half an hour like any other, the next full refresh is at :30",
             [d.minute() for _ in range(30)])
    allocated, sent = d.r.messages()
    check("missed: nothing is left over, every message was sent",
          not d.left_over() and allocated == sent, f"{d.left_over()}, {allocated}, {sent}")
    finish(d.u)


def main():
    print(f"build under test: {build_id()}")
    if is_minimal():
        print("  (no clock in this build)")
        print("\n0/0 checks passed")
        return 0
    load_ids()
    scenario_day()
    scenario_client()
    scenario_missed()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
