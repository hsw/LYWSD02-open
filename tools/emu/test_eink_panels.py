# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The whole firmware on a clock of each panel type (FULL): hardware record, boot, first
refresh, sleep and wake, minute updates, lost jobs. Types 0 WF, 1 LN, 2 W2, 3 W3, 6 A1.

test_eink_diff.py proves the driver's bus words against stock; this suite proves what the
application does with the driver. The boot harness is test_meas.py's (test_recovery.py's
kernel-timer model, the real app_main_periph_init, minute tick and display jobs, an SHTC3
with new values at every measurement, so every minute shows another frame), with an RTC that
answers but holds no valid time (test_rtc.py tests the RTC). On top:

  * the hardware record of the emulated flash names the panel type;
  * P0_7 (BUSY) reads high = idle unless a scenario pulls it low;
  * before every timer callback the chip "wakes up": the GPIO registers go back to their
    reset state, as the peripheral domain loses them in extended sleep, then the real
    periph_init() runs. Until it opens the pad latch the panel sees none of this, so it is not
    part of the trace. At that moment every panel pin must have the mode and level it had, and
    nothing may touch the pins after it.

Every update is captured from its eink_job_start() to the next one and compared, words,
resets and timer waits, with the driver alone (test_eink_diff.Ours, a second emulator) for
the same frame and kind of refresh. On all types but A1 each update also has to be complete by
itself, from its one reset per refresh to a power-off when the panel is no longer busy
(panel.update_faults()).

On all types the pins stay driven after boot. Whenever the chip wakes up and no job runs, they must
have stock's levels (Panel.rest) and BUSY no pull, after jobs that ended, were dropped or given up;
and no pin may change its mode once the first update has started.

Scenarios:
  run      POR boot with the boot-guard hint: first update a partial on WF, W2 and W3 and a
           full on LN and A1, the full at the end of the guard window, then minute partials;
           every frame shows the values just measured (late render) and "--:--", drawn with the
           panel type's segment map; DIAG says driven, with the type;
  plain    no boot-guard hint (no valid image in the other bank): one full refresh first,
           none at the end of the window;
  busylow  W2, W3 with BUSY low: the same fixed waits, no wake-up source armed, nothing
           in DIAG's wait counters;
  request  updates requested while a job runs: coalesced into one that follows at once, a
           full one if the guard window ended meanwhile;
  timer    no free timer after the 1st, 2nd or 3rd step call of a minute update: dropped, the
           measurement still ends, the next minute's update is a full with a reset on LN and
           A1 (a partial as always on the others), then partials again, each with one reset, on
           A1 with none;
  dropped  no free timer while a full refresh is already requested: the next minute's update is
           that full, and only one;
  a1busy   A1: BUSY high 480 ms late sends the same words; BUSY stuck low ends the job after
           3 s of 50 ms retries, nothing is left running, the measurement is published, a
           request made meanwhile starts one more try and no loop; DIAG counts the two
           updates given up; once BUSY is back the next update is a full, then partials;
  refused  types 4 and 15 and a blank record: no panel pin touched, DIAG says why, the
           measurements go on (all 16 types: fw/app/test);
  checker  panel.update_faults() itself: it finds a power-off that comes too early, in each
           pass, a reset, power-on, new image, refresh or power-off that is missing, too many
           or in the wrong place, a power-off without its data byte and a word on a pin that is
           an input; and it does not print the bytes of a waveform table;
  einktest EINK_TEST images only (--einktest: nothing else): a test job is refused as not
           ready on LN and A1 and the clock face goes on; on the others it is taken.

On a MINIMAL image (no display code) the test passes with 0 checks.

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_eink_panels.py [-v] [--einktest]
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from unicorn import UC_HOOK_MEM_WRITE

from devices import Wave
from emu_core import MODE_BITS, SYS_CTRL_REG, ChipReset, dwarf_lookup
from fwboard import build_id, fcall, is_minimal, our_elf
from fwstatus import APP_DISP_DRIVEN, APP_DISP_SKIP_NOREC, APP_DISP_SKIP_TYPE
from panel import A1, LN, PANELS, Tok, decode, panel_state, update_faults
from test_boot_guard import gatt_write
from test_eink_diff import Ours, flow
from test_meas import MEAS_TIMER_MS, Bench
from test_recovery import PERIPH_T, RESULTS, SURVIVE_MS, check, finish

VERBOSE = "-v" in sys.argv

