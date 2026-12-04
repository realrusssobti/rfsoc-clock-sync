# Location of Emitters GUI

A local browser interface for configuring two-receiver spacing and frequency,
viewing received spectra, and tracking the bundled pilot waveform. It displays
all phase-consistent angle-of-arrival candidates with relative model likelihoods.
It measures neither emitter range nor a unique position. Live bearing accuracy
requires bench validation; a code match or a successful simulation alone does
not establish it.

## Run locally

From the `rfsoc-clock-sync` repository root:

```sh
python3 -m pip install -e './streaming/host[live]'
coherent-emitter-map
```

Open <http://127.0.0.1:8791>. The server binds only to loopback; `--port` changes
the port. The `live` extra installs NumPy, SciPy, and pexpect. For simulation
alone, the `analysis` extra is sufficient. Without installing the entry point:

```sh
PYTHONPATH=streaming/host python3 -m coherent_rx.emitter_server
```

Select **Simulation — no RF hardware**, click **Start listening**, then
**Calibrate at this position**. Calibration uses a separate simulated source
at the configured known position; the target starts at 25°. Move its slider in
**Simulation & phase convention** to explore candidates. This exercises the
display and estimator without SSH, receiver control, or RF transmission.

## Live prerequisites

The current bench defaults are left `192.168.3.1`, right `192.168.4.1`, SSH user
`xilinx`, deployment root `/home/xilinx/crx-stream-db61ea2`, and host receive
ports 9000/9001. Each board sends ADC_B, channel 1, at nominal 5 MS/s complex
int16. The host chooses the source address from the route to each board. These
connection defaults live in `CaptureConfig` in [live_capture.py](../live_capture.py);
they are not browser settings.

Both boards must already have compatible coherent-RX firmware, the matching
kernel driver and DT overlay, locally initialized RFDC/MTS, and a source
manifest matching the running node/configuration/epoch. The default firmware
path is `firmware/coherent_rx_stopfix.bit`, with its matching `.hwh`. Use the
idempotent-STOP firmware and compatible driver described in the
[board documentation](../../../board/README.md).

Deploy [capture_existing.py](../../../board/capture_existing.py) into
`streaming/board/` under the deployment root on **both** boards, alongside the
compatible existing `streaming/control.py`, sender, runtime, `node.json`,
firmware, and manifests. For the default deployment, copying just this helper
is:

```sh
scp streaming/board/capture_existing.py xilinx@192.168.3.1:/home/xilinx/crx-stream-db61ea2/streaming/board/
scp streaming/board/capture_existing.py xilinx@192.168.4.1:/home/xilinx/crx-stream-db61ea2/streaming/board/
```

The helper checks the loaded image and provenance. It does **not** download a
bitstream, rerun MTS, or reprogram the shared 20 MHz reference, ESP32, or clock
rates. Missing or mismatched prerequisites fail rather than trigger automatic
bring-up. Retuning changes the RFDC NCOs and, when needed, the ADC Nyquist zone,
resets NCO phase, and requires a new calibration.

SSH host keys must already be verified and present in `known_hosts`; capture
uses strict host-key checking. SSH/sudo can use existing key/passwordless
access. If either prompts for a password, set `CRX_SSH_PASSWORD` in the server's
environment before launching it. For a hidden prompt in zsh:

```sh
read -s 'CRX_SSH_PASSWORD?RFSoC SSH/sudo password: '
export CRX_SSH_PASSWORD
coherent-emitter-map
```

Do not put credentials in this README, browser fields, or committed files.
The GUI starts and stops acquisition over SSH; it needs exclusive access to
the board capture service and free host receive ports.

## Track the known pilot

1. Enter the measured antenna phase-center spacing and frequency of interest,
   then **Apply configuration**. Defaults are **2 m**, **915 MHz**, and a
   **100 kHz Spectrum highlight**. That width changes only the display; the
   exact-code matcher uses the fixed **800 kHz** pilot waveform. Receiver
   center is always the selected frequency minus 200 kHz: 914.8 MHz for the
   default. This places the pilot carrier at +200 kHz baseband, away from DC.
   The current receiver profile has an
   approximately ±500 kHz usable passband despite its 5 MS/s sample rate.
   The selected frequency can be 10.2–3800 MHz, excluding settings whose
   receiver center falls in the 1900–2100 MHz guard gap. **2400 MHz** selects
   a 2399.8 MHz receiver center in the second Nyquist zone.
