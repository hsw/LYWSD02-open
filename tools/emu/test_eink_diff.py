# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""Differential test of the e-ink bus: stock firmware vs our driver, both in Unicorn.

Both run on the same GPIO model; the wire is captured as level changes of
P1_0 (CS), P2_3 (SDA), P2_4 (SCL), P2_2 (RST) and P1_1 (BS), plus pin-mode changes,
busy-wait markers and timer waits, then decoded into 9-bit words (D/C + 8 bits,
sampled on SCL rising edges while CS is low, one word per CS frame).

Stock (stock/chameleon_plus_wf.img, loaded at 0x07FC0000):
  * __scatterload runs until main (Keil RW/ZI init); panel type byte = 0 (WF);
    disp_t0_load_lut_from_cfg copies the LUTs; disp_init (+ its boot clear) runs once;
  * frame content via the stock setters: disp_set_time(12, 34, 0),
    disp_update_measurement(2010 = 20.10 C, 58 %), disp_set_temp_unit(0);
  * "wake" = disp_panel_reset() (what the stock set_pad_functions does on each wake-up),
    then disp_refresh_dispatch(); a full refresh is forced via ctx+0x12 (the flag that
    disp_set_time sets at :00/:30);
  * stubs: app_easy_timer records (delay x 10 ms, callback) and the harness calls the
    callback after advancing a fake clock; disp_t0_delay(N) / disp_t0_long_delay(N) return
    immediately and are recorded as (N+1) x 14 cycles / (N+1) x 0x898 x 5 cycles at
    16 MHz (cycle counts of the two busy loops, Cortex-M0); arch_printf captured.
