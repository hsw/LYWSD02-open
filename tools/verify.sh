#!/usr/bin/env bash
# Full pre-flash verification, run in parallel with GNU parallel.
#
#   tools/verify.sh [--fuzz-seconds N] [--jobs N] [--no-qa] [--no-cbmc] [--no-emu]
#                   [--no-bootloader | --only-bootloader]
#
# Phase 1 builds MINIMAL, FULL and RECOVERY_TEST images into a fresh fw/out-verify-<ts>/
# (Docker, make -j), plus FULL with UART_LOG=1 BATT_PCT=1 (the debug variant, so the log path
# keeps building without warnings and booting in the emulator, and the battery percentage on the
# panel is tested) and with EINK_TEST=1 (only for the checks of its test jobs). Phase 2 runs every
# check against exactly those files: host tests (application, drivers, display), GATT checks,
# tools/ble pytest, the fw/qa tooling, tests of scripts in fw/tools, the uploader dry run, every
# emulator suite, fw/qa (static analysis, sanitizers, fuzzing) and CBMC. Phase 3 compares fw/qa
# findings with the baseline and prints a timing table and the image md5s.
#
# clang-tidy, gcc -fanalyzer and CBMC run in Docker: without --no-qa and --no-cbmc the image
# lywsd02-qa must exist (fw/qa/README.md). --no-qa leaves out all of the static analysis.
# --only-bootloader runs nothing but test_bootloader, on the images it needs; --no-bootloader runs
# everything else. CI does the two at the same time.
# One run at a time per checkout: fw/qa builds its tests and fuzzers in fw/qa/out.
#
# The emulator suites run in the bench's default ROM mode: Python stand-ins for the mask ROM,
# or the real ROM when dumps/ holds your own dump of it (tools/emu/README.md); then they run
# once more with LYWSD02_ROM=off. test_rom runs on FULL and MINIMAL: without a dump only its
# checks of the linked ROM fixes. test_sdk_fixes, which shows what those fixes do, needs the dump
# and runs on FULL, RECOVERY_TEST and MINIMAL. test_bootloader starts the MINIMAL, FULL,
# RECOVERY_TEST and UART_LOG images with the clock's own bootloader (LYWSD02_BOOTLOADER, or the
# start of the flash dump LYWSD02_DUMP). test_eink_diff needs the stock image (STOCK_IMG). Checks
# whose private input is missing are listed as skipped. test_devices (the models of the
# devices), test_faults (broken ones), test_battery (a weak one) and test_day (an ordinary day) run
# on FULL; test_faults also on MINIMAL, which must not touch a device, and test_battery on the
# UART_LOG=1 BATT_PCT=1 image, which shows the percentage on the panel.
#
# The SDK: sdk/dialog-6.0.24, or SDK_ROOT=<path>. The toolchain: the Docker image lywsd02-build,
# or BUILD_IMAGE=<name>.
#
# Output stays readable: parallel --group prints each job's output in one piece when the
# job ends; full logs are in <out>/logs/. Exit status 0 only if every job passed.
set -uo pipefail

SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
REPO=$(cd "$(dirname "$0")/.." && pwd)
export BUILD_IMAGE=${BUILD_IMAGE:-lywsd02-build}   # fw/qa reads it too
IMG=$BUILD_IMAGE
# The jobs run in $REPO, so a relative path given by the caller must become absolute here.
abspath() { case $1 in /*) echo "$1" ;; *) echo "$PWD/$1" ;; esac; }
for v in SDK_ROOT STOCK_IMG LYWSD02_ROM LYWSD02_BOOTLOADER LYWSD02_DUMP; do
    case $v=${!v:-} in
    "$v=" | LYWSD02_ROM=[oO][fF][fF]) ;;
    *) export "$v=$(abspath "${!v}")" ;;
    esac
done
export SDK_ROOT=${SDK_ROOT:-$REPO/sdk/dialog-6.0.24}
export STOCK_IMG=${STOCK_IMG:-$REPO/stock/chameleon_plus_wf.img}
ROM_DUMP=${LYWSD02_ROM:-$REPO/dumps/rom_00000000_00020000.bin}
# test_bootloader's input, by the rules of the script itself
BOOTLOADER=${LYWSD02_BOOTLOADER:-$REPO/dumps/bootloader_00000000_000018b0.bin}
FLASH_DUMP=${LYWSD02_DUMP:-$REPO/dumps/flash_00000000_00040000.bin}
RUN=(docker run --rm -v "$REPO":/work -v "$SDK_ROOT":/work/sdk/dialog-6.0.24:ro $IMG)
md5of() { if command -v md5 >/dev/null; then md5 -q "$1"; else md5sum "$1" | cut -d' ' -f1; fi; }
sizeof() { wc -c <"$1" | tr -d ' '; }

# ------------------------------------------------------------------------- single job
run_job() {
    local name=$1 log="$VERIFY_OUT/logs/${1//:/_}.log" rc=0 msg=""
    local rel=${VERIFY_OUT#"$REPO"/}
    cd "$REPO" || return 1
    case $name in
    build:*)
        local v=${name#build:} args="" base=lywsd02-open
        case $v in
        min) args="MINIMAL=1"; base=lywsd02-rec ;;
        rt) args="RECOVERY_TEST=1" ;;
        log) args="UART_LOG=1 BATT_PCT=1" ;;
        etest) args="EINK_TEST=1" ;;
        esac
        "${RUN[@]}" \
            make -j6 -C /work/fw $args OUT_DIR=/work/$rel/$v >"$log" 2>&1 || rc=$?
        local w p
        w=$(grep -c "warning:" "$log"); p=$(grep -c "^  EDIT " "$log")
        grep -q "^flash wrap check: OK" "$log" || rc=${rc/#0/1}
        grep -q "^ram layout check: OK" "$log" || rc=${rc/#0/1}
        [ "$w" = 0 ] && [ "$p" = 4 ] || rc=${rc/#0/1}
        local f="$VERIFY_OUT/$v/$base.img"
        if [ -f "$f" ]; then
            msg="$(sizeof "$f") B, md5 $(md5of "$f"), warnings $w, SDK edits $p"
        else
            msg="no image (see log)"; rc=${rc/#0/1}
        fi ;;
    host-test)
        "${RUN[@]}" make -C /work/fw/app/test test >"$log" 2>&1 || rc=$?
        msg=$(grep -E "checks, [0-9]+ failures" "$log" | tail -1)
        grep -q " 0 failures" <<<"$msg" || rc=${rc/#0/1} ;;
    gatt)
        "${RUN[@]}" \
            make -C /work/fw/app/test gatt OUT=/work/$rel/full >"$log" 2>&1 || rc=$?
        msg=$(grep -E "GATT database check" "$log" | tail -1) ;;
    gatt-min)
        "${RUN[@]}" \
            make -C /work/fw/app/test gatt-min OUT_MIN=/work/$rel/min >"$log" 2>&1 || rc=$?
        msg=$(grep -E "GATT database check" "$log" | tail -1) ;;
    drv-test)
        "${RUN[@]}" make -C /work/fw/tests >"$log" 2>&1 || rc=$?
        msg=$(grep -E "PASSED|FAILED" "$log" | tail -1)
        grep -q "PASSED" <<<"$msg" || rc=${rc/#0/1} ;;
    eink-test)                  # twice: as in the production build, and with the EINK_TEST=1 test jobs
        "${RUN[@]}" make -C /work/fw eink-test OUT_DIR=/work/$rel/eink-test >"$log" 2>&1 || rc=$?
        local n; n=$(grep -c "^all e-ink tests passed" "$log")
        msg="$n of 2 builds passed, compiler warnings $(grep -c 'warning:' "$log")"
        [ "$n" = 2 ] && grep -q "test jobs and read-back checked" "$log" && ! grep -q "warning:" "$log" \
            || rc=${rc/#0/1} ;;
    pytest)
        (cd tools/ble && uv run --quiet --with bleak --with pytest python -I -m pytest -q \
            -p no:cacheprovider) >"$log" 2>&1 || rc=$?
        msg=$(tail -1 "$log") ;;
    qa-tools)                   # a tool of fw/qa that is missing or breaks off must fail
        python3 -I fw/qa/tools/test_qa.py >"$log" 2>&1 || rc=$?
        msg=$(grep -E "^Ran " "$log") ;;
    wrap-check)                 # the tests of fw/tools/check_flash_wrap.py; `make` runs the check itself
        python3 -I fw/tools/test_check_flash_wrap.py >"$log" 2>&1 || rc=$?
        msg=$(tail -1 "$log") ;;
    rom-symbols)
        python3 -I fw/tools/test_rom_symbols.py >"$log" 2>&1 || rc=$?
        msg=$(tail -1 "$log") ;;
    publishable)                # the tests of fw/tools/check_publishable.sh, not the check itself
        python3 -I fw/tools/test_check_publishable.py >"$log" 2>&1 || rc=$?
        msg=$(grep -E "^Ran " "$log") ;;
    dry-run)
        (cd tools/ble && uv run --quiet --with bleak python -I suota_upload.py upload \
            --image "$VERIFY_OUT/min/lywsd02-rec.img" --dry-run) >"$log" 2>&1 || rc=$?
        grep -q "^Dry run complete" "$log" || rc=${rc/#0/1}
        msg=$(grep -E "^(Transfer|Bank note: size)" "$log" | tr '\n' ' ') ;;
    emu:*)
        local v t lay rom base=lywsd02-open opt=()
        IFS=: read -r _ v t lay rom <<<"$name"
        [ "$v" = min ] && base=lywsd02-rec
        [ "$v:$t" = etest:eink_panels ] && opt=(--einktest)   # the rest runs on the full image
        [ "$v:$t" = log:battery ] && opt=(--batt-pct)   # fails on an image without the percentage
        LYWSD02_ROM="${rom:-${LYWSD02_ROM:-}}" LYWSD02_EMU_LAYOUT="${lay:-sdk}" \
            LYWSD02_ELF="$VERIFY_OUT/$v/$base.elf" LYWSD02_IMG="$VERIFY_OUT/$v/$base.img" \
            uv run --quiet --script "tools/emu/test_$t.py" ${opt[@]+"${opt[@]}"} >"$log" 2>&1 || rc=$?
        if grep -qE "FINDING|Traceback" "$log"; then rc=${rc/#0/1}; fi
        if [ "$t" = eink_diff ]; then
            msg="$(grep -c 'identical: True' "$log") identical, $(grep -c 'identical: False' "$log") differ"
            grep -q "identical: False" "$log" && rc=${rc/#0/1}
        else
            msg=$(grep -E "^ *[0-9]+/[0-9]+ checks passed" "$log" | tail -1 | tr -s ' ')
            # a job exists only if the image has the code and the input is there: 0/0 is an error
            grep -qE "^ *([1-9][0-9]*)/\1 checks passed" "$log" || rc=${rc/#0/1}
        fi
        msg="$msg [$(grep -m1 -oE "ROM mode: [a-z]+" "$log")]" ;;
    qa)
        make -C fw/qa REPORTS="$VERIFY_OUT/qa" all FUZZ_SECONDS="$VERIFY_FUZZ" >"$log" 2>&1 || rc=$?
        msg="static analysis, sanitizers, fuzz ${VERIFY_FUZZ} s/target (judged by the baseline step)" ;;
    tidy|analyzer)
        make -C fw/qa REPORTS="$VERIFY_OUT/qa" "docker-$name" >"$log" 2>&1 || rc=$?
        msg="$(grep -E "^$name: [0-9]+ findings" "$log" | sed 's/ ->.*//') (judged by the baseline step)" ;;
    cbmc)
        make -C fw/qa REPORTS="$VERIFY_OUT/qa" docker-cbmc >"$log" 2>&1 || rc=$?
        msg="$(grep -c 'VERIFICATION SUCCESSFUL' "$log") verified, $(grep -cE 'VERIFICATION FAILED|NO VERDICT' "$log") failed (judged by the baseline step)" ;;
    baseline)
        make -C fw/qa REPORTS="$VERIFY_OUT/qa" check TOOLS="$VERIFY_TOOLS" >"$log" 2>&1 || rc=$?
        msg=$(grep -E "^baseline:" "$log" | tail -1)
        [ -n "$msg" ] || rc=${rc/#0/1} ;;
    *) echo "unknown job $name"; return 2 ;;
    esac
    if [ "$rc" = 0 ]; then printf 'PASS  %-24s %s\n' "$name" "$msg"
    else printf 'FAIL  %-24s %s  (log: %s)\n' "$name" "$msg" "${log#"$REPO"/}"; fi
    return "$rc"
}

