#!/usr/bin/env python3
"""Tests of fix_image_header.py (run by `make`, before the tool).

    python3 -I fw/tools/test_fix_image_header.py
"""
import contextlib
import importlib.util
import io
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "fix_image_header", pathlib.Path(__file__).resolve().with_name("fix_image_header.py"))
fih = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fih)

CODE = bytes(range(256))
NOW = 0x69012345        # the time at which the tool runs


def image(stamp=NOW, **changed):
    """A good image; b33=0 sets header byte 33 to 0."""
    header = bytearray(b"pQ\xaa\xff" + bytes(24) + stamp.to_bytes(4, "little") + b"\0" + b"\xff" * 31)
    for name, value in changed.items():
        header[int(name[1:])] = value
    return bytes(header) + CODE


class HeaderTest(unittest.TestCase):
    def run_main(self, content, now=NOW):
        """Exit status, stderr and the file afterwards."""
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "test.img"
            path.write_bytes(content)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                    mock.patch("time.time", return_value=now + 0.9):
                rc = fih.main(["fix_image_header.py", str(path)])
            self.assertEqual(rc == 0, out.getvalue() == "image header check: OK\n")
            return rc, err.getvalue(), path.read_bytes()

    def test_good_header_unchanged(self):
        self.assertEqual(self.run_main(image()), (0, "", image()))

    def test_time_stamp(self):
        """Another second, another time stamp; nothing else changes."""
        for now in (NOW + 1, NOW + 59):
            self.assertEqual(self.run_main(image(), now), (0, "", image(stamp=now)))

    def test_pad_byte_of_new_mkimage(self):
        self.assertEqual(len(fih.check(image(b33=0))), 1)
        self.assertEqual(self.run_main(image(b33=0)), (0, "", image()))

    def test_encrypted_image(self):
        for flag, pad in ((1, 0), (1, 7), (0xFF, 0xFF)):
            bad = image(stamp=0, b32=flag, b33=pad)
            with self.subTest(flag=flag, pad=pad):
                rc, err, after = self.run_main(bad)
                self.assertEqual((rc, after), (1, bad))
                self.assertIn("encrypted", err)

    def test_every_mark_byte(self):
        for i in fih.MARKS:
            bad = image(**{f"b{i}": 0xFE})
            with self.subTest(byte=i):
                rc, err, after = self.run_main(bad)
                self.assertEqual((rc, after), (1, bad))
                self.assertIn(f"header byte {i} is 0xFE", err)

    def test_only_byte_33_is_repaired(self):
        rc, err, _ = self.run_main(image(b33=0, b34=0))
        self.assertEqual(rc, 1)
        self.assertIn("header byte 34 is 0x00", err)

    def test_bytes_before_the_time_stamp_are_free(self):
        self.assertEqual(self.run_main(image(b27=0x12)), (0, "", image(b27=0x12)))

    def test_multiple_of_a_sector(self):
        for n in (1, 2, 14):
            for delta, rc in ((-1, 0), (0, 1), (1, 0), (4, 0)):
                img = image().ljust(n * 4096 + delta, b"\0")
                with self.subTest(length=len(img)):
                    got, err, after = self.run_main(img)
                    self.assertEqual((got, after), (rc, img))
                    self.assertEqual("a multiple of 4096" in err, rc == 1)

    def test_not_an_image(self):
        for content in (b"", image()[:64], b"xx" + image()[2:]):
            with self.subTest(length=len(content)):
                rc, _, after = self.run_main(content)
                self.assertEqual((rc, after), (1, content))


if __name__ == "__main__":
    log = io.StringIO()
    result = unittest.TextTestRunner(stream=log).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(HeaderTest))
    if not result.wasSuccessful():
        sys.exit(log.getvalue())
    print(f"image header check: {result.testsRun} self-tests passed")
