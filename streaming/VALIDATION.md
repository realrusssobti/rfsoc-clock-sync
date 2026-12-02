# Local validation and remaining build gate

Validated locally on 2026-12-01. No RFSoC was programmed or clock configuration
changed on a board during this implementation.

`make -C streaming test` passed:

- 13 native C sender tests, compiled with `-Wall -Wextra -Werror -Wpedantic`.
  These include fragmentation, exact 64-bit identities, malformed metadata,
  missing data, slow/disconnected receivers, and final-health approval/rejection.
- Five FPGA simulation checks: acquisition/framing/fault behavior, AXI-Lite
  control, CIC versus an independent convolution reference, production-size
  pattern frames, and every filtered I/Q sample across production frame boundaries.
- Verilator lint for the complete custom RTL.
- 23 Python tests: five bring-up/contract tests and 18 host tests. They include
  production RTL bytes -> native C sender -> TCP -> host recorder, exact pattern
  verification through 16-bit wrap, rejected corruption, independent epochs,
  fractional delay, phase/CFO recovery, and calibration application.

The direct SG Linux module compiled against Linux 6.1.0-57-amd64 headers in a
local Docker container; the final DTS compiled with `dtc`. This checks kernel
API/compiler compatibility only, not the RFSoC's aarch64/PYNQ kernel or hardware.
The stopped `crx-kernel-check` container retains these local build dependencies.

## Blocked at Vivado

Vivado is not installed in this workspace. No block-design validation,
synthesis, implementation, timing closure, XSA, HWH or bitstream generation has
been performed. The pinned build inputs and command are in
[fpga/README.md](fpga/README.md).

Once Vivado is available, the remaining gates are:

1. Validate the RFDC parameters and four separate 16-bit I/Q interfaces, the
   reference-derived 100 MHz clocks/SYSREF capture, reset/CDC constraints, and
   PS DDR address/interrupt connections. Resolve any tool/IP-version differences.
2. Synthesize, implement, review timing/CDC and generate the matched BIT/HWH/XSA.
3. Build the Linux module against the exact board kernel and verify DT symbols.
4. Run a long real-DMA pattern test, forced-overload test and clean-stop test.
5. Run MTS/NCO bring-up and calibration on separate RFSoCs, first with a shared
   broadband pilot and then the intended analog/LO paths. Verify phase/delay
   stability across the recording and measure restart behavior separately.

No test above claims measured multi-board RF coherence. The v1 CIC is narrowband
(±500 kHz useful passband), and the offline estimator does not correct sample-rate
offset or track time-varying LO phase.
