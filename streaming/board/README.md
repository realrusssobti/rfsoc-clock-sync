# RFSoC board capture service

This directory implements the Linux side of the coherent RX overlay: a queued
AXI DMA scatter/gather receiver and a compiled TCP sender. It does not configure clocks, run
MTS, or claim cross-board phase alignment. Use the parent bring-up workflow to
prepare the FPGA registers and manifest first.

## Build and load on the target

Build `crx-send` with `make`. It has no dependencies beyond POSIX libc. Build the
kernel module with headers/configuration matching the **running PYNQ kernel**:

```sh
make -C kernel KDIR=/path/to/matching/kernel/build
```

The kernel requires OF, DMA allocation, clocks, IRQ, and misc-device support. The overlay's AXI DMA must include scatter/gather and S2MM, with IRQ
connected. Do not bind generic `xilinx_dma` or attach PYNQ's Python DMA driver to the same engine.

Compile the device-tree overlay with:

```sh
dtc -@ -I dts -O dtb -o coherent-rx-overlay.dtbo coherent-rx-overlay.dts
```

The DTS matches the new FPGA design: CSR `0x80060000`, DMA `0x80070000`, 100 MHz
reference-derived MTS MMCM clock for DMA AXI-Lite/data/SG (PS crossing in the control interconnect), PL IRQ0 bit 4 (GIC SPI 93), and two-channel 32832-byte frames. Verify
these against the generated hardware handoff and the target's exported DT
symbols (`amba`, `gic`, `zynqmp_clk`) before applying. Load the bitstream first,
then apply the DT overlay. Load `kernel/coherent_rx.ko` before applying the
overlay (it registers the driver and probes once the DT node appears), or install
it for module auto-loading. For example: `insmod kernel/coherent_rx.ko` before
running the parent `control.py` command. The driver refuses
an incompatible FPGA ID/version. `/dev/coherent_rx` is root-only by default.
Stop the sender and unload the driver before removing the hardware overlay.

The prepared manifest and FPGA CSR values must agree. Start the host recorder,
then run the parent `control.py` workflow. RF acquisition requires its inherited
`--health-fd` socket: the sender waits for the supervisor's final sticky-lock
check after capture drains and before sending END. Failure, timeout or a dead
supervisor produces ABORT. A raw standalone RF-mode sender command is rejected.
Native `--mock` tests do not need hardware supervision.

`--frames` requests STOP after at least that many frames have been delivered.
The service then records all already-in-flight complete frames before emitting
a clean END. At 5 MS/s, 732422 frames is approximately ten minutes. Omit the
option for indefinite acquisition; SIGINT/SIGTERM explicitly aborts the epoch.
`--timeout-ms 1000` bounds each network write; it is not an assurance that the
ring can absorb a one-second stall. Ring exhaustion may fault sooner.

Digital pattern tests require `--test-pattern`; those frames retain the
TEST_PATTERN flag and are not RF coherence evidence.

## Single-channel network offload

Add `--channel 1` to `streaming/control.py` to offload only **ADC_B** at
5 MS/s complex int16 (20 MB/s payload per board). `--channel 0` selects ADC_D.
Omit the option to retain both channels and the original 40 MB/s payload rate.
No FPGA rebuild, decimation, or acquisition-timing change is involved: the DMA
still captures and validates both source channels, and the C sender removes
the unselected I/Q lane only after validating each complete original frame.

The supervisor retains the original hardware manifest and writes a separate
`<manifest-stem>.wire.json` with the selected `channel_mask`, filtered
`channel_map`, and `transport_selection` provenance. It passes this to the
sender using `--wire-manifest`. Source channel numbers are preserved: ADC_B
remains channel 1 (`channel_mask=2`), even though it is the only transmitted
channel. Host export/calibration therefore still uses `--channel 1` where
applicable. DATA and END headers use the selected mask; each DATA frame carries
4096 samples and 16384 payload bytes.