2. Select **Live RFSoC receivers** and **Start listening**. Wait for both streams
   and spectra. Independent board sample epochs are not aligned yet, so no
   calibrated directions are available.
3. Position the Pluto at the entered known bearing and midpoint distance, then
   click **Start looped pilot**. With the default **2 m** antenna spacing,
   **0° broadside and 2.5 m from the midpoint** are the bench's eyeballed
   calibration geometry. Measure the actual positions for useful accuracy.
   This button requires the configured helper and both live receiver streams.
4. Click **Calibrate at this position**. Calibration reuses the running loop
   and aligns the independent sample epochs. Both receivers must match the
   exact bundled code; an unrelated broadband source or steady tone is not a
   substitute. The **Known-pilot lock** panel shows each receiver's code match,
   fitted frequency offset, and cyclic timing.
5. Leave the loop transmitting and move the pilot to track it. Keep the
   calibration-position fields unchanged: they describe where calibration
   occurred, not the pilot's current position. The sample-index mapping and
   instrument phase remain fixed, preserving the changing spatial phase.
   Inspect all candidate directions, their relative scores, and phase quality.
6. Recalibrate before the short validity window expires (**30 s** by default;
   configurable from **5 to 300 s**). Set the desired lifetime before calibrating;
   a longer policy does not demonstrate longer receiver phase stability.
   Stop before retuning or changing acquisition source; restart and calibrate
   again. Configuration changes affecting calibration, new epochs, stream
   faults, and stale samples invalidate or suppress directions.
7. **Stop pilot** ends transmission while leaving acquisition active. Acquisition
   **Stop** and server shutdown also stop the controlled pilot. Check the log
   for TX-off confirmation. Closing the browser tab leaves the server running.

The matcher estimates code timing and carrier-frequency offset from the left
receiver, then projects the **same template onto both receivers**. It verifies
code identity on both sides while retaining `right * conj(left)` spatial phase.
It does not independently retime or phase-normalize the right receiver to the
moving target. A CW spur or wrong code is rejected even when it is coherent
between receivers. Missing code lock clears bearing estimates; other RF may
still be visible in the spectrum.

The board helper supports receiver centers of 10–1900 MHz in Nyquist zone 1
and 2100–3800 MHz in zone 2 at 4 GS/s ADC rate. Zone 2 uses a positive aliased
NCO of `4 GHz - receiver center` to retain RF frequency and phase orientation;
the host does not conjugate I/Q. The 2 GHz boundary is excluded. These tuning
rules do not establish antenna response, usable sensitivity, or live bearing
accuracy at 2.4 GHz; those still require measurement.

## Optional frequency-selectable Pluto pilot

[pluto_pilot.py](../pluto_pilot.py) supplies bounded bursts or supervised loops
using the bundled trusted pilot waveform. Its carrier defaults to
915 MHz and accepts `--frequency-hz` from 325 MHz to 3.8 GHz, including 2.4 GHz.
It uses the same waveform when changing carrier. The installed package includes
`data/manifest.json` and `data/pilot.iq16`; no external waveform directory is
needed. Optional `--waveform-dir /path/to/pilot-assets` selects another copy of
those files, subject to the same pinned hash, length, and sample-rate checks:
1,048,576 complex samples at nominal 2.5 MS/s.

For transmission, the Pluto's libiio Python binding must be importable;
`--iio-python-path` can select its existing installation. The default device URI
is `usb:0.11.5`, with a serial identity check; `--uri` selects its current
connection address. To allow PLL quantization, the helper accepts LO readback
within **10 Hz** and sample-rate readback within **2 Hz** of their requested
values. It logs requested and actual values and rejects larger differences
before enabling RF.

Omitting `--transmit` validates the configuration and waveform without
accessing hardware. For example:

```sh
python3 -m coherent_rx.pluto_pilot --frequency-hz 2400000000
```

To connect it to the GUI, create a local executable wrapper such as
`pluto-pilot` using paths for your host:

```sh
#!/bin/sh
exec /absolute/path/to/python3 -m coherent_rx.pluto_pilot \
  --iio-python-path /absolute/path/to/libiio/python "$@"
```

Omit `--iio-python-path` when that Python already imports `iio`. Make the wrapper
executable and start the server with it:

```sh
chmod +x /absolute/path/to/pluto-pilot
coherent-emitter-map --pilot-command /absolute/path/to/pluto-pilot
```

