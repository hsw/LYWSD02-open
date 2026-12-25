#!/usr/bin/env python3
"""Upload a Dialog single-image firmware to a DA14585 (Xiaomi LYWSD02) over SUOTA.

    uv run --with bleak python -I suota_upload.py --address <MAC|uuid> --image fw.img [options]

Protocol logic lives in suota_proto.py (pure, transport-agnostic); this file is the
CLI, the asyncio runner and the bleak transport.  ``--dry-run`` never touches BLE.

TODO: connecting through an ESPHome Bluetooth proxy (bleak-esphome) -- implement
another ``Transport`` subclass; the runner needs nothing else.

Exit codes
  upload:   0 success, 1 upload/transport failure (SERVICE_EXIT sent), 2 refused before
            anything was written (bad image, bank policy, size, plan validation,
            malformed BOOT_STATUS), 3 aborted by the user
  status:   0, or 2 on a malformed BOOT_STATUS
  rollback: 0 verified (the device came back with the stock version that the other bank
            had), 1 refused / rejected by the firmware (ATT error) / device still runs
            the open firmware, 2 malformed BOOT_STATUS before the rollback, 3 aborted by the
            user, 4 uncertain (when the time was up, the device could not be reached, or it
            showed neither that version nor a good BOOT_STATUS)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import os
import sys
from collections import deque
from typing import Callable, Deque, List, Optional, Tuple

# make the sibling module importable under `python -I` (isolated mode drops the script dir)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import suota_proto as P  # noqa: E402

RC_OK, RC_FAIL, RC_REFUSED, RC_ABORTED, RC_UNCERTAIN = 0, 1, 2, 3, 4
VERDICTS = {RC_OK: "VERIFIED", RC_FAIL: "FAILED", RC_UNCERTAIN: "UNCERTAIN"}  # of a rollback

STATUS_TIMEOUT = 10.0
FIRST_BLOCK_TIMEOUT = 30.0  # first block triggers header check + flash erase
END_TIMEOUT = 15.0
# open firmware: MEM_DEV refused with NOT_READY (0x20) while its background CRC check of the
# banks runs (about a second, from 1 s after boot, or after a refused MEM_DEV); nothing was
# written, the same session starts again
NOT_READY_RETRIES = 8
NOT_READY_DELAY = 2.0
# before planning: wait until BOOT_STATUS reports that check (byte 30 bit6 or bit7)
CRC_WAIT_TIMEOUT = 30.0
CRC_WAIT_POLL = 1.0

# rollback verification
ROLLBACK_ATT_GRACE = 1.5  # after a failed write: time for the stack to notice a disconnect
ROLLBACK_DROP_WAIT = 10.0  # after a clean write: wait this long for the device to reset
ROLLBACK_FIRST_DELAY = 3.0  # before the first reconnect attempt
ROLLBACK_RETRY_DELAY = 3.0
ROLLBACK_VERIFY_TIMEOUT = 60.0
ROLLBACK_LAST_ATTEMPT = 20.0  # an attempt that starts just before the timeout still gets this long
# each step after the outcome is known (SERVICE_EXIT, REBOOT, a disconnect, the end of the program):
# longer than any that works, so the device or the host's Bluetooth stack does not answer
CLOSE_TIMEOUT = 10.0
VERSION_TIMEOUT = 5.0  # one read of a version; both fit into ROLLBACK_LAST_ATTEMPT


# --------------------------------------------------------------------------
# The end of a wait


async def give_up_after(timeout: float, coro, cleanup: float = 0.0):
    """The result of ``coro``, or asyncio.TimeoutError. Unlike ``asyncio.wait_for()`` it does not
    depend on how ``coro`` takes its cancellation: that may wait for a Bluetooth stack that never
    answers. After ``cleanup`` more seconds the task is left behind, and run() ends without it."""
    task = asyncio.ensure_future(coro)
    try:
        await asyncio.wait({task}, timeout=timeout)
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=cleanup)
    finally:
        task.cancel()  # still cleaning up, or this wait itself was cancelled; else nothing happens
    if not task.done() or task.cancelled():
        raise asyncio.TimeoutError
    return task.result()


def run(coro) -> int:
    """``asyncio.run()``, but tasks that do not end when they are cancelled hold back the result for
    CLOSE_TIMEOUT only."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            left = asyncio.all_tasks(loop)  # those of give_up_after(); after Ctrl-C all of them
            for task in left:
                task.cancel()
            if left:
                loop.run_until_complete(asyncio.wait(left, timeout=CLOSE_TIMEOUT))
        finally:
            loop.set_exception_handler(lambda *_: None)  # no complaint about what is still pending
            loop.close()


