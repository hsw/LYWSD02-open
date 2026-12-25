#!/usr/bin/env bash
# Unpack your own copy of the Dialog SDK 6.0.24.1464 into sdk/dialog-6.0.24 and build the
# SDK's mkimage tool. The SDK is proprietary: download the archive from Renesas yourself
# (free account), and never commit it or the unpacked tree.
#
#   docker build -t lywsd02-build build
#   tools/setup_sdk.sh <SDK_6.0.24.1464.zip>
#
# DEST=<dir> unpacks somewhere else (then build with SDK_ROOT=<dir>, tools/verify.sh too).
set -euo pipefail
[ $# -eq 1 ] || { sed -n '2,9s/^# \{0,1\}//p' "$0" >&2; exit 2; }
DEST=${DEST:-$(cd "$(dirname "$0")/.." && pwd)/sdk/dialog-6.0.24}

sha() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }
[ -f "$1" ] || { echo "$1: no such file" >&2; exit 1; }
[ "$(sha "$1")" = 0295f9d00435f6a5558a4f22d0927e195aa6b54cb402c5cd7840762cc547649f ] ||
    { echo "$1: not the archive this project was built with (SHA-256 differs)" >&2; exit 1; }

if [ -d "$DEST" ] && [ -n "$(ls -A "$DEST")" ]; then
    echo "$DEST is not empty; move it away first" >&2; exit 1
fi
mkdir -p "$DEST"
DEST=$(cd "$DEST" && pwd)
tmp=$(mktemp -d "$DEST/.unpack.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
unzip -q "$1" -d "$tmp"
sdk=$tmp/DA145xx_SDK/6.0.24.1464

# before the SDK goes into its place: after a failure here $DEST is still empty
docker run --rm -v "$sdk":/sdk lywsd02-build make -C /sdk/utilities/mkimage/gcc >/dev/null
[ -x "$sdk/utilities/mkimage/gcc/mkimage.exe" ] || { echo "mkimage was not built" >&2; exit 1; }
mv "$sdk"/* "$DEST"/
echo "SDK ready in $DEST"
