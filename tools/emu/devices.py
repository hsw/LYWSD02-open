# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The devices around the DA14585 on the clock's board, all of them working.

fwboard.new_emu() connects them to every emulated clock, so a test sees a healthy unit unless
it breaks something itself:

  Emu.devices.rtc      BM8563 (i2cmodel.Bm8563) with a valid time, START at the reset
  Emu.devices.sensor   SHTC3 (i2cmodel.Shtc3)
  Emu.devices.battery_mv   what the ADC measures on the battery input
  Emu.devices.clock    the time the chips see, in ms; default: the fake clock of the emulator

Faults: no_rtc() and no_sensor() this chip does not answer on the I2C bus, absent() neither does;
dead_bus() the I2C controller does not finish a transfer either, so each one ends with the
timeout of our HAL (slow to emulate); repair() ends them all. Meanwhile the chips keep their
state and the time runs. The slaves have finer faults (refuse, nack, refuse_readback).

The SPI flash is given to new_emu() by the test, because it outlives a reset. The other
devices are new, as after a power loss with a set clock, in every emulated boot.

PanelBusy is the panel's BUSY line with the wake-up controller. It needs the kernel timers of
test_recovery.Run, which connects it. The rest of the panel, its words and its picture, is in
panel.py.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from emu_core import dwarf_lookup
from i2cmodel import Bm8563, DwI2c, Shtc3
from panel import A1, LN

START = dt.datetime(2026, 12, 24, 12, 0, 0)     # RTC time at the reset (UTC)
BATTERY_MV = 2_950

# bits and fields of GP_ADC_CTRL_REG and GP_ADC_CTRL2_REG
ADC_EN, ADC_SE, ADC_MUTE, ADC_SEL_SHIFT = 0x0001, 0x0800, 0x1000, 6
ADC_ATTN3X = 0x0002
ADC_VBAT3V = 7                                  # the input: battery
ADC_STEP_MV = 3600 / 1023.5                     # one step of the result, on the battery input


class Devices:
    """The chips and the battery of the emulated clock `e`, connected and working."""

    def __init__(self, e):
        self.e = e
        self.clock = lambda: e.now_us / 1000
        # not self.clock itself: a harness puts another one in its place
        self.rtc = Bm8563(START, clock=lambda: self.clock())
        self.sensor = Shtc3(clock=lambda: self.clock())
        self.i2c = DwI2c(status_stop=False)
        self.battery_mv = BATTERY_MV
        self.repair()
        e.attach_adc(self.adc_result)

    def no_rtc(self):
        self.i2c.slaves.pop(self.rtc.addr, None)

    def no_sensor(self):
        self.i2c.slaves.pop(self.sensor.addr, None)

    def absent(self):
        self.i2c.slaves = {}

    def dead_bus(self):
        self.e.attach_i2c(None)

    def repair(self):
        self.i2c.slaves = {s.addr: s for s in (self.rtc, self.sensor)}
        self.e.attach_i2c(self.i2c)

    def adc_result(self, ctrl: int, ctrl2: int) -> int:
        """One conversion (10 bits, no offset error). A muted input is the middle of the range.
        The battery input, single-ended with the 3x attenuator, has a full scale of 3.6 V. No
        other input is modelled: 0."""
        if not ctrl & ADC_EN:
            return 0
        if ctrl & ADC_MUTE:
            return 0x200
        if ctrl & ADC_SE and ctrl2 & ADC_ATTN3X and ctrl >> ADC_SEL_SHIFT & 0xF == ADC_VBAT3V:
            return min(0x3FF, round(self.battery_mv / ADC_STEP_MV))
        return 0


# ------------------------------------------------------------------------------------
# the panel's BUSY line
# ------------------------------------------------------------------------------------

BUSY_PORT, BUSY_PIN = 0, 7
DRF_STEPS = (1, 4)                              # of a display job: send the image, start a refresh


@dataclass
class Wave:
    """What BUSY does: low from the start of a refresh, high `rise` ms later. The default is what
    was measured on a WF clock. PanelBusy looks at it at each refresh, so a test may change it."""
    rise: dict[str, int] = field(             # partial, first and second pass of a full -> ms
        default_factory=lambda: {"partial": 1_200, "full1": 2_450, "full2": 1_500,
                                 "ln full": 2_900})     # LN: from the battery saver's code
    glitch: int | None = None                 # a short high pulse, this long after the start; it
                                              # is over before the kernel runs the message
    stuck: str | None = None                  # "low" or "high": the line does not move
    race: bool = False                        # the timer's callback runs before the message


