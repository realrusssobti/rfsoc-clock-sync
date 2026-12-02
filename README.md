# RFSoC clock synchronization

[Start with the external-clock and multi-tile synchronization notebook](rfsoc-external-20MHz/all-in-one/START-HERE-External-Clock-MTS.ipynb). The [bring-up plan](option-a-bring-up-plan.md) and [clocking options](rfsoc-synchronization-options.md) describe the hardware setup.

[Continuous distributed RX implementation](streaming/README.md): FPGA capture,
Linux DMA/offload, host recording and cross-RFSoC pilot calibration. Locally
tested source; Vivado build and hardware validation are still required.

## November 19 RFSoC and Sentinel experiments

The master ESP32 transmitted a continuous pilot near 2.441 GHz. Its 20 MHz oscillator fed Sentinel C. The slave ESP32 supplied the external reference for the RFSoC, whose DAC_B fed Sentinel D. D was measured relative to C at 33 ms intervals. Both inputs used 75 Ω termination.

| Live run | Result |
|---|---|
| [Steering off/on/off](live/metrics.json) | The fitted timing slopes were +4.206, −0.00013 and +4.245 ns/s. The figure uses the corrected first-write and restoration boundaries. |
| [Ten minutes steered](live/steered-10min-JB4Inl/metrics.json) | 82.3 ps RMS, with −2.2 ps fitted timing change over 600.73 s. |
| [20 MHz](live/steered-20MHz-HD3es5/comparison.json) and [boosted 20 MHz](live/boosted-20MHz-hKZeqv/comparison.json) | Raising D from 0.29 to 0.72 Vpp reduced RMS from 114.9 to 100.4 ps. |
| [Boosted 125 MHz](live/boosted-125MHz-R61Xd4/comparison.json) | 1.15 Vpp produced 82.2 ps RMS. |
| [First freeze](live/freeze-125MHz-mKptsq/results.json) and [settled-start repeat](live/settled-freeze-125MHz-cqL8Up/results.json) | The 1.18 Hz ripple persisted through a 60 s hold at the last correction. In the repeat, the controller logged zero writes while frozen. |

The run folders contain Sentinel CSV exports, controller logs, instrument settings, DAC setup, analysis scripts, metrics and figures. The initial pilot preflight clipped; its records are in `live/pair`. The subsequent lower-power acquisition is in `live/pair-low-power`. The software replay directory includes the broadband and tone input captures and the November oscillator traces. October traces were excluded from the held-out evaluation.

## Reproduce the live plots

Run this from this directory with Python, NumPy and Matplotlib, or use:

~~~sh
MPLBACKEND=Agg uv run --with numpy --with matplotlib python reproduce_plots.py
~~~

The command regenerates figures and metric files in their original run folders. No hardware is needed. To reproduce one figure, run its analysis script from the directory containing the data. Live capture scripts assume the original bench ports, paths, board configuration and SSH access.

## Build the exact freeze controllers

Both runs have their own unmodified Rust source. Their freeze start times differ. From the repository root, run the following in a clean checkout with Cargo 1.95.0:

~~~sh
set -e
for run in live/*freeze-125MHz-*; do
    cp "$run/freeze-controller.rs" support/iqrx-host/src/bin/freeze-controller.rs
    cargo +1.95.0 build --locked --release --manifest-path support/iqrx-host/Cargo.toml --bin freeze-controller
    cp support/iqrx-host/target/release/freeze-controller "$run/freeze-controller"
    rm support/iqrx-host/src/bin/freeze-controller.rs
done
~~~

The capture scripts expect the respective executable in the run directory. The controller build inputs in `support/` and the bench archive were exported from [Kumo commit 25f8cdc](https://github.com/ucsdwcsng/esp_radar_s3_kumo/tree/25f8cdc).

## Offline drift replays

Run the Python scripts in `rfsoc-external-20MHz/drift-replay/` with NumPy and a Rust compiler available. The scripts use the estimator in this checkout. `adaptive_replay.py --forecast` runs the one-capture-ahead trigger sweep. `frozen_trace_replay.py` and `remaining_traces.py` evaluate the frozen threshold against the archived November instrument traces.