if [ "${1:-}" = job ]; then run_job "$2"; exit $?; fi

# ---------------------------------------------------------------------------- driver
FUZZ=20 JOBS=$(sysctl -n hw.ncpu 2>/dev/null || nproc) QA=1 CBMC=1 EMU=1 BL=1 ONLY_BL=0
while [ $# -gt 0 ]; do
    case $1 in
    --fuzz-seconds) FUZZ=$2; shift ;;
    --jobs) JOBS=$2; shift ;;
    --no-qa) QA=0 ;;
    --no-cbmc) CBMC=0 ;;
    --no-emu) EMU=0 ;;
    --no-bootloader) BL=0 ;;
    --only-bootloader) ONLY_BL=1 QA=0 CBMC=0 ;;
    -h|--help) sed -n '2,/^set /{/^set /!p;}' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
    esac
    shift
done
[ -d "$SDK_ROOT/sdk" ] || { echo "no Dialog SDK at $SDK_ROOT (see README.md)" >&2; exit 2; }
[ $EMU = 0 ] || [ -z "${LYWSD02_BOOTLOADER:-}" ] || [ -f "$BOOTLOADER" ] || { echo "no bootloader at $BOOTLOADER" >&2; exit 2; }
if [ $ONLY_BL = 1 ]; then
    [ $EMU$BL = 11 ] || { echo "--only-bootloader does not go with --no-emu or --no-bootloader" >&2; exit 2; }
    [ -f "$BOOTLOADER" ] || [ -f "$FLASH_DUMP" ] \
        || { echo "no bootloader ($BOOTLOADER) and no flash dump ($FLASH_DUMP)" >&2; exit 2; }
