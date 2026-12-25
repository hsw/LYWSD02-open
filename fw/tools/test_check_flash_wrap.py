#!/usr/bin/env python3
"""Tests of check_flash_wrap.py on a made-up image: a small ELF file for the stored addresses,
and the text that nm, objdump and the linker map would have.

    python3 -I fw/tools/test_check_flash_wrap.py
"""
import contextlib
import importlib.util
import io
import pathlib
import struct
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "check_flash_wrap", pathlib.Path(__file__).resolve().with_name("check_flash_wrap.py"))
cfw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cfw)

TABLE = 0x07FC2000                      # the one section with contents: a jump table
ENTRIES = """
enum other { a_pos, b_pos };
/* { app_pos, */
enum table_pos
{
    app_pos=0,  // first, of two
    att_pos,
#ifdef OPTION
    option_pos,
#endif
    last_pos,
};
"""


def make_elf(words):
    """ELF32 file with one loaded section."""
    names = b"\0jump_table\0.shstrtab\0"
    blob = bytearray(0x34) + struct.pack(f"<{len(words)}I", *words) + names + bytes(-len(names) % 4)
    sections = [(0,) * 10, (1, 1, 2, TABLE, 0x34, 4 * len(words), 0, 0, 4, 0),
                (12, 3, 0, 0, 0x34 + 4 * len(words), len(names), 0, 0, 1, 0)]
    shoff = len(blob)
    for s in sections:
        blob += struct.pack("<10I", *s)
    blob[:16] = b"\x7fELF\x01\x01\x01" + bytes(9)
    struct.pack_into("<I", blob, 0x20, shoff)
    struct.pack_into("<HHH", blob, 0x2E, 40, len(sections), len(sections) - 1)
    return bytes(blob)


