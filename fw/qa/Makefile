# LYWSD02-open QA: static analysis, sanitizers, fuzzing, model checking, coverage.
# See README.md. Runs natively on macOS (Homebrew llvm, cppcheck, semgrep, flawfinder)
# or in the QA image (docker build -t lywsd02-qa fw/qa); Linux-only tools (valgrind,
# AFL++, CBMC, lcov) and the clang-tidy newlib sysroot come from the image:
#
#   make -C fw/qa all                 # native: what is available here
#   make -C fw/qa docker-all          # everything, in lywsd02-qa (+ analyzer in lywsd02-build)
#   make -C fw/qa docker-TARGET       # one target in the QA image
#
# Targets: ccdb cppcheck tidy analyzer flawfinder semgrep sanitize valgrind fuzz afl
#          pyfuzz cbmc coverage check all clean
# Every run writes raw logs to reports/ (git-ignored) and normalised findings to
# reports/*.findings; `check` compares them with baseline.txt.

QA       := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
FW       := $(abspath $(QA)/..)
REPO     := $(abspath $(FW)/..)
SDK_ROOT ?= $(REPO)/sdk/dialog-6.0.12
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

dirs:
	@mkdir -p $(OUT) $(REPORTS)

# ===================================================================== compile database
CCDB := $(OUT)/ccdb/compile_commands.json
ccdb: dirs
	@$(QAPY) ccdb $(FW) $(OUT)/ccdb $(SDK_ROOT)

# ============================================================================= cppcheck
# Our sources, the real include paths and defines from the ccdb; SDK paths are given
# for type info but every SDK diagnostic is suppressed (system headers).
cppcheck: ccdb
	@echo "== cppcheck $$($(CPPCHECK) --version)"
	-@$(CPPCHECK) --project=$(CCDB) --enable=warning,portability,performance \
	  --inline-suppr --std=c99 --platform=arm32-wchar_t2 -j $(JOBS) --quiet \
	  --suppress='*:$(SDK_ROOT)/*' --suppress=missingIncludeSystem \
	  --suppressions-list=$(QA)/cppcheck.supp \
	  --cppcheck-build-dir=$(OUT)/ccdb --check-level=exhaustive \
	  --template='{file}|{line}|{severity}|{id}|{message}' \
	  2> $(REPORTS)/cppcheck.log; true
	@$(QAPY) findings cppcheck $(REPORTS)/cppcheck.log $(REPORTS)/cppcheck.findings

# =========================================================================== clang-tidy
TIDY_CHECKS := -*,bugprone-*,cert-*,clang-analyzer-*,misc-*,\
-bugprone-easily-swappable-parameters,-bugprone-reserved-identifier,-cert-dcl37-c,\
-cert-dcl51-cpp,-misc-include-cleaner,-bugprone-assignment-in-if-condition,\
-cert-err33-c,-misc-no-recursion,-clang-analyzer-security.insecureAPI.DeprecatedOrUnsafeBufferHandling,-bugprone-multi-level-implicit-pointer-conversion
tidy: ccdb
	@test -n "$(NEWLIB_INC)" || { echo "tidy: no newlib headers (NEWLIB_INC); run 'make docker-tidy'"; exit 2; }
	@echo "== clang-tidy $$($(CLANG_TIDY) --version | grep -o 'version [0-9.]*')"
	@$(QAPY) tidy $(CCDB) $(REPORTS)/tidy.log $(CLANG_TIDY) $(NEWLIB_INC) '$(subst $(space),,$(TIDY_CHECKS))' \
	  $(QA)/clang-tidy.yml
	@$(QAPY) findings tidy $(REPORTS)/tidy.log $(REPORTS)/tidy.findings

# ======================================================================= gcc -fanalyzer
# arm-none-eabi-gcc (firmware build image) with the exact flags of the real build.
analyzer: ccdb
	@echo "== $$($(ARM_GCC) --version | head -1) -fanalyzer"
	@$(QAPY) run-ccdb $(CCDB) $(REPORTS)/analyzer.log -- $(ARM_GCC) -fanalyzer \
	  -fdiagnostics-plain-output -c {} -o /dev/null
	@$(QAPY) findings analyzer $(REPORTS)/analyzer.log $(REPORTS)/analyzer.findings

