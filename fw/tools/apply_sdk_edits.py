#!/usr/bin/env python3
"""Apply an edit script to a copy of one Dialog SDK file.

    apply_sdk_edits.py <edit script> <SDK file> <output file>

The SDK licence does not allow publishing its sources, and a unified diff quotes them. An
edit script names lines by number only and carries nothing but our own text. The SHA-256 of
the SDK file makes the numbers safe: any other version of the file is refused.

Format (line numbers are those of the unmodified SDK file, blocks in ascending order):

    # comment
    target: sdk/path/of/the/file.c
    sha256: <hex digest>
    @replace 10 12      lines 10..12 become the text that follows
    @replace 10         line 10 alone
    @insert 20          the text goes in before line 20
    @delete 30 31       no text

A block's text runs to the next line that starts with '@'. The output keeps the line ending
of the SDK file.
"""
import hashlib
import sys


def fail(msg):
    sys.exit(f"apply_sdk_edits: {msg}")


def parse(path):
    head, blocks = {}, []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.rstrip("\r\n")
            if line.startswith("@"):
                op, *args = line[1:].split()
                try:
                    nums = [int(a) for a in args]
                except ValueError:
                    fail(f"{path}:{n}: bad line number")
                if op == "insert" and len(nums) == 1:
                    first, last = nums[0], nums[0] - 1      # empty range
                elif op in ("replace", "delete") and len(nums) in (1, 2):
                    first, last = nums[0], nums[-1]
                    if last < first:
                        fail(f"{path}:{n}: empty range")
                else:
                    fail(f"{path}:{n}: unknown command {line!r}")
                blocks.append((op, first, last, []))
            elif blocks:
                if blocks[-1][0] == "delete" and line.strip():
                    fail(f"{path}:{n}: text after @delete")
                blocks[-1][3].append(line)
            elif line.strip() and not line.startswith("#"):
                key, sep, value = line.partition(":")
                if not sep:
                    fail(f"{path}:{n}: expected 'key: value'")
                head[key.strip()] = value.strip()
    if "target" not in head or "sha256" not in head or not blocks:
        fail(f"{path}: needs target, sha256 and at least one block")
    return head, blocks


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    script, src, out = sys.argv[1:]
    head, blocks = parse(script)
    with open(src, "rb") as f:
        data = f.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != head["sha256"]:
        fail(f"{src}\n  has SHA-256 {digest}\n  but {script} was written for {head['sha256']}"
             "\n  (it needs SDK 6.0.12.1020.2 with hotfix_001)")
    eol = b"\r\n" if b"\r\n" in data else b"\n"
    lines = data.split(eol)
    result, pos = [], 1
    for op, first, last, text in blocks:
        if first < pos or last > len(lines):
            fail(f"{script}: @{op} {first} is out of order or past the end of the file")
        result += lines[pos - 1:first - 1]
        result += [t.encode() for t in text]
        pos = last + 1
    result += lines[pos - 1:]
    with open(out, "wb") as f:
        f.write(eol.join(result))


if __name__ == "__main__":
    main()
