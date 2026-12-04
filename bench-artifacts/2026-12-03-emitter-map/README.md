# Live emitter-bearing GUI validation — 3 December 2026

The web GUI acquired ADC_B from left `192.168.3.1` and right `192.168.4.1`,
calibrated against an OTA Pluto pilot, displayed all phase-consistent bearing
candidates, and exported I/Q. No FPGA download, MTS rerun, or shared-reference
reconfiguration was performed. Stop/restart and zone-1/zone-2 retuning worked
with the supervisor cleanup fix.

Geometry was explicitly provisional: 2.00 m antenna spacing, Pluto about 2.50 m
from the midpoint at approximately 0° broadside. These were eyeballed values.
Calibration defines that source as the entered known direction; these results
are repeatability observations, not independent angle-accuracy measurements.

| Pilot | Median coherence | Candidate nearest broadside | Candidates | Observed span |
|---|---:|---:|---:|---:|
| 915 MHz | 0.99854 | +0.113° to +0.286° | 26 | 7.759 s |
| 2400 MHz | 0.94996 | −0.072° to −0.005° | 64–66 | 7.731 s |

Both verification transmissions were bounded to 8 s; helper logs confirm LO
powerdown afterward. The 2.4 GHz LO read back 2399999998 Hz and the requested
2.5 MS/s Pluto sample rate read back 2499999 Hz. The helper allows small PLL
rounding (±10 Hz LO, ±2 Hz sample rate), recording actual values.

At 2.4 GHz a narrow coherent tone remained when Pluto was off. Its physical
origin was not established. `2400-pilot-off.json` preserves this separately.
For the 2.4 GHz pilot statistics, observations with power below 10 relative
units on either receiver were excluded; the pilot-on powers were about 24,
and off powers about 0.6/1.3. This is an amplitude-based segmentation, not a
precise transmit timestamp or proof of source identity. Full sampled time
series retain the excluded observations.

The 2 m baseline spans about 6.1 wavelengths at 915 MHz and 16 wavelengths at
2.4 GHz. All integer-cycle and front/back alternatives remain visible. Range
is not measured. Unknown-target directions assume far-field propagation
(2 d²/λ ≈24.4 m /64.0 m); the nearby known-source calibration uses spherical
path differences but does not make unknown nearby targets uniquely locatable.
Handedness still needs a physically measured off-broadside source test.

## Files

- `*-gui.png`: browser screenshots with live receiver data.
- `*-observation.json`: complete GUI state snapshots and receiver provenance.
- `*-iq-window.npz`: one 65,536-sample paired window each (13.1072 ms at 5 MS/s),
  not a continuous eight-second raw recording. Right samples use the frozen
  fractional delay alignment; no phase correction is applied. JSON metadata
  includes calibration and manifests. State and I/Q requests are separate,
  so the saved windows need not be from the identical update as the screenshot.
- `*-time-series.json`, `summary.json`: sampled GUI observations and statistics.
- `*-pilot.log`: bounded TX and shutdown confirmations.
- `2400-tuning.json`: receiver center 2399.8 MHz, zone 2, NCO +1600.2 MHz.

The 85 host/board-control tests passed, and browser checks covered simulation,
calibration, alias display, front-half filtering, I/Q download, stopped-state
clearing, mobile overflow, and JavaScript errors. UI testing used simulation;
the screenshots and radio results above used real hardware. This is a
selected-band phase estimator, not a Bluetooth decoder or hopping receiver.

## Known-pilot follow-up

[Known-pilot tracking validation](known-pilot/README.md) records the subsequent
exact-waveform detector, looping Pluto controls, likelihood-weighted hypotheses,
and pilot-off rejection. It includes a fresh live 2 m / 2400 MHz sample and
10.056 s of sampled GUI observations, with 117 passing host tests.
