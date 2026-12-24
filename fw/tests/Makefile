# Host unit tests for portable drivers and the BTHome encoder.
CC ?= cc
FW := ..
CFLAGS := -std=c99 -Wall -Wextra -Werror -O1 -g -I$(FW)/include -I$(FW)/drivers/shtc3 \
          -I$(FW)/drivers/bm8563 -I$(FW)/lib/bthome -I.
SRCS := test_main.c hal_stub.c $(FW)/drivers/shtc3/shtc3.c $(FW)/drivers/bm8563/bm8563.c \
        $(FW)/lib/bthome/bthome.c

.PHONY: test clean
test: test_runner
	./test_runner

test_runner: $(SRCS) hal_stub.h
	$(CC) $(CFLAGS) $(SRCS) -o $@

clean:
	rm -f test_runner
