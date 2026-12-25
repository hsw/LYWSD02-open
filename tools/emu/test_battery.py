# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""A weak battery: what the clock says about it, and what the boot guard does.

The boot harness is test_recovery.py's, the client is test_rtc.py's, the picture is panel.Screen's
(panel type WF). The battery is Emu.devices.battery_mv; the firmware measures it when the
peripherals start and at every minute tick. What it must say is computed here from the voltage,
by the rules in docs/behaviour.md (Measurement, Display), not by its own functions.

  curve    the voltage falls from 3.0 V to 2.0 V and rises again: DIAG, the BTHome advertisement
           and the GATT value follow at each measurement, and not before; the percentage follows
           the curve;
  sign     the battery sign: on when the average of the last six samples is 2570 mV or less,
           never before the sixth sample;
  noise    present behaviour: the sign has no hysteresis. Noise around the limit makes it come and
           go, and one low reading shows it for six minutes if the battery is at 2650 mV, but
           not at 2950 mV;
  percent  the percentage on the panel, only in an image with BATT_PCT=1: from the average, and it
           moves by 2 or more, or to 0 or 100. In other images the field stays blank;
  guard    present behaviour: the 2.4 V limit of the boot guard does not work after an ordinary
           power-on. The attempt is written after 1 s, the first measurement comes after 10 s. Only
           RESUME in the first second brings the measurement first: then the attempt is not
           written, and neither is the survived mark. After a reset that is no power-on the attempt
           is written at once.