# LN, A1: the first job is a full. A1: no reset before a partial
FIRST_FULL = tuple(t for t, p in PANELS.items() if p.exact)
WINDOW_END = PERIPH_T + SURVIVE_MS  # survived mark: end of the boot-guard hint
FIRST_MINUTE = PERIPH_T + 60_000    # no time in the RTC: 60 s from the peripheral start
MINUTE = 60_000
PARTIAL, FULL = 0, 1
# all waits of an update, ms (BUSY high throughout)
LENGTH = {0: (2_700, 8_600), 1: (1_700, 3_700), 2: (2_700, 8_600), 3: (2_700, 8_600),
          6: (1_700, 3_700)}
A1_RETRY_MS, A1_GIVE_UP_MS = 50, 3_000
WAVE = Wave().rise
PAD_LATCH_EN = 0x0020               # SYS_CTRL_REG: 1 = open, the pads follow the GPIO registers


def record(ptype: int) -> bytes:
    return bytes([0xF2, ptype << 4 | 1]) + bytes(range(1, 8))


class Clock(Bench):
    def __init__(self, name: str, ptype: int, busy: str = "high", **flash):
        self.ptype = ptype
        self.pins = PANELS[ptype].pins if ptype in PANELS else PANELS[0].pins
        super().__init__(name, **{"hwcfg": record(ptype), "wave": Wave(stuck=busy), **flash})
        e, elf = self.e, self.e.elf
        e.devices.rtc.held = bytes(7)        # "--:--"; units and clock writes work
        self.panel = self.r.panel            # the BUSY line
        self.updates: list[dict] = []        # t, start (event index), state of the pins
        self.wake_errors: list[str] = []
        self.wakes = 0
        self.rest_errors: list[str] = []
        self.rests = 0                       # wake-ups with no job running, after the first one
        self.fail_eink_timer = -1            # fail the n-th e-ink timer from now (0 = next)
        self.at = 0                          # time of the last step marker
        eink_cb = elf.addr("eink_timer_cb") & ~1

        def start_probe(em):
            self.at = self.r.now
            self.updates.append({"t": self.r.now, "start": len(em.events),
                                 "state": panel_state(em, self.pins)})

        def step_marker(em):
            if em.u8(self.job + self.off_step) == 0:
                self.updates[-1]["full"] = em.u8(self.job + self.off_full)
            if self.r.now > self.at:
                e.events.append(("wait_ms", self.r.now - self.at))
                self.at = self.r.now

        def no_timer(cb):
            if cb & ~1 != eink_cb or self.fail_eink_timer < 0:
                return False
            self.fail_eink_timer -= 1
            return self.fail_eink_timer < 0
        self.r.no_timer = no_timer

        e.probe(elf.addr("eink_job_start"), start_probe)
        e.probe(elf.addr("eink_job_step"), step_marker)

    # ---- pins ---------------------------------------------------------------------------
    def pads(self) -> dict[str, tuple[bool, int]]:
        """name -> (output, level) of the panel pins, of an input (False, pull and function bits
        of its mode): (False, 0) is a plain input without a pull."""
        g = self.e.gpio
        return {n: (True, g.level(*p)) if g.is_output(*p) else (False, g.mode[p] & MODE_BITS)
                for p, n in self.pins.items()}

    def pin_events(self, start: int, end: int | None = None) -> list:
        return [ev for ev in self.e.events[start:end]
                if ev[0] in ("gpio", "mode") and (ev[1], ev[2]) in self.pins]

    def rest_fault(self) -> str:
        """The pins if they are not as they have to be after a job, else "". SDA stays at the last
        bit sent, so its level is known only after a job that went to its end."""
        want = {n: (True, int(v)) for n, v in (x.split("=") for x in PANELS[self.ptype].rest.split())}
        got = self.pads()
        if self.e.u8(self.job + self.off_step) != 0xFF or fcall(self.e, "eink_job_gave_up", self.job):
            got["SDA"] = got["SDA"][0], want["SDA"][1]
        return "" if got == {**want, "AUX": (False, 0)} else str(got)

    def sleep_and_wake(self):
        """Extended sleep: the closed latch holds the pads, the GPIO block forgets everything; the
        wake-up restores it and opens the latch: by turns the kernel's call of periph_init() and
        the BUSY interrupt, which may come first."""
        e, r = self.e, self.r
        if not e.u8(e.elf.addr("periph_ready")):
            return
        if self.updates and not self.flag("eink_busy"):
            self.rests += 1
            if fault := self.rest_fault():
                self.rest_errors.append(f"t={r.now}: {fault}")
        g, before, n = e.gpio, self.pads(), len(e.events)
        for port in g.latch:
            g.latch[port] = 0
        for pin in g.mode:
            g.mode[pin] = 0x0200
        e.regs[SYS_CTRL_REG] = e.regs.get(SYS_CTRL_REG, 0) & ~PAD_LATCH_EN
        opened: list[tuple] = []             # index in Emu.events, the pins

        def sys_ctrl(_uc, _access, _addr, _size, value, _ud):
            if value & PAD_LATCH_EN and not opened:
                opened.append((len(e.events), self.pads()))
        hook = e.uc.hook_add(UC_HOOK_MEM_WRITE, sys_ctrl, begin=SYS_CTRL_REG, end=SYS_CTRL_REG)
        fcall(e, "wake_isr" if self.wakes % 2 else "periph_init")
        e.uc.hook_del(hook)
        self.wakes += 1
        at, pads = opened[0] if opened else (len(e.events), "latch still closed")
        if pads != before or self.pin_events(at):
            self.wake_errors.append(f"t={r.now}: {before} -> {pads}, then {self.pin_events(at)[:3]}")
        del e.events[n:at]                   # hidden by the pad latch
        r.ev0 = min(r.ev0, n)

    # ---- time ---------------------------------------------------------------------------
    def run(self, t_ms: int):
        r = self.r
        while r.timers and (due := min(d for d, _, _ in r.timers.values())) <= t_ms:
            self.sleep_and_wake()
            r.run_until(due)
        r.run_until(t_ms)

    # ---- updates ------------------------------------------------------------------------
    def steps(self, k: int) -> list[tuple]:
        """The step calls of update k: (time, job->step, frame) as each one starts."""
        t0 = self.updates[k]["t"]
        t1 = self.updates[k + 1]["t"] if k + 1 < len(self.updates) else None
        out: list[tuple] = []
        for x in self.log:
            if x[0] != "step" or x[1] < t0 or (t1 is not None and x[1] > t1):
                continue
            if x[2] == 0 and out:            # the next update starts in the same callback
                break
            if x[2] == 0 or out:
                out.append((x[1], x[2], x[3]))
        return out

    def toks(self, k: int) -> list:
        u = self.updates[k]
        end = self.updates[k + 1]["start"] if k + 1 < len(self.updates) else len(self.e.events)
        return decode([u["state"]] + self.e.events[u["start"]:end], self.pins)[0]

    def flow(self, k: int) -> list[str]:
        return flow(self.toks(k), False)

    def undriven(self, k: int) -> list[str]:
        """Words and resets of update k that the panel does not get: a pin is an input."""
        return [f"{t.kind} at {t.t_us:.0f} us: {t.pins}" for t in self.toks(k)
                if t.kind in ("cmd", "data", "reset") and not PANELS[self.ptype].gets(t)]

    def kinds(self) -> list[tuple[int, int]]:
        """(time, FULL / PARTIAL) of every update: what the driver made of the request."""
        return [(u["t"], u["full"]) for u in self.updates]

    def flag(self, name: str) -> int:
        return self.e.u8(self.e.elf.addr(name))

    def timers_of(self, name: str) -> int:
        cb = self.e.elf.addr(name) & ~1
        return sum(c & ~1 == cb for _, _, c in self.r.timers.values())

    def idle(self) -> bool:
        return not (self.flag("eink_busy") or self.flag("eink_pending")
                    or self.timers_of("eink_timer_cb") or self.flag("meas_pending"))

    def done(self, end: int | None = None):
        """end: index in Emu.events, a test job after it may configure the pins again."""
        check(f"{self.u.dev.name}: panel pins as before when the pad latch opens and after it, "
              f"{self.wakes} wake-ups",
              self.wakes > 0 and not self.wake_errors, "; ".join(self.wake_errors[:2]))
        if self.updates:
            modes = [ev for ev in self.pin_events(self.updates[0]["start"], end) if ev[0] == "mode"]
            check(f"{self.u.dev.name}: between updates every pin but BUSY is driven, at stock's level, BUSY "
                  f"has no pull ({self.rests} times), and no pin changes its mode",
                  self.rests > 0 and not self.rest_errors and not modes,
                  "; ".join(self.rest_errors[:2] + [str(modes[:2])]))
        finish(self.u)


