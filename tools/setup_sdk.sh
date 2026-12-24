#!/usr/bin/env bash
# Unpack your own copy of the Dialog SDK into sdk/dialog-6.0.12, apply hotfix_001 and
# build the SDK's mkimage tool. The SDK is proprietary: download both archives from
# Renesas yourself (free account), and never commit them or the unpacked tree.
#
#   docker build -t lywsd02-build build
#   tools/setup_sdk.sh <6.0.12.1020.2.zip> <SDK_6.0.12.1020.2_hotfix_001.zip>
#
# DEST=<dir> unpacks somewhere else (then build with SDK_ROOT=<dir>, tools/verify.sh too).
set -euo pipefail
[ $# -eq 2 ] || { sed -n '2,10s/^# \{0,1\}//p' "$0"; exit 2; }
DEST=${DEST:-$(cd "$(dirname "$0")/.." && pwd)/sdk/dialog-6.0.12}

sha() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }
check() {
    [ "$(sha "$1")" = "$2" ] || { echo "$1: not the archive this project was built with (SHA-256 differs)" >&2; exit 1; }
}
check "$1" 49510d5ecec1156c465d2c4e766d58f6bb5944b2463d756ecf395e53d4d69e73
check "$2" eb1cda98317945f0a8102599b0267ca3b811a607373fc9a3f27a5f15421f7693

if [ -d "$DEST" ] && [ -n "$(ls -A "$DEST")" ]; then
    echo "$DEST is not empty; move it away first" >&2; exit 1
fi
mkdir -p "$DEST"
DEST=$(cd "$DEST" && pwd)
tmp=$(mktemp -d "$DEST/.unpack.XXXXXX")
unzip -q "$1" -d "$tmp"
unzip -q "$2" -d "$tmp"
mv "$tmp"/SDK/6.0.12.1020.2/* "$DEST"/

# the hotfix replaces files of the same name; each one must exist exactly once in the SDK
for f in "$tmp"/SDK_6.0.12.1020.2_hotfix_001/*; do
    name=$(basename "$f")
    case $name in *.TXT) continue ;; esac
    old=$(find "$DEST/sdk" -type f -name "$name")
    [ -n "$old" ] && [ "$(printf '%s\n' "$old" | wc -l)" -eq 1 ] || { echo "hotfix: $name: no single match in the SDK" >&2; exit 1; }
    cp "$f" "$old"
done
rm -rf "$tmp"

docker run --rm -v "$DEST":/sdk lywsd02-build make -C /sdk/utilities/mkimage/gcc >/dev/null
[ -x "$DEST/utilities/mkimage/gcc/mkimage.exe" ] || { echo "mkimage was not built" >&2; exit 1; }
echo "SDK ready in $DEST"
