# fw/qa: static analysis, sanitizers, fuzzing, model checking

Everything here can be re-run. It writes only to `fw/qa/out/` and `fw/qa/reports/` (or `REPORTS=`;
`tools/verify.sh` uses the folder `qa` of its own output),
both git-ignored. Nothing touches a device. Sources under `fw/app`, `fw/drivers`, `fw/lib`
and `fw/hal`, and the SDK, are analysed as they are; the harnesses never modify them.

## Tools

| Where | Tool | Version | Target |
|---|---|---|---|
| macOS (Homebrew) | clang, libFuzzer, ASan, UBSan | LLVM 23 | `sanitize`, `fuzz` |
| macOS (Homebrew); CI: `lywsd02-qa` | cppcheck | 2.23; 2.17.1 | `cppcheck` |
| macOS (Homebrew); CI: pipx | semgrep (`--metrics=off`) | 1.190 | `semgrep` |
| macOS (Homebrew); CI: `lywsd02-qa` | flawfinder | 2.0.20; 2.0.19 | `flawfinder` |
| macOS (uv) | hypothesis + pytest | latest | `pyfuzz` |
| `lywsd02-qa` image (this Dockerfile, Debian trixie, pinned package versions) | clang-tidy, newlib headers | 19.1.7 | `tidy` |
| `lywsd02-qa` | CBMC | 6.6.0 | `cbmc` |
| `lywsd02-qa` | AFL++ | 4.21c | `afl` |
| `lywsd02-qa` | valgrind memcheck | 3.24 | `valgrind` |
| `lywsd02-qa` | gcc + lcov | 14.2 / 2.3 | `coverage` |
| `lywsd02-build` image (`build/Dockerfile`) | arm-none-eabi-gcc `-fanalyzer` | 14.2 | `analyzer` |

Some tools are left out:

* **Facebook Infer:** there is no arm64 Linux release, and the x86-64 tarball is about
  1 GB and would run under emulation.
* **Frama-C:** it is not packaged in Debian trixie, and an opam build is large.

The CBMC proofs cover what those two would have been used for.

## Running

```sh
docker build -t lywsd02-qa fw/qa                      # once (about 1.5 GB)
make -C fw/qa all                                     # native tools, then the baseline check
make -C fw/qa docker-all                              # all of it (Docker and native)
make -C fw/qa docker-cbmc docker-afl docker-valgrind docker-coverage docker-tidy
make -C fw/qa docker-analyzer                         # gcc -fanalyzer in lywsd02-build
make -C fw/qa fuzz FUZZ_SECONDS=300 [FUZZERS="suota_rx_fw"]
make -C fw/qa repro [TRACE=1]                         # replay saved crashes, print the invariant
make -C fw/qa check                                   # compare reports/*.findings with baseline.txt
python3 -I fw/qa/tools/make_seeds.py                  # regenerate the seed and regression inputs
```

Native runs use `/opt/homebrew/opt/llvm/bin` if it is present (override with `LLVM_BIN`,
`CLANG` and so on). Docker runs put their build products in `out/docker/` and share
`reports/`.

`check` (and `all`) exits non-zero for findings that are not in `baseline.txt`, and for tools
that did not run. A tool that is missing or breaks off leaves a finding (`failed`, `did not run`,
`NO VERDICT` and so on) or no findings file, never an empty list, and each target first deletes its
old findings. `check TOOLS="tidy cbmc"` compares only these tools and fails if one has no findings
file; `all`, `docker-all`, `tools/verify.sh` and CI name their tools this way.
`tools/test_qa.py` tests it. (`coverage` is a report and is not judged.) A
finding is `tool|file|rule|message`, without line numbers, so unrelated edits do not
invalidate the baseline. A fuzz finding is `fuzz|<harness>|crash`. The crash files in
`reports/crashes/<harness>/` are its reproducers. To accept a finding, copy its line from
`reports/*.findings` into `baseline.txt` with a comment saying why.

## Targets

* **ccdb:** runs `make -n -B` on the real firmware build and writes
  `out/ccdb/compile_commands.json`. It covers our sources only, with the exact flags, defines
  and `-include` pre-includes. It needs the SDK, and so do cppcheck, tidy and the analyzer.
  `tools/verify.sh` runs tidy and the analyzer in Docker; in CI all three run in the job
  `static analysis`.
* **cppcheck:** runs over the ccdb with `--enable=warning,portability,performance
  --inline-suppr` and platform arm32. It gets the compiler's macros and the forced includes
  explicitly: without them it breaks off in an SDK header and says so only there. Such an abort is
  a finding; other messages about SDK headers are dropped. The forced includes go into one file,
  because cppcheck takes several in reverse order, and version 2.17 does not read them from the
  compile database.
* **tidy:** clang-tidy 19 with `--target=thumbv6m-none-eabi`, newlib headers, and the SDK
  include dirs as `-isystem`. The checks are `bugprone-*,cert-*,clang-analyzer-*,misc-*`
  minus the noisy ones listed in `TIDY_CHECKS`.
* **analyzer:** `arm-none-eabi-gcc -fanalyzer` with the ccdb flags and raised limits. A function
  that it did not analyse completely is a finding.
