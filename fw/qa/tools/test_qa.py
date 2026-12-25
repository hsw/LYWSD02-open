#!/usr/bin/env python3
"""Tests of the QA tooling itself: a tool that is missing or breaks off must fail `check`.

  python3 -I fw/qa/tools/test_qa.py        (stdlib, make; no SDK, none of the analysers)
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

QA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QA_PY = os.path.join(QA, "tools", "qa.py")
ENV = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}


def run(cmd, env=None):
    p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
                       env=env or ENV)
    return p.returncode, p.stdout


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = os.path.realpath(d.name)

    def path(self, name, text=None, mode=0o644):
        p = os.path.join(self.dir, name)
        if text is not None:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(text)
            os.chmod(p, mode)
        return p

    def stub(self, name, body):
        return self.path(name, "#!/bin/sh\n" + body, 0o755)

    def ccdb(self, name="ccdb.json"):
        return self.path(name, json.dumps(
            [{"directory": self.dir, "file": "/x/fw/app/a.c", "arguments": ["gcc", "-c", "/x/fw/app/a.c"]}]))

    def qa(self, *args):
        return run([sys.executable, "-I", QA_PY, *args])


class Check(Base):
    def check(self, *files):
        return self.qa("check", self.path("baseline.txt", "# why\ntidy|a.c|r|known\ncbmc|x\n"), *files)

    def test_known_and_clean(self):
        rc, out = self.check(self.path("tidy.findings", "tidy|a.c|r|known\n"), self.path("fuzz.findings", ""))
        self.assertEqual(rc, 0, out)
        self.assertIn("0 new, 0 no longer reported, 0 not run", out)   # cbmc was not asked for

    def test_new(self):
        rc, out = self.check(self.path("tidy.findings", "tidy|b.c|r|other\n"))
        self.assertEqual(rc, 1)
        self.assertIn("NEW  tidy|b.c|r|other", out)
        self.assertIn("GONE tidy|a.c|r|known", out)

    def test_no_longer_reported_is_no_failure(self):
        rc, out = self.check(self.path("tidy.findings", ""))
        self.assertEqual(rc, 0, out)
        self.assertIn("GONE tidy|a.c|r|known", out)

    def test_missing_file(self):
        rc, out = self.check(self.path("fuzz.findings", ""), self.path("tidy.findings"))
        self.assertEqual(rc, 1)
        self.assertIn("NOT RUN tidy", out)

    def test_nothing_to_compare(self):
        self.assertEqual(self.check()[0], 1)


class Findings(Base):
    def findings(self, tool, log, *extra):
        out = self.path(tool + ".findings")
        rc, text = self.qa("findings", tool, log, out, *extra)
        self.assertEqual(rc, 0, text)
        with open(out) as f:
            return f.read().splitlines()

    def test_missing_log(self):
        for tool in ("tidy", "analyzer", "cppcheck", "flawfinder", "semgrep", "cbmc", "fuzz"):
            self.assertEqual(len(self.findings(tool, self.path("none.log"))), 1, tool)

    def test_gcc_format(self):
        log = self.path("a.log", """### /work/fw/app/a.c
/work/fw/app/a.c:12:3: warning: use of 7 bytes after 'free' [CWE-416] [-Wanalyzer-use-after-free]
/work/fw/app/a.c:12:3: note: here
/work/sdk/dialog-6.0.24/sdk/x.h:1:1: warning: theirs [some-check]
/work/fw/app/b.h:3:9: error: unknown type name 'x' [clang-diagnostic-error]
### /work/fw/app/c.c
cc1: warning: analysis bailed out early (7 enodes) [-Wanalyzer-too-complex]
/work/sdk/dialog-6.0.24/sdk/x.h:1:1: warning: terminating analysis [-Wanalyzer-too-complex]
""")
        self.assertEqual(self.findings("tidy", log), [
            "tidy|app/a.c|-Wanalyzer-use-after-free|use of N bytes after 'free' [CWE-N]",
            "tidy|app/b.h|clang-diagnostic-error|unknown type name 'x'",
            "tidy|app/c.c|-Wanalyzer-too-complex|not analysed completely"])

    def test_cppcheck_format(self):
        log = self.path("c.log", """/work/fw/app/a.c|7|error|arrayIndexOutOfBounds|Array 'a[4]' accessed at 7