class Driver:
    """The driver alone, fed with the frames the firmware showed; its old plane follows."""

    def __init__(self, ptype: int):
        self.o = Ours(ptype)
        self.pins = PANELS[ptype].pins

    def flow(self, frame: bytes, full: int) -> list[str]:
        return flow(decode(self.o.update(bool(full), frame), self.pins)[0], False)


def item(items: list[str], i: int) -> str:
    """What item i of a flow is, without the byte: the log may be public, and the waveform
    tables on the bus are not ours to print."""
    if i >= len(items):
        return f"the end (length {len(items)})"
    n = sum(x[:2] == "C " for x in items[:i + 1])
    return {"C ": f"command number {n}", "D ": f"data of command number {n}"}.get(items[i][:2], items[i])


def busy_times(ptype: int, full: int) -> list[int]:
    """How long the panel is busy after each refresh of an update, ms."""
    if not full:
        return [WAVE["partial"]]
    return [WAVE["ln full"]] if ptype == LN else [WAVE["full1"], WAVE["full2"]]


def compare(b: Clock, name: str, want: list[tuple[int, int]]):
    """The updates are `want` [(time, kind)], each word for word the driver's."""
    kinds = b.kinds()
    show = [(t, "full" if k else "partial") for t, k in kinds]
    check(f"{name}: {len(want)} updates, at the right times and of the right kind",
          kinds == want, str(show))
    drv, bad = Driver(b.ptype), []
    for k, (t, full) in enumerate(want[:len(kinds)]):
        st = b.steps(k)
        sent = next((f for _, s, f in st if s == 1), None)
        exp = drv.flow(sent, full) if sent is not None else []
        got = b.flow(k)
        if got != exp:
            i = next((i for i, (x, y) in enumerate(zip(got, exp)) if x != y), min(len(got), len(exp)))
            bad.append(f"@{t}: item {i}: {item(got, i)}, expected {item(exp, i)}")
    check(f"{name}: words, resets and timer waits of every update as the driver alone",
          not bad, "; ".join(bad[:2]))
    loose = [f"@{u['t']}: {x}" for k, u in enumerate(b.updates) for x in b.undriven(k)]
    check(f"{name}: the panel's pins are driven in every word and reset", not loose,
          "; ".join(loose[:2]))
    if b.ptype != A1:
        faults = [f"@{t}: {x}" for k, (t, full) in enumerate(kinds)
                  for x in update_faults(b.ptype, b.toks(k), busy_times(b.ptype, full))]
        check(f"{name}: every update from its reset to its power-off, once the panel is no longer busy",
              not faults, "; ".join(faults[:2]))
    if VERBOSE:
        for k, u in enumerate(b.updates):
            print(f"      update @{u['t']}: " + " ".join(f"{s}@{t}" for t, s, _ in b.steps(k)))


