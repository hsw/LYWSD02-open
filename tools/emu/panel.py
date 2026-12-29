# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The e-ink panel's side of the wire: what the pins say, and the picture it makes.

decode() turns the level changes of the panel pins that the GPIO model records in Emu.events
into 9-bit words, resets and pin modes. test_eink_diff.py, test_eink_job.py and
test_eink_panels.py compare these with stock's and with the driver's own.

Screen keeps the picture of a WF, W2 or W3 panel while a test_recovery.Run goes on, and
Screen.read() says what a person would read there. It knows the words from
docs/eink-controller.md and the glass from docs/eink-segment-map.md. It must not use the
tables of fw/drivers/eink: an error there has to show.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from emu_core import Emu, Gpio

# ------------------------------------------------------------------------------------
# pins and panel types
# ------------------------------------------------------------------------------------

PINS = {(1, 0): "CS", (1, 1): "BS", (2, 2): "RST", (2, 3): "SDA", (2, 4): "SCL", (0, 7): "AUX"}
BUS = ("CS", "SDA", "SCL")
PINS_A1 = {(2, 2): "CS", (1, 0): "SDA", (1, 1): "SCL", (2, 4): "RST", (0, 7): "AUX", (2, 3): "NC"}
WF, LN, W2, W3, A1 = 0, 1, 2, 3, 6     # panel types, as in the hardware record


@dataclass(frozen=True)
class Panel:
    name: str
    render: str                  # stock's renderer: maps a 30-byte state, sends the frame
    pins: dict = field(default_factory=lambda: PINS)
    exact: bool = False          # the first job is a full; the words are stock's item by item (LN:
                                 # after the changes of test_eink_diff.ln_full() and ln_partial())
    word_pins: str = "CS BS=1 RST=1 SDA SCL"      # Tok.pins of every word
    rest: str = "CS=1 BS=1 RST=1 SDA=1 SCL=0"     # the driven pins after a job that has ended

    def gets(self, t: Tok) -> bool:
        """The word or reset reaches the panel: the pins it needs were driven all the time."""
        return "RST" in t.pins.split() if t.kind == "reset" else t.pins == self.word_pins


PANELS = {
    WF: Panel("WF", "disp_render_segments"),
    LN: Panel("LN", "disp1_send_frame", exact=True),
    W2: Panel("W2", "disp_render_segments"),
    W3: Panel("W3", "disp_render_segments"),
    A1: Panel("A1", "disp_t6_build_segment_buf", pins=PINS_A1, exact=True,
             word_pins="CS SDA SCL RST=1 NC=0", rest="CS=1 SDA=1 SCL=1 RST=1 NC=0"),
}


# ------------------------------------------------------------------------------------
# decoding
# ------------------------------------------------------------------------------------

