# Known-pilot tracking and relative bearing likelihood

The two live RFSoCs received the repeating bundled Pluto waveform at 2400 MHz.
The operator reconfirmed **2 m physical antenna spacing** and Pluto approximately
**2.5 m from the midpoint at 0° broadside**. These are eyeballed positions, not
independent angle-accuracy ground truth. Receiver clocks, MTS, and the loaded
FPGA image were left in place.

`pilot-on-state.json` records a live, calibrated 2 m configuration. The known
code match was 0.990 on the left and 0.991 on the right, with pilot phase
coherence 0.99993. All 64 carrier-phase direction hypotheses remained visible.
Their peak-normalized likelihoods ranged from 0.968 to 1.000: the delay evidence
was too weak to resolve the aliases (`aliases_resolvable: false`). Front/back
mirrors remain tied. This demonstrates source-specific detection and coherent
phase measurement, not unique position, range, or angular accuracy. `pilot-on-series.json` preserves 40 observations (33 distinct updates) over
10.056 s; all passed the pilot and bearing-validity gates. This pilot
projection coherence is not the earlier spectrum-based coherence statistic.

`pilot-off-state.json` preserves the earlier live stop test: the helper confirmed
TX shutdown, the code detector rejected the remaining RF, and no bearing
candidates remained. Its settings still contain an operator experiment of **1 m**;
the physical spacing was 2 m. Use this artifact only for the geometry-independent
source-identity/shutdown check, not for angular validation. The off-state
envelope match was 0.0349 and peak ratio 1.025, below the detection gates.

Each NPZ contains **one 65,536-sample paired I/Q window**, 13.1072 ms at nominal
5 MS/s, plus JSON metadata and receiver provenance. Right samples use a fixed
calibration-derived interpolation onto the left sample grid; no phase correction
is applied. State, I/Q, and screenshots were requested separately, so they need
not show the identical update. The GUI records only a rolling buffer, not a
continuous session archive. The screenshot filenames describe the configured
baseline, not independently validated angles.

The matcher identifies the pinned waveform, estimates timing and carrier offset
from the left input, and uses one common template for both aligned inputs. Its
calibration-only independent code timing establishes the receiver sample-index
mapping. Tracking does not independently fit away the right receiver's spatial
phase. Candidate likelihoods compare calibrated phase slope across pilot
frequencies with explicit uncertainty; they are relative model evidence, not
confidence percentages. Cyclic timing does not provide time of flight.

Validation included 117 passing host/board-control unit tests (`host-tests.log`),
real pilot-on/off reception, UI controls, I/Q export, and desktop/mobile rendering.
The calibration lifetime of 300 s is an expiry policy; it does not establish
300 s phase stability. Handedness and off-broadside accuracy still require a
physically measured source-position experiment.
