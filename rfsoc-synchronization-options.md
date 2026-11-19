# Adapting wireless synchronization to RFSoC 4x2

## Objective

Extend the existing 2.4 GHz wireless synchronization system to support coherent reception on an RFSoC 4x2, including a receiver that downconverts 28 GHz RF to an intermediate frequency (IF).

Two architectures are feasible:

- **Option A:** Retain the ESP32-S3 SDR as a synchronization module and export its disciplined 20 MHz reference.
- **Option B:** Implement the synchronization waveform and algorithm on RFSoC DAC1/ADC1, while ADC2 receives the 28 GHz system’s IF.

The hardware supports the necessary clocking paths. Neither architecture has yet been validated end to end on the target hardware.

## What coherent operation requires

The design must address four distinct requirements:

1. **Frequency agreement:** Nodes maintain the same effective sample rate and RF frequency.
2. **Timing alignment:** Samples and transmissions correspond to a shared time reference.
3. **Repeatable oscillator phase:** Clock dividers and digital oscillators start in a controlled state, or their offsets are measured.
4. **28 GHz channel calibration:** The external mixer LO and propagation channel contribute phase that must be controlled or estimated.

Synchronizing the 2.4 GHz subsystem establishes a timing and frequency basis. It does not, by itself, measure the 28 GHz propagation-channel phase.

## Option A — External ESP32-S3 synchronization module

### Signal flow

```mermaid
flowchart TD
    AIR["2.4 GHz wireless synchronization"] <--> ESP["ESP32-S3 SDR: chirp, estimate, and steer"]
    ESP -->|"Disciplined 20 MHz"| DIST["Clock distribution buffers"]
    DIST --> CLK["RFSoC CLK_IN"]
    CLK --> TREE["LMK → LMX → converter clocks"]
    TREE --> ADC["RFSoC ADC and digital mixer"]
    DIST --> DIV["Hardware divide by 2 and buffer"]
    DIV -->|"10 MHz reference"| LO["28 GHz receiver LO synthesizer"]
    LO --> MIX["RF-to-IF mixer"]
    RF["28 GHz RF input"] --> MIX
    MIX -->|"IF"| ADC
    ESP -.->|"Hardware-timed event"| SYNC["SYNC_IN and coordinated timing initialization"]
    SYNC -.-> TREE
```

The synchronization event and converter/NCO initialization require a coordinated procedure; the diagram does not imply SYNC_IN directly resets the data path.

### How it works

The ESP32-S3 SDR continues chirping and estimating synchronization corrections at 2.4 GHz. Its exported 20 MHz signal becomes the RFSoC’s frequency reference.

**The essential condition is that the algorithm disciplines the exported clock.** Correcting only the ESP32 SDR’s transmitted waveform would not automatically discipline its 20 MHz output.

On RFSoC, the external reference enters the LMK04828 through CLK_IN. The LMK and LMX synthesizers establish the converter clock frequencies. Because the digital mixer NCOs operate relative to the sample rate, their physical frequencies follow the disciplined clock.

