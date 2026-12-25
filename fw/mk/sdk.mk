# Builds a DA14585 BLE image from our sources and the user's copy of the Dialog SDK
# (6.0.24.1464) with arm-none-eabi-gcc. Included by fw/Makefile.
#
# Set before including:
#   NAME          output basename (e.g. lywsd02-open)
#   OUT_DIR       output directory (absolute)
#   SRCS          our sources (absolute paths, .c)
#   SDK_SRCS      SDK sources on top of the core set below, relative to SDK_ROOT
#   INC_DIRS      our include dirs, searched BEFORE the SDK ones
#   PREINCLUDES   headers force-included into every C file (the SDK config headers)
#   LDS_INC_DIRS  include dirs for preprocessing the linker script
#   DEFS          extra -D flags
#   VERSION       version string for the .img header
#   SDK_EDITS     edit scripts (tools/apply_sdk_edits.py), one SDK file each, applied at
#                 build time to COPIES in $(OUT_DIR)/gen/sdk. The SDK tree is never modified.
#
# Outputs in OUT_DIR: NAME.elf .map .bin .hex .lst .img

FW_ROOT  ?= $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/..)
SDK_ROOT ?= $(abspath $(FW_ROOT)/../sdk/dialog-6.0.24)
SDK      := $(SDK_ROOT)/sdk
MKIMAGE  ?= $(SDK_ROOT)/utilities/mkimage/gcc/mkimage.exe

CROSS   ?= arm-none-eabi-
CC      := $(CROSS)gcc
OBJCOPY := $(CROSS)objcopy
OBJDUMP := $(CROSS)objdump
SIZE    := $(CROSS)size
NM      := $(CROSS)nm

OBJ_DIR := $(OUT_DIR)/obj
# generated rules (SDK_EDITS) come before `all`
.DEFAULT_GOAL := all

