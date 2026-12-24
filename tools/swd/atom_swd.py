#!/usr/bin/env python3
"""Host side of the ATOM Lite SWD bridge (tools/swd/atom-swd-bridge): DA14585 recovery.

    uv run --with pyserial python -I tools/swd/atom_swd.py --port /dev/cu.usbserial-XXXX probe
    uv run --with pyserial python -I tools/swd/atom_swd.py --port ... flash-info
    uv run --with pyserial python -I tools/swd/atom_swd.py --port ... clear 0x4003 0x01 --yes

probe       read the SW-DP IDCODE (expect 0x0bb11477) and check six ROM words by
            their hash. Read-only; the CPU keeps running.
flash-info  halt the CPU, freeze the watchdog, take the flash pins as GPIO, read JEDEC and the
            bank / product headers by bit-banging SPI, then restore the pins and resume.
clear       like flash-info, then program ONE byte: only 1->0 bit clears, only inside the bank-1
            image header 0x4000..0x403F, read back and verify. Power-cycle the clock afterwards.

Flash pins (SUOTA GPIO_MAP 0x05060300): P0_0 CLK, P0_3 CS, P0_6 MOSI, P0_5 MISO.
"""
import argparse, hashlib, sys, time
import serial

ROM_BASE = 0x07F00000
# SHA-256 over six ROM words, the same check as tools/emu/rommodel.py ROM_CHECK
ROM_WORDS_SHA256 = "f009367e9cbb4f055c64f7388b5068ed30cfa2f463c230450167634296dea456"
DHCSR = 0xE000EDF0
P0_DATA, P0_SET, P0_RESET = 0x50003000, 0x50003002, 0x50003004
MODE = {"clk": 0x50003006, "cs": 0x5000300C, "miso": 0x50003010, "mosi": 0x50003012}
B_CLK, B_CS, B_MISO, B_MOSI = 0x01, 0x08, 0x20, 0x40
SET_FREEZE, RESET_FREEZE, FRZ_WDOG = 0x50003300, 0x50003302, 0x0008
CLEAR_LO, CLEAR_HI = 0x4000, 0x4040
EXPECT_IDCODE = 0x0BB11477


class Bridge:
    def __init__(self, port):
        self.s = serial.Serial(port, 115200, timeout=30)
        time.sleep(2.0)                    # opening the port resets the ESP32
        self.s.reset_input_buffer()

    def run(self, cmds, tries=4):
        for t in range(tries):                 # every bridge op we send is idempotent
            try:
                return self._run(cmds)
            except RuntimeError:
                if t == tries - 1 or cmds[0].split()[0] in ("I", "A", "U", "M"):
                    raise
                time.sleep(0.05)

    def _run(self, cmds):
        self.s.write((";".join(cmds) + "\n").encode())
        line = self.s.readline().decode(errors="replace").strip()
        if not line:
            raise RuntimeError("no answer from the bridge")
        out = line.split(";")
        for c, r in zip(cmds, out):
            if r.startswith("E"):
                raise RuntimeError(f"{c!r} -> {r}")
        return out

    def r32(self, a): return int(self.run([f"R32 {a:x}"])[0], 16)
    def r16(self, a): return int(self.run([f"R16 {a:x}"])[0], 16)
    def w32(self, a, v): self.run([f"W32 {a:x} {v:x}"])
    def w16(self, a, v): self.run([f"W16 {a:x} {v:x}"])


def init(b):
    idc = int(b.run(["I"])[0], 16)
    print(f"SW-DP IDCODE 0x{idc:08x}" + ("  OK" if idc == EXPECT_IDCODE else "  UNEXPECTED"))
    if idc != EXPECT_IDCODE:
        raise SystemExit("not a Cortex-M0 SW-DP: wrong pads, swapped wires or no contact")


def probe(b):
    print("catch:", b._run(["A 20"])[0], flush=True)   # halts the core inside a wake window
    try:
        return _probe(b)
    finally:
        b.w16(RESET_FREEZE, FRZ_WDOG)
        b.w32(DHCSR, 0xA05F0000)                        # resume, debug off


