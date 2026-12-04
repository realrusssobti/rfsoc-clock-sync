# Product

<!-- impeccable:product-schema 1 -->

## Platform
web

## Users
The RFSoC bench operator and team investigating coherent reception and emitter directions.

## Product Purpose
A local “Location of Emitters” GUI for the two connected RFSoC receivers. Configure antenna spacing and RF frequency, calibrate receiver phase from a known source, and display measured angle-of-arrival candidates.

## Operating Context
Left receiver is 192.168.3.1; right is 192.168.4.1. Antennas connect to ADC_B. The operator reports 2 m antenna spacing and a Pluto about 2.5 m from the midpoint at approximately zero-degree broadside. ESP32 clock synchronization runs separately and must not be disturbed. Existing MTS and FPGA configuration should be reused.

## Capabilities and Constraints
Two antennas supply a phase-based bearing constraint, not range or a unique 2D location. Front/back and spatial alias candidates must remain visible. An instrument-phase calibration must not remove the unknown emitter's spatial phase. Calibration is invalidated by tuning, acquisition epoch, geometry or configuration changes. The current 2 m baseline is many wavelengths at 915 MHz; approximate calibration geometry and near-field propagation limit accuracy.

## Implementation Decisions
Use the existing Python streaming/NumPy stack with a local HTTP service and self-contained HTML/CSS/JavaScript, following the repository's offline GUI pattern. This is an implementation choice, not a user-mandated framework. A distinctly labeled simulation supports reproducible validation. Live board addresses are fixed to the specified pair.

## Evidence on Hand
`bench-artifacts/2026-12-03-sync-before-after/` preserves actual before/after I/Q analysis and the team slide. It demonstrates short-run phase stability after sync restoration, not known-angle AoA accuracy or long-term phase stability.

## Product Principles
- Preserve observed spatial phase; show uncertainty and ambiguity.
- Identify simulation, live samples, stale data, and calibration state plainly.
- Keep capture and RF configuration changes explicit.
- Never invent emitter range or silently resolve multiple directions.