def face(t_c: float, rh: float, hint: int) -> bytes:
    """The raw state of "--:--" with a comfortable temperature (deg C) and humidity, no icons;
    hint: the small digit right of the minutes, 0 = none."""
    raw = bytearray([10] * 30)
    raw[0x00:0x04] = [13] * 4                # '-'
    raw[0x04] = hint or 10
    raw[0x0F] = raw[0x10] = 1                # colon
    raw[0x09:0x0B] = divmod(int(rh + 0.5), 10)
    raw[0x19] = 1                            # '%'
    tenths = int(t_c * 10 + 0.5)
    raw[0x0B:0x0F] = 0, tenths // 100, tenths // 10 % 10, tenths % 10
    raw[0x13], raw[0x1B], raw[0x1C] = 1, 0, 1   # decimal point, degC
    raw[0x1D] = 0                            # comfortable
    return bytes(raw)


def label(ptype: int) -> str:
    return f"{ptype} {PANELS[ptype].name}"


def scenario_run(ptype: int):
    print(f"\n== type {label(ptype)}: boot with the hint, guard window, minutes ==")
    name = f"run {label(ptype)}"
    b = Clock(f"panel-{ptype}", ptype)
    r = b.r
    r.run_until(PERIPH_T - 10)
    check(f"{name}: no panel pin touched before the recovery window closes",
          not b.pin_events(0), str(b.pin_events(0)[:3]))
    b.run(PERIPH_T + 200)
    check(f"{name}: the boot-guard hint is on for the first update", b.flag("boot_screen") == 1)
    b.run(WINDOW_END - 10)
    check(f"{name}: idle before the end of the window", b.idle())
    b.run(FIRST_MINUTE + 2 * MINUTE + 10_000)
    compare(b, name, [(PERIPH_T, FULL if ptype in FIRST_FULL else PARTIAL), (WINDOW_END, FULL)]
            + [(FIRST_MINUTE + i * MINUTE, PARTIAL) for i in range(3)])
    lengths = [b.steps(k)[-1][0] - b.steps(k)[0][0] for k in range(len(b.updates))]
    check(f"{name}: the updates take {LENGTH[ptype][0]} ms (partial) and {LENGTH[ptype][1]} ms (full)",
          lengths == [LENGTH[ptype][k] for _, k in b.kinds()], str(lengths))
    # late render: the frame sent has the values measured at the start of its own update
    drv, wrong = Driver(ptype).o, []
    for k, u in enumerate(b.updates):
        values = [b.log[i][3] for i, t in b.meas() if t <= u["t"]][-1]
        if b.steps(k)[1][2] != drv.raw_render(face(*values, hint=3 if k == 0 else 0)):
            wrong.append(k)
    check(f"{name}: every frame shows --:-- and the values measured at its start, 4 measurements",
          len(b.meas()) == 4 and not wrong, f"{len(b.meas())} measurements, wrong updates {wrong}")
    frames = [b.steps(k)[-1][2] for k in range(2, len(b.updates))]
    check(f"{name}: every minute shows another frame", len(set(frames)) == 3)
    dg = r.diag()
    check(f"{name}: DIAG: display driven, panel type {ptype}",
          dg["display"] == APP_DISP_DRIVEN and dg["panel_type"] == ptype, dg["display_name"])
    waits = dg["busy_end"], dg["cap_end"], dg["not_armed"]
    check(f"{name}: DIAG counts the refresh waits on WF and LN only (BUSY high: none armed)",
          waits == (0, 0, {0: 6, LN: 5}.get(ptype, 0)) and not b.panel.arm_calls,
          f"{waits}, {b.panel.arm_calls}")
    check(f"{name}: idle at the end", b.idle())
    b.done()


