# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""E-ink refresh waits that end on BUSY (P0_7), FULL firmware in Unicorn.

The boot harness is test_recovery.py's (real periph_init + user_app_init, kernel-timer
model, the real app_main_periph_init after the recovery window, then the real display
jobs from the minute tick and the end of the boot-guard window), with its model of the
wake-up controller and of the panel's BUSY line (devices.PanelBusy):

  * hal_da14585_wake_arm / hal_da14585_wake_disarm run for real; the model notes the pin,
    the polarity and the interrupt callback (eink_busy_isr); the controller disables
    itself after one event, as WKUP_QUADEC_Handler does;
  * BUSY follows a per-test waveform relative to DRF (the first arm of a refresh wait):
    low, then high after `rise` ms (None = stuck low), optionally a short high glitch
    first; or stuck high (no BUSY line); between refreshes it reads low;
  * an event while armed with the matching polarity calls the real eink_busy_isr(). The
    SDK message path runs for real: app_easy_wakeup_set() / app_easy_wakeup() are not
    stubbed; only the kernel's ke_msg_send_basic() (ROM) is, and it records the message.
    The harness then delivers each message to TASK_APP as the kernel would, through the
    app task's default handler app_entry_point_handler() (the process-handler chain, then
    user_catch_rest_hndl). So the callback runs only if app_msg_utils_api_process_handler
    is in the chain (EXCLUDE_DLG_MSG (0)) and its one-shot slot was set again before the
    wait (the SDK clears it before every call); otherwise the message is dropped and the
    wait ends on the ceiling. A probe counts the runs of eink_busy_msg().

Every eink_job_step() call is recorded with the job's step and full flag, so each wait
is measured from the step that sent DRF to the step that sends POF.

Checks per scenario, over every partial and full job of ~4 minutes of run time (each run
has several refresh waits, so a callback that is set only once fails from the second):
  early    BUSY high after 1.2 s (partial) / 2.45 s and 1.5 s (full passes): each wait
           ends then; the fallback timer is cancelled (no extra step, no e-ink timer left
           behind) and the wake source is disarmed after every wait;
  stuck    BUSY stays low: each wait is the old fixed time (2.5 s, 4.1 s per pass);
  high     BUSY reads high at DRF (no BUSY line or stuck high): never armed, fixed times;
  glitch   a 50 ms high pulse 300 ms after DRF, then the real rise: the handler sees BUSY
           low again, re-arms, and the wait ends at the real rise;
  late     BUSY high after the ceiling: the timer ends each wait, the rise is not seen;
  tie      BUSY high exactly at the ceiling, the wake message runs first: the wake ends
           the wait (at the ceiling time) and cancels the timer;
  race     BUSY high exactly at the ceiling, and the kernel runs the timer before the
           wake message: the stale message is ignored (one POF step, no second one).
Every wake message reaches eink_busy_msg() (messages posted == handler runs, all sent to
TASK_APP). After each scenario DIAG (format 4, read through the real app_diag_get) must
count every refresh wait exactly once, in one counter: early, glitch and tie -> busy_end
(bytes 28..29; a glitch re-arm is not counted separately), stuck, late and race ->
cap_end (30..31; the late wake of the race adds nothing), high -> not_armed (32..33); the
other two stay 0.
The word streams are unchanged by this (test_eink_diff.py runs the driver alone).

On a MINIMAL image (no display code) the test passes with 0 checks.

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_eink_busy.py [-v]
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from devices import Wave
from fwboard import build_id, is_minimal, our_elf
from test_recovery import RESULTS, Unit, check, finish

VERBOSE = "-v" in sys.argv

PARTIAL_CAP, FULL_CAP = 2_500, 4_100          # the old fixed waits (ms)
T_PON, T_POF = 100, 100
RUN_MS = 4 * 60_000 + 15_000


def jobs(steps: list[tuple[int, int, int]]) -> list[list[tuple[int, int, int]]]:
    """Split the step log into jobs (each starts with step 0)."""
    out: list[list[tuple[int, int, int]]] = []
    for s in steps:
        if s[1] == 0:
            out.append([])
        if out:
            out[-1].append(s)
    return out


def waits(job: list[tuple[int, int, int]]) -> list[int]:
    """Refresh waits of one job: DRF step -> POF step (partial 1->2, full 1->2 and 4->5)."""
    t = {st: tm for tm, st, _ in job}
    pairs = ((1, 2),) if not job[0][2] else ((1, 2), (4, 5))
    return [t[b] - t[a] for a, b in pairs if a in t and b in t]


COUNTERS = ("busy_end", "cap_end", "not_armed")


