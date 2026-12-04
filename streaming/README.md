# Distributed coherent RX streaming

This directory implements continuous RFSoC4x2 acquisition and I/Q offload, with
independent capture epochs on separate boards sharing ESP32-disciplined 20 MHz
references. Local MTS is followed by continuous receive, with common-pilot
alignment and phase calibration on the host. The original finite-capture
notebook and archived measurements are unchanged.

**Status: Vivado 2022.1 build completed locally on 2026-12-03; hardware
validation remains pending.** Routed setup slack is +0.114 ns, hold slack
+0.010 ns, with no failing timing endpoints or unconstrained internal endpoints.
The bus-skew report has no violations. BIT/HWH/XSA artifacts are in the local
ignored `fpga/build/attempt6/` directory; binaries are not committed.
This does not establish continuous capture or cross-board RF coherence.

## Implemented profile

- Two physical inputs: RFDC `(tile 0, block 0)` / `vin0_01` and `(tile 2, block 0)` /
  `vin2_01`. Confirm the SMA connector names against the board revision; use
  these RFDC identities in wiring records.
- 4 GS/s ADCs, RFDC complex mixer and /40 decimation, then a five-stage /20 CIC.
  Export is **5 MS/s complex per channel**, signed little-endian 16-bit I and Q.
- This initial CIC profile is **narrowband**, intended for approximately
  **±500 kHz** around the tuned center. It is not a flat 5 MHz receiver. The
  uncompensated gain/droop, alias response and delay are documented in
  [fpga/README.md](fpga/README.md). Wider bandwidth needs a different validated
  filter/export profile.
- Source-domain sample indices, 4096-sample frames, a finite elastic FIFO,
  non-overwriting scatter-gather DMA buffers, and TCP export to host disk.
- Epoch-ending overflow, input-alignment, DMA, timeout and clock-loss handling.
  A recording is complete only with a validated END. Faults and truncated
  connections remain incomplete; they are never silently joined to a restart.
- No common hardware trigger is assumed or advertised. Each arm gets a fresh
  random 64-bit epoch ID. Equal index values on two boards do not mean equal
  receive times. Nominal sample rates inherit the disciplined references;
  residual drift still needs measurement.

The two-channel payload is 40 MB/s per board; `--channel 1` selects ADC_B
without decimation and sends 20 MB/s per board, plus frame/TCP overhead.
Ten minutes is approximately 24 GB per board for both channels, or 12 GB for one. Host NIC, disk, board CPU and DMA performance
must be measured together; DDR buffering only absorbs bounded stalls.

## Files and ownership

- [fpga/](fpga/README.md): synthesizable RTL, tests, and pinned-upstream Vivado
  integration. It retains the RFSoC-MTS clock and RFDC infrastructure while
  adding a continuous capture path into PS DDR.
- [board/](board/README.md): Linux SG-DMA driver, device-tree overlay, compiled
  sender, and native transport tests.
- [control.py](control.py): external clock programming, lock checks, ADC/DAC MTS,
  local SYSREF-gated NCO update, CSR configuration, and supervised sender.
- [host/](host/README.md): incremental recording, strict continuity checks,
  I/Q export, cross-node delay/phase/CFO calibration and application.
- [CONTRACT.md](CONTRACT.md): register and binary-frame ABI.

## Local validation

Dependencies are a C compiler, Make, Python 3.9+, NumPy/SciPy, Icarus Verilog,
and Verilator. No RFSoC access is needed for this command:

```sh
make -C streaming test
```

It exercises HDL framing/stop/overflow/AXI-Lite, compares CIC arithmetic with
an independent FIR reference, passes simulated FPGA frames through the native
C sender and Python TCP recorder, verifies every test-pattern sample, rejects
transport faults, and recovers known synthetic cross-node delay/phase/CFO.
The Linux module also needs compilation against the actual target kernel;
generic Linux-header compilation is only a portability check.

## Vivado build boundary

