# Host unit tests for the pure application logic (app_logic.c, boot_guard_logic.c,
# flash_fw_logic.c, suota_guard_logic.c, recovery_logic.c),
# plus the static GATT database check against the linked firmware.
#   docker run --rm -v <repo>:/work lywsd02-build make -C /work/fw/app/test test
#   docker run --rm -v <repo>:/work lywsd02-build make -C /work/fw/app/test gatt   # needs fw/out
#   ... gatt OUT=/work/fw/out-einktest EINK_TEST=1     # the e-ink test image
CC  ?= cc
APP := ..
FW  := ../..
# APP_EINK_TEST=1: also the EINK_TEST request parser (compiled out of production images)
CFLAGS := -std=c99 -Wall -Wextra -Werror -O1 -g -I$(APP) -I$(FW)/lib/bthome -DAPP_EINK_TEST=1
SRCS := test_app.c $(APP)/app_logic.c $(APP)/boot_guard_logic.c $(APP)/flash_fw_logic.c \
        $(APP)/suota_guard_logic.c $(APP)/recovery_logic.c $(FW)/lib/bthome/bthome.c
OUT ?= $(FW)/out
OUT_MIN ?= $(FW)/out-min

.PHONY: test gatt gatt-min clean
test: test_app
	./test_app

test_app: $(SRCS) $(APP)/app_logic.h $(APP)/boot_guard_logic.h $(APP)/flash_fw_logic.h \
          $(APP)/suota_guard_logic.h $(APP)/recovery_logic.h
	$(CC) $(CFLAGS) $(SRCS) -o $@

gatt:
	python3 -I gatt_dump.py $(OUT)/lywsd02-open.elf $(OUT)/lywsd02-open.bin --expect-dump $(if $(filter 1,$(DIAG_DUMP)),yes,no) \
	  --expect-einktest $(if $(filter 1,$(EINK_TEST)),yes,no)

gatt-min:   # needs fw/out-min (make MINIMAL=1)
	python3 -I gatt_dump.py $(OUT_MIN)/lywsd02-rec.elf $(OUT_MIN)/lywsd02-rec.bin --expect-dump yes \
	  --expect-einktest no

clean:
	rm -f test_app