On a MINIMAL image, which does not measure the battery, the test passes with 0 checks, but not
with --batt-pct.

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_battery.py [--batt-pct]
--batt-pct: this has to be a BATT_PCT=1 image, so that `percent` cannot be left out unnoticed.
"""
from __future__ import annotations

import os
import random
import sys
from dataclasses import dataclass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from fwboard import build_id, is_minimal
from fwstatus import decode_boot_status, decode_bthome, decode_diag
from panel import Picture, Screen
from test_recovery import LONGEST_JOB_MS, PERIPH_T, RESULTS, SURVIVE_MS, Unit, check, finish
from test_rtc import Bench, load_ids, record

CURVE = ((2000, 0), (2390, 4), (2785, 28), (3000, 100))     # mV, percent; straight in between
SAMPLES, LOW_MV = 6, 2570               # of the battery sign
HYSTERESIS = 2                          # of the percentage on the panel
ARM_MS = 1_000                          # the boot guard writes the attempt after a power-on


def measured(mv: int) -> int:
    """What a voltage is read as: two conversions of 10 bits with a full scale of 3.6 V, added
    up; whole mV. One step is 3.5 mV."""
    return 2 * round(mv * 1023.5 / 3600) * 3600 // 2047


def percentage(mv: int) -> int:
    if mv >= CURVE[-1][0]:
        return CURVE[-1][1]
    for (lo, p), (hi, q) in zip(CURVE, CURVE[1:]):
        if lo <= mv < hi:
            return p + (mv - lo) * (q - p) // (hi - lo)
    return CURVE[0][1]


@dataclass
class Row:
    """What the clock says after one measurement."""
    mv: int                             # what it must have measured
    diag: int                           # DIAG, mV
    advert: tuple[int, int]             # mV and percentage in the advertisement
    gatt: int                           # percentage, read by a client
    seen: Picture | str                 # on the panel: the sign, the percentage; or an error


class Battery(Bench):
    """A power-on boot with a battery of `mv`."""

    def __init__(self, name: str, mv: int):
        super().__init__(f"battery-{name}", record(2, False), battery_mv=mv)
        self.mv = mv
        self.rows: list[Row] = []
        self.early: list[str] = []      # values that changed before the measurement
        self.with_percent = "batt_pct" in self.r.diag()["build_names"]

    def says(self) -> tuple[int, dict[str, int], bytes]:
        """DIAG (mV) and the percentage as a client reads them, and the advertisement."""
        adv = self.r.adv_updates[-1][1] if self.r.adv_updates else b""
        diag = decode_diag(self.read("CTRL_IDX_DIAG_VAL"))
        return diag["batt_mv"], decode_bthome(adv), self.read("ENV_IDX_BATT_VAL")

    def start(self):
        """The first measurement, with the start of the peripherals."""
        self.screen = Screen(self.r)
        self.r.run_until(PERIPH_T + 5_000)
        self._note()

    def minutes(self, *voltages: int):
        """One measurement with each voltage; it changes right after the last one."""
        for mv in voltages:
            before = self.says()
            self.r.e.devices.battery_mv = self.mv = mv
            tick = self.r.now + self.tick_ms()
            self.r.run_until(tick - 10)
            if self.says() != before:
                self.early.append(f"{mv} mV: {self.says()}")
            self.r.run_until(tick + LONGEST_JOB_MS)
            self._note()

    def _note(self):
        diag, adv, gatt = self.says()
        self.rows.append(Row(measured(self.mv), diag, (adv.get("mv", -1), adv.get("percent", -1)),
                             gatt[0] if len(gatt) == 1 else -1, self.screen.seen()))

    # ---- what it has to be -------------------------------------------------------------------
    def averages(self) -> list[int]:
        """After each measurement: of the last six samples, or of all if there are fewer."""
        mv = [row.mv for row in self.rows]
        last = [mv[max(0, n - SAMPLES):n] for n in range(1, len(mv) + 1)]
        return [sum(s) // len(s) for s in last]

    def signs(self) -> str:
        """The sign after each measurement: L is on, a dot is off, ? is anything else."""
        return "".join({"": ".", "low": "L"}.get(row.seen.battery, "?")
                       if isinstance(row.seen, Picture) else "?" for row in self.rows)

    def errors(self) -> str:
        """The first picture that cannot be read, for the text of a check."""
        return next((f", measurement {n}: {row.seen}" for n, row in enumerate(self.rows, 1)
                     if isinstance(row.seen, str)), "")

    def expected_signs(self) -> str:
        return "".join("L" if n >= SAMPLES and avg <= LOW_MV else "."
                       for n, avg in enumerate(self.averages(), 1))

    def expected_shown(self) -> list[str]:
        """The percentage on the panel after each measurement."""
        if not self.with_percent:
            return [""] * len(self.rows)
        out: list[int] = []
        for avg in self.averages():
            p = percentage(avg)
            keep = out and p not in (0, 100) and abs(p - out[-1]) < HYSTERESIS
            out.append(out[-1] if keep else p)
        return [f"{p} %" for p in out]

    def shown(self) -> list[str]:
        return [row.seen.percent if isinstance(row.seen, Picture) else row.seen
                for row in self.rows]


def scenario_curve():
    print("\n== curve: from 3.0 V to 2.0 V and back ==")
    b = Battery("curve", 3_000)
    down = sorted({*range(2_000, 3_001, 50), 2_785, 2_392}, reverse=True)
    before = b.says()
    b.start()
    b.minutes(*down[1:], *down[-2::-1], 3_300)
    rows = b.rows
    check("curve: before the first measurement DIAG says 0 mV, a client reads 0 %, the "
          "advertisement says nothing", before == (0, {}, b"\0"), str(before))
    off = [f"{r.mv}: {r.diag}, {r.advert[0]}" for r in rows if not r.mv == r.diag == r.advert[0]]
    check(f"curve: DIAG and the advertisement follow at each of {len(rows)} measurements",
          not off, "; ".join(off[:4]) or f"{rows[0].diag} .. {min(r.diag for r in rows)} mV")
    check("curve: ... and nothing changes before the measurement", not b.early,
          "; ".join(b.early[:3]))
    off = [f"{r.mv}: {r.advert[1]}, {r.gatt}" for r in rows
           if not percentage(r.mv) == r.advert[1] == r.gatt]
    check("curve: the percentage in the advertisement and for a client follows the curve",
          not off, "; ".join(off[:4]))
    got = {r.diag: r.advert[1] for r in rows}
    corners = {3299: 100, 3000: 100, 2785: 28, 2391: 4, 2001: 0}      # 3300 mV is read as 3299
    check("curve: ... with its corners", corners.items() <= got.items(),
          str({mv: got.get(mv) for mv in corners}))
    half = len(down)
    check("curve: the sign comes on the way down and goes on the way up, by the average",
          b.signs() == b.expected_signs() and "L" in b.signs()[:half]
          and b.signs()[-1] == ".", b.signs() + b.errors())
    check("curve: the panel shows the " + ("percentage of the average" if b.with_percent
                                           else "field of the percentage blank"),
          b.shown() == b.expected_shown(), " ".join(p.removesuffix(" %") for p in b.shown()))
    finish(b.u)


def signs(name: str, what: str, want: str, first: int, *voltages: int):
    """The sign after each measurement is `want`, which is also what the average says."""
    b = Battery(name, first)
    b.start()
    b.minutes(*voltages)
    ok = all(row.diag == row.mv for row in b.rows)
    check(what, ok and b.signs() == want == b.expected_signs(),
          f"{b.signs()}, last average {b.averages()[-1]} mV{b.errors()}")
    finish(b.u)


def scenario_sign():
    print("\n== sign: the average of six samples, 2570 mV or less ==")
    signs("empty", "sign: an empty battery: not before the sixth sample; full again: after three",
          ".....L" + "LL....", 2_300, *[2_300] * 5, *[3_000] * 6)
    # 2570 mV is read as 2571, 2568 mV as 2567
    signs("above", "sign: one ADC step above the limit: never; one sample below it brings the "
          "average to 2570 (whole mV): on, for as long as it is one of the six",
          "......." + "LLLLLL" + "..", 2_570, *[2_570] * 6, 2_568, *[2_570] * 7)
    signs("below", "sign: one ADC step below the limit: on with the sixth sample, and it stays",
          ".....LLL", 2_568, *[2_568] * 7)


def scenario_noise():
    print("\n== noise: the sign has no hysteresis (present behaviour) ==")
    signs("dip-2650", "noise: 2650 mV, one reading of 2000 mV: the sign is on for six minutes",
          "......" + "LLLLLL" + ".", 2_650, *[2_650] * 5, 2_000, *[2_650] * 6)
    signs("dip-2950", "noise: 2950 mV, one reading of 2000 mV: no sign",
          "." * 13, 2_950, *[2_950] * 5, 2_000, *[2_950] * 6)
    b = Battery("noise", 2_570)
    b.start()
    rnd = random.Random(2570)
    b.minutes(*(LOW_MV + 1 + rnd.randint(-12, 12) for _ in range(45)))
    s = b.signs()
    changes = sum(x != y for x, y in zip(s, s[1:]))
    check("noise: 12 mV up and down around the limit: the sign follows the average each time",
          s == b.expected_signs(), s + b.errors())
    check("noise: ... and so comes and goes many times in 45 minutes", changes >= 6,
          f"{changes} changes")
    finish(b.u)


def scenario_percent():
    print("\n== percent: the percentage on the panel has a hysteresis of 2 ==")

    def shows(name: str, what: str, want: list[int], first: int, *voltages: int) -> Battery:
        b = Battery(name, first)
        b.start()
        b.minutes(*voltages)
        check(what, b.shown() == [f"{p} %" for p in want] == b.expected_shown(),
              " ".join(p.removesuffix(" %") for p in b.shown()))
        finish(b.u)
        return b

    # 2600, 2616 and 2632 mV are 16, 17 and 18 %
    b = shows("hold", "percent: 16 to 17 %: it stays, 18 %: it follows; the same on the way down",
              [16] * 6 + [16] * 6 + [16] * 2 + [18] * 4 + [18] * 6 + [18] * 4 + [16] * 2,
              2_600, *[2_600] * 5, *[2_616] * 6, *[2_632] * 6, *[2_616] * 6, *[2_600] * 6)
    check("percent: ... the advertisement and a client get the percentage of the last sample",
          [(row.advert[1], row.gatt) for row in b.rows[5::6]] == [(p, p) for p in
                                                                  (16, 17, 18, 17, 16)],
          str([(row.advert[1], row.gatt) for row in b.rows[5::6]]))
    shows("full", "percent: from 99 to 100 %, a step of 1: the end is always reached",
          [97] * 10 + [99, 100], 2_993, *[2_993] * 5, *[3_000] * 6)
    b = shows("zero", "percent: from 1 to 0 % too; one good sample does not move it",
              [3, 3] + [1] * 5 + [0] * 7, 2_300, *[2_110] * 6, *[2_000] * 6, 3_000)
    check("percent: ... but it does so in the advertisement", b.rows[-1].advert[1] == 100,
          str(b.rows[-1].advert))


def boot_status(r) -> dict:
    return decode_boot_status(r.dev.status(r.e))


def scenario_guard():
    print("\n== guard: the 2.4 V limit of the attempt (present behaviour) ==")
    b = Battery("guard", 2_300)
    r, dev = b.r, b.u.dev
    r.run_until(ARM_MS - 10)
    before = dev.counters()[2]
    r.run_until(ARM_MS)
    st = boot_status(r)
    check("guard: 2.3 V, a power-on: the attempt is written after 1 s, nothing is measured yet",
          (before, dev.counters()[2]) == ("", "x") and r.diag()["batt_mv"] == 0
          and "armed" in st["flag_names"] and "low_vbat" not in st["flag_names"],
          f"{dev.counters()[2]}, DIAG {r.diag()['batt_mv']} mV, {st['flag_names']}")
    r.run_until(PERIPH_T + SURVIVE_MS)
    st = boot_status(r)
    check("guard: ... the boot survives at the usual time, 2.3 V is measured, no low_vbat",
          dev.counters()[2] == "S" and r.diag()["batt_mv"] == measured(2_300)
          and "survived" in st["flag_names"] and "low_vbat" not in st["flag_names"],
          f"{dev.counters()[2]}, DIAG {r.diag()['batt_mv']} mV, {st['flag_names']}")
    finish(b.u)

    u = Unit("battery-cycles", battery_mv=2_300)
    for _ in range(3):
        r = u.boot()
        r.run_until(PERIPH_T + 1_990)
    marks, r = u.dev.counters()[2], u.boot()
    check("guard: ... so three short boots at 2.3 V count, and the other firmware comes back",
          marks == "xxx" and r.reset_at_boot and u.dev.next_bank(rom_releases_dpd=False).bank == 1,
          f"{marks}, {u.dev.next_bank(rom_releases_dpd=False)}")
    finish(u)

    u = Unit("battery-reset", battery_mv=2_300)
    r = u.boot()
    r.run_until(PERIPH_T + 5_000)
    u.end(r)                                    # by the watchdog, the battery is measured
    r = u.boot("wdog")
    marks, mv, names = u.dev.counters()[2], r.diag()["batt_mv"], boot_status(r)["flag_names"]
    r.run_until(PERIPH_T + SURVIVE_MS)
    end = boot_status(r)["flag_names"]
    check("guard: 2.3 V, a watchdog reset: the attempt is written at boot, before a measurement",
          (marks, mv) == ("xx", 0) and "armed" in names and not {"por", "low_vbat"} & set(names),
          f"{marks}, DIAG {mv} mV, {names}")
    check("guard: ... this boot survives at the usual time, 2.3 V is measured, no low_vbat",
          u.dev.counters()[2] == "xS" and r.diag()["batt_mv"] == measured(2_300)
          and "survived" in end and "low_vbat" not in end, f"{u.dev.counters()[2]}, {end}")
    finish(u)

    # 2400 mV is read as 2398, 2402 mV as 2402
    for mv, counted in ((2_300, False), (2_400, False), (2_402, True)):
        b = Battery(f"resume-{mv}", mv)
        r, dev = b.r, b.u.dev
        r.run_until(100)
        b.connect()
        r.run_until(200)
        rc = b.write("CTRL_IDX_CMD_VAL", b"RESUME")
        r.run_until(ARM_MS - 10)
        first = r.periph_at, r.diag()["batt_mv"], dev.counters()[2]
        r.run_until(ARM_MS)
        marks, names = dev.counters()[2], boot_status(r)["flag_names"]
        r.run_until(60_000)
        end = dev.counters()[2], boot_status(r)["flag_names"]
        check(f"guard: RESUME after 0.2 s, read as {measured(mv)} mV: measured before the attempt",
              rc == 0 and first == (210, measured(mv), ""), f"rc {rc}, {first}")
        check("guard: ... " + ("written, and the boot survives" if counted else
                               "not written, low_vbat is set; after a minute no survived mark"),
              (marks, end[0]) == (("x", "S") if counted else ("", ""))
              and all(("armed" in f, "low_vbat" in f) == (counted, not counted)
                      for f in (names, end[1])) and ("survived" in end[1]) == counted,
              f"{marks!r}, {names}; after 60 s {end[0]!r}, {end[1]}")
        finish(b.u)


def main():
    print(f"build under test: {build_id()}")
    if is_minimal():
        print("  (no battery code in this build)")
        if "--batt-pct" in sys.argv:
            print("  FAIL: this is no BATT_PCT=1 image")
            return 1
        print("\n0/0 checks passed")
        return 0
    load_ids()
    scenario_curve()
    scenario_sign()
    scenario_noise()
    with_percent = "batt_pct" in Unit("battery-image").boot().diag()["build_names"]
    if "--batt-pct" in sys.argv:
        check("percent: this is a BATT_PCT=1 image", with_percent)
    if with_percent:
        scenario_percent()
    else:
        print("\n(percent skipped: not a BATT_PCT=1 image)")
    scenario_guard()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
