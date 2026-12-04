# Host recording and offline cross-node calibration

`coherent-rx` records the CRXM/CRX1 stream in `../CONTRACT.md`. The recorder and
inspector use Python's standard library. Analysis additionally uses NumPy and
SciPy. Python 3.9 or newer is supported.

## Live emitter-map GUI

The [Location of Emitters GUI](coherent_rx/web/README.md) configures antenna
spacing and receive frequency, shows live spectra, and tracks the bundled pilot
waveform with calibrated angle-of-arrival candidates. It includes a hardware-free
simulation, a supervised looped Pluto pilot, and a bounded calibration burst.
Candidate scores show relative model likelihood, not confidence. Spatial aliases,
front/back ambiguity, and unknown range prevent a unique emitter position.

```sh
python3 -m pip install -e './streaming/host[live]'
coherent-emitter-map
```

Open <http://127.0.0.1:8791>. Read the GUI's prerequisites before selecting live
receivers: it reuses the loaded firmware, clocks, and MTS state and requires a
known-position copy of the exact pilot waveform after starting or retuning.
The live sequence is **Start listening → Start looped pilot → Calibrate at this
position**, then move the pilot while retaining that calibration. **Stop pilot**,
acquisition **Stop**, or server shutdown mutes the controlled transmission.

## Record and inspect

From the repository root:

```sh
python3 -m pip install -e './streaming/host[analysis]'
coherent-rx record 0.0.0.0 node-a.crx --listen --port 9000 --timeout 60
coherent-rx inspect node-a.crx
```

Alternatively prefix commands with `PYTHONPATH=streaming/host` and use
`python3 -m coherent_rx`. Run a separate recorder/port for each board. Point each board sender
`crx-send --connect HOST:PORT` at its corresponding recorder. The receivers
need not start simultaneously. Without `--listen`, the host instead initiates
a connection, for use with compatible listening senders.
Neither TCP connection time nor host wall time is a sample epoch.

The recorder writes `.partial` data and an incremental `.index.jsonl.partial`.
Only a validated END frame publishes `.crx` and `.index.jsonl`. It preserves the
exact manifest and data bytes. `.summary.json` records completeness, counts,
nominal duration, and SHA-256 on success, or an error on failure. Unexpected EOF,
malformed lengths, counter gaps, changed configuration, overflow, lock-loss,
and ABORT do not produce a complete recording. Existing output files are never
intentionally overwritten. Socket inactivity has a configurable timeout
(default 10 s, including waiting for an inbound connection). RAM usage is one bounded frame; disk usage grows with duration.

The sample layout is `I0,Q0,I1,Q1,...` for ascending bits of `channel_mask`.
Samples are signed little-endian 16-bit integers. Frame sample indices are
local to the board epoch. `LOCAL_SYNC_VALID` proves only that the sender marked
local initialization complete; it is not independent proof of RF coherence.

For the FPGA digital test mode, also run:

```sh
coherent-rx inspect node-a.crx --verify-pattern
```

This checks every channel's `I=int16(sample_index)` and
`Q=int16(~sample_index)` across frame boundaries, including 16-bit wrap.
TEST_PATTERN data need not claim LOCAL_SYNC_VALID, and are rejected by RF
calibration/export. A clean pattern test validates transport, not analog RF
coherence.

## Export uncorrected I/Q

```sh
coherent-rx export node-a.crx node-a-window.iq --start 100000 --count 262144 --channel 0
```

The file is a single channel of interleaved `ci16_le`. Its JSON sidecar preserves
the manifest and source sample index. Load it with
`numpy.fromfile(path, dtype='<i2').reshape(-1, 2)`. Export and analysis validate
the entire recording, including its END, so a good-looking early window cannot
hide a later acquisition fault. Windows are limited to 2**24 samples.

## Align separate RFSoCs

ESP32-disciplined 20 MHz references do not by themselves identify corresponding
sample indices or remove downconverter/NCO phase offsets. Both receivers must
observe an overlapping common broadband pilot. Use a nonperiodic noise-like
sequence or a sufficiently long uniquely identifiable coded pilot; a steady
tone cannot identify delay. Select windows containing the same pilot segment:

```sh
coherent-rx calibrate node-a.crx node-b.crx a-to-b.json \
  --reference-start 100000 --target-start 150000 --count 262144 --max-delay 4096
coherent-rx apply node-b.crx a-to-b.json aligned-b.npy \
  --reference-start 101000 --count 200000
```

The bounded search is in samples relative to the two selected windows. It must
contain the true peak strictly inside its boundaries, and may be no more than
one quarter of the analysis window. If startup skew is larger, first locate
the common coded pilot and choose appropriate window offsets. This tool does
not infer arbitrary startup skew from unrelated captures.

The estimator uses normalized complex cross-correlation for integer delay,
cross-spectral phase slope for fractional delay, and blockwise phase slope for
residual carrier-frequency offset. It checks pilot bandwidth, peak ambiguity,
coherent bandwidth, and residual fit quality. Low-quality or periodic/tone-only
matches fail instead of silently creating a timing calibration.

The mapping is:

```
B_sample_index = A_sample_index + target_minus_reference_samples
```

The offset combines acquisition-start skew, propagation delay and hardware
delay; those effects cannot be separated with this measurement alone. B is
interpolated using a 65-tap Kaiser-windowed sinc, derotated by the fitted
frequency offset, and divided by the complex gain. Calibration DC estimates
are accounted for. Unsupported interpolation edges are cropped, never wrapped.
The output `.npy` is complex64 B on A's sample grid; its sidecar identifies the
reference/target epochs and output range. The uncorrected recordings remain
available.

A calibration is bound to node, epoch, configuration, channel and nominal rate.
By default it applies only within the pilot interval used for fitting.
`--allow-extrapolation` explicitly assumes the calibration remains valid
outside that interval and labels the result as extrapolated. Repeated pilot
windows are required to establish stability across a long run. The estimator
**does not estimate or correct sample-rate offset**, and residual carrier
frequency is measured against the declared nominal sample rate. Frequency
wander, nonstationary multipath, and independent LO phase noise can invalidate
a frozen fit. A successful fit is a measurement of pilot agreement within its
window, not proof of absolute timing or repeatable cross-board startup phase.

## Validation

```sh
python3 -m unittest discover -s streaming/tests -p 'test_host*.py' -v
```

Tests exercise TCP fragmentation, byte-exact recording, malformed frames,
truncation/gaps/faults, broadband delay and phase/CFO recovery, ambiguous pilot
rejection, epoch binding, and calibration application without wrapping edges.

## Residual phase wander

A constant CFO fit may fail to predict phase over a long epoch even when short
windows remain highly coherent. `coherent_rx.tracking.fit_phase_predictor`
fits phase/rate on an already delay-aligned training pilot;
`apply_phase_predictor` applies only to later target samples within a bounded
prediction horizon. It does not observe the held-out reference signal.
See `../bench/README.md` for the unique-burst experiment, guard intervals,
continuous held-out evaluation, measured noise baseline, and combined I/Q export.