* **flawfinder:** `--minlevel=2 --falsepositive` on our sources.
* **semgrep:** `p/c` plus `semgrep/rules.yml`. `p/c` is downloaded, so without a network `check`
  fails; `SEMGREP_REGISTRY=0` runs the local rules only, as CI does. Code that semgrep could not
  parse is a finding too, except `#if` lines and variables with a section attribute. The local
  rules check four things:
  * flash erase and program calls appear only in `flash_fw.c` and `boot_guard.c`;
  * `bm8563_set()` is called only from `app_main.c`;
  * raw I2C writes to the RTC happen only in the driver and in `settings_store()`;
  * the advertising interval literal matches `APP_ADV_INTERVAL_MS`.
* **sanitize** and **valgrind:** build the host tests (`app/test`, `tests`, the e-ink render
  test and the stock check) into `out/`, taking sources and flags from the tests' own
  Makefiles. `sanitize` adds `-fsanitize=address,undefined -fno-sanitize-recover=all`;
  `valgrind` uses plain gcc and runs under memcheck. The e-ink tables are generated into
  `out/gen` from the vendored waveforms; the check against the stock tables runs only if
  `STOCK_IMG` exists.
* **fuzz:** libFuzzer with ASan and UBSan, `FUZZ_SECONDS` per harness. The corpus goes to
  `out/corpus/<h>` and crashes to `reports/crashes/<h>/`. The harnesses live in `fuzz/` and
  each one documents its invariants:
  * `boot_guard`: fuzzes the product header, both image headers and the counter bytes. It
    replays several boots (arm, survive, rollback) against a model header and an independent
    reference counter, and checks every permitted write: a bit-clear, in our own header,
    outside the protected ranges.
  * `gatt_write`: runs `app_gatt.c` unmodified against the stand-ins in `stubs/`. It sends
    sequences of ATT writes through `app_gatt_validate_write()` and then
    `CUSTS1_VAL_WRITE_IND`, with DUMP_DATA reads and notification confirmations in between.
    A good clock or units write must set the RTC exactly once, before the answer, and be
    answered with `0x80` if that fails; no other write may set it. A bad one must get the
    documented error: `0x0D` for the length, `0x80` for the value or if not ready. An attribute
    info request, which the stack sends for a prepared write, must never be answered with success.
    `app_dump.c` is modelled with the real `app_dump_parse()` and `app_dump_chunk_len()`.
  * `bthome`: calls `app_build_bthome_svc_data()` and the raw encoder with extreme values
    and buffer capacities.
  * `eink`: model to raw to frame, the job sequencer of every panel type on a 9-bit bus decoder
    (A1 with BUSY low at any check), and the policy. The panel type codes the driver must refuse
    are part of the input.
  * `suota_rx_guard`: the SDK SUOTA receiver as in the image (`app_suotar.c` with
    `sdk-edits/05`, `app_suotar_task.c`, the options of `config/`) on a 512 KB flash model,
    wrapped in the decisions of `suota_guard_logic.c` and `flash_fw_logic.c`. It sends sequences
    of MEM_DEV, GPIO_MAP, PATCH_LEN, PATCH_DATA and IMG_END, each input to an unlocked receiver.
    Rules: every erase and program lies inside our own bank's window; the bootloader area and the
    product header page never change; nothing is written after a completed image; the reserved
    bytes of the image header are stored as 0xFF; and only the board's flash pins are configured.
    The glue is modelled in the harness.
  * `suota_rx_fw`: the same receiver and rules, linked the way the image is linked, with the
    real `suota_guard.c` and `flash_fw.c` wrappers. GNU ld `--wrap` is emulated by renaming
    each translation unit with `out/gen/flash_wrap.h`, generated from `FLASH_WRAP` in
    `fw/Makefile`. One more rule: the receiver never runs the scheduler in its handler. The
    driver's erase that does not wait leaves the modelled flash busy, so a wrapper that used it
    would break the rule.
* **pyfuzz:** hypothesis tests on `tools/ble/suota_proto.py`, in
  `fuzz/fuzz_suota_proto.py`. Set `HYPOTHESIS_MAX_EXAMPLES` to change the number of
  examples.
* **afl:** AFL++ in persistent mode on the same harnesses (`afl-clang-fast
  -fsanitize=fuzzer`), with a fresh output dir for each run.
* **cbmc** (all inputs, bounded loops):
  * `cbmc/bg_proofs.c`: the boot-guard properties P1 to P7 (P6 SUOTA target, P7 CRC
    result cache).
  * `cbmc/ffw_proofs.c`: the firewall properties F1 to F5.
  * `cbmc/eink_proofs.c`: the display renderer, E1 (any state bytes, every panel map) and E2
    (any display state). They cover the call chain that `analyzer` gives up on.
  * `cbmc/suota_proofs.c`: the decisions of the SUOTA session guard, G1 to G4.
  * `cbmc/recovery_proofs.c`: the recovery state machine, R1 to R6, for any order of up to
    16 events.
  * `cbmc/dump_proofs.c`: D1, a memory dump request stays inside its region.
* **coverage:** builds the host tests and every harness with gcc `--coverage` and replays
  each corpus file in its own process. It writes `reports/coverage.txt` and an HTML report,
  including the uncovered branches of `boot_guard_logic.c`.

## Baseline

`baseline.txt` lists the accepted findings of the last triaged run, each with its reason.
The receiver harnesses `suota_rx_guard` and `suota_rx_fw` must stay clean.
