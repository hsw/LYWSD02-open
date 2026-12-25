# LYWSD02-open firmware (DA14585) — GCC build on top of the Dialog SDK 6.0.24.
#
#   docker run --rm -v <repo>:/work lywsd02-build make -C /work/fw            # firmware
#
# Variants: `make` = FULL production image (DEV_DEBUG=0: watchdog/fault -> reset).
#           `make MINIMAL=1` = recovery image "LYWSD02-rec": BLE, SUOTA, boot guard,
#           vendor service (BOOT_STATUS, CONTROL, DIAG, DUMP), flash firewall,
#           watchdog; no RTC/sensor/e-ink code (out-min/lywsd02-rec.*).
#           No image logs on UART2 unless built with UART_LOG=1.
# Options: VERSION=x.y.z  DEV_DEBUG=1 (SDK development mode, never for the device)
#          UART_LOG=1 (debug build: arch_printf log on UART2 TX = P0_4, 115200 8N1; FULL
#          and its test variants only; the UART is re-initialised on every wake and each
#          line keeps the chip active until sent, so not for daily use)
#          NO_PRINTF=1 (no log even with UART_LOG=1)
#          I2C_KHZ=100|400  FLASH_DEEP_PD=0|1 (app_diag.h)  V=1 (verbose)
#          OUT_DIR=<dir> (separate output directory)
#          DIAG_DUMP=1 (FULL with the unauthenticated DUMP characteristics; MINIMAL
#          always has them)
#          RECOVERY_TEST=1 (test image: CONTROL "FAULT" hangs the CPU -> watchdog reset,
#          to exercise the crash counter / safe mode on the device; never for daily use)
#          EINK_TEST=1 (FULL test image "x.y.z-einktest": EINK_TEST characteristic for raw
#          e-ink jobs, live display experiments; never for daily use)
# Outputs: out/lywsd02-open.{elf,map,bin,hex,lst,img}

FW_ROOT  := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
SDK_ROOT ?= $(abspath $(FW_ROOT)/../sdk/dialog-6.0.24)

MINIMAL ?= 0
EINK_TEST ?= 0
ifeq ($(MINIMAL)$(EINK_TEST),11)
  $(error EINK_TEST=1 needs the FULL image (MINIMAL has no display code))
endif
ifeq ($(EINK_TEST),1)
  VERSION ?= 0.1.0-einktest
endif
ifeq ($(MINIMAL),1)
  NAME    := lywsd02-rec
  VERSION ?= 0.1.0-rec
  OUT_DIR := $(FW_ROOT)/out-min
  # the UART TX pin is not driven in the recovery image
  ifeq ($(UART_LOG),1)
    $(error UART_LOG=1 needs the FULL image (MINIMAL never drives the UART TX pin))
  endif
else
  NAME    := lywsd02-open
  VERSION ?= 0.1.0
  OUT_DIR := $(FW_ROOT)/out
endif

# E-ink waveform tables: the vendored copy in third_party/xiaomi-lywsd02-waveforms
# (not MIT, see its LICENSE and WHENCE) when present, otherwise extracted from the
# stock Xiaomi image at build time. The stock image is also needed by eink-check
# (stock font/wiring tables, and the vendored LUTs compared with a fresh extraction).
STOCK_IMG ?= $(abspath $(FW_ROOT)/../stock/chameleon_plus_wf.img)
EINK_WAVE_DIR := $(FW_ROOT)/third_party/xiaomi-lywsd02-waveforms
GEN_DIR   := $(OUT_DIR)/gen

# --- our sources --------------------------------------------------------------
# fw/drivers/** and fw/lib/** are optional (other modules); host-side unit
# tests under */test/, */tests/ or */host/ are not part of the target build.
find_srcs = $(shell [ -d $(1) ] && find $(1) -name '*.c' \
              -not -path '*/test/*' -not -path '*/tests/*' -not -path '*/host/*' | sort)
find_incs = $(shell [ -d $(1) ] && find $(1) -name '*.h' \
              -not -path '*/test/*' -not -path '*/tests/*' -not -path '*/host/*' \
              -exec dirname {} \; | sort -u)