**Start looped pilot** passes the selected frequency, `--loop`, `--gain-db 0`,
`--amplitude-scale 4`, and `--transmit` to the helper. `--loop` repeats until
stopped instead of using the bounded `--seconds` duration. It watches its parent
process and mutes if the controlling process exits; normal stop signals also
run TX cleanup. The wrapper above uses `exec` so that supervision follows the
GUI server. The log reports whether the helper confirmed `LO powerdown=1`.

The **Transmit 3 s Pluto pilot at selected frequency** checkbox remains available
when no loop is running. At calibration it requests a bounded `--seconds 3`
burst at the configured known position, with the same gain and amplitude
settings. An existing loop is reused instead of starting a second transmitter.
The receiver stays tuned 200 kHz below the selected carrier in either mode.
Without a configured helper, transmit the same trusted waveform separately;
the GUI cannot control that external transmitter.

## Interpret the map

Angles are clockwise from forward broadside: 0° forward, +90° toward the right
receiver. The phase convention is `right * conj(left)` for analytic `I + jQ`.
Verify handedness with a known source moved toward the right; broadside alone
cannot determine the correct **I/Q phase sign**.

At 915 MHz, wavelength is about 0.328 m and the 2 m baseline spans about 6.1
wavelengths. It therefore produces multiple integer-cycle aliases, in addition
to the inherent front/back ambiguity. **Show front half only** hides rear
candidates by assumption; it does not resolve them. Map rings and ray endpoints
are visual guides, not measured distances. Ray length and emphasis represent
relative likelihood, not range.

Each candidate's **% of peak likelihood** is its model score divided by the
largest score; 100% means strongest in that comparison, not certain or uniquely
correct. The scores use calibrated broadband phase slope (differential delay)
and its estimated uncertainty to compare carrier-phase aliases. They are
neither posterior probabilities nor confidence percentages, and depend on the
entered calibration geometry. Front/back mirrors have the same path difference
and therefore remain exactly tied. Missing or insufficient delay evidence
retains equal scores. The current 800 kHz pilot gives weak separation of aliases
in real bench data; a preferred score alone does not establish a unique bearing.

Unknown-target directions use a far-field model. For this default geometry,
the displayed Fraunhofer criterion `2 d² / λ` is about **24.4 m**; unknown range cannot
establish whether that approximation holds. At 2.4 GHz the same baseline spans
about 16 wavelengths and that criterion grows to about **64 m**. This is a
far-field modeling criterion, not measured range or a minimum detection distance.
Known-source calibration uses its entered range in a spherical path-difference
model, but this does not make nearby unknown targets locatable. The approximate
2.5 m calibration geometry, antenna phase centers, multipath, and placement
error affect calibration.

There is no transmit-time reference. **Cyclic timing** identifies position within
the repeating code, combining unknown transmit time and propagation delay; it
is not time of flight. Neither it nor the inter-receiver differential delay
provides absolute range here. The calibration midpoint distance is an input,
not a measured output.

Only the known pilot contributes bearings. Multiple copies of that code and
multipath are unresolved. Low code match, low coherence, or unstable phase
suppresses candidates; code lock does not establish an unobstructed direct path.
The GUI does not decode Bluetooth or track its frequency hopping. Phase spread
is an RMS diagnostic, not an angular confidence interval; spectral power is
relative, not calibrated dBm. Matching the pilot's carrier offset does not
correct differential receiver phase wander or sample-rate drift. The short
calibration expiry remains a policy, not a stability guarantee.

## Save I/Q and calibration

**Save I/Q window** downloads `emitter-iq.npz`: `left` and `right` complex64
arrays plus a JSON `metadata` scalar containing settings, source identity,
manifests, sample rate, alignment, and calibration. After alignment the right
window is interpolated onto the left sample grid; **no phase correction** is
applied. Before calibration these are independent windows. Simulation exports
are labeled as simulation in metadata.

```python
import json
import numpy as np

with np.load('emitter-iq.npz', allow_pickle=False) as capture:
    left, right = capture['left'], capture['right']
    metadata = json.loads(capture['metadata'].item())
```

The GUI retains a bounded rolling buffer, not a complete session recording.
Live samples are provisional until a clean END; exporting a window does not
certify a complete acquisition. **Stop** clears the current window and bearings,
so export first. For complete validated recordings, use the
[host recorder workflow](../../README.md).

Calibration JSON files are saved under
`~/.local/share/coherent-rx/emitter-map/`, or the directory passed to
`--data-dir`. They preserve provenance but are not automatically restored into
new epochs.
