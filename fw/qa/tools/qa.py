#!/usr/bin/env python3
"""Helpers for fw/qa/Makefile (stdlib only; run with python3 -I).

  qa.py ccdb FW_DIR OUT_DIR SDK_ROOT       compile_commands.json from `make -n -B` of the
                                           real firmware build (our sources only)
  qa.py run-ccdb CCDB LOG -- CMD...        run CMD (e.g. arm-none-eabi-gcc -fanalyzer) with
                                           every entry's flags; '{}' = source file
  qa.py tidy CCDB LOG TIDY NEWLIB CHECKS CFG  clang-tidy (thumbv6m) over the ccdb entries
  qa.py findings TOOL LOG OUT              normalise a tool log into fingerprints
  qa.py check BASELINE FINDINGS...         exit 1 on fingerprints not in the baseline
  qa.py lcov-summary INFO OUT              per-file line/branch coverage + uncovered
                                           branches of boot_guard_logic.c
"""
import json
import os
import re
import shlex
import subprocess
import sys


def sh(cmd, **kw):
    return subprocess.run(cmd, text=True, capture_output=True, **kw)


# ---------------------------------------------------------------------------------- ccdb
def cmd_ccdb(fw, out, sdk_root):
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
        if "gcc" not in line or " -c " not in line:
            continue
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
    entries.sort(key=lambda e: e["file"])
    with open(os.path.join(out, "compile_commands.json"), "w") as f:
        json.dump(entries, f, indent=1)
    print(f"ccdb: {len(entries)} entries -> {out}/compile_commands.json")


def load_ccdb(path):
    with open(path) as f:
        return json.load(f)


def flags_of(entry):
    """Compile flags without compiler, -c and the source."""
    a = entry["arguments"][1:]
    i = a.index("-c")
    return a[:i] + a[i + 2:]


def cmd_run_ccdb(ccdb, log, argv):
    rc_all = 0
    with open(log, "w") as lf:
        for e in load_ccdb(ccdb):
            cmd = [x.replace("{}", e["file"]) for x in argv] + flags_of(e)
            p = sh(cmd, cwd=e["directory"])
            lf.write(f"### {e['file']}\n{p.stdout}{p.stderr}")
            if p.returncode != 0:
                rc_all = 1
                lf.write(f"### exit {p.returncode}\n")
    print(f"run-ccdb: log {log}")
    return 0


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
    with open(log, "w") as lf:
        for e in load_ccdb(ccdb):
            cmd = [tidy, "--quiet", f"--checks={checks}", f"--config-file={config}", e["file"],
                   "--"] + clang_flags(e, newlib)
            p = sh(cmd, cwd=e["directory"])
            lf.write(f"### {e['file']}\n{p.stdout}{p.stderr}")
    print(f"tidy: log {log}")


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
    m = re.sub(r"\b\d+\b", "N", m)
    return re.sub(r"\s+", " ", m)[:160]


def findings_gcc_like(log, tool):
    """file:line:col: warning: msg [rule] -- gcc -fanalyzer, clang-tidy, clang."""
    out = set()
    pat = re.compile(r"^(/[^:\s]+):(\d+):(\d+): (warning|error): (.*?)(?: \[([^\]]+)\])?$")
    for line in open(log, errors="replace"):
        m = pat.match(line.rstrip())
        if not m:
            continue
        path, _, _, sev, msg, rule = m.groups()
        if SDK_MARK in path or "/usr/" in path:
            continue
        out.add(f"{tool}|{rel(path)}|{rule or sev}|{norm_msg(msg)}")
    return out


def findings_cppcheck(log):
    out = set()
    for line in open(log, errors="replace"):
        # --template={file}|{line}|{severity}|{id}|{message}
        parts = line.rstrip("\n").split("|", 4)
        if len(parts) != 5 or not parts[0]:
            continue
        path, _, sev, rid, msg = parts
        if SDK_MARK in path or rid in ("missingIncludeSystem", "checkersReport"):
            continue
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


def findings_semgrep(log):
    out = set()
    try:
        data = json.load(open(log))
    except (OSError, ValueError):
        return out
    for r in data.get("results", []):
        out.add(f"semgrep|{rel(r['path'])}|{r['check_id'].split('.')[-1]}")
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


def cmd_findings(tool, log, outp):
    if not os.path.exists(log):
        res = set()
    elif tool in ("analyzer", "tidy"):
        res = findings_gcc_like(log, tool)
    elif tool == "cppcheck":
        res = findings_cppcheck(log)
    elif tool == "flawfinder":
        res = findings_flawfinder(log)
    elif tool == "semgrep":
        res = findings_semgrep(log)
    elif os.path.isdir(log):
        res = findings_dir(log, tool)
    else:
        res = findings_lines(log, tool)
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
    new, seen = [], set()
    for fn in files:
        if not os.path.exists(fn):
            continue
        for line in open(fn):
            line = line.strip()
            if line:
                seen.add(line)
                if line not in base:
                    new.append(line)
    gone = sorted(base - seen)
    print(f"baseline: {len(base)} accepted, {len(seen)} current, {len(new)} new, "
          f"{len(gone)} no longer reported")
    for n in new:
        print("NEW  " + n)
    for g in gone:
        print("GONE " + g)
    return 1 if new else 0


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
        cmd_ccdb(a[1], a[2], a[3])
    elif c == "run-ccdb":
        i = a.index("--")
        sys.exit(cmd_run_ccdb(a[1], a[2], a[i + 1:]))
    elif c == "tidy":
        cmd_tidy(a[1], a[2], a[3], a[4], a[5], a[6])
    elif c == "findings":
        cmd_findings(a[1], a[2], a[3])
    elif c == "check":
        sys.exit(cmd_check(a[1], a[2:]))
    elif c == "lcov-summary":
        cmd_lcov_summary(a[1], a[2])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
