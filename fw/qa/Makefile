# LYWSD02-open QA: static analysis, sanitizers, fuzzing, model checking, coverage.
# See README.md. Runs natively on macOS (Homebrew llvm, cppcheck, semgrep, flawfinder)
# or in the QA image (docker build -t lywsd02-qa fw/qa); Linux-only tools (valgrind,
# AFL++, CBMC, lcov) and the clang-tidy newlib sysroot come from the image:
#
#   make -C fw/qa all                 # the native tools (ALL_TOOLS); each must be installed
#   make -C fw/qa docker-all          # everything: in lywsd02-qa, analyzer in lywsd02-build,
#                                     # semgrep and pyfuzz on the host
#   make -C fw/qa docker-TARGET       # one target in the QA image
#
# Targets: ccdb cppcheck tidy analyzer flawfinder semgrep sanitize valgrind fuzz afl
#          pyfuzz cbmc coverage check all clean
# Every run writes raw logs to reports/ (git-ignored) and normalised findings to
# reports/*.findings; `check` compares them with baseline.txt. A tool that is missing or
# breaks off is a finding too: "nothing reported" must mean "ran and found nothing".

QA       := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
FW       := $(abspath $(QA)/..)
REPO     := $(abspath $(FW)/..)
SDK_ROOT ?= $(REPO)/sdk/dialog-6.0.24
SDK      := $(SDK_ROOT)/sdk
STOCK_IMG ?= $(REPO)/stock/chameleon_plus_wf.img
OUT      ?= $(QA)/out
REPORTS  ?= $(QA)/reports
BASELINE ?= $(QA)/baseline.txt
FUZZ_SECONDS ?= 60
JOBS     ?= 4

# ---- tools: Homebrew LLVM if present, else PATH (QA image) -------------------------------
LLVM_BIN   ?= $(firstword $(wildcard /opt/homebrew/opt/llvm/bin /usr/local/opt/llvm/bin))
LLVM_PFX   := $(if $(LLVM_BIN),$(LLVM_BIN)/,)
CLANG      ?= $(LLVM_PFX)clang
CLANG_TIDY ?= $(LLVM_PFX)clang-tidy
CPPCHECK   ?= cppcheck
SEMGREP    ?= semgrep
FLAWFINDER ?= flawfinder
ARM_GCC    ?= arm-none-eabi-gcc
HOST_GCC   ?= gcc
CBMC       ?= cbmc
VALGRIND   ?= valgrind
PY         ?= python3 -I
NEWLIB_INC ?= $(firstword $(wildcard /usr/include/newlib /usr/lib/arm-none-eabi/include))
DOCKER     ?= docker
QA_IMAGE   ?= lywsd02-qa
BUILD_IMAGE ?= lywsd02-build

QAPY := $(PY) $(QA)/tools/qa.py
empty :=
space := $(empty) $(empty)
rparen := )

# ---- our sources (same selection as fw/Makefile) -------------------------------------------
find_srcs = $(shell [ -d $(1) ] && find $(1) -name '*.c' -not -path '*/test/*' \
              -not -path '*/tests/*' -not -path '*/host/*' | sort)