/opt/sdk/sdk/include/x.h|9|error|nullPointer|theirs
/opt/sdk/sdk/include/x.h|9|error|preprocessorErrorDirective|#error Unknown compiler
/work/fw/app/b.c|9|error|unknownMacro|There is an unknown macro here
""")
        got = self.findings("cppcheck", log)
        self.assertEqual(got, [
            "cppcheck|app/a.c|arrayIndexOutOfBounds|Array 'a[N]' accessed at N",
            "cppcheck|app/b.c|unknownMacro|There is an unknown macro here",
            "cppcheck|x.h|preprocessorErrorDirective|#error Unknown compiler"])

    def test_flawfinder_format(self):
        log = self.path("f.log", "/work/fw/app/a.c:10:5:  [2] (buffer) memcpy:Does not check 3 things.\n")
        self.assertEqual(self.findings("flawfinder", log), ["flawfinder|app/a.c|buffer/memcpy|L2 Does not check N things."])

    def test_semgrep_format(self):
        def res(**kw):
            d = {"results": [], "errors": [], "paths": {"scanned": ["/x/fw/app/a.c"]}, **kw}
            return self.findings("semgrep", self.path("s.json", json.dumps(d)), self.path("none"), "/x/fw/app/a.c")
        self.assertEqual(res(), [])
        self.assertEqual(res(results=[{"path": "/x/fw/app/a.c", "check_id": "rules.flash-erase"}]),
                         ["semgrep|app/a.c|flash-erase"])
        self.assertEqual(res(errors=[{"type": "Timeout", "path": "/x/fw/app/a.c"}, {"type": ["Other", []]}]),
                         ["semgrep|-|not checked fully: Other", "semgrep|app/a.c|not checked fully: Timeout"])
        src = self.path("fw/app/b.c", 'static int x __SECTION_ZERO("r");\n#if A\nint f(void) { bad }\n')

        def partial(*spans):
            return res(errors=[{"path": src, "type": ["PartialParsing", [
                {"path": src, "start": {"line": a, "col": 1}, "end": {"line": b, "col": c}} for a, b, c in spans]]}])
        self.assertEqual(partial((1, 1, 20), (2, 3, 1)), [])          # a variable, an #if line
        self.assertEqual(partial((1, 1, 20), (2, 3, 9)), ["semgrep|app/b.c|not parsed|int f(void) { bad }"])
        for line in ('#define F() erase()', '__SECTION_ZERO("r") void f(void) { erase(); }',
                     'static int x __SECTION_ZERO("r") = erase();'):
            self.path("fw/app/b.c", line + "\n")
            self.assertEqual(len(partial((1, 1, 9))), 1, line)
        self.assertEqual(res(paths={"scanned": []}), ["semgrep|app/a.c|not scanned"])
        for text in ("", "{}"):
            self.assertEqual(len(self.findings("semgrep", self.path("s.json", text))), 1)

    def test_crash_files_and_extra_log(self):
        self.path("crashes/eink/crash-1", "x")
        log = self.path("fuzz.log", "eink exit 0\nFINDING bthome stopped early\n")
        self.assertEqual(self.findings("fuzz", self.path("crashes"), log),
                         ["fuzz|bthome stopped early", "fuzz|eink|crash"])


class Ccdb(Base):
    """`ccdb` on a small makefile in place of the firmware's."""

    def ccdb_of(self, recipe, *expected):
        self.path("fw/Makefile", "all:\n" + recipe)
        return self.qa("ccdb", self.path("fw"), self.path("out"), "/sdk", *map(self.path, expected))

    def test_ccdb(self):
        line = f"\tgcc -DX -MMD -o a.o -c {self.path('fw/app/a.c')}\n"
        self.assertEqual(self.ccdb_of(line, "fw/app/a.c")[0], 0)
        with open(self.path("out/compile_commands.json")) as f:
            self.assertEqual([e["arguments"][:2] for e in json.load(f)], [["gcc", "-DX"]])
        rc, out = self.ccdb_of(line, "fw/app/a.c", "fw/app/b.c")
        self.assertEqual(rc, 1)
        self.assertIn("app/b.c", out)
        # a command of several lines with "gcc" in a path and " -c " is no compile line
        other = "\tpython3 /gcc14/check.py -c x \\\n\t  y\n"
        self.assertEqual(self.ccdb_of(other + line, "fw/app/a.c")[0], 0)
        self.assertEqual(self.ccdb_of("\techo nothing\n")[0], 1)
        self.assertEqual(self.ccdb_of("nonsense\n")[0], 1)


