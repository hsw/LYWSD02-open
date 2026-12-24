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
  rollback: 0 verified (device came back with stock firmware), 1 refused / rejected
            by the firmware (ATT error) / device still runs the open firmware,
            2 malformed BOOT_STATUS, 3 aborted by the user, 4 uncertain (the link
            dropped and the device could not be reached again to verify)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
from collections import deque
from typing import Callable, Deque, List, Optional

# make the sibling module importable under `python -I` (isolated mode drops the script dir)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import suota_proto as P  # noqa: E402

RC_OK, RC_FAIL, RC_REFUSED, RC_ABORTED, RC_UNCERTAIN = 0, 1, 2, 3, 4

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
        await self.c.disconnect()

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
        if data:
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
        try:
            for w in session.abort_writes():
                await t.write(w.uuid, w.data, w.response)
        except Exception as e:  # noqa: BLE001
            log(f"  (SERVICE_EXIT could not be sent: {e!r})")

    await t.start_notify(P.CHAR_UUIDS["SERV_STATUS"], on_notify)
    last_pct = -1
    tries = 0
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
                    pending.append(await asyncio.wait_for(q.get(), timeout))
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
                    await t.write(w.uuid, w.data, w.response)
                except Exception as e:  # noqa: BLE001  (device may drop the link while rebooting)
                    log(f"  (reboot write ended with {e!r}; this is normal if the device reset)")
            session.on_reboot_sent()
    finally:
        try:
            await t.stop_notify(P.CHAR_UUIDS["SERV_STATUS"])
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


async def _judge_after_rollback(t: Transport, out) -> Optional[int]:
    """Classify a reconnected device: RC_OK (stock), RC_FAIL (still ours), None (reset still pending)."""
    name = t.adv_name()
    try:
        st = await read_boot_status(t)
    except P.BootStatusError as e:
        out(f"FAILED: the device still exposes the open-firmware vendor service (BOOT_STATUS unreadable: {e})")
        return RC_FAIL
    if st is not None:
        if st.fmt >= 2 and st.reason == 7:
            out("  device reports 'rolled back, reset pending'; waiting for the reset")
            return None
        out("FAILED: the device still runs the open firmware after ROLLBACK. BOOT_STATUS:")
        out(st.describe())
        return RC_FAIL
    if name and name.startswith(P.OPEN_NAME_PREFIXES):
        out(f"FAILED: no vendor service, but the device still advertises '{name}'")
        return RC_FAIL
    out(f"VERIFIED: the device runs stock firmware (no vendor service, advertised name {name or 'unknown'!r}).")
    return RC_OK


async def verify_rollback(t: Transport, connect: Callable, out=print,
                          timeout: Optional[float] = None) -> int:
    """Wait for the reset, reconnect (with retries) and check that stock firmware came up."""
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
    timeout = ROLLBACK_VERIFY_TIMEOUT if timeout is None else timeout
    deadline = loop.time() + timeout
    await asyncio.sleep(ROLLBACK_FIRST_DELAY)
    attempt = 0
    pending_reset = False
    while True:
        attempt += 1
        out(f"  reconnect attempt {attempt} ...")
        try:
            async with connect() as t2:
                rc = await _judge_after_rollback(t2, out)
            if rc is not None:
                return rc
            pending_reset = True
        except Exception as e:  # noqa: BLE001
            out(f"  reconnect attempt {attempt} failed: {e!r}")
        if loop.time() + ROLLBACK_RETRY_DELAY > deadline:
            break
        await asyncio.sleep(ROLLBACK_RETRY_DELAY)
    if pending_reset:
        out(f"FAILED: the device still reported 'reset pending' after {timeout:.0f} s")
        return RC_FAIL
    out(f"UNCERTAIN: could not reconnect within {timeout:.0f} s; the rollback outcome is unknown. "
        "Check the display / advertised name, then run `status`.")
    return RC_UNCERTAIN


async def cmd_rollback(t: Transport, yes: bool, ask=None, out=print, connect: Optional[Callable] = None,
                       verify_timeout: Optional[float] = None) -> int:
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
                st2 = await read_boot_status(t)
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
        out("UNCERTAIN: no way to reconnect for verification.")
        return RC_UNCERTAIN
    return await verify_rollback(t, connect, out, verify_timeout)


# --------------------------------------------------------------------------
# CLI

COMMANDS = ("upload", "status", "rollback")


def build_parser():
    ap = argparse.ArgumentParser(
        description="SUOTA firmware uploader for Xiaomi LYWSD02 (DA14585). With no subcommand, 'upload' is assumed.")
    sub = ap.add_subparsers(dest="cmd", metavar="{upload,status,rollback}")

    def common(p):
        p.add_argument("--address", help="BLE MAC (Linux/Windows) or CoreBluetooth UUID (macOS)")
        p.add_argument("--connect-timeout", type=float, default=30.0)
        p.add_argument("--yes", action="store_true", help="skip the interactive confirmation")

    up = sub.add_parser("upload", help="upload a firmware image (default subcommand)")
    common(up)
    up.add_argument("--image", required=True, help="Dialog single image (.img, header starts 70 51)")
    up.add_argument("--bank", choices=["safe", "auto", "1", "2"], default="safe",
                    help="safe (default): into the RUNNING bank if the device has BOOT_STATUS (keeps the other "
                         "bank), else auto; auto: receiver picks the older/invalid bank; 1|2: forced")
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
    rb.add_argument("--verify-timeout", type=float, default=ROLLBACK_VERIFY_TIMEOUT,
                    help="seconds to keep trying to reconnect after the reset (default %(default)s)")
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
async def connect_transport(a, timeout: Optional[float] = None):
    """Open a transport to a.address (the only place that touches real BLE; tests replace it).

    Scans first so that the advertised name is known (used to verify a rollback).
    """
    try:
        from bleak import BleakClient, BleakScanner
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
    async with BleakClient(dev, timeout=timeout) as client:
        yield BleakTransport(client, seen.get("name"))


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
    return asyncio.run(amain(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