# ---------------------------------------------------------------------------
# Include path list: the DA14585 configuration of the SDK's own GCC projects.
# ---------------------------------------------------------------------------
SDK_INC_REL := \
  sdk/app_modules/api \
  sdk/ble_stack/controller/em sdk/ble_stack/controller/llc \
  sdk/ble_stack/controller/lld sdk/ble_stack/controller/llm \
  sdk/ble_stack/ea/api sdk/ble_stack/em/api sdk/ble_stack/hci/api sdk/ble_stack/hci/src \
  sdk/ble_stack/host/att sdk/ble_stack/host/att/attc sdk/ble_stack/host/att/attm \
  sdk/ble_stack/host/att/atts sdk/ble_stack/host/gap sdk/ble_stack/host/gap/gapc \
  sdk/ble_stack/host/gap/gapm sdk/ble_stack/host/gatt sdk/ble_stack/host/gatt/gattc \
  sdk/ble_stack/host/gatt/gattm sdk/ble_stack/host/l2c/l2cc sdk/ble_stack/host/l2c/l2cm \
  sdk/ble_stack/host/smp sdk/ble_stack/host/smp/smpc sdk/ble_stack/host/smp/smpm \
  sdk/ble_stack/profiles \
  sdk/ble_stack/profiles/anc sdk/ble_stack/profiles/anc/ancc/api \
  sdk/ble_stack/profiles/anp sdk/ble_stack/profiles/anp/anpc/api sdk/ble_stack/profiles/anp/anps/api \
  sdk/ble_stack/profiles/bas/basc/api sdk/ble_stack/profiles/bas/bass/api \
  sdk/ble_stack/profiles/bcs sdk/ble_stack/profiles/bcs/bcsc/api sdk/ble_stack/profiles/bcs/bcss/api \
  sdk/ble_stack/profiles/blp sdk/ble_stack/profiles/blp/blpc/api sdk/ble_stack/profiles/blp/blps/api \
  sdk/ble_stack/profiles/bms sdk/ble_stack/profiles/bms/bmsc/api sdk/ble_stack/profiles/bms/bmss/api \
  sdk/ble_stack/profiles/cpp sdk/ble_stack/profiles/cpp/cppc/api sdk/ble_stack/profiles/cpp/cpps/api \
  sdk/ble_stack/profiles/cscp sdk/ble_stack/profiles/cscp/cscpc/api sdk/ble_stack/profiles/cscp/cscps/api \
  sdk/ble_stack/profiles/cts sdk/ble_stack/profiles/cts/ctsc/api sdk/ble_stack/profiles/cts/ctss/api \
  sdk/ble_stack/profiles/custom sdk/ble_stack/profiles/custom/custs/api \
  sdk/ble_stack/profiles/dis/disc/api sdk/ble_stack/profiles/dis/diss/api \
  sdk/ble_stack/profiles/find sdk/ble_stack/profiles/find/findl/api sdk/ble_stack/profiles/find/findt/api \
  sdk/ble_stack/profiles/gatt/gatt_client/api \
  sdk/ble_stack/profiles/glp sdk/ble_stack/profiles/glp/glpc/api sdk/ble_stack/profiles/glp/glps/api \
  sdk/ble_stack/profiles/hogp sdk/ble_stack/profiles/hogp/hogpbh/api \
  sdk/ble_stack/profiles/hogp/hogpd/api sdk/ble_stack/profiles/hogp/hogprh/api \
  sdk/ble_stack/profiles/hrp sdk/ble_stack/profiles/hrp/hrpc/api sdk/ble_stack/profiles/hrp/hrps/api \
  sdk/ble_stack/profiles/htp sdk/ble_stack/profiles/htp/htpc/api sdk/ble_stack/profiles/htp/htpt/api \
  sdk/ble_stack/profiles/lan sdk/ble_stack/profiles/lan/lanc/api sdk/ble_stack/profiles/lan/lans/api \
  sdk/ble_stack/profiles/pasp sdk/ble_stack/profiles/pasp/paspc/api sdk/ble_stack/profiles/pasp/pasps/api \
  sdk/ble_stack/profiles/prox/proxm/api sdk/ble_stack/profiles/prox/proxr/api \
  sdk/ble_stack/profiles/rscp sdk/ble_stack/profiles/rscp/rscpc/api sdk/ble_stack/profiles/rscp/rscps/api \
  sdk/ble_stack/profiles/scpp sdk/ble_stack/profiles/scpp/scppc/api sdk/ble_stack/profiles/scpp/scpps/api \
  sdk/ble_stack/profiles/suota/suotar/api \
  sdk/ble_stack/profiles/tip sdk/ble_stack/profiles/tip/tipc/api sdk/ble_stack/profiles/tip/tips/api \
  sdk/ble_stack/profiles/uds sdk/ble_stack/profiles/uds/udsc/api sdk/ble_stack/profiles/uds/udss/api \
  sdk/ble_stack/profiles/wss sdk/ble_stack/profiles/wss/wssc/api sdk/ble_stack/profiles/wss/wsss/api \
  sdk/ble_stack/rwble sdk/ble_stack/rwble_hl \
  sdk/common_project_files \
  sdk/platform/arch sdk/platform/arch/boot \
  sdk/platform/arch/compiler \
  sdk/platform/arch/ll sdk/platform/arch/main \
  sdk/platform/core_modules/arch_console sdk/platform/core_modules/common/api \
  sdk/platform/core_modules/crypto sdk/platform/core_modules/dbg/api \
  sdk/platform/core_modules/gtl/api sdk/platform/core_modules/gtl/src \
  sdk/platform/core_modules/h4tl/api sdk/platform/core_modules/ke/api \
  sdk/platform/core_modules/ke/src sdk/platform/core_modules/nvds/api \
  sdk/platform/core_modules/rf/api sdk/platform/core_modules/rwip/api \
  sdk/platform/driver/adc sdk/platform/driver/battery sdk/platform/driver/ble \
  sdk/platform/driver/dma sdk/platform/driver/gpio sdk/platform/driver/hw_otpc \
  sdk/platform/driver/i2c sdk/platform/driver/i2c_eeprom sdk/platform/driver/pdm \
  sdk/platform/driver/reg sdk/platform/driver/rtc sdk/platform/driver/spi \
  sdk/platform/driver/spi_flash sdk/platform/driver/syscntl \
  sdk/platform/driver/systick sdk/platform/driver/timer sdk/platform/driver/trng \
  sdk/platform/driver/uart sdk/platform/driver/wkupct_quadec \
  sdk/platform/include sdk/platform/include/CMSIS/5.9.0/CMSIS/Core/Include \
  sdk/platform/system_library/include \
  third_party/hash third_party/rand \
  sdk/platform/utilities/otp_hdr

