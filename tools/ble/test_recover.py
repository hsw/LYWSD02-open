"""Unit tests for recover.py and the DIAG / recovery-advert decoders. No BLE is touched:
scanning and connecting are replaced by fakes.

Run:  uv run --with bleak --with pytest python -I -m pytest -q test_recover.py
"""
import argparse
import asyncio
import contextlib
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python -I drops the script/cwd directory

import pytest  # noqa: E402

import recover as R  # noqa: E402
import suota_proto as P  # noqa: E402
import suota_upload as U  # noqa: E402

UUID_LE = bytes.fromhex("99594972661576aa2f4b2f570100446e")


def run(coro):
    return asyncio.run(coro)


def bs2(other_valid=1):
    ver = b"0097".ljust(16, b"\x00")
    return (bytes([2, 2, 3, other_valid, 2]) + ver + bytes([3])
            + (0x8000).to_bytes(4, "little") + (0x20000).to_bytes(4, "little") + bytes([0x0F, 0, 7, 1]))


def diag4(mode=1, count=0, flags=0x01, at_boot=0, reset=2, waits=(0, 0, 0)):
    return bytes([4]) + diag3(mode, count, flags, at_boot, reset)[1:] + struct.pack("<3H", *waits)


def diag3(mode=1, count=0, flags=0x01, at_boot=0, reset=2):
    d = bytearray(28)
    d[0] = 3
    d[1:4] = (0x856013).to_bytes(3, "big")
    struct.pack_into("<I", d, 4, 0x80000)
    d[9] = reset
    struct.pack_into("<H", d, 10, 3000)
    struct.pack_into("<I", d, 14, 0xFFFFFFFF)
    d[21], d[22], d[23] = 0, 0x0C, 0x05
    d[24:28] = bytes([mode, count, flags, at_boot])
    return bytes(d)


# --------------------------------------------------------------------------
# decoders


def test_parse_diag_formats():
    d4 = P.parse_diag(diag4(waits=(1234, 2, 0xFFFF)))
    assert d4.fmt == 4 and d4.jedec == 0x856013 and d4.mode == 1
    assert (d4.eink_busy_end, d4.eink_cap_end, d4.eink_not_armed) == (1234, 2, 0xFFFF)
    text = d4.describe()
    assert "1234 ended by BUSY" in text and "2 by the timer" in text and "65535 not armed" in text
    # panel type A1: the second counter is the updates given up, the others are not used
    a1 = bytearray(diag4(waits=(0, 2, 0)))
    a1[20] = 0x61
    text = P.parse_diag(bytes(a1)).describe()
    assert "updates given up because BUSY stayed low: 2" in text and "refresh waits" not in text
    # format 3 = first 28 bytes with byte 0 = 3
    d = P.parse_diag(diag3(mode=4, count=3, flags=0x03, at_boot=3))
    assert d.eink_busy_end is None and "e-ink" not in d.describe()
    assert d.fmt == 3 and d.jedec == 0x856013 and d.flash_size == 0x80000
    assert d.reset_cause == 2 and d.batt_mv == 3000 and d.ffw_last_addr is None
    assert d.mode == 4 and d.safe and d.mode_name == "SAFE" and d.crash_count == 3
    text = d.describe()
    assert "recovery mode: SAFE" in text and "crash counter 3" in text and "watchdog/fault" in text
    assert "safe mode at boot" in text
    # format 2 = first 24 bytes with byte 0 = 2; format 1 = first 12 with byte 0 = 1
    d2 = P.parse_diag(bytes([2]) + diag3()[1:24])
    assert d2.fmt == 2 and d2.mode is None and d2.progress == 5 and d2.mode_name == "?"
    d1 = P.parse_diag(bytes([1]) + diag3()[1:12])
    assert d1.fmt == 1 and d1.ffw_refused is None
    assert "recovery" not in d1.describe()


@pytest.mark.parametrize("state,hw1,text", [
    (0, 0x05, "display: pending;"), (1, 0x05, "display: driven (0);"),
    (1, 0x65, "display: driven (6);"), (2, 0x45, "display: skipped: panel type (4);"),
    (3, 0xFF, "display: skipped: no hw record;"),
    (4, 0x05, "display: none (MINIMAL), panel type (0);"),
    (4, 0x15, "display: none (MINIMAL), panel type (1);")])
def test_diag_display_names_the_panel_type(state, hw1, text):
    raw = bytearray(diag4())
    raw[20], raw[21] = hw1, state
    assert text in P.parse_diag(bytes(raw)).describe()