# =========================================================================== flawfinder
flawfinder: dirs
	@echo "== flawfinder $$($(FLAWFINDER) --version)"
	-@$(FLAWFINDER) --minlevel=2 --falsepositive --quiet --dataonly --columns \
	  $(OUR_SRCS) > $(REPORTS)/flawfinder.log 2>&1; true
	@$(QAPY) findings flawfinder $(REPORTS)/flawfinder.log $(REPORTS)/flawfinder.findings

# ============================================================================== semgrep
# p/c needs the semgrep registry (rules download only, --metrics=off); SEMGREP_REGISTRY=0
# runs the local rules only.
SEMGREP_REGISTRY ?= 1
semgrep: dirs
	@echo "== semgrep $$($(SEMGREP) --version)"
	-@$(SEMGREP) scan --metrics=off --quiet --json --config $(QA)/semgrep/rules.yml \
	  $(if $(filter 1,$(SEMGREP_REGISTRY)),--config p/c,) \
	  $(FW)/app $(FW)/drivers $(FW)/lib $(FW)/hal $(FW)/config \
	  --exclude test --exclude tests > $(REPORTS)/semgrep.json 2> $(REPORTS)/semgrep.err; true
	@$(QAPY) findings semgrep $(REPORTS)/semgrep.json $(REPORTS)/semgrep.findings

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
$(GEN)/eink_stock_ref.c:
	@mkdir -p $(GEN)/stock
	@$(PY) $(FW)/drivers/eink/tools/extract_tables.py '$(STOCK_IMG)' $(GEN)/stock > /dev/null
	@cp $(GEN)/stock/eink_stock_ref.c $@

# $(1)=out dir $(2)=compiler+flags
define build_host_tests
	@mkdir -p $(1)
	-cd $(FW)/app/test && $(2) $(APP_TEST_FLAGS) $(APP_TEST_SRCS) -o $(1)/test_app
	-cd $(FW)/tests && $(2) $(DRV_TEST_FLAGS) $(DRV_TEST_SRCS) -o $(1)/test_drivers
	-$(2) -std=c99 -I$(FW)/include -I$(FW)/drivers/eink $(FW)/drivers/eink/test/test_render.c \
	  $(FW)/drivers/eink/eink.c $(FW)/drivers/eink/eink_font.c $(GEN)/eink_lut.c -o $(1)/test_render
	$(if $(HAVE_STOCK),-)$(if $(HAVE_STOCK),$(2),@: skipped) -std=c99 -I$(FW)/include -I$(FW)/drivers/eink $(FW)/drivers/eink/test/check_stock.c \
	  $(FW)/drivers/eink/eink_font.c $(GEN)/eink_stock_ref.c -o $(1)/check_stock
endef

HOST_TESTS := test_app:$(FW)/app/test test_drivers:$(FW)/tests test_render:$(FW)$(if $(HAVE_STOCK), check_stock:$(FW))

