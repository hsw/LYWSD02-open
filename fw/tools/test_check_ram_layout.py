#!/usr/bin/env python3
"""Tests of check_ram_layout.py on small made-up ELF files (run by `make`, before the check).

    python3 -I fw/tools/test_check_ram_layout.py
"""
import contextlib
import importlib.util
import io
import pathlib
import struct
import sys
import tempfile
import unittest

_spec = importlib.util.spec_from_file_location(
    "check_ram_layout", pathlib.Path(__file__).resolve().with_name("check_ram_layout.py"))
crl = importlib.util.module_from_spec(_spec)
sys.dont_write_bytecode = True
_spec.loader.exec_module(crl)

STACK_SIZE = 0x600
PROGBITS, SYMTAB, STRTAB, NOBITS = 1, 2, 3, 8


def make_elf(sections, symbols, load):
    """ELF32 file with the given sections (name, address, size or bytes) and absolute symbols.
    One segment loads the section .data, to the address `load`."""
    names, blob = b"\0", bytearray(0x34)
    rows = [(0,) * 10]

    def add(name, typ, flags, addr, content, link=0):
        nonlocal names
        data = b"" if isinstance(content, int) else content
        rows.append((len(names), typ, flags, addr, len(blob),
                     content if isinstance(content, int) else len(content), link, 0, 4, 0))
        names += name.encode() + b"\0"
        blob.extend(data + bytes(-len(data) % 4))

    for name, addr, content in sections:
        add(name, NOBITS if isinstance(content, int) else PROGBITS, crl.SHF_ALLOC, addr, content)
    strtab, symtab = b"\0", bytes(16)
    for name, value in symbols.items():
        symtab += struct.pack("<IIIBBH", len(strtab), value, 0, 0x10, 0, 0xFFF1)
        strtab += name.encode() + b"\0"
    add(".symtab", SYMTAB, 0, 0, symtab, link=len(rows) + 1)
    add(".strtab", STRTAB, 0, 0, strtab)
    names += b".shstrtab\0"
    rows.append((len(names) - 10, STRTAB, 0, 0, len(blob), len(names), 0, 0, 1, 0))
    blob.extend(names + bytes(-len(names) % 4))
    phoff = len(blob)
    for name, typ, _flags, addr, off, size, *_ in rows:
        if names[name:].startswith(b".data\0"):
            blob.extend(struct.pack("<8I", crl.PT_LOAD, off, addr, load, size, size, 6, 4))
    shoff = len(blob)
    for r in rows:
        blob.extend(struct.pack("<10I", *r))
    blob[:16] = b"\x7fELF\x01\x01\x01" + bytes(9)
    struct.pack_into("<HHIIIIIHHHHHH", blob, 16, 2, 40, 1, 0, phoff, shoff, 0, 0x34, 32, 1, 40,
                     len(rows), len(rows) - 1)
    return bytes(blob)