See [fpga/README.md](fpga/README.md) for the pinned upstream revision, board-file
setup, and tool requirements. Build on the Linux Vivado machine:

```sh
git clone https://github.com/Xilinx/RFSoC-MTS.git RFSoC-MTS
git -C RFSoC-MTS checkout d637aecfae4029a45727017c281440dc9e8948b0
make -C streaming/fpga build UPSTREAM=/absolute/path/to/RFSoC-MTS
```

The build must pass IP/block-design validation, implementation and timing before
its `coherent_rx.bit`, `.hwh`, and `.xsa` are usable. Review SYSREF capture and
CDC constraints, generated RFDC stream widths, address map and interrupt wiring.
Vivado 2022.1 completed validation, synthesis, implementation and bitstream
export. Routed DRC has no errors (15 warnings). The upstream system-monitor
analog-pin property warnings remain; on-board MTS, continuous capture and
cross-board pilot validation are still required.

## Board preparation and recording

Use the board's existing PYNQ environment with the upstream RFSoC-MTS `xrfdc`
patch. The RFDC shared library must export `XRFdc_MTS_Sysref_Config`; the control
script adds its CFFI declaration if the Python package omitted it. Hardware API
failures abort initialization. Preserve the upstream DAC0 SYSREF infrastructure,
even though RF waveform output stays disabled.

Build/install the module and device-tree overlay using [board instructions](board/README.md).
The DTBO is inserted **after** loading the matching bitstream by `control.py`.
The driver owns both the new CSR and DMA ranges; no generic AXI-DMA driver may
also bind this DMA instance. Do not reload overlays while any capture is active.

Copy `config/node.example.json` into a separate config per board. Set distinct
node IDs and record ESP32 module identity, actual input wiring, downconverter
and LO details, RF center, NCO frequency and Nyquist zone. The NCO frequency is
the aliased digital-mixer setting, in MHz; it is not necessarily the physical RF
carrier frequency. Original I/Q polarity is retained and documented.

Start one host receiver per board, using different ports:

```sh
PYTHONPATH=streaming/host python3 -m coherent_rx record 0.0.0.0 node-a.crx --listen --port 9000 --timeout 120
```

In the RFSoC's PYNQ Python environment, as root:

```sh
python3 streaming/control.py \
  --config node-a.json \
  --bitstream /path/to/coherent_rx.bit \
  --dtbo /path/to/coherent-rx-overlay.dtbo \
  --manifest /path/to/new-run-a.json \
  --sender /path/to/crx-send \
  --connect HOST_IP:9000 \
  --frames 732422
```

That frame request is approximately ten minutes. STOP finishes a whole frame
and drains queued frames, so the exact saved duration comes from the recording
indices. A second RFSoC uses its own config, fresh manifest and host port. Both
must observe the common calibration pilot during overlapping physical time.

`control.py` uses the checked-in external-20-MHz LMK and 500-MHz LMX profiles,
verifies locks, runs MTS, gates the local SYSREF receiver around NCO updates,
programs the epoch/config registers and starts the sender. The driver queues
DMA before ARM. A fixed LMK readback mux lets the watchdog observe sticky lock
loss without clearing it during the run. A health JSONL sidecar preserves
observations. Lock polling is not an exact hardware timestamp of a fault;
affected recordings terminate invalid. Ctrl-C also aborts, rather than falsely
certifying a clean acquisition.

Before transmitting a successful END, the sender requests a final clock-health
check over an inherited local socket. The supervisor checks the sticky LMK and
current PL/RFDC PLL status after capture drains. Missing or rejected approval
produces ABORT. Standalone RF-mode sender operation without this supervisor is
rejected. Add `--test-pattern` to the controller command for digital transport
testing; those samples are explicitly flagged and cannot be used for RF analysis.

The capture manifest includes bitstream/HWH/DTBO/profile/control hashes,
configuration, MTS latencies, channel identities and filter details. Its
`config_id` is the first 32 bits of the full configuration SHA-256, which is
also retained. Each stream preserves uncorrected baseband I/Q for processing.