@dataclass
class Tok:
    kind: str        # cmd / data / reset / bs / wait / delay / pins / badword
    val: object
    t_us: float
    gap: float = 0.0  # cmd, data, reset, wait: busy-wait us since the one before it
    pins: str = ""    # cmd, data, reset, wait: the panel pins that were driven all the time it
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
    set to input or to a peripheral is not on the wire whatever its latch says: the tokens name the
    driven pins."""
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
                name, is_out = pins[(port, pin)], Gpio.drives(m)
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


def panel_state(e: Emu, pins=PINS) -> tuple[str, dict[str, int], set[str]]:
    """What decode() starts from: the latch levels, and which panel pins are driven."""
    return ("levels", {n: e.gpio.level(p, i) for (p, i), n in pins.items()},
            {n for (p, i), n in pins.items() if e.gpio.is_output(p, i)})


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


# One refresh as update_faults() names it: a command is its opcode and the number of its data words,
# only the power-off has its data: the log may be public, and the waveform tables are not ours to
# print. The new image is 18; every command but 02, 04, 12 and 18 counts as a setting.
SETTING = r"(?!02|04|12|18)[0-9A-F]{2}(\+\d+)?, "
REFRESH = rf"RESET, 04, ({SETTING})+18\+18, ({SETTING})*12, 02 03, "


def update_faults(ptype: int, toks: list[Tok], rise: list[int]) -> list[str]:
    """What is wrong with one whole update of a WF, LN, W2 or W3 panel. rise: how long the panel is
    busy after each of its refreshes, ms. For each refresh the panel must get REFRESH: one reset,
    the power-on 04, settings and a new image, the refresh 12 and the power-off 02 03, in this order
    and nothing else; and the power-off not before the panel's busy time is over. A busy panel
    ignores a power-off (https://github.com/Rain92/lywsd02-dialog-battery-saver, seen on an LN
    clock) and stays powered until the next reset."""
    lost = sum(k.kind in ("cmd", "data", "reset") and not PANELS[ptype].gets(k) for k in toks)
    t, sent = 0.0, []                           # ms; [when, command, its data]
    for k in toks:
        if k.kind == "wait":
            t += k.val
        elif k.kind in ("cmd", "data", "reset", "badword"):
            if k.kind == "data" and sent:
                sent[-1][2].append(k.val)
            else:
                sent.append((t, f"{k.val:02X}" if k.kind == "cmd" else k.kind.upper(), []))
    names = [(at, "02 03" if (what, data) == ("02", [0x03]) else
              f"{what}+{len(data)}" if data else what) for at, what, data in sent]
    order = "".join(f"{what}, " for _, what in names)
    faults = [f"{lost} words or resets with a pin that is not driven"] if lost else []
    if not re.fullmatch(f"({REFRESH}){{{len(rise)}}}", order):
        return faults + [f"the panel gets {order or 'nothing, '}expected {len(rise)} x RESET, 04, "
                         "settings with the image 18+18, 12, 02 03"]
    on, off = ([at for at, what in names if what == x] for x in ("12", "02 03"))
    return faults + [f"power-off {a + ms - b:.0f} ms before the refresh is over"
                     for a, b, ms in zip(on, off, rise) if b < a + ms]


# ------------------------------------------------------------------------------------
# the glass of WF, W2 and W3 (docs/eink-segment-map.md)
# ------------------------------------------------------------------------------------

# what a digit cell can show -> its lit segments (a top, b upper right, c lower right, d bottom,
# e lower left, f upper left, g middle). L stands for a temperature below -9.9.
GLYPHS = {"0": "abcdef", "1": "bc", "2": "abdeg", "3": "abcdg", "4": "bcfg", "5": "acdfg",
          "6": "acdefg", "7": "abc", "8": "abcdefg", "9": "abcdfg", " ": "", "-": "g", "L": "def"}
GLYPH_OF = {segments: glyph for glyph, segments in GLYPHS.items()}

CELLS = {                       # the lines of the segments a..g
    "hour tens": (112, 99, 88, 106, 125, 126, 114),
    "hour units": (109, 97, 77, 83, 84, 98, 82),
    "minute tens": (110, 95, 74, 43, 78, 96, 80),
    "minute units": (111, 93, 63, 44, 73, 94, 81),
    "hint": (57, 54, 47, 45, 46, 53, 51),                # small, right of the minutes
    "percent hundreds": (120, 118, 119, 6, 123, 122, 121),
    "percent tens": (108, 104, 105, 7, 117, 115, 116),
    "percent units": (89, 90, 101, 8, 103, 102, 100),
    "humidity tens": (70, 66, 65, 68, 75, 76, 72),
    "humidity units": (52, 49, 48, 55, 58, 59, 50),
    "temperature tens": (37, 36, 11, 10, 9, 38, 25),
    "temperature units": (34, 33, 14, 13, 12, 35, 22),
    "temperature tenths": (28, 26, 18, 17, 16, 32, 23),
}
SIGNS = {"clock colon": (91, 79), "temperature 1": (39, 40), "decimal point": (15,),
         "deg C": (19,), "deg F": (29,), "humidity %": (41,), "battery %": (86,),
         "battery outline": (113,), "battery fill": (107,), "BLE": (92,)}
FACES = {frozenset(): "", frozenset((20, 21, 30, 31)): "(^_^)", frozenset((20, 21, 27)): "(-_-)",
         frozenset((21, 24, 27)): "(-^-)", frozenset((20, 21, 31)): r"(\_/)"}
FACE_LINES = frozenset().union(*FACES)
# every other line is connected to nothing, or to a sign that no clock face of ours shows
USED = FACE_LINES.union(*CELLS.values(), *SIGNS.values())


class PanelError(Exception):
    """The panel got something, or shows something, that the clock never means."""


@dataclass(frozen=True)
class Picture:
    """What is on the glass, as text; "" is nothing at all."""
    time: str = ""               # "09:05", "--:--"
    temperature: str = ""        # "20.1 C", "-5.0 C", "100.4 F"; "L": below -9.9
    humidity: str = ""           # "58 %"
    face: str = ""               # "(^_^)", "(-^-)": comfortable or not
    battery: str = ""            # the sign: "low" is the outline, "full" outline and filling
    percent: str = ""            # the battery in the lower left corner: "87 %"
    ble: bool = False
    hint: str = ""               # power cycles left for a rollback, the boot guard's digit

    def __str__(self) -> str:
        return ", ".join(f"{k} {v}" for k, v in vars(self).items() if v) or "blank"


def read_picture(frame: bytes) -> Picture:
    """Read a frame (17 bytes, line k = 0x80 >> (k & 7) of byte k >> 3, 1 = black). Digits and
    signs that make no sense, alone or together, are a PanelError."""
    lit = frozenset(k for k in range(8 * len(frame)) if frame[k >> 3] & 0x80 >> (k & 7))
    if lit - USED:
        raise PanelError(f"lines {sorted(lit - USED)} are black")

    def cells(*names: str) -> str:
        out = ""
        for name in names:
            segments = "".join(s for s, k in zip("abcdefg", CELLS[name]) if k in lit)
            if segments not in GLYPH_OF:
                raise PanelError(f"{name}: no digit has the segments {segments}")
            out += GLYPH_OF[segments]
        return out

    def sign(name: str, on: str, off: str = " ") -> str:
        n = len(lit.intersection(SIGNS[name]))
        if n not in (0, len(SIGNS[name])):
            raise PanelError(f"{name}: only a part of it")
        return on if n else off

    def text(what: str, s: str, allowed: str) -> str:
        if not re.fullmatch(allowed, s):
            raise PanelError(f"{what}: {s!r}")
        return s.strip()

    face = lit & FACE_LINES
    if face not in FACES:
        raise PanelError(f"face: lines {sorted(face)}")
    return Picture(
        time=text("time", cells("hour tens", "hour units") + sign("clock colon", ":")
                  + cells("minute tens", "minute units"), r"\d\d:\d\d|--:--| {5}"),
        temperature=text("temperature", sign("temperature 1", "1")
                         + cells("temperature tens", "temperature units")
                         + sign("decimal point", ".") + cells("temperature tenths")
                         + sign("deg C", " C", "") + sign("deg F", " F", ""),
                         r"(1\d| \d| -|  )\d\.\d [CF]| {4}L| {5}"),
        humidity=text("humidity", cells("humidity tens", "humidity units")
                      + sign("humidity %", " %", ""), r"[ \d]\d %|  "),
        face=FACES[face],
        battery=text("battery", sign("battery outline", "low") + sign("battery fill", "+"),
                     r"low[ +]|  ").replace("low+", "full"),
        percent=text("battery percentage", cells("percent hundreds", "percent tens",
                                                 "percent units")
                     + sign("battery %", " %", ""), r"(  | \d|\d\d)\d %|   "),
        ble=bool(sign("BLE", "1", "")),
        hint=text("hint", cells("hint"), r"[ \d]"))


# ------------------------------------------------------------------------------------
# the picture of a running clock
# ------------------------------------------------------------------------------------

# command -> number of data words (docs/eink-controller.md, section 4)
COMMANDS = {0x04: 0, 0x00: 1, 0x01: 2, 0x03: 1, 0x30: 1, 0x15: 3, 0x20: 15, 0x23: 15, 0x24: 15,
            0x25: 15, 0x26: 15, 0x18: 18, 0x1C: 18, 0x12: 0, 0x02: 1}
PON, POF, PFS, PLANE, OLD_PLANE, DRF = 0x04, 0x02, 0x03, 0x18, 0x1C, 0x12
# refresh mode (PFS) and the byte after the 17 of the image -> the waveform, as in Wave.rise
PASSES = {(0x06, 0xFF): "partial", (0x00, 0xFF): "full1", (0x00, 0x00): "full2"}
# ... and what it needs besides the mode and the image: registers and waveform tables
FULL_SETTINGS = {0x00, 0x01, 0x30, 0x20, 0x23, 0x26}
SETTINGS = {"partial": FULL_SETTINGS | {0x15, 0x24, 0x25}, "full1": FULL_SETTINGS,
            "full2": FULL_SETTINGS}
KEPT_ACCESSES = 1000


class Screen:
    """The picture on the panel (WF, W2 or W3) of a test_recovery.Run `r`, from now on.

    Each refresh puts the frame of its image write on the glass when its waveform is over, which
    takes the times of the run's Wave, whatever the BUSY line says. A reset before that ends it:
    the old picture stays. A power-off before that is ignored, as in update_faults(): the refresh
    goes on and the panel keeps its power. A reset while the panel still has power is a
    PanelError: the clock always switches it off after a refresh, or the panel drains the
    battery. A test that ends a job early says so with cut_off().

    The first pass of a full refresh leaves the negative, which nobody can read, until the second
    one is over; a second pass that does not follow its own first one is a PanelError, so a "full"
    in `updates` is two refreshes. Only cut_off() tells that the first one belongs to a job given up
    after its power-off: the wire does not. A refresh needs all its settings and waveform tables,
    but their values do not count here, nor do the ghosts of a wrong old plane (1C);
    test_eink_diff.py and test_eink_panels.py check both.

    Words that the panel cannot understand are a PanelError as soon as they are looked at: a bit
    or a word missing or too much, data without a command, a pin that is not driven.
    That is at the next step of the display job, or in read(), frame or updates.

    What it has looked at is taken out of Emu.events, and only the first entries stay in
    Run.periph_access: one hour of the clock has 450,000 events. So no other check of the same
    run can read the events of the time after this."""

    def __init__(self, r):
        self.r = r
        self.start = len(r.e.events)            # Emu.events before this one stay
        self._frame: bytes | None = None
        self._updates: list[tuple[int, str, bytes]] = []
        self._registers: dict[int, list[int]] = {}      # commands since the last power-off
        self._running: tuple[int, str, bytes] | None = None     # (end, pass, frame)
        self._since: list[str] = []             # off, reset, on: since the last first pass ended
        self._cut_off = False
        r._scan()
        self._mark()
        for func in ("eink_init", "eink_job_step"):     # all that sends words or resets
            r.e.probe(r.e.elf.addr(func), lambda _em: self._look())

    # ---- for the test ----------------------------------------------------------------------
    @property
    def frame(self) -> bytes | None:
        """The frame on the glass; None before the first refresh."""
        self._look()
        return self._frame

    @property
    def updates(self) -> list[tuple[int, str, bytes]]:
        """(when the picture was there in ms, "partial" or "full", frame) of every update that
        reached its end."""
        self._look()
        return self._updates

    @property
    def powered(self) -> bool:
        """The panel has power: from the power-on to the power-off or a reset."""
        self._look()
        return PON in self._registers

    def cut_off(self):
        """The job that ran until now does not go on: its power may stay on until a reset, and its
        first pass does not count for a later second one."""
        self._cut_off = self.powered
        self._since = []

    def read(self) -> Picture:
        frame = self.frame
        if frame is None:
            raise PanelError("no picture yet")
        return read_picture(frame)

    def seen(self) -> Picture | str:
        """read(), or the text of its error: equal to no picture."""
        try:
            return self.read()
        except PanelError as ex:
            return str(ex)

    # ---- the wire --------------------------------------------------------------------------
    def _mark(self):
        """The pins, the time and the times of a refresh, for the events from here on."""
        self._state, self._t = panel_state(self.r.e), self.r.now
        self._rise = dict(self.r.panel.wave.rise)

    def _look(self):
        """Take the events since the last call: what the panel got at the time self._t."""
        r, e = self.r, self.r.e
        r._scan()                               # Run reads them first
        del r.periph_access[KEPT_ACCESSES:]
        events, at, rise = [self._state] + e.events[self.start:], self._t, self._rise
        del e.events[self.start:]
        r.ev0 = self.start
        self._mark()
        command: list[int] = []                 # and its data
        for t in decode(events)[0]:
            if t.kind == "badword":
                raise PanelError(f"at {at} ms: a word of {len(t.val)} bits")
            if t.kind not in ("cmd", "data", "reset"):
                continue
            if not PANELS[WF].gets(t):
                raise PanelError(f"at {at} ms: a {t.kind} with only these pins driven: {t.pins}")
            if t.kind == "data":
                if not command:
                    raise PanelError(f"at {at} ms: a data word {t.val:02X} without a command")
                command.append(t.val)
                continue
            self._execute(at, command, rise)
            command = [t.val] if t.kind == "cmd" else []
            if t.kind == "reset":
                self._reset(at)
                self._since.append("reset")
        self._execute(at, command, rise)
        _, levels, driven = self._state
        if "RST" in driven and not levels["RST"]:       # decode() tells of it when it ends
            self._reset(at)
        self._settle(r.now)

    def _execute(self, at: int, command: list[int], rise: dict[str, int]):
        """A command with its data, sent at the time `at`; rise: Wave.rise at that time."""
        if not command:
            return
        op, *data = command
        if COMMANDS.get(op) != len(data):
            raise PanelError(f"at {at} ms: command {op:02X} with {len(data)} data words")
        if op == POF and data != [0x03]:
            raise PanelError(f"at {at} ms: a power-off with the data word {data[0]:02X}")
        if op != PON and PON not in self._registers:
            raise PanelError(f"at {at} ms: command {op:02X} without a power-on")
        self._registers[op] = data
        if op == PON:
            self._since.append("on")
        elif op == DRF:
            if not {PFS, PLANE, OLD_PLANE} <= self._registers.keys():
                raise PanelError(f"at {at} ms: a refresh without its mode or an image")
            *image, pad = self._registers[PLANE]
            what = PASSES.get((*self._registers[PFS], pad))
            if what is None:
                raise PanelError(f"at {at} ms: a refresh of an unknown kind")
            missing = SETTINGS[what] - self._registers.keys()
            if missing:
                raise PanelError(f"at {at} ms: a refresh without the settings "
                                 + " ".join(f"{op:02X}" for op in sorted(missing)))
            self._settle(at)
            if what == "full2" and (self._since != ["off", "reset", "on"]
                                    or self._frame != bytes(v ^ 0xFF for v in image)):
                raise PanelError(f"at {at} ms: a second pass, but not after the first one")
            self._running = at + rise[what], what, bytes(image)
        elif op == POF:
            if DRF not in self._registers:
                raise PanelError(f"at {at} ms: a power-off without a refresh")
            self._settle(at)
            if not self._running:               # else the panel is busy and ignores it
                self._power_down(at)
                self._since.append("off")

    def _reset(self, at: int):
        forgotten = PON in self._registers and not self._cut_off
        self._power_down(at)
        if forgotten:
            raise PanelError(f"at {at} ms: a reset, but no power-off before it")

    def _power_down(self, at: int):
        self._settle(at)
        self._running = None
        self._registers = {}
        self._cut_off = False

    def _settle(self, now: int):
        """The refresh that runs is over if its time is."""
        if self._running and self._running[0] <= now:
            end, what, self._frame = self._running
            self._running = None
            if what == "full1":
                self._since = []
            else:
                self._updates.append((end, what.rstrip("2"), self._frame))
