# Continuous RFSoC RX FPGA image

Implementation for **RFSoC4x2 / ZU48DR**, built with Vivado 2022.1 on
2026-12-03. Routed timing passes (+0.114 ns setup, +0.010 ns hold), with no
bus-skew violations. Local BIT/HWH/XSA outputs are under `build/attempt6/`.
On-board operation and distributed coherence have not yet been demonstrated.

`repair_constraints.tcl` makes a project-local copy of the pinned upstream XDC,
fixes the SYSREF clock name (`PL_CLK_clk` to `PL_CLK`) and removes a stale
external-reset exception. The upstream checkout is unchanged.

## Datapath

Two physical ADC inputs, `vin0_01` and `vin2_01`, use 4 GS/s RFDC fine mixers with real-to-complex output and /40 decimation. RFDC outputs separate I/Q streams: `(m00,m01)` and `(m20,m21)`, each one 16-bit word at 100 MHz. Connector labels must be verified from the actual board schematic/bench; upstream notebook labels are inconsistent. Configure RFDC blocks `(0,0)` and `(2,0)` in software.

The new `clocktreeMTS/MTSclkwiz` third output supplies 100 MHz derived from the same reference as the converters. Existing 500/250 MHz outputs and DAC paths are retained. A separate SYSREF synchronizer captures PL SYSREF for the ADC's new 100 MHz domain. All new custom RTL uses this one clock; the AXI control interconnect handles PS/CSR clock crossing. DMA AXI-Lite, SG and S2MM clocks all use the reference-derived 100 MHz. The control interconnect crosses from PS PL0; the DMA asynchronous-primary-clock option is disabled.

Four identical CIC lanes decimate by 20, emitting two complex samples at 5 MS/s. A 16,384-sample-vector FIFO stores up to four frames. The framer emits complete 4096-vector blocks, with the shared 64-byte CRX header, over 64-bit AXI Stream to S2MM DMA and PS DDR. The DMA payload is 32,832 bytes including the header. No filter, NCO, counter or MTS reset occurs at frame boundaries. The legacy snapshot memories and PL DDR remain in the reference design for bring-up compatibility but are not part of this streaming path; the two reassigned I-stream snapshot sinks are explicitly inert.

### V1 filter bandwidth and time origin

This is a **narrowband** coherent-streaming image. The five-stage CIC has `R=20`, `M=1`, 40-bit wrapping accumulators and a fixed arithmetic right shift of 22. Its DC gain is `20^5 / 2^22 = 0.762939453125`. Quantization truncates toward negative infinity, and output saturates at signed int16 limits. Record this scaling; do not infer volts without ADC calibration.

Recommended usable complex baseband is **±0.5 MHz** (1 MHz total). CIC droop relative to DC is about 0.72 dB at ±0.5 MHz; it is not a flat 5 MHz receiver. At frequencies that first alias into this ±0.5 MHz band (4.5–5.5 MHz before fabric decimation), the CIC supplies approximately 95 dB or better ideal rejection. RFDC /40 filtering precedes this filter. Wider passbands require a designed FIR/compensation chain and a new validated configuration; offline compensation cannot undo already aliased energy.

The mathematical CIC is the convolution of five length-20 boxcars (96 taps), with group delay 47.5 input samples. The registered integrator implementation adds five input samples, giving **52.5 RFDC-output samples** (525 ns at nominal 100 MHz) from the supplied input sequence to the decimated output's signal center. One further register transfer to the FIFO affects transport latency, not this signal-center calculation. The RFDC's own mixer/filter latency is additional and is not included in 525 ns.

ARM resets all CIC lanes and decimation phases together. The first eight CIC outputs are discarded. Retained sample index 0 is output 9: decimation window endpoint at input index 179, signal center at input index 126.5 after the first RFDC input accepted following ARM. This defines a **local** epoch, not UTC or cross-board alignment. Preserve the independent epoch and estimate cross-node delay/phase from a common broadband pilot.

## Control and fault behavior

The register ABI is in `../CONTRACT.md`. Defaults are rate 5,000,000/1, mask 3 and 4096 samples/frame. The RTL rejects attempts to claim a different rate/mask, set the unwired external-epoch flag, alter configuration while running, or ARM RF capture without `LOCAL_SYNC_VALID`. Full 32-bit writes are required. AXI-Lite accepts address and data independently and reports SLVERR for invalid requests.