class PanelBusy:
    """BUSY and the wake-up controller for a test_recovery.Run `r`, which asks for next_event()
    and calls fire() and deliver().

    The line is high except while a refresh runs: from the job step that starts it until the
    waveform is over or the panel is reset; a power-off does not move it. This follows the steps
    of the job, not the wire: that they send the reset, the refresh and the power-off, and when,
    is for panel.update_faults() to check. W2 and W3 have WF's steps and, not measured, WF's
    times; LN has one refresh in a full, times from the battery saver. A1 has other steps and the
    firmware does not look during its fixed waits: there the line is high until a test moves it
    (set_busy()).

    hal_da14585_wake_arm() / _disarm() run for real; the model notes the pin and the polarity,
    and an event calls the HAL's wake_isr(). The controller disables itself after one event, as
    the handler of the SDK does. The kernel's ke_msg_send_basic() is replaced: deliver() gives
    the messages to TASK_APP as the kernel would."""

    def __init__(self, r, wave: Wave, ptype: int):
        self.r, self.wave, self.ptype = r, wave, ptype
        self.moves = ptype != A1
        self.first_pass = "ln full" if ptype == LN else "full1"
        # the steps that reset the panel, partial and full: one before each pass
        self.reset_steps = (0,), (0,) if ptype == LN else (0, 3)
        self.armed = False
        self.arm_calls = self.disarm_calls = self.rearms = 0
        self.pol_high = True
        self.queue: list[tuple[int, int, int]] = []     # (id, dest, src) posted
        self.posted = 0                       # messages sent (ke_msg_send_basic), delivered
        self.to_app = 0                       # ... of them addressed to TASK_APP
        self.handled = 0                      # runs of eink_busy_msg()
        self.refreshing = False               # from the start of a refresh to the next reset
        self.first_arm = False                # the next arm is the first one of this refresh
        self.events: list[tuple[int, str]] = []         # pending (t, what)
        self.steps: list[tuple[int, int, int]] = []     # (t, step, full)
        e = r.e
        elf = e.elf
        s, _ = dwarf_lookup(elf.path, ("eink.c",), structs=("eink_job_t",))
        job = s["eink_job_t"]
        _, en = dwarf_lookup(elf.path, ("app_easy_msg_utils.c",), enumerators=("TASK_APP",))
        self.task_app = en["TASK_APP"]
        self.param = e.alloc(8)               # the (empty) parameter of a basic message
        # DISP_JOB: eink_job, or tjob.base (offset 0) in the EINK_TEST image
        self.job = elf.addr("eink_job") if elf.has("eink_job") else elf.addr("tjob")
        self.off_step, self.off_full = job["step"][0], job["full"][0]
        self.entry = elf.addr("app_entry_point_handler")
        self.set_busy(wave.stuck != "low")

        def post(em):                         # ke_msg_send_basic(id, dest, src)
            self.queue.append(tuple(em.arg(i) & 0xFFFF for i in range(3)))

        def busy_msg(_em):
            self.handled += 1
        e.probe(elf.addr("hal_da14585_wake_arm"), self._arm)
        e.probe(elf.addr("hal_da14585_wake_disarm"), self._disarm)
        e.probe(elf.addr("eink_busy_msg"), busy_msg)
        e.probe(elf.addr("eink_job_step"), self._step)
        e.rom_impl("ke_msg_send_basic", post)
        e.stub(elf.addr("arch_ble_force_wakeup"), "arch_ble_force_wakeup", lambda _em: 0)

    # ---- what the firmware does ----------------------------------------------------------
    def _arm(self, em):
        p = em.arg(0)
        assert (p & 0xFF, (p >> 8) & 0xFF) == (BUSY_PORT, BUSY_PIN), hex(p)
        self.arm_calls += 1
        self.rearms += not self.first_arm
        self.first_arm = False
        self.pol_high = bool(em.arg(1) & 0xFF)
        self.armed = True

    def _disarm(self, _em):
        self.disarm_calls += 1
        self.armed = False

    def _step(self, em):
        j = em.arg(0)
        if j != self.job:
            return
        step, full = em.u8(j + self.off_step), em.u8(j + self.off_full)
        self.steps.append((self.r.now, step, full))
        if not self.moves:
            return
        if step in DRF_STEPS:
            self._start("partial" if not full else self.first_pass if step == 1 else "full2")
        elif self.refreshing and step in self.reset_steps[full]:
            self.refreshing, self.events = False, []
            if self.wave.stuck is None:
                self.set_busy(True)

    def _start(self, kind: str):
        self.refreshing = self.first_arm = True
        self.events = []
        self.set_busy(self.wave.stuck == "high")
        if self.wave.stuck is None:
            self.events.append((self.r.now + self.wave.rise[kind], "rise"))
            if self.wave.glitch is not None:
                self.events.append((self.r.now + self.wave.glitch, "glitch"))

    # ---- the line --------------------------------------------------------------------------
    def set_busy(self, high: bool):
        g, bit = self.r.e.gpio, 1 << BUSY_PIN
        g.inputs[BUSY_PORT] = g.inputs[BUSY_PORT] | bit if high else g.inputs[BUSY_PORT] & ~bit

    def next_event(self) -> int | None:
        """When the line changes next, ms."""
        return min(self.events)[0] if self.events else None

    def fire(self):
        """The next change of the line, with everything it causes."""
        r, e = self.r, self.r.e
        ev = min(self.events)
        self.events.remove(ev)
        r.now, what = ev
        self.set_busy(what != "low")
        if what == "glitch":
            self.events.append((r.now + 50, "low"))
        if what == "rise":
            self.events.clear()               # the refresh is over, and a glitch with it
        if what == "low" or not (self.armed and self.pol_high):
            return
        self.armed = False                    # no more interrupts until the next arm
        e.call(e.elf.addr("wake_isr"))        # periph_init(), as after a sleep, and eink_busy_isr()
        if what == "glitch":
            self.set_busy(False)              # the pulse is over before the kernel runs
        if self.wave.race:                    # the timer of the longest wait is already queued
            due = sorted((t, h) for h, t in r.timers.items() if t[0] <= r.now)
            for timer, h in due:              # one of them may cancel or set again a later one
                if r.timers.get(h) == timer and not e.resets:
                    r.expire(h)
        self.deliver()

    def deliver(self):
        """The kernel runs the queued messages: TASK_APP's default handler is
        app_entry_point_handler(msgid, param, dest_id, src_id). A reset loses them."""
        if self.r.e.resets:
            return
        q, self.queue = self.queue, []
        for msgid, dest, src in q:
            self.posted += 1
            if dest == self.task_app:
                self.to_app += 1
                self.r.e.call(self.entry, msgid, self.param, dest, src)