# --------------------------------------------------------------------------
# Transports


class Transport:
    """Minimal GATT interface the runner needs."""

    async def read(self, uuid: str) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError

    async def write(self, uuid: str, data: bytes, response: bool) -> None:  # pragma: no cover
        raise NotImplementedError

    async def start_notify(self, uuid: str, cb: Callable[[bytes], None]) -> None:  # pragma: no cover
        raise NotImplementedError

    async def stop_notify(self, uuid: str) -> None:  # pragma: no cover
        pass

    def link_mtu(self) -> Optional[int]:
        return None

    def has_service(self, uuid: str) -> bool:
        return True

    def has_characteristic(self, uuid: str) -> bool:
        return True

    def is_connected(self) -> bool:
        return True

    async def disconnect(self) -> None:
        pass

    def adv_name(self) -> Optional[str]:
        """Advertised name seen when connecting, if known."""
        return None


class BleakTransport(Transport):
    def __init__(self, client, name: Optional[str] = None):
        self.c = client
        self.name = name

    def is_connected(self):
        try:
            return bool(self.c.is_connected)
        except Exception:  # noqa: BLE001
            return False

    async def disconnect(self):
        await give_up_after(CLOSE_TIMEOUT, self.c.disconnect())

    def adv_name(self):
        return self.name

    async def read(self, uuid):
        return bytes(await self.c.read_gatt_char(uuid))

    async def write(self, uuid, data, response):
        P.check_write_target(uuid)      # never fafafa01 (stock history erase), allowlist
        await self.c.write_gatt_char(uuid, data, response=response)

    async def start_notify(self, uuid, cb):
        await self.c.start_notify(uuid, lambda _c, d: cb(bytes(d)))

    async def stop_notify(self, uuid):
        await self.c.stop_notify(uuid)

    def has_service(self, uuid):
        if any(sv.uuid.lower() == uuid for sv in self.c.services):
            return True
        # Images up to 0.1.0 declared the vendor service with a 2-byte UUID (0x5999, the
        # first two bytes of the 128-bit one); their characteristics carry the full UUIDs.
        if uuid == P.VENDOR_SERVICE_UUID:
            tail = uuid[8:]
            return any(ch.uuid.lower().startswith("6e4400") and ch.uuid.lower()[8:] == tail
                       for sv in self.c.services for ch in sv.characteristics)
        return False

    def has_characteristic(self, uuid):
        return any(ch.uuid.lower() == uuid for sv in self.c.services for ch in sv.characteristics)

    def link_mtu(self):
        try:
            return int(self.c.mtu_size)
        except Exception:
            return None


class DryRunTransport(Transport):
    """Prints every write and plays a well-behaved receiver (no BLE at all)."""

    def __init__(self, out: Callable[[str], None] = print, full_hex: bool = False):
        self.out = out
        self.full_hex = full_hex
        self.cb: Optional[Callable[[bytes], None]] = None
        self.n = 0
        self.patch_len = 0
        self.got = 0

    async def start_notify(self, uuid, cb):
        self.cb = cb

    async def write(self, uuid, data, response):
        self.n += 1
        name = next(k for k, v in P.CHAR_UUIDS.items() if v == uuid)
        mode = "write" if response else "write-no-rsp"
        hx = data.hex() if (self.full_hex or len(data) <= 16) else data[:16].hex() + f"..(+{len(data) - 16} B)"
        self.out(f"  {self.n:4d}. {mode:12s} {name:10s} [{len(data):3d} B] {hx}")
        if name == "MEM_DEV":
            v = int.from_bytes(data, "little")
            if v >> 24 == P.MEM_TYPE_SPI:
                self._notify(P.ST_IMG_STARTED)
            elif v == P.CMD_IMG_END:
                self._notify(P.ST_CMP_OK)
        elif name == "PATCH_LEN":
            self.patch_len = int.from_bytes(data, "little")
            self.got = 0
        elif name == "PATCH_DATA":
            self.got += len(data)
            if self.got == self.patch_len:
                self.got = 0
                self._notify(P.ST_CMP_OK)

    def _notify(self, code):
        self.out(f"        <- notify SERV_STATUS {code:02x} {P.status_name(code)}")
        self.cb(bytes([code]))


