# Coherent RX v1 implementation contract

Initial target: RFSoC4x2, 4 GS/s RF ADC, two input channels on separate tiles, 5 MS/s exported complex samples/channel, int16 little-endian I,Q. Derive source/channel pin mapping from pinned Xilinx RFSoC-MTS. Nodes have ESP32-disciplined 20 MHz references. This establishes frequency discipline, NOT a common absolute epoch or NCO/LO phase. Default mode is independently started continuous streams followed by common broadband pilot calibration offline. Never label local MTS as distributed synchronization.

## Wire / DMA frame

All fields little-endian, 64-byte header, followed by sample-major channel-interleaved int16 IQ (ascending channel-mask bit): I0,Q0,I1,Q1,... . Header layout Python `<IHHIIQQQIIIIII`:

| Offset | Field | Type |
|---|---|---|
|0|magic 0x31585243 (CRX1)|u32|
|4|version=1|u16|
|6|header_bytes=64|u16|
|8|node_id|u32|
|12|flags|u32|
|16|epoch_id (new random software-supplied ID per arm)|u64|
|24|sequence (starts 0)|u64|
|32|first_sample (starts 0, increments in source domain)|u64|
|40|sample_count (normally 4096)|u32|
|44|channel_mask (two channels, default 3)|u32|
|48|sample_rate_num (default 5000000)|u32|
|52|sample_rate_den (default 1)|u32|
|56|payload_bytes (count * popcount(mask) * 4)|u32|
|60|config_id|u32|

Flags: bit0 LOCAL_SYNC_VALID (does not imply cross-board phase alignment), bit1 EXTERNAL_EPOCH (only real qualified hardware event, default off), bit2 OVERFLOW, bit3 LOCK_LOSS, bit4 TEST_PATTERN, bit5 reserved, bit6 END, bit7 ABORT. Any overflow/alignment/lock fault ends epoch; no silent resume. Normal data headers must not contain fault flags. END frame is emitted by software with zero samples/payload and next sequence/sample index; ABORT additionally marks invalid termination. FPGA frames fixed 32832 bytes (64 + 4096*8). No NCO/filter resets on frame boundaries. Single partial frame on fault is discarded, recording ends invalid. No silent gaps.

Hardware index origin is the first retained decimated sample after common local filter reset/settling and ARM. The index must never be derived from network or DMA completion. Document filter group delay and nominal rate; no claim of UTC timing. Optional external trigger is future extension unless actually wired/qualified.

## FPGA control ABI (AXI-Lite 32-bit)

0x00 ID = 0x43525831; 0x04 version=1; 0x08 control: bit0 ARM (rising command), bit1 STOP (finish current frame), bit2 CLEAR (only idle), bit3 TEST_PATTERN enable. 0x0c status: bit0 running, bit1 overflow, bit2 input alignment error, bit3 stopped; 0x10 node_id; 0x14 config_id; 0x18 epoch_lo; 0x1c epoch_hi; 0x20 sample_rate_num; 0x24 sample_rate_den; 0x28 channel_mask; 0x2c samples_per_frame (4096 fixed); 0x30 flags (LOCAL_SYNC_VALID supplied after bring-up only); 0x34 fifo high-water; 0x38/0x3c source sample count lo/hi. 0x40 software_fault command (bit0 lock loss); 0x44 fault bits latched (bit0 overflow, bit1 alignment, bit2 lock loss); 0x48/0x4c completed output TLAST count lo/hi. Read low then high: hardware latches the high half of changing counters. Configuration writable only idle and fault-cleared. ARM only when ready and cleared. All custom control/datapath logic uses the same 100 MHz clock; the AXI interconnect handles PS crossing.

## Board-to-host stream

TCP connection starts with 8 bytes: ASCII CRXM + u32 JSON byte length (max 1 MiB), UTF-8 JSON manifest, then unchanged DMA frames. Manifest includes schema_version=1, node_id, epoch_id, config_id, sample_rate_num/den, channel_mask, samples_per_frame=4096, sample_format="ci16_le", epoch_mode="independent", distributed_coherence="requires_pilot_calibration", clock_source="esp32_disciplined_20mhz", nominal rate, NCO/RF settings, software/overlay/profile hashes, MTS results, channel wiring and filter details. No network timestamps used as sample alignment. File transport same bytes (recording.crx). Board reads /dev/coherent_rx fixed frames, forwards with bounded stalls; on faults sends ABORT END if possible and exits nonzero. Clean requested stop produces END, EOF alone is incomplete.

## Completion certification

The Linux driver directly owns a noncyclic AXI DMA SG descriptor ring; it does not use generic DMAengine batch completion. It verifies each descriptor's completion, frame boundary and actual length before exposing its payload. Buffer reuse follows userspace consumption. The sender requests a final clock-health check from the controller via an inherited local socket before emitting a successful END: request `?`, success response `1`. This happens after acquisition/drain. Missing or rejected approval invalidates RF acquisition. Digital/mock tests are explicitly separate from RF health certification.


### Optional transport channel selection

With `control.py --channel 0|1`, the FPGA and driver still acquire mask `3`.
The sender validates each complete original DMA frame before selecting one
interleaved I/Q lane. The wire manifest has mask `1 << channel`, a filtered
`channel_map`, and `transport_selection` recording source mask `3`, selected
channel, no decimation, and unchanged hardware configuration identity. DATA
headers use that wire mask and payload length 16384; END/ABORT use the same
wire mask. Node, epoch, sequence, first_sample, rate and config_id are unchanged.
The original hardware manifest is retained separately from `.wire.json`.
This is an explicit lossless channel selection, not a change to source sample
timing. Consumers must honor the wire mask; ADC_B retains channel index 1.