Ours (fw/out/lywsd02-open.elf): what app_main.c display_start() does: eink_init(NULL),
  eink_job_start(frame, full), then eink_job_step() until 0, the returned value being the
  timer wait; frame from eink_state_to_raw() + eink_raw_render() with the same content;
  eink_release_pins() at the end (APP_EINK_RELEASE_PINS). The panel was configured once
  with eink_default_config/eink_init(&cfg) as app_main_periph_init does. hal_delay_us/ms are
  recorded, not executed. One job for all updates, zeroed first, as the app's retained
  eink_job: its prev starts all off (stock's boot clear left the panel all off too).

Expected difference: our partial writes the controller's old plane first, 1C[prev, FF]
right before 18 (eink_job_step: our reset before every update wipes that plane, stock never
resets between partials; docs/eink-controller.md §6). The partial's word stream must be
stock's with exactly that plane inserted, prev being the frame of the previous update
(all off after boot, the 12:34 frame after the full). Full refreshes stay identical. The
reset pulses differ as before (markers, not words).

Run: uv run --script tools/emu/test_eink_diff.py [-v]
"""
from __future__ import annotations

import difflib
import sys
from dataclasses import dataclass

from emu_core import SYSRAM_BASE, Emu, dwarf_lookup, load_stock_functions, pack_struct
from fwboard import ELF_PATH, STOCK_IMG_PATH, build_id, fcall, new_emu, our_elf, elf_payload

VERBOSE = "-v" in sys.argv
PINS = {(1, 0): "CS", (1, 1): "BS", (2, 2): "RST", (2, 3): "SDA", (2, 4): "SCL", (0, 7): "AUX"}
CPU_HZ = 16_000_000

# stock RAM (docs/eink-controller.md, confirmed by these runs)
ST_PANEL_TYPE = 0x07FD1A4C
ST_CTX = 0x07FD46D0
ST_STATE = 0x07FD4700          # 30-byte raw state (ctx + 0x30)
ST_SHADOW = 0x07FD473F         # last rendered 17-byte frame


# ------------------------------------------------------------------------------------
# decoding
# ------------------------------------------------------------------------------------

@dataclass
class Tok:
    kind: str        # cmd / data / reset / bs / wait / delay / pins / badword
    val: object
    t_us: float

    def proto(self) -> str:
        if self.kind in ("cmd", "data"):
            return f"{self.kind[0].upper()} {self.val:02X}"
        if self.kind == "wait":
            return f"WAIT {self.val} ms"
        if self.kind == "delay":
            return "DELAY"
        if self.kind == "reset":
            return "RESET"
        return f"{self.kind.upper()} {self.val}"


def decode(events) -> tuple[list[Tok], dict]:
    lv = {n: 0 for n in PINS.values()}
    if events and events[0][0] == "levels":          # latch levels at capture start
        lv.update(events[0][1])
    t = 0.0
    toks: list[Tok] = []
    bits: list[int] | None = None
    rst_low_t = 0.0 if lv["RST"] == 0 else None        # low since the capture started
    widths = {"scl_high": [], "scl_low": [], "rst_low": []}
    last_scl = 0.0
    pending_modes: list[str] = []
    gap = 0.0                                   # busy-wait time since the last word

    def flush_modes():
        if pending_modes:
            toks.append(Tok("pins", ",".join(pending_modes), t))
            pending_modes.clear()

    for ev in events:
        k = ev[0]
        if k == "delay_us":
            t += ev[1]
            if bits is None:
                gap += ev[1]
            continue
        if k == "wait_ms":
            flush_modes()
            toks.append(Tok("wait", ev[1], t))
            t += ev[1] * 1000
            gap = 0.0
            continue
        if k == "mode":
            _, port, pin, m = ev
            if (port, pin) in PINS:
                pending_modes.append(f"{PINS[(port, pin)]}={'out' if (m & 0x300) == 0x300 else 'in'}")
            continue
        if k != "gpio":
            continue
        _, port, pin, level = ev
        name = PINS.get((port, pin))
        if name is None:
            continue
        flush_modes()
        lv[name] = level
        if name == "CS":
            if level == 0:
                if gap >= 100:
                    toks.append(Tok("delay", gap, t))
                gap = 0.0
                bits = []
            elif bits is not None:
                if len(bits) == 9:
                    v = 0
                    for b in bits[1:]:
                        v = (v << 1) | b
                    toks.append(Tok("data" if bits[0] else "cmd", v, t))
                elif bits:
                    toks.append(Tok("badword", "".join(map(str, bits)), t))
                bits = None
                gap = 0.0
        elif name == "SCL":
            if level == 1:
                if bits is not None:
                    bits.append(lv["SDA"])
                widths["scl_low"].append(t - last_scl)
            else:
                widths["scl_high"].append(t - last_scl)
            last_scl = t
        elif name == "RST":
            if level == 0:
                rst_low_t = t
            elif rst_low_t is not None:
                widths["rst_low"].append(t - rst_low_t)
                toks.append(Tok("reset", round(t - rst_low_t, 1), t))
                rst_low_t = None
        elif name == "BS":
            toks.append(Tok("bs", level, t))
    flush_modes()
    return toks, widths


def group_lines(toks: list[Tok], with_timing=False) -> list[str]:
    """One line per command with its data bytes; markers on their own lines."""
    out: list[str] = []
    cur = None
    for tk in toks:
        if tk.kind == "data" and cur is not None:
            cur.append(f"{tk.val:02X}")
            continue
        if tk.kind == "delay" and cur is not None:
            cur.append(f"<{tk.val / 1000:.1f}ms>" if with_timing else "<delay>")
            continue
        if cur is not None:
            out.append(" ".join(cur))
            cur = None
        if tk.kind == "cmd":
            cur = [f"CMD {tk.val:02X}:"]
        elif tk.kind == "data":
            out.append(f"DATA {tk.val:02X} (no command)")
        elif tk.kind == "reset":
            out.append(f"RESET pulse ({tk.val:.0f} us low)" if with_timing else "RESET pulse")
        elif tk.kind == "delay":
            out.append(f"busy-wait {tk.val / 1000:.1f} ms" if with_timing else "busy-wait")
        elif tk.kind == "wait":
            out.append(f"timer wait {tk.val} ms")
        elif tk.kind == "bs":
            out.append(f"BS(P1_1)={tk.val}")
        elif tk.kind == "pins":
            out.append(f"pin modes: {tk.val}")
        else:
            out.append(f"{tk.kind} {tk.val}")
    if cur is not None:
        out.append(" ".join(cur))
    return out


def start_capture(e: Emu):
    e.events.clear()
    e.events.append(("levels", {n: e.gpio.level(p, i) for (p, i), n in PINS.items()}))


# ------------------------------------------------------------------------------------
# stock
# ------------------------------------------------------------------------------------

class Stock:
    def __init__(self):
        F = load_stock_functions()
        self.F = F
        img = STOCK_IMG_PATH.read_bytes()
        e = Emu()
        e.load_raw(SYSRAM_BASE, img[64:])
        e.stack_top = e.u32(SYSRAM_BASE)
        e.stub_printf(F["arch_printf"])
        e.stub(F["arch_printf_process"], "arch_printf_process", lambda _e: 0)
        e.run_until(F["__scatterload"], F["main"])
        self.timers: list[tuple[int, int]] = []

        def easy_timer(em: Emu):
            delay, cb = em.arg(0), em.arg(1)
            self.timers.append((delay * 10, cb))
            return len(self.timers) & 0xFF or 1
        e.stub(F["app_easy_timer"], "app_easy_timer", easy_timer)
        lit = (F["disp_t0_long_delay"] + 2 + 4) & ~3        # ldr r3, [pc, #0x3b4]
        self.long_iters = e.u32(lit + 0x3B4)

        def short_delay(em: Emu):
            n = em.arg(0)
            em.events.append(("delay_us", (n + 1) * 14 * 1e6 / CPU_HZ, "short", n))
        def long_delay(em: Emu):
            n = em.arg(0)
            em.events.append(("delay_us", (n + 1) * self.long_iters * 5 * 1e6 / CPU_HZ, "long", n))
        e.stub(F["disp_t0_delay"], "disp_t0_delay", short_delay)
        e.stub(F["disp_t0_long_delay"], "disp_t0_long_delay", long_delay)
        self.e = e
        e.w8(ST_PANEL_TYPE, 0)
        self.call("disp_t0_load_lut_from_cfg")

    def call(self, name, *args):
        return self.e.call(self.F[name], *args)

    def run_timers(self, limit=50):
        n = 0
        while self.timers:
            ms, cb = self.timers.pop(0)
            self.e.events.append(("wait_ms", ms))
            self.e.now_us += ms * 1000
            self.e.call(cb)
            n += 1
            if n > limit:
                raise RuntimeError("stock timer chain does not end")

    def boot(self):
        start_capture(self.e)
        self.call("disp_init")
        self.run_timers()
        return list(self.e.events)

    def set_content(self, hour, minute, t_centi, rh, fahrenheit=False):
        self.call("disp_set_time", hour, minute, 0)
        self.call("disp_update_measurement", t_centi & 0xFFFFFFFF, rh, 0, 0)
        self.call("disp_set_temp_unit", 1 if fahrenheit else 0)

    def update(self, full: bool):
        e = self.e
        start_capture(e)
        busy = e.u8(ST_CTX + 0x14)
        assert busy == 0, "stock display still busy"
        self.call("disp_panel_reset")            # wake-up: set_pad_functions -> panel reset
        if full:
            e.w8(ST_CTX + 0x12, 1)
        e.w8(ST_CTX + 0x0A, 1)                   # redraw requested
        started = self.call("disp_refresh_dispatch")
        assert started == 1, "dispatcher did not start an update"
        self.run_timers()
        return list(e.events)

    def raw_state(self) -> bytes:
        return self.e.read(ST_STATE, 30)

    def shadow(self) -> bytes:
        return self.e.read(ST_SHADOW, 17)


# ------------------------------------------------------------------------------------
# ours
# ------------------------------------------------------------------------------------

class Ours:
    def __init__(self):
        elf = our_elf()
        e = new_emu(elf_payload(elf), None)
        self.e = e
        structs, _ = dwarf_lookup(ELF_PATH, ("eink.c",), structs=("eink_state_t", "eink_config_t",
                                                                  "eink_job_t"))
        self.layout = structs
        cfg = e.alloc(structs["eink_config_t"]["__size__"][0])
        fcall(e, "eink_default_config", cfg)
        rc = fcall(e, "eink_init", cfg)            # app_main_periph_init
        assert rc == 0
        jsize = structs["eink_job_t"]["__size__"][0]
        self.job = e.alloc(jsize)
        e.write(self.job, bytes(jsize))            # retained, zeroed at boot: prev all off
        self.prev_off = structs["eink_job_t"]["prev"][0]

    def prev(self) -> bytes:
        return self.e.read(self.job + self.prev_off, 17)

    def render(self, hour, minute, temp_dc, rh, fahrenheit=False, face=1):
        e = self.e
        st = pack_struct(self.layout["eink_state_t"], dict(
            show_clock=1, hour=hour, minute=minute, show_temp=1, temp_dc=temp_dc,
            fahrenheit=int(fahrenheit), show_humidity=1, humidity=rh, face=face,
            battery=0, ble_icon=0))
        sp = e.alloc(len(st))
        e.write(sp, st)
        raw = e.alloc(32)
        frame = e.alloc(20)
        fcall(e, "eink_state_to_raw", sp, raw)
        fcall(e, "eink_raw_render", raw, frame)
        self.frame_addr = frame
        return e.read(raw, 30), e.read(frame, 17)

    def update(self, full: bool, frame: bytes | None = None):
        e = self.e
        if frame is not None:
            e.write(self.frame_addr, frame)
        start_capture(e)
        fcall(e, "eink_init", 0)                   # display_start(): eink_init(NULL)
        fcall(e, "eink_job_start", self.job, self.frame_addr, 1 if full else 0)
        for _ in range(20):
            ms = fcall(e, "eink_job_step", self.job)
            if ms == 0:
                break
            e.events.append(("wait_ms", ms))
        fcall(e, "eink_release_pins")              # APP_EINK_RELEASE_PINS
        return list(e.events)


# ------------------------------------------------------------------------------------

def with_old_plane(words: list[str], prev: bytes) -> list[str]:
    """Stock's word stream with our partial's extra plane, 1C[prev, FF], right before 18."""
    i = words.index("C 18")
    return words[:i] + ["C 1C"] + [f"D {b:02X}" for b in prev] + ["D FF"] + words[i:]


def compare(title: str, ev_stock, ev_ours, old_plane: bytes | None = None) -> bool:
    """old_plane: a partial, ours must be stock + 1C[old_plane, FF] before 18."""
    ts, ws = decode(ev_stock)
    to, wo = decode(ev_ours)
    print(f"\n== {title} ==")
    bad = [t for t in ts + to if t.kind == "badword"]
    if bad:
        print(f"  malformed bus frames: {bad[:4]}")
    ls, lo = group_lines(ts), group_lines(to)
    words_s = [t.proto() for t in ts if t.kind in ("cmd", "data")]
    words_o = [t.proto() for t in to if t.kind in ("cmd", "data")]
    print(f"  stock: {len(words_s)} words, ours: {len(words_o)} words")
    if old_plane is None:
        same_words = words_s == words_o
        print(f"  command/data word stream: {'IDENTICAL' if same_words else 'DIFFERENT'}")
    else:
        same_words = "C 18" in words_s and words_o == with_old_plane(words_s, old_plane)
        print(f"  command/data word stream: stock + 1C[{old_plane.hex()}, FF] before 18: "
              f"{'AS EXPECTED' if same_words else 'DIFFERENT'}")
        if words_s == words_o:
            print("  (identical to stock: the 1C plane is missing)")
    diff = list(difflib.unified_diff(ls, lo, "stock", "ours", lineterm="", n=1))
    if diff:
        print("  sequence diff incl. resets / waits / busy-waits / pin modes (- stock, + ours):")
        for line in diff:
            if line.startswith(("---", "+++")):
                continue
            print("    " + line[:160])
    else:
        print("  full sequence (incl. markers): IDENTICAL")
    # timing of aligned markers
    def marks(toks, kind):
        return [t.val for t in toks if t.kind == kind]
    for kind, unit, scale in (("delay", "ms", 1e-3), ("wait", "ms", 1), ("reset", "us", 1)):
        a, b = marks(ts, kind), marks(to, kind)
        if a or b:
            pairs = ", ".join(f"{x * scale:.2f}/{y * scale:.2f}" for x, y in zip(a, b))
            print(f"  {kind:5} stock/ours ({unit}): {pairs}" + (f"  (counts {len(a)} vs {len(b)})" if len(a) != len(b) else ""))
    for k in ("scl_high", "scl_low"):
        if ws[k] and wo[k]:
            print(f"  {k}: stock {min(ws[k]):.1f}..{max(ws[k]):.1f} us, ours {min(wo[k]):.1f}..{max(wo[k]):.1f} us"
                  " (busy-wait time only, instruction time not counted)")
    if VERBOSE:
        print("  --- stock trace ---")
        for line in group_lines(ts, True):
            print("    " + line[:200])
        print("  --- our trace ---")
        for line in group_lines(to, True):
            print("    " + line[:200])
    return same_words


def main():
    if not STOCK_IMG_PATH.is_file():
        print(f"SKIP: no stock image at {STOCK_IMG_PATH} (STOCK_IMG=<path>); nothing to compare with")
        return 0
    print(f"build under test: {build_id()}")
    stock = Stock()
    boot_ev = stock.boot()
    print(f"stock disp_init + boot clear ran ({len(decode(boot_ev)[0])} tokens); printf: {stock.e.printf[-2:]}")
    stock.set_content(12, 34, 2010, 58)
    ev_sp = stock.update(full=False)
    s_raw, s_frame = stock.raw_state(), stock.shadow()

    ours = Ours()
    o_raw, o_frame = ours.render(12, 34, 201, 58)
    print(f"\nframe content 12:34, 20.1 C, 58 %, comfortable face, no battery/BLE icon")
    print(f"  stock raw state : {s_raw.hex(' ')}")
    print(f"  our raw state   : {o_raw.hex(' ')}")
    print(f"  stock frame     : {s_frame.hex(' ')}")
    print(f"  our frame       : {o_frame.hex(' ')}")
    frames_equal = s_frame == o_frame
    print(f"  rendered frame: {'IDENTICAL' if frames_equal else 'DIFFERENT'}"
          f"; raw state: {'IDENTICAL' if s_raw == o_raw else 'DIFFERENT'}")

    prev0 = ours.prev()
    ok_p = compare("partial update (minute tick), first after boot", ev_sp,
                   ours.update(full=False), old_plane=prev0)
    print(f"  our prev before: {prev0.hex()} (all off: {prev0 == bytes(17)}), after: "
          f"{'= frame' if ours.prev() == o_frame else ours.prev().hex()}")
    ok_p = ok_p and prev0 == bytes(17) and ours.prev() == o_frame
    ev_sf = stock.update(full=True)
    ok_f = compare("full refresh (:00/:30)", ev_sf, ours.update(full=True))
    ok_f = ok_f and ours.prev() == o_frame
    # a second partial (12:35): our old plane = the 12:34 frame the full left on the panel
    stock.set_content(12, 35, 2010, 58)
    ev_sp2 = stock.update(full=False)
    o_raw2, o_frame2 = ours.render(12, 35, 201, 58)
    ok_p2 = stock.shadow() == o_frame2 and o_frame2 != o_frame
    print(f"\nframe content 12:35: rendered frame {'IDENTICAL' if ok_p2 else 'DIFFERENT'}")
    ok_p2 = compare("partial update after the full (12:35)", ev_sp2, ours.update(full=False),
                    old_plane=o_frame) and ok_p2 and ours.prev() == o_frame2
    # stock boot clear vs our full refresh of an all-off frame (eink_clear semantics)
    ok_c = compare("stock boot clear vs our full refresh of an all-off frame",
                   boot_ev, ours.update(full=True, frame=bytes(17)))

    print("\nsummary:")
    print(f"  rendered frame identical: {frames_equal}")
    print(f"  partial word stream (stock + 1C[all off, FF] before 18) identical: {ok_p}")
    print(f"  full word stream identical: {ok_f}")
    print(f"  second partial word stream (stock + 1C[12:34 frame, FF] before 18) identical: {ok_p2}")
    print(f"  clear vs all-off full: {ok_c} (informative: our firmware never sends the stock clear)")
    print(f"build under test: {build_id()}")
    return 0 if (frames_equal and ok_p and ok_f and ok_p2) else 1


if __name__ == "__main__":
    sys.exit(main())
