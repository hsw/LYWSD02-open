# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""EINK_TEST characteristic (make EINK_TEST=1 test image) on our firmware in Unicorn.

The boot harness is test_recovery.py's (real periph_init + user_app_init, kernel-timer
and advertising model, real app_main_periph_init after the recovery window). EINK_TEST
writes go through the real app_gatt_validate_write(); the job then runs from the real
kernel-timer callbacks. The e-ink wire (CS/SDA/SCL/RST/BS edges and pin modes) is decoded
with panel.decode() and compared with the production driver path
(eink_job_start/step, what display_start() does) run in the same
emulator.

Checks: refused in the recovery window (ATT 0x83, no pin touched); refused as busy while
the first clock-face job runs (0x82), which suspends the clock face (no e-ink activity
afterwards, incl. the survived-mark full refresh and minute ticks); the clock face's job
is the test job's base (one retained prev, no separate eink_job); full and clear = the
production full sequence; partial with PLANE2 = prev = the production partial word for
word (incl. its reset pulse); partial with flags 0 = the old production partial (the
same words without the 1C plane); every test job keeps base.prev = the frame it showed;
partial without reset = RST stays high, pins kept driven (stock's minute update);
plane 2 and pad options; RELEASE flag = pins become
inputs, also after an aborted job, and the next job drives them again;
DEEP_SLEEP = 07 A5 after the final POF (partial, full, clear),
then a NO_RESET partial is refused (0x80, result 7) until a job pulses RST; a second
write while a job runs = 0x82; READ (mode 4): refused before a test job drove the
pins, in deep sleep and while busy; the command word, SDA released (pull-down) after the
9 command clocks and before the first read clock, never written while an input, the
bytes of an emulated controller in all framings; SAMPLE: P0_7 / FLG events from DRF to
POF on a separate timer without changing the job's words or duration; select pages; bad
requests 0x0D / 0x80; status value (format 3); DIAG build flag bit6; DIAG's e-ink wait
counters (format 4, bytes 28..33) count the clock-face job's refresh waits and none of
the raw test jobs'; flash untouched.

On a production image the test checks that none of this is compiled in (no symbol, DIAG
bit6 clear) and passes.

Run: LYWSD02_ELF=fw/out-einktest/lywsd02-open.elf uv run --script tools/emu/test_eink_job.py [-v]
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from devices import Wave
from emu_core import dwarf_lookup
from fwboard import build_id, fcall, is_minimal, our_elf
from panel import PANELS, PINS, decode, panel_state
from test_eink_diff import group_lines
from test_recovery import PERIPH_T, Unit, check, finish, gatt_write, RESULTS

VERBOSE = "-v" in sys.argv

ATT_OK, ATT_ERR_LEN, ATT_ERR_APP = 0x00, 0x0D, 0x80
ATT_BUSY, ATT_NOT_READY = 0x82, 0x83
PARTIAL, FULL, CLEAR = 1, 2, 3
NO_RESET, NO_PON, PLANE2, RELEASE, DEEP_SLEEP = 0x01, 0x02, 0x04, 0x08, 0x10
SAMPLE, SAMPLE_FLG, FLG_DUMMY = 0x20, 0x40, 0x80
READ, SELECT = 4, 5
R_DUMMY, R_NINE = 0x01, 0x02
ST_LEN = 25
SDA, SCL, AUX = (2, 3), (2, 4), (0, 7)
EINK_PINS = set(PINS)
FULL_MS, PARTIAL_MS = 8_600, 2_700


def frame(*segs: int) -> bytes:
    f = bytearray(17)
    for s in segs:
        f[s >> 3] |= 0x80 >> (s & 7)
    return bytes(f)


def req(mode: int, flags: int = 0, pad: int = 0xFF, f: bytes = b"", p2: bytes = b"") -> bytes:
    return bytes([mode, flags, pad]) + f + p2


def rreq(cmd: int, n: int, rflags: int = 0) -> bytes:
    return bytes([READ, rflags, cmd, n])


class Responder:
    """A controller that answers reads: while SDA is an input it drives the next bit of
    `resp` (first bit when SDA is released, then on every SCL falling edge). Records
    SDA mode switches with the SCL clock count since CS fell, and latch writes to SDA
    while it is an input."""

    def __init__(self, e):
        self.e = e
        self.resp = b""
        self.bit = 0
        self.clk = 0
        self.released_at: list[tuple[int, int]] = []    # (clocks since CS fell, mode)
        self.sda_writes_in = 0
        e.gpio.listeners.append(self.on_gpio)
        e.gpio.mode_listeners.append(self.on_mode)

    def sda_in(self) -> bool:
        return not self.e.gpio.is_output(*SDA)

    def drive(self):
        b = self.bit
        v = b < 8 * len(self.resp) and (self.resp[b >> 3] >> (7 - (b & 7))) & 1
        g = self.e.gpio
        g.inputs[2] = (g.inputs[2] | 0x08) if v else (g.inputs[2] & ~0x08)
        self.bit += 1

    def on_mode(self, port, pin, m):
        if (port, pin) == SDA and (m & 0x300) != 0x300:
            self.released_at.append((self.clk, m & 0x300))
            self.bit = 0
            self.drive()

    def on_gpio(self, port, pin, lvl):
        if (port, pin) == (1, 0) and lvl == 0:
            self.clk = 0
        elif (port, pin) == SCL:
            if lvl:
                self.clk += 1
            elif self.sda_in():
                self.drive()
        elif (port, pin) == SDA and self.sda_in():
            self.sda_writes_in += 1


class Bench:
    def __init__(self):
        self.u = Unit("einktest", wave=Wave(stuck="low"))       # SAMPLE: the test moves P0_7
        self.r = self.u.boot()
        e = self.r.e
        _, enums = dwarf_lookup(e.elf.path, ("app_gatt.c",), enumerators=("CTRL_IDX_EINK_VAL",))
        self.idx = enums["CTRL_IDX_EINK_VAL"]
        structs, _ = dwarf_lookup(e.elf.path, ("eink.c",), structs=("eink_job_t", "eink_tjob_t"))
        self.job_size = structs["eink_job_t"]["__size__"][0]
        self.prev_off = structs["eink_job_t"]["prev"][0]
        self.base_off = structs["eink_tjob_t"]["base"][0]
        self.loose: list[str] = []       # Tok.pins of words sent while a panel pin was an input
        self.mark()

    def tjob_prev(self) -> bytes:
        """base.prev of the app's retained tjob (= the clock face's job in this image)."""
        e = self.r.e
        return e.read(e.elf.addr("tjob") + self.base_off + self.prev_off, 17)

    # ---- trace ------------------------------------------------------------------------
    def mark(self):
        e = self.r.e
        self.ev_at = len(e.events)
        self.state = panel_state(e)

    def events(self):
        return [self.state] + self.r.e.events[self.ev_at:]

    def pin_events(self):
        return [ev for ev in self.r.e.events[self.ev_at:]
                if ev[0] in ("gpio", "mode") and (ev[1], ev[2]) in EINK_PINS]

    def words(self):
        toks, _ = decode(self.events())
        words = [t for t in toks if t.kind in ("cmd", "data")]
        self.loose += [t.pins for t in words if t.pins != PANELS[0].word_pins]
        return [(t.kind, t.val) for t in words], toks

    # ---- firmware ---------------------------------------------------------------------
    def write(self, value: bytes) -> int:
        return gatt_write(self.r.e, self.idx, value)

    def status(self) -> bytes:
        buf = self.r.e.alloc(16)
        fcall(self.r.e, "app_main_eink_test_status", buf)
        return self.r.e.read(buf, ST_LEN)

    def value(self) -> bytes:
        """The EINK_TEST read value (status, or the selected sample page)."""
        buf = self.r.e.alloc(40)
        n = fcall(self.r.e, "app_main_eink_test_value", buf)
        return self.r.e.read(buf, n)

    def run_to_idle(self, limit_ms: int) -> int:
        """Run in 10 ms steps until the job ends; returns the time it took."""
        t0 = self.r.now
        while self.busy() and self.r.now - t0 < limit_ms:
            self.run(10)
        return self.r.now - t0

    def events_sampled(self) -> list[tuple[int, int, int]]:
        """All stored sample events via the select pages: (t_ms, info, flg)."""
        out = []
        n = self.status()[21]
        for page in range(1, (n + 7) // 8 + 1):
            assert self.write(bytes([SELECT, page])) == ATT_OK
            v = self.value()
            for i in range(8):
                k = (page - 1) * 8 + i
                if k >= n:
                    break
                o = v[2 + 4 * i: 6 + 4 * i]
                out.append((o[0] | o[1] << 8, o[2], o[3]))
        self.write(bytes([SELECT, 0]))
        return out

    def busy(self) -> int:
        return self.r.e.u8(self.r.e.elf.addr("eink_busy"))

    def run(self, ms: int):
        self.r.run_until(self.r.now + ms)

    def job(self, value: bytes, ms: int):
        """Write a job and run it to the end; returns (att, words, tokens, pin events)."""
        self.mark()
        rc = self.write(value)
        self.run(ms)
        w, toks = self.words()
        return rc, w, toks, self.pin_events()

    def reference(self, f: bytes, full: bool, prev: bytes = bytes(17)):
        """Production display_start(): eink_job_start, steps, on a job whose prev (the frame on
        the panel) is `prev`. A RELEASE job may have made the pins inputs: eink_pins_idle()."""
        e = self.r.e
        fb, jb = e.alloc(20), e.alloc(self.job_size)
        e.write(fb, f)
        job = bytearray(self.job_size)
        job[self.prev_off:self.prev_off + 17] = prev
        e.write(jb, bytes(job))
        self.mark()
        fcall(e, "eink_pins_idle")
        fcall(e, "eink_job_start", jb, fb, 1 if full else 0)
        for _ in range(20):
            if fcall(e, "eink_job_step", jb) == 0:
                break
        w, toks = self.words()
        return w, toks


def resets(toks) -> int:
    return sum(1 for t in toks if t.kind == "reset")


def resets_seen(toks) -> list[str]:
    """Tok.pins of the resets that reach the panel: its pins were driven."""
    return [t.pins for t in toks if t.kind == "reset" and PANELS[0].gets(t)]


def rst_low(pev) -> int:
    return sum(1 for ev in pev if ev[0] == "gpio" and PINS.get((ev[1], ev[2])) == "RST"
               and ev[3] == 0)


def released(pev) -> bool:
    """Every e-ink output pin ends as an input (the last mode event per pin)."""
    last = {}
    for ev in pev:
        if ev[0] == "mode":
            last[(ev[1], ev[2])] = (ev[3] & 0x300) == 0x300
    outs = [p for p in PINS if PINS[p] != "AUX"]
    return all(p in last and not last[p] for p in outs)


def any_input_mode(pev) -> bool:
    return any(ev[0] == "mode" and (ev[3] & 0x300) != 0x300 and PINS.get((ev[1], ev[2])) != "AUX"
               for ev in pev)


def scenario_production():
    print("\n== production image: no EINK_TEST code ==")
    elf = our_elf()
    check("no app_main_eink_test_write / eink_tjob_step / eink_read symbols",
          not elf.has("app_main_eink_test_write") and not elf.has("eink_tjob_step")
          and not elf.has("eink_read"))
    u = Unit("prod")
    r = u.boot()
    d = r.diag()
    check("DIAG build flags without bit6 (EINK_TEST)", not d["build"] & 0x40, f"{d['build']:#x}")
    finish(u)


def scenario_einktest():
    b = Bench()
    r = b.r
    print("\n== recovery window: refused, nothing driven ==")
    d = r.diag()
    check("DIAG build flags with bit6 (EINK_TEST)", d["build"] & 0x40, f"{d['build']:#x}")
    st = b.status()
    check("status before any job: format 3, 25 bytes, state 0 (clock face running), "
          "result 0, panel awake, pins not driven by a test job",
          len(st) == ST_LEN and st[:3] == bytes([3, 0, 0]) and st[9] == 0, st.hex())
    r.run_until(1_000)
    b.mark()
    rc = b.write(req(PARTIAL, 0, 0xFF, frame(12)))
    check("partial in the window: ATT 0x83 (not ready)", rc == ATT_NOT_READY, f"{rc:#x}")
    check("no e-ink pin touched", not b.pin_events(), str(b.pin_events()[:3]))
    st = b.status()
    check("status: still state 0, result 4 (not ready), 1 rejected", st[1] == 0 and st[2] == 4
          and st[5] == 1, st.hex())

    print("\n== first request while the clock-face job runs: busy, face suspended ==")
    r.run_until(PERIPH_T + 200)
    check("clock-face job running after the peripheral start", b.busy() == 1)
    rc = b.write(req(FULL, 0, 0xFF, frame(1)))
    check("full while the face job runs: ATT 0x82 (busy)", rc == ATT_BUSY, f"{rc:#x}")
    st = b.status()
    check("status: state 1 (busy), result 2 (busy)", st[1] == 1 and st[2] == 2, st.hex())
    r.run_until(PERIPH_T + 12_000)
    check("face job ended", b.busy() == 0)
    d = r.diag()
    face_waits = (d["busy_end"], d["cap_end"], d["not_armed"])
    check("DIAG fmt 4: the clock-face job's refresh waits counted (it uses BUSY)",
          d["fmt"] == 4 and 1 <= sum(face_waits) <= 2, str(face_waits))
    st = b.status()
    check("status: state 2 (idle, face suspended)", st[1] == 2, st.hex())
    b.mark()
    r.run_until(130_000)            # survived mark (full refresh request) + minute ticks
    pev = b.pin_events()
    check("clock face suspended: no e-ink activity from 22 s to 130 s (survived full refresh, "
          "minute ticks)", not pev, str(pev[:4]))
    check("one display job: no eink_job symbol, the face job ran on tjob.base (prev = the "
          "face's frame, not all off)", not r.e.elf.has("eink_job") and b.tjob_prev() != bytes(17),
          b.tjob_prev().hex())
    mt = r.e.elf.addr("minute_timer_cb") & ~1
    check("minute timer still armed (measurements go on)",
          any(cb & ~1 == mt for _, _, cb in r.timers.values()), str(r.timers))

    print("\n== read before a test job drove the pins: refused ==")
    resp = Responder(r.e)
    b.mark()
    rc = b.write(rreq(0x70, 2))
    st = b.status()
    check("read before any test job: ATT 0x80, result 8 (panel state unknown), no pin touched",
          rc == ATT_ERR_APP and st[2] == 8 and not b.pin_events(), f"{rc:#x} {st.hex()}")

    print("\n== full / clear = the production full sequence ==")
    f1 = frame(12, 40, 41)
    rc, w, toks, pev = b.job(req(FULL, 0, 0xFF, f1), FULL_MS + 500)
    check("full accepted", rc == ATT_OK, f"{rc:#x}")
    st = b.status()
    check("status after the full: idle, done, 1 accepted, 1 completed, mode 2",
          st[1] == 2 and st[2] == 1 and st[3] == 1 and st[4] == 1 and st[6] == 2, st.hex())
    ref, rtoks = b.reference(f1, True)
    check("full word stream == production full of the same frame", w == ref and len(w) > 100,
          f"{len(w)} vs {len(ref)} words")
    check("full: base.prev = its frame", b.tjob_prev() == f1, b.tjob_prev().hex())
    check("full: the same reset pulses as production (2)",
          resets(toks) == resets(rtoks) == 2, f"{resets(toks)} vs {resets(rtoks)}")
    rc, w, toks, pev = b.job(req(CLEAR), FULL_MS + 500)
    ref, _ = b.reference(bytes(17), True)
    check("clear accepted, word stream == production full of an all-off frame",
          rc == ATT_OK and w == ref, f"{rc:#x} {len(w)} vs {len(ref)}")
    check("clear: base.prev all off", b.tjob_prev() == bytes(17), b.tjob_prev().hex())

    print("\n== partial: PLANE2 = prev is production, flags 0 the old production, "
          "NO_RESET stock ==")
    f0 = frame(12, 41)
    rc, _, _, _ = b.job(req(FULL, 0, 0xFF, f0), FULL_MS + 500)
    check("full of f0 (prev = f0)", rc == ATT_OK and b.tjob_prev() == f0, b.tjob_prev().hex())
    f2 = frame(40)
    rc, w, toks, pev = b.job(req(PARTIAL, PLANE2, 0xFF, f2, f0), PARTIAL_MS + 300)
    pref, ptoks = b.reference(f2, False, prev=f0)
    i1c = pref.index(("cmd", 0x1C)) if ("cmd", 0x1C) in pref else -1
    check("production partial: 1C[prev = f0, FF] right before 18[frame, FF]",
          i1c > 0 and pref[i1c:i1c + 20] == [("cmd", 0x1C)] + [("data", x) for x in f0]
          + [("data", 0xFF), ("cmd", 0x18)], f"1C at {i1c}")
    check("partial PLANE2 (plane 2 = prev, pad FF) word stream == production partial",
          rc == ATT_OK and w == pref and len(w) > 110, f"{rc:#x} {len(w)} vs {len(pref)}")
    check("partial PLANE2: same reset pulses as production (1)",
          resets(toks) == resets(ptoks) == 1, f"{resets(toks)} vs {resets(ptoks)}")
    check("partial: base.prev = its frame", b.tjob_prev() == f2, b.tjob_prev().hex())
    # the old production partial: the production words without the 1C plane
    ref = pref[:i1c] + pref[i1c + 19:]
    b.mark()
    rc = b.write(req(PARTIAL, 0, 0xFF, f2))
    rc2 = b.write(req(PARTIAL, 0, 0xFF, f2))
    check("second write while a job runs: ATT 0x82", rc == ATT_OK and rc2 == ATT_BUSY,
          f"{rc:#x} {rc2:#x}")
    b.run(PARTIAL_MS + 300)
    w, toks = b.words()
    pev = b.pin_events()
    check("partial (flags 0, pad FF) word stream == production partial without the 1C plane "
          "(old production; base.prev not read)",
          w == ref and len(w) > 90 and ("cmd", 0x1C) not in w, f"{len(w)} vs {len(ref)}")
    check("partial with reset: same reset pulses as production (1)",
          resets(toks) == resets(ptoks) == 1, f"{resets(toks)} vs {resets(ptoks)}")
    check("partial with reset: pins stay driven after the job (not released)",
          not any_input_mode(pev))

    rc, w, toks, pev = b.job(req(PARTIAL, NO_RESET, 0xFF, f2), PARTIAL_MS + 300)
    check("partial NO_RESET accepted, same words as the old production partial (= stock's)",
          rc == ATT_OK and w == ref, f"{rc:#x}")
    check("partial NO_RESET: RST never driven low, no reset pulse",
          rst_low(pev) == 0 and resets(toks) == 0, f"{rst_low(pev)} lows, {resets(toks)} resets")
    check("partial NO_RESET: no pin switched to input", not any_input_mode(pev))
    check("partial NO_RESET: first word is PON (0x04)", w[:1] == [("cmd", 0x04)], str(w[:2]))

    rc, w, toks, pev = b.job(req(PARTIAL, NO_RESET | NO_PON, 0xFF, f2), PARTIAL_MS + 300)
    check("partial NO_RESET|NO_PON: no PON, starts with PSR (0x00)",
          rc == ATT_OK and w[:1] == [("cmd", 0x00)] and ("cmd", 0x04) not in w, str(w[:2]))

    print("\n== plane 2 and pad ==")
    p2 = frame(40, 41, 100)
    rc, w, toks, pev = b.job(req(PARTIAL, NO_RESET | PLANE2, 0x00, f2, p2), PARTIAL_MS + 300)
    want = ([("cmd", 0x1C)] + [("data", x) for x in p2] + [("data", 0x00)] +
            [("cmd", 0x18)] + [("data", x) for x in f2] + [("data", 0x00)] + [("cmd", 0x12)])
    i = w.index(("cmd", 0x1C)) if ("cmd", 0x1C) in w else -1
    check("plane 2 + pad 00: 1C[p2, 00] 18[frame, 00] 12 after the LUTs",
          rc == ATT_OK and i > 0 and w[i:i + len(want)] == want, f"{rc:#x} at {i}")
    check("plane 2 + pad 00: everything before 1C = the production partial head",
          i > 0 and w[:i] == ref[:i], "")
    rc, w, toks, pev = b.job(req(PARTIAL, 0, 0x00, f2), PARTIAL_MS + 300)
    j = w.index(("cmd", 0x18))
    check("pad 00 without plane 2: 18[frame, 00], no 1C",
          rc == ATT_OK and w[j + 18] == ("data", 0x00) and ("cmd", 0x1C) not in w, "")

    print("\n== RELEASE: pins become inputs after the job ==")
    rc, w, toks, pev = b.job(req(PARTIAL, RELEASE, 0xFF, f2), PARTIAL_MS + 300)
    check("partial RELEASE: accepted, old production words, pins inputs at the end",
          rc == ATT_OK and w == ref and released(pev), f"{rc:#x}")
    b.mark()
    rc = b.write(rreq(0x71, 1))
    st = b.status()
    check("read after a RELEASE job: ATT 0x80, result 8, no pin touched, status bit1 clear",
          rc == ATT_ERR_APP and st[2] == 8 and not b.pin_events() and not st[9] & 2,
          f"{rc:#x} {st.hex()}")
    rc, w, toks, pev = b.job(req(PARTIAL, NO_RESET, 0xFF, f2), PARTIAL_MS + 300)
    check("partial NO_RESET after a release: pins driven again without an RST low edge",
          rc == ATT_OK and rst_low(pev) == 0 and w == ref, f"{rst_low(pev)}")
    b.job(req(PARTIAL, RELEASE, 0xFF, f2), PARTIAL_MS + 300)
    rc, w, toks, pev = b.job(req(PARTIAL, 0, 0xFF, f2), PARTIAL_MS + 300)
    # RST's latch goes high while the pin is still an input: no reset for the panel
    pulses = resets_seen(toks)
    check("partial with reset after a release: pins driven again, one reset",
          rc == ATT_OK and w == ref and pulses == ["CS=1 BS=1 RST SDA SCL=0"] and not any_input_mode(pev),
          str(pulses))
    for flags, what in ((RELEASE, "RELEASE: pins inputs"), (0, "no flags: pins stay driven")):
        r.no_timer = lambda _cb: True
        rc, w, _, pev = b.job(req(PARTIAL, flags, 0xFF, f2), 0)
        r.no_timer = lambda _cb: False
        check(f"no free timer, {what} after the aborted job, result 5",
              rc == ATT_OK and w == [("cmd", 0x04)] and b.status()[2] == 5 and not b.busy()
              and (released(pev) if flags else not any_input_mode(pev)), f"{rc:#x} {w} {b.status().hex()}")

    print("\n== READ: command word, SDA released before the first read clock ==")
    check("status bit1: pins driven by a test job", b.status()[9] & 2, b.status().hex())
    resp.resp = bytes([0xA5, 0x3C, 0x81, 0x7E, 0x01, 0x80, 0xFF, 0x00, 0x55])
    for name, cmd, n, rfl, want, clocks in (
            ("REV 0x70, 2 bytes", 0x70, 2, 0, resp.resp[:2], 16),
            ("FLG 0x71, 1 byte", 0x71, 1, 0, resp.resp[:1], 8),
            ("TSC 0x40, 8 bytes", 0x40, 8, 0, resp.resp[:8], 64),
            ("0x2E, dummy bit", 0x2E, 2, R_DUMMY,
             bytes([(0xA5 << 1 | 0x3C >> 7) & 0xFF, (0x3C << 1 | 0x81 >> 7) & 0xFF]), 17),
            ("0x2F, 9-bit words", 0x2F, 1, R_NINE, bytes([(0xA5 << 1 | 0x3C >> 7) & 0xFF]), 9)):
        b.mark()
        resp.released_at.clear()
        resp.sda_writes_in = 0
        rc = b.write(rreq(cmd, n, rfl))
        st = b.status()
        toks, _ = decode(b.events())
        bad = [t for t in toks if t.kind == "badword"]
        pev = b.pin_events()
        cs_low = sum(1 for ev in pev if ev[0] == "gpio" and (ev[1], ev[2]) == (1, 0) and ev[3] == 0)
        scl_up = sum(1 for ev in pev if ev[0] == "gpio" and (ev[1], ev[2]) == SCL and ev[3] == 1)
        sda_modes = [ev[3] & 0x300 for ev in pev if ev[0] == "mode" and (ev[1], ev[2]) == SDA]
        check(f"read {name}: ATT OK, status shows cmd/rflags/n and the bytes",
              rc == ATT_OK and st[2] == 1 and st[10:13] == bytes([cmd, rfl, n])
              and st[13:13 + n] == want and st[13 + n:21] == bytes(8 - n),
              f"{rc:#x} {st[10:21].hex()} want {want.hex()}")
        check(f"read {name}: SDA to input with pull-down after the 9 command clocks, before "
              f"the first read clock; then back to output", resp.released_at == [(9, 0x200)]
              and sda_modes == [0x200, 0x300], f"{resp.released_at} {sda_modes}")
        check(f"read {name}: one CS frame, {9 + clocks} clocks, SDA never written while "
              f"an input, no reset", cs_low == 1 and scl_up == 9 + clocks
              and resp.sda_writes_in == 0 and rst_low(pev) == 0,
              f"cs {cs_low} scl {scl_up} writes {resp.sda_writes_in}")
        check(f"read {name}: the wire shows command {cmd:#04x} then the read clocks",
              len(bad) == 1 and bad[0].val.startswith("0" + format(cmd, "08b")), str(bad[:1]))
    check("reads: SDA ends low, CS high", r.e.gpio.level(*SDA) == 0 and r.e.gpio.level(1, 0) == 1)
    resp.resp = b""
    rc = b.write(rreq(0x71, 4))
    check("read from a silent controller: 00 (pull-down)", rc == ATT_OK
          and b.status()[13:17] == bytes(4), b.status()[10:21].hex())
    b.mark()
    rc = b.write(req(PARTIAL, NO_RESET, 0xFF, f2))
    rc2 = b.write(rreq(0x70, 1))
    check("read while a job runs: ATT 0x82", rc == ATT_OK and rc2 == ATT_BUSY, f"{rc2:#x}")
    b.run(PARTIAL_MS + 300)
    w, _ = b.words()
    check("the job around it is unchanged", w == ref, f"{len(w)}")

    print("\n== SAMPLE: P0_7 (and FLG) from DRF to POF on its own 50 ms timer ==")
    b.mark()
    b.write(req(PARTIAL, NO_RESET, 0xFF, f2))
    t_plain = b.run_to_idle(PARTIAL_MS + 500)
    b.mark()
    rc = b.write(req(PARTIAL, NO_RESET | SAMPLE, 0xFF, f2))
    b.run(100 + 1000)                               # PON wait, then 1 s into the refresh
    r.e.gpio.inputs[0] |= 0x80                      # P0_7 goes high
    b.run(500)
    r.e.gpio.inputs[0] &= ~0x80                     # and low again at ~1.5 s
    t_smp = 1600 + b.run_to_idle(PARTIAL_MS + 500)
    w, _ = b.words()
    st = b.status()
    ev = b.events_sampled()
    taken = st[23] | st[24] << 8
    check("partial SAMPLE: same words and same duration as without sampling",
          rc == ATT_OK and w == ref and t_smp == t_plain, f"{t_smp} vs {t_plain} ms")
    check("partial SAMPLE: 51 samples (DRF, every 50 ms, before POF), flags 0",
          taken == 51 and st[22] == 0, f"{taken} {st[22]}")
    # the level changes right after the 1000 / 1500 ms samples: seen 50 ms later
    check("partial SAMPLE: events = first (low), P0_7 high at 1050, low at 1550, last at 2500",
          [(t, i) for t, i, _ in ev] == [(0, 0x04), (1050, 0x01), (1550, 0x00), (2500, 0x08)],
          str(ev))
    check("select: page 1 header 0x11 + count; select 0 brings the status back",
          b.write(bytes([SELECT, 1])) == ATT_OK and b.value()[:2] == bytes([0x11, 4])
          and len(b.value()) == 34 and b.write(bytes([SELECT, 0])) == ATT_OK
          and b.value() == b.status(), b.value().hex())

    resp.resp = bytes([0x02])                       # FLG reads 0x02 every time
    b.mark()
    rc = b.write(req(PARTIAL, NO_RESET | SAMPLE | SAMPLE_FLG, 0xFF, f2))
    t_flg = b.run_to_idle(PARTIAL_MS + 500)
    w, toks = b.words()
    st = b.status()
    ev = b.events_sampled()
    nread = sum(1 for t in decode(b.events())[0] if t.kind == "badword")
    check("partial SAMPLE|SAMPLE_FLG: the job's words and duration unchanged, one FLG read "
          "per sample", rc == ATT_OK and w == ref and t_flg == t_plain and nread == 51
          and (st[23] | st[24] << 8) == 51, f"{t_flg} {nread}")
    check("FLG events: valid, value 0x02, first and last only (no change)",
          [(t, i, f) for t, i, f in ev] == [(0, 0x06, 2), (2500, 0x0A, 2)], str(ev))
    resp.resp = b""

    rc = b.write(req(FULL, SAMPLE, 0xFF, f2))
    t_full = b.run_to_idle(FULL_MS + 1000)
    st = b.status()
    ev = b.events_sampled()
    check("full SAMPLE: 2 x 83 samples, events first/last of pass 1 and pass 2 (bit4)",
          (st[23] | st[24] << 8) == 166 and [(t, i) for t, i, _ in ev] ==
          [(0, 0x04), (4100, 0x08), (0, 0x14), (4100, 0x18)], f"{st[23] | st[24] << 8} {ev}")
    fref, _ = b.reference(f2, True)
    b.mark()
    b.write(req(FULL, 0, 0xFF, f2))
    check("full SAMPLE: same duration as a full without sampling",
          b.run_to_idle(FULL_MS + 1000) == t_full, f"{t_full}")

    print("\n== DEEP_SLEEP: 07 A5 after the final POF; only a reset wakes the panel ==")
    dslp = [("cmd", 0x07), ("data", 0xA5)]
    rc, w, toks, pev = b.job(req(PARTIAL, DEEP_SLEEP, 0xFF, f2), PARTIAL_MS + 300)
    st = b.status()
    check("partial DEEP_SLEEP: the old production partial, then 07 A5 as the last words",
          rc == ATT_OK and w == ref + dslp, f"{rc:#x} {len(w)} vs {len(ref) + 2}: {w[-5:]}")
    check("status: done, flags 0x10, panel byte bit0 (deep sleep)",
          st[2] == 1 and st[7] == DEEP_SLEEP and st[9] & 1, st.hex())
    b.mark()
    n_rej = st[5]
    rc = b.write(req(PARTIAL, NO_RESET, 0xFF, f2))
    st = b.status()
    check("NO_RESET partial while in deep sleep: ATT 0x80, result 7, nothing driven",
          rc == ATT_ERR_APP and st[2] == 7 and st[5] == n_rej + 1 and st[9] & 1
          and not b.pin_events(), f"{rc:#x} {st.hex()}")
    rc = b.write(req(PARTIAL, NO_RESET | DEEP_SLEEP, 0xFF, f2))
    check("NO_RESET|DEEP_SLEEP partial in deep sleep: also refused", rc == ATT_ERR_APP, f"{rc:#x}")
    b.mark()
    rc = b.write(rreq(0x70, 1))
    st = b.status()
    check("read in deep sleep: ATT 0x80, result 7, nothing driven",
          rc == ATT_ERR_APP and st[2] == 7 and not b.pin_events(), f"{rc:#x} {st.hex()}")
    rc, w, toks, pev = b.job(req(PARTIAL, 0, 0xFF, f2), PARTIAL_MS + 300)
    st = b.status()
    check("partial with reset after DSLP (sanity): accepted, old production words, a reset pulse, "
          "panel awake again", rc == ATT_OK and w == ref and resets(toks) == 1 and not st[9] & 1,
          f"{rc:#x} {st.hex()}")
    rc, w, toks, pev = b.job(req(PARTIAL, NO_RESET, 0xFF, f2), PARTIAL_MS + 300)
    check("NO_RESET partial after the reset: accepted again", rc == ATT_OK and w == ref, f"{rc:#x}")
    # both references first: they drive the pins, which the clear and the full have to do themselves
    fref, _ = b.reference(f1, True)
    cref, _ = b.reference(bytes(17), True)
    rc, w, toks, pev = b.job(req(FULL, DEEP_SLEEP | RELEASE, 0xFF, f1), FULL_MS + 500)
    check("full DEEP_SLEEP|RELEASE: production full + 07 A5, then pins released",
          rc == ATT_OK and w == fref + dslp and released(pev), f"{rc:#x} {len(w)}")
    check("panel in deep sleep after the full", b.status()[9] & 1, b.status().hex())
    rc, w, toks, pev = b.job(req(CLEAR, DEEP_SLEEP | RELEASE), FULL_MS + 500)
    pulses = resets_seen(toks)
    check("clear DEEP_SLEEP|RELEASE from deep sleep, pins released: accepted, both resets reach "
          "the panel, clear words + 07 A5, then pins released",
          rc == ATT_OK and w == cref + dslp and len(pulses) == 2 and released(pev)
          and b.status()[9] & 1, f"{rc:#x} {pulses}")
    rc, w, toks, pev = b.job(req(FULL, 0, 0xFF, f1), FULL_MS + 500)
    pulses = resets_seen(toks)
    check("full without flags from deep sleep, pins released: both resets reach the panel, no 07, "
          "panel awake, pins stay driven", rc == ATT_OK and w == fref and len(pulses) == 2
          and not any_input_mode(pev) and not b.status()[9] & 1, f"{rc:#x} {pulses}")

    print("\n== bad requests ==")
    n_rej = b.status()[5]
    cases = [("partial, 19 bytes", req(PARTIAL, 0, 0xFF, bytes(16)), ATT_ERR_LEN),
             ("partial PLANE2, 20 bytes", req(PARTIAL, PLANE2, 0xFF, bytes(17)), ATT_ERR_LEN),
             ("partial, SAMPLE_FLG without SAMPLE", req(PARTIAL, SAMPLE_FLG, 0xFF, bytes(17)),
              ATT_ERR_APP),
             ("partial, FLG_DUMMY without SAMPLE_FLG", req(PARTIAL, SAMPLE | FLG_DUMMY, 0xFF,
                                                         bytes(17)), ATT_ERR_APP),
             ("read of DRF 0x12 (not on the read list)", rreq(0x12, 1), ATT_ERR_APP),
             ("read of PON 0x04", rreq(0x04, 1), ATT_ERR_APP),
             ("read n = 0", rreq(0x70, 0), ATT_ERR_APP),
             ("read n = 9", rreq(0x70, 9), ATT_ERR_APP),
             ("read, unknown rflags", rreq(0x70, 1, 0x04), ATT_ERR_APP),
             ("read, 3 bytes", rreq(0x70, 1)[:3], ATT_ERR_LEN),
             ("select page 4 (3 pages of 8 events)", bytes([SELECT, 4]), ATT_ERR_APP),
             ("select, 3 bytes", bytes([SELECT, 1, 0]), ATT_ERR_LEN),
             ("clear with NO_PON", req(CLEAR, NO_PON), ATT_ERR_APP),
             ("full with NO_RESET", req(FULL, NO_RESET, 0xFF, bytes(17)), ATT_ERR_APP),
             ("full pad 00", req(FULL, 0, 0x00, bytes(17)), ATT_ERR_APP),
             ("clear with a frame", req(CLEAR, 0, 0xFF, bytes(17)), ATT_ERR_LEN),
             ("mode 0", req(0, 0, 0xFF, bytes(17)), ATT_ERR_APP),
             ("2 bytes", b"\x01\x00", ATT_ERR_LEN)]
    b.mark()
    for name, v, want_rc in cases:
        rc = b.write(v)
        check(f"{name}: ATT {want_rc:#04x}", rc == want_rc, f"{rc:#x}")
    st = b.status()
    check("bad requests: counted, result 3, nothing driven",
          st[5] == n_rej + len(cases) and st[2] == 3 and not b.pin_events(), st.hex())
    d = r.diag()
    check("DIAG: raw test jobs never counted as e-ink refresh waits (counters as after the "
          "face job)", (d["busy_end"], d["cap_end"], d["not_armed"]) == face_waits,
          f"{(d['busy_end'], d['cap_end'], d['not_armed'])} vs {face_waits}")
    check("the panel's pins are driven in every word", not b.loose, "; ".join(b.loose[:2]))
    finish(b.u)
    if VERBOSE:
        for line in group_lines(toks)[:40]:
            print("    " + line)


def main():
    print(f"build under test: {build_id()}")
    if is_minimal():
        print("MINIMAL image: no display code, nothing to test")
        print("\n0/0 checks passed")
        return 0
    if our_elf().has("app_main_eink_test_write"):
        scenario_einktest()
    else:
        scenario_production()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    print(f"build under test: {build_id()}")
    for name, _, detail in failed:
        print(f"FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