# ---------------------------------------------------------------------------
# Core SDK source sets (DA14585 target; *_531.c, rf_531.c, ble_arp.c excluded
# exactly like the Eclipse project does).
# ---------------------------------------------------------------------------
# Common to every BLE app (= ble_app_barebone's DA14585 Keil target). Start-up is the C
# file: the assembler ones that the SDK still has put the stack into a section that the
# linker script does not place, which leaves it with size 0 and no message.
# system_library_585_586.c installs the patches for the mask ROM.
SDK_BLE_CORE_SRCS := \
  sdk/platform/arch/boot/startup_DA14585_586.c \
  sdk/platform/arch/boot/system_DA14585_586.c \
  sdk/platform/arch/main/arch_main.c \
  sdk/platform/arch/main/arch_rom.c \
  sdk/platform/arch/main/arch_sleep.c \
  sdk/platform/arch/main/arch_system.c \
  sdk/platform/arch/main/hardfault_handler.c \
  sdk/platform/arch/main/jump_table.c \
  sdk/platform/arch/main/nmi_handler.c \
  sdk/platform/system_library/src/DA14585_586/system_library_585_586.c \
  sdk/platform/core_modules/arch_console/arch_console.c \
  sdk/platform/core_modules/nvds/src/nvds.c \
  sdk/platform/core_modules/rf/src/rf_585.c \
  sdk/platform/core_modules/rwip/src/rwip.c \
  sdk/ble_stack/rwble/rwble.c \
  sdk/platform/driver/adc/adc_58x.c \
  sdk/platform/driver/battery/battery.c \
  sdk/platform/driver/dma/dma.c \
  sdk/platform/driver/gpio/gpio.c \
  sdk/platform/driver/hw_otpc/hw_otpc_58x.c \
  sdk/platform/driver/i2c/i2c.c \
  sdk/platform/driver/i2c_eeprom/i2c_eeprom.c \
  sdk/platform/driver/spi/spi_58x.c \
  sdk/platform/driver/spi_flash/spi_flash.c \
  sdk/platform/driver/syscntl/syscntl.c \
  sdk/platform/driver/trng/trng.c \
  sdk/platform/driver/uart/uart.c \
  sdk/platform/driver/wkupct_quadec/wkupct_quadec.c \
  sdk/platform/utilities/otp_hdr/otp_hdr.c \
  third_party/hash/hash.c \
  third_party/rand/chacha20.c \
  sdk/ble_stack/profiles/prf.c \
  sdk/ble_stack/profiles/prf_utils.c \
  sdk/ble_stack/profiles/dis/diss/src/diss.c \
  sdk/ble_stack/profiles/dis/diss/src/diss_task.c \
  sdk/app_modules/src/app_common/app.c \
  sdk/app_modules/src/app_common/app_msg_utils.c \
  sdk/app_modules/src/app_common/app_task.c \
  sdk/app_modules/src/app_common/app_utils.c \
  sdk/app_modules/src/app_default_hnd/app_default_handlers.c \
  sdk/app_modules/src/app_diss/app_diss.c \
  sdk/app_modules/src/app_diss/app_diss_task.c \
  sdk/app_modules/src/app_easy/app_easy_msg_utils.c \
  sdk/app_modules/src/app_easy/app_easy_security.c \
  sdk/app_modules/src/app_easy/app_easy_timer.c \
  sdk/app_modules/src/app_entry/app_entry_point.c \
  sdk/app_modules/src/app_sec/app_security.c \
  sdk/app_modules/src/app_sec/app_security_task.c \
  sdk/app_modules/src/app_bond_db/app_bond_db.c

