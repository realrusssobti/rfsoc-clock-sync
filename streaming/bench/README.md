# Distributed coherent RX bench workflow

The validated setup uses two RFSoC4x2 boards, antennas on **ADC_B**, shared /
ESP32-disciplined 20 MHz references, and a Pluto transmitting a common 915 MHz
broadband pilot over the air. ADC_B is stream channel **1** (tile 2/block 0).
MTS aligns tiles within each board; it does not establish the distributed epoch
or hold the two receivers at a fixed relative RF phase.

## Live offload

Build the board sender and matching kernel module as described in
`../board/README.md`. Start one host recorder per board:

```sh
PYTHONPATH=streaming/host python3 -m coherent_rx record 0.0.0.0 left.crx --listen --port 9000 --timeout 120
PYTHONPATH=streaming/host python3 -m coherent_rx record 0.0.0.0 right.crx --listen --port 9001 --timeout 120
```

Run `control.py` on each board with its own config/manifest and host address,
adding `--channel 1 --frames 40000`. This continuously acquires both FPGA
channels but sends only ADC_B: 5 MS/s complex int16, 20 MB/s per board. The
original manifest describes the hardware; the `.wire.json` describes the
selected transport channel. Indices, epochs and nominal sample rate are retained.
Use the board's PYNQ Python environment, the MTS-enabled xrfdc package, and the
matching bit/HWH/DTBO. Unload the driver and remove its DT overlay before
reprogramming a previously loaded design.

Wait until both recorders have received data, then transmit one bounded pilot
burst with silence before and after. Allow capture to finish with a clean END.
Do not infer the same RF instant from SSH launch times or host timestamps.
A short cyclic pilot alone has whole-period epoch ambiguity; the unique burst
edges resolve it. Keep the pilot on long enough for broadband delay calibration
and held-out prediction, with at least 0.5 s mute margin on each side.

## Calibration, prediction and combining

```sh
PYTHONPATH=streaming/host python3 streaming/bench/analyze_burst.py left.crx right.crx results --channel 1
```

The output directory must be new. The analyzer validates every CRX frame and
END, rejects test patterns, hashes the original recordings, identifies the
common ON/OFF edges, and bounds fine delay search around their offset. Short
LO-enable transients before the main burst are recorded separately.

Both paths receive the same 129-tap Kaiser low-pass filter with 500 kHz cutoff
(about 960 kHz complex equivalent noise bandwidth). A broadband 13.1 ms window
estimates fractional delay; using a short window avoids decorrelation from the
several-Hz residual carrier offset observed on this setup.

Each subsequent prediction uses 20 ms of prior common-pilot data and a
128-sample guard, then applies to a disjoint 19.8 ms block. The guard exceeds
interpolation/filter lookahead. Every block is evaluated, not just selected
snapshots. `fit_phase_predictor` and `apply_phase_predictor` in
`coherent_rx.tracking` keep training separate from application; application
never sees the held-out reference samples.

Training-derived amplitude normalization and pre-burst noise powers set the
combining weights. SNR is `(TX-on power - TX-off noise power) / noise power`.
The same filter, fractional interpolation, phase operation and weights are
applied to OFF data. Nineteen disjoint OFF blocks are averaged for the live
bench result; their spread is reported, not mislabeled as a confidence interval.
Pre/post noise-power agreement is checked. Gain is compared against the better
individual receiver separately in every held-out block.

Outputs include:

- `summary.json`, `calibration.json`, `heldout.json`: provenance and measurements.
- `left.npy`, `right.npy`: validated, uncorrected selected-channel complex64 I/Q.
- `tracked-right.npy`: target I/Q aligned and phase-predicted on the reference grid.
- `combined.npy`: contiguous combined held-out I/Q, complex64, 5 MS/s nominal.

The derived arrays begin at `corrected_reference_start` in the left recording.
Failed predictions are recorded and filled with NaNs, never silently declared
coherent. This is offline pilot-aided combining of continuously streamed I/Q,
not proof of fixed hardware phase lock or absolute UTC synchronization.

## Measurement regression

```sh
PYTHONPATH=streaming/host python3 streaming/bench/test_analyze_burst.py
```

This creates independent equal-noise receivers with known delay/CFO and checks
that the complete measurement pipeline recovers approximately 3.01 dB, using
held-out blocks and TX-off noise rather than assuming the expected answer.

## Deliberate host-stall recovery

Use only firmware with idempotent STOP handling and the matching guarded driver.
The original image could hang a board when fault cleanup issued STOP after the
hardware had already stopped. Keep the transmitter off for this digital test.

```sh
python3 streaming/bench/stall_recorder.py stalled.crx --port 9000
```

Connect the board controller with `--test-pattern --channel 1 --frames 40000`.
The recorder pauses reads for three seconds after receiving 1 MiB, then drains
the connection to EOF. Expect a nonzero sender exit and ABORT or an incomplete
recording, never a successful END. Save sender/kernel logs and check that SSH
remains responsive with the same boot ID. Then run an ordinary clean pattern
capture to verify recovery without rebooting. Repeat for each board. A recorder
exit of zero only means the fault injector ran; it does not establish recovery.