@pytest.mark.parametrize("raw", [b"", bytes([3]) + bytes(26), bytes([2]) + bytes(22),
                                 bytes([4]) + bytes(27), bytes([4]) + bytes(32),
                                 bytes([9]) + bytes(33)])
def test_parse_diag_rejects(raw):
    with pytest.raises(P.DiagError):
        P.parse_diag(raw)


def test_recovery_adv_from_service_data_and_raw():
    assert P.parse_recovery_adv({P.VENDOR_SERVICE_UUID: bytes([1, 0])}) == P.RecoveryAdv(1, 0)
    assert P.parse_recovery_adv({P.VENDOR_SERVICE_UUID.upper(): bytes([4, 3])}).safe
    assert P.parse_recovery_adv({P.VENDOR_SERVICE_UUID: bytes([0, 0])}) is None   # normal
    assert P.parse_recovery_adv({P.VENDOR_SERVICE_UUID: bytes([1])}) is None      # short
    assert P.parse_recovery_adv({"0000fcd2-0000-1000-8000-00805f9b34fb": b"\x40\x01"}) is None
    assert P.parse_recovery_adv(None) is None
    # the advert the firmware builds (emulator: app_adv_compose in the window)
    adv = bytes.fromhex("0303f5fe") + bytes([0x13, 0x21]) + UUID_LE + bytes([1, 2])
    assert len(adv) <= 28
    assert P.parse_recovery_ad_bytes(adv) == P.RecoveryAdv(1, 2)
    assert P.parse_recovery_ad_bytes(bytes.fromhex("0303f5fe")) is None
    assert P.parse_recovery_ad_bytes(bytes([0x13, 0x21]) + UUID_LE[:-1] + b"\x00" + bytes([1, 2])) is None


def test_new_control_commands_are_allowed_targets():
    assert P.CONTROL_HOLD == b"HOLD" and P.CONTROL_RESUME == b"RESUME"
    assert P.ATT_ERR_WINDOW_CLOSED == 0x81
    P.check_write_target(P.CONTROL_UUID)
    with pytest.raises(ValueError):
        P.check_write_target(P.DIAG_UUID)        # DIAG is read-only


def test_att_code():
    assert R.att_code(RuntimeError("ATT error 0x81")) == 0x81
    assert R.att_code(RuntimeError("Error Domain=CBATTErrorDomain Code=129 ... code=129")) == 0x81
    assert R.att_code(RuntimeError("ATT error 0x80")) == 0x80
    assert R.att_code(RuntimeError("timeout")) is None


# --------------------------------------------------------------------------
# fake device


class FakeClock(U.Transport):
    """The firmware side of the recovery commands (fw/app/recovery_logic.c)."""

    def __init__(self, mode=1, count=0, minimal=False, rollback_ok=True):
        self.mode, self.count, self.minimal = mode, count, minimal
        self.writes = []
        self.connected = True
        self.rollback_ok = rollback_ok
        self.flags = 0x01
        self.test_image = False

    def is_connected(self):
        return self.connected

    async def disconnect(self):
        self.connected = False

    def adv_name(self):
        return "LYWSD02-open"

    def has_service(self, uuid):
        return True

    async def read(self, uuid):
        if uuid == P.BOOT_STATUS_UUID:
            return bs2()
        if uuid == P.DIAG_UUID:
            return diag4(self.mode, self.count, self.flags, self.count)
        raise KeyError(uuid)

    async def write(self, uuid, data, response):
        P.check_write_target(uuid)
        assert response, "CONTROL is written with response"
        data = bytes(data)
        self.writes.append(data)
        if data == P.CONTROL_HOLD:
            if self.minimal or self.mode == 0:
                raise RuntimeError("ATT error 0x81")
            self.mode = 4 if self.mode == 4 else 2
            self.flags |= 0x04
        elif data == P.CONTROL_RESUME:
            self.count, self.mode = 0, 0
            self.flags |= 0x08
        elif data == P.CONTROL_REBOOT:
            self.connected = False
        elif data == R.CONTROL_FAULT and self.test_image:
            self.count += 1
        elif data == P.CONTROL_ROLLBACK:
            if not self.rollback_ok:
                raise RuntimeError("ATT error 0x80")
            self.connected = False
        else:
            raise RuntimeError("ATT error 0x80")


class Stock(U.Transport):
    def has_service(self, uuid):
        return uuid in (P.SERVICE_UUID, P.XIAOMI_SERVICE_UUID)

    def adv_name(self):
        return "LYWSD02"

    async def read(self, uuid):
        return {P.FW_REV_UUID: b"1.1.2_0097", P.SW_REV_UUID: b"0097"}[uuid]


