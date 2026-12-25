#!/usr/bin/env python3
"""Helpers for fw/qa/Makefile (stdlib only; run with python3 -I).

  qa.py ccdb FW_DIR OUT_DIR SDK_ROOT SRC... compile_commands.json from `make -n -B` of the
                                           real firmware build (our sources only); fails
                                           if a SRC is not in it
  qa.py cppcheck-db CCDB OUT               OUT.json without the forced includes (-include),
                                           OUT.h with them, in their order
  qa.py run-ccdb CCDB LOG -- CMD...        run CMD (e.g. arm-none-eabi-gcc -fanalyzer) with
                                           every entry's flags; '{}' = source file
  qa.py tidy CCDB LOG TIDY NEWLIB CHECKS CFG  clang-tidy (thumbv6m) over the ccdb entries
  qa.py findings TOOL LOG OUT [EXTRA_LOG]  normalise a tool log into fingerprints
  qa.py check BASELINE FINDINGS...         exit 1 on fingerprints not in the baseline and on
                                           a missing findings file
  qa.py lcov-summary INFO OUT              per-file line/branch coverage + uncovered
                                           branches of boot_guard_logic.c

A tool that did not do its work must never look clean: every failed run becomes a finding
("FINDING ..." lines in its log), and so does a missing or unreadable log.
"""
import concurrent.futures
import json
import os
import re
import shlex
import subprocess
import sys


def sh(cmd, **kw):
    return subprocess.run(cmd, text=True, capture_output=True, **kw)


