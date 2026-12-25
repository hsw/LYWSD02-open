# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""Recovery window / HOLD / crash-loop safe mode bench (fw/app/recovery*.c), run on our
firmware in Unicorn, FULL or MINIMAL (LYWSD02_ELF).

Each emulated boot runs periph_init() (app_diag_early: reset cause + crash counter,
boot_guard_boot) and then user_app_init() itself, with a Python model of the kernel
timers (app_easy_timer / _cancel / _modify, 10 ms ticks, fake clock in ms; a timer of more
than 7 min is refused, see LPCBARESDK-787 in docs/behaviour.md) and of the SDK advertising
calls (get_active / start / stop / update data). The chips are the ones of devices.py, on this
clock. Kernel messages get a buffer and are dropped. BLE is "up" once user_app_adv_start() ran
and db_ok is set, as after user_app_on_db_init_complete().
Connections call recovery_on_connect()/recovery_on_disconnect() (what
user_app_connection / user_app_disconnect call); CONTROL commands go through the real
app_gatt_validate_write(). The peripheral start is the real app_main_periph_init()
(I2C RTC + SHTC3 + GPADC + e-ink); its register traffic is what the window must not
show.

Peripheral access = any MMIO access to the I2C block (0x500013xx) or the GPADC
(0x500015xx), any GPIO level/mode change on an e-ink, I2C or sensor-power pin, or a read of
the levels of a port with such a pin (Px_DATA has the whole port), after periph_init()
returned. What periph_init() itself does there is kept apart (Run.early_access): in FULL its
one-time pad setup makes the two I2C buses inputs, in MINIMAL there is nothing.

Retained RAM across resets: a fresh Unicorn per boot (all RAM zero, the bootloader copy
of the image at 0x07FC0000); for a non-power-on reset only the uninitialised retained
section (__retention_mem_area_uninit_start__.._end__: reset-cause mark + crash record)
is carried over, after checking that it lies outside the secondary bootloader's RAM
(0x07FD4000-0x07FD7FFF), outside the image and above the stack, and that the image's own
start-up code (Reset_Handler up to main) leaves it alone and clears .bss and RET_DATA only.
A crash = the CPU stops (HardFault -> watchdog -> NMI -> SW reset on the chip); the next
boot is a watchdog reset with the RAM marker left at "running".

