"""Offline tests of eink_test.py (no Bluetooth): encoding, walk plan, dry runs.

Run: cd tools/eink-test && uv run --with pytest python -I -m pytest -q
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eink_test as et  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def run(*args):
    return subprocess.run([sys.executable, "-I", os.path.join(HERE, "eink_test.py"), *args],
                          capture_output=True, text=True)


def writes(out: str) -> list[bytes]:
    return [bytes.fromhex(line.rsplit(": ", 1)[1]) for line in out.splitlines()
            if "] write #" in line]


def test_frame_bits():
    f = et.frame_from_segs([0, 7, 8, 135])
    assert f[0] == 0x81 and f[1] == 0x80 and f[16] == 0x01 and len(f) == 17
    assert et.segs_from_frame(f) == [0, 7, 8, 135]
    assert et.parse_segs("12, 40,41,0-2") == [0, 1, 2, 12, 40, 41]
    with pytest.raises(ValueError):
        et.parse_segs("136")
    with pytest.raises(ValueError):
        et.parse_segs("5-3")


def test_encode_matches_firmware_rules():
    f = et.frame_from_segs([12])
    v = et.encode_job(et.PARTIAL, et.NO_RESET, 0x00, f)
    assert v == bytes([1, 1, 0]) + f and len(v) == 20
    v = et.encode_job(et.PARTIAL, 0, 0xFF, f, plane2=bytes(17))
    assert v[1] == et.PLANE2 and len(v) == 37
    assert et.encode_job(et.FULL, 0, 0xFF, f) == bytes([2, 0, 0xFF]) + f
    assert et.encode_job(et.FULL, et.RELEASE, 0xFF, f)[1] == et.RELEASE
    assert et.encode_job(et.CLEAR) == bytes([3, 0, 0xFF])
    assert et.encode_job(et.FULL, et.DEEP_SLEEP | et.RELEASE, 0xFF, f)[1] == 0x18
    assert et.encode_job(et.CLEAR, et.DEEP_SLEEP) == bytes([3, 0x10, 0xFF])
    assert et.encode_job(et.PARTIAL, et.NO_RESET | et.DEEP_SLEEP, 0xFF, f)[1] == 0x11
    for bad in (dict(mode=et.FULL, flags=et.NO_RESET), dict(mode=et.FULL, pad=0),
                dict(mode=et.CLEAR, plane2=bytes(17)), dict(mode=et.PARTIAL, flags=et.SAMPLE_FLG),
                dict(mode=et.FULL, flags=et.SAMPLE | et.FLG_DUMMY), dict(mode=et.READ),
                dict(mode=et.CLEAR, flags=et.DEEP_SLEEP | et.NO_PON),
                dict(mode=et.PARTIAL, flags=et.PLANE2), dict(mode=0)):
        with pytest.raises(ValueError):
            et.encode_job(**bad)


def test_status_decode():
    st = et.decode_status(bytes([1, 2, 1, 5, 4, 3, 1, 9, 0]))
    assert st["state"] == 2 and st["result_name"] == "done" and st["accepted"] == 5
    assert st["panel_dslp"] is None and st["format"] == 1
    st = et.decode_status(bytes([2, 2, 7, 5, 4, 3, 1, 0x11, 0xFF, 1]))
    assert st["result"] == et.RES_REJ_DSLP and "deep sleep" in st["result_name"]
    assert st["panel_dslp"] is True
    assert et.decode_status(bytes([2, 2, 1, 5, 4, 3, 1, 0, 0xFF, 0]))["panel_dslp"] is False
    for bad in (bytes(9), bytes([2, 2, 1, 5, 4, 3, 1, 0, 0xFF]), bytes([3]) + bytes(9)):
        with pytest.raises(ValueError):
            et.decode_status(bad)


def test_att_code():
    assert et.att_code("Error Domain=CBATTErrorDomain Code=130 \"Unknown ATT error.\"") == 0x82
    assert et.att_code("ATT error: 0x83") == 0x83
    assert et.att_code("timeout") is None


def test_walk_binary_code_identifies_every_segment():
    frames = list(et.walk_frames(40, 8, 56))
    assert len(frames) == 2 * 4            # 2 batches x (all + 3 bit frames)
    for b0 in (40, 48):
        fr = [x for x in frames if x[0] == b0]
        assert fr[0][1] == 0 and fr[0][2] == list(range(b0, b0 + 8))
        for s in range(b0, b0 + 8):
            code = sum(1 << (k - 1) for _, k, ts, _, _ in fr[1:] if s in ts)
            assert code == s - b0
    # label: never on a cell that has a segment in the batch
    for b0, kind, ts, segs, shown in et.walk_frames(0, 8):
        if shown:
            assert not et.all_label_segs(shown - 1) & set(range(b0, b0 + 8))
            assert set(et.label_segs(b0, kind, shown - 1)) <= set(segs)
        else:
            assert segs == ts
    b0, kind, ts, segs, shown = frames[0]       # 40..47 hits clock cell 3 (44)
    assert shown == 2 and set(et.label_segs(40, 0, 1)) <= set(segs)
    first = list(et.walk_frames(136 - 8, 8))    # 128..135: no label cell, clock label
    assert first[0][4] == 1
    single = list(et.walk_frames(5, 1, 7, label=False))
    assert [x[2] for x in single] == [[5], [6]]


def test_dry_run_frame():
    r = run("frame", "--segs", "12,40,41", "--partial", "--no-reset", "--pad", "00",
            "--plane2", "00" * 16 + "01", "--dry-run")
    assert r.returncode == 0, r.stderr
    (v,) = writes(r.stdout)
    assert v[:3] == bytes([1, et.NO_RESET | et.PLANE2, 0]) and len(v) == 37
    assert et.segs_from_frame(v[3:20]) == [12, 40, 41] and v[36] == 1
    r = run("frame", "--segs", "1", "--full", "--pad", "00", "--dry-run")
    assert r.returncode == 2 and "partial updates only" in r.stderr
    r = run("frame", "--clear", "--dry-run")
    assert writes(r.stdout) == [bytes([3, 0, 0xFF])]


def test_dry_run_toggle_sequences():
    r = run("toggle", "--seg", "86", "--no-reset", "--plane2-prev", "--pad", "00", "--dry-run")
    assert r.returncode == 0, r.stderr
    w = writes(r.stdout)
    assert len(w) == 5 and w[0][0] == et.FULL and et.segs_from_frame(w[0][3:20]) == []
    on, off = et.frame_from_segs([86]), bytes(17)
    for i, v in enumerate(w[1:]):
        assert v[0] == et.PARTIAL and v[1] == et.NO_RESET | et.PLANE2 and v[2] == 0
        assert v[3:20] == (on if i % 2 == 0 else off)
        assert v[20:37] == (off if i % 2 == 0 else on)        # previous frame
    r = run("toggle", "--seg", "86", "--reset", "--release", "--dry-run")
    w = writes(r.stdout)
    assert w[0][1] == et.RELEASE and all(v[1] == et.RELEASE and len(v) == 20 for v in w[1:])
    r = run("toggle", "--seg", "86", "--dry-run")
    assert r.returncode == 2                                   # --reset/--no-reset required


def test_dry_run_walk():
    r = run("walk", "--start", "0", "--batch", "8", "--end", "16", "--delay", "3", "--dry-run")
    assert r.returncode == 0, r.stderr
    w = writes(r.stdout)
    assert len(w) == 8 and all(v[0] == et.FULL and len(v) == 20 for v in w)
    assert "pause 3 s" in r.stdout



def test_dry_run_deep_sleep():
    r = run("frame", "--segs", "12", "--partial", "--deep-sleep", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert [v[:3] for v in writes(r.stdout)] == [bytes([1, et.DEEP_SLEEP, 0xFF])]
    # toggle: DSLP after every job, so every partial needs a reset
    r = run("toggle", "--seg", "40", "--reset", "--deep-sleep", "--cycles", "1", "--dry-run")
    assert r.returncode == 0, r.stderr
    w = writes(r.stdout)
    assert [v[:2] for v in w] == [bytes([et.FULL, et.DEEP_SLEEP])] + \
        [bytes([et.PARTIAL, et.DEEP_SLEEP])] * 2
    assert "refuse" not in r.stdout
    r = run("toggle", "--seg", "40", "--no-reset", "--deep-sleep", "--dry-run")
    assert r.returncode == 2 and "--deep-sleep needs --reset" in r.stderr
    r = run("walk", "--start", "0", "--batch", "8", "--end", "8", "--delay", "0",
            "--deep-sleep", "--dry-run")
    assert r.returncode == 0, r.stderr
    w = writes(r.stdout)
    assert w and all(v[:2] == bytes([et.FULL, et.DEEP_SLEEP]) for v in w)
    r = run("frame", "--clear", "--deep-sleep", "--release", "--dry-run")
    assert writes(r.stdout) == [bytes([et.CLEAR, et.DEEP_SLEEP | et.RELEASE, 0xFF])]


def test_dry_run_models_the_dslp_refusal(capsys):
    import asyncio
    dev = et.DryRun()
    f = et.frame_from_segs([1])
    asyncio.run(dev.write_job(et.encode_job(et.PARTIAL, et.DEEP_SLEEP, 0xFF, f)))
    asyncio.run(dev.write_job(et.encode_job(et.PARTIAL, et.NO_RESET, 0xFF, f)))
    assert dev.dslp
    asyncio.run(dev.write_job(et.encode_job(et.FULL, 0, 0xFF, f)))
    assert not dev.dslp
    assert capsys.readouterr().out.count("would refuse") == 1


def test_read_and_select_encoding():
    assert et.encode_read(0x70, 2) == bytes([4, 0, 0x70, 2])
    assert et.encode_read(0x2E, 8, et.R_DUMMY | et.R_NINE) == bytes([4, 3, 0x2E, 8])
    for bad in ((0x12, 1, 0), (0x04, 1, 0), (0x07, 1, 0), (0x70, 0, 0), (0x70, 9, 0),
                (0x70, 1, 4)):
        with pytest.raises(ValueError):
            et.encode_read(*bad)
    # the tool's read list is exactly the firmware's
    assert et.READ_CMDS == {0x70, 0x71, 0x40, 0x2D, 0x2E, 0x2F}
    assert et.encode_select(0) == bytes([5, 0]) and et.encode_select(3) == bytes([5, 3])
    with pytest.raises(ValueError):
        et.encode_select(4)
    f = et.frame_from_segs([1])
    v = et.encode_job(et.FULL, et.SAMPLE | et.SAMPLE_FLG | et.FLG_DUMMY, 0xFF, f)
    assert v[1] == 0xE0


def test_status_format3_and_pages():
    st = bytes([3, 2, 1, 9, 8, 1, 4, 1, 0x70, 0x02, 0x70, 0x01, 2, 0xA1, 0xB2]) + bytes(6) + \
        bytes([4, 0x01, 0x33, 0x00])
    d = et.decode_status(st)
    assert d["format"] == 3 and d["pins_driven"] is True and d["panel_dslp"] is False
    assert d["read"] == {"cmd": 0x70, "rflags": 1, "n": 2, "data": bytes([0xA1, 0xB2])}
    assert d["ev_count"] == 4 and d["smp_flags"] == 1 and d["smp_taken"] == 0x33
    with pytest.raises(ValueError):
        et.decode_status(st[:24])
    page = bytes([0x11, 4]) + bytes([0, 0, 0x04, 0, 0x1A, 0x04, 0x01, 0, 0xC4, 0x09, 0x0A, 0x02,
                                     0, 0, 0x14, 0]) + bytes(16)
    count, ev = et.decode_page(page, 1)
    assert count == 4 and ev == [(0, 4, 0), (1050, 1, 0), (2500, 0x0A, 2), (0, 0x14, 0)]
    with pytest.raises(ValueError):
        et.decode_page(page, 2)
    lines = et.format_timeline(ev, 51, 1, et.PARTIAL)
    assert "51 taken" in lines[0] and "2500 ms" in lines[0] and "FULL" in lines[0]
    assert "first (at DRF)" in lines[1] and "P0_7=1" in lines[2]
    assert "FLG=02" in lines[3] and "last (before POF)" in lines[3] and "pass 2" in lines[4]


def test_probe_table():
    res = {(c, r): bytes([c, r]) for c in et.READ_CMDS for r, _ in et.FRAMINGS}
    res[(0x2F, et.R_NINE)] = None
    t = et.probe_table(res, 2)
    assert t[0].startswith("| cmd | name (family) | plain | dummy bit | 9-bit words |")
    assert len(t) == 2 + len(et.READ_LIST)
    assert "| `70` | REV (UC81xx) | `70 00` | `70 01` | `70 02` |" in t
    assert t[-1].endswith("| -- |") and "(SSD16xx)" in t[-1]


def test_dry_run_read_probe_sample():
    r = run("read", "--cmd", "70", "--n", "2", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert writes(r.stdout) == [bytes([4, 0, 0x70, 2])] and "result 8" in r.stdout
    r = run("read", "--cmd", "71", "--n", "1", "--dummy-bit", "--nine-bit", "--dry-run")
    assert writes(r.stdout) == [bytes([4, 3, 0x71, 1])]
    r = run("read", "--cmd", "12", "--dry-run")
    assert r.returncode == 2 and "not on the read list" in r.stderr
    r = run("probe", "--n", "2", "--dry-run")
    assert r.returncode == 0, r.stderr
    w = writes(r.stdout)
    assert w[0] == bytes([3, 0, 0xFF])                 # init: clear
    reads = w[1:]
    assert len(reads) == 6 * 3 and all(v[0] == 4 and v[3] == 2 for v in reads)
    assert {v[2] for v in reads} == et.READ_CMDS and {v[1] for v in reads} == {0, 1, 2}
    assert "refuse" not in r.stdout and "| `2E` | user ID (SSD16xx) | -- | -- | -- |" in r.stdout
    r = run("probe", "--no-init", "--dry-run")
    assert r.returncode == 1 and "frame --clear" in r.stderr
    r = run("frame", "--segs", "41", "--partial", "--sample-flg", "--dry-run")
    assert writes(r.stdout)[0][1] == et.SAMPLE | et.SAMPLE_FLG and "select pages" in r.stdout
    r = run("toggle", "--seg", "41", "--no-reset", "--sample", "--cycles", "1", "--dry-run")
    w = writes(r.stdout)
    assert len(w) == 3 and all(v[1] & et.SAMPLE for v in w)
    assert r.stdout.count("select pages") == 3
    r = run("frame", "--clear", "--flg-dummy", "--dry-run")
    assert writes(r.stdout) == [bytes([3, 0xE0, 0xFF])]


def test_dry_run_models_read_gates(capsys):
    import asyncio
    dev = et.DryRun()
    f = et.frame_from_segs([1])
    asyncio.run(dev.read(0x70, 1, 0))                                   # before any job
    asyncio.run(dev.write_job(et.encode_job(et.FULL, et.RELEASE, 0xFF, f)))
    asyncio.run(dev.read(0x70, 1, 0))                                   # pins released
    asyncio.run(dev.write_job(et.encode_job(et.FULL, et.DEEP_SLEEP, 0xFF, f)))
    asyncio.run(dev.read(0x70, 1, 0))                                   # deep sleep
    asyncio.run(dev.write_job(et.encode_job(et.CLEAR)))
    asyncio.run(dev.read(0x70, 1, 0))                                   # allowed
    out = capsys.readouterr().out
    assert out.count("result 8") == 2 and out.count("result 7") == 1