class CppcheckDb(Base):
    def db(self, *files):
        inc = os.path.dirname(self.path("inc/first.h", ""))
        self.path("inc/second.h", "")
        ccdb = self.path("in.json", json.dumps([{"directory": self.dir, "file": f"/x/fw/app/{n}.c", "arguments": [
            "gcc", "-DX", f"-I{inc}", *(a for i in incs for a in ("-include", i)), "-c", f"/x/fw/app/{n}.c"]}
            for n, incs in enumerate(files)]))
        return self.qa("cppcheck-db", ccdb, self.path("out"))

    def test_forced_includes(self):
        both = ["first.h", "second.h"]
        rc, out = self.db(both, both)
        self.assertEqual(rc, 0, out)
        with open(self.path("out.h")) as f:            # in the order of the build
            self.assertEqual(f.read(), "".join(f'#include "{self.path("inc/" + n)}"\n' for n in both))
        with open(self.path("out.json")) as f:
            self.assertEqual([e["arguments"] for e in json.load(f)], [
                ["gcc", "-DX", f"-I{self.path('inc')}", "-c", f"/x/fw/app/{n}.c"] for n in (0, 1)])

    def test_missing_or_different(self):
        self.assertEqual(self.db(["first.h", "third.h"])[0], 1)
        self.assertEqual(self.db(["first.h"], ["second.h"])[0], 1)
        self.assertEqual(self.db(["first.h"], [])[0], 1)
        self.assertEqual(self.db([], ["first.h"])[0], 1)


# Tools that do their work: the output of a run without findings
CLEAN = {"semgrep": f"""echo '{{"results": [], "errors": [], "paths": {{"scanned": ["x"'
                        find {os.path.dirname(QA)} -name '*.[ch]' | sed 's/.*/,"&"/'; echo ']}}}}'""",
         "cbmc": "echo VERIFICATION SUCCESSFUL"}
VARS = {"flawfinder": "FLAWFINDER", "semgrep": "SEMGREP", "cbmc": "CBMC", "cppcheck": "CPPCHECK",
        "tidy": "CLANG_TIDY", "analyzer": "ARM_GCC"}