Run: LYWSD02_ELF=fw/out/lywsd02-open.elf uv run --script tools/emu/test_recovery.py [-v]
"""
from __future__ import annotations

import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # also under python -I

from bootloader_model import select_boot_bank
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_SP

from devices import BATTERY_MV, PanelBusy, Wave
from emu_core import (GPIO_PORT_BASE, GPIO_REGS, RET_MAGIC, SYSRAM_BASE, SYSRAM_SIZE, Emu,
                      dwarf_lookup)
from fwboard import build_id, elf_payload, fcall, is_minimal, new_emu, our_elf
from fwstatus import decode_diag
from test_boot_guard import HWCFG, Device, build_flash, gatt_reset, gatt_write

VERBOSE = "-v" in sys.argv

GAP_ERR_CANCELED = 0x44
ATT_ERR_APP_ERROR = 0x80
ATT_ERR_WINDOW_CLOSED = 0x81
WINDOW_MS, DEBOUNCE_MS, SURVIVE_MS = 10_000, 10_000, 15_000
CLEAN_MS = 35 * 60_000
STEP_MS = 7 * 60_000        # one step of the clean run, and the longest timer allowed
MEAS_MS = 60_000            # FULL measures every minute
DEFER_MS = 10       # recovery.c starts the peripherals from a 1-tick kernel timer
PERIPH_T = WINDOW_MS + DEFER_MS
LONGEST_JOB_MS = 9_000      # a full refresh that waits for its time limits
FAST_SLOTS, NORMAL_SLOTS = 160, 8000          # 100 ms / 5000 ms in 0.625 ms slots
MINIMAL_SLOTS = 2400                          # MINIMAL keeps 1500 ms
MODE = {"normal": 0, "window": 1, "held": 2, "debounce": 3, "safe": 4}
# vendor service UUID 6e440001-572f-4b2f-aa76-156672495999, little-endian
RC_UUID_LE = bytes.fromhex("99594972661576aa2f4b2f57010044 6e".replace(" ", ""))
BOOTLOADER_RAM = (0x07FD4000, 0x07FD8000)

I2C_REGS = (0x50001300, 0x50001400)
GPADC_REGS = (0x50001500, 0x50001600)
# e-ink CS P1_0, BS P1_1, RST P2_2, SDA P2_3, SCL P2_4, BUSY P0_7; I2C RTC P1_2/P1_3,
# sensor P0_1/P0_2, sensor power P2_1
PERIPH_PINS = {(1, 0), (1, 1), (2, 2), (2, 3), (2, 4), (0, 7), (1, 2), (1, 3), (0, 1), (0, 2),
               (2, 1)}
PERIPH_DATA = {GPIO_REGS + GPIO_PORT_BASE[port] for port, _ in PERIPH_PINS}     # Px_DATA
PERIPH_SET = {GPIO_REGS + GPIO_PORT_BASE[port] + reg:           # Px_SET_DATA, Px_RESET_DATA: pins
              sum(1 << i for p, i in PERIPH_PINS if p == port)
              for port, _ in PERIPH_PINS for reg in (2, 4)}

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = ""):
    RESULTS.append((name, bool(cond), detail))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


MSG_BYTES = 128                       # the longest kernel message of the application


class Run:
    """One emulated boot with the kernel-timer / advertising model."""

    def __init__(self, dev: Device, reset_kind: str, uninit: bytes | None,
                 fault: str, wave: Wave, battery_mv: int):
        self.dev = dev
        f = dev.flash
        if reset_kind == "power":
            f.power_cycle()
        d = select_boot_bank(f, rom_releases_dpd=True)
        self.bank = d.bank
        dev.boots.append(d.bank)
        if d.bank != 2:
            self.e = None
            return
        e = self.e = new_emu(d.payload, f, power_on=(reset_kind == "power"))
        dev.emus.append(e)
        elf = e.elf
        lo, hi = elf.addr("__retention_mem_area_uninit_start__"), \
            elf.addr("__retention_mem_area_uninit_end__")
        self.uninit_range = (lo, hi)
        if reset_kind != "power" and uninit is not None:
            e.write(lo, uninit)
        self.now = 0                               # ms since reset
        e.devices.clock = lambda: self.now
        e.devices.battery_mv = battery_mv
        if fault:
            getattr(e.devices, fault)()
        self.timers: dict[int, tuple[int, int, int]] = {}   # handle -> (due, seq, cb)
        self.next_h = 1
        self.cbs: dict[int, int] = {}              # handle -> cb, as in the SDK's timer slots
        self.too_long: list[int] = []              # refused delays, ms
        self.no_timer = lambda cb: False           # true: app_easy_timer has no free slot
        self.seq = 0
        self.adv_starts: list[tuple[int, int, bytes]] = []  # (t, interval, data)
        self.adv_updates: list[tuple[int, bytes]] = []
        self.stop_pending = False
        self.refuse: int | None = None             # the status every start ends with
        self.refused = False                       # ... of the last start: still on its way
        self.periph_at: int | None = None
        self.periph_access: list[tuple[int, str]] = []
        self.early_access: list[tuple[int, str]] = []   # the same, but of periph_init()
        self.crashed = False

        def timer(em):
            if self.no_timer(em.arg(1)):
                return 0                           # EASY_TIMER_INVALID_TIMER
            if 10 * em.arg(0) > STEP_MS:
                self.too_long.append(10 * em.arg(0))
                return 0
            h = self.next_h                        # timer_hnd has 8 bits
            while h in self.timers:
                h = h % 255 + 1
            self.next_h = h % 255 + 1
            self.seq += 1
            self.timers[h] = (self.now + 10 * em.arg(0), self.seq, em.arg(1))
            self.cbs[h] = em.arg(1)
            return h

        def modify(em):                            # (handle, delay): also when it is not queued
            h, ms = em.arg(0), 10 * em.arg(1)
            if ms > STEP_MS:
                self.too_long.append(ms)
            if h not in self.cbs or ms > STEP_MS:
                return 0
            self.seq += 1
            self.timers[h] = (self.now + ms, self.seq, self.cbs[h])
            return h

        def cancel(em):
            self.timers.pop(em.arg(0), None)
            self.cbs.pop(em.arg(0), None)
            return None
        e.stub(elf.addr("app_easy_timer"), "app_easy_timer", timer)
        e.stub(elf.addr("app_easy_timer_cancel"), "app_easy_timer_cancel", cancel)
        e.stub(elf.addr("app_easy_timer_modify"), "app_easy_timer_modify", modify)
        # no kernel here: a message gets a buffer and goes nowhere (test_rtc.py delivers them)
        self.msg_buf = e.alloc(MSG_BYTES)

        def msg_alloc(em):                         # (id, destination, source, parameter length)
            assert em.arg(3) <= MSG_BYTES
            e.write(self.msg_buf, bytes(MSG_BYTES))
            return self.msg_buf
        e.rom_impl("ke_msg_alloc", msg_alloc)
        e.rom_impl("ke_msg_send", lambda em: None)
        if elf.has("default_app_on_init"):
            e.stub(elf.addr("default_app_on_init"), "default_app_on_init", lambda em: None)

        s, _ = dwarf_lookup(elf.path, ("user_app.c",),
                            structs=("gapm_start_advertise_cmd", "gapm_adv_host"))
        cmd, host = s["gapm_start_advertise_cmd"], s["gapm_adv_host"]
        self.cmd_buf = e.alloc(cmd["__size__"][0] + 8)
        e.write(self.cmd_buf, bytes(cmd["__size__"][0]))
        info = cmd["info"][0]

        def get_active(em):
            return self.cmd_buf

        def adv_start(em):
            b = self.cmd_buf
            n = em.u8(b + info + host["adv_data_len"][0])
            data = em.read(b + info + host["adv_data"][0], n)
            intv = em.u16(b + cmd["intv_min"][0])
            assert em.u16(b + cmd["intv_max"][0]) == intv
            self.adv_starts.append((self.now, intv, data))
            self.refused = self.refuse is not None
            return None

        def adv_stop(em):
            self.stop_pending = True
            return None

        def adv_update(em):
            self.adv_updates.append((self.now, em.read(em.arg(0), em.arg(1))))
            return None
        e.stub(elf.addr("app_easy_gap_undirected_advertise_get_active"), "get_active", get_active)
        e.stub(elf.addr("app_easy_gap_undirected_advertise_start"), "adv_start", adv_start)
        e.stub(elf.addr("app_easy_gap_advertise_stop"), "adv_stop", adv_stop)
        e.stub(elf.addr("app_easy_gap_update_adv_data"), "adv_update", adv_update)

        if elf.has("app_main_periph_init"):
            a = elf.addr("app_main_periph_init") & ~1

            def mark(uc, address, size, _ud):
                if address == a and self.periph_at is None:
                    self.periph_at = self.now
            e.uc.hook_add(UC_HOOK_CODE, mark, begin=a, end=a)

        self.panel = None
        if elf.has("hal_da14585_wake_arm"):        # not in MINIMAL
            self.panel = PanelBusy(self, wave, f.data[HWCFG + 1] >> 4)

        e.mmio_log, self.ev0 = [], len(e.events)
        with e.reset_expected():          # a rollback
            fcall(e, "periph_init")       # app_diag_early + boot_guard_boot
        self._scan()
        self.early_access, self.periph_access = self.periph_access, []
        self.reset_at_boot = e.reset_requested
        if e.reset_requested:
            return
        fcall(e, "user_app_init")
        # BLE up: database complete (both services), advertising started
        e.w8(elf.addr("db_ok"), 1)
        fcall(e, "user_app_adv_start")
        self._scan()

    # ---- peripheral access trace ------------------------------------------------------
    def _scan(self):
        e = self.e
        for kind, addr, val in e.mmio_log:
            if I2C_REGS[0] <= addr < I2C_REGS[1] or GPADC_REGS[0] <= addr < GPADC_REGS[1] \
                    or addr in PERIPH_DATA or val & PERIPH_SET.get(addr, 0):
                self.periph_access.append((self.now, f"{kind} {addr:#010x}={val:#x}"))
        e.mmio_log.clear()
        for ev in e.events[self.ev0:]:
            if ev[0] in ("gpio", "mode") and (ev[1], ev[2]) in PERIPH_PINS:
                self.periph_access.append((self.now, f"{ev[0]} P{ev[1]}_{ev[2]}={ev[3]}"))
        self.ev0 = len(e.events)

    def first_access(self) -> int | None:
        return self.periph_access[0][0] if self.periph_access else None

    # ---- time -------------------------------------------------------------------------
    def _settle_adv(self):
        # SDK: advertise_stop -> GAPM_CMP_EVT (canceled) -> user_app_adv_undirect_complete
        if self.stop_pending:
            self.stop_pending = False
            fcall(self.e, "user_app_adv_undirect_complete", GAP_ERR_CANCELED)
            self._scan()

    def call(self, func: str | int, *args: int) -> int:
        """Call a function of the firmware, by name or address."""
        r = fcall(self.e, func, *args) if isinstance(func, str) else self.e.call(func, *args)
        self._scan()
        self._settle_adv()
        return r

    def expire(self, h: int):
        """The kernel runs the callback of a timer that is due."""
        cb = self.timers.pop(h)[2]
        self.cbs.pop(h, None)
        self.e.call(cb)

    def run_until(self, t_ms: int):
        e = self.e
        while not self.crashed and not e.resets:
            t, _, h = min(((d, s, h) for h, (d, s, _) in self.timers.items()),
                          default=(None, 0, 0))
            busy = self.panel and self.panel.next_event()
            # a change of BUSY comes before a timer that is due at the same moment
            line = busy is not None and (t is None or busy <= t)
            if line:
                t = busy
            if self.refused and (t is None or t > self.now):
                self.refused = False    # after everything else that is due at the same time
                self.call("user_app_adv_undirect_complete", self.refuse)
                continue
            if t is None or t > t_ms:
                break
            if line:
                self.panel.fire()
            else:
                self.now = t
                self.expire(h)
                if self.panel:
                    self.panel.deliver()
            self._scan()
            self._settle_adv()
        if not e.resets:
            self.now = max(self.now, t_ms)

    def stack_reset(self):
        """The BLE stack reset drops every kernel timer, then recovery.c sets its own again."""
        self.timers.clear()
        self.call("recovery_after_stack_reset")

    # ---- BLE / GATT -------------------------------------------------------------------
    def connect(self):
        self.e.w8(self.e.elf.addr("adv_active"), 0)
        self.call("recovery_on_connect")

    def disconnect(self):
        self.call("recovery_on_disconnect")
        self.call("user_app_adv_start")

    def command(self, cmd: bytes) -> int:
        _, en = dwarf_lookup(self.e.elf.path, ("app_gatt.c",), enumerators=("CTRL_IDX_CMD_VAL",))
        r = gatt_write(self.e, en["CTRL_IDX_CMD_VAL"], cmd)
        self._scan()
        self._settle_adv()
        return r

    # ---- state ------------------------------------------------------------------------
    def diag(self) -> dict:
        buf = self.e.alloc(40)
        fcall(self.e, "app_diag_get", buf)
        return decode_diag(self.e.read(buf, 34))

    def advert(self) -> tuple[bytes, int]:
        buf = self.e.alloc(40)
        ib = self.e.alloc(4)
        n = fcall(self.e, "app_adv_compose", buf, ib)
        return self.e.read(buf, n), self.e.u16(ib)

    def messages(self) -> tuple[int, int]:
        """Kernel messages allocated and sent since the reset, whoever delivers them."""
        names = [n for call in self.e.rom_calls for n in call.names]
        return names.count("ke_msg_alloc"), names.count("ke_msg_send")

    def survived(self) -> bool:
        return self.dev.counters()[2].endswith("S")

    def uninit(self) -> bytes:
        lo, hi = self.uninit_range
        return self.e.read(lo, hi - lo)


def rc_ad(adv: bytes) -> tuple[int, int] | None:
    """(mode, crash count) from the recovery Service Data AD, None if absent."""
    i = 0
    while i + 1 < len(adv):
        n, t = adv[i], adv[i + 1]
        if t == 0x21 and n == 0x13 and adv[i + 2:i + 18] == RC_UUID_LE:
            return adv[i + 18], adv[i + 19]
        i += n + 1
    return None


class Unit:
    """Device with retained-RAM carry-over between boots, all chips and the panel working.
    fault: a method of devices.Devices, called at each reset: "no_rtc", "no_sensor", "absent"
    (neither chip answers) or "dead_bus" (the I2C controller does not either). wave: the BUSY
    line of the panel, by default a new Wave() with the measured times. battery_mv: the battery at
    each reset. The first instruction of a boot finds all this in place."""

    def __init__(self, name: str, fault: str = "", wave: Wave | None = None,
                 battery_mv: int = BATTERY_MV, **flash):
        """flash: build_flash() options, e.g. hwcfg= the 9-byte hardware record."""
        self.fault, self.wave, self.battery_mv = fault, wave or Wave(), battery_mv
        self.dev = Device(name, build_flash(**flash))
        self.dev.boots = []
        self.uninit: bytes | None = None
        self.runs: list[Run] = []

    def boot(self, kind: str = "power") -> Run:
        r = Run(self.dev, kind, self.uninit, self.fault, self.wave, self.battery_mv)
        self.runs.append(r)
        return r

    def end(self, r: Run):
        """The boot ends (crash, watchdog or SW reset): RAM retained for the next one."""
        if r.e is not None:
            self.uninit = r.uninit()


def finish(u: Unit):
    errs = u.dev.check_invariants()
    check(f"{u.dev.name}: flash invariants (only our header bits, no erase)", not errs,
          "; ".join(errs[:3]))
    long = [ms for r in u.runs if r.e is not None for ms in r.too_long]
    check(f"{u.dev.name}: no timer longer than 7 min", not long, f"{long[:3]} ms" if long else "")
    if VERBOSE:
        for r in u.runs:
            if r.e is not None:
                for line in r.e.printf:
                    print(f"      | {line}")


# --------------------------------------------------------------------------------------

def scenario_layout():
    print("\n== uninit retained section survives the reset boot path ==")
    elf = our_elf()
    lo = elf.addr("__retention_mem_area_uninit_start__")
    hi = elf.addr("__retention_mem_area_uninit_end__")
    img_end = max(a + len(d) for a, d in elf.segments)
    check("outside the bootloader RAM 0x07FD4000-0x07FD7FFF",
          hi <= BOOTLOADER_RAM[0] or lo >= BOOTLOADER_RAM[1], f"[{lo:#x}, {hi:#x})")
    limit, top = elf.addr("__StackLimit"), elf.addr("__StackTop")
    check("above the loaded image, .bss, heap and stack (which grows away from it)",
          img_end <= elf.addr("__HeapLimit") <= limit < top <= lo,
          f"image end {img_end:#x} heap {elf.addr('__HeapLimit'):#x} stack {limit:#x}..{top:#x}")
    check("room for the reset mark (8 B) + crash record (12 B)", hi - lo >= 20, f"{hi - lo} B")


def startup_diff(noise: bytes) -> tuple[str, str]:
    """Run the start-up code, from Reset_Handler to main(), with `noise` in all of the SysRAM
    that the image does not fill. Returns what is wrong ("": nothing) when the C library takes
    over, right after the copy and zero tables, and at main()."""
    elf = our_elf()
    image = elf_payload(elf)
    e = Emu(rom=None)
    e.elf, e.stack_top = elf, elf.addr("__StackTop")
    e.load_raw(SYSRAM_BASE, noise)
    e.load_raw(SYSRAM_BASE, image)
    clear = [(n, elf.addr(f"__{n}_start__"), elf.addr(f"__{n}_end__")) for n in ("bss", "ret_data")]
    before = image + noise[len(image):]

    def wrong(at_main: bool) -> str:
        ram = e.read(SYSRAM_BASE, SYSRAM_SIZE)
        want, skip = bytearray(before), [(elf.addr("__StackLimit"), e.stack_top)]
        for name, a, b in clear:
            want[a - SYSRAM_BASE:b - SYSRAM_BASE] = bytes(b - a)
            if at_main and name == "bss":      # the C library's own variables are there
                skip.append((a, b))
        for a, b in skip:
            want[a - SYSRAM_BASE:b - SYSRAM_BASE] = ram[a - SYSRAM_BASE:b - SYSRAM_BASE]
        diff = [SYSRAM_BASE + i for i in range(SYSRAM_SIZE) if ram[i] != want[i]]
        return f"{len(diff)} bytes from {diff[0]:#x} to {diff[-1]:#x}" if diff else ""
    e.uc.reg_write(UC_ARM_REG_SP, e.stack_top)
    e.uc.reg_write(UC_ARM_REG_LR, RET_MAGIC | 1)
    res, pc = [], elf.addr("Reset_Handler")
    for stop in ("_mainCRTStartup", "main"):
        how = e.run(pc, elf.addr(stop), 1_000_000)
        res.append(wrong(stop == "main") if how == "reached" else f"{stop} not reached: {how}")
        pc = e.uc.reg_read(UC_ARM_REG_PC)
    return res[0], res[1]


def scenario_startup():
    print("\n== start-up code: clears .bss and RET_DATA, nothing else ==")
    elf = our_elf()
    areas = {n: (elf.addr(f"__{n}_start__"), elf.addr(f"__{n}_end__")) for n in ("bss", "ret_data")}
    uninit = elf.addr("__retention_mem_area_uninit_start__"), elf.addr("__retention_mem_area_uninit_end__")
    # no byte is 0, so that a cleared one always shows, on both sides of every area
    noise = bytes(random.Random(6024).choices(range(1, 256), k=SYSRAM_SIZE))
    tables, at_main = startup_diff(noise)
    text = ", ".join(f"{n} {a:#x}..{b:#x}" for n, (a, b) in areas.items())
    check("after the copy and zero tables: both areas zero, all other RAM as before (but the stack)",
          not tables and all(b > a for a, b in areas.values()), tables or text)
    check("the same at main(), the reset mark and the crash record included",
          not at_main, at_main or f"marks {uninit[0]:#x}..{uninit[1]:#x}")


def scenario_window():
    print("\n== window: no peripheral access in the first 10 s; fast advert with the flag ==")
    u = Unit("window", fault="dead_bus")
    r = u.boot()
    adv, intv = r.advert()
    st0 = r.adv_starts[0]
    check("advert at boot: recovery AD mode=window, count 0, interval 100 ms",
          rc_ad(st0[2]) == (MODE["window"], 0) and st0[1] == FAST_SLOTS
          and rc_ad(adv) == (MODE["window"], 0) and intv == FAST_SLOTS,
          f"{st0[2].hex()} intv {st0[1]}")
    check("advert keeps the SUOTA service list and fits 28 B", adv[:4] == bytes.fromhex("0303f5fe")
          and len(adv) <= 28, adv.hex())
    r.run_until(WINDOW_MS - 10)
    dg = r.diag()
    check("t=9.99 s: no peripheral access (I2C, GPADC, e-ink/I2C/sensor pins)",
          not r.periph_access and r.periph_at is None, str(r.periph_access[:3]))
    check("t=9.99 s: DIAG mode window, not survived", dg["mode"] == MODE["window"]
          and not r.survived() and r.dev.counters()[2] == "x", f"{dg['mode_name']} {r.dev.counters()}")
    r.run_until(WINDOW_MS)
    last = r.adv_starts[-1]
    check("t=10 s: window closed, advert restarted at 5000 ms without the recovery AD",
          last[0] == WINDOW_MS and last[1] == NORMAL_SLOTS and rc_ad(last[2]) is None
          and rc_ad(r.advert()[0]) is None, f"{last}")
    check("t=10 s: still no peripheral access (start deferred by one 10 ms tick)",
          not r.periph_access and r.periph_at is None)
    r.run_until(PERIPH_T)
    check("t=10.01 s: peripherals start (app_main_periph_init) and access begins",
          r.periph_at == PERIPH_T and r.first_access() == PERIPH_T,
          f"periph at {r.periph_at}, first access {r.periph_access[:1]}")
    kinds = {a.split()[0] + ("I2C" if "0x500013" in a else "ADC" if "0x500015" in a else "")
             for _, a in r.periph_access}
    check("... I2C, GPADC and e-ink/I2C pin traffic all appear only now",
          any("I2C" in k for k in kinds) and any("ADC" in k for k in kinds)
          and any(k in ("gpio", "mode") for k in kinds), str(sorted(kinds)))
    r.run_until(PERIPH_T + SURVIVE_MS - 10)
    check("t=25.00 s: not survived yet (peripherals ran < 15 s)", not r.survived(),
          r.dev.counters()[2])
    r.run_until(PERIPH_T + SURVIVE_MS)
    check("t=25.01 s: survived (BLE up, peripherals ran 15 s)", r.survived(), r.dev.counters()[2])
    dg = r.diag()
    check("DIAG: mode normal, survive_due flag, counter 0, POR",
          dg["mode"] == 0 and "survive_due" in dg["rc_flag_names"] and dg["crash_count"] == 0
          and dg["reset_name"] == "power-on", str(dg))
    check("HOLD after the window: refused with ATT 0x81", r.command(b"HOLD") == ATT_ERR_WINDOW_CLOSED)
    finish(u)


def scenario_plain_connect():
    print("\n== plain connection in the window (e.g. Home Assistant) does not delay ==")
    u = Unit("plain")
    r = u.boot()
    r.run_until(2000)
    r.connect()
    r.run_until(40_000)
    check("peripherals at 10 s, survived at 25 s despite the connection",
          r.periph_at == PERIPH_T and r.survived(), f"periph {r.periph_at} {r.dev.counters()}")
    r.disconnect()
    check("disconnect afterwards: normal advert, no debounce",
          rc_ad(r.adv_starts[-1][2]) is None and r.adv_starts[-1][1] == NORMAL_SLOTS)
    finish(u)


def scenario_hold():
    print("\n== HOLD keeps peripherals off until disconnect + 10 s debounce ==")
    u = Unit("hold")
    r = u.boot()
    r.run_until(1000)
    r.connect()
    r.run_until(2000)
    rc = r.command(b"HOLD")
    check("HOLD in the window: accepted (0)", rc == 0, f"rc={rc:#x}")
    r.run_until(120_000)
    dg = r.diag()
    check("held 2 min: no peripheral access, not survived, DIAG mode held + hold_seen",
          not r.periph_access and r.periph_at is None and not r.survived()
          and dg["mode"] == MODE["held"] and "hold_seen" in dg["rc_flag_names"],
          f"{r.periph_access[:2]} {r.dev.counters()} {dg['mode_name']}")
    r.disconnect()
    st = r.adv_starts[-1]
    check("after disconnect: fast advert, mode debounce", st[1] == FAST_SLOTS
          and rc_ad(st[2]) == (MODE["debounce"], 0), f"{st}")
    r.run_until(120_000 + 5000)
    r.connect()                         # reconnect + HOLD extends
    check("reconnect + HOLD during the debounce: accepted", r.command(b"HOLD") == 0)
    r.run_until(150_000)
    r.disconnect()
    r.run_until(150_000 + DEBOUNCE_MS - 10)
    check("debounce: still no peripheral access at disconnect + 9.99 s",
          not r.periph_access and r.periph_at is None, str(r.periph_access[:2]))
    t_p = 150_000 + DEBOUNCE_MS + DEFER_MS
    r.run_until(t_p)
    check("peripherals start at disconnect + 10 s", r.periph_at == t_p
          and r.first_access() == t_p, f"{r.periph_at}")
    r.run_until(t_p + SURVIVE_MS - 10)
    check("survived not before peripheral start + 15 s", not r.survived())
    r.run_until(t_p + SURVIVE_MS + 1000)    # advertising started anew since the last check
    check("survived at peripheral start + 16 s", r.survived(), r.dev.counters()[2])
    finish(u)

    print("\n== ROLLBACK, REBOOT, DIAG while held ==")
    u = Unit("held-rollback")
    r = u.boot()
    r.connect()
    r.run_until(500)
    r.command(b"HOLD")
    r.run_until(30_000)
    dg = r.diag()
    check("DIAG readable while held", dg["fmt"] == 4 and dg["mode"] == MODE["held"])
    rc = r.command(b"ROLLBACK")
    check("ROLLBACK from held mode: accepted, our validflag cleared",
          rc == 0 and u.dev.header()[2] == 0x00, f"rc={rc:#x}")
    check("reset timer -> software reset; bootloader picks stock",
          gatt_reset(r.e) and u.dev.next_bank(rom_releases_dpd=False).bank == 1)
    check("no peripheral access before the rollback", not r.periph_access)
    finish(u)

    u = Unit("held-reboot")
    r = u.boot()
    r.connect()
    r.command(b"HOLD")
    r.run_until(20_000)
    rc = r.command(b"REBOOT")
    check("REBOOT from held mode: accepted and confirms this boot (deliberate reset)",
          rc == 0 and r.survived(), f"rc={rc:#x} {u.dev.counters()}")
    gatt_reset(r.e)
    u.end(r)
    r2 = u.boot("sw")
    dg = r2.diag()
    check("next boot: software reset, crash counter unchanged (0), window open",
          dg["reset_name"] == "software" and dg["crash_count"] == 0
          and dg["mode"] == MODE["window"], str(dg))
    finish(u)


def crash_boot(u: Unit, kind: str, at_ms: int) -> Run:
    r = u.boot(kind)
    if r.e is None or r.reset_at_boot:
        return r
    r.run_until(at_ms)
    r.crashed = True
    u.end(r)
    return r


def scenario_crash_loop():
    print("\n== crash after survived (minute 5) x3 -> safe mode ==")
    u = Unit("crashloop")
    r = crash_boot(u, "power", 300_000)
    check("boot 1 (POR): survived at 25 s, then crashes at 5 min", r.survived()
          and r.periph_at == PERIPH_T, u.dev.counters()[2])
    counts = []
    for i in range(2):
        r = crash_boot(u, "wdog", 300_000)
        dg = r.diag()
        counts.append(dg["crash_count"])
        check(f"boot {i + 2} (watchdog): counter {i + 1}, window then peripherals, survived",
              dg["crash_count"] == i + 1 and dg["reset_name"] == "watchdog/fault"
              and r.periph_at == PERIPH_T and r.survived(), f"{dg['crash_count']} {u.dev.counters()}")
    r = crash_boot(u, "wdog", 300_000)
    dg = r.diag()
    check("boot 4 (third crash recorded): counter 3 -> SAFE MODE",
          dg["crash_count"] == 3 and dg["mode"] == MODE["safe"]
          and "safe_at_boot" in dg["rc_flag_names"], str(dg))
    check("safe mode: no peripheral access for 5 min, no survived mark",
          not r.periph_access and r.periph_at is None and not r.survived(),
          f"{r.periph_access[:2]} {u.dev.counters()}")
    adv, intv = r.advert()
    check("safe mode advert: recovery AD mode=safe, count 3, normal interval",
          rc_ad(adv) == (MODE["safe"], 3) and intv == NORMAL_SLOTS
          and rc_ad(r.adv_starts[0][2]) == (MODE["safe"], 3), f"{adv.hex()} {intv}")
    check("no rollback: our bank still boots", r.bank == 2 and u.dev.header()[2] == 0xAA)
    r.connect()
    check("HOLD accepted in safe mode", r.command(b"HOLD") == 0)
    r.disconnect()
    r.run_until(3_600_000)
    check("safe mode persists after a HOLD session ends (1 h)", r.periph_at is None
          and r.diag()["mode"] == MODE["safe"])
    # REBOOT keeps safe mode (deliberate reset neither counts nor clears)
    r.command(b"REBOOT")
    gatt_reset(r.e)
    u.end(r)
    r = u.boot("sw")
    dg = r.diag()
    check("REBOOT from safe mode: still safe, counter 3", dg["mode"] == MODE["safe"]
          and dg["crash_count"] == 3, str(dg))
    # RESUME leaves safe mode
    r.run_until(5000)
    rc = r.command(b"RESUME")
    r.run_until(5000 + DEFER_MS)
    dg = r.diag()
    check("RESUME: accepted, counter 0, peripherals start, mode normal",
          rc == 0 and dg["crash_count"] == 0 and r.periph_at is not None
          and dg["mode"] == 0 and "resumed" in dg["rc_flag_names"], f"rc={rc} {dg}")
    t0 = r.periph_at
    r.run_until(t0 + SURVIVE_MS)
    check("survived 15 s after RESUME's peripheral start", r.survived(), u.dev.counters()[2])
    u.end(r)
    r = u.boot("wdog")
    check("a crash after RESUME counts from 0 again (counter 1, window)",
          r.diag()["crash_count"] == 1 and r.diag()["mode"] == MODE["window"])
    finish(u)


def clean_stack_reset(t_start: int):
    """t_start: when the clean run starts, ms after the reset."""
    u = Unit("clean-stack-reset")
    crash_boot(u, "power", 60_000)
    r = u.boot("wdog")
    t = t_start + STEP_MS + 180_000            # 3 min into the second step
    r.run_until(t)
    r.stack_reset()
    left = [due - t for due, _, _ in r.timers.values()]
    check("stack reset during step 2 of the clean run: the step starts again, as the only timer",
          left == [STEP_MS], f"{left} ms")
    r.run_until(t + 4 * STEP_MS - 10)
    check("... and the three after it still follow: counter 1 until then",
          r.diag()["crash_count"] == 1)
    r.run_until(t + 4 * STEP_MS)
    dg = r.diag()
    check("... then the counter is cleared", dg["crash_count"] == 0
          and "clean" in dg["rc_flag_names"], str(dg))
    finish(u)


def scenario_por_and_clean():
    print("\n== POR clears the counter; a clean run clears it; SW resets keep it ==")
    u = Unit("por")
    crash_boot(u, "power", 60_000)
    crash_boot(u, "wdog", 60_000)
    r = crash_boot(u, "wdog", 60_000)
    check("two crashes recorded", r.diag()["crash_count"] == 2)
    r = u.boot("power")
    dg = r.diag()
    check("power-on reset: counter 0, window, not safe", dg["crash_count"] == 0
          and dg["mode"] == MODE["window"] and dg["reset_name"] == "power-on", str(dg))
    finish(u)

    u = Unit("clean")
    crash_boot(u, "power", 60_000)
    crash_boot(u, "wdog", 60_000)
    r = u.boot("wdog")
    r.run_until(PERIPH_T + CLEAN_MS - 10)
    check("counter still 2 just before peripheral start + 35 min", r.diag()["crash_count"] == 2)
    r.run_until(PERIPH_T + CLEAN_MS)
    dg = r.diag()
    check("cleared after 35 min of clean peripheral run",
          dg["crash_count"] == 0 and "clean" in dg["rc_flag_names"], str(dg))
    r.crashed = True
    u.end(r)
    r = u.boot("wdog")
    check("crash after the clean mark: counter 1", r.diag()["crash_count"] == 1)
    finish(u)

    clean_stack_reset(PERIPH_T)

    u = Unit("garbage")
    u.uninit = b"\x5a" * 20
    r = u.boot("wdog")
    dg = r.diag()
    check("random RAM (no valid record) at a watchdog reset: counter 0, not safe",
          dg["crash_count"] == 0 and dg["mode"] == MODE["window"], str(dg))
    finish(u)


def scenario_adv_return():
    """Advertising that ends without a connection starts again, whatever the status."""
    print("\n== advertising always comes back ==")
    refused = 0x43                      # GAP_ERR_COMMAND_DISALLOWED: it runs already
    u = Unit("adv-return")
    r = u.boot()
    e, elf = r.e, our_elf()
    for f in ("default_app_on_connection", "default_app_on_set_dev_config_complete",
              "app_easy_gap_param_update_start"):
        e.stub(elf.addr(f), f, lambda _e: None)
    param = e.alloc(32)
    e.write(param, bytes(32))
    normal = MINIMAL_SLOTS if is_minimal() else NORMAL_SLOTS

    def timers() -> list[int]:
        """Delays left of the timers that start advertising again."""
        cb = elf.addr("adv_timer_cb") & ~1
        return [due - r.now for due, _, c in r.timers.values() if c & ~1 == cb]

    def ends(status: int):
        r.call("user_app_adv_undirect_complete", status)

    def works():
        """Advertising has run for a while: the next measurement updates its payload."""
        r.call("app_adv_refresh")

    def connect():                      # app_env is all zero: a valid connection index
        r.call("user_app_connection", 0, param)

    def new_starts(since: int) -> list[int]:
        return [t for t, _, _ in r.adv_starts[since:]]

    r.run_until(PERIPH_T + SURVIVE_MS)
    bad = []
    for status in range(256):
        works()
        n, t = len(r.adv_starts), r.now
        ends(status)
        at_once = new_starts(n) == [t]
        left = timers()
        r.run_until(t + 1000)
        want = (True, []) if status in (GAP_ERR_CANCELED, refused) else (False, [1000])
        if (at_once, left) != want or len(r.adv_starts) != n + 1 or timers():
            bad.append(status)
    check("every status without a connection: one start, at once after a cancel (also the one of a"
          " refused start), else after 1 s", not bad, str(bad))
    check("... at the normal interval", {i for _, i, _ in r.adv_starts[-256:]} == {normal})

    works()
    n, t, most = len(r.adv_starts), r.now, 0
    ends(0x0C)
    while r.now < t + 2 * 3_600_000:
        most = max(most, len(timers()))
        k = len(r.adv_starts)
        r.run_until(r.now + 1000)
        if len(r.adv_starts) > k:
            ends(0x0C)
    gaps = [b - a for a, b in zip([t] + new_starts(n), new_starts(n))]
    check("every try fails for 2 h: 1 s five times, then every 60 s, never more than one timer",
          gaps[:5] == [1000] * 5 and set(gaps[5:]) == {60_000} and len(gaps) >= 123 and most == 1,
          f"{len(gaps)} tries, at most {most} timer")
    check("... no reset", not e.reset_requested)
    r.run_until(r.now + 60_000)
    works()
    ends(0x0C)
    check("... once it has worked again, the next failure waits 1 s", timers() == [1000], f"{timers()}")

    # a second end while the timer runs (a refused start and the running one both end)
    ends(0x0C)
    check("a second end: still one timer", len(timers()) == 1, f"{timers()}")

    n = len(r.adv_starts)
    connect()
    check("end, then the connection: the timer is cancelled", not timers())
    for status in (0x00, GAP_ERR_CANCELED, refused, 0x9C):
        ends(status)
    r.run_until(r.now + 600_000)
    check("the connection, then the end (0, cancelled, refused, disallowed): no start and no timer"
          " while connected", len(r.adv_starts) == n and not timers() and not r.stop_pending)
    r.call("user_app_disconnect", param)
    check("... one start at the disconnect", new_starts(n) == [r.now], str(new_starts(n)))
    ends(0x0C)
    check("... a failure after it waits 1 s", timers() == [1000])
    works()
    check("... a new payload does not start it earlier", len(r.adv_starts) == n + 1 and timers() == [1000])
    r.run_until(r.now + 1000)
    works()

    # every timer slot of the SDK is taken at the moment of the failure
    r.no_timer = lambda _cb: True
    n = len(r.adv_starts)
    ends(0x0C)
    none = len(r.adv_starts) == n and not timers()
    r.no_timer = lambda _cb: False
    if is_minimal():                    # no measurements
        works()
    else:
        r.run_until(r.now + MEAS_MS + 1000)
    check("no free timer for the next try: the next measurement starts advertising", none
          and len(r.adv_starts) == n + 1 and not timers(), str(new_starts(n)))
    works()
    check("... once: then its payload is updated as usual", len(r.adv_starts) == n + 1)
    r.no_timer = lambda _cb: True
    ends(0x0C)
    connect()
    works()
    check("... not while a client is connected", len(r.adv_starts) == n + 1)
    r.no_timer = lambda _cb: False
    r.call("user_app_disconnect", param)
    check("... one start at the disconnect", new_starts(n + 1) == [r.now], str(new_starts(n + 1)))
    finish(u)

    if is_minimal():
        return
    u = Unit("adv-window")
    r = u.boot()
    r.run_until(1000)
    r.call("user_app_adv_undirect_complete", 0x0C)
    r.run_until(2000)
    st = r.adv_starts[-1]
    check("recovery window: back after 1 s, fast and with the recovery AD", st[:2] == (2000, FAST_SLOTS)
          and rc_ad(st[2]) == (MODE["window"], 0), f"{st}")
    r.connect()
    r.command(b"HOLD")
    r.run_until(60_000)
    r.disconnect()
    r.run_until(61_000)
    r.call("user_app_adv_undirect_complete", 0x0C)
    r.run_until(62_000)
    st = r.adv_starts[-1]
    check("after a HOLD session: back after 1 s, fast, mode debounce", st[:2] == (62_000, FAST_SLOTS)
          and rc_ad(st[2]) == (MODE["debounce"], 0), f"{st}")
    r.run_until(60_000 + DEBOUNCE_MS - 500)
    r.call("user_app_adv_undirect_complete", 0x0C)
    r.run_until(60_000 + DEBOUNCE_MS + 500)
    st = r.adv_starts[-1]
    check("the debounce ends while it waits: back at the normal interval, peripherals on time",
          st[:2] == (r.now, NORMAL_SLOTS) and rc_ad(st[2]) is None
          and r.periph_at == 60_000 + DEBOUNCE_MS + DEFER_MS, f"{st}, peripherals at {r.periph_at}")
    finish(u)


def scenario_adv_refused():
    """A boot that nobody can reach is not marked survived."""
    print("\n== every start of advertising is refused: the boot does not count as survived ==")
    survive = BOOT_SURVIVE if is_minimal() else PERIPH_T + SURVIVE_MS

    def refused_boot(u: Unit, kind: str) -> Run:
        r = u.boot(kind)
        r.refuse, r.refused = 0x0C, True            # the start at the boot too
        return r

    def reset_time(r: Run, t_ms: int) -> int | None:
        """When the boot guard resets the clock, None: not until t_ms."""
        with r.e.reset_expected():
            r.run_until(t_ms)
        return r.now if r.e.resets else None

    u = Unit("adv-refused")
    got = []
    for kind in ("power", "sw", "sw"):
        r = refused_boot(u, kind)
        got.append((reset_time(r, 600_000), r.survived()))
        u.end(r)
    check("three boots: each ends with a reset at 60 s, none survived", got == [(60_000, False)] * 3,
          f"{got} {u.dev.counters()}")
    r = u.boot("sw")
    check("... then the other firmware is back", r.reset_at_boot and u.dev.header()[2] == 0
          and u.dev.next_bank(rom_releases_dpd=False).bank == 1)
    finish(u)

    u = Unit("adv-refused-first")
    r = refused_boot(u, "power")
    r.run_until(2500)
    r.refuse = None
    t = survive + 1000 * is_minimal()       # the first check since that start is the one at 15 s
    r.run_until(t - 10)
    before = r.survived()
    r.run_until(t)
    check("refused for 2.5 s only: survived at the usual time, MINIMAL 1 s later",
          not before and r.survived(), u.dev.counters()[2])
    finish(u)

    u = Unit("adv-refused-later")
    r = u.boot()
    t = survive - 2500
    r.run_until(t)
    r.refuse = 0x0C
    r.call("user_app_adv_undirect_complete", 0x0C)
    r.run_until(survive + 500)
    before, r.refuse = r.survived(), None
    r.run_until(survive + 4000)             # the start 1.5 s after the check, then two checks
    check("refused around the check: survived after the next start that is not",
          not before and r.survived(), f"{before} {u.dev.counters()}")
    finish(u)

    u = Unit("adv-refused-late")
    r = u.boot()
    r.run_until(survive - 10)
    r.call("user_app_adv_undirect_complete", GAP_ERR_CANCELED)
    r.run_until(survive)                            # the check, then the refusal of that start
    r.refuse = 0x0C
    r.call("user_app_adv_undirect_complete", 0x0C)
    t = reset_time(r, 600_000)
    check("started just before the check, refused just after it, and so on: a reset, not survived",
          t is not None and 45_000 <= t - survive <= 60_000 and not r.survived(),
          f"{t} {u.dev.counters()}")
    finish(u)

    u = Unit("adv-restart")
    r = u.boot()
    r.run_until(survive - 10)
    r.call("user_app_adv_undirect_complete", GAP_ERR_CANCELED)
    r.run_until(survive + 1000)
    check("started just before the check, not refused: survived 1 s later", r.survived(),
          u.dev.counters()[2])
    finish(u)

    u = Unit("adv-refused-deadline")
    r = refused_boot(u, "power")
    r.run_until(59_990)
    r.refuse = None
    r.call("user_app_adv_start")
    t = reset_time(r, 61_000)
    check("the first start that is not refused comes just before the deadline: survived, no reset",
          t is None and r.survived(), f"{t} {u.dev.counters()}")
    finish(u)

    u = Unit("adv-refused-client")
    r = u.boot()
    for f in ("default_app_on_connection", "app_easy_gap_param_update_start"):
        r.e.stub(r.e.elf.addr(f), f, lambda _e: None)
    param = r.e.alloc(32)
    r.e.write(param, bytes(32))
    r.run_until(5000)
    r.call("user_app_adv_undirect_complete", 0x0C)
    r.call("user_app_connection", 0, param)         # app_env is all zero: a valid connection index
    r.run_until(survive)
    check("the end, then a client: survived at the usual time", r.survived(), u.dev.counters()[2])
    finish(u)

    u = Unit("adv-client-leaves")
    r = u.boot()
    for f in ("default_app_on_connection", "app_easy_gap_param_update_start"):
        r.e.stub(r.e.elf.addr(f), f, lambda _e: None)
    param = r.e.alloc(32)
    r.e.write(param, bytes(32))
    r.run_until(5000)
    r.call("user_app_connection", 0, param)
    r.run_until(survive - 10)
    r.call("user_app_disconnect", param)
    t = reset_time(r, survive + 1000)
    check("a client leaves just before the check: survived 1 s later", t is None and r.survived(),
          f"{t} {u.dev.counters()}")
    finish(u)

    u = Unit("adv-refused-alone", other_valid=False)
    r = refused_boot(u, "power")
    check("no other firmware to go back to: no reset", reset_time(r, 600_000) is None)
    finish(u)

    if is_minimal():
        return
    u = Unit("adv-refused-hold")
    r = u.boot()
    r.connect()
    r.command(b"HOLD")
    r.run_until(120_000)
    r.refuse = 0x0C
    r.disconnect()
    t = reset_time(r, 600_000)
    check("refused after a HOLD session: a reset 60 s later, not survived",
          t == 180_000 and not r.survived(), f"{t} {u.dev.counters()}")
    finish(u)

    u = Unit("adv-refused-safe")
    crash_boot(u, "power", 60_000)
    for _ in range(2):
        crash_boot(u, "wdog", 60_000)
    r = refused_boot(u, "wdog")
    mode, t = r.diag()["mode"], reset_time(r, 600_000)
    check("refused in safe mode: a reset at 60 s, not survived",
          mode == MODE["safe"] and t == 60_000 and not r.survived(), f"mode {mode}, {t}")
    finish(u)

    def safe_boot(name: str, **flash) -> tuple[Unit, Run]:
        """In safe mode, BLE up at the first check: no guard timer runs any more."""
        u = Unit(name, **flash)
        crash_boot(u, "power", 60_000)
        for _ in range(2):
            crash_boot(u, "wdog", 60_000)
        r = u.boot("wdog")
        r.run_until(300_000)
        assert r.diag()["mode"] == MODE["safe"] and not r.timers
        return u, r

    def down(r: Run):
        r.refuse = 0x0C
        r.call("user_app_adv_undirect_complete", 0x0C)

    u, r = safe_boot("adv-lost-safe")
    down(r)
    got = [(reset_time(r, 900_000), r.survived())]
    for _ in range(2):
        u.end(r)
        r = u.boot("sw")
        r.run_until(20_000)
        down(r)
        got.append((reset_time(r, 900_000), r.survived()))
    u.end(r)
    check("safe mode, advertising ends after the check and does not come back: a reset 60 s later",
          got == [(360_000, False)] + [(80_000, False)] * 2, f"{got} {u.dev.counters()}")
    r = u.boot("sw")
    check("... after three such boots the other firmware is back", r.reset_at_boot
          and u.dev.next_bank(rom_releases_dpd=False).bank == 1)
    finish(u)

    u, r = safe_boot("adv-back-safe")
    for t in (300_000, 400_000):                    # the time without BLE counts anew
        r.run_until(t)
        down(r)
        r.run_until(t + 40_000)
        r.refuse = None
        r.call("user_app_adv_start")
        r.run_until(t + 50_000)
    check("... back after 40 s, twice: no reset, no timer left, still not survived",
          not r.e.resets and not r.timers and not r.survived(), f"{r.timers} {u.dev.counters()}")
    finish(u)

    u, r = safe_boot("adv-lost-alone", other_valid=False)
    down(r)
    check("... no other firmware to go back to: no reset", reset_time(r, 900_000) is None)
    finish(u)


def scenario_upload_aborted():
    print("\n== an upload that ends before the boot is marked survived: flash back in deep power-down ==")
    u = Unit("upload-aborted")
    r = u.boot()
    e, param, info = r.e, r.e.alloc(8), r.e.alloc(4)
    flash, status, checks = u.dev.flash, [], []
    e.stub(e.elf.addr("suotar_send_status_update_req"), "status", lambda em: status.append(em.arg(0) & 0xFF))
    e.probe(e.elf.addr("boot_guard_check_step"), lambda _em: checks.append(r.now))
    r.call("app_suotar_init")
    r.run_until(5000)                   # the attempt bit and the check of the other bank are done
    r.connect()
    r.call("__wrap_app_suotar_read_mem", 0x13000000, info)
    awake = not flash.dpd
    r.run_until(7000)
    awake = awake and not flash.dpd
    r.call("user_app_disconnect", param)
    down, n = flash.dpd, len(checks)
    check("session open: flash awake; link lost: deep power-down", status == [0x10] and awake and down,
          f"statuses {status}, awake {awake}, dpd {down}")
    r.run_until(60_000)
    check("... and also after the check that the guard timer starts later", len(checks) > n and flash.dpd,
          f"checks at {checks[n:]} ms, dpd {flash.dpd}")
    finish(u)


def scenario_minimal():
    print("\n== MINIMAL: no window/HOLD/safe mode; crash counter and DIAG fields ==")
    u = Unit("minimal")
    r = u.boot()
    adv, intv = r.advert()
    check("advert: no recovery AD (no peripherals to hold off)", rc_ad(adv) is None, adv.hex())
    check("advert interval 1500 ms (MINIMAL keeps the shorter interval)", intv == MINIMAL_SLOTS,
          f"{intv} slots")
    check("HOLD refused with ATT 0x81", r.command(b"HOLD") == ATT_ERR_WINDOW_CLOSED)
    r.run_until(BOOT_SURVIVE)
    check("survived at 15 s (unchanged)", r.survived(), u.dev.counters()[2])
    r.run_until(60_000)
    u.end(r)
    for i in range(3):
        r = u.boot("wdog")
        r.run_until(BOOT_SURVIVE)
        u.end(r)
    dg = r.diag()
    check("3 watchdog resets: counter 3 in DIAG, mode normal (no safe mode in MINIMAL)",
          dg["crash_count"] == 3 and dg["mode"] == 0 and "safe_at_boot" not in dg["rc_flag_names"],
          str(dg))
    check("RESUME accepted, clears the counter", r.command(b"RESUME") == 0
          and r.diag()["crash_count"] == 0)
    finish(u)

    u = Unit("minimal-clean")
    crash_boot(u, "power", 60_000)
    r = u.boot("wdog")
    r.run_until(CLEAN_MS - 10)
    dg = r.diag()
    check("counter still 1 just before 35 min", dg["crash_count"] == 1
          and "clean" not in dg["rc_flag_names"], str(dg))
    r.run_until(CLEAN_MS)
    dg = r.diag()
    check("cleared 35 min after the reset, no recovery timer left", dg["crash_count"] == 0
          and "clean" in dg["rc_flag_names"] and not r.timers, str(dg))
    finish(u)
    clean_stack_reset(0)


BOOT_SURVIVE = 15_000


def scenario_fault_command():
    print("\n== CONTROL FAULT: test images only (make RECOVERY_TEST=1) ==")
    u = Unit("fault")
    r = u.boot()
    test_image = r.e.elf.has("fault_timer_cb")
    rc = r.command(b"FAULT")
    dg = r.diag()
    if not test_image:
        check("production image: FAULT refused with ATT 0x80, no test build flag",
              rc == ATT_ERR_APP_ERROR and not dg["build"] & 0x20, f"rc={rc:#x}")
    else:
        check("test image: FAULT accepted, DIAG build flag bit5", rc == 0 and dg["build"] & 0x20,
              f"rc={rc:#x} build {dg['build']:#x}")
    finish(u)


def main():
    print(f"build under test: {build_id()}")
    scenario_layout()
    scenario_startup()
    scenario_fault_command()
    if is_minimal():
        scenario_minimal()
    else:
        scenario_window()
        scenario_plain_connect()
        scenario_hold()
        scenario_crash_loop()
        scenario_por_and_clean()
    scenario_adv_return()
    scenario_adv_refused()
    scenario_upload_aborted()
    failed = [x for x in RESULTS if not x[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    print(f"build under test: {build_id()}")
    for name, _, detail in failed:
        print(f"FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
