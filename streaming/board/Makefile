CC ?= cc
CFLAGS ?= -O2 -g
WARN = -std=c11 -Wall -Wextra -Werror -Wpedantic
.PHONY: all test clean kernel
all: crx-send
crx-send: src/crx_send.c include/coherent_rx.h
	$(CC) $(CFLAGS) $(WARN) -Iinclude src/crx_send.c -o $@
test: crx-send
	python3 -m unittest discover -s tests -v
kernel:
	$(MAKE) -C kernel
clean:
	rm -f crx-send