def _probe(b):
    init(b)
    offs = (0x0, 0x4, 0x100, 0x1000, 0x8000, 0x10000)
    words = b"".join(b.r32(ROM_BASE + o).to_bytes(4, "little") for o in offs)
    ok = hashlib.sha256(words).hexdigest() == ROM_WORDS_SHA256
    bad = not ok
    print(f"six ROM words: {'OK' if ok else 'MISMATCH'}")
    # 16-bit peripheral bus: CHIP_ID1..3/SWC read as halfwords must be "58", "5"+0x01
    h0, h1 = b.r16(0x50003200), b.r16(0x50003202)
    hw_ok = (h0, h1) == (0x3835, 0x0135)
    print(f"CHIP_ID halfwords 0x{h0:04x} 0x{h1:04x}  {'OK' if hw_ok else 'MISMATCH'}")
    bad += not hw_ok
    print("probe:", "OK, the bridge reads the chip correctly" if not bad else f"{bad} mismatches")
    return bad == 0


class Flash:
    def __init__(self, b):
        self.b = b
        self.saved = None

    def attach(self, catch_s=20):
        b = self.b
        # The target sleeps (PD_SYS off) between advert events: let the bridge catch a wake
        # window and halt in it. On an already halted core this answers on the first try.
        r = b._run([f"A {catch_s}"])[0] if catch_s else None
        if r is not None:
            print("catch:", r, flush=True)
        init(b)
        b.w32(DHCSR, 0xA05F0003)           # DBGKEY | C_DEBUGEN | C_HALT
        st = b.r32(DHCSR)
        if not st & (1 << 17):
            raise RuntimeError(f"core did not halt, DHCSR 0x{st:08x}")
        b.w16(SET_FREEZE, FRZ_WDOG)
        self.sysctrl = b.r16(0x50000012)       # SYS_CTRL_REG
        if not self.sysctrl & 0x0020:          # halted in the wake path: pads still latched
            b.w16(0x50000012, self.sysctrl | 0x0020)
        print(f"SYS_CTRL 0x{self.sysctrl:04x} -> 0x{b.r16(0x50000012):04x} (PAD_LATCH_EN on)", flush=True)
        self.saved = {k: b.r16(a) for k, a in MODE.items()}
        self.saved_data = b.r16(P0_DATA)
        b.run([f"W16 {P0_SET:x} {B_CS:x}", f"W16 {MODE['cs']:x} 300", f"W16 {MODE['clk']:x} 300",
               f"W16 {MODE['mosi']:x} 300", f"W16 {MODE['miso']:x} 100", f"W16 {P0_RESET:x} {B_CLK:x}"])
        print("attached: core halted, watchdog frozen, flash pins on GPIO "
              f"(saved modes {', '.join(f'{k}={v:04x}' for k, v in self.saved.items())})")

    def detach(self):
        b = self.b
        b.w16(P0_SET, B_CS)
        for k, a in MODE.items():
            b.w16(a, self.saved[k])
        if not self.sysctrl & 0x0020:
            b.w16(0x50000012, b.r16(0x50000012) & ~0x0020 & 0xFFFF)
        b.w16(RESET_FREEZE, FRZ_WDOG)
        b.w32(DHCSR, 0xA05F0000)           # resume, debug off
        print("detached: pins restored, watchdog running, core resumed")

    def xfer(self, byte):
        cmds = []
        for i in range(7, -1, -1):
            bit = (byte >> i) & 1
            cmds += [f"W16 {(P0_SET if bit else P0_RESET):x} {B_MOSI:x}",
                     f"W16 {P0_SET:x} {B_CLK:x}", f"R16 {P0_DATA:x}", f"W16 {P0_RESET:x} {B_CLK:x}"]
        out = self.b.run(cmds)
        v = 0
        for i in range(8):
            v = (v << 1) | (1 if int(out[i * 4 + 2], 16) & B_MISO else 0)
        return v

    def cmd(self, bytes_, nread=0):
        self.b.w16(P0_RESET, B_CS)
        for x in bytes_:
            self.xfer(x)
        data = [self.xfer(0xFF) for _ in range(nread)]
        self.b.w16(P0_SET, B_CS)
        return data

    def wake(self):
        self.cmd([0xAB]); time.sleep(0.01)

    def jedec(self):
        self.wake()
        return self.cmd([0x9F], 3)

    def read(self, addr, n):
        self.wake()
        return bytes(self.cmd([0x03, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF], n))

    def status(self):
        return self.cmd([0x05], 1)[0]

    def clear(self, addr, val):
        if not CLEAR_LO <= addr < CLEAR_HI:
            raise SystemExit(f"refused: 0x{addr:x} outside 0x{CLEAR_LO:x}..0x{CLEAR_HI:x}")
        cur = self.read(addr, 1)[0]
        if val & ~cur & 0xFF:
            raise SystemExit(f"refused: 0x{cur:02x} -> 0x{val:02x} needs a 0->1 bit (erase)")
        if cur == val:
            print(f"0x{addr:06x} already 0x{val:02x}"); return
        self.cmd([0x06])
        st = self.status()
        if not st & 0x02:
            raise SystemExit(f"write enable failed, status 0x{st:02x}")
        self.cmd([0x02, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, val])
        for _ in range(200):
            st = self.status()
            if not st & 0x01:
                break
            time.sleep(0.005)
        else:
            raise SystemExit("program did not finish (WIP still set)")
        self.cmd([0x04])
        now = self.read(addr, 1)[0]
        if now != val:
            raise SystemExit(f"verify FAILED: 0x{now:02x}")
        print(f"0x{addr:06x}: 0x{cur:02x} -> 0x{val:02x} OK")


