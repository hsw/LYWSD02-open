#!/usr/bin/env python3
"""Tests of rom_symbols.py on a made-up symbol table.

    python3 -I fw/tools/test_rom_symbols.py
"""
import pathlib
import subprocess
import sys
import tempfile
import unittest

TOOL = pathlib.Path(__file__).resolve().with_name("rom_symbols.py")
FUNC = ".global {0}\n.type {0}, %function\n.set {0}, {1}\n"


class RomSymbols(unittest.TestCase):
    def run_tool(self, text):
        with tempfile.TemporaryDirectory() as d:
            src, out = pathlib.Path(d, "in.lds"), pathlib.Path(d, "out.s")
            src.write_text(text)
            p = subprocess.run([sys.executable, "-I", TOOL, src, out], text=True, capture_output=True)
            return p.returncode, out.read_text() if out.exists() else None

    def test_functions_only(self):
        rc, out = self.run_tool("""/* 0x07f00001 N comment */
one = 0x07f00101;
  two=0x07F1BBB1 ;
/*dropped = 0x07f00201;*/
/* dropped too:
also = 0x07f00301;
*/
table = 0x07f00400;
ram = 0x07fc0001;
behind = 0x07f20001;
__ARM_common_switch8 = 0x07f00501;
""")
        self.assertEqual(rc, 0)
        self.assertEqual(out, ".syntax unified\n" + FUNC.format("one", "0x07f00101")
                         + FUNC.format("two", "0x07f1bbb1"))

    def test_nothing_found(self):
        self.assertEqual(self.run_tool("table = 0x07f00400;\n"), (1, None))


if __name__ == "__main__":
    unittest.main()