class WrapTest(unittest.TestCase):
    """A good image; a test changes one thing. `erase` is a driver function that may be missing;
    every image needs `img`, called by `task`, and `att` of the ROM, which `table` points to."""

    def setUp(self):
        self.symbols = {"erase": 0x07FC1000, "__wrap_erase": 0x07FC1100, "app": 0x07FC1200,
                        "att": 0x07F11000, "__wrap_att": 0x07FC1300, "img": 0x07FC1400,
                        "__wrap_img": 0x07FC1500, "task": 0x07FC1600, "table": TABLE}
        self.objects = {"erase": "spi_flash.o", "__wrap_erase": "flash_fw.o", "app": "app.o",
                        "__wrap_att": "att_filter.o", "img": "suotar.o", "__wrap_img": "guard.o",
                        "task": "task.o"}
        self.calls = [("app", "__wrap_erase"), ("__wrap_erase", "erase"), ("__wrap_att", "att"),
                      ("task", "__wrap_img"), ("__wrap_img", "img")]
        self.table = ["app", "__wrap_att"]
        self.table_size = 8             # of the symbol; the section may go on behind it
        self.entries = ENTRIES
        self.args = ["erase", "--", "img:task", "att:table:att_pos"]
        self.addCleanup(setattr, cfw, "run", cfw.run)
        cfw.run = self.tool

    def tool(self, cmd):
        if "-n" in cmd:
            size = {"att": "", "table": f"{self.table_size:08x} "}
            return "".join(f"{a:08x} {size.get(n, '00000010 ')}{'A' if n == 'att' else 'T'} {n}\n"
                           for n, a in sorted(self.symbols.items(), key=lambda s: s[1]))
        self.assertIn("-d", cmd)
        out = ""
        for name, at in self.symbols.items():
            if name in ("att", "table"):    # in the ROM; no code
                continue
            out += f"\n{at:08x} <{name}>:\n"
            for caller, target in self.calls:
                if caller == name:
                    out += f" {at + 4:7x}:\tf000 f800 \tbl\t{self.symbols[target]:x} <{target}>\n"
        return out

    def check(self):
        """Exit status, stdout, stderr."""
        with tempfile.TemporaryDirectory() as tmp:
            elf, map_ = pathlib.Path(tmp) / "t.elf", pathlib.Path(tmp) / "t.map"
            header = pathlib.Path(tmp) / "entries.h"
            header.write_text(self.entries)
            elf.write_bytes(make_elf([self.symbols[n] | 1 for n in self.table]))
            map_.write_text("".join(f" .text.{n}\n                0x{self.symbols[n]:016x}       0x10 {o}\n"
                                    for n, o in self.objects.items() if n in self.symbols))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cfw.main(["--map", str(map_), "--entries", str(header), str(elf), *self.args])
        return rc, out.getvalue(), err.getvalue()

    def assertViolation(self, *texts):
        """Exactly one violation per text, each containing it, in this order."""
        rc, out, err = self.check()
        self.assertEqual(rc, 1)
        self.assertNotIn("check: OK", out)
        lines = err.splitlines()
        self.assertEqual((lines[0], len(lines) - 1), ("FLASH WRAP CHECK FAILED:", len(texts)), err)
        for text, line in zip(texts, lines[1:]):
            self.assertIn(text, line)

    def assertGood(self):
        rc, out, err = self.check()
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.endswith("\nflash wrap check: OK\n"), out)

    def remove(self, name):
        del self.symbols[name]
        self.calls = [c for c in self.calls if name not in c]
        self.table = [n for n in self.table if n != name]

    def test_good(self):
        self.assertGood()

    def test_driver_function_not_linked(self):
        self.remove("erase")
        self.assertGood()

    def test_direct_call(self):
        self.calls.append(("app", "erase"))
        self.assertViolation("erase: direct branch from app at 0x07fc1204")

    def test_stored_address(self):
        self.table.append("att")
        self.assertViolation("att: address stored in jump_table at 0x07fc2008")

    def test_wrapper_missing(self):
        self.remove("__wrap_erase")
        self.assertViolation("erase: real function linked but __wrap_erase missing")

    # functions after --
    def test_needed_function_missing(self):
        self.remove("att")
        self.assertViolation("att: not linked")

    def test_needed_wrapper_missing(self):
        self.remove("__wrap_att")
        self.assertViolation("att: real function linked but __wrap_att missing")

    def test_needed_both_missing(self):
        self.remove("att")
        self.remove("__wrap_att")
        self.assertViolation("att: not linked")

    def test_wrapper_not_called(self):
        self.calls.remove(("task", "__wrap_img"))
        self.assertViolation("img: task does not use __wrap_img")

    def test_wrapper_called_by_another(self):
        self.calls[self.calls.index(("task", "__wrap_img"))] = ("app", "__wrap_img")
        self.assertViolation("img: task does not use __wrap_img")

    def test_wrapper_not_in_the_table(self):
        self.table = ["app", "app"]
        self.assertViolation("att: entry att_pos of table does not hold __wrap_att")
        self.args[-1] = "att:table"
        self.assertViolation("att: table does not use __wrap_att")

    def test_wrapper_in_another_entry(self):
        self.table.reverse()
        self.assertViolation("att: entry att_pos of table does not hold __wrap_att")
        self.args[-1] = "att:table"
        self.assertGood()

    def test_wrapper_stored_behind_the_table(self):
        self.table = ["app", "app", "__wrap_att"]
        self.entries = ENTRIES.replace("app_pos=0,", "app_pos=0, more_pos,")
        self.assertViolation("att: entry att_pos of table does not hold __wrap_att")
        self.args[-1] = "att:table"
        self.assertViolation("att: table does not use __wrap_att")

    def test_entry_without_a_certain_number(self):
        for name, entries in (("last_pos", ENTRIES), ("no_pos", ENTRIES),
                              ("att_pos", ENTRIES.replace("app_pos=0", "app_pos=1")),
                              ("att_pos", ENTRIES.replace("att_pos,", "att_pos = 2,"))):
            self.args[-1], self.entries = f"att:table:{name}", entries
            with self.subTest(name), self.assertRaisesRegex(SystemExit, f"the number of {name}"):
                self.check()

    def test_user_missing(self):
        self.remove("task")
        self.remove("table")
        self.table = ["app", "__wrap_att"]
        self.assertViolation("img: task does not use", "att: entry att_pos of table does not hold")

    def test_nothing_needed(self):
        for args, rc in ((["erase", "att"], 0), (["erase", "att", "--"], 2),
                         (["erase", "--", "att"], 2)):
            self.args = args
            with self.subTest(args), contextlib.redirect_stderr(io.StringIO()):
                if rc:
                    self.assertRaises(SystemExit, self.check)
                else:
                    self.assertGood()


if __name__ == "__main__":
    log = io.StringIO()
    result = unittest.TextTestRunner(stream=log).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(WrapTest))
    if not result.wasSuccessful():
        sys.exit(log.getvalue())
    print(f"flash wrap check: {result.testsRun} self-tests passed")
