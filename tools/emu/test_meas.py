# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""SHTC3 measurement without a busy wait, overlapped with the e-ink power-up (FULL).

The boot harness is test_recovery.py's (kernel-timer model, the real
app_main_periph_init after the recovery window, the real minute tick and display jobs).
On top, the I2C master model with an SHTC3 whose result is ready only 12.1 ms after the
measure command (i2cmodel.Shtc3 with a clock = the kernel-timer time); a read before
that returns 0xFF bytes, which the driver rejects (CRC), so a too-early read shows up as
th_valid = false and as a "read, not ready" entry in the sensor log. Every measure
command gets a new temperature/humidity, so stale values are visible.

One ordered event log holds the sensor's commands and reads and every eink_job_step()
call (with the job's step and the frame it is about to send).

Checks:
  overlap  boot and ~4 minute ticks: the measure command goes out before the job's PON
           step, the result is read in the job's step 1 (100 ms later, never early),
           the sensor is put to sleep, rd holds exactly the values of the latest
           command, and the frame sent in step 1 differs from the one rendered at PON
           when the values changed (the boot frame renders the first values, not "--");
  timer    the display is not driven (eink_ok = 0): the minute tick ends the measurement
           with a 20 ms kernel timer instead; ready, sleep, fresh values;
  absent   no SHTC3 on the bus: th_valid false after every tick, jobs still run to the
           end, no timer left behind.

On a MINIMAL image (no sensor code) the test passes with 0 checks.

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_meas.py [-v]
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from emu_core import dwarf_lookup
from fwboard import build_id, is_minimal, our_elf
from i2cmodel import DwI2c, Shtc3
from test_recovery import RESULTS, Unit, check, finish

VERBOSE = "-v" in sys.argv

CMD_MEAS, CMD_SLEEP = 0x7866, 0xB098
RUN_MS = 4 * 60_000 + 15_000
T_PON = 100
MEAS_TIMER_MS = 20


class Bench:
    def __init__(self, name: str, sensor: bool = True, **flash):
        self.u = Unit(name, **flash)
        r = self.r = self.u.boot()
        e = self.e = r.e
        elf = e.elf
        # ("cmd", t, command, (temp, rh)) / ("read", t, ready) / ("step", t, step, frame, rd)
        self.log: list[tuple] = []
        self.values: list[tuple[float, float]] = []
        self.sht = None
        if sensor:
            sht = self.sht = Shtc3(clock=lambda: float(r.now))
            orig_write = sht.write
            orig_read = sht.read

            def write(b, first):
                n = len(sht.commands)
                orig_write(b, first)
                if len(sht.commands) > n:
                    c = sht.commands[-1]
                    self.log.append(("cmd", r.now, c, (sht.temp_c, sht.rh)))
                    if c == CMD_SLEEP:
                        self.next_value()

            def read():
                first = sht.first_read
                ready = sht.ready_at is None or r.now >= sht.ready_at
                if first:
                    self.log.append(("read", r.now, ready))
                return orig_read()
            sht.write, sht.read = write, read
            self.next_value()
            e.attach_i2c(DwI2c(sht, status_stop=False))
        else:
            e.attach_i2c(DwI2c(status_stop=False))

        s, _ = dwarf_lookup(elf.path, ("eink.c",), structs=("eink_job_t",))
        job = s["eink_job_t"]
        # DISP_JOB: eink_job, or tjob.base (offset 0) in the EINK_TEST image
        self.job = elf.addr("eink_job") if elf.has("eink_job") else elf.addr("tjob")
        self.off_step, self.off_full = job["step"][0], job["full"][0]
        self.off_frame = job["frame"][0]
        self.frame_len = job["full"][0] - self.off_frame   # uint8_t frame[EINK_FRAME_BYTES]
        s, _ = dwarf_lookup(elf.path, ("app_main.c",), structs=("app_readings_t",))
        self.rdt = s["app_readings_t"]
        self.rd = elf.addr("rd")

        def step_probe(em):
            j = em.arg(0)
            if j == self.job:
                self.log.append(("step", r.now, em.u8(j + self.off_step),
                                 em.read(j + self.off_frame, self.frame_len), self.readings()))
        e.probe(elf.addr("eink_job_step"), step_probe)

    def next_value(self):
        """The next measurement reads a different temperature / humidity."""
        k = len(self.values)
        v = (19.0 + 0.7 * k, 40.0 + 1.3 * k)
        self.values.append(v)
        self.sht.temp_c, self.sht.rh = v

    def readings(self) -> tuple[bool, int, int]:
        e, t = self.e, self.rdt
        tc = e.u16(self.rd + t["t_centi_c"][0])
        return (bool(e.u8(self.rd + t["th_valid"][0])), tc - 0x10000 if tc >= 0x8000 else tc,
                e.u16(self.rd + t["rh_centi"][0]))

    def meas(self) -> list[tuple[int, int]]:
        """(index in log, t) of every measure command."""
        return [(i, x[1]) for i, x in enumerate(self.log) if x[0] == "cmd" and x[2] == CMD_MEAS]


def centi(v: float) -> int:
    return int(v * 100 + (0.5 if v >= 0 else -0.5))


def scenario_overlap():
    print("\n== overlap: the result is read in the display job's step 1 ==")
    b = Bench("meas-overlap")
    r, e = b.r, b.e
    r.run_until(RUN_MS)
    log = b.log
    ms = b.meas()
    check("overlap: measured at boot and every minute (>= 5 measurements)", len(ms) >= 5,
          f"{len(ms)} measure commands")
    ok_order, ok_read, ok_sleep, ok_frame, ok_vals = True, True, True, True, True
    detail: list[str] = []
    for n, (i, t) in enumerate(ms):
        rest = log[i + 1:]
        # the next steps: 0 (PON) at the same time, then the read, then step 1
        s0 = next((k for k, x in enumerate(rest) if x[0] == "step"), None)
        rd_k = next((k for k, x in enumerate(rest) if x[0] == "read"), None)
        s1 = next((k for k, x in enumerate(rest) if x[0] == "step" and x[2] == 1), None)
        if s0 is None or rest[s0][2] != 0 or rest[s0][1] != t:
            ok_order = False
            detail.append(f"#{n}: no PON step right after the command at {t}")
            continue
        if rd_k is None or s1 is None or not (s0 < rd_k < s1):
            ok_order = False
            detail.append(f"#{n}: read not between PON and step 1")
            continue
        read = rest[rd_k]
        if not read[2] or read[1] != t + T_PON or rest[s1][1] != t + T_PON:
            ok_read = False
            detail.append(f"#{n}: read at {read[1]} ready={read[2]}, step 1 at {rest[s1][1]}")
        slp = next((x for x in rest[rd_k:] if x[0] == "cmd"), None)
        if slp is None or slp[2] != CMD_SLEEP or slp[1] != read[1]:
            ok_sleep = False
            detail.append(f"#{n}: no sleep command after the read")
        want = log[i][3]
        got = rest[s1][4]                       # rd as eink_job_step(step 1) starts
        if got != (True, centi(want[0]), centi(want[1])):
            ok_vals = False
            detail.append(f"#{n}: rd {got} != {want}")
        if rest[s1][3] == rest[s0][3]:
            ok_frame = False
            detail.append(f"#{n}: step-1 frame equals the PON frame")
    check("overlap: command, then PON at the same tick, then the read, then step 1", ok_order,
          "; ".join(detail[:3]))
    check(f"overlap: the result is read once, {T_PON} ms after the command (ready, never early)",
          ok_read and not any(x[0] == "read" and not x[2] for x in log), "; ".join(detail[:3]))
    check("overlap: the sensor is put to sleep right after each read", ok_sleep,
          "; ".join(detail[:3]))
    check("overlap: rd = exactly the values of the latest command, at step 1", ok_vals,
          "; ".join(detail[:3]))
    check("overlap: the frame sent in step 1 is re-rendered with the new values", ok_frame,
          "; ".join(detail[:3]))
    left = [h for h, (_, _, cb) in r.timers.items() if cb == e.elf.addr("meas_timer_cb")] \
        if e.elf.has("meas_timer_cb") else []
    check("overlap: no measurement timer used or left behind",
          not left and e.u8(e.elf.addr("meas_pending")) == 0, f"timers {left}")
    if VERBOSE:
        for x in log:
            print("      " + (f"step {x[2]} @{x[1]}" if x[0] == "step" else str(x[:3])))
    finish(b.u)


def scenario_timer():
    print("\n== timer: display not driven, a 20 ms timer ends the measurement ==")
    b = Bench("meas-timer")
    r, e = b.r, b.e
    # run to the end of the recovery window (periph init), then stop driving the panel
    while e.u8(e.elf.addr("periph_ready")) == 0 and r.timers:
        r.run_until(min(d for d, _, _ in r.timers.values()))
    e.w8(e.elf.addr("eink_ok"), 0)
    r.run_until(r.now + 5_000)           # the boot job ends
    n0 = len(b.log)
    r.run_until(r.now + 2 * 60_000 + 1_000)
    log = b.log[n0:]
    ms = [(i, x[1], x[3]) for i, x in enumerate(log) if x[0] == "cmd" and x[2] == CMD_MEAS]
    reads = [x for x in log if x[0] == "read"]
    steps = [x for x in log if x[0] == "step"]
    check("timer: two minute ticks measured, no display step", len(ms) == 2 and not steps,
          f"{len(ms)} commands, {len(steps)} steps")
    check(f"timer: each result read once, {MEAS_TIMER_MS} ms after the command, ready",
          len(reads) == len(ms) and all(rd[2] and rd[1] == t + MEAS_TIMER_MS
                                        for rd, (_, t, _) in zip(reads, ms)),
          str([(rd[1], rd[2]) for rd in reads]))
    sleeps = [x for x in log if x[0] == "cmd" and x[2] == CMD_SLEEP]
    check("timer: the sensor sleeps after each read", len(sleeps) == len(ms),
          f"{len(sleeps)} sleep commands")
    want = ms[-1][2] if ms else (0, 0)
    check("timer: rd = the values of the latest command",
          b.readings() == (True, centi(want[0]), centi(want[1])), f"{b.readings()} vs {want}")
    check("timer: no measurement pending or timer left",
          e.u8(e.elf.addr("meas_pending")) == 0
          and not [h for h, (_, _, cb) in r.timers.items()
                   if cb == e.elf.addr("meas_timer_cb")], "")
    finish(b.u)


def scenario_absent():
    print("\n== absent: no SHTC3 on the bus ==")
    b = Bench("meas-absent", sensor=False)
    r, e = b.r, b.e
    r.run_until(2 * 60_000 + 15_000)
    steps = [x for x in b.log if x[0] == "step"]
    ends = [x for x in steps if x[2] in (3, 6)]
    check("absent: th_valid false, display jobs still run to the end",
          not b.readings()[0] and len(ends) >= 2 and e.u8(e.elf.addr("eink_busy")) == 0,
          f"rd {b.readings()} job ends {len(ends)}")
    check("absent: no measurement pending or timer left", e.u8(e.elf.addr("meas_pending")) == 0
          and not [h for h, (_, _, cb) in r.timers.items()
                   if cb == e.elf.addr("meas_timer_cb")], "")
    finish(b.u)


def main():
    print(f"build under test: {build_id()}")
    if is_minimal() or not our_elf().has("shtc3_start"):
        print("  (no sensor code / no split measurement in this build)")
        print("\n0/0 checks passed")
        return 0
    scenario_overlap()
    scenario_timer()
    scenario_absent()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
