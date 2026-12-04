# Sync restoration: before/after bench checkpoint

This snapshot preserves the measured evidence and presentation before starting the emitter-bearing GUI. Scripts retain bench-machine paths and are archival helpers, not a general deployment interface.

## Conditions

- Left receiver: 192.168.3.1; right receiver: 192.168.4.1; antennas on ADC_B.
- Before: `stopfix-live-burst-1`, analyzed in `stopfix-analysis-1`. The operator subsequently reported ESP32 sync had been down since 16:45. Earlier conclusions about phase-lock performance describe this sync-down condition, not functioning synchronization.
- After: `after-sync-no-mts-3`, analyzed in `after-sync-analysis-1`. Sync restored per operator; existing FPGA image, clock programming, and MTS state reused. Only the capture epoch was restarted. The first two no-MTS attempts failed preflight and did not transmit or acquire the comparison data.
- Both conditions: 32.7688192 seconds of clean streaming per board, 5 MS/s complex I/Q, a bounded eight-second 915 MHz OTA Pluto pilot. Pluto was switched off afterward.

## Results

Before: approximately 28.26 relative phase rotations in 7.96 seconds. After: -10.6 degrees net drift in 7.94 seconds, 16.2 degrees peak-to-peak and 3.6 degrees standard deviation. Phase is measured on raw I/Q after pilot-derived sample-delay alignment, with initial constant phase removed only.

Combining comparisons use the same sample alignment, filtering and amplitude/noise weighting. `raw_gain_db` applies no phase correction; `initial_phase_only_gain_db` applies one constant initial calibration; `gain_over_better_db` uses continuous pilot-based phase prediction on held-out samples. Thus “raw” does not mean independently timed, unaligned sample streams.

| Median gain over better receiver | Before | After |
| --- | ---: | ---: |
| No phase correction | -0.44 dB | +2.79 dB |
| Initial phase only | -0.48 dB | +3.20 dB |
| Continuous pilot tracking | +2.38 dB | +3.21 dB |

Without tracking, before-sync combining repeatedly cancels to about -13 dB. After-sync raw combining stays above +2.2 dB. Gain uses measured TX-off noise and is sensitive to the baseline; values near 3 dB are not evidence of super-ideal combining. This short run does not establish long-term stability, position/range, or deterministic relative phase after restart.

## Files and raw data

`team-summary/rfsoc-sync-raw-vs-pilot.png` and its HTML are the final team slide. Earlier slide variants are retained. The two `*-combining-comparison/heldout.json` files contain all three combining curves. Original recording SHA-256 values and capture metadata are in the copied recorder summaries. The original multi-gigabyte CRX/NumPy files remain at `/Users/rsobti/Documents/rfsoc-tools/captures/bringup/`; they are not copied into Git. The corrected firmware build remains under the repository's ignored `streaming/fpga/build/stop-fix/` directory; its hashes and validation record are included here.
