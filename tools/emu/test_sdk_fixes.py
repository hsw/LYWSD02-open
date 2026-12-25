# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""What the ROM fixes of the SDK do that a client can reach before pairing: on the linked image,
each input once with the fix and once without it.

The firmware boots natively (system_init, main loop) up to advertising. There is no radio, so what
the receiver would leave behind is put in its place: a PDU goes into a receive buffer of the
exchange memory, with its header in the descriptor, and the ROM function that the receive interrupt
calls gets the buffer. From there on everything runs: link layer, HCI, L2CAP, ATT server and
application. "Without the fix" is the same image with that one entry of the ROM patch unit switched
off, so that the ROM's own code runs on the same input. A check of the ROM's old behaviour that
fails means that the test no longer shows what the fix is for.

1. Connection request (llm_con_req_ind). The fix ignores one with a field outside the specification
   that the ROM alone accepts. Fields that the ROM checks by itself stay checked, and the limits
   themselves are accepted.
2. Channel map update (llc_ch_map_req_ind) that comes too late. The ROM alone closes the connection;
   the fix uses the new map at once and the connection goes on.
3. A data packet while an encryption starts (message LLC_DATA_IND). The ROM alone answers in the clear
   and keeps the connection until the peer has acknowledged that; the fix closes it at once and sends
   nothing.
4. An L2CAP packet in fragments (message HCI_ACL_DATA_RX). With a fragment that ends inside the
   headers the ROM alone does not serve the request, or memory behind the message would be
   overwritten: the bench stops that and reports it. The fix puts the packet together first.

A fifth part is not about these fixes. It drives our own application against the same native stack:
advertising always comes back. The stack refuses the start command, or a connection request
arrives while the stack cancels advertising, at each point between two of its messages.

