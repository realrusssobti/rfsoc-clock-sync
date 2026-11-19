# Option A bring-up plan for coherent 28 GHz reception

## Objective and decision gates

Bring up the ESP32-S3 SDR as a wireless synchronization module, distribute its disciplined 20 MHz reference to RFSoC 4x2, and establish measurable coherence through an external 28 GHz receive chain.

Proceed in stages: exported reference → RFSoC frequency lock → IF coherence → full 28 GHz coherence → wireless operation. Do not conflate frequency lock, phase stability during a run, and repeatable phase after restart.

**Current status:** Document-derived plan, not a tested configuration. The RFSoC schematic reviewed is V3I1, dated May 23, 2024. The actual board revision, installed clock profiles, sample rates, ESP32 module clock-generation circuit, and external downconverter remain to be identified.

The remembered term “bias tee” does not identify the downconverter. A bias tee combines DC and RF on one connection; it does not perform frequency conversion or establish an LO reference. Identify the actual module and its ports before connecting DC, a reference, or an LO.

## 1. Equipment and information to collect

- RFSoC 4x2, current working SD image/overlay, and backed-up LMK/LMX clock profiles.
- ESP32-S3 SDR with an accessible 20 MHz output and documentation of what the synchronization algorithm actually steers.
- Low-jitter clock fanout/buffers, appropriate level conditioning, and a resettable divide-by-two circuit if the external synthesizer requires 10 MHz.
- Oscilloscope with suitable probes, frequency counter or spectrum analyzer with an independent reference, and a stable bench reference source.
- IF signal source, splitter, cables, and attenuators.
- For end-to-end testing: a common 28 GHz source, suitable splitter/couplers, two complete receive chains, and simultaneous acquisition. Two chains on one RFSoC are an intermediate test; two independently clocked RFSoCs are required to demonstrate distributed operation.
- Record the downconverter model, RF/IF ranges, LO architecture and frequency, reference input requirements, LO drive requirements if external, DC power arrangement, conversion sideband, and phase-reset capabilities.

A source shared by two test receivers is intentional. A frequency measurement instrument sharing the reference being perturbed is not an independent frequency-discipline test.

## 2. Wiring

```mermaid
flowchart TD
    SYNC["ESP32-S3 wireless sync module"] -->|"Disciplined 20 MHz"| FAN["Buffered reference distribution"]
    FAN -->|"Conditioned 20 MHz"| CLK["RFSoC J14 CLK_IN"]
    FAN --> DIV["Resettable divide by 2 and output buffer"]
    DIV -->|"10 MHz only if supported"| LO["External receiver LO reference input"]
    SYNC -.->|"Hardware-timed logic event"| EVT["Event buffer and timing control"]
    EVT -.-> J13["RFSoC J13 SYNC_IN"]
    EVT -.-> PL["Separate compatible PL timing input"]
    EVT -.->|"If supported"| LS["External LO phase-sync input"]
    RF["28 GHz RF"] --> MIX["Identified downconverter"]
    LO --> MIX
    MIX -->|"IF through appropriate conditioning"| ADC["RFSoC ADC input"]
```

The LO block represents the synthesizer/reference subsystem; its physical ports depend on the selected hardware. Do not connect a 10 MHz reference to an RF LO-drive port.

| Connection | Implementation and checks |
|---|---|
| Sync module → fanout | Verify actual output voltage, waveform, load capability, jitter, and whether steering changes this clock. Avoid a passive tee that changes loading. |
| Fanout → J14 CLK_IN | Coax; condition amplitude for the actual board load. Published circuitry has R135/R138 = 49.9 Ω shunts and R134 = 0 Ω, approximately 25 Ω at 20 MHz. |
| Fanout → divide-by-two → LO reference | Only after confirming the module accepts 10 MHz and determining its voltage, impedance, waveform, and coupling requirements. Use deterministic divider reset if startup phase matters. |
| Event buffer → J13 SYNC_IN | DC-coupled logic; optional R131 termination is unpopulated in the schematic. Design for a high-impedance receiver, not a presumed 50 Ω input. |
| Event → PL input | Separate path for epoch/capture timing. Select an available connector pin and level translator from the actual board constraints. J13 is not a generic FPGA trigger input. |
| Downconverter IF → ADC | Confirm IF frequency, ADC operating band, maximum input power, DC content, and required attenuation/filtering before connection. |
| Bias tee, if present | Identify RF-only, DC-only, and RF+DC ports. Keep unintended DC out of clock and ADC connectors. |