# ---------------------------------------------------------------------------
# Flags (Eclipse: -Os -g3 -fmessage-length=0 -fsigned-char -ffunction-sections
# -fdata-sections -Wall, newlib-nano + nosys, --gc-sections).
# ---------------------------------------------------------------------------
ARCH_FLAGS := -mcpu=cortex-m0 -mthumb
OPT_FLAGS  ?= -Os -g3
CFLAGS_COMMON := $(ARCH_FLAGS) $(OPT_FLAGS) -fmessage-length=0 -fsigned-char \
  -ffunction-sections -fdata-sections -Wall $(SDK_GCC_COMPAT_FLAGS)

INC_FLAGS := $(addprefix -I,$(INC_DIRS)) $(addprefix -I$(SDK_ROOT)/,$(SDK_INC_REL))
PRE_FLAGS := $(addprefix -include ,$(PREINCLUDES))

CFLAGS   := $(CFLAGS_COMMON) $(DEFS) $(INC_FLAGS) $(PRE_FLAGS) $(EXTRA_CFLAGS)
DEPFLAGS  = -MMD -MP

# Two warnings of GCC about the SDK's app_task.c, both harmless: -Warray-bounds on
# app_env[conidx] with one connection (DEV_DEBUG=1 only), -Wcomment on a comment that ends in
# a backslash. Our own sources keep the full -Wall set.
SDK_WARN_QUIET ?= -Wno-array-bounds -Wno-comment
$(OBJ_DIR)$(SDK_ROOT)/%.o: CFLAGS += $(SDK_WARN_QUIET)

LDS_SRC   := $(SDK)/common_project_files/ldscripts/ldscript_DA14585_586.lds.S
CORE_SRCS := $(SDK_BLE_CORE_SRCS)
LIBS      := -L$(SDK)/platform/system_library/output/Keil_5 -l:da14585_586.lib
# ROM symbol table, INCLUDEd by the linker script; ROM_FUNCS gives its functions a type
ROM_SYMS  := $(SDK)/common_project_files/misc/da14585_symbols.lds

# ---------------------------------------------------------------------------
# Build-time SDK edits: changed copies in $(SDK_EDIT_DIR).
# ---------------------------------------------------------------------------
SDK_EDIT_DIR  := $(OUT_DIR)/gen/sdk
SDK_EDIT_TOOL := $(FW_ROOT)/tools/apply_sdk_edits.py
sdk_edit_target = $(strip $(shell sed -n 's|^target: *||p' $(1)))
SDK_EDITED := $(foreach e,$(SDK_EDITS),$(call sdk_edit_target,$(e)))
ifneq ($(words $(sort $(SDK_EDITED))),$(words $(SDK_EDITS)))
  $(error SDK_EDITS: every edit script needs its own "target: sdk/..." file ($(SDK_EDITED)))
endif

# (-Wno-extra: the copies lie below fw/, but -Wextra there is for our own code)
define SDK_EDIT_RULE
$(SDK_EDIT_DIR)/$(2): $(SDK_ROOT)/$(2) $(1) $(SDK_EDIT_TOOL)
	@mkdir -p $$(dir $$@)
	@echo "  EDIT $$(notdir $$@) ($$(notdir $(1)))"
	@python3 -I $(SDK_EDIT_TOOL) $(1) $(SDK_ROOT)/$(2) $$@