def scenario_plain(ptype: int):
    print(f"\n== type {label(ptype)}: boot without the hint ==")
    name = f"plain {label(ptype)}"
    b = Clock(f"plain-{ptype}", ptype, other_valid=False)
    b.run(FIRST_MINUTE + 10_000)
    compare(b, name, [(PERIPH_T, FULL), (FIRST_MINUTE, PARTIAL)])
    b.done()


def scenario_busylow(ptype: int):
    print(f"\n== type {label(ptype)}: BUSY low has no effect ==")
    name = f"busylow {label(ptype)}"
    b = Clock(f"busylow-{ptype}", ptype, busy="low")
    b.run(FIRST_MINUTE + 10_000)
    compare(b, name, [(PERIPH_T, PARTIAL), (WINDOW_END, FULL), (FIRST_MINUTE, PARTIAL)])
    dg = b.r.diag()
    check(f"{name}: no wake-up source armed, DIAG counters 0",
          not b.panel.arm_calls and dg["busy_end"] == dg["cap_end"] == dg["not_armed"] == 0,
          f"{b.panel.arm_calls} {dg['busy_end']} {dg['cap_end']} {dg['not_armed']}")
    b.done()


def scenario_request(ptype: int):
    print(f"\n== type {label(ptype)}: updates requested while a job runs ==")
    name = f"request {label(ptype)}"
    part, full = LENGTH[ptype]
    b = Clock(f"request-{ptype}", ptype)
    # a partial is running when the guard window ends: the full follows it at once
    t1 = WINDOW_END - 500
    b.run(t1)
    b.r.call("app_main_set_units", 1)
    b.run(t1 + 100)
    b.r.call("app_main_set_units", 0)
    # and two requests during the minute's partial become one partial
    t2 = FIRST_MINUTE + 500
    b.run(t2)
    b.r.call("app_main_set_units", 1)
    b.run(t2 + 200)
    b.r.call("app_main_set_time", 1_700_000_000, 0, 0)
    b.run(FIRST_MINUTE + 15_000)
    compare(b, name, [(PERIPH_T, FULL if ptype in FIRST_FULL else PARTIAL), (t1, PARTIAL),
                      (t1 + part, FULL), (FIRST_MINUTE, PARTIAL), (FIRST_MINUTE + part, PARTIAL)])
    check(f"{name}: idle at the end", b.idle())
    b.done()


def scenario_timer(ptype: int):
    print(f"\n== type {label(ptype)}: no free timer in the middle of an update ==")
    first_full = ptype in FIRST_FULL
    b = Clock(f"timer-{ptype}", ptype)
    calls = [0, 1, 4] if ptype == 6 else [0, 1, 2]       # A1: the image is part of step 1
    k = 2                                    # update 2 is the first minute's
    for lost in range(3):
        name = f"timer {label(ptype)}, call {lost + 1}"
        t = FIRST_MINUTE + (k - 2) * MINUTE
        b.run(t - 10)
        n_meas = len(b.meas())
        b.fail_eink_timer = lost
        b.run(t + 10_000)
        want = b.log[b.meas()[-1][0]][3]
        got = [s for _, s, _ in b.steps(k)]
        check(f"{name}: job dropped after it, nothing left running, the measurement ended",
              got == calls[:lost + 1] and b.idle() and len(b.meas()) == n_meas + 1
              and b.readings()[1] == round(want[0] * 100), f"steps {got} rd {b.readings()} {want}")
        b.run(t + 2 * MINUTE + 10_000)
        kinds = b.kinds()[k + 1:]
        check(f"{name}: the next update is a " + ("full" if first_full else "partial")
              + ", the one after it a partial",
              kinds == [(t + MINUTE, FULL if first_full else PARTIAL), (t + 2 * MINUTE, PARTIAL)],
              str(kinds))
        resets = [b.flow(i).count("RESET") for i in (k, k + 1, k + 2)]
        # one per refresh, on A1 only in the full
        check(f"{name}: resets of the dropped job and these two",
              resets == ([0, 1, 0] if ptype == A1 else [1, 1, 1]), str(resets))
        k += 3
    b.done()