For the LMK MOS input mode in the reviewed profile, the specified AC-coupled single-ended input range is 0.35–2.4 Vpp, with minimum input slew rate 0.15 V/ns. Start with a buffered square wave around 1 Vpp **measured under the board load**, not the generator’s nominal setting. Do not assume a slow 20 MHz sine satisfies slew requirements.

For SYNC_IN, the LMK specifies low ≤0.4 V and high ≥1.2 V, up to its supply. A properly buffered 0–3.3 V event is a candidate. Verify overshoot and actual receiver voltage. A generator’s 50 Ω amplitude setting can give twice the displayed voltage into a high-impedance load. Do not prescribe pulse width until the chosen LMK synchronization mode and timing constraints are resolved. [Schematic](https://www.realdigital.org/downloads/1859152f898cfb0d53c4792e23e91b35.pdf), [LMK datasheet](https://www.ti.com/lit/ds/symlink/lmk04828.pdf)

## 3. Stage 1 — Prove the exported clock is disciplined

1. Measure the sync module’s 20 MHz output using an independently referenced instrument, first with steering disabled and then enabled.
2. Log frequency, phase/time error, steering commands, and wireless lock state together.
3. Introduce a controlled small frequency correction through the actual steering mechanism. Verify that the exported clock changes, not just the transmitted chirp.
4. Check waveform integrity under the intended fanout load. Check for missing edges or phase steps during updates.
5. Measure settling after a correction and behavior during loss and reacquisition of the wireless reference.

**Gate:** The exported clock demonstrably follows the estimator’s correction, remains electrically valid, and has characterized phase continuity. If the algorithm only corrects waveform samples or an RF mixer NCO, stop: Option A requires additional clock discipline hardware or firmware.

## 4. Stage 2 — Configure external 20 MHz on RFSoC

Back up the running configuration and preserve the original working overlay. Start with a clean bench 20 MHz source before substituting the ESP32 module.

The published `LMK04828_245.76.txt` contains CLKin0_R = 125, CLKin1_R = 125, PLL1_N = 2000, and manual selection of CLKin1. With the 160 MHz VCXO:

- Existing comparison: 10 MHz / 125 = 160 MHz / 2000 = 80 kHz.
- Proposed comparison: 20 MHz / 250 = 80 kHz.

Candidate edits **only for this exact starting profile**:

| LMK address | Existing data | Proposed data | Full proposed write | Purpose |
|---|---|---|---|---|
| 0x147 | 0x1A | 0x0A | 0x01470A | Select external CLKin0 manually; preserve other fields |
| 0x153 | 0x00 | 0x00 | 0x015300 | Upper bits of CLKin0 divider |
| 0x154 | 0x7D | 0xFA | 0x0154FA | Set CLKin0 divider to 250 |

Keep PLL1_N and the downstream frequency plan unchanged for this first test. Do not set a library’s LMK output-frequency argument to 20 MHz: the number in this profile identifies an output configuration, not the external reference frequency. Use the installed clock loader’s supported mechanism to load a distinct custom profile, and verify overlay initialization does not overwrite it.

1. Load the known overlay and custom clock profile in the order required by the installed software.
2. Confirm external CLKin0 selection and actual register values through supported readback or a captured write log; log failures explicitly.
3. Verify LMK PLL1/PLL2, both LMXs, and active RFDC tile PLLs lock where applicable. LED lock alone is insufficient.
4. Verify expected sample/output frequencies and successful ADC acquisition.
5. Generate a fixed DAC tone. Perturb the external reference by +1 ppm within the clock system’s lock range: +20 Hz at 20 MHz. After settling, a nominal 915 MHz DAC tone should move approximately +915 Hz. Keep its tuning word fixed.
6. Repeat with the ESP32 reference. Record transient phase excursions during steering as well as steady-state frequency.

**Gate:** Measured frequency follows the external reference proportionally, all required PLLs stay locked, and data acquisition remains valid. If a DAC test is unavailable, use a known independently referenced IF tone and a model of its measured frequency versus sample-clock error; do not treat software-reported sample rate as a measurement.

Sources: [published LMK profile](https://github.com/Xilinx/RFSoC-PYNQ/blob/master/boards/RFSoC4x2/packages/tics/tics/register_txts/LMK04828_245.76.txt), [LMK register definitions](https://www.ti.com/lit/ds/symlink/lmk04828.pdf).

## 5. Stage 3 — Establish timing and phase initialization

There are separate initialization layers: LMK clock-divider alignment, LMX phase synchronization, RFDC tile alignment, NCO phase, and capture epoch.

### Clock-chip configuration work

- Configure LMK SYNC mode/polarity and output synchronization masks deliberately. The stock profile has 0x144 = 0xFF, masking output-divider synchronization; do not simply clear every bit without reviewing the affected outputs.
- Enable and configure LMK OUT1/OUT5 for the downstream LMX SYNC paths. Their output format must suit the board’s AC-coupled, single-ended routing to the LMX pins.
- Generate a complete LMX phase-sync profile for the actual input/output frequencies. The stock R0 value 0x241C has VCO_PHASE_SYNC disabled. Enabling this feature can change the feedback division, so setting one bit is not a complete conversion.
- Determine TI’s synchronization category, included divide, N-divider changes, SYNC pin enable/mode, calibration behavior, and pulse timing. Verify resulting output frequencies before proceeding.
- Characterize LMK output phase relative to the external reference across restarts. A common reference does not, by itself, remove every divider phase ambiguity.

These are required configuration tasks, not yet validated register patches. Use TI TICS Pro and the corresponding device procedures to produce versioned profiles. [LMX synchronization procedure, §7.3.10](https://www.ti.com/lit/ds/symlink/lmx2594.pdf), [board manual](https://www.realdigital.org/downloads/d6a7543b5033e5dadde272a48bcb5090.pdf).

### RFDC and SYSREF constraint

Use an MTS-capable overlay with matching sample rates, PL clocks, SYSREF, and tile masks. Record returned MTS status and latencies. AMD requires continuous analog and PL SYSREF for the duration of MTS.

**Important qualification to the architecture report:** AMD’s prescribed multi-device NCO phase-update scheme requires DC-coupled analog SYSREF for controlled pulse operation. The published RFSoC board shows AC coupling on relevant SYSREF paths. Do not assume a single pulse through this hardware implements that procedure reliably. Audit the complete ADC/DAC SYSREF route against the board revision and selected overlay.

Choose one verified route:

- **Calibrated receive mode for initial bring-up:** complete MTS, initialize NCOs, acquire a common pilot, estimate the remaining phase/delay offset, and apply a digital correction. Recalibrate after any reset or lock loss.
- **Deterministic startup mode:** implement and verify a supported digital-feature synchronization procedure for the actual coupling and IP version; modify hardware only if the chosen procedure requires it. Then prove repeatability without per-run phase fitting.

A software-triggered NCO reset on separate boards is not a common hardware epoch. A PL timestamp input also does not automatically establish RFDC NCO phase.

Sources: [AMD SYSREF requirements](https://docs.amd.com/r/en-US/pg269-rf-data-converter/SYSREF-Signal-Requirements), [digital feature synchronization](https://docs.amd.com/r/en-US/pg269-rf-data-converter/Digital-Feature-Synchronization), [MTS reference design](https://github.com/Xilinx/RFSoC-MTS).

### Proposed startup state machine

```mermaid
flowchart TD
    REF["Reference stable; receive data marked invalid"] --> CLK["Program and verify LMK and LMX profiles"]
    CLK --> CS["Execute verified clock synchronization sequence"]
    CS --> LOCK["Wait for all required locks and settling"]
    LOCK --> LO["Initialize external LO and its supported phase procedure"]
    LO --> MTS["Run RFDC MTS with valid SYSREF"]
    MTS --> NCO["Initialize digital mixers and establish capture epoch"]
    NCO --> PILOT["Measure pilot phase and delay"]
    PILOT --> RUN["Apply allowed calibration; enable coherent receive"]
    RUN -->|"Lock loss, reset, or invalid timing"| REF
```

The exact order of clock sync and lock checks must follow the generated device profiles. Do not repeatedly reset clock dividers during normal reception. Continuous wireless steering should adjust the reference smoothly; reacquisition is a separate invalid-data interval.

## 6. Stage 4 — IF-only coherence tests

Begin without the 28 GHz hardware to isolate clock/data-path problems.

1. Split a stable IF tone into two ADC inputs on one RFSoC, using matched cables and suitable attenuation. Record simultaneous complex samples without clipping.
2. Measure relative phase, residual frequency difference, and amplitude over at least 60 seconds. Repeat during reference-steering updates.
3. Use a modulated pilot or multiple tones across the intended IF band to estimate integer and fractional delay; a single tone cannot resolve broadband timing ambiguity.
4. Repeat on two RFSoCs sharing a wired reference and controlled timing events.
5. Repeat acquisition restart, NCO reset, overlay reload, clock reprogramming, and power cycling separately. Use 20 repetitions initially, then 100 for the final configuration.

**Gate:** Stable phase during a run and documented startup behavior. A constant offset removable with one calibration is acceptable for calibrated mode. A changing phase slope, cycle slip, or unreported sample jump is not.

## 7. Stage 5 — Full 28 GHz receiver tests

Identify the receiver hardware before this stage. The LO is generally near 28 GHz, not necessarily exactly 28 GHz; select RF, LO, and IF consistently with its sideband and operating range.

```mermaid
flowchart LR
    SRC["Common 28 GHz test source"] --> SPLIT["RF splitter and calibrated paths"]
    SPLIT --> RXA["Downconverter A and LO A"]
    SPLIT --> RXB["Downconverter B and LO B"]
    RXA --> A["RFSoC A IF capture"]
    RXB --> B["RFSoC B IF capture"]
    A --> CMP["Aligned complex samples: relative phase, delay, coherence"]
    B --> CMP
    RA["Reference A"] -.-> RXA
    RA -.-> A
    RB["Reference B"] -.-> RXB
    RB -.-> B
```

Run the following progression, keeping RF paths fixed:

| Test | Reference/LO arrangement | What it isolates |
|---|---|---|
| Common-LO baseline, if hardware permits | One shared LO and wired reference | IF chain, sampling, and fixed RF path offsets |
| Independent LO baseline | Separate LOs, both locked to common wired reference | LO phase stability and restart ambiguity |
| Complete Option A | Each node uses its own wirelessly disciplined 20 MHz; its LO uses the locally derived reference | End-to-end wireless reference transfer |
| Steering stress | Controlled correction updates while receiving | PLL dynamics and transient loss of coherence |
| Restart matrix | Restart LO, RFSoC clocks, NCOs, and full node separately | Which initialization layer changes phase/delay |
| Link interruption | Remove/reacquire wireless sync while recording validity flags | Holdover, loss detection, and recovery |

First use a split cabled source to remove changing propagation as a confounder. Only then move to over-the-air 28 GHz reception with fixed geometry, followed by motion/channel-change experiments.

## 8. Measurements and provisional acceptance criteria

For aligned high-SNR complex tone captures, compute relative phase as `unwrap(angle(zA * conj(zB)))`. Estimate relative frequency from phase slope divided by 2π. Account for mixer sideband/sign inversion before comparing streams.

Report separately:

- Raw relative frequency and phase drift: do not remove a fitted slope from the pass/fail trace.
- Residual phase noise after removing the reported slope, as a diagnostic only.
- Startup phase distribution with no per-run calibration.
- Phase stability after one calibration at the start of a run.
- Delay offset and stability from broadband pilot correlation.
- Coherence magnitude `abs(mean(exp(j * relative_phase)))` over the selected integration window.

**Provisional engineering targets, to replace with thesis requirements:** choose a 100 ms coherent integration window, ≤10° phase drift over that window, ≤5° residual phase RMS, no cycle slips/sample jumps, and coherence magnitude ≥0.99 under adequate SNR. A constant slope consuming a 10° budget over 100 ms corresponds to ≤0.278 Hz relative frequency error. Drift and noise must also satisfy the combined coherence target; separate limits are not independent budget allowances.

For deterministic startup mode, use ≤10° circular spread about one fixed baseline across restart trials as an initial target. For calibrated mode, explicitly allow one new pilot calibration per restart and report the raw offsets too. Never claim deterministic startup from traces that have each been independently phase-fitted.

At 28 GHz, 10° of carrier phase corresponds to about 0.99 ps of equivalent RF delay. This illustrates sensitivity; it is not a claim that every trigger must achieve 0.99 ps accuracy. Fixed offsets can be calibrated, while changing path delay, LO phase, and timebase errors must remain within the measured system budget.

## 9. Logs and final deliverables

Save the exact clock profiles and checksums, software/overlay versions, board revisions, RF/IF/LO frequencies, sample rates, NCO tuning/settings, event configuration, lock status, MTS latencies, timestamps, reference corrections, temperature where available, and raw complex captures.

Produce four plots for each configuration: reference error versus time, raw relative phase versus time, startup phase distribution, and coherence versus integration duration. Include delay estimates for the wideband tests.

The completed bring-up should establish which claim is supported:

1. Frequency disciplined only.
2. Phase stable within a run after calibration.
3. Repeatable phase across restarts without recalibration.
4. End-to-end distributed 28 GHz coherence while wireless synchronization is actively steering.

The immediate executable work is Stages 1–2 and the IF test setup. The 28 GHz wiring and final phase-reset profiles remain gated on identifying the actual clock-generation and downconverter hardware.