The published RFSoC-PYNQ profile uses a 10 MHz reference divided by 125. A candidate configuration for 20 MHz selects external CLKin0 and divides it by 250, preserving the 80 kHz PLL1 comparison frequency. This is a derived configuration requiring bench validation. [RFSoC clock profile](https://github.com/Xilinx/RFSoC-PYNQ/blob/master/boards/RFSoC4x2/packages/tics/tics/register_txts/LMK04828_245.76.txt)

### Hardware and initialization

The published V3I1 schematic, dated May 23, 2024, shows an AC-coupled CLK_IN path with two fitted 49.9 Ω shunts, giving approximately 25 Ω loading at 20 MHz. A suitable buffer and verified input amplitude are therefore required. Confirm component population against the actual board revision.

SYNC_IN is a separate DC-coupled control input. It requires a controlled logic event and appropriate LMK/LMX configuration; it is not a replacement for the continuous reference. The board manual identifies LMK OUT1 and OUT5 as the downstream synthesizer synchronization paths. [Schematic, sheet 16](https://www.realdigital.org/downloads/1859152f898cfb0d53c4792e23e91b35.pdf), [board manual](https://www.realdigital.org/downloads/d6a7543b5033e5dadde272a48bcb5090.pdf)

Converter multi-tile synchronization, synchronized NCO phase resets, and capture timing complete the alignment procedure.

### Assessment

Option A preserves all RFSoC RF channels and reuses the existing synchronization implementation. It also provides a straightforward way to supply the external 28 GHz synthesizer: divide and buffer the disciplined 20 MHz to produce 10 MHz, if that synthesizer accepts it.

Its main risks are exported-clock quality, PLL tracking behavior, and startup phase ambiguity. A shared reference establishes frequency agreement, but the external LO may still require synchronization or phase calibration. The divide-by-two circuit also needs controlled initialization if its startup phase matters.

## Option B — Synchronization implemented on RFSoC

### Signal flow

```mermaid
flowchart TD
    DAC["RFSoC DAC1: synchronization waveform"] --> AIR["2.4 GHz wireless synchronization"]
    AIR --> ADC1["RFSoC ADC1: synchronization reception"]
    ADC1 --> EST["Synchronization estimator"]
    EST -->|"Timing, frequency, and phase estimates"| CORR["Digital mixer, phase correction, and resampling as needed"]
    RF["28 GHz RF input"] --> MIX["RF-to-IF mixer"]
    LO["External 28 GHz receiver LO"] --> MIX
    MIX -->|"IF"| ADC2["RFSoC ADC2"]
    ADC2 --> CORR
    CORR --> DATA["Corrected receive data"]
    CLOCK["RFSoC clock tree and aligned converter tiles"] -.-> DAC
    CLOCK -.-> ADC1
    CLOCK -.-> ADC2
    REF["LO reference discipline or in-band phase tracking required"] -.-> LO
```

### How it works

DAC1 and ADC1 implement the existing synchronization algorithm. ADC2 acquires the IF signal, and the synchronization estimates are transferred to its digital processing path.

The shared clock system makes this transfer possible, but it is not automatic. The implementation must define how each estimate affects data reception:

| Estimated error | Possible correction |
|---|---|
| Carrier-frequency offset | Data-channel NCO frequency adjustment |
| Phase offset | Complex phase rotation or NCO phase adjustment |
| Sample-time offset | Capture alignment and fractional-delay correction |
| Sampling-rate mismatch | Resampling or physical clock steering |

A useful first implementation could leave the RFSoC clock free-running and achieve coherence through digital correction. Physically steering the board’s timebase would require an additional control design.

ADC/DAC tile alignment and synchronized NCO updates remain necessary where the algorithm depends on deterministic inter-channel timing. AMD provides an RFSoC MTS implementation and supports externally triggered DAC NCO phase synchronization. [AMD MTS example](https://github.com/Xilinx/RFSoC-MTS), [NCO synchronization documentation](https://docs.amd.com/r/en-US/pg269-rf-data-converter/RF-DAC-Numerical-Controlled-Oscillator-and-Mixer)

### The external LO dependency

If the 28 GHz LO is independent, its drift and phase noise are generally not observable from the 2.4 GHz synchronization channel alone.

Option B therefore needs either:

- An external LO referenced to a controlled timebase, with residual phase calibrated; or
- A pilot or other measurement through the 28 GHz receive path that supports correction of the LO’s contribution.

The RFSoC board has no ready-to-use dedicated 10 MHz output. Its internal 10 MHz source does not inherit digital corrections made by the synchronization algorithm. The optional LMK clock-output SMA footprints do not constitute a configured 10 MHz output. [Schematic, sheets 15–16](https://www.realdigital.org/downloads/1859152f898cfb0d53c4792e23e91b35.pdf)

### Assessment

Option B integrates synchronization and data processing in one FPGA system and permits sample-domain timestamps and correction updates. It consumes one of the four ADCs and one of the two DACs.

Its main development work is porting the algorithm, preserving its timing assumptions, handling transmit leakage into the synchronization receiver, and proving that corrections transfer correctly to the IF channel.

## Comparison

| Consideration | Option A | Option B |
|---|---|---|
| Synchronization implementation | Existing ESP32-S3 SDR | Port to RFSoC |
| Primary correction mechanism | Discipline hardware reference | Explicit digital correction; optional clock steering |
| RFSoC resources consumed by sync | No RF ADC/DAC channels | One ADC and one DAC |
| Reference for external 28 GHz LO | Derive from disciplined 20 MHz | Requires a separate reference/control strategy |
| Main uncertainty | Exported-clock quality and phase transfer | Algorithm transfer and complete LO-error observability |
| Best fit | Initial integration using existing hardware | Integrated research platform with flexible correction |

## Recommended development path

**Start with Option A as the reference implementation, provided the ESP32-S3 module can export a genuinely disciplined 20 MHz clock.** It gives the clearest path to controlling both RFSoC frequency and the external 28 GHz LO reference.

Develop Option B against that measured baseline. Initially treat it as a digital synchronization architecture and explicitly define the interface between the estimator and ADC2’s correction chain.

The validation sequence should be:

1. **Reference tracking:** Apply a small known reference-frequency offset and verify proportional movement of a fixed RFSoC DAC tone using an independent measurement reference.
2. **Clock quality:** Measure phase noise, jitter, and settling under synchronization updates.
3. **Restart repeatability:** Repeat clock initialization, MTS, NCO resets, and capture starts; measure resulting phase offsets.
4. **End-to-end reception:** Feed a common 28 GHz signal to two receiver chains and measure relative phase drift and restart repeatability.
5. **Wireless operation:** Repeat with wireless synchronization, separating reference-transfer error from propagation and receiver-channel effects.

Acceptance limits should be set from the required coherent integration time, bandwidth, and allowable phase error. Both options remain viable; the decisive experiment is whether the complete 28 GHz receive chain maintains the required relative phase over that interval.