class Make(Base):
    """The real targets with stand-ins for the tools."""

    def make(self, target, *args, env=None):
        """The target, then `check`: whether each succeeded, and the output of both. A clean
        result of an earlier run is always there."""
        self.path(f"reports/{target}.findings", "")
        self.ccdb("out/ccdb/compile_commands.json")       # `ccdb` itself needs the SDK
        base = ["make", "-s", "-C", QA, f"OUT={self.path('out')}", f"REPORTS={self.path('reports')}",
                f"BASELINE={self.path('baseline.txt', '')}", *args]
        rc, out = run(base + ["-o", "ccdb", target], env)
        rc_check, out_check = run(base + ["check", f"TOOLS={target}"], env)
        return rc == 0, rc_check == 0, out + out_check

    def test_clean_tool_passes(self):
        for target, var in VARS.items():
            with self.subTest(target=target):
                tool = self.stub("tool", CLEAN.get(target, "exit 0"))
                ran, clean, out = self.make(target, f"{var}={tool}", "NEWLIB_INC=/inc")
                self.assertTrue(ran and clean, out)

    def test_broken_tool_fails(self):
        missing = "/nonexistent/tool"
        for target, var in VARS.items():
            for tool in (missing, self.stub("half", "printf 'half a li'; printf 'half a li' >&2; exit 1"),
                         self.stub("clean", CLEAN.get(target, "") + "\nexit 2")):
                with self.subTest(target=target, tool=tool):
                    ran, clean, out = self.make(target, f"{var}={tool}", "NEWLIB_INC=/inc")
                    self.assertTrue(ran, out)           # reported by check, with the tool's name
                    self.assertFalse(clean, out)
                    self.assertIn(f"NEW  {target}|", out)

    def test_failed_proof(self):
        _, clean, out = self.make("cbmc", f"CBMC={self.stub('tool', 'echo VERIFICATION FAILED; exit 10')}")
        self.assertFalse(clean)
        self.assertIn("NEW  cbmc|proof_counter VERIFICATION FAILED", out)

    def test_tidy_without_newlib_fails(self):
        ran, _, out = self.make("tidy", "NEWLIB_INC=")
        self.assertFalse(ran)
        self.assertIn("NOT RUN tidy", out)

    def test_old_test_binaries_do_not_count(self):
        # a compiler that writes nothing, and one that fails after it wrote the program
        half = self.stub("cc", 'for a; do [ "$o" = -o ] && cp /bin/sh "$a"; o=$a; done; exit 1')
        for target, d, var in (("sanitize", "san", "CLANG"), ("valgrind", "vg", "HOST_GCC")):
            for cc in ("false", half):
                with self.subTest(target=target, cc=cc):
                    for t in ("test_app", "test_drivers", "test_render", "check_stock"):
                        self.stub(f"out/{d}/{t}", "exit 0")
                    _, clean, out = self.make(target, f"{var}={cc}", "VALGRIND=true")
                    self.assertFalse(clean)
                    self.assertIn("test_app did not build", out)

    def pyfuzz(self, body):
        self.stub("bin/uv", body)
        return self.make("pyfuzz", env={**ENV, "PATH": self.path("bin") + ":" + ENV["PATH"]})[1:]

    def test_pyfuzz(self):
        clean, out = self.pyfuzz("echo 3 passed")
        self.assertTrue(clean, out)
        for status in (1, 2):           # pytest and uv both use 1 for more than failed tests
            clean, out = self.pyfuzz(f"echo ERROR no such package; exit {status}")
            self.assertFalse(clean)
            self.assertIn(f"NEW  pyfuzz|did not run, exit {status}", out)
        clean, out = self.pyfuzz("echo 'FAILED f.py::test_x - assert 0'; exit 1")
        self.assertFalse(clean)
        self.assertIn("NEW  pyfuzz|f.py::test_x", out)
        self.assertNotIn("did not run", out)

    def fuzz(self, harness):
        """`fuzz` with a compiler stand-in whose output is this shell script."""
        cc = self.stub("cc", 'while [ "$1" != -o ]; do shift; done; cp "$HARNESS" "$2"')
        return self.make("fuzz", f"CLANG={cc}", "FUZZERS=bthome",
                         env={**ENV, "HARNESS": self.stub("harness", harness)})[1:]

    def test_fuzz(self):
        clean, out = self.fuzz("exit 0")
        self.assertTrue(clean, out)
        self.path("reports/crashes/bthome/crash-old", "x")      # of an earlier run
        clean, out = self.fuzz("exit 1")
        self.assertFalse(clean)
        self.assertIn("NEW  fuzz|bthome stopped early, exit 1", out)
        clean, out = self.fuzz('for a; do case $a in -artifact_prefix=*) echo >"${a#*=}crash-1"; echo "Test unit written to x";; esac; done; exit 1')
        self.assertFalse(clean)
        self.assertIn("NEW  fuzz|bthome|crash", out)
        self.assertNotIn("stopped early", out)


if __name__ == "__main__":
    unittest.main()