def scenario_dropped(ptype: int):
    print(f"\n== type {label(ptype)}: an update dropped while another one is requested ==")
    name = f"dropped {label(ptype)}"
    b = Clock(f"dropped-{ptype}", ptype)
    t = WINDOW_END - 50                      # a partial is running when the guard window ends ...
    b.run(t)
    b.r.call("app_main_set_units", 1)
    b.run(WINDOW_END + 10)
    check(f"{name}: a full refresh is requested meanwhile", b.flag("eink_pending") == 2)
    b.fail_eink_timer = 0                    # ... and there is no timer for the rest of it
    b.run(FIRST_MINUTE - 10)
    check(f"{name}: nothing left running", not b.flag("eink_busy") and not b.timers_of("eink_timer_cb"))
    want = [(PERIPH_T, FULL if ptype in FIRST_FULL else PARTIAL), (t, PARTIAL)]
    # the update that takes over the full gets no timer either: for its first step, then for
    # the one after the image
    t = FIRST_MINUTE
    for lost in (0, 1):
        b.fail_eink_timer = lost
        b.run(t + MINUTE - 10)
        want.append((t, FULL))
        check(f"{name}: update {lost + 1} in its place lost after {lost + 1} step(s), the full still waits",
              b.kinds() == want and len(b.steps(len(want) - 1)) == lost + 1
              and not b.flag("eink_busy") and not b.timers_of("eink_timer_cb")
              and b.flag("eink_pending") == 2, str(b.kinds()))
        t += MINUTE
    b.run(t + MINUTE + 10_000)
    check(f"{name}: one full refresh at the next minute with a timer serves all, then a partial",
          b.kinds() == want + [(t, FULL), (t + MINUTE, PARTIAL)] and b.idle(), str(b.kinds()))
    b.done()


