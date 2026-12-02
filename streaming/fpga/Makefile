RTL := $(wildcard rtl/*.sv)
.PHONY: test lint build

test:
	@set -e; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	for bench in core csr; do \
	  iverilog -g2012 -s tb_$$bench -o "$$tmp/$$bench" $(RTL) sim/tb_$$bench.sv; \
	  vvp "$$tmp/$$bench"; \
	done
	python3 sim/test_filter.py
	python3 sim/test_frames.py
	python3 sim/test_analog.py

lint:
	verilator --lint-only --top-module coherent_rx $(RTL)

# UPSTREAM must be the exact pinned checkout (see README).
# Run in a separate work directory to isolate all Vivado-generated files.
build:
	@test -n "$(UPSTREAM)" || (echo 'Set UPSTREAM=/path/to/RFSoC-MTS'; exit 1)
	@mkdir -p build
	cd build && vivado -mode batch -source ../build.tcl -tclargs "$(abspath $(UPSTREAM))" 8
