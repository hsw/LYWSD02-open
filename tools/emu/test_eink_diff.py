# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""Differential test of the e-ink bus: stock firmware vs our driver, both in Unicorn, one
comparison per panel type stock drives: 0 WF, 1 LN, 2 W2, 3 W3, 6 A1 (--types,
default: those our driver has a sequence for).

Both run on the same GPIO model; the wire is captured as level changes of the panel pins
(PINS, for A1 PINS_A1) plus pin-mode changes, busy-wait markers and timer waits, then
decoded into 9-bit words (D/C + 8 bits, sampled on SCL rising edges while CS is low, one
word per CS frame). P0_7 (BUSY) reads high = idle on both sides.

Stock (stock/chameleon_plus_wf.img, loaded at 0x07FC0000):
  * __scatterload runs until main (Keil RW/ZI init); panel type byte = the type;
    disp_t0_load_lut_from_cfg copies the LUTs (WF, W2, W3); disp_init (+ its boot clear)
    runs once;
  * frame content via the stock setters: disp_set_time(12, 34, 0),
    disp_update_measurement(2010 = 20.10 C, 58 %), disp_set_temp_unit(0);
  * "wake" = disp_panel_reset() (what the stock set_pad_functions does on each wake-up),
    then disp_refresh_dispatch(); a full refresh is forced via ctx+0x12 (the flag that
    disp_set_time sets at :00/:30). On a clock the pad latch hides the wake-up pulse from
    the panel (docs/eink-controller.md §2): for LN and A1 it is left out of the capture,
    for WF, W2 and W3 it is shown;
  * stubs: app_easy_timer records (delay x 10 ms, callback); the harness runs the callbacks
    in the order they are due (equal times: in the order they were started) and advances a
    fake clock, which busy-waits do not move. The busy-waits return immediately and are
    recorded with the cycle counts of their loops at 16 MHz (Cortex-M0);
    arch_printf captured.