fi
[ $QA$CBMC = 00 ] || docker image inspect lywsd02-qa >/dev/null 2>&1 \
    || { echo "no Docker image lywsd02-qa: docker build -t lywsd02-qa fw/qa" >&2; exit 2; }
command -v parallel >/dev/null || { echo "GNU parallel missing: brew install parallel" >&2; exit 2; }

export VERIFY_OUT="$REPO/fw/out-verify-$(date +%Y%m%d-%H%M%S)" VERIFY_FUZZ=$FUZZ
mkdir -p "$VERIFY_OUT/logs"
P=(parallel --will-cite --group --halt never -j "$JOBS")
T0=$SECONDS fail=0

builds=(build:min build:full build:rt build:log)
[ $ONLY_BL = 1 ] || builds+=(build:etest)
echo "== phase 1: build  ->  ${VERIFY_OUT#"$REPO"/}"
"${P[@]}" --joblog "$VERIFY_OUT/logs/joblog-build" "$SELF" job ::: "${builds[@]}" || fail=1
if [ $fail != 0 ]; then echo "build failed, stopping"; exit 1; fi

jobs=()
[ $ONLY_BL = 1 ] || jobs+=(host-test gatt gatt-min drv-test eink-test pytest dry-run qa-tools wrap-check rom-symbols publishable)
if [ $EMU = 1 ] && [ $ONLY_BL = 0 ]; then
    for v in full rt min; do
        for t in recovery boot_guard suota_fw; do
            for lay in sdk xiaomi; do jobs+=("emu:$v:$t:$lay"); done
            [ -f "$ROM_DUMP" ] && jobs+=("emu:$v:$t:sdk:off")
        done
        [ $v != min ] && jobs+=("emu:$v:eink_busy" "emu:$v:meas" "emu:$v:rtc")
        [ $v = full ] && jobs+=("emu:$v:eink_panels")
        [ $v != min ] && [ -f "$STOCK_IMG" ] && jobs+=("emu:$v:eink_diff" "emu:$v:eink_diff:sdk:off")
        [ $v != rt ] && jobs+=("emu:$v:rom")
        [ $v != rt ] && [ -f "$ROM_DUMP" ] && jobs+=("emu:$v:rom:sdk:off")
        [ -f "$ROM_DUMP" ] && jobs+=("emu:$v:sdk_fixes")
    done
    for t in devices faults battery day; do   # not on rt: it only adds the FAULT command
        jobs+=("emu:full:$t")
        [ -f "$ROM_DUMP" ] && jobs+=("emu:full:$t:sdk:off")
    done
    jobs+=("emu:min:faults")                                   # MINIMAL touches no device
    jobs+=("emu:log:recovery:sdk" "emu:log:boot_guard:sdk")   # the UART_LOG=1 debug build
    jobs+=("emu:log:battery")                                  # BATT_PCT=1: the percentage
    jobs+=("emu:etest:eink_job" "emu:etest:eink_panels")       # the EINK_TEST=1 test jobs