def headers(f):
    jd = f.jedec()
    print("JEDEC:", " ".join(f"{x:02x}" for x in jd), "(expect a1 28 13)")
    if jd != [0xA1, 0x28, 0x13]:
        raise SystemExit("unexpected JEDEC: SPI bit-bang not working; nothing written")
    for name, a in (("bank 1", 0x4000), ("bank 2", 0x1F000), ("product hdr", 0x38000)):
        h = f.read(a, 16)
        print(f"{name:12} 0x{a:05x}: {h.hex(' ')}")
    return True


def pin_names(a):
    clk, dio = (a.pins.split(",") if a.pins else ("26", "32"))
    return (("G%s (yellow wire, SWCLK)" % clk, int(clk)), ("G%s (white wire, SWDIO)" % dio, int(dio)))


def classify(b, pin):
    n, u, d = (int(x) for x in b.run([f"M {pin}"])[0].split(","))
    # unconnected ESP pin (measured): pull-up ~2300..2900, pull-down ~130 mV
    if u < 300:
        kind = "GND"
    elif d > 2300:
        kind = "HIGH (supply or driven)"
    elif d < 300 and u > 2100:
        kind = "floating"
    elif u <= 2100 and n < 700:
        kind = "pull-down"
    elif d >= 300 and n > 1500:
        kind = "pull-up"
    else:
        kind = "unclear"
    return n, u, d, kind


_say_proc = None
_said = None


def say(text, force=False):
    """One voice at a time: a new phrase cuts the previous one; repeats are skipped."""
    import subprocess
    global _say_proc, _said
    if text == _said and not force:
        return
    if _say_proc and _say_proc.poll() is None:
        _say_proc.terminate()
    _say_proc = subprocess.Popen(["say", text])
    _said = text
    print(f"[say] {text}", flush=True)