Ours (fw/out/lywsd02-open.elf): what app_main.c display_start() does: eink_init(NULL),
  eink_job_start(frame, full), then eink_job_step() until 0, the returned value being the
  timer wait; frame from eink_state_to_raw() + eink_raw_render() with the same content;
  eink_release_pins() at the end (APP_EINK_RELEASE_PINS). The panel was configured once
  with eink_default_config/eink_init(&cfg) as app_main_periph_init does. hal_delay_us/ms are
  recorded, not executed. One job for all updates, zeroed first, as the app's retained
  eink_job: its prev starts all off (stock's boot clear left the panel all off too).

Expected on WF, W2, W3: our partial writes the controller's old plane first, 1C[prev, FF]
right before 18 (eink_job_step: our reset before every update wipes that plane, stock never
resets between partials; docs/eink-controller.md §6). The partial's word stream must be
stock's with exactly that plane inserted, prev being the frame of the previous update
(all off after boot, the 12:34 frame after the full). Full refreshes stay identical, and so
do the timer waits. The number of reset pulses differs, their length must not.

Expected on LN, A1: words, reset pulses and timer waits as stock's, nothing inserted. The
first job after eink_init(&cfg) is a full refresh even if a partial is asked for. In A1's
full refresh stock ends the update before the power-down, which a separate timer sends;
only there the wait after the last word is not compared.

Expected on every type: busy-waits before each word, reset and timer wait, the length of the
reset pulses, of the words and of the SCL phases in them, from the CS edge at the start to the
one at the end, about as long as stock's (near()), and SCL at stock's level at both CS edges; in
every word, reset and timer wait the same pins driven as stock, with the same levels, from its
start to its end, on those that hold one (pin_states()). A word on the latch of a pin that is an
input does not count. Between updates stock leaves the pins driven on every type; ours are
inputs then on WF, W2 and W3.

Render sweep, every type: each state byte over all its values, on an empty and on a full
face, through stock's renderer and eink_raw_render(). For speed this stock instance hands
over whole bus words instead of pin edges; the 12:34 frame ties it to the wire. One known
difference: A1 draws glyph 17 as H, we as t like the other types (never shown).

Run: uv run --script tools/emu/test_eink_diff.py [-v] [--types 0,2,3]
"""
from __future__ import annotations

import argparse
import difflib
import sys
from dataclasses import dataclass, field

from emu_core import SYSRAM_BASE, Emu, dwarf_lookup, load_stock_functions, pack_struct
from fwboard import ELF_PATH, STOCK_IMG_PATH, build_id, fcall, new_emu, our_elf, elf_payload

VERBOSE = "-v" in sys.argv
PINS = {(1, 0): "CS", (1, 1): "BS", (2, 2): "RST", (2, 3): "SDA", (2, 4): "SCL", (0, 7): "AUX"}
BUS = ("CS", "SDA", "SCL")
PINS_A1 = {(2, 2): "CS", (1, 0): "SDA", (1, 1): "SCL", (2, 4): "RST", (0, 7): "AUX", (2, 3): "NC"}
CPU_HZ = 16_000_000


@dataclass(frozen=True)
class Panel:
    name: str
    render: str                  # stock's renderer: maps a 30-byte state, sends the frame
    pins: dict = field(default_factory=lambda: PINS)
    exact: bool = False          # number of resets as stock's too, no old plane inserted
    word_pins: str = "CS BS=1 RST=1 SDA SCL"      # Tok.pins of every word


PANELS = {
    0: Panel("WF", "disp_render_segments"),
    1: Panel("LN", "disp1_send_frame", exact=True),
    2: Panel("W2", "disp_render_segments"),
    3: Panel("W3", "disp_render_segments"),
    6: Panel("A1", "disp_t6_build_segment_buf", pins=PINS_A1, exact=True,
             word_pins="CS SDA SCL RST=1 NC=0"),
}

# stock RAM (docs/eink-controller.md, confirmed by these runs)
ST_PANEL_TYPE = 0x07FD1A4C
ST_CTX = 0x07FD46D0
ST_STATE = 0x07FD4700          # 30-byte raw state (ctx + 0x30)

# raw state bytes that hold a glyph; all others are flags
CELL_BYTES = (0x00, 0x01, 0x02, 0x03, 0x04, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0C, 0x0D, 0x0E)
GLYPH_OFF, GLYPH_H, GLYPH_T = 10, 12, 17
BATTERY_BYTE, FACE_BYTE = 0x14, 0x1D


# ------------------------------------------------------------------------------------
# decoding
# ------------------------------------------------------------------------------------

@dataclass
class Tok:
    kind: str        # cmd / data / reset / bs / wait / delay / pins / badword
    val: object
    t_us: float
    gap: float = 0.0  # cmd, data, reset, wait: busy-wait us since the one before it
    pins: str = ""    # cmd, data, reset, wait: the panel pins that were outputs all the time it
                      # took, and the level of those that hold one: "CS BS=1 RST=1 SDA SCL";
                      # "BS=1(moved)" if a pin did not hold its level all that time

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


WIDTHS = {"scl_high": "SCL high in a word", "scl_low": "SCL low in a word",
          "select": "CS low to the first SCL edge", "release": "last SCL edge to CS high",
          "word": "CS low of a word"}        # decode()[1]


def decode(events, pins=PINS) -> tuple[list[Tok], dict]:
    """events: a panel_state() first, then what the GPIO model and the stubs recorded. A pin
    set to input is not on the wire whatever its latch says: the tokens name the driven pins."""
    lv = {n: 0 for n in pins.values()}
    out: set[str] = set()
    if events and events[0][0] == "levels":          # panel_state() at capture start
        lv.update(events[0][1])
        out |= events[0][2]
    t = 0.0
    toks: list[Tok] = []
    bits: list[int] | None = None
    rst_low_t = 0.0 if lv["RST"] == 0 else None        # low since the capture started
    rst_gap = word_gap = 0.0
    # busy-wait us: SCL phases that begin and end inside a word, the ones CS cuts at its start
    # and end, CS low of each word; and the SCL level at both CS edges
    widths = {**{k: [] for k in WIDTHS}, "scl_ends": []}
    word_scl = 0
    last_scl: float | None = None               # last edge in this word
    pending_modes: list[str] = []
    gap = 0.0                                   # busy-wait time since the last word, reset or wait
    word_out: set[str] = set()                  # driven since CS went low, since RST went low
    rst_out: set[str] = set(out)
    word_moved: set[str] = set()                # level changed since CS went low, since RST did
    rst_moved: set[str] = set()
    word_t = 0.0

    def driven(names: set[str], moving: tuple[str, ...], moved: set[str] = frozenset()) -> str:
        return " ".join(n if n in moving else f"{n}={lv[n]}{'(moved)' if n in moved else ''}"
                        for n in pins.values() if n in names)

    def flush_gap() -> float:
        nonlocal gap
        g, gap = gap, 0.0
        if g >= 500:
            toks.append(Tok("delay", g, t))
        return g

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
            toks.append(Tok("wait", ev[1], t, flush_gap(), driven(out, ("SDA",))))
            t += ev[1] * 1000
            continue
        if k == "mode":
            _, port, pin, m = ev
            if (port, pin) in pins:
                name, is_out = pins[(port, pin)], (m & 0x300) == 0x300
                pending_modes.append(f"{name}={'out' if is_out else 'in'}")
                if not is_out:
                    for names in (out, word_out, rst_out):
                        names.discard(name)
                elif name not in out:
                    out.add(name)
                    if name == "RST" and lv["RST"] == 0:      # the pulse starts here
                        rst_low_t, rst_out, rst_moved = t, set(out), set()
            continue
        if k != "gpio":
            continue
        _, port, pin, level = ev
        name = pins.get((port, pin))
        if name is None:
            continue
        flush_modes()
        lv[name] = level
        word_moved.add(name)
        rst_moved.add(name)
        if name == "CS":
            if level == 0:
                word_gap = flush_gap()
                bits, word_out, word_moved, word_t = [], set(out), set(), t
                last_scl, word_scl = None, lv["SCL"]
            elif bits is not None:
                if len(bits) == 9:
                    v = 0
                    for b in bits[1:]:
                        v = (v << 1) | b
                    toks.append(Tok("data" if bits[0] else "cmd", v, t, word_gap,
                                    driven(word_out, BUS, word_moved)))
                    widths["word"].append(t - word_t)
                    widths["release"].append(t - last_scl)
                    widths["scl_ends"].append((word_scl, lv["SCL"]))
                elif bits:
                    toks.append(Tok("badword", "".join(map(str, bits)), t))
                bits = None
                gap = 0.0
        elif name == "SCL":
            if bits is None:
                continue
            if level == 1:
                bits.append(lv["SDA"])
            if last_scl is None:
                widths["select"].append(t - word_t)
            else:
                widths["scl_low" if level else "scl_high"].append(t - last_scl)
            last_scl = t
        elif name == "RST":
            if level == 0:
                rst_low_t, rst_gap, rst_out, rst_moved = t, flush_gap(), set(out), set()
            elif rst_low_t is not None:
                toks.append(Tok("reset", round(t - rst_low_t, 1), t, rst_gap,
                                driven(rst_out, ("RST", "SDA"), rst_moved)))
                rst_low_t, gap = None, 0.0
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


def panel_state(e: Emu, pins=PINS) -> tuple[str, dict[str, int], set[str]]:
    """What decode() starts from: the latch levels, and which panel pins are outputs."""
    return ("levels", {n: e.gpio.level(p, i) for (p, i), n in pins.items()},
            {n for (p, i), n in pins.items() if e.gpio.is_output(p, i)})


def start_capture(e: Emu, pins=PINS):
    e.events.clear()
    e.events.append(panel_state(e, pins))


def panel_idle(e: Emu):
    e.gpio.inputs[0] |= 0x80            # P0_7: BUSY released


def shown_frame(ptype: int, words: list[tuple[str, int]]) -> bytes:
    """The frame the last image write in `words` (kind, value) sends, in the driver's form:
    17 bytes, line k = 0x80 >> (k & 7) of byte k >> 3, 1 = black."""
    image = 0xA8 if ptype == 6 else 0x18
    at = max(i for i, w in enumerate(words) if w == ("cmd", image)) + 1
    n = 15 if ptype == 6 else 17
    data = [v for k, v in words[at:at + n] if k == "data"]
    assert len(data) == n, "image write is too short"
    if ptype == 6:                      # least significant bit first, 120 lines
        return bytes(int(f"{v:08b}"[::-1], 2) for v in data) + bytes(2)
    return bytes(v ^ 0xFF for v in data) if ptype == 1 else bytes(data)


# ------------------------------------------------------------------------------------
# stock
# ------------------------------------------------------------------------------------

class Stock:
    def __init__(self, ptype: int = 0, words_only: bool = False):
        """words_only: record whole bus words in self.words instead of driving the pins."""
        self.ptype, self.panel = ptype, PANELS[ptype]
        F = load_stock_functions()
        self.F = F
        img = STOCK_IMG_PATH.read_bytes()
        e = Emu()
        e.load_raw(SYSRAM_BASE, img[64:])
        e.stack_top = e.u32(SYSRAM_BASE)
        e.stub_printf(F["arch_printf"])
        e.stub(F["arch_printf_process"], "arch_printf_process", lambda _e: 0)
        e.run_until(F["__scatterload"], F["main"])
        self.timers: list[tuple[int, int, int]] = []       # (due us, start order, callback)
        self.n_timers = 0

        def easy_timer(em: Emu):
            delay, cb = em.arg(0), em.arg(1)
            self.n_timers += 1
            self.timers.append((em.now_us + delay * 10_000, self.n_timers, cb))
            return self.n_timers & 0xFF or 1
        e.stub(F["app_easy_timer"], "app_easy_timer", easy_timer)
        lit = (F["disp_t0_long_delay"] + 2 + 4) & ~3        # where the image keeps the loop count
        self.long_iters = e.u32(lit + 0x3B4)

        def short_delay(em: Emu):
            n = em.arg(0)
            em.events.append(("delay_us", (n + 1) * 14 * 1e6 / CPU_HZ, "short", n))
        def long_delay(em: Emu):
            n = em.arg(0)
            em.events.append(("delay_us", (n + 1) * self.long_iters * 5 * 1e6 / CPU_HZ, "long", n))
        def ms_delay(em: Emu):
            n = em.arg(0)
            em.events.append(("delay_us", n * 16_091 * 1e6 / CPU_HZ, "ms", n))
        e.stub(F["disp_t0_delay"], "disp_t0_delay", short_delay)
        e.stub(F["disp1_delay"], "disp1_delay", short_delay)
        e.stub(F["disp_t0_long_delay"], "disp_t0_long_delay", long_delay)
        e.stub(F["disp_t6_delay"], "disp_t6_delay", ms_delay)
        self.words: list[tuple[str, int]] = []
        if words_only:
            def word(em: Emu):
                self.words.append(("data" if em.arg(0) else "cmd", em.arg(1) & 0xFF))
            for name in ("disp_t0_send_word", "disp1_write"):
                e.stub(F[name], name, word)
            for name, kind in (("disp_t6_send_cmd", "cmd"), ("disp_t6_send_data", "data")):
                e.stub(F[name], name, lambda em, kind=kind: self.words.append((kind, em.arg(0) & 0xFF)))
        self.e = e
        panel_idle(e)
        e.w8(ST_PANEL_TYPE, ptype)
        if ptype in (0, 2, 3):
            self.call("disp_t0_load_lut_from_cfg")

    def call(self, name, *args):
        return self.e.call(self.F[name], *args)

    def run_timers(self, limit=50):
        n = 0
        while self.timers:
            first = min(self.timers)
            self.timers.remove(first)
            due, _, cb = first
            if due > self.e.now_us:
                self.e.events.append(("wait_ms", (due - self.e.now_us) // 1000))
                self.e.now_us = due
            self.e.call(cb)
            n += 1
            if n > limit:
                raise RuntimeError("stock timer chain does not end")

    def boot(self):
        start_capture(self.e, self.panel.pins)
        self.call("disp_init")
        self.run_timers()
        return list(self.e.events)

    def set_content(self, hour, minute, t_centi, rh, fahrenheit=False):
        self.call("disp_set_time", hour, minute, 0)
        self.call("disp_update_measurement", t_centi & 0xFFFFFFFF, rh, 0, 0)
        self.call("disp_set_temp_unit", 1 if fahrenheit else 0)

    def update(self, full: bool):
        e = self.e
        busy = e.u8(ST_CTX + 0x14)
        assert busy == 0, "stock display still busy"
        start_capture(e, self.panel.pins)
        self.call("disp_panel_reset")            # wake-up: set_pad_functions -> panel reset
        if self.panel.exact:                     # behind the closed pad latch: not captured
            hidden = {t.kind for t in decode(e.events, self.panel.pins)[0]}
            assert hidden <= {"reset", "pins", "bs", "delay"} and not self.timers, \
                f"the wake-up does more than reset the panel: {sorted(hidden)}, {len(self.timers)} timers"
            start_capture(e, self.panel.pins)
        if full:
            e.w8(ST_CTX + 0x12, 1)
        e.w8(ST_CTX + 0x0A, 1)                   # redraw requested
        started = self.call("disp_refresh_dispatch")
        assert started == 1, "dispatcher did not start an update"
        self.run_timers()
        return list(e.events)

    def raw_state(self) -> bytes:
        return self.e.read(ST_STATE, 30)

    def render(self, raw: bytes) -> bytes:
        """The frame stock sends for a raw state (words_only instance)."""
        self.words.clear()
        self.e.write(ST_STATE, raw)
        self.call(self.panel.render, ST_STATE)
        self.timers.clear()
        return shown_frame(self.ptype, self.words)


# ------------------------------------------------------------------------------------
# ours
# ------------------------------------------------------------------------------------

class Ours:
    def __init__(self, ptype: int = 0):
        self.pins = PANELS[ptype].pins
        elf = our_elf()
        e = new_emu(elf_payload(elf), None)
        self.e = e
        panel_idle(e)
        structs, _ = dwarf_lookup(ELF_PATH, ("eink.c",), structs=("eink_state_t", "eink_config_t",
                                                                  "eink_job_t"))
        self.layout = structs
        cfg = e.alloc(structs["eink_config_t"]["__size__"][0])
        fcall(e, "eink_default_config", cfg)
        off, size = structs["eink_config_t"]["panel"]
        e.write(cfg + off, ptype.to_bytes(size, "little"))
        # app_main_periph_init
        assert fcall(e, "eink_init", cfg) == 0, f"eink_init() refuses type {ptype}"
        jsize = structs["eink_job_t"]["__size__"][0]
        self.job = e.alloc(jsize)
        e.write(self.job, bytes(jsize))            # retained, zeroed at boot: prev all off
        self.prev_off = structs["eink_job_t"]["prev"][0]
        self.raw_buf, self.frame_buf = e.alloc(32), e.alloc(20)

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
        fcall(e, "eink_state_to_raw", sp, self.raw_buf)
        raw = e.read(self.raw_buf, 30)
        return raw, self.raw_render(raw)

    def raw_render(self, raw: bytes) -> bytes:
        self.e.write(self.raw_buf, raw)
        fcall(self.e, "eink_raw_render", self.raw_buf, self.frame_buf)
        return self.e.read(self.frame_buf, 17)

    def update(self, full: bool, frame: bytes | None = None):
        """frame: default the one rendered last."""
        e = self.e
        if frame is not None:
            e.write(self.frame_buf, frame)
        start_capture(e, self.pins)
        fcall(e, "eink_init", 0)                   # display_start(): eink_init(NULL)
        fcall(e, "eink_job_start", self.job, self.frame_buf, 1 if full else 0)
        for _ in range(20):
            ms = fcall(e, "eink_job_step", self.job)
            if ms == 0:
                break
            e.events.append(("wait_ms", ms))
        else:
            raise RuntimeError("our job does not end")
        fcall(e, "eink_release_pins")              # APP_EINK_RELEASE_PINS
        return list(e.events)


# ------------------------------------------------------------------------------------

def with_old_plane(words: list[str], prev: bytes) -> list[str]:
    """Stock's word stream with our partial's extra plane, 1C[prev, FF], right before 18."""
    i = words.index("C 18")
    return words[:i] + ["C 1C"] + [f"D {b:02X}" for b in prev] + ["D FF"] + words[i:]


def timeline(toks: list[Tok], open_end: bool = False) -> list[tuple[str, float]]:
    """(item, busy-wait us right before it): words, both ends of the resets and timer waits in
    order, neighbouring waits added up. The busy-wait before "RESET" is the length of the
    pulse. open_end: without a wait after the last word."""
    out: list[tuple[str, float]] = []
    ms, wait_gap = 0, 0.0
    for t in toks:
        if t.kind == "wait":
            ms += t.val
            wait_gap += t.gap
        elif t.kind in ("cmd", "data", "reset"):
            if ms:
                out.append((f"WAIT {ms} ms", wait_gap))
                ms, wait_gap = 0, 0.0
            if t.kind == "reset":
                out += [("RST low", t.gap), ("RESET", t.val)]
            else:
                out.append((t.proto(), t.gap))
    if ms and not open_end:
        out.append((f"WAIT {ms} ms", wait_gap))
    return out


def flow(toks: list[Tok], open_end: bool) -> list[str]:
    """The items of timeline(), a reset as one item."""
    return [x for x, _ in timeline(toks, open_end) if x != "RST low"]


def near(stock_us: float, ours_us: float) -> bool:
    """Our busy-wait does the job of stock's. Below 1 ms: at most 20 % shorter, at most 30 %
    longer (its loops of n+1 turns last 0.875 us a turn, ours count whole microseconds).
    From 1 ms on: within 2 %."""
    if stock_us >= 1000:
        return 0.98 * stock_us <= ours_us <= 1.02 * stock_us
    return 0.8 * stock_us - 1 <= ours_us <= 1.3 * stock_us + 1


def pin_states(ts: list[Tok], to: list[Tok]) -> list[str]:
    """Words, resets and timer waits during which we do not drive the pins stock drives then,
    or do not hold one of them (BS, RST, A1's unused one, the idle bus) at stock's level all
    the time."""
    bad: list[str] = []
    for what, kinds in (("word", ("cmd", "data")), ("reset", ("reset",)), ("timer wait", ("wait",))):
        want = {t.pins for t in ts if t.kind in kinds}
        want |= {w.replace("(moved)", "") for w in want}      # steady at the level stock ends at
        for k, t in enumerate(t for t in to if t.kind in kinds):
            if want and t.pins not in want:
                bad.append(f"pins driven in {what} {k + 1}: {t.pins or 'none'}, "
                           f"stock {' or '.join(sorted(want))}")
    return bad


def timing(ts: list[Tok], to: list[Tok], ws: dict, wo: dict, exact: bool, open_end: bool,
           old_plane: bool) -> list[str]:
    """What differs from stock in time: timer waits, busy-waits, reset pulses, bus clock. exact:
    item by item. Else ours needs a reset before every power-on, all of stock's length and
    followed by its pause, and our 1C plane has the busy-waits of the 18 plane after it."""
    ls, lo = timeline(ts, open_end), timeline(to, open_end)
    bad: list[str] = []
    if not exact:
        pulses = [us for x, us in ls if x == "RESET"], [us for x, us in lo if x == "RESET"]
        bad += [f"reset pulse {k + 1}: {us:.0f} us, stock {min(pulses[0]):.0f}"
                for k, us in enumerate(pulses[1]) if not near(min(pulses[0]), us)]
        pauses = [[l[k + 1][1] for k, (x, _) in enumerate(l[:-1]) if x == "RESET"] for l in (ls, lo)]
        bad += [f"pause after reset {k + 1}: {us:.0f} us, stock {min(pauses[0]):.0f}"
                for k, us in enumerate(pauses[1]) if not near(min(pauses[0]), us)]
        if [k for k, (x, _) in enumerate(lo) if x == "C 04" and (k == 0 or lo[k - 1][0] != "RESET")]:
            bad.append("no reset right before a power-on (04)")
        ls, lo = ([x for x in l if x[0] not in ("RST low", "RESET")] for l in (ls, lo))
        names = [x for x, _ in lo]
        if old_plane and "C 1C" in names:
            i = names.index("C 1C")
            bad += [f"busy-wait before word {k + 1} of the 1C plane: {a:.0f} us, 18 plane {b:.0f}"
                    for k, ((_, a), (_, b)) in enumerate(zip(lo[i:i + 19], lo[i + 19:i + 38]))
                    if not near(b, a)]
            del lo[i:i + 19]
    if [x for x, _ in ls] != [x for x, _ in lo]:
        waits = [[x for x, _ in l if x.startswith("WAIT")] for l in (ls, lo)]
        bad.append(f"order of words, resets and timer waits; timer waits: stock {waits[0]}, ours {waits[1]}")
    else:
        bad += [f"busy-wait before item {k + 1} ({x}): {b:.0f} us, stock {a:.0f}"
                for k, ((x, a), (_, b)) in enumerate(zip(ls, lo)) if not near(a, b)]
    for k, what in WIDTHS.items():
        if wo[k] and not (near(min(ws[k]), min(wo[k])) and near(max(ws[k]), max(wo[k]))):
            bad.append(f"{what}: {min(wo[k]):.1f}..{max(wo[k]):.1f} us, "
                       f"stock {min(ws[k]):.1f}..{max(ws[k]):.1f}")
    for at, what in enumerate(("falls", "rises")):
        stock, ours = ({ends[at] for ends in w["scl_ends"]} for w in (ws, wo))
        if ours - stock:
            bad.append(f"SCL when CS {what}: {sorted(ours)}, stock {sorted(stock)}")
    return bad


def compare(title: str, ev_stock, ev_ours, old_plane: bytes | None = None, pins=PINS,
            exact: bool = False, open_end: bool = False, times: bool = True) -> bool:
    """old_plane: a partial, ours must be stock + 1C[old_plane, FF] before 18. exact: as many
    resets as stock. Times must be stock's on every type (open_end: except a timer wait after
    the last word) unless times is off."""
    ts, ws = decode(ev_stock, pins)
    to, wo = decode(ev_ours, pins)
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
    late = timing(ts, to, ws, wo, exact, open_end, old_plane is not None) if times else []
    print(f"  {'resets, ' if exact else ''}timer waits, busy-waits, reset pulses, bus clock: "
          f"{'DIFFERENT' if late else 'AS STOCK' if times else 'not compared'}"
          + (" (wait after the last word not compared)" if open_end else ""))
    for line in late[:None if VERBOSE else 8]:
        print("    " + line)
    dirs = pin_states(ts, to)
    print(f"  pins driven in words, resets and timer waits: {'DIFFERENT' if dirs else 'AS STOCK'}")
    for line in dirs[:None if VERBOSE else 4]:
        print("    " + line)
    same = same_words and not bad and not late and not dirs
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
    for k, what in WIDTHS.items():
        if ws[k] and wo[k]:
            print(f"  {what}: stock {min(ws[k]):.1f}..{max(ws[k]):.1f} us, ours {min(wo[k]):.1f}..{max(wo[k]):.1f} us"
                  " (busy-wait time only, instruction time not counted)")
    if VERBOSE:
        print("  --- stock trace ---")
        for line in group_lines(ts, True):
            print("    " + line[:200])
        print("  --- our trace ---")
        for line in group_lines(to, True):
            print("    " + line[:200])
    return same


def sweep_states():
    """(raw state, state byte, value): each byte over its values, first with everything else
    off, then with everything else on (a byte that switched lines off would show there)."""
    lit = bytearray([1] * 30)
    for i in CELL_BYTES:
        lit[i] = 8
    lit[FACE_BYTE] = 4
    for base in (bytes([GLYPH_OFF] * 30), bytes(lit)):
        for i in range(30):
            for v in range(20) if i in CELL_BYTES else (*range(12), 255):
                raw = bytearray(base)
                raw[i] = v
                yield bytes(raw), i, v


def render_sweep(ptype: int, ours: Ours) -> tuple[bool, Stock]:
    stock = Stock(ptype, words_only=True)
    n = known = 0
    wrong: list[str] = []
    for raw, i, v in sweep_states():
        n += 1
        want, got = stock.render(raw), ours.raw_render(raw)
        if ptype == 6 and i in CELL_BYTES and v == GLYPH_T:      # stock draws H here
            as_h = raw[:i] + bytes([GLYPH_H]) + raw[i + 1:]
            if want != got and want == ours.raw_render(as_h):
                known += 1
                continue
        if want != got:
            wrong.append(f"S[{i:02X}]={v}: stock {want.hex()}, ours {got.hex()}")
    print(f"\nrender sweep: {n} states, {len(wrong)} wrong"
          + (f", {known} with the known difference (glyph {GLYPH_T}: stock H, ours t)" if known else ""))
    for line in wrong[:None if VERBOSE else 8]:
        print("  " + line)
    return not wrong, stock


def words_of(events, pins) -> list[tuple[str, int]]:
    return [(t.kind, t.val) for t in decode(events, pins)[0] if t.kind in ("cmd", "data")]


def compare_type(ptype: int) -> bool:
    panel = PANELS[ptype]
    pins, exact = panel.pins, panel.exact
    print(f"\n######## type {ptype} ({panel.name})")
    stock = Stock(ptype)
    boot_ev = stock.boot()
    print(f"stock disp_init + boot clear ran ({len(decode(boot_ev, pins)[0])} tokens); printf: {stock.e.printf[-2:]}")
    stock.set_content(12, 34, 2010, 58)
    ev_sp = stock.update(full=False)
    s_raw, s_frame = stock.raw_state(), shown_frame(ptype, words_of(ev_sp, pins))
    ev_sf = stock.update(full=True)
    stock.set_content(12, 35, 2010, 58)
    ev_sp2 = stock.update(full=False)
    s_frame2 = shown_frame(ptype, words_of(ev_sp2, pins))

    ours = Ours(ptype)
    o_raw, o_frame = ours.render(12, 34, 201, 58)
    print("\nframe content 12:34, 20.1 C, 58 %, comfortable face, no battery/BLE icon")
    print(f"  stock raw state : {s_raw.hex(' ')}")
    print(f"  our raw state   : {o_raw.hex(' ')}")
    print(f"  stock frame     : {s_frame.hex(' ')}")
    print(f"  our frame       : {o_frame.hex(' ')}")
    frames_equal = s_frame == o_frame
    print(f"  rendered frame: {'IDENTICAL' if frames_equal else 'DIFFERENT'}"
          f"; raw state: {'IDENTICAL' if s_raw == o_raw else 'DIFFERENT'}")

    ok_first = True
    if exact:
        ok_first = compare("first job after eink_init(&cfg), a partial asked for: a full refresh",
                           ev_sf, ours.update(full=False), pins=pins, exact=True, open_end=ptype == 6)
        ok_first = ok_first and ours.prev() == o_frame
    prev0 = ours.prev()
    ok_p = compare("partial update (minute tick)" + ("" if exact else ", first after boot"), ev_sp,
                   ours.update(full=False), old_plane=None if exact else prev0, pins=pins, exact=exact)
    print(f"  our prev before: {prev0.hex()} (all off: {prev0 == bytes(17)}), after: "
          f"{'= frame' if ours.prev() == o_frame else ours.prev().hex()}")
    ok_p = ok_p and (exact or prev0 == bytes(17)) and ours.prev() == o_frame
    ok_f = compare("full refresh (:00/:30)", ev_sf, ours.update(full=True), pins=pins, exact=exact,
                   open_end=ptype == 6)
    ok_f = ok_f and ours.prev() == o_frame
    # a second partial (12:35): our old plane = the 12:34 frame the full left on the panel
    o_raw2, o_frame2 = ours.render(12, 35, 201, 58)
    ok_p2 = s_frame2 == o_frame2 and o_frame2 != o_frame
    print(f"\nframe content 12:35: rendered frame {'IDENTICAL' if ok_p2 else 'DIFFERENT'}")
    ok_p2 = compare("partial update after the full (12:35)", ev_sp2, ours.update(full=False),
                    old_plane=None if exact else o_frame, pins=pins, exact=exact) and ok_p2 \
        and ours.prev() == o_frame2
    ok_c = None
    if not exact:
        # stock boot clear vs our full refresh of an all-off frame (eink_clear semantics)
        ok_c = compare("stock boot clear vs our full refresh of an all-off frame",
                       boot_ev, ours.update(full=True, frame=bytes(17)), pins=pins, times=False)
    ok_r, renderer = render_sweep(ptype, ours)
    ok_r = ok_r and renderer.render(s_raw) == s_frame      # the same renderer as on the wire

    print(f"\nsummary, type {ptype} ({panel.name}):")
    print(f"  rendered frame identical: {frames_equal}")
    print(f"  render sweep identical: {ok_r}")
    if exact:
        print(f"  first job is a full refresh, words, resets, waits and busy-waits identical: {ok_first}")
        print(f"  partial words, resets, waits and busy-waits identical: {ok_p}")
        print(f"  full words, resets, waits and busy-waits identical: {ok_f}")
        print(f"  second partial words, resets, waits and busy-waits identical: {ok_p2}")
    else:
        print(f"  partial words (stock + 1C[all off, FF] before 18) and waits identical: {ok_p}")
        print(f"  full words and waits identical: {ok_f}")
        print(f"  second partial words (stock + 1C[12:34 frame, FF] before 18) and waits identical: {ok_p2}")
        print(f"  words of the boot clear {'equal' if ok_c else 'differ from'} our all-off full refresh "
              "(informative: our firmware never sends the stock clear)")
    return frames_equal and ok_r and ok_first and ok_p and ok_f and ok_p2


def main():
    ap = argparse.ArgumentParser(description="e-ink bus: stock firmware vs our driver")
    ap.add_argument("-v", action="store_true", help="print the full decoded traces")
    ap.add_argument("--types", default="0,2,3",      # eink_init() refuses LN and A1 so far
                    help="panel types to compare, comma separated (default: %(default)s)")
    try:
        types = [int(t) for t in ap.parse_args().types.split(",")]
    except ValueError:
        ap.error("--types takes numbers separated by commas")
    if unknown := [t for t in types if t not in PANELS]:
        ap.error(f"stock does not drive type {unknown[0]}; choose from {', '.join(map(str, PANELS))}")
    if not STOCK_IMG_PATH.is_file():
        print(f"SKIP: no stock image at {STOCK_IMG_PATH} (STOCK_IMG=<path>); nothing to compare with")
        return 0
    print(f"build under test: {build_id()}")
    ok = {t: compare_type(t) for t in types}
    print("\nresult: " + ", ".join(f"type {t} ({PANELS[t].name}) {'ok' if v else 'FAILED'}"
                                   for t, v in ok.items()))
    print(f"build under test: {build_id()}")
    return 0 if all(ok.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