# ---------------------------------------------------------------------------------- ccdb
def cmd_ccdb(fw, out, sdk_root, expected):
    """Dry-run the real build and keep the compile lines of our own C sources."""
    fw = os.path.abspath(fw)
    os.makedirs(out, exist_ok=True)
    p = sh(["make", "-C", fw, "-n", "-B", f"OUT_DIR={out}/dryrun", f"SDK_ROOT={sdk_root}"])
    if p.returncode != 0:
        sys.stderr.write(p.stderr)
        sys.exit("ccdb: make -n failed")
    entries = []
    for line in p.stdout.splitlines():
        line = line.strip().lstrip("@")
        if not line.split(" ", 1)[0].endswith("gcc") or " -c " not in line:
            continue  # not a compile line, even if a path in it contains "gcc"
        args = shlex.split(line)
        try:
            src = args[args.index("-c") + 1]
        except (ValueError, IndexError):
            continue
        if not src.endswith(".c") or not src.startswith(fw + "/"):
            continue  # SDK sources and the generated e-ink tables stay out
        if "/out/" in src or "/qa/" in src:
            continue
        # drop dependency/output flags: the tools only need the compile flags
        clean, skip = [], False
        for a in args:
            if skip:
                skip = False
                continue
            if a in ("-o", "-MF", "-MT"):
                skip = True
                continue
            if a in ("-MMD", "-MP"):
                continue
            clean.append(a)
        entries.append({"directory": fw, "file": src, "arguments": clean})
    left_out = {os.path.abspath(s) for s in expected} - {e["file"] for e in entries}
    if left_out or not entries:
        sys.exit("ccdb: not in the output of make -n: " + " ".join(sorted(rel(s) for s in left_out)))
    entries.sort(key=lambda e: e["file"])
    # replaced in one step: docker-tidy and docker-analyzer may run at the same time
    tmp = os.path.join(out, f"compile_commands.{os.uname().nodename}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        json.dump(entries, f, indent=1)
    os.replace(tmp, os.path.join(out, "compile_commands.json"))
    print(f"ccdb: {len(entries)} entries -> {out}/compile_commands.json")


def load_ccdb(path):
    with open(path) as f:
        return json.load(f)


def cmd_cppcheck_db(ccdb, out):
    entries, forced = load_ccdb(ccdb), None
    for e in entries:
        args, clean, names = iter(e["arguments"]), [], []
        for a in args:
            if a == "-include":
                names.append(next(args))
            else:
                clean.append(a)
        dirs = [a[2:] for a in clean if a.startswith("-I")]
        # absolute: cppcheck does not report a missing #include
        paths = [next((p for p in (os.path.join(e["directory"], d, n) for d in ["", *dirs])
                       if os.path.isfile(p)), None) for n in names]
        if None in paths or forced not in (None, paths):
            sys.exit(f"cppcheck-db: forced includes of {rel(e['file'])}: {names}, found {paths}")
        e["arguments"], forced = clean, paths
    with open(out + ".json", "w") as f:
        json.dump(entries, f, indent=1)
    with open(out + ".h", "w") as f:
        f.writelines(f'#include "{p}"\n' for p in forced or [])


def flags_of(entry):
    """Compile flags without compiler, -c and the source."""
    a = entry["arguments"][1:]
    i = a.index("-c")
    return a[:i] + a[i + 2:]


def run_each(ccdb, log, command):
    """Run command(entry) for every file; a run that fails leaves a FINDING line in the log.
    clang-tidy and gcc exit with 0 after warnings: anything else is an incomplete analysis."""
    def one(e):
        try:
            p = sh(command(e), cwd=e["directory"])
            return e, p.stdout + p.stderr, p.returncode
        except OSError as x:
            return e, f"{x}\n", "none"

    with open(log, "w") as lf, concurrent.futures.ThreadPoolExecutor(4) as pool:
        for e, out, status in pool.map(one, load_ccdb(ccdb)):
            lf.write(f"### {e['file']}\n{out}")
            if status != 0:
                lf.write(f"\nFINDING failed on {rel(e['file'])}, exit {status}\n")
    print(f"log {log}")


def cmd_run_ccdb(ccdb, log, argv):
    run_each(ccdb, log, lambda e: [x.replace("{}", e["file"]) for x in argv] + flags_of(e))


SDK_MARK = "/sdk/dialog-"


def clang_flags(entry, newlib):
    out = ["--target=thumbv6m-none-eabi", "-mcpu=cortex-m0", "-mthumb", "-ffreestanding",
           "-isystem", newlib, "-Wno-unknown-warning-option", "-Wno-unused-command-line-argument"]
    skip = {"-fmessage-length=0", "-mcpu=cortex-m0", "-mthumb", "-g3"}
    for a in flags_of(entry):
        if a in skip:
            continue
        if a.startswith("-I") and SDK_MARK in a:
            out += ["-isystem", a[2:]]  # SDK headers are system headers
        else:
            out.append(a)
    return out


def cmd_tidy(ccdb, log, tidy, newlib, checks, config):
    run_each(ccdb, log, lambda e: [tidy, "--quiet", f"--checks={checks}", f"--config-file={config}",
                                   e["file"], "--"] + clang_flags(e, newlib))


# ------------------------------------------------------------------------------ findings
# Each finding becomes "tool|path|rule|message" (no line numbers, so a baseline survives
# unrelated edits). Paths are made relative to fw/.
def rel(path):
    path = path.replace("\\", "/")
    for mark in ("/fw/", "/work/fw/"):
        if mark in path:
            return path.split(mark, 1)[1]
    return path


def norm_msg(m):
    m = re.sub(r"/\S*?/fw/", "fw/", m.strip())   # same text natively and in Docker
    m = re.sub(r"(?<!\bexit )\b\d+\b", "N", m)      # but keep the exit status of a failed tool
    return re.sub(r"\s+", " ", m)[:160]


def findings_gcc_like(log, tool):
    """file:line:col: warning: msg [rule] -- gcc -fanalyzer, clang-tidy, clang."""
    out = set()
    pat = re.compile(r"^(/[^:\s]+):(\d+):(\d+): (warning|error): (.*?)(?: \[([^\]]+)\])?$")
    source = "-"
    for line in open(log, errors="replace"):
        if line.startswith("### "):
            source = line[4:].strip()
        if line.rstrip().endswith("[-Wanalyzer-too-complex]"):      # often without a location
            out.add(f"{tool}|{rel(source)}|-Wanalyzer-too-complex|not analysed completely")
            continue
        m = pat.match(line.rstrip())
        if not m:
            continue
        path, _, _, sev, msg, rule = m.groups()
        if SDK_MARK in path or "/usr/" in path:
            continue
        out.add(f"{tool}|{rel(path)}|{rule or sev}|{norm_msg(msg)}")
    return out


# cppcheck gives up on the whole file after one of these, and still exits with 0
CPPCHECK_ABORTS = ("preprocessorErrorDirective", "syntaxError", "unknownMacro", "internalError",
                   "internalAstError", "cppcheckError", "cppcheckLimit", "missingInclude",
                   "premium-internalError", "unhandledChar")


def findings_cppcheck(log):
    out = set()
    for line in open(log, errors="replace"):
        # --template={file}|{line}|{severity}|{id}|{message}
        parts = line.rstrip("\n").split("|", 4)
        if len(parts) != 5 or not parts[0]:
            continue
        path, _, sev, rid, msg = parts
        if rid in ("missingIncludeSystem", "checkersReport"):
            continue
        if "/fw/" not in path:        # an SDK header
            if rid not in CPPCHECK_ABORTS:
                continue
            path = os.path.basename(path)
        out.add(f"cppcheck|{rel(path)}|{rid}|{norm_msg(msg)}")
    return out


def findings_flawfinder(log):
    out = set()
    pat = re.compile(r"^(/[^:]+):(\d+):(?:\d+:)?\s+\[(\d)\] \((\w+)\) (\w+):(.*)$")
    for line in open(log, errors="replace"):
        m = pat.match(line.rstrip())
        if m:
            path, _, lvl, cat, fn, msg = m.groups()
            out.add(f"flawfinder|{rel(path)}|{cat}/{fn}|L{lvl} {norm_msg(msg)[:80]}")
    return out


# What semgrep cannot parse here and does not matter: #if lines (it reads both branches) and
# definitions of variables with a section attribute.
SEMGREP_SKIPS = re.compile(r"""^\s*(\#\s*(if|ifdef|ifndef|elif|else|endif)\b.*
                                 |[^(){}=;]*(__SECTION_ZERO\("\w+"\)
                                            |__attribute__\s*\(\(section\("[\w.]+"\)[^(){}]*\)\))
                                  [^(){}]*;\s*(/\*.*)?)?$""", re.X)


def semgrep_unparsed(spans):
    """The first line of every span that does matter."""
    out = set()
    for s in spans:
        first, last = s["start"]["line"], s["end"]["line"]
        if last > first and s["end"]["col"] <= 1:
            last -= 1                 # ends before the first character of that line
        try:
            with open(s["path"], errors="replace") as f:
                lines = f.read().split("\n")[first - 1:last]
        except OSError:
            lines = []
        rest = [x for x in lines if not SEMGREP_SKIPS.search(x)]
        if rest or not lines:
            out.add(f"semgrep|{rel(s['path'])}|not parsed|{norm_msg(rest[0] if rest else '?')}")
    return out


def findings_semgrep(log, sources):
    """Also what semgrep skipped: with exit status 0 it lists in "errors" the code it could not
    parse and the files that took too long."""
    out = set()
    try:
        data = json.load(open(log))
        scanned = data["paths"]["scanned"]
    except (OSError, ValueError, KeyError):
        return {"semgrep|no result (see semgrep.err)"}
    for s in {rel(s) for s in sources} - {rel(s) for s in scanned}:
        out.add(f"semgrep|{s}|not scanned")
    for r in data["results"]:
        out.add(f"semgrep|{rel(r['path'])}|{r['check_id'].split('.')[-1]}")
    for e in data["errors"]:
        kind, spans = e["type"] if isinstance(e["type"], list) else (e["type"], None)
        if kind == "PartialParsing" and spans:
            out |= semgrep_unparsed(spans)
        else:
            out.add(f"semgrep|{rel(e.get('path') or '-')}|not checked fully: {kind}")
    return out


def findings_dir(d, tool):
    """Crash / counterexample files present in a directory."""
    out = set()
    if os.path.isdir(d):
        for root, _, files in os.walk(d):
            for f in files:
                if f.startswith(("crash-", "leak-", "timeout-", "oom-", "id:")) or f.endswith(".cex"):
                    # one fingerprint per harness and kind: crash files are reproducers, the
                    # baseline accepts "this harness is known to fail" (triaged by repro)
                    kind = "crash" if f.startswith(("crash-", "id:")) else f.split("-")[0]
                    out.add(f"{tool}|{os.path.basename(root)}|{kind}")
    return out


def findings_lines(log, tool):
    """Generic: lines starting with 'FINDING ' -> fingerprint."""
    out = set()
    for line in open(log, errors="replace"):
        if line.startswith("FINDING "):
            out.add(f"{tool}|{norm_msg(line[8:])}")
    return out


def cmd_findings(tool, log, outp, extra=None, *sources):
    if not os.path.exists(log):
        res = {f"{tool}|no log, the tool did not run"}
    elif tool in ("analyzer", "tidy"):
        res = findings_gcc_like(log, tool)
    elif tool == "cppcheck":
        res = findings_cppcheck(log)
    elif tool == "flawfinder":
        res = findings_flawfinder(log)
    elif tool == "semgrep":
        res = findings_semgrep(log, sources)
    elif os.path.isdir(log):
        res = findings_dir(log, tool)
    else:
        res = set()                   # "FINDING ..." lines only
    for f in (log, extra):
        if f and os.path.isfile(f):
            res |= findings_lines(f, tool)
    with open(outp, "w") as f:
        for r in sorted(res):
            f.write(r + "\n")
    print(f"{tool}: {len(res)} findings -> {outp}")


def cmd_check(baseline, files):
    base = set()
    if os.path.exists(baseline):
        for line in open(baseline):
            line = line.strip()
            if line and not line.startswith("#"):
                base.add(line)
    new, seen, missing, tools = [], set(), [], set()
    for fn in files:
        tools.add(os.path.basename(fn).removesuffix(".findings"))
        if not os.path.exists(fn):
            missing.append(fn)
            continue
        for line in open(fn):
            line = line.strip()
            if line:
                seen.add(line)
                if line not in base:
                    new.append(line)
    # of the tools compared here: the others had no chance to report
    gone = sorted(b for b in base - seen if b.split("|")[0] in tools)
    print(f"baseline: {len(base)} accepted, {len(seen)} current, {len(new)} new, "
          f"{len(gone)} no longer reported, {len(missing)} not run")
    if not files:
        print("NOT RUN: no findings to compare")
    for m in missing:
        print("NOT RUN " + os.path.basename(m).removesuffix(".findings"))
    for n in new:
        print("NEW  " + n)
    for g in gone:
        print("GONE " + g)
    return 1 if new or missing or not files else 0


# --------------------------------------------------------------------------------- lcov
def cmd_lcov_summary(info, outp):
    files, cur = {}, None
    for line in open(info, errors="replace"):
        line = line.strip()
        if line.startswith("SF:"):
            cur = {"lf": 0, "lh": 0, "brf": 0, "brh": 0, "unc": []}
            files[line[3:]] = cur
        elif cur is None:
            continue
        elif line.startswith("DA:"):
            _, cnt = line[3:].split(",")[:2]
            cur["lf"] += 1
            cur["lh"] += int(cnt) > 0
        elif line.startswith("BRDA:"):
            ln, blk, br, taken = line[5:].split(",")
            cur["brf"] += 1
            if taken not in ("-", "0"):
                cur["brh"] += 1
            else:
                cur["unc"].append((int(ln), f"{blk}/{br}"))
    with open(outp, "w") as f:
        f.write(f"{'file':55} {'lines':>14} {'branches':>14}\n")
        for path in sorted(files):
            c = files[path]
            lp = 100.0 * c["lh"] / c["lf"] if c["lf"] else 0
            bp = 100.0 * c["brh"] / c["brf"] if c["brf"] else 0
            f.write(f"{rel(path):55} {c['lh']:4}/{c['lf']:<4} {lp:5.1f}% "
                    f"{c['brh']:4}/{c['brf']:<4} {bp:5.1f}%\n")
        for path in sorted(files):
            if path.endswith("boot_guard_logic.c"):
                src = open(path, errors="replace").read().splitlines()
                f.write(f"\nUncovered branches in {rel(path)}:\n")
                for ln, br in sorted(set(files[path]["unc"])):
                    f.write(f"  {ln:4} [{br}] {src[ln - 1].strip()[:90]}\n")
    print(open(outp).read())


def main():
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    c = a[0]
    if c == "ccdb":
        cmd_ccdb(a[1], a[2], a[3], a[4:])
    elif c == "cppcheck-db":
        cmd_cppcheck_db(a[1], a[2])
    elif c == "run-ccdb":
        i = a.index("--")
        cmd_run_ccdb(a[1], a[2], a[i + 1:])
    elif c == "tidy":
        cmd_tidy(a[1], a[2], a[3], a[4], a[5], a[6])
    elif c == "findings":
        cmd_findings(*a[1:])
    elif c == "check":
        sys.exit(cmd_check(a[1], a[2:]))
    elif c == "lcov-summary":
        cmd_lcov_summary(a[1], a[2])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