def scanner(adverts):
    """adverts: [(addr, name, service_data)] seen in that order."""
    async def scan(match, timeout):
        for addr, name, sd in adverts:
            if match(addr, name, sd):
                return argparse.Namespace(address=addr)
        return None
    return scan


def connector(dev):
    @contextlib.asynccontextmanager
    async def cd(d, name, timeout):
        yield dev
    return cd


def answers(*keys):
    it = iter(keys)

    def ask(_prompt):
        try:
            return next(it)
        except StopIteration:
            raise EOFError
    return ask


ADV_NORMAL = ("AA:BB", "LYWSD02-open", {"0000fcd2-0000-1000-8000-00805f9b34fb": b"\x40"})
ADV_WINDOW = ("AA:BB", "LYWSD02-open", {P.VENDOR_SERVICE_UUID: bytes([1, 0])})
ADV_OTHER = ("CC:DD", "LYWSD02-open", {P.VENDOR_SERVICE_UUID: bytes([1, 0])})
ADV_SAFE = ("AA:BB", "LYWSD02-open", {P.VENDOR_SERVICE_UUID: bytes([4, 3])})


def args(*argv):
    return R.build_parser().parse_args(list(argv))


# --------------------------------------------------------------------------
# flows


def test_waits_for_window_flag_then_hold_first(capsys):
    dev = FakeClock()
    rc = run(R.amain(args("--action", "none"), scan=scanner([ADV_NORMAL, ADV_WINDOW]),
                     connect_dev=connector(dev), ask=answers()))
    assert rc == 0
    assert dev.writes == [P.CONTROL_HOLD]          # HOLD is the very first write
    out = capsys.readouterr().out
    assert "recovery mode window" in out and "HOLD accepted" in out and "recovery mode: held" in out


def test_address_filter():
    dev = FakeClock()
    rc = run(R.amain(args("--address", "aa:bb", "--action", "none"),
                     scan=scanner([ADV_OTHER, ADV_WINDOW]), connect_dev=connector(dev),
                     ask=answers()))
    assert rc == 0 and dev.writes == [P.CONTROL_HOLD]
    rc = run(R.amain(args("--address", "EE:FF", "--action", "none"),
                     scan=scanner([ADV_OTHER, ADV_WINDOW]), connect_dev=connector(FakeClock()),
                     ask=answers()))
    assert rc == 1


def test_not_found(capsys):
    rc = run(R.amain(args(), scan=scanner([ADV_NORMAL]), connect_dev=connector(FakeClock())))
    assert rc == 1 and "no recovery advert" in capsys.readouterr().out


def test_hold_refused_window_closed_continues(capsys):
    dev = FakeClock(mode=0)
    rc = run(R.amain(args("--action", "diag"), scan=scanner([ADV_WINDOW]),
                     connect_dev=connector(dev), ask=answers()))
    assert rc == 0 and dev.writes == [P.CONTROL_HOLD]
    assert "window has closed" in capsys.readouterr().out
    dev = FakeClock(mode=0)
    rc = run(R.amain(args("--require-hold"), scan=scanner([ADV_WINDOW]),
                     connect_dev=connector(dev), ask=answers()))
    assert rc == 1


def test_no_hold_for_minimal():
    dev = FakeClock(minimal=True)
    rc = run(R.amain(args("--no-hold", "--action", "status"), scan=scanner([ADV_WINDOW]),
                     connect_dev=connector(dev), ask=answers()))
    assert rc == 0 and dev.writes == []


def test_menu_resume_from_safe_mode(capsys):
    dev = FakeClock(mode=4, count=3)
    rc = run(R.amain(args(), scan=scanner([ADV_SAFE]), connect_dev=connector(dev),
                     ask=answers("d", "s", "d", "q")))
    assert rc == 0
    assert dev.writes == [P.CONTROL_HOLD, P.CONTROL_RESUME]
    out = capsys.readouterr().out
    assert "recovery mode SAFE, crash counter 3" in out
    assert "recovery mode: normal; crash counter 0" in out and "RESUME received" in out


def test_menu_reboot_and_unknown_key():
    dev = FakeClock()
    rc = run(R.amain(args(), scan=scanner([ADV_WINDOW]), connect_dev=connector(dev),
                     ask=answers("x", "b")))
    assert rc == 0 and dev.writes == [P.CONTROL_HOLD, P.CONTROL_REBOOT]