def watch(b, a):
    """Hands-free: poll the pads, speak the state; once SWCLK=pull-down and SWDIO=pull-up are
    stable, run the read-only probe and (with --then-info) flash-info. Never writes flash."""
    (cn, cp), (dn, dp) = pin_names(a)
    say("Watching. Press the wires on.")
    last, stable, t_end = None, 0, time.time() + a.minutes * 60
    while time.time() < t_end:
        try:
            rc_ = classify(b, cp)
            rd_ = classify(b, dp)
            kc, kd = rc_[3], rd_[3]
            raw = f"clk {rc_[0]}/{rc_[1]}/{rc_[2]}  dio {rd_[0]}/{rd_[1]}/{rd_[2]}"
        except Exception as e:
            print("measure error:", e, flush=True)
            time.sleep(0.5)
            continue
        state = (kc, kd)
        seen = getattr(watch, "_seen", None)
        watch._seen = state
        if state != last and (state == seen or "pull-up" in state and "pull-down" in state):
            print(time.strftime("%H:%M:%S"), f"SWCLK {kc:10} SWDIO {kd:10} {raw}", flush=True)
            if state == ("floating", "floating"):
                say("no contact")
            elif "GND" in state and ("pull-up" not in state):
                say("no clock power, check the battery")
            elif kc == "pull-down" and kd == "pull-up":
                say("both contacts")
            elif state == ("pull-up", "pull-down"):
                say("both contacts")
            elif "pull-up" in state:
                say("one contact, data")
            elif "pull-down" in state:
                say("one contact, clock")
            elif "GND" in state or "HIGH (supply or driven)" in state:
                say("wrong pad")
            last, stable = state, 0
        if state in (("pull-down", "pull-up"), ("pull-up", "pull-down")):
            stable += 1
            if stable >= 1:
                if state == ("pull-up", "pull-down"):       # wires swapped: swap the roles
                    b.run([f"P {dp} {cp}"])
                    print("wires swapped: SWCLK on the white wire, SWDIO on the yellow", flush=True)
                else:
                    b.run([f"P {cp} {dp}"])
                say("Hold. Reading.", force=True)
                try:
                    ok = probe(b)
                except Exception as e:
                    print("probe failed:", e, flush=True)
                    ok = False
                if not ok:
                    say("Read failed. Try again.", force=True)
                    last, stable = None, 0
                    continue
                if a.then_info:
                    f = Flash(b)
                    try:
                        f.attach()
                        headers(f)
                    except BaseException as e:
                        print("flash-info failed:", e, flush=True)
                        say("Flash not read. Keep holding.", force=True)
                        try:
                            f.detach()
                        except Exception:
                            pass
                        last, stable = None, 0
                        continue
                    f.detach()
                say("Done. You can let go.", force=True)
                return 0
        time.sleep(0.3)
    say("Time is up.")
    return 2


def survey(b, a):
    """One wire (the white one, G32) on one pad at a time: speak what the pad is."""
    pin = int(a.pin)
    words = {"floating": "no contact", "GND": "ground", "HIGH (supply or driven)": "supply or output",
             "pull-down": "pull-down", "pull-up": "pull-up", "unclear": "unclear"}
    say("Pad survey. White wire on one pad at a time.")
    last, prev, t_end = None, None, time.time() + a.minutes * 60
    while time.time() < t_end:
        n, u, d, kind = classify(b, pin)
        if kind == prev and kind != last:
            print(time.strftime("%H:%M:%S"), f"{kind:24} none/up/down {n}/{u}/{d}", flush=True)
            say(words[kind])
            last = kind
        prev = kind
        time.sleep(0.25)
    return 0