`node_id`, `epoch_id`, sample indices, rate, `config_id`, and `config_sha256`
remain the hardware capture identity. The config hash describes the acquisition
settings, not the later transport projection; selection is explicitly recorded
separately. The sender rejects a wire manifest that changes capture identity,
rate, frame size, or selects anything other than one of the two source channels.
Source discontinuities, hardware faults, and final clock-health failure remain
fatal even when the affected channel is omitted from the network payload.

Reducing payload bandwidth does not establish sustained throughput by itself;
validate complete recordings and zero capture faults on the actual USB links.

## Ownership and stop behavior

The driver allocates 256 coherent DMA buffers (about 8.4 MB / 210 ms at the
nominal payload rate). START preposts every S2MM descriptor, issues the DMA
queue, and only then writes FPGA ARM. No userspace polling or Python calls are
needed to initiate subsequent FPGA frames. Descriptor completion queues a
buffer for `read()`. The buffer is returned to DMA only **after** a complete
copy to userspace; DMA never overwrites a userspace-owned frame.

The driver owns the AXI DMA registers and a 64-byte-aligned SG descriptor ring.
It uses noncyclic operation, one completion interrupt per frame, checks each
BD's COMPLETE/SOF/EOF/error/actual-length status, and extends TAILDESC only after
that buffer has been copied. Descriptor links are constant. No live descriptor
or payload is modified before completion transfers ownership back to software.
This avoids generic Xilinx DMAengine's batch interrupt coalescing and permits
STOP at any frame without waiting for an entire descriptor batch.

Sustained correctness still requires target measurement: hardware sample
indices must remain consecutive and overflow counters zero. SG operation alone
is not proof of throughput.

STOP asks the FPGA to finish acquisition and drain full frames. The FPGA sets
STOPPED only after its final TLAST is accepted. The driver waits until the DMA
completed-descriptor count equals the hardware `frames_emitted` counter before resetting DMA to cancel
unused descriptors. Remaining completed buffers are readable, then `read()`
returns zero. Thus END follows completed DDR writes, rather than a fixed delay.

Hardware overflow, channel alignment failure, lock-loss fault, descriptor
exhaustion, DMA error, or missing progress makes the epoch invalid. The kernel
watchdog checks every 5 ms. The sender checks before frame reads and during
network waits, validates every frame's configuration and source indices, and
emits END|ABORT when the connection is still at a complete-frame boundary. A
partial network write closes the connection without an invented terminal
header; the host must mark EOF without END as incomplete.

Clock-lock monitoring belongs to the bring-up supervisor. Its loss detection
writes the FPGA software-fault register; the kernel observes that fault. The
sender does not independently communicate with the LMK/LMX chips.

## Driver ABI

See `include/coherent_rx.h`. A single process can open the device.

- `CRX_GET_STATUS`: immutable configured IDs/rate, hardware status/faults, driver
  faults, emitted/completed/read frame counts, and queue depths.
- `CRX_START`: argument `uint32_t`, zero for RF or `CRX_CTRL_TEST` for a pattern.
  Clears idle counters, validates the fixed rate/frame configuration, queues
  DMA, then arms. It does not reset RFDC, NCOs, or filters between frames.
- `CRX_STOP`: asynchronous graceful stop; continue reading to zero.
- `CRX_CANCEL`: invalidates the epoch and terminates DMA.
- `read(fd, buffer, CRX_FRAME_BYTES)`: exactly one frame; smaller or larger read
  requests fail. Nonblocking reads return EAGAIN until complete, poll supports
  readiness, errors, and drained status.

Start a new epoch with a new `epoch_id` after every abort/reinitialization. No
automatic retry or re-arm is performed. Module removal waits for the open file
to close rather than freeing buffers under a reader.

## Local checks

```sh
make test
```

Tests use `--mock RAW_FRAMES --frames N`, which forwards raw DMA-format frames
without touching hardware. They exercise the actual compiled C sender over a
TCP socket, including payload identity, unsigned 64-bit IDs, discontinuity and
truncation rejection, metadata validation, and peer failure. Mock mode is not a
hardware backend and is never selected automatically.

A generic Linux-header compile can catch kernel API/compiler errors. It does
not establish compatibility with the board kernel, DMA performance, interrupt
wiring, or a working bitstream. Those require the target build and bench test.