## Distributed coherence demonstration

1. Run the FPGA counter pattern through real DMA and Ethernet, verifying every
   sample with `coherent-rx inspect --verify-pattern`. Force a host stall to
   verify visible invalid termination rather than overwritten data.
2. Feed all RFSoCs a common, nonperiodic broadband pilot within the usable band.
   A steady tone alone cannot identify the independent epoch offsets.
3. Record continuously, with no MTS/NCO/filter resets at frame boundaries.
   Validate zero sequence/sample gaps and no fault flags.
4. Use `calibrate` on windows containing the same pilot; it estimates index
   offset, fractional delay, relative gain/phase and residual carrier frequency.
   `apply` interpolates onto the reference node's grid. See
   [host examples](host/README.md) for commands and sign conventions.
5. Re-estimate on pilot windows throughout the run and evaluate coherent
   integration/phase stability on independent test data. Calibration is tied
   to an epoch/config and defaults to its fitted time interval. Explicit
   extrapolation is an assumption, not measured long-term coherence.
6. Repeat after board, clock and external-LO restarts. Calibrated phase stability
   during a run and deterministic phase after restart are different results.

The constant-CFO estimator does not estimate sample-rate offset. The
`coherent_rx.tracking` predictor now handles residual phase wander using prior
common-pilot windows and disjoint held-out application. A continuous resampler
for sample-rate drift is still outside this implementation. See the
[bench workflow](bench/README.md) for the measured pilot-tracked demonstration.

## Sources

The retained clock configuration comes from this repository's external-clock
notebook. The LMX profile and Vivado base design are from
[Xilinx RFSoC-MTS](https://github.com/Xilinx/RFSoC-MTS/tree/d637aecfae4029a45727017c281440dc9e8948b0)
(MIT licensed; see [config/NOTICE](config/NOTICE)). NCO updates follow AMD PG269
[single-device AC/DC-coupled digital synchronization](https://docs.amd.com/r/en-US/pg269-rf-data-converter/Use-Case-1-Synchronize-Digital-Features-Using-SYSREF-for-Single-Device-with-AC-or-DC-Coupling).
The procedure intentionally does not claim that these independent local
updates synchronize NCO phases across separate boards.

## Bench bring-up findings (2026-12-03)

The RFSoC4x2 image streams **ADC_D** (tile 0/block 0, channel 0) and
**ADC_B** (tile 2/block 0, channel 1). ADC_A uses vin2_23 and is not in this
stream. The pinned upstream notebook contains contradictory channel labels;
use the board schematic pin mapping and generated RFDC connections.

Both boards passed digital pattern capture at 5 MS/s per channel: left
4,100,096 samples/channel and right 4,132,864, with every pattern sample
verified and clean END. Local ADC MTS latencies matched across tiles.
This validates short digital transport, not distributed RF coherence.

A longer simultaneous USB-network RF capture overflowed and did not finish.
Its partial recordings are diagnostic only. The right sender reported
`hardware=0x1` (FIFO overflow); both boards subsequently stopped responding.
Fault cleanup could write STOP after hardware cleared RUNNING, causing AXI
SLVERR. STOP is now idempotent in RTL; the driver also avoids redundant STOP
writes. The driver guard alone cannot close a fault occurring between its
status read and STOP write: deploy the updated bitstream for that guarantee.
The fault-safe RTL rebuild still requires deployment and fault-injection validation.
Single-channel live capture and distributed pilot tracking have since passed;
see [measured results](bench/RESULTS-2026-12-03.md).

PYNQ 3.0 exports the `/axi` bus symbol as `amba`, not `amba_pl`. The RFDC
`PLLLockStatus` enum is 2 for locked and 1 for unlocked (not boolean).
The right board requires the MTS-enabled xrfdc package; a private runtime copy
can be selected with PYTHONPATH without replacing its stock installation.