def test_rollback_from_held_verified(monkeypatch, capsys):
    for k in ("ROLLBACK_ATT_GRACE", "ROLLBACK_DROP_WAIT", "ROLLBACK_FIRST_DELAY", "ROLLBACK_RETRY_DELAY"):
        monkeypatch.setattr(U, k, 0.0)

    @contextlib.asynccontextmanager
    async def reconnect(a, timeout=None):
        assert a.address == "AA:BB"
        yield Stock()
    monkeypatch.setattr(U, "connect_transport", reconnect)
    dev = FakeClock()
    rc = run(R.amain(args("--action", "rollback", "--yes"), scan=scanner([ADV_WINDOW]),
                     connect_dev=connector(dev), ask=answers()))
    assert rc == 0 and dev.writes == [P.CONTROL_HOLD, P.CONTROL_ROLLBACK]
    assert "VERIFIED" in capsys.readouterr().out


@pytest.mark.parametrize("action,keys", [("rollback", ()), ("menu", ("r",))])
def test_verify_timeout_reaches_the_check_after_the_rollback(monkeypatch, capsys, action, keys):
    for k in ("ROLLBACK_DROP_WAIT", "ROLLBACK_FIRST_DELAY", "ROLLBACK_RETRY_DELAY"):
        monkeypatch.setattr(U, k, 0.0)
    monkeypatch.setattr(U, "ROLLBACK_VERIFY_TIMEOUT", 1.0)

    @contextlib.asynccontextmanager
    async def reconnect(a, timeout=None):
        raise ConnectionError("not found")
        yield
    monkeypatch.setattr(U, "connect_transport", reconnect)
    rc = run(R.amain(args("--action", action, "--yes", "--verify-timeout", "0"),
                     scan=scanner([ADV_WINDOW]), connect_dev=connector(FakeClock()), ask=answers(*keys)))
    out = capsys.readouterr().out
    assert rc == 4 and "UNCERTAIN after 0 s" in out and out.count("reconnect attempt 1 ...") == 1
    assert "reconnect attempt 2" not in out


def test_no_control_characters_in_the_advertised_name(capsys):
    advert = ("AA:BB", "LYWSD02\x1b[2J\x9b", {P.VENDOR_SERVICE_UUID: bytes([1, 0])})
    rc = run(R.amain(args("--action", "none"), scan=scanner([advert]),
                     connect_dev=connector(FakeClock()), ask=answers()))
    out = capsys.readouterr().out
    assert rc == 0 and "Found AA:BB LYWSD02?[2J?:" in out and "\x1b" not in out and "\x9b" not in out


def test_rollback_rejected_and_aborted(monkeypatch):
    monkeypatch.setattr(U, "ROLLBACK_ATT_GRACE", 0.0)
    dev = FakeClock(rollback_ok=False)
    rc = run(R.amain(args("--action", "rollback", "--yes"), scan=scanner([ADV_WINDOW]),
                     connect_dev=connector(dev), ask=answers()))
    assert rc == 1
    dev = FakeClock()
    rc = run(R.amain(args(), scan=scanner([ADV_WINDOW]), connect_dev=connector(dev),
                     ask=answers("r", "n")))
    assert rc == 3 and dev.writes == [P.CONTROL_HOLD]


def test_cli_never_imports_bleak_in_tests(monkeypatch):
    """main() with the BLE layer replaced: argument parsing and exit codes only."""
    async def fake_amain(a):
        assert a.timeout == 5 and a.action == "none" and a.no_hold
        return 0
    monkeypatch.setattr(R, "amain", fake_amain)
    assert R.main(["--timeout", "5", "--action", "none", "--no-hold"]) == 0


def test_no_wait_connects_without_flag_minimal():
    dev = FakeClock(minimal=True, mode=0)
    rc = run(R.amain(args("--address", "AA:BB", "--no-wait", "--no-hold", "--action", "diag"),
                     scan=scanner([ADV_OTHER, ADV_NORMAL]), connect_dev=connector(dev),
                     ask=answers()))
    assert rc == 0 and dev.writes == []
    assert run(R.amain(args("--no-wait"), scan=scanner([ADV_NORMAL]),
                       connect_dev=connector(dev), ask=answers())) == 1     # needs --address


def test_fault_action_test_image_only(capsys):
    dev = FakeClock(mode=0)
    dev.test_image = True
    rc = run(R.amain(args("--address", "AA:BB", "--no-wait", "--no-hold", "--action", "fault"),
                     scan=scanner([ADV_NORMAL]), connect_dev=connector(dev), ask=answers()))
    assert rc == 0 and dev.writes == [R.CONTROL_FAULT] and dev.count == 1
    dev = FakeClock(mode=0)               # production image: ATT 0x80
    rc = run(R.amain(args("--address", "AA:BB", "--no-wait", "--no-hold", "--action", "fault"),
                     scan=scanner([ADV_NORMAL]), connect_dev=connector(dev), ask=answers()))
    assert rc == 1 and "FAULT rejected" in capsys.readouterr().out