def scenario(name: str, wave: Wave, expect: dict[str, int], armed_expected: bool,
             ends: str, glitch: bool = False):
    print(f"\n== {name} ==")
    u = Unit(f"busy-{name}", wave=wave)
    r = u.boot()
    m = r.panel
    r.run_until(RUN_MS)
    js = [j for j in jobs(m.steps)]
    done = [j for j in js if j[-1][1] == (3 if not j[0][2] else 6)]
    parts = [j for j in done if not j[0][2]]
    fulls = [j for j in done if j[0][2]]
    check(f"{name}: jobs ran to the end (>= 1 full, >= 2 partials)",
          len(fulls) >= 1 and len(parts) >= 2 and len(done) == len(js),
          f"{len(fulls)} full, {len(parts)} partial, {len(js) - len(done)} unfinished")
    pw = [waits(j) for j in parts]
    fw = [waits(j) for j in fulls]
    check(f"{name}: partial refresh wait {expect['partial']} ms each",
          pw and all(w == [expect["partial"]] for w in pw), str(pw))
    check(f"{name}: full refresh waits {expect['full1']} / {expect['full2']} ms each",
          fw and all(w == [expect["full1"], expect["full2"]] for w in fw), str(fw))
    exact = all([s for _, s, _ in j] == list(range(len(j))) for j in done)
    check(f"{name}: each job steps 0..end once (no extra step from a stale timer)", exact,
          str([[s for _, s, _ in j] for j in done][:3]))
    pt = [j[-1][0] - j[0][0] for j in parts]
    check(f"{name}: partial PON -> end = {T_PON} + wait + {T_POF} ms",
          all(x == T_PON + expect["partial"] + T_POF for x in pt), str(pt))
    n_waits = len(parts) + 2 * len(fulls)
    e = r.e
    left = [h for h, (_, _, cb) in r.timers.items() if cb == e.elf.addr("eink_timer_cb")]
    if armed_expected:
        check(f"{name}: armed once per refresh wait, disarmed after each",
              m.arm_calls - m.rearms == n_waits and m.disarm_calls == m.arm_calls - m.rearms
              and not m.armed, f"arm {m.arm_calls} (re-arm {m.rearms}) disarm {m.disarm_calls}"
              f" waits {n_waits}")
    else:
        check(f"{name}: never armed (BUSY high at DRF)", m.arm_calls == 0 and m.disarm_calls == 0,
              f"arm {m.arm_calls} disarm {m.disarm_calls}")
    if glitch:
        check(f"{name}: the glitch re-armed once per wait", m.rearms == n_waits,
              f"re-arms {m.rearms}, waits {n_waits}")
    woke = ends == "busy_end" or name == "race"       # BUSY rose while armed, every wait
    check(f"{name}: every wake message went to TASK_APP and ran eink_busy_msg()"
          + (" (>= 1 per wait)" if woke else ""),
          m.to_app == m.posted and m.handled == m.posted and (m.posted >= n_waits if woke
                                                              else m.posted == 0),
          f"posted {m.posted}, to TASK_APP {m.to_app}, handler runs {m.handled}, "
          f"waits {n_waits}")
    check(f"{name}: idle at the end: no e-ink timer, app wake flag clear",
          not left and e.u8(e.elf.addr("eink_wake_armed")) == 0
          and e.u8(e.elf.addr("eink_busy")) == 0, f"timers {left}")
    dg = r.diag()
    got = {k: dg[k] for k in COUNTERS}
    want = {k: (n_waits if k == ends else 0) for k in COUNTERS}
    check(f"{name}: DIAG fmt 4 counts each of the {n_waits} refresh waits once, as {ends}",
          dg["fmt"] == 4 and got == want, f"got {got}, want {want}")
    if VERBOSE:
        for j in done:
            print(f"      job full={j[0][2]}: " + " ".join(f"{s}@{t}" for t, s, _ in j))
    finish(u)


def main():
    print(f"build under test: {build_id()}")
    if is_minimal() or not our_elf().has("hal_da14585_wake_arm"):
        print("  (no display code / no BUSY wait in this build)")
        print("\n0/0 checks passed")
        return 0
    measured = {"partial": 1_200, "full1": 2_450, "full2": 1_500}
    scenario("early", Wave(dict(measured)), measured, True, "busy_end")
    scenario("stuck", Wave({"partial": None, "full1": None, "full2": None}),
             {"partial": PARTIAL_CAP, "full1": FULL_CAP, "full2": FULL_CAP}, True, "cap_end")
    scenario("high", Wave({"partial": None, "full1": None, "full2": None}, stuck_high=True),
             {"partial": PARTIAL_CAP, "full1": FULL_CAP, "full2": FULL_CAP}, False, "not_armed")
    scenario("glitch", Wave(dict(measured), glitch=300), measured, True, "busy_end",
             glitch=True)
    slow = {"partial": 3_000, "full1": 5_000, "full2": 4_600}
    scenario("late", Wave(slow), {"partial": PARTIAL_CAP, "full1": FULL_CAP, "full2": FULL_CAP},
             True, "cap_end")
    caps = {"partial": PARTIAL_CAP, "full1": FULL_CAP, "full2": FULL_CAP}
    scenario("tie", Wave(dict(caps)), caps, True, "busy_end")
    scenario("race", Wave(dict(caps), race=True), caps, True, "cap_end")
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