# --------------------------------------------------------------------------
# Runner


async def run_upload(t: Transport, session: P.SuotaSession, *, reboot: bool = True,
                     log: Callable[[str], None] = print) -> None:
    """Drive ``session`` over ``t``. Raises P.SuotaError on failure (after sending SERVICE_EXIT).

    Every write first passes a :class:`suota_proto.WriteGuard`; a violation aborts the
    upload (P.PlanError) before the offending write is sent.
    """
    guard = P.WriteGuard(session.image, session.bank)
    q: "asyncio.Queue[int]" = asyncio.Queue()
    pending: Deque[int] = deque()

    def on_notify(data: bytes) -> None:
        if not data:
            return
        # The receiver sends SRV_EXIT only as the answer to SERVICE_EXIT, and notifications keep
        # their order: before IMG_STARTED it is the late answer to an earlier session's exit.
        if data[0] == P.ST_SRV_EXIT and session.state in (P.S_NEW, P.S_WAIT_START):
            log(f"  status {data[0]:02x} {P.status_name(data[0])}: of the session before, ignored")
            return
        q.put_nowait(data[0])

    def drain() -> None:
        while not q.empty():
            pending.append(q.get_nowait())

    async def execute(writes: List[P.Write]) -> None:
        for w in writes:
            guard.check(w)
            await t.write(w.uuid, w.data, w.response)
            drain()
            bad = [c for c in pending if c not in (P.ST_CMP_OK, P.ST_IMG_STARTED, P.ST_SRV_STARTED)]
            if bad:  # receiver complained mid-block: stop sending, handle the error
                pending.clear()
                pending.append(bad[0])
                return

    async def best_effort_abort() -> None:
        nonlocal exited
        try:
            for w in session.abort_writes():
                await give_up_after(CLOSE_TIMEOUT, t.write(w.uuid, w.data, w.response))
            exited = True
        except Exception as e:  # noqa: BLE001
            log(f"  (SERVICE_EXIT could not be sent: {e!r})")

    await t.start_notify(P.CHAR_UUIDS["SERV_STATUS"], on_notify)
    last_pct = -1
    tries = 0
    exited = False
    try:
        writes = session.start()
        while True:
            while not session.failed:
                if writes:
                    try:
                        await execute(writes)
                    except P.PlanError as e:
                        session.on_plan_error(e)
                        break
                    except Exception as e:  # noqa: BLE001
                        session.on_transport_error(e)
                        break
                    writes = []
                    continue
                if pending:
                    code = pending.popleft()
                    log_line = f"  status {code:02x} {P.status_name(code)}"
                    guard.on_status(code)
                    writes = session.on_status(code)
                    pct = 100 * session.bytes_acked // len(session.payload)
                    if code == P.ST_CMP_OK and pct != last_pct:
                        last_pct = pct
                        log(f"  progress {pct:3d}%  ({session.bytes_acked}/{len(session.payload)} B)")
                    elif code != P.ST_CMP_OK:
                        log(log_line)
                    if session.uploaded:
                        break
                    continue
                if session.uploaded:
                    break
                if session.state == P.S_WAIT_END:
                    timeout = END_TIMEOUT
                elif session.state == P.S_WAIT_START or session.block_idx == 0:
                    timeout = FIRST_BLOCK_TIMEOUT
                else:
                    timeout = STATUS_TIMEOUT
                try:
                    pending.append(await give_up_after(timeout, q.get()))
                except asyncio.TimeoutError:
                    session.on_timeout()
            if not (session.not_ready and tries < NOT_READY_RETRIES):
                break
            # refused at MEM_DEV before anything was written: the firmware's CRC check of
            # the banks has not finished in this boot (the refusal (re)started it)
            tries += 1
            log(f"  device: bank CRC check not finished yet; retry {tries}/{NOT_READY_RETRIES} "
                f"in {NOT_READY_DELAY:g} s")
            await asyncio.sleep(NOT_READY_DELAY)
            drain()
            pending.clear()
            session.restart()
            guard = P.WriteGuard(session.image, session.bank)
            writes = session.start()
        if session.failed:
            await best_effort_abort()
            raise session.error
        log("  image end acknowledged: device verified the XOR checksum and marked the bank valid")
        if reboot:
            for w in session.reboot_writes():
                log(f"  {w.desc}")
                guard.check(w)
                try:
                    await give_up_after(CLOSE_TIMEOUT, t.write(w.uuid, w.data, w.response))
                except Exception as e:  # noqa: BLE001  (device may drop the link while rebooting)
                    log(f"  (reboot write ended with {e!r}; this is normal if the device reset)")
            session.on_reboot_sent()
    finally:
        try:
            await give_up_after(CLOSE_TIMEOUT, t.stop_notify(P.CHAR_UUIDS["SERV_STATUS"]))
            session.closed = exited
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# Device info / plan