sanitize: dirs $(GEN)/eink_lut.c $(STOCK_REF)
	@echo "== sanitize: $$($(CLANG) --version | head -1)"
	$(call build_host_tests,$(OUT)/san,$(CLANG) $(SAN) -g -O1)
	@: > $(REPORTS)/sanitize.log; for t in $(HOST_TESTS); do b=$${t%%:*}; d=$${t#*:}; \
	  echo "-- $$b"; [ -x $(OUT)/san/$$b ] || { echo "FINDING sanitize $$b did not build" >> $(REPORTS)/sanitize.log; continue; }; (cd $$d && ASAN_OPTIONS=detect_leaks=$(if $(filter Darwin,$(shell uname)),0,1) \
	  UBSAN_OPTIONS=print_stacktrace=1 $(OUT)/san/$$b) > $(REPORTS)/sanitize-$$b.log 2>&1 \
	  || { echo "FINDING sanitize $$b failed (see sanitize-$$b.log)" >> $(REPORTS)/sanitize.log; }; \
	  tail -2 $(REPORTS)/sanitize-$$b.log; done
	@$(QAPY) findings sanitize $(REPORTS)/sanitize.log $(REPORTS)/sanitize.findings

valgrind: dirs $(GEN)/eink_lut.c $(STOCK_REF)
	@echo "== $$($(VALGRIND) --version) memcheck"
	$(call build_host_tests,$(OUT)/vg,$(HOST_GCC) -g -O1)
	@: > $(REPORTS)/valgrind.log; for t in $(HOST_TESTS); do b=$${t%%:*}; d=$${t#*:}; \
	  echo "-- $$b"; [ -x $(OUT)/vg/$$b ] || { echo "FINDING valgrind $$b did not build" >> $(REPORTS)/valgrind.log; continue; }; (cd $$d && $(VALGRIND) --error-exitcode=99 --leak-check=full \
	  --errors-for-leak-kinds=definite,indirect $(OUT)/vg/$$b) > $(REPORTS)/valgrind-$$b.log 2>&1; \
	  rc=$$?; grep "ERROR SUMMARY" $(REPORTS)/valgrind-$$b.log; \
	  [ $$rc -eq 99 ] && echo "FINDING valgrind $$b memcheck errors" >> $(REPORTS)/valgrind.log; true; done
	@$(QAPY) findings valgrind $(REPORTS)/valgrind.log $(REPORTS)/valgrind.findings

# ============================================================================== fuzzing
FUZZERS := boot_guard gatt_write bthome eink
# the SDK receiver with our SUOTA guard + flash firewall decisions (when they exist in fw/app)
SG_SRCS := $(wildcard $(FW)/app/suota_guard_logic.c) $(wildcard $(FW)/app/flash_fw_logic.c)
ifeq ($(words $(SG_SRCS)),2)
FUZZERS += suota_rx_guard
endif
# the same, linked like the image: real suota_guard.c + flash_fw.c wrappers
FW_GLUE := $(wildcard $(FW)/app/suota_guard.c) $(wildcard $(FW)/app/flash_fw.c)
ifeq ($(words $(SG_SRCS) $(FW_GLUE)),4)
FUZZERS += suota_rx_fw
endif
FZ := $(QA)/fuzz
FUZZ_SRCS_boot_guard := $(FW)/app/boot_guard_logic.c
FUZZ_SRCS_gatt_write := $(FW)/app/app_gatt.c $(FW)/app/app_logic.c $(FW)/lib/bthome/bthome.c
FUZZ_SRCS_bthome     := $(FW)/app/app_logic.c $(FW)/lib/bthome/bthome.c
FUZZ_SRCS_eink       := $(FW)/drivers/eink/eink.c $(FW)/drivers/eink/eink_font.c \
                        $(QA)/stubs/eink_lut_stub.c
SUOTA_SRC := $(SDK)/app_modules/src/app_suotar
FUZZ_MAIN_suota_rx_guard := $(FZ)/fuzz_suota_rx.c
FUZZ_SRCS_suota_rx_guard := $(SUOTA_SRC)/app_suotar.c $(QA)/stubs/suota/app_suotar_task_wrapped.c \
                        $(FW)/app/boot_guard_logic.c $(SG_SRCS)
FUZZ_INC_gatt_write  := -I$(QA)/stubs
FUZZ_INC_suota_rx    := -I$(QA)/stubs/suota -I$(SDK)/app_modules/api \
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
	@{ echo "/* generated from fw/Makefile FLASH_WRAP: GNU ld --wrap emulation for one TU */"; \
	  for f in $$($(MAKE) -s --no-print-directory -C $(FW) -f Makefile -f $(QA)/mk/print.mk \
	  print-FLASH_WRAP); do echo "#define $$f __wrap_$$f"; done; } > $@

fuzz-build-one: $(GEN)/flash_wrap.h
	$(call fuzz_cc,$(H),$(CLANG),$(FUZZ_FLAGS),$(OUT)/fuzz/$(H))
	$(call fuzz_cc,$(H),$(CLANG),-g -O1 $(SAN),$(OUT)/standalone/$(H) $(FZ)/standalone_main.c)

# Each harness: FUZZ_SECONDS, corpus in out/corpus/<h> (seeded from fuzz/seeds/<h>),
# crashes in reports/crashes/<h>/. The receiver harnesses run in fork mode and keep going
# after a violation.
FUZZ_OPTS_suota_rx_guard := -fork=1 -ignore_crashes=1
FUZZ_OPTS_suota_rx_fw := -fork=1 -ignore_crashes=1
fuzz: fuzz-build
	@: > $(REPORTS)/fuzz.log
	@for h in $(FUZZERS); do \
	  mkdir -p $(OUT)/corpus/$$h $(REPORTS)/crashes/$$h; \
	  [ -d $(FZ)/seeds/$$h ] && cp -n $(FZ)/seeds/$$h/* $(OUT)/corpus/$$h/ 2>/dev/null; \
	  echo "== fuzz $$h ($(FUZZ_SECONDS) s)"; opts=; \
	  case $$h in $(foreach f,$(FUZZERS),$(f)$(rparen) opts='$(FUZZ_OPTS_$(f))';;) esac; \
	  $(OUT)/fuzz/$$h -max_total_time=$(FUZZ_SECONDS) -print_final_stats=1 -max_len=4096 \
	    $$opts -artifact_prefix=$(REPORTS)/crashes/$$h/ $(OUT)/corpus/$$h \
	    > $(REPORTS)/fuzz-$$h.log 2>&1; \
	  echo "$$h exit $$?" >> $(REPORTS)/fuzz.log; \
	  grep -E "stat::number_of_executed_units|cov: |INVARIANT|ERROR: " $(REPORTS)/fuzz-$$h.log | sort -u | tail -4; \
	done
	@$(QAPY) findings fuzz $(REPORTS)/crashes $(REPORTS)/fuzz.findings

# Replay every saved crash with the standalone (non-libFuzzer) build: prints the invariant.
repro:
	@for h in $(FUZZERS); do for f in $(REPORTS)/crashes/$$h/crash-*; do [ -f $$f ] || continue; \
	  echo "== $$h $$(basename $$f)"; QA_SUOTA_TRACE=$(TRACE) $(OUT)/standalone/$$h $$f 2>&1 \
	  | grep -E "INVARIANT|runtime error|ERROR|MEM_DEV|PATCH|flash:" | head -40; done; done

# AFL++ (persistent mode via afl-clang-fast -fsanitize=fuzzer), QA image only.
AFL_CC ?= afl-clang-fast
afl: dirs
	@mkdir -p $(OUT)/afl
	@: > $(REPORTS)/afl.log
	@for h in $(FUZZERS); do $(MAKE) -s --no-print-directory -f $(QA)/Makefile afl-one H=$$h; done
	@$(QAPY) findings afl $(REPORTS)/afl-crashes $(REPORTS)/afl.findings

# Host-side SUOTA protocol (tools/ble/suota_proto.py), hypothesis.
pyfuzz: dirs
	@echo "== hypothesis: tools/ble/suota_proto.py"
	-@cd $(REPO)/tools/ble && HYPOTHESIS_MAX_EXAMPLES=$${HYPOTHESIS_MAX_EXAMPLES:-3000} \
	  uv run --quiet --with hypothesis --with pytest python -I -m pytest -q -p no:cacheprovider \
	  --rootdir=$(QA)/fuzz $(QA)/fuzz/fuzz_suota_proto.py > $(REPORTS)/pyfuzz.log 2>&1; \
	  tail -15 $(REPORTS)/pyfuzz.log; \
	  grep -E "^FAILED " $(REPORTS)/pyfuzz.log | sed 's/^FAILED /FINDING /' > $(REPORTS)/pyfuzz.flist; true
	@$(QAPY) findings pyfuzz $(REPORTS)/pyfuzz.flist $(REPORTS)/pyfuzz.findings

# ================================================================================= CBMC
CBMC_CHECKS := --bounds-check --pointer-check --div-by-zero-check --signed-overflow-check \
               --pointer-overflow-check --undefined-shift-check --float-overflow-check
CBMC_BG_PROOFS := proof_write_allowed proof_bit_program proof_counter proof_plan \
                  proof_layout proof_boot_sequence proof_status_encode proof_suota_target \
                  proof_crc_cache
CBMC_FFW_PROOFS := proof_ffw_check proof_ffw_window
CBMC_UNWIND ?= 130
cbmc: dirs
	@: > $(REPORTS)/cbmc.log; : > $(REPORTS)/cbmc.flist
	@echo "== $$($(CBMC) --version | head -1)"
	@for p in $(CBMC_BG_PROOFS); do \
	  printf '%-24s ' $$p; \
	  $(CBMC) $(QA)/cbmc/bg_proofs.c $(FW)/app/boot_guard_logic.c -I$(FW)/app --function $$p \
	    $(CBMC_CHECKS) --unsigned-overflow-check --unwind $(CBMC_UNWIND) --unwinding-assertions \
	    --trace --compact-trace > $(REPORTS)/cbmc-$$p.log 2>&1; \
	  r=$$(grep -E "^VERIFICATION (SUCCESSFUL|FAILED)" $(REPORTS)/cbmc-$$p.log || echo "INCONCLUSIVE (see log)"); \
	  echo "$$r"; echo "$$p: $$r" >> $(REPORTS)/cbmc.log; \
	  grep -E "^\[.*\] .*: FAILURE" $(REPORTS)/cbmc-$$p.log | sed "s/^/FINDING $$p /" >> $(REPORTS)/cbmc.flist; \
	done
	@for p in $(if $(wildcard $(FW)/app/flash_fw_logic.c),$(CBMC_FFW_PROOFS)); do \
	  printf '%-24s ' $$p; \
	  $(CBMC) $(QA)/cbmc/ffw_proofs.c $(FW)/app/flash_fw_logic.c $(FW)/app/boot_guard_logic.c \
	    -I$(FW)/app --function $$p $(CBMC_CHECKS) --unsigned-overflow-check \
	    --unwind $(CBMC_UNWIND) --unwinding-assertions --trace --compact-trace \
	    > $(REPORTS)/cbmc-$$p.log 2>&1; \
	  r=$$(grep -E "^VERIFICATION (SUCCESSFUL|FAILED)" $(REPORTS)/cbmc-$$p.log || echo "INCONCLUSIVE (see log)"); \
	  echo "$$r"; echo "$$p: $$r" >> $(REPORTS)/cbmc.log; \
	  grep -E "^\[.*\] .*: FAILURE" $(REPORTS)/cbmc-$$p.log | sed "s/^/FINDING $$p /" >> $(REPORTS)/cbmc.flist; \
	done
	@$(QAPY) findings cbmc $(REPORTS)/cbmc.flist $(REPORTS)/cbmc.findings

# One AFL++ run (H=): persistent mode via the libFuzzer entry point, fresh output dir.
afl-one: $(GEN)/flash_wrap.h
	@mkdir -p $(OUT)/afl/in-$(H) $(REPORTS)/afl-crashes/$(H)
	@$(call fuzz_cc,$(H),$(AFL_CC),-g -O1 -fsanitize=fuzzer,$(OUT)/afl/$(H).bin) \
	  > $(OUT)/afl/$(H).build.log 2>&1 || { echo "afl: $(H) did not build"; exit 0; }
	@printf 'seed' > $(OUT)/afl/in-$(H)/0; cp $(FZ)/seeds/$(H)/* $(OUT)/afl/in-$(H)/ 2>/dev/null; \
	  run=$(OUT)/afl/run-$(H)-$$(date +%s); echo "== afl $(H) ($(FUZZ_SECONDS) s)"; \
	  AFL_SKIP_CPUFREQ=1 AFL_NO_UI=1 AFL_I_DONT_CARE_ABOUT_MISSING_CRASHES=1 AFL_NO_AFFINITY=1 \
	    AFL_IGNORE_SEED_PROBLEMS=1 timeout $$(($(FUZZ_SECONDS) + 60)) afl-fuzz -V $(FUZZ_SECONDS) \
	    -i $(OUT)/afl/in-$(H) -o $$run -- $(OUT)/afl/$(H).bin > $(REPORTS)/afl-$(H).log 2>&1; \
	  s=$$run/default/fuzzer_stats; : > $(REPORTS)/afl-$(H).stats; \
	  [ -f $$s ] && grep -E "^(execs_done|execs_per_sec|corpus_count|saved_crashes|bitmap_cvg)" $$s \
	    | tr -s ' ' | tee -a $(REPORTS)/afl-$(H).stats; \
	  cp $$run/default/crashes/id:* $(REPORTS)/afl-crashes/$(H)/ 2>/dev/null; true

# ============================================================================= coverage
# gcc --coverage: host tests + every fuzz corpus replayed through the standalone driver.
COV := $(OUT)/cov
# One harness (H=) under gcc --coverage, replayed over its corpus (this OUT's and the native
# one) and its seeds. Clang-only flags are dropped.
cov-one: $(GEN)/flash_wrap.h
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
	-@cd $(FW)/app/test && $(HOST_GCC) --coverage -O0 -g $(APP_TEST_FLAGS) $(APP_TEST_SRCS) \
	  -o $(COV)/tests/test_app && $(COV)/tests/test_app > /dev/null
	-@cd $(FW)/tests && $(HOST_GCC) --coverage -O0 -g $(DRV_TEST_FLAGS) $(DRV_TEST_SRCS) \
	  -o $(COV)/tests/test_drivers && $(COV)/tests/test_drivers > /dev/null
	-@cd $(COV)/tests && $(HOST_GCC) --coverage -O0 -g -std=c99 -I$(FW)/include -I$(FW)/drivers/eink \
	  $(FW)/drivers/eink/test/test_render.c $(FW)/drivers/eink/eink.c $(FW)/drivers/eink/eink_font.c \
	  $(GEN)/eink_lut.c -o $(COV)/tests/test_render && cd $(FW) && $(COV)/tests/test_render > /dev/null
	@for h in $(FUZZERS); do $(MAKE) --no-print-directory -f $(QA)/Makefile cov-one H=$$h; done
	@lcov --quiet --capture --directory $(COV) --rc branch_coverage=1 --ignore-errors inconsistent,unused,mismatch,negative,empty \
	  --output-file $(COV)/all.info >/dev/null
	@lcov --quiet --extract $(COV)/all.info '*/fw/app/*' '*/fw/lib/*' '*/fw/drivers/*' \
	  --exclude '*/test/*' --exclude '*/tests/*' --rc branch_coverage=1 \
	  --ignore-errors unused,empty,inconsistent --output-file $(COV)/fw.info >/dev/null
	@genhtml --quiet --branch-coverage --ignore-errors inconsistent,empty,unused,category \
	  -o $(REPORTS)/coverage-html $(COV)/fw.info >/dev/null 2>&1; true
	@$(QAPY) lcov-summary $(COV)/fw.info $(REPORTS)/coverage.txt

# ============================================================================ baseline
FINDING_FILES = $(wildcard $(REPORTS)/*.findings)
check:
	@$(QAPY) check $(BASELINE) $(FINDING_FILES)

# Native: tools that exist here; the rest via docker-* (see README).
all: cppcheck flawfinder semgrep sanitize fuzz pyfuzz
	-@$(MAKE) --no-print-directory -f $(QA)/Makefile tidy
	@$(MAKE) --no-print-directory -f $(QA)/Makefile check

# ================================================================================ docker
DOCKER_RUN = $(DOCKER) run --rm -v $(REPO):/work -v $(SDK_ROOT):/work/sdk/dialog-6.0.12:ro -w /work/fw/qa
docker-image:
	$(DOCKER) build -t $(QA_IMAGE) $(QA)
docker-analyzer:
	$(DOCKER_RUN) $(BUILD_IMAGE) make -f /work/fw/qa/Makefile analyzer PY='python3 -I' OUT=/work/fw/qa/out/docker
docker-%:
	$(DOCKER_RUN) -e FUZZ_SECONDS=$(FUZZ_SECONDS) $(QA_IMAGE) make -f /work/fw/qa/Makefile $* \
	  OUT=/work/fw/qa/out/docker
docker-all: docker-analyzer
	$(DOCKER_RUN) -e FUZZ_SECONDS=$(FUZZ_SECONDS) $(QA_IMAGE) make -f /work/fw/qa/Makefile \
	  OUT=/work/fw/qa/out/docker cppcheck tidy flawfinder sanitize valgrind fuzz afl cbmc coverage
	-$(MAKE) -f $(QA)/Makefile semgrep pyfuzz
	$(MAKE) -f $(QA)/Makefile check

clean:
	@echo "delete $(OUT) and $(REPORTS) by hand (generated, git-ignored)"