fi
if [ $EMU$BL = 11 ] && { [ -f "$BOOTLOADER" ] || [ -f "$FLASH_DUMP" ]; }; then
    for v in full rt min log; do
        for lay in sdk xiaomi; do
            jobs+=("emu:$v:bootloader:$lay")
            [ -f "$ROM_DUMP" ] && jobs+=("emu:$v:bootloader:$lay:off")
        done
    done
fi
export VERIFY_TOOLS=""      # what the baseline step insists on
[ $QA = 1 ] && jobs+=(qa tidy analyzer) \
    && VERIFY_TOOLS="cppcheck flawfinder semgrep sanitize fuzz pyfuzz tidy analyzer"
[ $CBMC = 1 ] && jobs+=(cbmc) && VERIFY_TOOLS="$VERIFY_TOOLS cbmc"

[ -f "$ROM_DUMP" ] || echo "skipped: test_sdk_fixes, most of test_rom and the native-ROM runs (no ROM dump, $ROM_DUMP)"
[ $BL = 0 ] || [ -f "$BOOTLOADER" ] || [ -f "$FLASH_DUMP" ] \
    || echo "skipped: test_bootloader (no bootloader, $BOOTLOADER, and no flash dump, $FLASH_DUMP)"
[ -f "$STOCK_IMG" ] || echo "skipped: test_eink_diff and the stock font check (no stock image, $STOCK_IMG)"
echo "== phase 2: ${#jobs[@]} checks, up to $JOBS at a time"
"${P[@]}" --joblog "$VERIFY_OUT/logs/joblog-check" "$SELF" job ::: "${jobs[@]}" || fail=1

if [ $QA = 1 ] || [ $CBMC = 1 ]; then
    echo "== phase 3: fw/qa baseline"
    "$SELF" job baseline || fail=1
fi

echo "== timings (s)"
for j in "$VERIFY_OUT"/logs/joblog-*; do tail -n +2 "$j"; done \
    | awk -F'\t' '{printf "%7.1f  %s\n", $4, $NF}' | sed "s#$SELF job ##" | sort -rn | head -25
echo "== images"
for f in "$VERIFY_OUT"/{min,full,rt,log,etest}/*.img; do
    [ -f "$f" ] && printf '%-40s %6s B  md5 %s\n' "${f#"$REPO"/}" "$(sizeof "$f")" "$(md5of "$f")"
done
echo "== total $((SECONDS - T0)) s: $([ $fail = 0 ] && echo ALL PASSED || echo FAILURES, see above)"
exit $fail