$(OBJ_DIR)$(SDK_EDIT_DIR)/$(basename $(2)).o: CFLAGS += $$(SDK_WARN_QUIET) -Wno-extra -I$(SDK_ROOT)/$(patsubst %/,%,$(dir $(2)))
endef
$(foreach e,$(SDK_EDITS),$(eval $(call SDK_EDIT_RULE,$(e),$(call sdk_edit_target,$(e)))))

# an edited linker script replaces the SDK one
LDS_SDK_REL := $(patsubst $(SDK_ROOT)/%,%,$(LDS_SRC))
ifneq ($(filter $(LDS_SDK_REL),$(SDK_EDITED)),)
  LDS_SRC := $(SDK_EDIT_DIR)/$(LDS_SDK_REL)
  LDS_EXTRA_INC := -I$(SDK)/common_project_files/ldscripts
endif

LDS := $(OUT_DIR)/$(notdir $(basename $(LDS_SRC)))
LDFLAGS := $(ARCH_FLAGS) -Wl,--gc-sections --specs=nano.specs --specs=nosys.specs \
  -Wl,--no-wchar-size-warning -Wl,-Map=$(OUT_DIR)/$(NAME).map -Wl,--cref \
  -L$(dir $(ROM_SYMS)) -T $(LDS) $(EXTRA_LDFLAGS)

SDK_ALL_REL := $(CORE_SRCS) $(SDK_SRCS)
ALL_SRCS := $(addprefix $(SDK_ROOT)/,$(filter-out $(SDK_EDITED),$(SDK_ALL_REL))) \
            $(addprefix $(SDK_EDIT_DIR)/,$(filter $(SDK_EDITED),$(SDK_ALL_REL))) \
            $(abspath $(SRCS))
# Object path mirrors the absolute source path, so the basename is kept
# (the linker script places *jump_table.o(heap_*) sections by file name).
OBJS := $(patsubst %,$(OBJ_DIR)%.o,$(basename $(ALL_SRCS)))
DEPS := $(OBJS:.o=.d)

ELF := $(OUT_DIR)/$(NAME).elf
BIN := $(OUT_DIR)/$(NAME).bin
HEX := $(OUT_DIR)/$(NAME).hex
LST := $(OUT_DIR)/$(NAME).lst
IMG := $(OUT_DIR)/$(NAME).img
VER := $(OUT_DIR)/$(NAME)_version.h

TARGETS := $(ELF) $(BIN) $(HEX) $(LST) $(IMG)

.PHONY: all clean size
all: $(TARGETS) size

# The options of this build. The file changes only when they do, and everything that is
# compiled depends on it, and the linker script: a plain `make` after e.g. DIAG_DUMP=1 in the
# same OUT_DIR rebuilds. Above both rules: make expands prerequisites where it reads them.
FLAGS_STAMP := $(OUT_DIR)/build-flags
.PHONY: FORCE
FORCE:
$(FLAGS_STAMP): FORCE | $(OUT_DIR)
	@printf '%s\n' '$(subst ','\'',$(CC) $(CFLAGS) $(DEFS))' > $@.new
	@cmp -s $@.new $@ && rm -f $@.new || mv $@.new $@

# Linker script: preprocess the SDK .lds.S like Eclipse's makefile.targets
# ("$(CC) -I config -I common_project_files -E -P -c x.lds.S -o x.lds").
$(LDS): $(LDS_SRC) $(MAKEFILE_LIST) $(FLAGS_STAMP) | $(OUT_DIR)
	$(CC) $(addprefix -I,$(LDS_INC_DIRS)) -I$(SDK)/common_project_files $(LDS_EXTRA_INC) $(DEFS) -MMD -MP -MT $@ -MF $@.d -E -P -c $< -o $@

