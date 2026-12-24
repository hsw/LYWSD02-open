#!/usr/bin/env python3
"""Print a Markdown table about firmware images, for the summary page of a CI run.

    python3 -I tools/image_summary.py <image.img>[=<link>] ...

The .bin next to each image is named by its MD5 too: it depends only on the code, while the
image header also holds the build time.
"""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "ble"))
from suota_proto import parse_image  # noqa: E402


def row(arg: str) -> str:
    name, _, link = arg.partition("=")
    path = Path(name)
    data = path.read_bytes()
    info = parse_image(data).info
    code = hashlib.md5(path.with_suffix(".bin").read_bytes()).hexdigest()
    title = f"[{path.name}]({link})" if link else path.name
    return (f"| {title} | {info.version} | {info.timestamp_str} | {len(data)} | {info.crc32:08x} "
            f"| `{hashlib.md5(data).hexdigest()}` | `{code}` |")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    print("| Image | Version | Built | Bytes | CRC32 | MD5 of the .img | MD5 of the code (.bin) |")
    print("|---|---|---|---|---|---|---|")
    for arg in sys.argv[1:]:
        print(row(arg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