class Layout:
    """A good layout; a test changes one thing."""

    def __init__(self):
        self.data = (0x07FCD000, 0x07FCD400)
        self.data_source = None     # where .data is, as in the image
        self.bss = (0x07FCD400, 0x07FCD700)
        self.heap_limit = 0x07FCDB00
        self.uninit = (0x07FD3FE8, 0x07FD3FFC)
        self.stack = (0x07FD39E8, 0x07FD3FE8)
        self.ret_data = (0x07FD41EC, 0x07FD4B00)
        self.vector0 = None         # __StackTop
        self.unit = 4               # bytes per length unit in the tables
        self.zero = None            # .bss and RET_DATA
        self.after_table = {}       # bytes behind the entries of "zero" or "copy"
        self.moved_symbols = {}     # __zero_table_end__ and so on, if not the bounds of the section
        self.handlers = (0x2004, 0x4671, 0x2004, 0x4671)    # HardFault_Handler, NMI_Handler
        self.sections = []

    def build(self):
        length = lambda area: (area[1] - area[0]) // self.unit
        vector0 = self.stack[1] if self.vector0 is None else self.vector0
        zero = self.zero or [(a[0], length(a)) for a in (self.bss, self.ret_data)]
        source = self.data_source or self.data[0]
        copy = [(source, self.data[0], length(self.data))]
        words = lambda table, name: (b"".join(struct.pack(f"<{len(e)}I", *e) for e in table)
                                     + self.after_table.get(name, b""))
        sections = [("ER_IROM1", 0x07FC0000, struct.pack("<I", vector0) + bytes(0xBC)),
                    ("ER_IROM3", 0x07FC0510, struct.pack("<4H", *self.handlers)),
                    (".copy.table", 0x07FCCF00, words(copy, "copy")),
                    (".zero.table", 0x07FCCF40, words(zero, "zero")),
                    (".data", self.data[0], bytes(self.data[1] - self.data[0])),
                    (".bss", self.bss[0], self.bss[1] - self.bss[0]),
                    ("ER_NZI", self.bss[1], self.heap_limit - self.bss[1]),
                    (".stack_dummy", self.stack[0], self.stack[1] - self.stack[0]),
                    ("RET_DATA_UNINIT", self.uninit[0], self.uninit[1] - self.uninit[0]),
                    ("RET_DATA", self.ret_data[0], self.ret_data[1] - self.ret_data[0])]
        symbols = {"__StackLimit": self.stack[0], "__StackTop": self.stack[1],
                   "__HeapLimit": self.heap_limit, "__etext": source,
                   "__code_area_end__": self.data[1],
                   "HardFault_Handler": 0x07FC0511, "NMI_Handler": 0x07FC0515}
        for name, area in (("data", self.data), ("bss", self.bss), ("ret_data", self.ret_data),
                           ("retention_mem_area_uninit", self.uninit)):
            symbols[f"__{name}_start__"], symbols[f"__{name}_end__"] = area
        for name, addr, content in sections[2:4]:
            name = name[1:].replace(".", "_")
            symbols[f"__{name}_start__"], symbols[f"__{name}_end__"] = addr, addr + len(content)
        symbols.update(self.moved_symbols)
        return make_elf(sections + self.sections, symbols, self.data[0])


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.l = Layout()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / "test.elf"

    def check(self):
        self.path.write_bytes(self.l.build())
        return crl.check(crl.Elf(self.path), STACK_SIZE)

    def assertViolation(self, *texts):
        """Exactly one violation per text, each containing it."""
        bad = self.check()
        self.assertEqual(len(bad), len(texts), bad)
        for text in texts:
            self.assertTrue(any(text in b for b in bad), (text, bad))

    def test_good(self):
        self.assertEqual(self.check(), [])

    def test_larger_stack(self):
        self.l.stack = (self.l.stack[0] - 0x100, self.l.stack[1])
        self.assertEqual(self.check(), [])

    # stack
    def test_zero_stack(self):
        self.l.stack = (self.l.stack[1], self.l.stack[1])
        self.assertViolation("has 0 bytes")

    def test_small_stack(self):
        self.l.stack = (self.l.stack[0] + 4, self.l.stack[1])
        self.assertViolation("has 1532 bytes")

    def test_unaligned_stack(self):
        self.l.stack = (self.l.stack[0] - 4, self.l.stack[1] - 4)
        self.assertViolation("not 8-byte aligned")

    def test_vector_table(self):
        self.l.vector0 = self.l.stack[0]
        self.assertViolation("the vector table starts with 0x07FD39E8")

    def test_stack_symbols(self):
        """The symbols and the vector table agree with each other, not with the section."""
        self.l.vector0 = 0x07FD9000
        self.l.moved_symbols = {"__StackLimit": 0x07FD9000 - STACK_SIZE, "__StackTop": 0x07FD9000}
        self.assertViolation("the symbols of the stack say [0x07FD8A00, 0x07FD9000)")

    def test_stack_in_heap(self):
        self.l.heap_limit = self.l.stack[0] + 0x100
        self.assertViolation(".stack_dummy [0x07FD39E8, 0x07FD3FE8) overlaps ER_NZI",
                             "starts below __HeapLimit")

    # start-up tables
    def test_byte_lengths(self):
        self.l.unit = 1
        self.assertViolation("zero table is", "copy table is")

    def test_zero_table_too_short(self):
        bss, ret = self.l.bss, self.l.ret_data
        self.l.zero = [(bss[0], (bss[1] - bss[0]) // 4 - 1), (ret[0], (ret[1] - ret[0]) // 4)]
        self.assertViolation("zero table is")

    def test_zero_table_entry_missing(self):
        self.l.zero = [(self.l.bss[0], (self.l.bss[1] - self.l.bss[0]) // 4)]
        self.assertViolation("zero table is")

    def test_zero_table_clears_uninit(self):
        bss, ret, un = self.l.bss, self.l.ret_data, self.l.uninit
        self.l.zero = [(bss[0], (bss[1] - bss[0]) // 4), (un[0], (ret[1] - un[0]) // 4)]
        self.assertViolation("zero table is", "zero table entry")

    def test_area_symbols(self):
        """A symbol of the linker script and the table made from it, both off by a word."""
        for name, section in (("bss", ".bss"), ("ret_data", "RET_DATA")):
            areas = {n: getattr(self.l, n) for n in ("bss", "ret_data")}
            lo, hi = areas[name]
            areas[name] = lo, hi - 4
            self.l.moved_symbols = {f"__{name}_end__": hi - 4}
            self.l.zero = [(lo, (hi - lo) // 4) for lo, hi in areas.values()]
            with self.subTest(name):
                self.assertViolation(f"the symbols of {name} say", "zero table is")
        self.l.zero, self.l.moved_symbols = None, {"__data_end__": self.l.data[1] - 4}
        self.assertViolation("the symbols of data say")

    def test_copy_source(self):
        """__etext and the table made from it, both off by a word."""
        self.l.data_source = self.l.data[0] + 4
        self.assertViolation("__etext is 0x07FCD004, the image has .data at 0x07FCD000",
                             "copy table is")
        self.l.moved_symbols = {"__etext": self.l.data[0]}
        self.assertViolation("copy table is")

    def test_table_symbols(self):
        """The start-up code reads less than the table, or more."""
        for name, addr in (("zero_table_end", 0x07FCCF48), ("zero_table_start", 0x07FCCF48),
                           ("zero_table_end", 0x07FCCF58), ("copy_table_end", 0x07FCCF00),
                           ("copy_table_start", 0x07FCCEF4)):
            self.l.moved_symbols = {f"__{name}__": addr}
            with self.subTest(name, addr=hex(addr)):
                self.assertViolation(f"the start-up code reads the {name[:4]} table from")

    def test_table_size(self):
        """Bytes behind the last entry: the start-up code would take them for one more."""
        for name, entry in (("zero", 8), ("copy", 12)):
            for n in (3, 4, entry - 1):
                self.l.after_table = {name: bytes(n)}
                with self.subTest(name, n=n):
                    self.assertViolation(f"not a multiple of {entry}")

    # uninit area
    def test_uninit_in_bootloader_ram(self):
        self.l.uninit = (0x07FD41D8, 0x07FD41EC)
        self.assertViolation("secondary bootloader RAM")

    def test_uninit_across_bootloader_ram(self):
        self.l.uninit = (self.l.uninit[0], 0x07FD4004)
        self.assertViolation("secondary bootloader RAM")

    def test_uninit_in_stack(self):
        self.l.uninit = (self.l.stack[1] - 8, self.l.stack[1] + 12)
        self.assertViolation("RET_DATA_UNINIT [0x07FD3FE0, 0x07FD3FF4) overlaps .stack_dummy",
                             "overlaps the stack")

    def test_uninit_empty(self):
        self.l.uninit = (self.l.uninit[0], self.l.uninit[0])
        self.assertViolation("is empty")

    def test_uninit_below_heap(self):
        self.l.uninit = (self.l.bss[1], self.l.bss[1] + 20)
        self.assertViolation("overlaps", "below __HeapLimit")

    # areas
    def test_outside_ram(self):
        self.l.sections = [("RET_HEAP", 0x07FD7F00, 0x200)]
        self.assertViolation("RET_HEAP [0x07FD7F00, 0x07FD8100) is not inside the RAM")

    def test_contents_above_the_image(self):
        self.l.sections = [("patch", 0x07FD5000, bytes(8))]
        self.assertViolation("patch at 0x07FD5000 has contents above __code_area_end__")

    # fault handlers
    def test_handler_with_prologue(self):
        self.l.handlers = (0x2004, 0x4671, 0xB510, 0x2004)      # push {r4, lr}
        self.assertViolation("NMI_Handler starts with 0xB510")

    # command line
    def run_main(self):
        self.path.write_bytes(self.l.build())
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = crl.main(["--stack-size", hex(STACK_SIZE), str(self.path)])
        return rc, out.getvalue(), err.getvalue()

    def test_main_ok(self):
        rc, out, err = self.run_main()
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("\nram layout check: OK\n", out)

    def test_main_violation(self):
        self.l.stack = (self.l.stack[1], self.l.stack[1])
        rc, out, err = self.run_main()
        self.assertEqual(rc, 1)
        self.assertNotIn("check: OK", out)
        self.assertIn("RAM LAYOUT VIOLATION: ", err)


if __name__ == "__main__":
    log = io.StringIO()
    result = unittest.TextTestRunner(stream=log).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(CheckTest))
    if not result.wasSuccessful():
        sys.exit(log.getvalue())
    print(f"ram layout check: {result.testsRun} self-tests passed")