async def read_info(t: Transport, log=print):
    async def rd(name):
        try:
            return await t.read(P.CHAR_UUIDS[name])
        except Exception as e:  # noqa: BLE001
            log(f"  could not read {name}: {e!r}")
            return None

    v, pd, m = await rd("VERSION"), await rd("PD_SIZE"), await rd("MTU")
    version = v[0] if v else None
    pd_size = int.from_bytes(pd[:2], "little") if pd and len(pd) >= 2 else None
    mtu = int.from_bytes(m[:2], "little") if m and len(m) >= 2 else None
    return version, pd_size, mtu


def describe_plan(img: P.Image, s: P.SuotaSession, version, pd_size, mtu, dry: bool, reboot: bool = True, notes=()) -> str:
    i = img.info
    bank = {0: "auto (receiver picks the older/invalid bank, erases it, makes it active)",
            1: "FORCED bank 1", 2: "FORCED bank 2"}[s.bank]
    lines = [
        f"Image:    {i.file_size} B, version '{i.version}', built {i.timestamp_str}, CRC32 0x{i.crc32:08x} OK",
        f"Device:   SUOTA v{version / 10 if version and version < 100 else version}  "
        f"(raw {version}), PATCH_DATA size {pd_size}, MTU {mtu}" + ("  [assumed, dry-run]" if dry else ""),
        f"Bank:     {bank}",
        f"Transfer: {len(s.payload)} B (image + 1 XOR byte) in {s.total_blocks} blocks of {s.block_size} B, "
        f"chunks of {s.chunk_size} B, last block {len(s.blocks[-1])} B",
        f"GPIO_MAP: 0x{s.gpio_map:08x}",
        f"Reboot:   {'yes, after the image is accepted' if reboot else 'NO (--no-reboot)'}",
    ]
    lines.extend(f"Bank note: {n}" for n in notes)
    lines.extend(f"Note:     {n}" for n in s.plan_notes)
    if s.bank:
        lines.append("WARNING:  the target bank is erased as soon as the first block is accepted; if it is the "
                     "only valid image and the transfer fails, the device has to be recovered by wire.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Vendor service helpers (BOOT_STATUS / CONTROL of the open firmware)


async def read_boot_status(t: Transport) -> Optional[P.BootStatus]:
    """None if the device does not expose our vendor service (stock firmware).

    Raises P.BootStatusError if the service exists but the value is malformed.
    """
    if not t.has_service(P.VENDOR_SERVICE_UUID):
        return None
    return P.parse_boot_status(await t.read(P.BOOT_STATUS_UUID))


async def wait_crc_checked(t: Transport, bs: Optional[P.BootStatus],
                           log=print) -> Optional[P.BootStatus]:
    """Format 2: wait (up to CRC_WAIT_TIMEOUT) until BOOT_STATUS reports the firmware's
    background CRC check of the other bank (byte 30 bit6 OK or bit7 failed); returns the
    last BOOT_STATUS read. The firmware refuses MEM_DEV (NOT_READY) until that check is
    done, and the plan needs its result."""
    if bs is None or bs.fmt < 2 or not bs.running_bank:
        return bs
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CRC_WAIT_TIMEOUT
    if not (bs.other_crc_ok or bs.other_crc_failed):
        log("Waiting for the firmware's CRC check of the other bank (BOOT_STATUS byte 30 "
            "bit6/bit7) ...")
    while not (bs.other_crc_ok or bs.other_crc_failed) and loop.time() < deadline:
        await asyncio.sleep(CRC_WAIT_POLL)
        bs = await read_boot_status(t)
    return bs


async def cmd_status(t: Transport, out=print) -> int:
    st = await read_boot_status(t)
    if st is None:
        out("No BOOT_STATUS service: stock (or foreign) firmware is running.")
    else:
        out(st.describe())
    return 0


async def _read_version(t: Transport, uuid: str) -> bytes:
    """A version from Device Information, as it is; empty if it cannot be read."""
    try:
        return P.version_bytes(await give_up_after(VERSION_TIMEOUT, t.read(uuid)))
    except Exception:  # noqa: BLE001
        return b""


async def _judge_after_rollback(t: Transport, expected: bytes) -> Tuple[bool, int, str]:
    """What a reconnected device shows: (final, exit code, text). Only a good BOOT_STATUS or stock
    with the version ``expected`` is final. The host may remember services, handles and the name
    from before the rollback, so anything else can still change: the code is for the case that it
    is all there is when the time is up."""
    try:
        st = await read_boot_status(t)
    except Exception as e:  # noqa: BLE001  (BootStatusError, or the read failed)
        return False, RC_UNCERTAIN, ("the vendor service of the open firmware is still listed, but its "
                                     f"BOOT_STATUS cannot be read ({e!r})")
    if st is not None:
        if st.fmt >= 2 and st.reason == 7:
            return False, RC_FAIL, "the device still reports 'rolled back, reset pending'"
        return True, RC_FAIL, ("the device still runs the open firmware after ROLLBACK. BOOT_STATUS:\n"
                               + st.describe())
    name = P.printable(t.adv_name() or "")
    # either revision is proof, so no wait for the second one if the first one is
    fw = await _read_version(t, P.FW_REV_UUID)
    proven = fw.endswith(b"_" + expected)
    sw = b"" if proven else await _read_version(t, P.SW_REV_UUID)
    xiaomi = t.has_service(P.XIAOMI_SERVICE_UUID)
    seen = (f"version '{P.version_text(fw or sw) or 'unreadable'}', advertised name '{name or 'unknown'}', "
            f"Xiaomi service {'found' if xiaomi else 'not found'}")
    if xiaomi and expected and (proven or sw == expected):
        return True, RC_OK, f"the device runs stock firmware ({seen})."
    return False, RC_UNCERTAIN, ("no vendor service, but the device does not show that it runs the stock "
                                 f"version '{P.version_text(expected)}' of the other bank ({seen})")


async def verify_rollback(t: Transport, connect: Callable, expected: bytes, out, timeout: float) -> int:
    """Wait for the reset, reconnect (with retries) and check that stock firmware came up with
    the version ``expected``, which BOOT_STATUS gave for the other bank before. Without a final
    answer in ``timeout`` seconds the last attempt decides. An attempt that hangs is given up when
    the time is up, but not before ROLLBACK_LAST_ATTEMPT. A final answer counts also if it is late:
    it is as true as an early one. Whatever hangs after it, the program ends within
    3 x CLOSE_TIMEOUT: the disconnects of both connections, and run(). Only this function prints a
    verdict, and only when it returns: an attempt that was given up may still be running then."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ROLLBACK_DROP_WAIT
    while t.is_connected() and loop.time() < deadline:
        await asyncio.sleep(0.2)
    if t.is_connected():
        out("  the device did not drop the link after ROLLBACK; disconnecting to check it")
        try:
            await t.disconnect()
        except Exception as e:  # noqa: BLE001
            out(f"  (disconnect failed: {e!r})")

    async def look(seen: list) -> None:
        async with connect() as t2:
            seen.append(await _judge_after_rollback(t2, expected))

    deadline = loop.time() + timeout
    await asyncio.sleep(ROLLBACK_FIRST_DELAY)
    attempt = 0
    while True:
        attempt += 1
        out(f"  reconnect attempt {attempt} ...")
        seen: list = []  # of this attempt only: what the device showed before is out of date
        error = None
        try:
            await give_up_after(max(deadline - loop.time(), ROLLBACK_LAST_ATTEMPT), look(seen),
                                cleanup=CLOSE_TIMEOUT)
        except Exception as e:  # noqa: BLE001
            error = e
        final, rc, text = seen[0] if seen else (
            False, RC_UNCERTAIN, "could not reconnect; the rollback outcome is unknown")
        if final:
            out(f"{VERDICTS[rc]}: {text}")
            return rc
        if seen:
            out(f"  {text}")
        if error:
            out(f"  reconnect attempt {attempt}: {error!r}")
        if loop.time() + ROLLBACK_RETRY_DELAY > deadline:
            out(f"{VERDICTS[rc]} after {timeout:.0f} s: {text}")
            if rc == RC_UNCERTAIN:
                out("Check the display and the advertised name, run `status`, and compare the version with "
                    "the one from before the install.")
            return rc
        await asyncio.sleep(ROLLBACK_RETRY_DELAY)


async def cmd_rollback(t: Transport, yes: bool, ask=None, out=print, connect: Optional[Callable] = None,
                       *, verify_timeout: float) -> int:
    """Write ROLLBACK and verify the result. See the module docstring for the exit codes.

    ``connect`` is a zero-argument factory returning an async context manager that yields a
    fresh Transport to the same device (used to verify after the reset).
    """
    st = await read_boot_status(t)
    if st is None:
        out("ERROR: device has no vendor service; rollback is only available on the open firmware.")
        return RC_FAIL
    out(st.describe())
    if not st.other_valid:
        out("ERROR: the other bank holds no valid image; rollback refused.")
        return RC_FAIL
    if not yes:
        ans = (ask or input)(f"Switch back to bank {st.other_bank} (version {st.other_version}) and reboot? [y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            out("Aborted by user; nothing was written.")
            return RC_ABORTED
    try:
        await t.write(P.CONTROL_UUID, P.CONTROL_ROLLBACK, True)
    except Exception as e:  # noqa: BLE001
        await asyncio.sleep(ROLLBACK_ATT_GRACE)  # let the stack notice a reset-induced disconnect
        if t.is_connected():
            try:  # still linked: the firmware answered the write with an ATT error
                st2 = await give_up_after(CLOSE_TIMEOUT, read_boot_status(t))
            except Exception:  # noqa: BLE001
                st2 = None
            if t.is_connected():
                out(f"ERROR: the firmware rejected ROLLBACK ({e!r}); the link is still up, nothing changed.")
                if st2 is not None:
                    out(st2.describe())
                return RC_FAIL
        out(f"  the link dropped during the ROLLBACK write ({e!r}); outcome unknown, verifying ...")
    else:
        out("ROLLBACK accepted by the firmware; waiting for the reset to verify ...")
    if connect is None:
        out(f"{VERDICTS[RC_UNCERTAIN]}: no way to reconnect for verification.")
        return RC_UNCERTAIN
    return await verify_rollback(t, connect, st.other_version_raw, out, verify_timeout)


# --------------------------------------------------------------------------
# CLI

COMMANDS = ("upload", "status", "rollback")


def seconds(text: str) -> float:
    """argparse type of a time limit: with nan or infinity it would never be reached."""
    value = float(text)
    if not 0 <= value < math.inf:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds from 0 up")
    return value


def build_parser():
    ap = argparse.ArgumentParser(
        description="SUOTA firmware uploader for Xiaomi LYWSD02 (DA14585). With no subcommand, 'upload' is assumed.")
    sub = ap.add_subparsers(dest="cmd", metavar="{upload,status,rollback}")

    def common(p):
        p.add_argument("--address", help="BLE MAC (Linux/Windows) or CoreBluetooth UUID (macOS)")
        p.add_argument("--connect-timeout", type=seconds, default=30.0)
        p.add_argument("--yes", action="store_true", help="skip the interactive confirmation")

    up = sub.add_parser("upload", help="upload a firmware image (default subcommand)")
    common(up)
    up.add_argument("--image", required=True, help="Dialog single image (.img, header starts 70 51)")
    up.add_argument("--bank", choices=["safe", "auto", "1", "2"], default="safe",
                    help="safe (default): into the RUNNING bank if the device has BOOT_STATUS (keeps the other "
                         "bank), else auto; auto: receiver picks the older/invalid bank; 1|2: ask for that one "
                         "(our firmware with BOOT_STATUS format 2 picks the bank itself)")
    up.add_argument("--allow-overwrite-other", action="store_true",
                    help="allow writing into the non-running bank although BOOT_STATUS says it is valid")
    up.add_argument("--block-size", type=int, default=P.DEFAULT_BLOCK_SIZE,
                    help=f"PATCH_LEN in bytes ({P.HEADER_SIZE}..{P.RECEIVER_BUFFER}; raised to the chunk size if "
                         "smaller; lowered automatically if the last block would carry only the XOR byte)")
    up.add_argument("--strict-block-size", action="store_true",
                    help="refuse instead of lowering the block size when the last block would be XOR-only")
    up.add_argument("--dry-run", action="store_true", help="print the exact write sequence; never connect")
    up.add_argument("--dry-run-full", action="store_true", help="with --dry-run: print full chunk hex")
    up.add_argument("--dry-run-boot-status", metavar="HEX",
                    help="with --dry-run: apply the bank/size policy as if the device returned this "
                         "BOOT_STATUS value (hex); default: no BOOT_STATUS (stock firmware)")
    up.add_argument("--no-reboot", action="store_true", help="do not send REBOOT after the image is accepted")
    st = sub.add_parser("status", help="print BOOT_STATUS of the open firmware")
    common(st)
    rb = sub.add_parser("rollback", help="write ROLLBACK to CONTROL (switch to the other bank), then verify")
    common(rb)
    rb.add_argument("--verify-timeout", type=seconds, default=ROLLBACK_VERIFY_TIMEOUT,
                    help="seconds to keep trying to reconnect after the reset (default %(default)s); the last try "
                         f"gets {ROLLBACK_LAST_ATTEMPT:.0f} s at least")
    return ap


def parse_args(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0] not in COMMANDS and argv[0] not in ("-h", "--help")):
        argv.insert(0, "upload")  # backward compatible: bare options mean 'upload'
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.cmd == "upload":
        if not a.dry_run and not a.address:
            ap.error("--address is required unless --dry-run")
        if a.dry_run_boot_status and not a.dry_run:
            ap.error("--dry-run-boot-status needs --dry-run")
    elif not a.address:
        ap.error("--address is required")
    return a


def make_session(img, a, pd_size, mtu, link_mtu=None, bank=0) -> P.SuotaSession:
    chunk = P.effective_chunk_size(pd_size, mtu, link_mtu)
    return P.SuotaSession(img, bank, chunk, a.block_size,
                          adjust_block=not getattr(a, "strict_block_size", False))


@contextlib.asynccontextmanager
async def bleak_connect(dev, name: Optional[str], timeout: float):
    """A transport to a device that a scan found. What was done over it stays done if the disconnect
    at the end fails or hangs."""
    from bleak import BleakClient
    client = BleakClient(dev, timeout=timeout)
    await client.connect()
    t = BleakTransport(client, name)
    try:
        yield t
    finally:
        try:
            await t.disconnect()
        except Exception as e:  # noqa: BLE001
            print(f"  (disconnect failed: {e!r})", file=sys.stderr)


@contextlib.asynccontextmanager
async def connect_transport(a, timeout: Optional[float] = None):
    """Open a transport to a.address (the only place that touches real BLE; tests replace it).

    Scans first so that the advertised name is known (used to verify a rollback).
    """
    try:
        from bleak import BleakScanner
    except ImportError:
        raise RuntimeError("bleak is not installed (use: uv run --with bleak python -I suota_upload.py ...)")
    timeout = a.connect_timeout if timeout is None else timeout
    print(f"Connecting to {a.address} ...")
    seen = {}

    def match(d, adv):
        if d.address.lower() != a.address.lower():
            return False
        seen["name"] = adv.local_name or d.name
        return True

    dev = await BleakScanner.find_device_by_filter(match, timeout=timeout)
    if dev is None:
        raise ConnectionError(f"device {a.address} not found within {timeout:.0f} s")
    # TODO: ESPHome Bluetooth proxy (bleak-esphome) as an alternative Transport
    async with bleak_connect(dev, seen.get("name"), timeout) as t:
        yield t


def plan_and_validate(img, a, bank, status, pd_size, mtu, link_mtu=None):
    """Policy + session + pre-flight validation; raises BankPolicyError / PlanError / ValueError."""
    notes = P.check_upload(img, bank, status)
    s = make_session(img, a, pd_size, mtu, link_mtu, bank=bank)
    P.validate_session(s, reboot=not a.no_reboot)
    return s, notes


async def cmd_upload(a) -> int:
    try:
        with open(a.image, "rb") as f:
            raw = f.read()
        img = P.parse_image(raw)
    except (OSError, P.ImageError) as e:
        print(f"ERROR: image rejected: {e}", file=sys.stderr)
        return RC_REFUSED
    if a.dry_run:
        try:
            bs = P.parse_boot_status(bytes.fromhex(a.dry_run_boot_status)) if a.dry_run_boot_status else None
            bank, notes = P.resolve_bank(a.bank, bs, a.allow_overwrite_other)
            if bs is None:
                notes.insert(0, "dry-run: device not queried; assuming no BOOT_STATUS (stock firmware)")
            else:
                notes.insert(0, "dry-run BOOT_STATUS: " + bs.describe().replace("\n", "; "))
            s, more = plan_and_validate(img, a, bank, bs, 244, 247)
        except (ValueError, P.PlanError) as e:  # BootStatusError/BankPolicyError are ValueErrors
            print(f"ERROR: {e}", file=sys.stderr)
            return RC_REFUSED
        print(describe_plan(img, s, 13, 244, 247, dry=True, reboot=not a.no_reboot, notes=notes + more))
        print("\nDRY RUN - no BLE activity. Writes that would be performed (statuses simulated):")
        await run_upload(DryRunTransport(full_hex=a.dry_run_full), s, reboot=not a.no_reboot)
        print("\nDry run complete.")
        return RC_OK
    async with connect_transport(a) as t:
        if not t.has_service(P.SERVICE_UUID):
            print("ERROR: SUOTA service 0xFEF5 not found on this device", file=sys.stderr)
            return RC_FAIL
        try:
            bs = await wait_crc_checked(t, await read_boot_status(t))
            bank, notes = P.resolve_bank(a.bank, bs, a.allow_overwrite_other)
        except (P.BootStatusError, P.BankPolicyError) as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return RC_REFUSED
        if bs is not None:
            notes.insert(0, "BOOT_STATUS: " + bs.describe().replace("\n", "; "))
        version, pd_size, mtu = await read_info(t)
        try:
            s, more = plan_and_validate(img, a, bank, bs, pd_size, mtu, t.link_mtu())
        except (ValueError, P.PlanError) as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return RC_REFUSED
        print(describe_plan(img, s, version, pd_size, mtu, dry=False, reboot=not a.no_reboot, notes=notes + more))
        if not a.yes:
            ans = input("\nThis will ERASE and rewrite a firmware bank on the device. Proceed? [y/N] ")
            if ans.strip().lower() not in ("y", "yes"):
                print("Aborted by user; nothing was written.")
                return RC_ABORTED
        print("Uploading ...")
        try:
            await run_upload(t, s, reboot=not a.no_reboot)
        except P.SuotaError as e:
            if e.status != P.ST_SAME_IMG or not P.is_damaged_copy(img, bs):
                raise
            if not s.closed:  # a late SERVICE_EXIT or unsubscribe would hit the second try
                raise P.SuotaError(f"{e}. Bank {bs.other_bank} holds a damaged copy of this image; the "
                                   "repair needs a new connection: run the same command again")
            print(f"  bank {bs.other_bank} holds a damaged copy of this image, but the receiver compares only the "
                  "headers;\n  trying again with one bit of the build time changed (the code stays the same)")
            s, _ = plan_and_validate(P.with_other_timestamp(img), a, bank, bs, pd_size, mtu, t.link_mtu())
            await run_upload(t, s, reboot=not a.no_reboot)
        print("SUCCESS" + ("" if not a.no_reboot else " (not rebooted; send reboot later or power-cycle)"))
        return RC_OK


async def amain(a) -> int:
    try:
        if a.cmd == "upload":
            return await cmd_upload(a)
        async with connect_transport(a) as t:
            if a.cmd == "status":
                return await cmd_status(t)
            return await cmd_rollback(t, a.yes, connect=lambda: connect_transport(a),
                                      verify_timeout=a.verify_timeout)
    except P.PlanError as e:
        print(f"ERROR: upload aborted by the plan guard: {e}", file=sys.stderr)
        print("SERVICE_EXIT was sent; the offending write was NOT sent.", file=sys.stderr)
        return RC_FAIL
    except P.SuotaError as e:
        print(f"ERROR: upload failed: {e}", file=sys.stderr)
        print("SERVICE_EXIT was sent; a bank other than the target is untouched.", file=sys.stderr)
        return RC_FAIL
    except P.BootStatusError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return RC_REFUSED
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return RC_FAIL


def main(argv=None) -> int:
    return run(amain(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