ifeq ($(MINIMAL),1)
# recovery image: no application core, drivers, HAL or e-ink tables
SRCS := $(filter-out $(FW_ROOT)/app/app_main.c,$(wildcard $(FW_ROOT)/app/*.c))
INC_DIRS := $(FW_ROOT)/config $(FW_ROOT)/include $(FW_ROOT)/app
else
SRCS := $(wildcard $(FW_ROOT)/app/*.c $(FW_ROOT)/hal/*.c) \
        $(call find_srcs,$(FW_ROOT)/drivers) \
        $(call find_srcs,$(FW_ROOT)/lib) \
        $(GEN_DIR)/eink_lut.c

INC_DIRS := $(FW_ROOT)/config $(FW_ROOT)/include $(FW_ROOT)/app $(FW_ROOT)/hal \
            $(call find_incs,$(FW_ROOT)/drivers) $(call find_incs,$(FW_ROOT)/lib)
endif

PREINCLUDES  := da1458x_config_basic.h da1458x_config_advanced.h user_config.h
LDS_INC_DIRS := $(FW_ROOT)/config $(FW_ROOT)/include

# --- SDK modules on top of the core BLE set (mk/sdk.mk) -------------------------
SDK_SRCS := \
  sdk/app_modules/src/app_suotar/app_suotar.c \
  sdk/app_modules/src/app_suotar/app_suotar_task.c \
  sdk/ble_stack/profiles/suota/suotar/src/suotar.c \
  sdk/ble_stack/profiles/suota/suotar/src/suotar_task.c \
  sdk/platform/driver/systick/systick.c \
  sdk/app_modules/src/app_custs/app_customs.c \
  sdk/app_modules/src/app_custs/app_customs_common.c \
  sdk/app_modules/src/app_custs/app_customs_task.c \
  sdk/ble_stack/host/att/attm/attm_db_128.c \
  sdk/ble_stack/profiles/custom/custom_common.c \
  sdk/ble_stack/profiles/custom/custs/src/custs1.c \
  sdk/ble_stack/profiles/custom/custs/src/custs1_task.c

# DUMP (read-only memory dump, no authentication): MINIMAL always, FULL only with
# an explicit DIAG_DUMP=1
DIAG_DUMP ?= 0
RECOVERY_TEST ?= 0
DEFS := -DFW_VERSION='"$(VERSION)"' -DAPP_MINIMAL=$(if $(filter 1,$(MINIMAL)),1,0) \
        -DAPP_DIAG_DUMP=$(if $(filter 1,$(MINIMAL) $(DIAG_DUMP)),1,0) \
        -DAPP_RECOVERY_TEST=$(if $(filter 1,$(RECOVERY_TEST)),1,0)
# only defined for the test image, so production compile lines stay unchanged
ifeq ($(EINK_TEST),1)
  DEFS += -DAPP_EINK_TEST=1
endif
ifeq ($(DEV_DEBUG),1)
  DEFS += -DLYWSD02_DEV_DEBUG
endif
# battery % in the lower-left field of the panel, which stock leaves blank: off unless BATT_PCT=1
BATT_PCT ?= 0
ifeq ($(BATT_PCT)$(filter 1,$(MINIMAL)),1)
  DEFS += -DAPP_SHOW_BATT_PCT=1
endif
# UART2 log: off unless UART_LOG=1 (release images carry DIAG/BOOT_STATUS over BLE instead)
UART_LOG ?= 0
ifneq ($(UART_LOG),1)
  NO_PRINTF := 1
endif
ifeq ($(NO_PRINTF),1)
  DEFS += -DLYWSD02_NO_PRINTF
endif
ifneq ($(FLASH_DEEP_PD),)
  DEFS += -DAPP_FLASH_USE_DEEP_PD=$(FLASH_DEEP_PD)
endif
ifneq ($(I2C_KHZ),)
  DEFS += -DHAL_I2C_SPEED_KHZ=$(I2C_KHZ)
endif

# --- flash firewall (app/flash_fw.c, app/suota_guard.c) ---------------------------
# Every call from another translation unit to a mutating SPI-flash driver function goes
# to __wrap_<fn> (the policy check); spi_flash.c's internal calls stay internal. The
# chip-size setters (kept at 0x80000) and the reads (bounded to 0x80000: the driver's
# length clamp underflows above chip_size) are wrapped as well. The SDK
# SUOTA receiver entry points called by its task are wrapped too (app/suota_guard.c).
# tools/check_flash_wrap.py verifies the linked ELF: no call or address reference to
# the real functions from outside spi_flash.c and the wrappers, and WRAP_USERS use theirs.
FLASH_WRAP := spi_flash_page_erase spi_flash_block_erase spi_flash_block_erase_no_wait \
  spi_flash_chip_erase spi_flash_chip_erase_forced \
  spi_flash_page_program spi_flash_page_program_buffer spi_flash_page_program_dma \
  spi_flash_write_data spi_flash_write_data_buffer spi_flash_write_data_dma \
  spi_flash_page_fill spi_flash_fill \
  spi_flash_write_status_reg spi_flash_write_status_config_reg \
  spi_flash_configure_memory_protection spi_flash_set_power_mode \
  spi_flash_set_write_enable spi_flash_write_enable_volatile \
  spi_flash_configure_env spi_flash_auto_detect spi_flash_enable \
  spi_flash_enable_with_autodetect \
  spi_flash_read_data spi_flash_read_data_buffer spi_flash_read_data_dma
SUOTA_WRAP := app_suotar_read_mem app_suotar_img_hdlr
# The ROM's handler of received ATT PDUs, which the ROM calls through the SDK's jump table:
# app/att_filter.c refuses prepared writes in front of it.
ATT_WRAP := atts_l2cc_pdu_recv_handler_func
# who must reach the wrappers of the last two lists: the SUOTAR task's handlers of MEM_DEV and
# PATCH_DATA, and one entry of the jump table, given by its name in the SDK's list of them
WRAP_USERS := app_suotar_read_mem:suotar_patch_mem_dev_ind_handler \
  app_suotar_img_hdlr:suotar_patch_data_ind_handler \
  atts_l2cc_pdu_recv_handler_func:rom_func_addr_table_var:atts_l2cc_pdu_recv_handler_func_pos
EXTRA_LDFLAGS += $(foreach f,$(FLASH_WRAP) $(SUOTA_WRAP) $(ATT_WRAP),-Wl,--wrap=$(f))

# --- SDK fixes applied at build time to copies in $(OUT_DIR)/gen/sdk (mk/sdk.mk) ----
#   02 app_task.c: every error completion of a GAPC command is ASSERT_WARNING, not
#      ASSERT_ERROR (= watchdog reset in production). The SDK tolerates only a disconnect
#      with 0x43; the ROM answers one that races the peer's with 0x9C
#   03 ldscript_DA14585_586.lds.S: copy and zero table lengths in words, as the start-up
#      code reads them; retention_mem_area_uninit (app_diag.c reset-cause marks) and the
#      stack below the bootloader's RAM; size and overlap checks
#   04 suotar_task.c: writes of the wrong length to MEM_DEV, GPIO_MAP, PATCH_LEN and the
#      status configuration are refused (the task read 4/2 value bytes whatever was written)
#   05 app_suotar.c: the reserved bytes of an uploaded image header are stored as 0xFF (the
#      boot guard keeps its marks there); no #warning about the bank selection
SDK_EDITS := $(sort $(wildcard $(FW_ROOT)/sdk-edits/*.edit))

include $(FW_ROOT)/mk/sdk.mk

WRAP_CHECK := $(FW_ROOT)/tools/check_flash_wrap.py
RAM_CHECK  := $(FW_ROOT)/tools/check_ram_layout.py
RAM_CHECK_TEST := $(FW_ROOT)/tools/test_check_ram_layout.py
# the one definition, which the start-up file and the linker script read too
STACK_SIZE := $(shell sed -n 's/^\#define STACK_SIZE  *(\(.*\))$$/\1/p' $(FW_ROOT)/config/da1458x_config_advanced.h)
# Both checks come before every file that can be flashed, also when only that file is asked for;
# one that fails leaves none, not even of an earlier build.
CHECKED := $(OUT_DIR)/checked
$(BIN) $(HEX) $(IMG): $(CHECKED)
# RAM check: stack, start-up tables, uninit retention area, fault handlers; first the tests of
# the check itself
$(CHECKED): $(ELF) $(WRAP_CHECK) $(RAM_CHECK) $(RAM_CHECK_TEST)
	@rm -f $@ $(BIN) $(HEX) $(IMG)
	@python3 -I $(RAM_CHECK_TEST)
	@python3 -I $(RAM_CHECK) --stack-size $(STACK_SIZE) $(ELF)
	@python3 -I $(WRAP_CHECK) --objdump $(OBJDUMP) --nm $(CROSS)nm --map $(OUT_DIR)/$(NAME).map \
	  --sdk-source $(SDK_ROOT)/sdk/platform/driver/spi_flash/spi_flash.c \
	  --entries $(SDK_ROOT)/sdk/platform/arch/user_config_defs.h \
	  $(ELF) $(FLASH_WRAP) -- $(WRAP_USERS)
	@touch $@

# E-ink waveform sets: the vendored copy if present, else generated from STOCK_IMG.
# The font / wiring / icon tables are hand-authored (drivers/eink/eink_font.c);
# their stock copy (eink_stock_ref.c) always comes from STOCK_IMG.
EINK_GEN := $(FW_ROOT)/drivers/eink/tools/extract_tables.py
EINK_STOCK_GEN := $(GEN_DIR)/stock
NEED_STOCK_IMG = @test -f '$(STOCK_IMG)' || { echo "error: stock firmware image '$(STOCK_IMG)' not found; set STOCK_IMG=<path to chameleon_plus_wf.img> ($(1))" >&2; exit 1; }

$(EINK_STOCK_GEN)/eink_lut.c $(EINK_STOCK_GEN)/eink_stock_ref.c: $(wildcard $(STOCK_IMG)) $(EINK_GEN)
	$(call NEED_STOCK_IMG,needed to extract the e-ink tables)
	@mkdir -p $(EINK_STOCK_GEN)
	@echo "  GEN  e-ink tables (from $(notdir $(STOCK_IMG)))"
	@python3 -I $(EINK_GEN) '$(STOCK_IMG)' $(EINK_STOCK_GEN)

ifneq ($(wildcard $(EINK_WAVE_DIR)/eink_lut.c),)
$(GEN_DIR)/eink_lut.c: $(EINK_WAVE_DIR)/eink_lut.c
	@mkdir -p $(GEN_DIR)
	@echo "  CP   eink_lut.c (vendored, third_party/xiaomi-lywsd02-waveforms)"
	@cp $< $@
else
$(GEN_DIR)/eink_lut.c: $(EINK_STOCK_GEN)/eink_lut.c
	@cp $< $@
endif
$(GEN_DIR)/eink_stock_ref.c: $(EINK_STOCK_GEN)/eink_stock_ref.c
	@cp $< $@

EINK_HOST_CC = gcc -std=c99 -Wall -Wextra -I$(FW_ROOT)/include -I$(FW_ROOT)/drivers/eink
EINK_DIR := $(FW_ROOT)/drivers/eink

# host unit test of the e-ink driver, plus the check that eink_font.c equals the stock tables
.PHONY: eink-test eink-check
# (run twice: as in the production build, and with the EINK_TEST=1 test jobs)
eink-test: $(GEN_DIR)/eink_lut.c
	$(EINK_HOST_CC) -o $(GEN_DIR)/test_render $(EINK_DIR)/test/test_render.c \
	  $(EINK_DIR)/eink.c $(EINK_DIR)/eink_font.c $(GEN_DIR)/eink_lut.c
	$(GEN_DIR)/test_render
	$(EINK_HOST_CC) -DAPP_EINK_TEST=1 -o $(GEN_DIR)/test_render_tjob $(EINK_DIR)/test/test_render.c \
	  $(EINK_DIR)/eink.c $(EINK_DIR)/eink_font.c $(GEN_DIR)/eink_lut.c
	$(GEN_DIR)/test_render_tjob

eink-check: $(GEN_DIR)/eink_stock_ref.c $(EINK_STOCK_GEN)/eink_lut.c
	$(EINK_HOST_CC) -o $(GEN_DIR)/check_stock $(EINK_DIR)/test/check_stock.c \
	  $(EINK_DIR)/eink_font.c $(GEN_DIR)/eink_stock_ref.c
	$(GEN_DIR)/check_stock
	@if [ -f '$(EINK_WAVE_DIR)/eink_lut.c' ]; then \
	  cmp '$(EINK_WAVE_DIR)/eink_lut.c' '$(EINK_STOCK_GEN)/eink_lut.c' && \
	  echo "eink-check: vendored waveforms equal a fresh extraction from $(notdir $(STOCK_IMG))"; \
	fi

# stricter warnings for our own code only (SDK sources stay at the Eclipse -Wall)
$(OBJ_DIR)$(FW_ROOT)/%.o: CFLAGS += -Wextra -Wno-unused-parameter -Wno-expansion-to-defined
