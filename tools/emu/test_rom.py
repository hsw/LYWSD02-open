# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4", "pyelftools"]
# ///
"""The real DA14585 mask ROM in the bench (ROM mode, rommodel.py).

1. Load: dump verification (and the refusal of a bad dump), trampolines, patch hooks,
   the tables arch_rom_init() sets, the patch unit programmed by the app's own
   patch_func(), native ROM helpers against Python, rand/srand state in ROM RAM.
2. Guard: an MMIO polling loop (SysRAM and ROM, reported with the symbol), the
   instruction budget, AESCNTL self-clear, chip resets, the ROM-entry trace.
3. Kernel timer on the real path: the SDK's system_init() runs natively (ble_init ->
   rwip_init, app_init, user_app_init with the real app_easy_timer -> ke_timer_set),
   then the main loop (ROM rwip_schedule + the app's rwble_isr on the BLE timer model).
   The SDK's GAPM reset after GAPM_DEVICE_READY_IND reaches the ROM HCI reset ->
   rwip_reset -> ke_flush, which drops every kernel timer armed in user_app_init; the
   app must re-arm them in user_app_on_set_dev_config_complete (fixed in 5bca6d6). The
   guard timer then fires (attempt bit, DIAG 0x40), and the boot survives.

In off mode (no verified dump) the test prints why and passes with 0 checks.
"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import rommodel
from bootloader_model import select_boot_bank
from emu_core import SW_RESET, SYS_CTRL_REG, ChipReset, Emu, EmuError, PollingLoop, dwarf_lookup
from fwboard import (ELF_PATH, MainLoop, build_id, fcall, is_minimal, new_emu, our_elf,
                     system_init_native)
from test_boot_guard import Device, build_flash, read_diag

RESULTS: list[tuple[str, bool]] = []


def check(name: str, cond: bool, detail: str = ""):
    RESULTS.append((name, bool(cond)))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


HOOKS = {0x07F10B74: ("atts_mtu_exc_req", 0x00), 0x07F1B5B2: ("smpc_dhkey_calc_start", 0x04),
         0x07F13F3A: ("smpc_is_sec_mode_reached", 0x08),
         0x07F13844: ("smpc_check_key_distrib", 0x0C),
         0x07F19156: ("smpc_construct_id_addr_info_pdu", 0x10),
         0x07F18414: ("gapm_get_ad_type_flag", 0x14), 0x07F06456: ("llc_util_gen_skdx", 0x18),
         0x07F08578: ("lld_evt_move_to_master", 0x1C),
         0x07F097C2: ("llm_adv_report_set", 0x20), 0x07F17AB8: ("gapm_adv_sanity", 0x24)}


def booted_emu() -> tuple[Device, Emu]:
    """Power-on boot of our bank, as the other tests do: arch_rom_init (new_emu, ROM
    mode) + periph_init (patch_func, boot guard)."""
    dev = Device("rom", build_flash())
    dev.flash.power_cycle()
    d = select_boot_bank(dev.flash)
    e = new_emu(d.payload, dev.flash, power_on=True)
    return dev, e


# ------------------------------------------------------------------------------------
def section_load(img: rommodel.RomImage):
    print("\n== load: dump, trampolines, patch hooks, tables ==")
    bad = bytearray(img.data)
    bad[0x8000] ^= 1
    why = rommodel._verify(bytes(bad))
    check("a dump with one flipped bit at +0x8000 is refused", why is not None, str(why))
    env = dict(os.environ, LYWSD02_ROM="/nonexistent/rom.bin")
    out = subprocess.run([sys.executable, "-I", str(Path(rommodel.__file__))], env=env,
                         capture_output=True, text=True).stdout.strip()
    check("LYWSD02_ROM=<missing path> falls back to off mode with a message",
          out.startswith("ROM mode: off") and "not found" in out, out)

    check("81 jump-table trampolines decoded", len(img.tramps) == 81, f"{len(img.tramps)} decoded")
    check("the ten patch-unit windows found at the SDK 6.0.12 patch entries",
          {a: o for a, o in img.hooks.items()} == {a: o for a, (n, o) in HOOKS.items()},
          ", ".join(f"{img.syms.get(a, '?')}:0xC0+{o:#x}" for a, o in sorted(img.hooks.items())))
    check("odd-address data symbols are not code symbols",
          not {"LLM_AA_CT2", "ecc_p256_G", "const_Rb", "const_Zero"} & set(img.names))

    dev, e = booted_emu()
    elf = e.elf
    ft, ct = e.rom_tables()
    check("arch_rom_init (the app's own, before periph_init) set rom_func_addr_table and "
          "rom_cfg_table", ft == elf.addr("rom_func_addr_table_var")
          and ct == elf.addr("rom_cfg_table_var"), f"{ft:#x} {ct:#x}")
    # a patch-unit window: gapm_get_ad_type_flag(data, len) returns the AD Flags value
    ad = e.alloc(8)
    e.write(ad, bytes([3, 0xFF, 0xAA, 0xBB, 2, 0x01, 0x06]))
    gapm_flag = img.names["gapm_get_ad_type_flag"] | 1
    if img.real_windows:
        check("real window bytes overlaid: no patch-unit stub left, ROM word 0x07F1BF8C = "
              "0x07FC2758", not any(rommodel._HOOK_RE.match(img.data, a - 0x07F00000)
                                    for a in img.hooks) and img.u32(0x07F1BF8C) == 0x07FC2758,
              img.windows_note)
        r0 = e.call(gapm_flag, ad, 7)
        check("before patch_func the real ROM gapm_get_ad_type_flag runs (a window, no hook)",
              r0 == 6 and 0x07F18414 not in e._bkpt, f"returned {r0}")
    fcall(e, "periph_init")
    check("periph_init -> native patch_func programmed the patch unit (entries 0-9 + data 20)",
          e.patch_valid == 0x1003FF, f"PATCH_VALID {e.patch_valid:#x}")
    if img.real_windows:
        n0 = e.patch_hook_calls.get("gapm_get_ad_type_flag", 0)
        r1 = e.call(gapm_flag, ad, 7)
        check("after patch_func the same call goes through the hook to PATCHED_gapm_get_ad_type_flag",
              r1 == 6 and e.patch_hook_calls.get("gapm_get_ad_type_flag", 0) == n0 + 1,
              f"returned {r1}, hook calls {e.patch_hook_calls}")
    bad_slots = []
    for a, (name, off) in HOOKS.items():
        w = e.u32(0x07FC00C0 + off)
        want = elf.addr(f"PATCHED_{name}") if elf.has(f"PATCHED_{name}") else None
        if not (w & 1) or want is None or w != want or not e._patch_entry_active(a, off // 4):
            bad_slots.append(f"{name}: {w:#x} (want {want and hex(want)})")
    check("slots 0x07FC00C0..0x07FC00E4 hold our PATCHED_* functions and every window's "
          "entry is active", not bad_slots, "; ".join(bad_slots) or "10/10")
    a20, d20 = e.patch_unit.entry(20)
    check("data patch 20 applied to the in-emulator ROM copy",
          e.u32(0x07F00000 | (a20 & 0x1FFFC)) == d20 and d20 != img.u32(0x07F00000 | (a20 & 0x1FFFC)),
          f"[{0x07F00000 | (a20 & 0x1FFFC):#x}] = {d20:#x} (dump: "
          f"{img.u32(0x07F00000 | (a20 & 0x1FFFC)):#x})")

    if img.real_windows:
        e.patch_unit.write(rommodel.PATCH_VALID_OFF, 4, 0)            # PATCH_VALID = 0
        n0 = e.patch_hook_calls.get("gapm_get_ad_type_flag", 0)
        r2 = e.call(gapm_flag, ad, 7)
        restored = e.u32(0x07F1BF8C) == 0x07FC2758
        e.patch_unit.write(rommodel.PATCH_VALID_OFF, 4, 0x1003FF)     # the app's set again
        check("PATCH_VALID = 0 restores the real ROM code and data word; re-enabling hooks again",
              r2 == 6 and e.patch_hook_calls.get("gapm_get_ad_type_flag", 0) == n0 and restored
              and e._patch_entry_active(0x07F18414, 5) and e.u32(0x07F1BF8C) == d20,
              f"returned {r2}, word restored {restored}")

    # native ROM helpers against Python
    buf = e.alloc(64)
    check("scratch heap below the ROM variables (0x07FD7600)", buf + 64 <= 0x07FD7600, hex(buf))
    e.write(buf, b"abcdefgh" + b"abcdefgX")
    mc = e.call(img.names["memcmp"] | 1, buf, buf + 8, 8)
    e.call(img.names["__aeabi_memcpy"] | 1, buf + 32, buf, 8)
    q = e.call(img.names["__aeabi_uidiv"] | 1, 1000003, 7)
    from unicorn.arm_const import UC_ARM_REG_R1
    r = e.reg(UC_ARM_REG_R1)
    sq = e.call(img.names["__aeabi_idiv"] | 1, (-1000003) & 0xFFFFFFFF, 7)
    check("native memcmp / memcpy / uidivmod / idiv match Python",
          mc != 0 and (mc & 0x80000000) == 0 and e.read(buf + 32, 8) == b"abcdefgh"
          and (q, r) == divmod(1000003, 7) and sq == (-142857) & 0xFFFFFFFF,
          f"memcmp {mc:#x}, uidivmod {q},{r}, idiv {sq - (1 << 32)}")
    e.call(img.names["srand"] | 1, 7)
    seed = e.u32(0x07FD7760)
    r1, r2 = e.call(img.names["rand"] | 1), e.call(img.names["rand"] | 1)
    check("native srand/rand keep their seed at 0x07FD7760 (ROM RAM)",
          seed == 7 and e.u32(0x07FD7760) != 7 and r1 != r2,
          f"seed {seed}, rand {r1:#x} {r2:#x}, seed now {e.u32(0x07FD7760):#x}")


# ------------------------------------------------------------------------------------
def section_guard(img: rommodel.RomImage):
    print("\n== guard: polling loops, instruction budget, AESCNTL, trace ==")
    dev, e = booted_emu()
    code = e.alloc(16)
    e.write(code, struct.pack("<2H", 0x6801, 0xE7FD))        # 1: ldr r1,[r0]; b 1b
    try:
        e.call(code, 0x50000040)
        check("SysRAM loop polling a peripheral register stopped by the guard", False)
    except PollingLoop as ex:
        check("SysRAM loop polling a peripheral register stopped by the guard",
              f"pc={code:#x}" in str(ex), str(ex))
    sampleclk_set = e.ble._set

    def stuck(word, v):                 # SAMPLECLK.SAMP never clears
        if word == rommodel.BLE_SAMPLECLK:
            e.ble.words[word] = v
        else:
            sampleclk_set(word, v)
    e.ble._set = stuck
    try:
        e.call(img.names["ea_time_get_slot_rounded"] | 1)
        check("ROM loop polling a stuck BLE register reported with the ROM symbol", False)
    except PollingLoop as ex:
        check("ROM loop polling a stuck BLE register reported with the ROM symbol",
              "ROM ea_time_get_slot_rounded+" in str(ex), str(ex))
    e.ble._set = sampleclk_set
    code = e.alloc(16)                  # fresh address: Unicorn keeps translated blocks
    e.write(code, struct.pack("<H", 0xE7FE))                  # b .
    try:
        e.call(code, max_insns=100_000)
        check("runaway loop stopped by the instruction budget", False)
    except EmuError as ex:
        check("runaway loop stopped by the instruction budget", "instruction budget" in str(ex),
              str(ex))
    # movs r1,#1; str r1,[r0]; 1: ldr r2,[r0]; lsls r2,#31; bne 1b; bx lr
    code = e.alloc(16)
    e.write(code, struct.pack("<6H", 0x2101, 0x6001, 0x6802, 0x07D2, 0xD1FC, 0x4770))
    raw0 = e.ble.raw
    e.call(code, 0x400000C0, max_insns=10_000)
    check("AESCNTL.AES_START clears itself (a poll on it returns) and raises CRYPT",
          e.ble.raw & ~raw0 & rommodel.INT_CRYPT != 0)
    # strh r1,[r0]; bx lr: a chip reset the test did not announce, and a call after it
    code = e.alloc(16)
    e.write(code, struct.pack("<2H", 0x8001, 0x4770))
    seen = []
    for addr, args in ((code, (SYS_CTRL_REG, SW_RESET)), (img.names["memcmp"] | 1, (code, code, 2))):
        try:
            e.call(addr, *args)
        except ChipReset as ex:
            seen.append(str(ex))
    check("a chip reset nobody expected stops the run, and nothing runs after it",
          len(seen) == 2 and "SW_RESET" in seen[0] and "reset before" in seen[1], "; ".join(seen))
    _, e = booted_emu()
    code = e.alloc(16)
    e.write(code, struct.pack("<2H", 0x8001, 0x4770))
    with e.reset_expected():
        e.call(code, SYS_CTRL_REG, SW_RESET)
    check("an expected one is reported to the caller", e.reset_requested and len(e.resets) == 1)
    # str r1,[r0] on the word that holds the register in its upper half; strb on its top byte
    seen = []
    for op, addr, value in ((0x6001, SYS_CTRL_REG - 2, SW_RESET), (0x6001, SYS_CTRL_REG - 2, SW_RESET << 16),
                            (0x7001, SYS_CTRL_REG + 1, SW_RESET >> 8)):
        t = Emu()
        t.stack_top = 0x07FD4000
        code = t.alloc(16)
        t.write(code, struct.pack("<2H", op, 0x4770))
        with t.reset_expected():
            t.call(code, addr, value)
        seen.append(len(t.resets))
    check("a word or byte write that sets SW_RESET is a reset too, its neighbour's bit is not",
          seen == [0, 1, 1], str(seen))
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "trace.txt"
        os.environ["LYWSD02_ROM_TRACE"] = str(path)
        try:
            t = Emu()
        finally:
            del os.environ["LYWSD02_ROM_TRACE"]
        t.stack_top = 0x07FD4000
        t.write(0x07FD3000, b"xy")
        t.call(img.names["memcmp"] | 1, 0x07FD3000, 0x07FD3000, 2)
        t._trace_out.close()
        txt = path.read_text()
        check("LYWSD02_ROM_TRACE logs ROM entries", "rom-trace entry memcmp(" in txt,
              txt.strip().splitlines()[0] if txt.strip() else "empty")


# ------------------------------------------------------------------------------------
def app_timers(e: Emu, ke_env: int, task_app: int, mes0: int, cb_names: dict[int, str]):
    """Pending kernel timers of TASK_APP: [(handle, callback, due_ms)]. ke_env (ROM,
    KE_PROFILING layout): queue_sent, queue_saved, queue_timer, each co_list = first,
    last, cnt, maxcnt, mincnt (20 B). struct ke_timer: next, id (u16), task (u16), time
    (10 ms units)."""
    out, p, n = [], e.u32(ke_env + 40), 0
    tbl = e.elf.addr("timer_callbacks")
    while p and n < 64:
        nxt, mid, task, tm = struct.unpack("<IHHI", e.read(p, 12))
        if task == task_app and mes0 <= mid < mes0 + 10:
            h = mid - mes0 + 1
            cb = e.u32(tbl + 4 * (h - 1))
            out.append((h, cb_names.get(cb & ~1, hex(cb)), tm * 10))
        p, n = nxt, n + 1
    return out


def section_kernel_timer():
    elf = our_elf()
    kind = "MINIMAL" if is_minimal() else "FULL"
    print(f"\n== kernel timer on the real path ({kind}): system_init, stack reset, guard ==")
    _, enums = dwarf_lookup(ELF_PATH, ("app_easy_timer.c",),
                            enumerators=("TASK_APP", "APP_TIMER_API_MES0"))
    task_app, mes0 = enums["TASK_APP"], enums["APP_TIMER_API_MES0"]
    ke_env = elf.addr("ke_env") if elf.has("ke_env") else 0x07FD7E78
    cb_names = {elf.addr(n) & ~1: n for n in ("guard_timer_cb", "recovery_timer_cb",
                                              "crash_clean_timer_cb") if elf.has(n)}
    for n, lst in elf.symbols.items():          # every function a timer may point at
        for v, sz, t in lst:
            if t == "STT_FUNC":
                cb_names.setdefault(v & ~1, n)

    dev, e = booted_emu()
    extra = {}
    if not is_minimal():
        extra["adc_get_sample"] = ("GPADC: waits for the conversion-done bit; no ADC model "
                                   "(FULL battery reading after the recovery window)")
    stubs = system_init_native(e, extra)         # raises if it resets the chip
    timers0 = app_timers(e, ke_env, task_app, mes0, cb_names)
    guard0 = [t for t in timers0 if t[1] == "guard_timer_cb"]
    check("user_app_init armed kernel timers through the real app_easy_timer -> "
          "ke_timer_set (guard timer due at 1 s)",
          len(timers0) >= 2 and len(guard0) == 1 and guard0[0][2] == 1000, str(timers0))

    seen: dict[str, list] = {"flush": [], "cfg": [], "guard": []}
    from unicorn.arm_const import UC_ARM_REG_LR
    e.probe(e.rom.names["ke_flush"], lambda em: seen["flush"].append(
        (em.now_us, em.symbolize(em.reg(UC_ARM_REG_LR)),
         app_timers(em, ke_env, task_app, mes0, cb_names))))
    has_cfg = elf.has("user_app_on_set_dev_config_complete")
    if has_cfg:
        e.probe(elf.addr("user_app_on_set_dev_config_complete"), lambda em: seen["cfg"].append(
            (em.now_us, app_timers(em, ke_env, task_app, mes0, cb_names))))
    e.probe(elf.addr("guard_timer_cb"), lambda em: seen["guard"].append(em.now_us))

    loop = MainLoop(e)
    loop.run_until(2_000_000)
    fl = seen["flush"]
    check("the SDK's GAPM reset reached the ROM ke_flush from rwip_reset (HCI reset)",
          len(fl) >= 1 and fl[0][1].startswith("ROM rwip_reset"),
          f"{len(fl)} call(s), first at {fl[0][0] / 1000:.1f} ms from {fl[0][1]}" if fl else "none")
    check("the timers armed in user_app_init were still pending at ke_flush",
          bool(fl) and {t[1] for t in timers0} <= {t[1] for t in fl[0][2]},
          str(fl[0][2]) if fl else "")
    if has_cfg:
        cf = seen["cfg"]
        check("they were gone at user_app_on_set_dev_config_complete: dropped by the real "
              "ke_flush", len(cf) == 1 and cf[0][1] == [],
              f"at {cf[0][0] / 1000:.1f} ms: {cf[0][1]}" if cf else "not reached")
    else:
        check("user_app_on_set_dev_config_complete exists (re-arm after the stack reset)",
              False, "absent: a pre-5bca6d6 build; the guard timer below cannot fire")
    g = seen["guard"]
    check("guard_timer_cb fired once by 2 s, at 1.0-1.1 s (re-armed after the reset)",
          len(g) == 1 and 1_000_000 <= g[0] <= 1_100_000,
          f"fired at {[round(x / 1e6, 3) for x in g]} s")
    pend = app_timers(e, ke_env, task_app, mes0, cb_names)
    lost = {t[1] for t in timers0} - {t[1] for t in pend}
    check("every timer user_app_init armed is pending again (re-armed) or has fired",
          not lost - {"guard_timer_cb"} and any(t[1] == "guard_timer_cb" for t in pend),
          f"pending at 2 s: {pend}")
    used, srv, pic = dev.counters()
    d = read_diag(e)
    check("attempt bit recorded by the guard timer", pic == "x", f"counters {pic!r}")
    check("DIAG progress has stack_reset (0x20) and guard_timer (0x40)",
          d["progress"] & 0x60 == 0x60, f"{d['progress']:#x} {d['progress_names']}")

    survive_s = 15 if is_minimal() else 25
    loop.run_until((survive_s + 2) * 1_000_000)
    used, srv, pic = dev.counters()
    d = read_diag(e)
    check(f"the boot survives at ~{survive_s} s (survived bit, DIAG 0x10)",
          pic == "S" and d["progress"] & 0x10 != 0,
          f"counters {pic!r}, progress {d['progress']:#x}, guard_timer_cb at "
          f"{[round(x / 1e6, 2) for x in seen['guard']]} s")
    if not is_minimal():
        check("FULL: peripherals started after the recovery window (DIAG 0x08)",
              d["progress"] & 0x08 != 0, f"{d['progress_names']}")
    hit = sorted({c.names[0] for c in e.rom_calls})
    allowed = set(e.rom_stub_reasons) | {n.split(" ")[0] for n in e.rom_stub_reasons}
    check("only documented ROM stubs were hit", set(hit) <= allowed, ", ".join(hit))
    print(f"  main loop: {loop.steps} steps, {loop.isr_calls} rwble_isr calls, "
          f"fake clock {e.now_us / 1e6:.2f} s; trampolines dispatched: "
          f"{sum(e.tramp_calls.values())}; patch hooks: {e.patch_hook_calls}")
    print("  stubs hit in ROM: " + "; ".join(f"{n}: {e.rom_stub_reasons.get(n) or e.rom_stub_reasons.get(n + ' (trampoline)')}" for n in hit))
    print("  SysRAM stubs in system_init: " + "; ".join(f"{n}: {w}" for n, w in stubs.items()))


def main() -> int:
    mode, img, line = rommodel.rom_config()
    rommodel.announce()
    if img is None:
        print(f"test_rom: skipped ({line})")
        print("\n0/0 checks passed")
        return 0
    section_load(img)
    section_guard(img)
    section_kernel_timer()
    ok = sum(1 for _, c in RESULTS if c)
    print(f"\n{ok}/{len(RESULTS)} checks passed")
    print(f"build under test: {build_id()}")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