Needs the mask ROM; without it the suite prints SKIP and runs no check. Failure lines hold field
values, state names and lengths, never ROM bytes or addresses (-v shows the text of an emulator
error, which has them).
"""
from __future__ import annotations

import struct
import sys

import rommodel
from emu_core import EmuError, dwarf_lookup
from fwboard import (ALL_CHANNELS, ELF_PATH, LLID_CONTINUE, LLID_CONTROL, LLID_START, Stack,
                     build_id)
from test_rom import PATCHES, booted_emu

VERBOSE = "-v" in sys.argv
RESULTS: list[tuple[str, bool]] = []

DATA_PATCH = 1 << 20                    # the table of replaced message handlers
LL_CHANNEL_MAP_IND, LL_ENC_REQ = 0x01, 0x03
INSTANT_PASSED, MIC_FAILURE = 0x28, 0x3D
SOME_CHANNELS = b"\x0f\xf0\x00\x00\x01"
LLC_ELT, LLC_CH_MAP = 0x04, 0x1A        # in llc_env_tag (llc.h), which the DWARF does not describe
CS_CH_MAP = 0x80 + 0x28                 # connection 0's channel map in the exchange memory

# A write request for a handle that does not exist, and the ATT server's answer to it
REQUEST = struct.pack("<BH", 0x12, 0xFFF0) + b"\x01zzz"
ANSWER = struct.pack("<BBHB", 0x01, 0x12, 0xFFF0, 0x01)


def check(name: str, cond: bool, detail: str = ""):
    RESULTS.append((name, bool(cond)))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


def fix_bit(function: str) -> int:
    return 1 << [name for _, name in PATCHES].index(function)


# ------------------------------------------------------------------------------------
def section_connection_request(s: Stack):
    print("\n== connection request ==")
    fix = fix_bit("llm_con_req_ind")

    def connects(off: int = 0, **fields) -> bool:
        s.case(s.advertising, off)
        s.connection_request(**fields)
        ran = "PATCHED_llm_con_req_ind" in s.calls
        assert ran != bool(off), "the wrong function ran"
        accepted = s.llc != 0
        s.run(20)
        told, on_air = s.app_connected(), s.state("TASK_LLM") == s.ids["LLM_ADVERTISING"]
        if accepted != told or accepted == on_air:
            mixed.append(fields)
        return accepted

    def values(cases) -> str:
        return "; ".join(" ".join(f"{k} {v.hex() if isinstance(v, bytes) else v}" for k, v in c.items())
                         for c in cases)

    mixed: list[dict] = []
    good = [{}, {"interval": 6, "offset": 0}, {"interval": 3200, "timeout": 3200},
            {"latency": 499, "interval": 6, "offset": 6, "timeout": 3200},
            {"timeout": 10}, {"timeout": 3200}, {"hop": 5}, {"hop": 16}, {"window": 1}, {"window": 8},
            {"window": 5, "interval": 6}, {"offset": 0}, {"offset": 24},
            {"channels": b"\x03\0\0\0\0"}]
    bad = [c for c in good if not connects(**c)]
    check("valid requests, the limits of every field included, are accepted", not bad,
          values(bad) or f"{len(good)} requests")
    bad = [c for c in good if not connects(fix, **c)]
    check("... by the ROM alone too", not bad, values(bad))

    new = [{"hop": h} for h in (0, 1, 4, 17, 31)] + [{"window": w} for w in (0, 9, 255)] \
        + [{"window": 6, "interval": 6}, {"offset": 25}, {"offset": 0xFFFF}]
    bad = [c for c in new if connects(**c)]
    check("fields outside the specification that the ROM accepts: ignored",
          not bad, values(bad) or f"{len(new)} requests")
    bad = [c for c in new if not connects(fix, **c)]
    check("... without the fix the ROM connects", not bad, values(bad))

    old = [{"interval": 0}, {"interval": 5}, {"interval": 3201, "timeout": 3200},
           {"latency": 501, "interval": 6, "timeout": 3200}, {"timeout": 0},
           {"timeout": 9, "interval": 6}, {"timeout": 3201}, {"timeout": 99, "interval": 400},
           {"timeout": 500, "interval": 400, "latency": 5}, {"channels": bytes(5)}, {"channels": b"\0\0\0\0\xe0"}]
    bad = [c for c in old if connects(**c)]
    check("fields outside the specification that the ROM checks too: ignored",
          not bad, values(bad) or f"{len(old)} requests")
    bad = [c for c in old if connects(fix, **c)]
    check("... by the ROM alone too: the fix keeps these checks", not bad, values(bad))
    check("an ignored request leaves the clock advertising; an accepted one ends that, and the"
          " application is told", not mixed, values(mixed))


# ------------------------------------------------------------------------------------
def section_channel_map(s: Stack):
    print("\n== channel map update ==")
    fix = fix_bit("llc_ch_map_req_ind")
    e = s.e

    def update(ahead: int, off: int = 0) -> tuple[str, int, str]:
        """The state, the reason for a disconnection, and the map the radio uses."""
        s.case(s.connected, off)
        e.write(e.u32(s.llc + LLC_ELT) + s.counter, struct.pack("<H", 100))
        s.packet(LLID_CONTROL, bytes([LL_CHANNEL_MAP_IND]) + SOME_CHANNELS
                 + struct.pack("<H", (100 + ahead) & 0xFFFF))
        s.run(5)
        assert ("PATCHED_llc_ch_map_req_ind" in s.calls) != bool(off), "the wrong function ran"
        radio = e.read(e.u32(e.elf.addr("_ble_base")) + CS_CH_MAP, 5)
        radio = radio[:4] + bytes([radio[4] & 0x1F])
        used = {ALL_CHANNELS: "old map", SOME_CHANNELS: "new map"}.get(radio, "another map")
        assert e.read(s.llc + LLC_CH_MAP, 5) == radio, "link layer and radio have different maps"
        return s.state_name(), s.reason(), used

    def served() -> bool:
        """The connection still works: a request gets its answer."""
        s.packet(LLID_START, struct.pack("<HH", len(REQUEST), 4) + REQUEST, buf=1)
        s.run(20)
        return s.answers == [ANSWER]

    ahead = (1, 10, 0x7FFE)
    got = {(a, off): update(a, off) for a in ahead for off in (0, fix)}
    check("an instant still to come: the link layer waits for it, with the fix and without",
          set(got.values()) == {("LLC_MAP_UPD_WAIT_INSTANT", 0, "old map")}, str(set(got.values())))
    passed = (0, -1, -3, -1000, -0x7FFF)
    got, alive = {}, {}
    for a in passed:
        got[a], alive[a] = update(a), served()
    check("an instant that has passed: the new map is used at once, still connected",
          set(got.values()) == {("LLC_CONNECTED", 0, "new map")}, str(set(got.values())))
    check("... and the connection goes on: the next request is answered", all(alive.values()),
          f"{sum(alive.values())} of {len(alive)}")
    for a in passed:
        got[a], alive[a] = update(a, fix), served()
    check("... without the fix the ROM closes the connection, and nothing is answered",
          set(got.values()) == {("LLC_STOPPING", INSTANT_PASSED, "old map")} and not any(alive.values()),
          f"{set(got.values())}, {sum(alive.values())} answered")


# ------------------------------------------------------------------------------------
def section_encryption(s: Stack):
    print("\n== data packet while an encryption starts ==")
    request = struct.pack("<HH", len(REQUEST), 4) + REQUEST

    def start(off: int, encrypt: bool) -> str:
        s.case(s.connected, off)
        if encrypt:                     # random number, EDIV, SKD, IV of the central
            s.packet(LLID_CONTROL, bytes([LL_ENC_REQ]) + bytes(range(22)))
        s.packet(LLID_START, request, buf=1)
        s.run(5)
        return s.state_name()

    for off in (0, DATA_PATCH):
        state = start(off, encrypt=False)
        s.run(20)
        check("no encryption: the packet is served" + (", by the ROM alone too" if off else ""),
              state == "LLC_CONNECTED" and s.answers == [ANSWER]
              and ("PATCHED_llc_data_ind_handler" in s.calls) != bool(off),
              f"{state}, {len(s.answers)} answers")

    held = start(0, encrypt=True)
    quiet = not s.answers and s.reason() == 0
    s.acknowledged()                    # our LL_ENC_RSP
    s.run(5)
    state = s.state_name()
    check("between LL_ENC_REQ and the end of the start: held until our LL_ENC_RSP is acknowledged,"
          " then the connection is closed at once (MIC failure)", held == "LLCP_WAIT_ACK" and quiet
          and state == "LLC_STOPPING" and s.reason() == MIC_FAILURE,
          f"{held}, then {state}, reason {s.reason():#x}")
    s.run(50)
    check("... nothing more is sent, the packet is not served, the host hears of no change of the"
          " encryption", not s.answers and "llc_terminate_ind_pdu_send" not in s.calls
          and "llc_common_enc_change_evt_send" not in s.calls and "PATCHED_llc_data_ind_handler" in s.calls,
          f"{len(s.answers)} answers, {[c for c in s.calls if c.startswith('llc_')]}")

    start(DATA_PATCH, encrypt=True)
    s.acknowledged()
    s.run(100)
    state = s.state_name()
    check("... without the fix the ROM answers in the clear and keeps the connection while the peer does"
          " not acknowledge that", state == "LLCP_WAIT_ACK"
          and s.calls.count("llc_terminate_ind_pdu_send") == 1
          and "PATCHED_llc_data_ind_handler" not in s.calls, state)
    check("... and reports a change of the encryption that never happened",
          "llc_common_enc_change_evt_send" in s.calls)
    s.acknowledged()
    s.run(5)
    check("... it closes only after the acknowledgement", s.state_name() == "LLC_STOPPING",
          s.state_name())


# ------------------------------------------------------------------------------------
def section_fragments(s: Stack):
    print("\n== L2CAP packet in fragments ==")
    whole = struct.pack("<HH", len(REQUEST), 4) + REQUEST

    def send(cuts, off: int = 0) -> str:
        s.case(s.connected, off)
        for buf, (a, b) in enumerate(zip((0, *cuts), (*cuts, len(whole)))):
            s.packet(LLID_CONTINUE if a else LLID_START, whole[a:b], buf % 4)
            s.run(2)
            if s.beyond:                # not made, so what follows means nothing
                return "overflow"
        s.run(50)
        assert ("PATCHED_hci_acl_data_rx_handler" in s.calls) != bool(off), "the wrong function ran"
        if s.requests == [REQUEST] and s.answers == [ANSWER]:
            return "served"
        return "lost" if not s.answers else "wrong answer"

    ways = [()] + [(n,) for n in range(1, len(whole))] + [(2, 5), (1, 2, 3), tuple(range(1, len(whole)))]
    bad = {c: r for c in ways if (r := send(c)) != "served"}
    check("a request is served once and as it was sent, whole or cut anywhere, byte by byte too",
          not bad, str(bad) if bad else f"{len(ways)} ways")
    got = {n: send((n,), DATA_PATCH) for n in range(1, len(whole))}
    long = {n: r for n, r in got.items() if n >= 7}
    check("without the fix: served if the first fragment holds the headers",
          set(long.values()) == {"served"}, str(long) if VERBOSE else "")
    short = {n: r for n, r in got.items() if n < 5}
    check("... a fragment that ends inside the headers: the request is not served",
          set(short.values()) <= {"lost", "wrong answer"}, str(short) if VERBOSE else "")
    lengths = []
    for n in (5, 6):
        send((n,), DATA_PATCH)
        lengths.append(max(s.beyond, default=0))
    check("... in some of these cases memory behind the message would be overwritten",
          got[5] == got[6] == "overflow" and min(lengths) > 60_000, f"{lengths}" if VERBOSE else "")


# ------------------------------------------------------------------------------------
def section_advertising(s: Stack):
    print("\n== our application: advertising always comes back ==")
    e, addr = s.e, s.e.elf.addr
    # the ROM looks at a finished command through a NULL pointer: SysRAM on the chip
    e.map_remap0()
    layout, _ = dwarf_lookup(ELF_PATH, ("user_app.c",), structs=("gapm_start_advertise_cmd",))
    _, ops = dwarf_lookup(ELF_PATH, ("app.c",), enumerators=("GAPM_UPDATE_ADVERTISE_DATA",))
    interval = layout["gapm_start_advertise_cmd"]["intv_min"][0]
    ms = lambda: round((e.now_us - s.advertising[3]) / 1000)
    seen: list[tuple[int, str]] = []        # (ms, what), from the application's callbacks
    refuse = [False]

    def start(em):
        seen.append((ms(), "start"))
        if refuse[0]:                       # an interval the controller refuses
            em.write(em.u32(addr("adv_cmd")) + interval, bytes(2))
    e.probe(addr("app_easy_gap_undirected_advertise_start"), start)
    e.probe(addr("user_app_adv_undirect_complete"), lambda em: seen.append((ms(), f"end {em.arg(0):#x}")))
    e.probe(addr("user_app_connection"), lambda _em: seen.append((ms(), "connection")))
    e.probe(addr("user_app_disconnect"), lambda _em: seen.append((ms(), "disconnect")))
    others: list[bytes] = []                # completions no SDK module handles: operation, status
    e.probe(addr("user_catch_rest_hndl"), lambda em: others.append(em.read(em.arg(1), 2)))
    updated = bytes([ops["GAPM_UPDATE_ADVERTISE_DATA"], 0])

    def new_interval():
        """What the end of the recovery window does: another interval, so a cancel."""
        e.write(addr("adv_intv_cur"), struct.pack("<H", 0x1234))
        e.call(addr("app_adv_refresh"))

    def follows() -> bool:
        """Advertising runs and the application knows it: an update of the payload is sent, and
        the stack takes it."""
        others.clear()
        e.call(addr("app_adv_refresh"))
        s.run(20)
        return others == [updated] and e.u8(addr("adv_active")) == 1

    def whats() -> list[str]:
        return [w for _, w in seen]

    s.case(s.advertising)
    seen.clear()
    new_interval()
    s.run(3000)
    check("cancelled for a new interval: starts again at once, once",
          whats() == ["end 0x44", "start"] and seen[-1][0] <= 1 and follows(), str(seen))

    s.case(s.advertising)
    e.w8(addr("guard_phase"), 2)            # this boot is marked survived: no reset after 60 s
    seen.clear()
    refuse[0] = True
    new_interval()
    s.run(130_000)
    refuse[0] = False
    starts = [t for t, w in seen if w == "start"]
    gaps = [round((b - a) / 1000) for a, b in zip(starts, starts[1:])]
    ends = {w for w in whats()[2:] if w != "start"}
    late = max(b[0] - a[0] for a, b in zip(seen[1:], seen[2:]) if a[1] == "start")
    check("the controller refuses every start: tried again after 1 s five times, then every 60 s",
          gaps == [1] * 5 + [60, 60] and len(ends) == 1 and not ends & {"end 0x0", "end 0x44"},
          f"{gaps} s, {ends}")
    check("... each refusal comes within 10 ms, and then the boot guard does not count BLE as up",
          late <= 10 and e.u8(addr("adv_started")) == 0, f"{late} ms")
    seen.clear()
    s.run(60_000)
    check("... and advertising is back with the first start that is not refused",
          whats() == ["start"] and follows() and e.u8(addr("adv_started")) == 1, str(seen))

    for n in range(1, 10):
        s.case(s.advertising)
        seen.clear()
        new_interval()
        name = f"a connection overtakes the cancel (before message {n})"
        if not s.schedule_until(n, lambda: s.connection_request(interval=800, timeout=3200)):
            break
        s.run(200)
        order, linked = whats(), s.app_connected()
        after = order[order.index("connection"):] if "connection" in order else ["no connection"]
        check(f"{name}: no start while connected", linked and "start" not in after, str(order))
        seen.clear()
        s.disconnected()
        try:
            s.run(3000)
        except EmuError:
            check("... the disconnect is handled", False, "the CPU stops in an assertion")
            continue
        check("... after the disconnect it advertises, and the payload can change again",
              whats()[0] == "disconnect" and whats()[-1] == "start" and follows(), str(seen))
    check("... every point between two messages was tried", n == 4, f"{n - 1} points")

    # Started again just before the connection, advertising goes on beside it. The SDK would stop
    # the CPU if it heard of a second connection, so the link layer must not take one.
    def second_client():
        """CONNECT_IND from another central."""
        pdu = (b"\x66\x55\x44\x33\x22\x11" + bytes(6) + b"\x9a\xbc\xde\xf1" + b"xyz"
               + struct.pack("<BHHHH", 2, 4, 800, 0, 3200) + ALL_CHANNELS + bytes([9 | 1 << 5]))
        e.call(s.rom["llm_con_req_ind"] | 1, s.receive(1, 0x05, pdu))

    s.case(s.advertising)
    seen.clear()
    second_client()
    s.run(200)
    check("the second client's request is good: alone it connects",
          whats() == ["connection", "end 0x0"] and s.app_connected(), str(seen))
    beside = 0
    for n in range(4):                      # 0: a plain connection, no cancel
        s.case(s.advertising)
        if n:
            new_interval()
            s.schedule_until(n, lambda: s.connection_request(interval=800, timeout=3200))
        else:
            s.connection_request(interval=800, timeout=3200)
        s.run(200)
        on_air = s.state("TASK_LLM") == s.ids["LLM_ADVERTISING"]
        beside += on_air
        seen.clear()
        second_client()
        try:
            s.run(3000)
            stopped = False
        except EmuError:
            stopped = True
        check(f"... while a client is connected and advertising {'runs' if on_air else 'is over'}"
              f" ({f'request before message {n} of a cancel' if n else 'no cancel'}): ignored",
              not stopped and not seen and s.app_connected(),
              "the CPU stops in an assertion" if stopped else str(seen))
    check("... advertising beside a connection was among them", beside == 2, f"{beside} of 4")


# ------------------------------------------------------------------------------------
def main() -> int:
    _, img, line = rommodel.rom_config()
    rommodel.announce()
    if img is None:
        print("SKIP: no mask ROM: the fixes and the ROM's own code cannot run\n0/0 checks passed")
        print(f"build under test: {build_id()}")
        return 0
    s = Stack(booted_emu()[1])
    check("advertising, then connected through the image's own fixes", s.state_name() == "LLC_CONNECTED"
          and s.app_connected(), s.state_name())
    for section in (section_connection_request, section_channel_map, section_encryption,
                    section_fragments, section_advertising):
        try:
            section(s)
        except (EmuError, AssertionError) as ex:
            check(f"{section.__name__} runs to its end", False,
                  str(ex) if VERBOSE or isinstance(ex, AssertionError) else "emulator error (-v shows it)")
    ok = sum(1 for _, c in RESULTS if c)
    print(f"\n{ok}/{len(RESULTS)} checks passed")
    print(f"build under test: {build_id()}")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