- `CLEAR` (idle only) flushes FIFO and counters; it does not run MTS or reset RFDC.
- `ARM` clears local filter state, discards settling outputs, and begins continuous acquisition. `ARM|TEST_PATTERN` instead generates `I=int16(n), Q=int16(~n)` on both channels at the same output rate.
- `STOP` finishes the current input frame, stops taking samples, and drains all complete buffered frames. `status.stopped` becomes true only after the final `TLAST` handshake. `frames_emitted` at 0x48/0x4c counts these handshakes; Linux must also await DMA completion for those frames before terminating descriptors.
- Overflow, any missing/mismatched input-valid lane while collecting, or software-reported clock loss terminates the epoch. No automatic resume. An already-started frame is fully buffered: its outstanding AXI beat remains stable and it can finish draining, but no subsequent frame starts. The driver terminates DMA on fault and discards any incomplete descriptor. The recording still receives an ABORT or incomplete EOF. This preserves AXI handshakes even if the driver takes time to observe the fault.
- Fault bits at 0x44: bit 0 overflow, bit 1 input alignment, bit 2 software-reported lock loss. A fault clears the software local-sync-valid flag. Read low then high for coherent 64-bit counters: the low read latches the high word.

RFDC ADC `TREADY` cannot stop sampling. It is held high. Source faults are detected before network/DMA completion; transient downstream stalls consume FIFO headroom and prolonged stalls fail the epoch.

## Local validation

```
make -C streaming/fpga test lint
```

Tests cover source sample continuity, every header field, `TLAST`, stable outputs under backpressure, STOP/drain, overflow, input misalignment, lock loss, AXI-Lite independent address/data arrival, invalid configuration, reset/clear and transport test patterns. The CIC is compared bit-for-bit with independent direct FIR convolution, including signed full-scale input and integrator wraparound. Both pattern and RF-path tests validate two production-size frames and every I/Q value across the boundary.

To generate raw DMA bytes for independent host parser tests:

```
iverilog -g2012 -s tb_frames -o /tmp/crx-frames streaming/fpga/rtl/*.sv streaming/fpga/sim/tb_frames.sv
vvp /tmp/crx-frames +output=/tmp/crx-frames.bin
```

These are raw frames; prepend a valid CRXM manifest for a full recording.

## Vivado build boundary

The reference dependency is Xilinx RFSoC-MTS at exact commit `d637aecfae4029a45727017c281440dc9e8948b0`. It supplies board pin constraints, RFDC clock-distribution configuration, PS setup and MTS clocking. The Tcl checks the commit; use an unmodified checkout. The necessary RFDC 2.6 IP and reference-design IP versions must be installed. This has not been tested against an alternate IP revision. The original reference project sets ZCU208-compatible board metadata while targeting the RFSoC4x2 part and pinout; retain its required board files as documented by the upstream repository.

```
git clone https://github.com/Xilinx/RFSoC-MTS.git /path/to/RFSoC-MTS
git -C /path/to/RFSoC-MTS checkout d637aecfae4029a45727017c281440dc9e8948b0
make -C streaming/fpga build UPSTREAM=/path/to/RFSoC-MTS
```

`build.tcl` creates the upstream project in `fpga/build`, applies `integrate.tcl`, checks the four RFDC stream widths, validates the BD, implements it, checks setup/hold timing and writes `coherent_rx.bit`, `.hwh`, `.xsa` and a timing report. Inspect CDC and SYSREF timing before board use. The stream/Tcl connection assumptions become verified only when Vivado validation and implementation pass. No remote machine or hardware state is changed by local tests.

Fixed addresses and interrupt for board software:

| Resource | Setting |
|---|---|
| `coherent_rx_0` CSR | 0x80060000, 64 KiB window |
| `coherent_rx_dma` | 0x80070000, 64 KiB window |
| AXI DMA | SG S2MM only, 64-bit data, 40-bit address, 26-bit length |
| PS memory port | S_AXI_HP0_FPD, non-coherent PS DDR |
| IRQ | PS PL interrupt 0 bit 4, GIC SPI 93 |
| DMA main/SG clock | MTS MMCM output 3, nominal 100 MHz |
| DMA AXI-Lite clock | RX 100 MHz; control interconnect bridges from PS PL0 |

DMA ownership is exclusively the supplied board driver, not a concurrently bound `xilinx_dma` driver. Do not describe PS DDR as coherent: the Linux DMA allocation/ownership API provides the required memory semantics.
