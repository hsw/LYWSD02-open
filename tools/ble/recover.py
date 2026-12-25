#!/usr/bin/env python3
"""Catch an LYWSD02-open clock in its recovery window and keep it there.

    uv run --with bleak python -I recover.py [--address <MAC|uuid>] [--action ...]

After every reset the FULL firmware advertises for RECOVERY_WINDOW_MS (10 s) with a
recovery Service Data entry (AD type 0x21, vendor service UUID 6e440001-..., data
[mode, crash counter]) at a 100 ms interval, before it touches any peripheral. In safe
mode (3 watchdog/fault resets in a row) it advertises the same entry with mode 4
indefinitely. This tool:

  1. scans until it sees that entry (optionally from one address), the device
     reset by a battery pull or `suota_upload.py`/REBOOT,
  2. connects at once and writes CONTROL "HOLD" (peripherals stay off while this
     client is connected, plus RECOVERY_DEBOUNCE_MS = 10 s after it disconnects),
  3. prints BOOT_STATUS and DIAG, then runs the chosen action or a menu:
     rollback (to the stock bank, verified by reconnecting), reboot, resume (clear the
     crash counter and start the peripherals now), diag, status, quit.

HOLD is refused (ATT 0x81) once the window has closed: the tool reports it and goes
on with the menu (the device then runs normally). The MINIMAL image has no window and
no recovery advert: use --address X --no-wait --no-hold there (connect to that device
whatever it advertises; HOLD is always refused by MINIMAL).

`--action fault` (menu: f) writes CONTROL "FAULT": only test images built with
`make RECOVERY_TEST=1` accept it (the CPU hangs, the watchdog resets it, the crash
counter counts it); production images answer ATT 0x80.

Exit codes: 0 done, 1 failure (not found, HOLD refused when --require-hold,
command rejected, rollback failed), 3 aborted by the user, 4 rollback outcome
uncertain: not reached again, or not shown to be stock (see suota_upload.py).
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Callable, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import suota_proto as P  # noqa: E402
import suota_upload as U  # noqa: E402

RC_OK, RC_FAIL, RC_ABORTED, RC_UNCERTAIN = 0, 1, 3, 4
ACTIONS = ("menu", "rollback", "reboot", "resume", "diag", "status", "fault", "none")
MENU = "[r]ollback  re[b]oot  re[s]ume  [d]iag  s[t]atus  [f]ault (test image)  [q]uit"
MENU_KEYS = {"r": "rollback", "b": "reboot", "s": "resume", "d": "diag", "t": "status",
             "f": "fault", "q": "quit", "": "quit"}
CONTROL_FAULT = b"FAULT"       # make RECOVERY_TEST=1 images only


def att_code(exc: BaseException) -> Optional[int]:
    """Best-effort ATT error code from a bleak write exception."""
    text = str(exc).lower()
    for code in (0x81, 0x80):
        if f"0x{code:02x}" in text or f"error {code}" in text or f"code={code}" in text:
            return code
    return None


async def find_recovery_device(scan: Callable, address: Optional[str], timeout: float, out=print,
                               any_advert: bool = False):
    """scan(match, timeout) -> device or None; match(addr, name, service_data) -> bool.
    Returns (device, RecoveryAdv or None, name) or None. any_advert: take the first advert
    from `address` whatever it carries (MINIMAL, or a device past its window)."""
    found = {}

    def match(addr: str, name: Optional[str], service_data) -> bool:
        if address and addr.lower() != address.lower():
            return False
        rc = P.parse_recovery_adv(service_data)
        if rc is None and not any_advert:
            return False
        found.update(rc=rc, name=P.printable(name or ""), addr=addr)
        return True

    what = "an advert" if any_advert else "a recovery advert"
    out(f"Waiting up to {timeout:.0f} s for {what}"
        f"{' from ' + address if address else ''}"
        f"{'' if any_advert else ' (reset the clock now)'} ...")
    dev = await scan(match, timeout)
    if dev is None:
        return None
    rc = found["rc"]
    state = (f"recovery mode {rc.mode_name}, crash counter {rc.crash_count}" if rc
             else "no recovery flag in the advert")
    out(f"Found {found['addr']} {found['name']}: {state}")
    return dev, rc, found["name"]


async def read_diag(t: U.Transport) -> Optional[P.Diag]:
    if not t.has_service(P.VENDOR_SERVICE_UUID):
        return None
    return P.parse_diag(await t.read(P.DIAG_UUID))


async def show_state(t: U.Transport, out=print) -> Optional[P.Diag]:
    st = await U.read_boot_status(t)
    if st is None:
        out("No vendor service: stock (or foreign) firmware.")
        return None
    out(st.describe())
    try:
        dg = await read_diag(t)
    except P.DiagError as e:
        out(f"DIAG unreadable: {e}")
        return None
    if dg is not None:
        out(dg.describe())
    return dg


async def send_hold(t: U.Transport, out=print) -> bool:
    try:
        await t.write(P.CONTROL_UUID, P.CONTROL_HOLD, True)
    except Exception as e:  # noqa: BLE001
        code = att_code(e)
        why = ("the recovery window has closed (or MINIMAL image)" if code == P.ATT_ERR_WINDOW_CLOSED
               else "rejected")
        out(f"HOLD refused: {why} ({e!r}). The device runs normally.")
        return False
    out("HOLD accepted: peripherals stay off while connected and 10 s after disconnect.")
    return True


async def send_simple(t: U.Transport, cmd: bytes, out=print) -> bool:
    try:
        await t.write(P.CONTROL_UUID, cmd, True)
    except Exception as e:  # noqa: BLE001
        out(f"{cmd.decode()} rejected: {e!r}")
        return False
    out(f"{cmd.decode()} accepted.")
    return True


async def run_action(t: U.Transport, action: str, out, rollback: Callable) -> Optional[int]:
    """Run one action; returns an exit code to stop with, or None to continue the menu."""
    if action == "rollback":
        return await rollback()
    if action == "reboot":
        return RC_OK if await send_simple(t, P.CONTROL_REBOOT, out) else RC_FAIL
    if action == "resume":
        ok = await send_simple(t, P.CONTROL_RESUME, out)
        if ok:
            out("Crash counter cleared; the peripherals start now (safe mode left).")
        return None if ok else RC_FAIL
    if action == "diag":
        dg = await read_diag(t)
        out(dg.describe() if dg else "No vendor service.")
        return None
    if action == "status":
        await U.cmd_status(t, out)
        return None
    if action == "fault":
        ok = await send_simple(t, CONTROL_FAULT, out)
        if ok:
            out("The CPU hangs in 0.5 s; the watchdog resets it (counted as a crash).")
        return RC_OK if ok else RC_FAIL
    return RC_OK                       # quit / none


async def recover(t: U.Transport, *, hold: bool, require_hold: bool, action: str, ask, out,
                  rollback: Callable) -> int:
    held = await send_hold(t, out) if hold else False
    if hold and not held and require_hold:
        return RC_FAIL
    await show_state(t, out)
    if action != "menu":
        rc = await run_action(t, action, out, rollback)
        return RC_OK if rc is None else rc
    while True:
        try:
            key = ask(f"{MENU} > ").strip().lower()[:1]
        except EOFError:
            key = "q"
        act = MENU_KEYS.get(key)
        if act is None:
            out(f"unknown choice {key!r}")
            continue
        if act == "quit":
            if held:
                out("Disconnecting: the device starts its peripherals 10 s from now.")
            return RC_OK
        rc = await run_action(t, act, out, rollback)
        if rc is not None:
            return rc


# --------------------------------------------------------------------------
# BLE (the only part that touches real hardware; tests replace scan/connect)

async def bleak_scan(match, timeout: float):
    from bleak import BleakScanner
    return await BleakScanner.find_device_by_filter(
        lambda d, adv: match(d.address, adv.local_name or d.name, adv.service_data),
        timeout=timeout)


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--address", help="only this device (MAC on Linux, CoreBluetooth UUID on macOS)")
    ap.add_argument("--timeout", type=U.seconds, default=120.0,
                    help="how long to wait for the recovery advert (s, default 120)")
    ap.add_argument("--connect-timeout", type=U.seconds, default=30.0)
    ap.add_argument("--action", choices=ACTIONS, default="menu",
                    help="run one action instead of the menu ('none': HOLD, show state, quit)")
    ap.add_argument("--no-hold", action="store_true", help="do not send HOLD (MINIMAL image)")
    ap.add_argument("--no-wait", action="store_true",
                    help="with --address: connect on any advert, no recovery flag needed")
    ap.add_argument("--require-hold", action="store_true",
                    help="stop with exit code 1 if HOLD is refused")
    ap.add_argument("--yes", action="store_true", help="no confirmation prompt for rollback")
    ap.add_argument("--verify-timeout", type=U.seconds, default=U.ROLLBACK_VERIFY_TIMEOUT,
                    help="rollback: seconds to keep trying to reconnect after the reset "
                         "(default %(default)s); the last try "
                         f"gets {U.ROLLBACK_LAST_ATTEMPT:.0f} s at least")
    return ap


async def amain(a, scan=bleak_scan, connect_dev=U.bleak_connect, ask=input, out=print) -> int:
    if a.no_wait and not a.address:
        out("ERROR: --no-wait needs --address")
        return RC_FAIL
    hit = await find_recovery_device(scan, a.address, a.timeout, out, any_advert=a.no_wait)
    if hit is None:
        out("ERROR: no recovery advert seen. Reset the clock (battery out/in) and run again.")
        return RC_FAIL
    dev, _rc, name = hit
    # the window is 10 s: connect straight away, no second scan
    async with connect_dev(dev, name, a.connect_timeout) as t:
        def reconnect():
            return U.connect_transport(argparse.Namespace(address=getattr(dev, "address", a.address),
                                                          connect_timeout=a.connect_timeout))

        def rollback():
            return U.cmd_rollback(t, a.yes, ask=ask, out=out, connect=reconnect,
                                  verify_timeout=a.verify_timeout)
        return await recover(t, hold=not a.no_hold, require_hold=a.require_hold, action=a.action,
                             ask=ask, out=out, rollback=rollback)


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return U.run(amain(a))
    except KeyboardInterrupt:
        return RC_ABORTED
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return RC_FAIL


if __name__ == "__main__":
    sys.exit(main())