OUR_SRCS := $(wildcard $(FW)/app/*.c $(FW)/hal/*.c) $(call find_srcs,$(FW)/drivers) \
            $(call find_srcs,$(FW)/lib)

SAN := -fsanitize=address,undefined -fno-sanitize-recover=all -fno-omit-frame-pointer
HOST_INC := -I$(FW)/app -I$(FW)/lib/bthome -I$(FW)/include -I$(FW)/drivers/eink \
            -I$(FW)/drivers/shtc3 -I$(FW)/drivers/bm8563 -I$(QA)/fuzz
HOST_CFLAGS := -std=c99 -g -O1 -Wall -Wextra -Wno-unused-parameter

.PHONY: all ccdb cppcheck tidy analyzer flawfinder semgrep sanitize valgrind fuzz fuzz-build \
        afl pyfuzz cbmc coverage check clean help dirs repro
help:
	@sed -n '1,15p' $(QA)/Makefile

# `make -j fuzz check` must not judge the results before they are there.
.NOTPARALLEL:

dirs:
	@mkdir -p $(OUT) $(REPORTS)

# First prerequisite of every tool: the result of an earlier run must not stand in for this one.
fresh-%: dirs
	@rm -f $(REPORTS)/$*.findings
# after a command that wrote to a log: its failure becomes a finding ($(1) = log). The log may
# end in the middle of a line.
or_failed = || printf '\nFINDING failed, exit %s\n' "$$?" >> $(1)

# ===================================================================== compile database
CCDB := $(OUT)/ccdb/compile_commands.json
ccdb: dirs
	@$(QAPY) ccdb $(FW) $(OUT)/ccdb $(SDK_ROOT) $(OUR_SRCS)

# ============================================================================= cppcheck
# Our sources, the real include paths and defines from the ccdb. cppcheck does not know the
# compiler's own macros, and without them it breaks off in the SDK headers, silently. The forced
# includes become one file (qa.py cppcheck-db): version 2.17 ignores -include in the ccdb, and with
# several of them cppcheck takes the last one first, so that the SDK headers see none of the
# options of config/. Plain C types instead of <stdint.h>: version 2.17 loses the type names in
# the SDK's register header. Messages about SDK headers are dropped by qa.py, except that
# cppcheck gave up there.
CPPCHECK_TARGET = -D__GNUC__=14 -D__GNUC_MINOR__=2 -D__arm__ -D__thumb__ -D__ARM_ARCH_6M__=1 \
  -D__ARM_ARCH=6 -D__ARM_EABI__=1 \
  '-Dint8_t=signed char' '-Duint8_t=unsigned char' '-Dint16_t=short' '-Duint16_t=unsigned short' \
  '-Dint32_t=long' '-Duint32_t=unsigned long' \
  '-Dint64_t=long long' '-Duint64_t=unsigned long long' \
  --include=$(OUT)/ccdb/cppcheck.h
cppcheck: fresh-cppcheck ccdb
	@echo "== cppcheck $$($(CPPCHECK) --version)"
	@$(QAPY) cppcheck-db $(CCDB) $(OUT)/ccdb/cppcheck
	@$(CPPCHECK) --project=$(OUT)/ccdb/cppcheck.json --enable=warning,portability,performance \
	  --inline-suppr --std=c99 --platform=arm32-wchar_t2 -j $(JOBS) --quiet \
	  --suppress=missingIncludeSystem $(CPPCHECK_TARGET) --check-level=exhaustive \
	  --template='{file}|{line}|{severity}|{id}|{message}' \
	  2> $(REPORTS)/cppcheck.log $(call or_failed,$(REPORTS)/cppcheck.log)
	@$(QAPY) findings cppcheck $(REPORTS)/cppcheck.log $(REPORTS)/cppcheck.findings

# =========================================================================== clang-tidy
TIDY_CHECKS := -*,bugprone-*,cert-*,clang-analyzer-*,misc-*,\
-bugprone-easily-swappable-parameters,-bugprone-reserved-identifier,-cert-dcl37-c,\
-cert-dcl51-cpp,-misc-include-cleaner,-bugprone-assignment-in-if-condition,\
-cert-err33-c,-misc-no-recursion,-clang-analyzer-security.insecureAPI.DeprecatedOrUnsafeBufferHandling,-bugprone-multi-level-implicit-pointer-conversion
tidy: fresh-tidy ccdb
	@test -n "$(NEWLIB_INC)" || { echo "tidy: no newlib headers (NEWLIB_INC); run 'make docker-tidy'"; exit 2; }
	@echo "== clang-tidy $$($(CLANG_TIDY) --version | grep -o 'version [0-9.]*')"
	@$(QAPY) tidy $(CCDB) $(REPORTS)/tidy.log $(CLANG_TIDY) $(NEWLIB_INC) '$(subst $(space),,$(TIDY_CHECKS))' \
	  $(QA)/clang-tidy.yml
	@$(QAPY) findings tidy $(REPORTS)/tidy.log $(REPORTS)/tidy.findings

# ======================================================================= gcc -fanalyzer
# arm-none-eabi-gcc (firmware build image) with the exact flags of the real build. At its default
# limits it gives up on functions in four files, and says so only with -Wanalyzer-too-complex.
ANALYZER_LIMITS := --param=analyzer-bb-explosion-factor=200 \
                   --param=analyzer-max-enodes-per-program-point=300
analyzer: fresh-analyzer ccdb
	@echo "== $$($(ARM_GCC) --version | head -1) -fanalyzer"
	@$(QAPY) run-ccdb $(CCDB) $(REPORTS)/analyzer.log -- $(ARM_GCC) -fanalyzer -Wanalyzer-too-complex \
	  $(ANALYZER_LIMITS) -fdiagnostics-plain-output -c {} -o /dev/null
	@$(QAPY) findings analyzer $(REPORTS)/analyzer.log $(REPORTS)/analyzer.findings

# =========================================================================== flawfinder
flawfinder: fresh-flawfinder
	@echo "== flawfinder $$($(FLAWFINDER) --version)"
	@$(FLAWFINDER) --minlevel=2 --falsepositive --quiet --dataonly --columns \
	  $(OUR_SRCS) > $(REPORTS)/flawfinder.log 2>&1 $(call or_failed,$(REPORTS)/flawfinder.log)
	@$(QAPY) findings flawfinder $(REPORTS)/flawfinder.log $(REPORTS)/flawfinder.findings

# ============================================================================== semgrep
# p/c needs the semgrep registry (rules download only, --metrics=off); SEMGREP_REGISTRY=0
# runs the local rules only.
SEMGREP_REGISTRY ?= 1
semgrep: fresh-semgrep
	@echo "== semgrep $$($(SEMGREP) --version)"
	@$(SEMGREP) scan --metrics=off --quiet --json --config $(QA)/semgrep/rules.yml \
	  $(if $(filter 1,$(SEMGREP_REGISTRY)),--config p/c,) \
	  $(FW)/app $(FW)/drivers $(FW)/lib $(FW)/hal $(FW)/config \
	  --exclude test --exclude tests > $(REPORTS)/semgrep.json 2> $(REPORTS)/semgrep.err \
	  $(call or_failed,$(REPORTS)/semgrep.err)
	@$(QAPY) findings semgrep $(REPORTS)/semgrep.json $(REPORTS)/semgrep.findings $(REPORTS)/semgrep.err $(OUR_SRCS) \
	  $(FW)/config/user_config.h

# ==================================================== sanitizers / valgrind on host tests
# The test Makefiles are read (not run) for their source lists and flags; binaries go
# to $(OUT) so nothing is written next to the sources.
mkvar = $(shell $(MAKE) -s --no-print-directory -C $(1) -f Makefile -f $(QA)/mk/print.mk print-$(2))
APP_TEST_SRCS  = $(call mkvar,$(FW)/app/test,SRCS)
APP_TEST_FLAGS = $(filter-out -Werror,$(call mkvar,$(FW)/app/test,CFLAGS))
DRV_TEST_SRCS  = $(call mkvar,$(FW)/tests,SRCS)
DRV_TEST_FLAGS = $(filter-out -Werror,$(call mkvar,$(FW)/tests,CFLAGS))
GEN := $(OUT)/gen

# waveforms: the vendored copy. The check of our font tables against the stock ones
# (check_stock) needs the stock image and is left out without it.
HAVE_STOCK := $(wildcard $(STOCK_IMG))
STOCK_REF  := $(if $(HAVE_STOCK),$(GEN)/eink_stock_ref.c)
$(GEN)/eink_lut.c: $(FW)/third_party/xiaomi-lywsd02-waveforms/eink_lut.c
	@mkdir -p $(GEN)
	@cp $< $@
$(GEN)/eink_stock_ref.c: $(HAVE_STOCK) $(FW)/drivers/eink/tools/extract_tables.py
	@mkdir -p $(GEN)/stock
	@$(PY) $(FW)/drivers/eink/tools/extract_tables.py '$(STOCK_IMG)' $(GEN)/stock > /dev/null
	@cp $(GEN)/stock/eink_stock_ref.c $@

# $(1)=out dir $(2)=compiler+flags. A test that does not build is missing afterwards.
define build_host_tests
	@mkdir -p $(1) && rm -f $(addprefix $(1)/,test_app test_drivers test_render check_stock)
	-cd $(FW)/app/test && $(2) $(APP_TEST_FLAGS) $(APP_TEST_SRCS) -o $(1)/test_app || rm -f $(1)/test_app
	-cd $(FW)/tests && $(2) $(DRV_TEST_FLAGS) $(DRV_TEST_SRCS) -o $(1)/test_drivers || rm -f $(1)/test_drivers
	-$(2) -std=c99 -I$(FW)/include -I$(FW)/drivers/eink $(FW)/drivers/eink/test/test_render.c \
	  $(FW)/drivers/eink/eink.c $(FW)/drivers/eink/eink_font.c $(GEN)/eink_lut.c -o $(1)/test_render \
	  || rm -f $(1)/test_render
	$(if $(HAVE_STOCK),-)$(if $(HAVE_STOCK),$(2),@: skipped) -std=c99 -I$(FW)/include -I$(FW)/drivers/eink $(FW)/drivers/eink/test/check_stock.c \
	  $(FW)/drivers/eink/eink_font.c $(GEN)/eink_stock_ref.c -o $(1)/check_stock \
	  || rm -f $(1)/check_stock
endef

HOST_TESTS := test_app:$(FW)/app/test test_drivers:$(FW)/tests test_render:$(FW)$(if $(HAVE_STOCK), check_stock:$(FW))

sanitize: fresh-sanitize $(GEN)/eink_lut.c $(STOCK_REF)
	@echo "== sanitize: $$($(CLANG) --version | head -1)"
	$(call build_host_tests,$(OUT)/san,$(CLANG) $(SAN) -g -O1)
	@: > $(REPORTS)/sanitize.log; for t in $(HOST_TESTS); do b=$${t%%:*}; d=$${t#*:}; \
	  echo "-- $$b"; [ -x $(OUT)/san/$$b ] || { echo "FINDING sanitize $$b did not build" >> $(REPORTS)/sanitize.log; continue; }; (cd $$d && ASAN_OPTIONS=detect_leaks=$(if $(filter Darwin,$(shell uname)),0,1) \
	  UBSAN_OPTIONS=print_stacktrace=1 $(OUT)/san/$$b) > $(REPORTS)/sanitize-$$b.log 2>&1 \
	  || { echo "FINDING sanitize $$b failed (see sanitize-$$b.log)" >> $(REPORTS)/sanitize.log; }; \
	  tail -2 $(REPORTS)/sanitize-$$b.log; done
	@$(QAPY) findings sanitize $(REPORTS)/sanitize.log $(REPORTS)/sanitize.findings

valgrind: fresh-valgrind $(GEN)/eink_lut.c $(STOCK_REF)
	@echo "== $$($(VALGRIND) --version) memcheck"
	$(call build_host_tests,$(OUT)/vg,$(HOST_GCC) -g -O1)
	@: > $(REPORTS)/valgrind.log; for t in $(HOST_TESTS); do b=$${t%%:*}; d=$${t#*:}; \
	  echo "-- $$b"; [ -x $(OUT)/vg/$$b ] || { echo "FINDING valgrind $$b did not build" >> $(REPORTS)/valgrind.log; continue; }; (cd $$d && $(VALGRIND) --error-exitcode=99 --leak-check=full \
	  --errors-for-leak-kinds=definite,indirect $(OUT)/vg/$$b) > $(REPORTS)/valgrind-$$b.log 2>&1; \
	  rc=$$?; grep "ERROR SUMMARY" $(REPORTS)/valgrind-$$b.log; \
	  case $$rc in 0) ;; 99) echo "FINDING valgrind $$b memcheck errors";; \
	  *) echo "FINDING valgrind $$b failed (see valgrind-$$b.log)";; esac >> $(REPORTS)/valgrind.log; done
	@$(QAPY) findings valgrind $(REPORTS)/valgrind.log $(REPORTS)/valgrind.findings

# ============================================================================== fuzzing
FUZZERS := boot_guard gatt_write bthome eink
# the SDK receiver with our SUOTA guard + flash firewall decisions
FUZZERS += suota_rx_guard
SG_SRCS := $(FW)/app/suota_guard_logic.c $(FW)/app/flash_fw_logic.c
# the same, linked like the image: real suota_guard.c + flash_fw.c wrappers
FUZZERS += suota_rx_fw
FZ := $(QA)/fuzz
FUZZ_SRCS_boot_guard := $(FW)/app/boot_guard_logic.c
FUZZ_SRCS_gatt_write := $(FW)/app/app_gatt.c $(FW)/app/app_logic.c $(FW)/lib/bthome/bthome.c
FUZZ_SRCS_bthome     := $(FW)/app/app_logic.c $(FW)/lib/bthome/bthome.c
FUZZ_SRCS_eink       := $(FW)/drivers/eink/eink.c $(FW)/drivers/eink/eink_font.c \
                        $(QA)/stubs/eink_lut_stub.c
SUOTA_SRC := $(SDK)/app_modules/src/app_suotar
FUZZ_MAIN_suota_rx_guard := $(FZ)/fuzz_suota_rx.c
# app_suotar.c as the image has it: with our edit
SUOTA_EDIT := $(FW)/sdk-edits/05-app_suotar-header-reserved.edit
SUOTA_GEN  := $(GEN)/app_suotar
FUZZ_SRCS_suota_rx_guard := $(SUOTA_GEN)/app_suotar.c $(QA)/stubs/suota/app_suotar_task_wrapped.c \
                        $(FW)/app/boot_guard_logic.c $(SG_SRCS)
FUZZ_INC_gatt_write  := -I$(QA)/stubs
FUZZ_INC_suota_rx    := -I$(QA)/stubs/suota -I$(SDK)/app_modules/api -I$(SUOTA_GEN) \
                        -idirafter $(FW)/config \
                        -fno-sanitize=function -Wno-sign-compare -Wno-pointer-to-int-cast -Wno-unused-variable -Wno-unused-but-set-variable
FUZZ_INC_suota_rx_guard := $(FUZZ_INC_suota_rx) -I$(SUOTA_SRC) -DQA_SG_MODEL
FUZZ_MAIN_suota_rx_fw := $(FZ)/fuzz_suota_rx.c
FUZZ_SRCS_suota_rx_fw := $(QA)/stubs/suota/app_suotar_fw.c $(QA)/stubs/suota/app_suotar_task_fw.c \
                        $(FW)/app/boot_guard_logic.c $(SG_SRCS) $(FW)/app/suota_guard.c \
                        $(QA)/stubs/suota/flash_fw_host.c
FUZZ_INC_suota_rx_fw := $(FUZZ_INC_suota_rx) -I$(SUOTA_SRC) -I$(FW)/app -I$(GEN) -DQA_REAL_GLUE
FUZZ_FLAGS := -g -O1 -fsanitize=fuzzer,address,undefined -fno-sanitize-recover=all

# $(1)=harness $(2)=compiler $(3)=flags $(4)=output
fuzz_cc = $(2) $(3) $(HOST_INC) $(FUZZ_INC_$(1)) $(or $(FUZZ_MAIN_$(1)),$(FZ)/fuzz_$(1).c) \
          $(FUZZ_SRCS_$(1)) -o $(4)

fuzz-build: dirs
	@mkdir -p $(OUT)/fuzz $(OUT)/standalone
	@for h in $(FUZZERS); do echo "  FUZZ $$h"; \
	  $(MAKE) -s --no-print-directory -f $(QA)/Makefile fuzz-build-one H=$$h || exit 1; done

# --wrap list of the real link (fw/Makefile FLASH_WRAP) as #defines, for the host builds
# that emulate the image's link (suota_rx_fw)
$(GEN)/flash_wrap.h: $(FW)/Makefile
	@mkdir -p $(GEN)
	@l=$$($(MAKE) -s --no-print-directory -C $(FW) -f Makefile -f $(QA)/mk/print.mk \
	  print-FLASH_WRAP) && [ -n "$$l" ] || { echo "flash_wrap.h: no FLASH_WRAP list"; exit 1; }; \
	  { echo "/* generated from fw/Makefile FLASH_WRAP: GNU ld --wrap emulation for one TU */"; \
	  for f in $$l; do echo "#define $$f __wrap_$$f"; done; } > $@

$(SUOTA_GEN)/app_suotar.c: $(SUOTA_SRC)/app_suotar.c $(SUOTA_EDIT) $(FW)/tools/apply_sdk_edits.py
	@mkdir -p $(SUOTA_GEN)
	@$(PY) $(FW)/tools/apply_sdk_edits.py $(SUOTA_EDIT) $< $@

# what a harness (H=) needs; only the receiver ones need the SDK
FUZZ_DEPS = $(GEN)/flash_wrap.h $(if $(filter suota_rx_%,$(H)),$(SUOTA_GEN)/app_suotar.c)
fuzz-build-one: $(FUZZ_DEPS)
	$(call fuzz_cc,$(H),$(CLANG),$(FUZZ_FLAGS),$(OUT)/fuzz/$(H))
	$(call fuzz_cc,$(H),$(CLANG),-g -O1 $(SAN),$(OUT)/standalone/$(H) $(FZ)/standalone_main.c)

# Each harness: FUZZ_SECONDS, corpus in out/corpus/<h> (seeded from fuzz/seeds/<h>),
# crashes in reports/crashes/<h>/. A failure without a saved input means that the harness did not
# do its work (the exit status does not tell: a sanitizer report ends with 1). The receiver
# harnesses run in fork mode and keep going after a violation.
FUZZ_OPTS_suota_rx_guard := -fork=1 -ignore_crashes=1
FUZZ_OPTS_suota_rx_fw := -fork=1 -ignore_crashes=1
fuzz: fresh-fuzz fuzz-build
	@: > $(REPORTS)/fuzz.log
	@for h in $(FUZZERS); do \
	  mkdir -p $(OUT)/corpus/$$h $(REPORTS)/crashes/$$h; \
	  [ -d $(FZ)/seeds/$$h ] && cp -n $(FZ)/seeds/$$h/* $(OUT)/corpus/$$h/ 2>/dev/null; \
	  echo "== fuzz $$h ($(FUZZ_SECONDS) s)"; opts=; \
	  case $$h in $(foreach f,$(FUZZERS),$(f)$(rparen) opts='$(FUZZ_OPTS_$(f))';;) esac; \
	  $(OUT)/fuzz/$$h -max_total_time=$(FUZZ_SECONDS) -print_final_stats=1 -max_len=4096 \
	    $$opts -artifact_prefix=$(REPORTS)/crashes/$$h/ $(OUT)/corpus/$$h \
	    > $(REPORTS)/fuzz-$$h.log 2>&1; \
	  rc=$$?; echo "$$h exit $$rc" >> $(REPORTS)/fuzz.log; \
	  [ $$rc = 0 ] || grep -aq "Test unit written to" $(REPORTS)/fuzz-$$h.log \
	  || echo "FINDING $$h stopped early, exit $$rc" >> $(REPORTS)/fuzz.log; \
	  grep -E "stat::number_of_executed_units|cov: |INVARIANT|ERROR: " $(REPORTS)/fuzz-$$h.log | sort -u | tail -4; \
	done
	@$(QAPY) findings fuzz $(REPORTS)/crashes $(REPORTS)/fuzz.findings $(REPORTS)/fuzz.log

# Replay every saved crash with the standalone (non-libFuzzer) build: prints the invariant.
repro:
	@for h in $(FUZZERS); do for f in $(REPORTS)/crashes/$$h/crash-*; do [ -f $$f ] || continue; \
	  echo "== $$h $$(basename $$f)"; QA_SUOTA_TRACE=$(TRACE) $(OUT)/standalone/$$h $$f 2>&1 \
	  | grep -E "INVARIANT|runtime error|ERROR|MEM_DEV|PATCH|flash:" | head -40; done; done

# AFL++ (persistent mode via afl-clang-fast -fsanitize=fuzzer), QA image only.
AFL_CC ?= afl-clang-fast
afl: fresh-afl
	@mkdir -p $(OUT)/afl
	@: > $(REPORTS)/afl.log
	@for h in $(FUZZERS); do $(MAKE) -s --no-print-directory -f $(QA)/Makefile afl-one H=$$h \
	  || echo "FINDING $$h did not run (see afl-$$h.log)" >> $(REPORTS)/afl.log; done
	@$(QAPY) findings afl $(REPORTS)/afl-crashes $(REPORTS)/afl.findings $(REPORTS)/afl.log

# Host-side SUOTA protocol (tools/ble/suota_proto.py), hypothesis.
pyfuzz: fresh-pyfuzz
	@echo "== hypothesis: tools/ble/suota_proto.py"
	@cd $(REPO)/tools/ble && HYPOTHESIS_MAX_EXAMPLES=$${HYPOTHESIS_MAX_EXAMPLES:-3000} \
	  uv run --quiet --with hypothesis --with pytest python -I -m pytest -q -p no:cacheprovider \
	  --rootdir=$(QA)/fuzz $(QA)/fuzz/fuzz_suota_proto.py > $(REPORTS)/pyfuzz.log 2>&1; \
	  rc=$$?; tail -15 $(REPORTS)/pyfuzz.log; \
	  sed -n 's/^FAILED /FINDING /p' $(REPORTS)/pyfuzz.log > $(REPORTS)/pyfuzz.flist; \
	  [ $$rc = 0 ] || [ -s $(REPORTS)/pyfuzz.flist ] \
	  || echo "FINDING did not run, exit $$rc" > $(REPORTS)/pyfuzz.flist
	@$(QAPY) findings pyfuzz $(REPORTS)/pyfuzz.flist $(REPORTS)/pyfuzz.findings

# ================================================================================= CBMC
CBMC_CHECKS := --bounds-check --pointer-check --div-by-zero-check --signed-overflow-check \
               --pointer-overflow-check --undefined-shift-check --float-overflow-check
CBMC_BG_PROOFS := proof_write_allowed proof_bit_program proof_counter proof_plan \
                  proof_layout proof_boot_sequence proof_status_encode proof_suota_target \
                  proof_crc_cache
CBMC_FFW_PROOFS := proof_ffw_check proof_ffw_window
CBMC_EINK_PROOFS := proof_eink_map proof_eink_render
CBMC_SUOTA_PROOFS := proof_suota_first_block proof_suota_command proof_suota_block \
                     proof_suota_img_end
CBMC_UNWIND ?= 130
# $(1)=proofs $(2)=proof file and sources $(3)=more options
define cbmc_run
	@for p in $(1); do \
	  printf '%-24s ' $$p; \
	  $(CBMC) $(2) -I$(FW)/app --function $$p $(CBMC_CHECKS) --unsigned-overflow-check $(3) \
	    --unwind $(CBMC_UNWIND) --unwinding-assertions --trace --compact-trace \
	    > $(REPORTS)/cbmc-$$p.log 2>&1; rc=$$?; \
	  r=$$(grep -E "^VERIFICATION (SUCCESSFUL|FAILED)" $(REPORTS)/cbmc-$$p.log || echo "NO VERDICT"); \
	  echo "$$r"; echo "$$p: $$r" >> $(REPORTS)/cbmc.log; \
	  [ "$$r $$rc" = "VERIFICATION SUCCESSFUL 0" ] \
	  || echo "FINDING $$p $$r, exit $$rc" >> $(REPORTS)/cbmc.flist; \
	  grep -E "^\[.*\] .*: FAILURE" $(REPORTS)/cbmc-$$p.log | sed "s/^/FINDING $$p /" >> $(REPORTS)/cbmc.flist; \
	done
endef
cbmc: fresh-cbmc
	@: > $(REPORTS)/cbmc.log; : > $(REPORTS)/cbmc.flist
	@echo "== $$($(CBMC) --version | head -1)"
	$(call cbmc_run,$(CBMC_BG_PROOFS),$(QA)/cbmc/bg_proofs.c $(FW)/app/boot_guard_logic.c)
	$(call cbmc_run,$(CBMC_FFW_PROOFS),$(QA)/cbmc/ffw_proofs.c $(FW)/app/flash_fw_logic.c $(FW)/app/boot_guard_logic.c)
	$(call cbmc_run,$(CBMC_EINK_PROOFS),$(QA)/cbmc/eink_proofs.c $(FW)/drivers/eink/eink.c \
	  $(FW)/drivers/eink/eink_font.c,-I$(FW)/drivers/eink -I$(FW)/hal -I$(FW)/include --conversion-check)
	$(call cbmc_run,$(CBMC_SUOTA_PROOFS),$(QA)/cbmc/suota_proofs.c $(FW)/app/suota_guard_logic.c)
	$(call cbmc_run,proof_recovery,$(QA)/cbmc/recovery_proofs.c $(FW)/app/recovery_logic.c)
	$(call cbmc_run,proof_dump_request,$(QA)/cbmc/dump_proofs.c $(FW)/app/app_logic.c,-DAPP_MINIMAL=1)
	@$(QAPY) findings cbmc $(REPORTS)/cbmc.flist $(REPORTS)/cbmc.findings

# One AFL++ run (H=): persistent mode via the libFuzzer entry point, fresh output dir.
afl-one: $(FUZZ_DEPS)
	@mkdir -p $(OUT)/afl/in-$(H) $(REPORTS)/afl-crashes/$(H)
	@$(call fuzz_cc,$(H),$(AFL_CC),-g -O1 -fsanitize=fuzzer,$(OUT)/afl/$(H).bin) \
	  > $(REPORTS)/afl-$(H).log 2>&1 || { echo "afl: $(H) did not build"; exit 1; }
	@printf 'seed' > $(OUT)/afl/in-$(H)/0; cp $(FZ)/seeds/$(H)/* $(OUT)/afl/in-$(H)/ 2>/dev/null; \
	  run=$(OUT)/afl/run-$(H)-$$(date +%s); echo "== afl $(H) ($(FUZZ_SECONDS) s)"; \
	  AFL_SKIP_CPUFREQ=1 AFL_NO_UI=1 AFL_I_DONT_CARE_ABOUT_MISSING_CRASHES=1 AFL_NO_AFFINITY=1 \
	    AFL_IGNORE_SEED_PROBLEMS=1 timeout $$(($(FUZZ_SECONDS) + 60)) afl-fuzz -V $(FUZZ_SECONDS) \
	    -i $(OUT)/afl/in-$(H) -o $$run -- $(OUT)/afl/$(H).bin > $(REPORTS)/afl-$(H).log 2>&1; rc=$$?; \
	  s=$$run/default/fuzzer_stats; : > $(REPORTS)/afl-$(H).stats; \
	  [ -f $$s ] || exit 1; grep -E "^(execs_done|execs_per_sec|corpus_count|saved_crashes|bitmap_cvg)" $$s \
	    | tr -s ' ' | tee -a $(REPORTS)/afl-$(H).stats; \
	  cp $$run/default/crashes/id:* $(REPORTS)/afl-crashes/$(H)/ 2>/dev/null; exit $$rc

# ============================================================================= coverage
# gcc --coverage: host tests + every fuzz corpus replayed through the standalone driver.
# -O0 comes after the flags of the tests, or it is lost: optimised code has fewer branches.
# "JSON::PP 4" (a module and its lowest version): lcov warns that JSON::PP alone is slow.
COV := $(OUT)/cov
# One harness (H=) under gcc --coverage, replayed over its corpus (this OUT's and the native
# one) and its seeds. Clang-only flags are dropped.
cov-one: $(FUZZ_DEPS)
	-@mkdir -p $(COV)/$(H) && cd $(COV)/$(H) && $(HOST_GCC) --coverage -O0 -g -std=gnu99 $(HOST_INC) \
	  $(filter-out -fno-sanitize=%,$(FUZZ_INC_$(H))) $(or $(FUZZ_MAIN_$(H)),$(FZ)/fuzz_$(H).c) \
	  $(FUZZ_SRCS_$(H)) $(FZ)/standalone_main.c -o fz 2> build.log && \
	  { n=0; bad=0; for f in $(addsuffix /*,$(sort $(wildcard $(OUT)/corpus/$(H) \
	  $(QA)/out/corpus/$(H))) $(FZ)/seeds/$(H)); do [ -f "$$f" ] || continue; n=$$((n+1)); \
	  ./fz "$$f" > /dev/null 2>&1 || bad=$$((bad+1)); done; \
	  printf '%-16s %d inputs replayed, %d stop on an invariant (not counted)\n' $(H) $$n $$bad; } \
	  || echo "coverage: $(H) did not build (see $(COV)/$(H)/build.log)"

coverage: dirs $(GEN)/eink_lut.c $(STOCK_REF)
	@rm -f $(COV)/*.gcda $(COV)/*/*.gcda 2>/dev/null; mkdir -p $(COV)/tests
	-@cd $(FW)/app/test && $(HOST_GCC) --coverage -g $(APP_TEST_FLAGS) -O0 $(APP_TEST_SRCS) \
	  -o $(COV)/tests/test_app && $(COV)/tests/test_app > /dev/null
	-@cd $(FW)/tests && $(HOST_GCC) --coverage -g $(DRV_TEST_FLAGS) -O0 $(DRV_TEST_SRCS) \
	  -o $(COV)/tests/test_drivers && $(COV)/tests/test_drivers > /dev/null
	-@cd $(COV)/tests && $(HOST_GCC) --coverage -O0 -g -std=c99 -I$(FW)/include -I$(FW)/drivers/eink \
	  $(FW)/drivers/eink/test/test_render.c $(FW)/drivers/eink/eink.c $(FW)/drivers/eink/eink_font.c \
	  $(GEN)/eink_lut.c -o $(COV)/tests/test_render && cd $(FW) && $(COV)/tests/test_render > /dev/null
	@for h in $(FUZZERS); do $(MAKE) --no-print-directory -f $(QA)/Makefile cov-one H=$$h; done
	@lcov --quiet --capture --directory $(COV) --rc 'lcov_json_module=JSON::PP 4' --rc branch_coverage=1 \
	  --ignore-errors inconsistent,unused,mismatch,negative,empty \
	  --output-file $(COV)/all.info >/dev/null
	@lcov --quiet --extract $(COV)/all.info '*/fw/app/*' '*/fw/lib/*' '*/fw/drivers/*' \
	  --exclude '*/test/*' --exclude '*/tests/*' --rc branch_coverage=1 \
	  --ignore-errors unused,empty,inconsistent --output-file $(COV)/fw.info >/dev/null
	@genhtml --quiet --branch-coverage --ignore-errors inconsistent,empty,unused,category \
	  -o $(REPORTS)/coverage-html $(COV)/fw.info >/dev/null 2>&1; true
	@$(QAPY) lcov-summary $(COV)/fw.info $(REPORTS)/coverage.txt

# ============================================================================ baseline
# TOOLS="tidy cbmc": compare exactly these and fail if one has no findings file. Without it,
# whatever is in reports/.
FINDING_FILES = $(if $(TOOLS),$(TOOLS:%=$(REPORTS)/%.findings),$(wildcard $(REPORTS)/*.findings))
check:
	@$(QAPY) check $(BASELINE) $(FINDING_FILES)

# Native. clang-tidy, the analyzer, valgrind, AFL++ and CBMC run in Docker (docker-*, see README).
ALL_TOOLS := cppcheck flawfinder semgrep sanitize fuzz pyfuzz
all: $(ALL_TOOLS)
	@$(MAKE) --no-print-directory -f $(QA)/Makefile check TOOLS="$(ALL_TOOLS)"

# ================================================================================ docker
DOCKER_REPORTS = REPORTS=$(REPORTS:$(REPO)/%=/work/%)
DOCKER_RUN = $(DOCKER) run --rm -v $(REPO):/work -v $(SDK_ROOT):/work/sdk/dialog-6.0.24:ro -w /work/fw/qa
docker-image:
	$(DOCKER) build -t $(QA_IMAGE) $(QA)
docker-analyzer: fresh-analyzer
	$(DOCKER_RUN) $(BUILD_IMAGE) make -f /work/fw/qa/Makefile analyzer PY='python3 -I' \
	  OUT=/work/fw/qa/out/docker $(DOCKER_REPORTS)
docker-%: fresh-%
	$(DOCKER_RUN) -e FUZZ_SECONDS=$(FUZZ_SECONDS) $(QA_IMAGE) make -f /work/fw/qa/Makefile $* \
	  OUT=/work/fw/qa/out/docker $(DOCKER_REPORTS)
DOCKER_TOOLS := cppcheck tidy flawfinder sanitize valgrind fuzz afl cbmc
HOST_TOOLS := semgrep pyfuzz
docker-all: docker-analyzer $(DOCKER_TOOLS:%=fresh-%)
	$(DOCKER_RUN) -e FUZZ_SECONDS=$(FUZZ_SECONDS) $(QA_IMAGE) make -f /work/fw/qa/Makefile \
	  OUT=/work/fw/qa/out/docker $(DOCKER_REPORTS) $(DOCKER_TOOLS) coverage
	$(MAKE) -f $(QA)/Makefile $(HOST_TOOLS)
	$(MAKE) -f $(QA)/Makefile check \
	  TOOLS="analyzer $(DOCKER_TOOLS) $(HOST_TOOLS)"

clean:
	@echo "delete $(OUT) and $(REPORTS) by hand (generated, git-ignored)"