def scenario_a1busy():
    print("\n== type 6 A1: BUSY late, then stuck low ==")
    b = Clock("a1busy", 6)
    # low from the refresh of the first minute's image until 480 ms after its nominal end
    b.run(FIRST_MINUTE + 100)
    b.panel.set_busy(False)
    b.run(FIRST_MINUTE + 100 + 1_500 + 480)
    b.panel.set_busy(True)
    b.run(FIRST_MINUTE + 10_000)
    late = b.flow(2)
    sent = b.steps(2)[1][2]
    words = [x for x in late if not x.startswith("WAIT")]
    drv = Driver(6)
    drv.flow(bytes(17), FULL)
    ref = [x for x in drv.flow(sent, PARTIAL) if not x.startswith("WAIT")]
    dt = b.steps(2)[-1][0] - b.steps(2)[0][0]
    check("a1busy: BUSY 480 ms late: the same words, the update 500 ms longer",
          words == ref and dt == LENGTH[6][0] + 500 and b.idle(), f"{dt} ms")

    def waits() -> tuple[int, int, int]:
        dg = b.r.diag()
        return dg["busy_end"], dg["cap_end"], dg["not_armed"]
    check("a1busy: DIAG counts no update as given up", waits() == (0, 0, 0), str(waits()))

    # the line stays low from here on
    t = FIRST_MINUTE + MINUTE
    b.run(t - 10)
    b.panel.set_busy(False)
    b.run(t + 1_000)
    b.r.call("app_main_set_units", 1)        # a request while the job waits
    b.run(t + 30_000)
    st = [b.steps(k) for k in (3, 4)]
    retries = [y[0] - x[0] for x, y in zip(st[0][1:], st[0][2:])]
    check(f"a1busy: stuck low: 60 retries, {A1_RETRY_MS} ms apart, then the job ends",
          retries == [A1_RETRY_MS] * (A1_GIVE_UP_MS // A1_RETRY_MS),
          f"{len(retries)} retries of {sorted(set(retries))}")
    check("a1busy: the request made meanwhile starts one more try at once, no loop after it",
          b.kinds()[3:] == [(t, PARTIAL), (t + 100 + A1_GIVE_UP_MS, FULL)] and b.idle(),
          str(b.kinds()[3:]))
    image = [k for k in (3, 4) if "C A8" in b.flow(k)]
    want_t = b.log[[i for i, _ in b.meas()][-1]][3]
    check("a1busy: no image was sent, the measurement was published all the same",
          not image and b.readings()[1] == round(want_t[0] * 100), f"{image} {b.readings()}")
    check("a1busy: DIAG counts both as given up", waits() == (0, 2, 0), str(waits()))

    b.panel.set_busy(True)
    b.run(t + 2 * MINUTE + 10_000)
    kinds = b.kinds()[5:]
    check("a1busy: BUSY back: the next minute is a full with a reset, then a partial",
          kinds == [(t + MINUTE, FULL), (t + 2 * MINUTE, PARTIAL)]
          and [b.flow(k).count("RESET") for k in (5, 6)] == [1, 0], str(kinds))
    drv = Driver(6)
    ok = all(drv.flow(b.steps(k)[1][2], kind) == b.flow(k) for k, kind in ((5, FULL), (6, PARTIAL)))
    check("a1busy: these two are word for word the driver's, and not counted",
          ok and waits() == (0, 2, 0), str(waits()))
    check("a1busy: idle at the end", b.idle())
    b.done()


def scenario_refused():
    print("\n== panel types without a driver, blank record: display not driven ==")
    cases = [(f"type {t}", record(t), APP_DISP_SKIP_TYPE) for t in (4, 15)]
    cases.append(("blank record", b"\xff" * 9, APP_DISP_SKIP_NOREC))
    for what, rec, want in cases:
        b = Clock(f"refused-{what.replace(' ', '-')}", rec[1] >> 4, hwcfg=rec)
        b.run(FIRST_MINUTE + 1_000)
        pev, dg = b.pin_events(0), b.r.diag()
        first = b.meas()[0][0]               # before it: the sensor's ID
        reads = [x[1] for x in b.log[first:] if x[0] == "read"]
        check(f"refused {what}: no panel pin touched, no update, DIAG: {dg['display_name']}",
              not pev and not b.updates and dg["display"] == want, str(pev[:3]))
        check(f"refused {what}: measured at the start and at the minute, {MEAS_TIMER_MS} ms each",
              reads == [t + MEAS_TIMER_MS for _, t in b.meas()] == [PERIPH_T + MEAS_TIMER_MS,
                                                                   FIRST_MINUTE + MEAS_TIMER_MS]
              and b.readings()[0], str(reads))
        b.done()


def scenario_einktest():
    elf = our_elf()
    if not elf.has("app_main_eink_test_write"):
        print("\n(einktest skipped: not an EINK_TEST image)")
        return
    print("\n== EINK_TEST image: test jobs only on WF, W2 and W3 ==")
    _, enums = dwarf_lookup(elf.path, ("app_gatt.c",), enumerators=("CTRL_IDX_EINK_VAL",))
    idx = enums["CTRL_IDX_EINK_VAL"]
    for ptype in PANELS:
        name = f"einktest {label(ptype)}"
        b = Clock(f"einktest-{ptype}", ptype)
        b.run(WINDOW_END + 15_000)
        n = len(b.e.events)
        reqs = {"partial": bytes([1, 0, 0xFF]) + bytes(17), "full": bytes([2, 0, 0xFF]) + bytes(17),
                "read": bytes([4, 0, 0x70, 2]), "select": bytes([5, 1])}
        if ptype in FIRST_FULL:
            rcs = {k: gatt_write(b.e, idx, v) for k, v in reqs.items()}
            buf = b.e.alloc(40)
            fcall(b.e, "app_main_eink_test_status", buf)
            check(f"{name}: every request refused as not ready (0x83), no pin touched",
                  set(rcs.values()) == {0x83} and not b.pin_events(n) and b.e.read(buf, 3)[1:] == b"\0\4",
                  f"{rcs} {b.e.read(buf, 3).hex()}")
            b.run(FIRST_MINUTE + 10_000)
            check(f"{name}: the clock face goes on", b.kinds()[2:] == [(FIRST_MINUTE, PARTIAL)])
            b.done()
        else:
            rc = gatt_write(b.e, idx, reqs["partial"])
            check(f"{name}: a test partial is taken", rc == 0 and b.flag("eink_busy") == 1, f"{rc:#x}")
            b.run(b.r.now + 10_000)
            b.done(n)


def scenario_checker():
    print("\n== the check of a whole update ==")
    pins = PANELS[LN].word_pins

    def cmd(*b: int) -> list[Tok]:
        return [Tok("data" if i else "cmd", v, 0, pins=pins) for i, v in enumerate(b)]
    reset = [Tok("reset", 10.0, 0, pins="CS BS=1 RST SDA SCL")]
    on, mode, drf, off = cmd(0x04), cmd(0x03, 0x00), cmd(0x12), cmd(0x02, 0x03)
    old, new, table = cmd(0x1C, *[0xFF] * 18), cmd(0x18, *[0xFF] * 18), [0x5A] * 15

    def one(ms: int, reset=reset, on=on, image=mode + old + new, drf=drf, off=off) -> list[Tok]:
        """A refresh with the power-off ms after its start."""
        return [*reset, *on, Tok("wait", 100, 0), *image, *drf, Tok("wait", ms, 0), *off,
                Tok("wait", 100, 0)]
    good, two = one(4_100), [2_450, 1_500]
    order, early = "the panel gets ", "power-off {} ms before the refresh is over".format
    undriven = [Tok("cmd", 0x02, 0, pins=pins.replace(" SDA", "")), off[1]]
    for what, toks, rise, want in (
            ("one refresh", one(1_200), [1_200], []),
            ("two passes", good * 2, two, []),
            ("two passes, two resets first", reset + good * 2, two, [order]),
            ("the new image before the old one", one(1_200, image=mode + new + old), [1_200], []),
            ("too early", one(1_100), [1_200], [early(100)]),
            ("the first of two passes too early", one(100) + good, two, [early(2_350)]),
            ("both passes too early", one(2_000) + one(1_000), two, [early(450), early(500)]),
            ("too early, then no data byte", one(100) + one(4_100, off=off[:1]), two, [order]),
            ("no reset", one(1_200, reset=[]), [1_200], [order]),
            ("no reset before the second pass", good + one(4_100, reset=[]), two, [order]),
            ("no power-on", one(1_200, on=[]), [1_200], [order]),
            ("two resets", reset + good, [1_200], [order]),
            ("no settings, no image", one(1_200, image=[]), [1_200], [order]),
            ("no settings", one(1_200, image=new), [1_200], [order]),
            ("no image", one(1_200, image=mode), [1_200], [order]),
            ("only the old image", one(1_200, image=mode + old), [1_200], [order]),
            ("a byte of the image missing", one(1_200, image=mode + new[:-1]), [1_200], [order]),
            ("a table sent to 02: its bytes are not in the message",
             one(1_200, image=mode + cmd(0x02, *table) + new), [1_200],
             [order + "RESET, 04, 03+1, 02+15, 18+18, 12, 02 03, expected"]),
            ("no refresh", one(1_200, drf=[]), [1_200], [order]),
            ("the power-off before the refresh", one(1_200, drf=off, off=drf), [1_200], [order]),
            ("no power-off", one(1_200, off=[]), [1_200], [order]),
            ("none after the first of two passes", one(4_100, off=[]) + good, two, [order]),
            ("another data byte", one(1_200, off=cmd(0x02, 0x02)), [1_200], [order]),
            ("the power-off sent twice", one(1_200) + off, [1_200], [order]),
            ("a word after the power-off", one(1_200) + cmd(0x03, 0x00), [1_200], [order]),
            ("SDA an input in the power-off", one(1_200, off=undriven), [1_200], ["1 words or resets"]),
            ("a refresh too many", good * 2, [2_900], [order]),
            ("a refresh too few", good, two, [order]),
            ("nothing at all", [], [1_200], [order])):
        got = update_faults(LN, toks, rise)
        check(f"checker: {what}: {len(want)} fault(s)",
              len(got) == len(want) and all(g.startswith(w) for g, w in zip(got, want)), str(got))


def play(scenario, *args):
    try:
        scenario(*args)
    except ChipReset as ex:
        check(f"{scenario.__name__}{args}: runs to its end", False, str(ex))


def main():
    print(f"build under test: {build_id()}")
    if is_minimal() or not our_elf().has("eink_job_step"):
        print("  (no display code in this build)")
        print("\n0/0 checks passed")
        return 0
    if "--einktest" not in sys.argv:
        for ptype in PANELS:
            scenarios = [scenario_run, scenario_plain]
            if ptype in (2, 3):
                scenarios.append(scenario_busylow)
            else:                            # W2 and W3 are the same as WF to the application
                scenarios += [scenario_request, scenario_dropped]
            scenarios.append(scenario_timer)
            for scenario in scenarios:
                play(scenario, ptype)
        play(scenario_a1busy)
        play(scenario_refused)
        play(scenario_checker)
    play(scenario_einktest)
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    for name, _, detail in failed:
        print(f"FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