def guided(b, a):
    """Voice-led pad survey: 'put on pad N' -> sample 3 s -> 'lift' -> next. One wire (G32)."""
    import collections
    pin = int(a.pin)
    pads = [int(x) for x in a.pads.split(",")]
    words = {"floating": "no contact", "GND": "ground", "HIGH (supply or driven)": "supply or output",
             "pull-down": "pull-down", "pull-up": "pull-up", "unclear": "unclear"}
    results = {}
    say("Step by step. Black on nine. White as told.", force=True)
    time.sleep(4)
    for rnd in range(a.rounds):
        for pad in pads:
            say(f"Put it on {pad}", force=True)
            time.sleep(3.0)
            samples = []
            t_end = time.time() + 3.0
            while time.time() < t_end:
                samples.append(classify(b, pin))
            kinds = collections.Counter(x[3] for x in samples)
            kind, cnt = kinds.most_common(1)[0]
            med = [sorted(x[i] for x in samples)[len(samples) // 2] for i in range(3)]
            line = (f"round {rnd + 1} pad {pad}: {kind} ({cnt}/{len(samples)}) "
                    f"median none/up/down {med[0]}/{med[1]}/{med[2]}  all {dict(kinds)}")
            print(time.strftime("%H:%M:%S"), line, flush=True)
            results.setdefault(pad, []).append(kind)
            say(f"{words[kind]}. Lift.", force=True)
            time.sleep(3.0)
    print("SUMMARY", {p: r for p, r in results.items()}, flush=True)
    say("Survey finished.", force=True)
    return 0


def pairtry(b, a):
    """Voice-led SWD attempt on two pads, both wire orders; read-only (IDCODE + ROM compare)."""
    w, y = a.white, a.yellow
    for att in range(a.attempts):
        say(f"White on {w}, yellow on {y}.", force=True)
        time.sleep(12.0)
        say("Hold.", force=True)
        hit = None
        t_end = time.time() + 16.0
        tries = 0
        while time.time() < t_end and not hit:
            for clk, dio in ((32, 26), (26, 32)):
                b.run([f"P {clk} {dio}"])
                tries += 1
                try:
                    r = b.run(["I"])[0]
                except RuntimeError as e:
                    r = str(e).split("-> ")[-1]
                print(time.strftime("%H:%M:%S"), f"attempt {att + 1} clk G{clk} dio G{dio}: {r}", flush=True) \
                    if tries <= 4 or not r.startswith("E") else None
                if not r.startswith("E"):
                    hit = (clk, dio, r)
                    break
        if hit:
            clk, dio, r = hit
            say("The chip answered. Hold, reading.", force=True)
            print(f"SW-DP answered: IDCODE {r} with SWCLK=G{clk} SWDIO=G{dio}", flush=True)
            try:
                ok = probe(b)
            except Exception as e:
                print("probe failed:", e, flush=True)
                ok = False
            say("Done. Lift." if ok else "It answered, but the read failed. Lift.", force=True)
            return 0 if ok else 1
        print(time.strftime("%H:%M:%S"), f"attempt {att + 1}: no answer in {tries} tries", flush=True)
        say("No answer. Lift.", force=True)
        time.sleep(10.0)
    say("Did not work.", force=True)
    return 2


EXPECT_HDRS = {0x4000: bytes([0x70, 0x51, 0xAA, 0x05]), 0x1F000: bytes([0x70, 0x51, 0xAA, 0x04]),
               0x38000: bytes([0x70, 0x52])}


def recover(b, a):
    """Voice-led: wait for SWD, check JEDEC + headers exactly, then clear 0x4003 0x05 -> 0x01."""
    done = False
    for att in range(a.attempts):
        say("White on 7, yellow on 8.", force=True)
        time.sleep(12.0)
        say("Hold.", force=True)
        b.run(["P 26 32"])                 # SWCLK = G26 (yellow, pad 8), SWDIO = G32 (white, pad 7)
        r = b.s.write(b"A 16\n") and b.s.readline().decode(errors="replace").strip()
        print(time.strftime("%H:%M:%S"), "catch:", r, flush=True)
        hit = (26, 32, r) if r and not r.startswith("E") else None
        if not hit:
            say("No answer. Lift.", force=True)
            time.sleep(10.0)
            continue
        print(time.strftime("%H:%M:%S"), f"SW-DP {hit[2]} SWCLK=G{hit[0]} SWDIO=G{hit[1]}", flush=True)
        say("The chip answered. Hold.", force=True)
        f = Flash(b)
        try:
            f.attach()
            jd = f.jedec()
            print("JEDEC", bytes(jd).hex(" "), flush=True)
            if jd != [0xA1, 0x28, 0x13]:
                raise RuntimeError(f"JEDEC {bytes(jd).hex()} unexpected")
            hdrs = {addr: f.read(addr, 16) for addr in EXPECT_HDRS}
            for addr, h in hdrs.items():
                print(f"0x{addr:05x}: {h.hex(' ')}", flush=True)
            already = hdrs[0x4000][:4] == bytes([0x70, 0x51, 0xAA, 0x01])
            for addr, exp in EXPECT_HDRS.items():
                if addr == 0x4000 and already:
                    continue
                if hdrs[addr][:len(exp)] != exp:
                    f.detach()
                    print(f"ABORT: header at 0x{addr:x} is not {exp.hex(' ')}; nothing written", flush=True)
                    say("The headers do not match. Nothing written. Lift.", force=True)
                    return 3
            if a.dry:
                f.detach()
                print("DRY RUN: all checks passed, nothing written", flush=True)
                say("Check passed. Nothing written. Lift.", force=True)
                return 0
            if not already:
                f.clear(0x4003, 0x01)
            now = f.read(0x4000, 4)
            print("after: 0x4000:", now.hex(" "), flush=True)
            f.detach()
            if now == bytes([0x70, 0x51, 0xAA, 0x01]):
                done = True
        except SystemExit as e:              # Flash.clear refused or verify failed: do not retry
            print("STOP:", e, flush=True)
            try:
                f.detach()
            except Exception:
                pass
            say("Stop. The write was refused or not confirmed. Lift.", force=True)
            return 4
        except Exception as e:
            print("error:", repr(e), flush=True)
            try:
                f.detach()
            except Exception:
                pass
            say("Connection lost. Lift, we try again.", force=True)
            time.sleep(10.0)
            continue
        if done:
            say("Done. Written and verified. Lift the wires. Take the batteries out for five seconds and put them back.",
                force=True)
            return 0
    say("Did not work.", force=True)
    return 2


def contact(b, a):
    """Voice: report what each wire touches, every ~2 s, for --seconds. Read-only."""
    words = {"floating": "no contact", "GND": "ground", "HIGH (supply or driven)": "three volts",
             "pull-down": "pull-down", "pull-up": "pull-up", "unclear": "unclear"}
    pins = [(32, "white"), (26, "yellow")]
    if a.only:
        pins = [p for p in pins if p[1] == a.only]
    t_end = time.time() + a.seconds
    last = None
    while time.time() < t_end:
        res = []
        for pin, name in pins:
            ks = [classify(b, pin) for _ in range(5)]
            k = max(set(x[3] for x in ks), key=[x[3] for x in ks].count)
            med = sorted(ks, key=lambda x: x[0])[2]
            res.append((name, k, med[:3]))
        print(time.strftime("%H:%M:%S"), "; ".join(f"{n} {k} {m}" for n, k, m in res), flush=True)
        phrase = ", ".join(f"{n} {words[k]}" for n, k, _ in res)
        if phrase != last:
            say(phrase, force=True)
            last = phrase
        time.sleep(1.5)
    say("Contact check finished.", force=True)
    return 0


PATCH_VALID = 0x40080000
PATCH_WIN = [0x07F10B74, 0x07F1B5B2, 0x07F13F3A, 0x07F13844, 0x07F19156, 0x07F18414, 0x07F06456,
             0x07F08578, 0x07F097C2, 0x07F17AB8, 0x07F05FE2, 0x07F1BF8C]


def patchread(b, a):
    """Read-only: patch-unit registers and the ROM windows it may cover (see
    tools/emu/README.md, "ROM mode in detail"). Catch + halt, read, resume; repeat
    until PATCH_VALID reads 0 (halted before the app reprograms the unit) or attempts run out."""
    out = open(a.out, "a")
    def log(line):
        print(line, flush=True); out.write(line + "\n"); out.flush()
    best = None
    say("White on 7, yellow on 8.", force=True)
    time.sleep(12.0)
    say("Hold.", force=True)
    for att in range(a.attempts):
        r = b._run(["A 20"])[0]
        if r.startswith("E"):
            log(f"# attempt {att + 1}: no catch ({r})")
            say("No link. Hold.", force=True)
            continue
        try:
            valid = b.r32(PATCH_VALID)
            opt = "option2-valid0" if valid == 0 else "option1-valid%08x" % valid
            log(f"# attempt {att + 1} {time.strftime('%H:%M:%S')} catch {r} PATCH_VALID {valid:08x} [{opt}]")
            regs = [(PATCH_VALID, valid)]
            for i in range(22):
                regs.append((0x40080020 + 8 * i, b.r32(0x40080020 + 8 * i)))
                regs.append((0x40080024 + 8 * i, b.r32(0x40080024 + 8 * i)))
            slots = [(0x07FC00C0 + 4 * i, b.r32(0x07FC00C0 + 4 * i)) for i in range(22)]
            wins = []
            for w in PATCH_WIN:
                base = w & ~3
                wins += [(base + 4 * k, b.r32(base + 4 * k)) for k in range(4)]
            for addr, v in regs:
                log(f"{addr:08x} {v:08x} reg [{opt}]")
            for addr, v in slots:
                log(f"{addr:08x} {v:08x} ramslot [{opt}]")
            for addr, v in wins:
                log(f"{addr:08x} {v:08x} rom [{opt}]")
            best = valid if best is None else best
        except RuntimeError as e:
            log(f"# attempt {att + 1}: read failed {e!r}")
        finally:
            try:
                b.w16(RESET_FREEZE, FRZ_WDOG)
                b.w32(DHCSR, 0xA05F0000)
            except RuntimeError:
                pass
        if best is not None and valid == 0:
            say("Done. Lift.", force=True)
            return 0
        time.sleep(0.3 + (att % 5) * 0.29)   # land the next catch at a different wake phase
    say("Reading finished. Lift.", force=True)
    return 0 if best is not None else 2


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", required=True)
    ap.add_argument("--pins", help="CLK,DIO GPIO numbers on the ATOM (default 26,32)")
    ap.add_argument("--half-us", type=int, help="SWCLK half period in us (default 2)")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("probe")
    pr = sp.add_parser("patchread", help="read-only: patch unit regs + ROM windows")
    pr.add_argument("--attempts", type=int, default=25)
    pr.add_argument("--out", default="dumps/rom_patch_windows.txt")
    ct = sp.add_parser("contact", help="voice: what each wire touches (read-only)")
    ct.add_argument("--seconds", type=int, default=40)
    ct.add_argument("--only", choices=["white", "yellow"])
    rc = sp.add_parser("recover", help="voice-led: verify headers, clear 0x4003 05->01 (stock boots)")
    rc.add_argument("--attempts", type=int, default=20)
    rc.add_argument("--yes", action="store_true")
    rc.add_argument("--dry", action="store_true", help="checks only, no write")
    pt = sp.add_parser("pairtry", help="voice-led SWD attempt on two pads (read-only)")
    pt.add_argument("--white", default="3")
    pt.add_argument("--yellow", default="5")
    pt.add_argument("--attempts", type=int, default=3)
    gd = sp.add_parser("guided", help="voice-led pad survey with one wire (read-only)")
    gd.add_argument("--pin", default="32")
    gd.add_argument("--pads", default="1,2,3,4,5,6,7,8")
    gd.add_argument("--rounds", type=int, default=2)
    sv = sp.add_parser("survey", help="one wire: speak what each touched pad is (read-only)")
    sv.add_argument("--pin", default="32")
    sv.add_argument("--minutes", type=float, default=20)
    w = sp.add_parser("watch", help="hands-free: wait for contact (spoken cues), then probe")
    w.add_argument("--minutes", type=float, default=10)
    w.add_argument("--then-info", action="store_true", help="after a good probe, also run flash-info (read-only)")
    sp.add_parser("measure", help="read-only: voltage on both Grove wires (no pull / pull-up / pull-down)")
    sp.add_parser("flash-info")
    c = sp.add_parser("clear")
    c.add_argument("addr", type=lambda s: int(s, 0))
    c.add_argument("value", type=lambda s: int(s, 0))
    c.add_argument("--yes", action="store_true", help="really program the byte")
    a = ap.parse_args()

    b = Bridge(a.port)
    clk, dio = (a.pins or "26,32").split(",")    # verified: SWCLK = G26 (yellow), SWDIO = G32 (white)
    b.run([f"P {int(clk)} {int(dio)}"])
    if a.half_us:
        b.run([f"D {a.half_us}"])
    if a.cmd == "measure":
        for name, pin in pin_names(a):
            n, u, d, kind = classify(b, pin)
            print(f"{name}: none {n} mV, pull-up {u} mV, pull-down {d} mV  => {kind}")
        sys.exit(0)
    if a.cmd == "patchread":
        sys.exit(patchread(b, a))
    if a.cmd == "contact":
        sys.exit(contact(b, a))
    if a.cmd == "recover":
        if not a.yes and not a.dry:
            sys.exit("add --yes to allow the one-byte write (or --dry)")
        sys.exit(recover(b, a))
    if a.cmd == "pairtry":
        sys.exit(pairtry(b, a))
    if a.cmd == "guided":
        sys.exit(guided(b, a))
    if a.cmd == "survey":
        sys.exit(survey(b, a))
    if a.cmd == "watch":
        sys.exit(watch(b, a))
    if a.cmd == "probe":
        sys.exit(0 if probe(b) else 1)
    f = Flash(b)
    f.attach()
    try:
        headers(f)
        if a.cmd == "clear":
            if not a.yes:
                print("dry run: add --yes to program the byte")
            else:
                f.clear(a.addr, a.value)
                print("Done. Power-cycle the clock (coin cells out for 5 s): only a cold boot runs the bootloader.")
    finally:
        f.detach()


if __name__ == "__main__":
    main()