$(OBJ_DIR)/%.o: /%.c $(MAKEFILE_LIST) $(FLAGS_STAMP)
	@mkdir -p $(dir $@)
	@echo "  CC   $(notdir $<)"
	@$(CC) $(CFLAGS) $(DEPFLAGS) -c $< -o $@

# binutils 2.44 warns about every call to an absolute symbol that is not marked as a function
ROM_FUNCS := $(OUT_DIR)/gen/rom_symbols.o
$(ROM_FUNCS): $(ROM_SYMS) $(FW_ROOT)/tools/rom_symbols.py $(FLAGS_STAMP)
	@mkdir -p $(dir $@)
	@python3 -I $(FW_ROOT)/tools/rom_symbols.py $(ROM_SYMS) $(@:.o=.s)
	@$(CC) $(ARCH_FLAGS) -c $(@:.o=.s) -o $@

$(ELF): $(OBJS) $(ROM_FUNCS) $(LDS) $(ROM_SYMS)
	@echo "  LD   $(notdir $@)"
	@$(CC) $(LDFLAGS) -o $@ $(OBJS) $(ROM_FUNCS) -Wl,--start-group $(LIBS) -lc -lgcc -lnosys -Wl,--end-group

# The Xiaomi secondary bootloader loads the code to SysRAM 0x07FC0000 and runs itself
# from 0x07FD6000: code longer than 0x16000 (90112) bytes overwrites it (no boot, no
# fallback). docs/behaviour.md "Secondary bootloader"; BG_MAX_CODE_SIZE.
MAX_CODE_SIZE ?= 90112
$(BIN): $(ELF)
	$(OBJCOPY) -O binary $< $@
	@n=$$(wc -c < $@); if [ $$n -gt $(MAX_CODE_SIZE) ]; then \
	  echo "error: $(notdir $@) is $$n bytes > $(MAX_CODE_SIZE): the secondary bootloader" \
	       "could not load it (it would overwrite itself at 0x07FD6000)" >&2; rm -f $@; exit 1; fi

$(HEX): $(ELF)
	$(OBJCOPY) -O ihex $< $@

$(LST): $(ELF)
	@$(OBJDUMP) -d -h -t $< > $@

# mkimage reads "#define SDK_VERSION" / "#define SDK_VERSION_DATE" from a
# header; generate one from VERSION (max 15 chars in the image header). The date is a
# placeholder that mkimage insists on: the header tool below writes the time stamp.
$(VER): $(MAKEFILE_LIST) $(FLAGS_STAMP) | $(OUT_DIR)
	@printf '#define SDK_VERSION "%s"\n#define SDK_VERSION_DATE "2000-01-01 00:00"\n' '$(VERSION)' > $@

# The header tool writes the time stamp whenever the image is made: a SUOTA receiver refuses an
# image with the version and time stamp of the one in the target bank, whatever its code.
# mkimage also leaves a 0x00 among the header bytes that the boot guard counts in: repaired and
# checked before the file gets its final name.
IMG_HDR_TOOL := $(FW_ROOT)/tools/fix_image_header.py
IMG_HDR_TEST := $(FW_ROOT)/tools/test_fix_image_header.py
$(IMG): $(BIN) $(VER) $(IMG_HDR_TOOL) $(IMG_HDR_TEST)
	@python3 -I $(IMG_HDR_TEST)
	@rm -f $@ $@.new
	$(MKIMAGE) single $(BIN) $(VER) $@.new
	@python3 -I $(IMG_HDR_TOOL) $@.new
	@chmod 644 $@.new   # mkimage creates it 0600: unreadable outside a container that runs as root
	@mv $@.new $@

size: $(ELF)
	@$(SIZE) -A -x $< | awk '$$2 != "0x0" || NR<3'
	@$(SIZE) $<

$(OUT_DIR):
	@mkdir -p $@

clean:
	rm -rf $(OUT_DIR)

-include $(DEPS) $(LDS).d
