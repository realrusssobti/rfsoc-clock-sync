//! Pilot measurement in sample coordinates. No host arrival timestamp enters
//! phase estimation, and no estimator statistic is a calibrated accuracy bound.
use rustfft::{FftPlanner, num_complex::Complex};
use std::f64::consts::{PI, TAU};

#[derive(Clone, Copy, Debug)]
pub struct EstimatorConfig {
    pub sample_rate_hz: f64,
    pub expected_beat_hz: f64,
    pub search_half_width_hz: f64,
    pub minimum_snr_db: f64,
    pub maximum_phase_rms_rad: f64,
    /// Per-component full scale; use infinity when clipping is checked upstream.
    pub clip_level: f64,
}

impl Default for EstimatorConfig {
    fn default() -> Self {
        Self {
            sample_rate_hz: 250_000.0,
            expected_beat_hz: 20_000.0,
            search_half_width_hz: 10_000.0,
            minimum_snr_db: 20.0,
            maximum_phase_rms_rad: 0.25,
            clip_level: f64::INFINITY,
        }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Measurement {
    pub first_sample: u64,
    pub samples: usize,
    pub beat_hz: f64,
    pub residual_hz: f64,
    /// Phase after removing expected beat, at the window's center, in (-pi, pi].
    pub phase_rad: f64,
    pub phase_rms_rad: f64,
    pub phase_peak_rad: f64,
    /// Full-band observed unwrapped phase extrema relative to the fitted window center.
    /// Expected beat is removed; residual slope and noise remain jointly present.
    pub phase_min_from_center_rad: f64,
    pub phase_max_from_center_rad: f64,
    pub coherence: f64,
    /// Coherent fitted tone power divided by complex fit-residual power.
    pub snr_db: f64,
    pub rms_amplitude: f64,
}

impl Measurement {
    /// Exact extrema of the observed sample phase relative to an unwrapped target.
    /// No filtering or independent worst-case slope/noise summation is applied.
    pub fn observed_phase_bound_rad(&self, target_error_rad: f64) -> f64 {
        if !target_error_rad.is_finite()
            || !self.phase_min_from_center_rad.is_finite()
            || !self.phase_max_from_center_rad.is_finite()
            || self.phase_min_from_center_rad > self.phase_max_from_center_rad
        {
            return f64::INFINITY;
        }
        (target_error_rad + self.phase_min_from_center_rad)
            .abs()
            .max((target_error_rad + self.phase_max_from_center_rad).abs())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reject {
    Configuration,
    TooShort,
    InvalidSample,
    Clipping,
    NoPilot,
    AmbiguousPilot,
    LowSnr,
    UnstablePhase,
    SampleOverflow,
    SegmentChanged,
    OverlappingSamples,
    GapTooLong,
    PhaseAmbiguous,
}

pub struct PilotEstimator {
    config: EstimatorConfig,
    planner: FftPlanner<f64>,
}

impl PilotEstimator {
    pub fn new(config: EstimatorConfig) -> Result<Self, Reject> {
        if !config.sample_rate_hz.is_finite()
            || config.sample_rate_hz <= 0.0
            || !config.expected_beat_hz.is_finite()
            || !config.search_half_width_hz.is_finite()
            || config.search_half_width_hz <= 0.0
            || config.expected_beat_hz.abs() + config.search_half_width_hz
                >= config.sample_rate_hz / 2.0
            || !config.minimum_snr_db.is_finite()
            || !config.maximum_phase_rms_rad.is_finite()
            || config.maximum_phase_rms_rad <= 0.0
            || config.clip_level.is_nan()
            || config.clip_level <= 0.0
        {
            return Err(Reject::Configuration);
        }
        Ok(Self {
            config,
            planner: FftPlanner::new(),
        })
    }

    pub fn estimate(&mut self, iq: &[[f64; 2]], first_sample: u64) -> Result<Measurement, Reject> {
        let c = self.config;
        let n = iq.len();
        if n < 64 {
            return Err(Reject::TooShort);
        }
        first_sample
            .checked_add(n as u64)
            .ok_or(Reject::SampleOverflow)?;
        if iq.iter().flatten().any(|x| !x.is_finite()) {
            return Err(Reject::InvalidSample);
        }
        if iq.iter().flatten().any(|x| x.abs() >= c.clip_level) {
            return Err(Reject::Clipping);
        }
        let mean = iq
            .iter()
            .fold(Complex::new(0.0, 0.0), |a, v| a + Complex::new(v[0], v[1]))
            / n as f64;
        let signal: Vec<_> = iq.iter().map(|v| Complex::new(v[0], v[1]) - mean).collect();
        let power = signal.iter().map(|v| v.norm_sqr()).sum::<f64>() / n as f64;
        if !power.is_finite() || power <= 1e-24 {
            return Err(Reject::NoPilot);
        }
        let mut spectrum: Vec<_> = signal
            .iter()
            .enumerate()
            .map(|(i, v)| v * (0.5 - 0.5 * (TAU * i as f64 / (n - 1) as f64).cos()))
            .collect();
        self.planner.plan_fft_forward(n).process(&mut spectrum);
        let bin_hz = c.sample_rate_hz / n as f64;
        let frequency = |i: usize| {
            if i <= n / 2 {
                i as f64 * bin_hz
            } else {
                (i as f64 - n as f64) * bin_hz
            }
        };
        let peak = (0..n)
            .filter(|&i| (frequency(i) - c.expected_beat_hz).abs() <= c.search_half_width_hz)
            .max_by(|&a, &b| spectrum[a].norm_sqr().total_cmp(&spectrum[b].norm_sqr()))
            .ok_or(Reject::NoPilot)?;
        let peak_power = spectrum[peak].norm_sqr();
        if peak_power <= 1e-24 {
            return Err(Reject::NoPilot);
        }
        let competitor = (0..n)
            .filter(|&i| {
                let distance = i.abs_diff(peak).min(n - i.abs_diff(peak));
                distance > 4 && (frequency(i) - c.expected_beat_hz).abs() <= c.search_half_width_hz
            })
            .map(|i| spectrum[i].norm_sqr())
            .fold(0.0, f64::max);
        if competitor > peak_power * 0.1 {
            return Err(Reject::AmbiguousPilot);
        }
        let coarse = frequency(peak);
        let center = (n - 1) as f64 / 2.0;
        let mut phases = Vec::with_capacity(n);
        let mut weights = Vec::with_capacity(n);
        let mut unwrapped = 0.0;
        let mut previous = 0.0;
        for (i, value) in signal.iter().enumerate() {
            let z = value * Complex::from_polar(1.0, -TAU * coarse * i as f64 / c.sample_rate_hz);
            let phase = z.arg();
            if i == 0 {
                unwrapped = phase;
            } else {
                unwrapped += wrap_phase(phase - previous);
            }
            previous = phase;
            phases.push(unwrapped);
            weights.push(value.norm_sqr().min(4.0 * power));
        }
        let (mut offset, mut slope) =
            fit_line(&phases, &weights, center).ok_or(Reject::UnstablePhase)?;
        // Remove phase outliers without allowing a fit to hide sustained slips.
        let residuals: Vec<_> = phases
            .iter()
            .enumerate()
            .map(|(i, p)| p - offset - slope * (i as f64 - center))
            .collect();
        let initial_rms = (residuals.iter().map(|r| r * r).sum::<f64>() / n as f64).sqrt();
        if initial_rms > c.maximum_phase_rms_rad * 2.0 {
            return Err(Reject::UnstablePhase);
        }
        let cutoff = (initial_rms * 4.0).max(0.03);
        for (w, r) in weights.iter_mut().zip(&residuals) {
            if r.abs() > cutoff {
                *w = 0.0;
            }
        }
        (offset, slope) = fit_line(&phases, &weights, center).ok_or(Reject::UnstablePhase)?;
        let beat = coarse + slope * c.sample_rate_hz / TAU;
        if (beat - c.expected_beat_hz).abs() > c.search_half_width_hz {
            return Err(Reject::NoPilot);
        }
        let mut fitted = Complex::new(0.0, 0.0);
        let mut phase_square = 0.0;
        let mut phase_peak: f64 = 0.0;
        let mut phase_min_from_center = f64::INFINITY;
        let mut phase_max_from_center = f64::NEG_INFINITY;
        let mut unit_sum = Complex::new(0.0, 0.0);
        for (i, value) in signal.iter().enumerate() {
            let model =
                offset + slope * (i as f64 - center) + TAU * coarse * i as f64 / c.sample_rate_hz;
            let residual = value * Complex::from_polar(1.0, -model);
            fitted += residual;
            phase_square += wrap_phase(residual.arg()).powi(2);
            phase_peak = phase_peak.max(wrap_phase(residual.arg()).abs());
            let from_center = phases[i] - offset
                + TAU * (coarse - c.expected_beat_hz) * (i as f64 - center) / c.sample_rate_hz;
            phase_min_from_center = phase_min_from_center.min(from_center);
            phase_max_from_center = phase_max_from_center.max(from_center);
            if residual.norm() > 0.0 {
                unit_sum += residual / residual.norm();
            }
        }
        fitted /= n as f64;
        let tone_power = fitted.norm_sqr();
        let noise_power = (power - tone_power).max(power * 1e-15);
        let snr_db = 10.0 * (tone_power / noise_power).log10();
        let phase_rms = (phase_square / n as f64).sqrt();
        if snr_db < c.minimum_snr_db {
            return Err(Reject::LowSnr);
        }
        if phase_rms > c.maximum_phase_rms_rad {
            return Err(Reject::UnstablePhase);
        }
        let reference_cycles = sample_cycles(first_sample, c.expected_beat_hz / c.sample_rate_hz)
            + c.expected_beat_hz * center / c.sample_rate_hz;
        let phase =
            wrap_phase(offset + TAU * coarse * center / c.sample_rate_hz - TAU * reference_cycles);
        Ok(Measurement {
            first_sample,
            samples: n,
            beat_hz: beat,
            residual_hz: beat - c.expected_beat_hz,
            phase_rad: phase,
            phase_rms_rad: phase_rms,
            phase_peak_rad: phase_peak,
            phase_min_from_center_rad: phase_min_from_center,
            phase_max_from_center_rad: phase_max_from_center,
            coherence: unit_sum.norm() / n as f64,
            snr_db,
            rms_amplitude: power.sqrt(),
        })
    }
}

fn fit_line(y: &[f64], weights: &[f64], center: f64) -> Option<(f64, f64)> {
    let (mut sw, mut sx, mut sy, mut sxx, mut sxy) = (0.0, 0.0, 0.0, 0.0, 0.0);
    for (i, (&y, &w)) in y.iter().zip(weights).enumerate() {
        let x = i as f64 - center;
        sw += w;
        sx += w * x;
        sy += w * y;
        sxx += w * x * x;
        sxy += w * x * y;
    }
    let denominator = sw * sxx - sx * sx;
    if denominator <= 0.0 || !denominator.is_finite() {
        return None;
    }
    let slope = (sw * sxy - sx * sy) / denominator;
    Some(((sy - slope * sx) / sw, slope))
}

pub fn wrap_phase(radians: f64) -> f64 {
    let phase = (radians + PI).rem_euclid(TAU) - PI;
    if phase == -PI { PI } else { phase }
}

// Integer multiplication modulo one avoids discarding low index bits after 2^53 samples.
fn sample_cycles(mut index: u64, mut cycles_per_sample: f64) -> f64 {
    let mut cycles = 0.0;
    cycles_per_sample = cycles_per_sample.rem_euclid(1.0);
    while index != 0 {
        if index & 1 != 0 {
            cycles = (cycles + cycles_per_sample).rem_euclid(1.0);
        }
        cycles_per_sample = (cycles_per_sample * 2.0).rem_euclid(1.0);
        index >>= 1;
    }
    cycles
}

pub fn relative_error_ppb(pilot_hz: f64, residual_hz: f64) -> Result<f64, Reject> {
    if !pilot_hz.is_finite()
        || pilot_hz <= 0.0
        || !residual_hz.is_finite()
        || residual_hz >= pilot_hz
    {
        return Err(Reject::Configuration);
    }
    Ok(1e9 * residual_hz / (pilot_hz - residual_hz))
}

#[derive(Clone, Copy, Debug)]
pub struct TrackerConfig {
    pub sample_rate_hz: f64,
    pub maximum_gap_s: f64,
    /// Caller-supplied bound, including unobserved oscillator changes; not a fit standard error.
    pub prediction_error_hz: f64,
    pub innovation_limit_rad: f64,
}

#[derive(Clone, Copy, Debug)]
pub struct TrackedPhase {
    pub unwrapped_rad: f64,
    pub target_error_rad: f64,
    pub innovation_rad: f64,
    pub elapsed_s: f64,
    pub known_gap_samples: u64,
}

pub struct PhaseTracker {
    config: TrackerConfig,
    previous: Option<(u32, Measurement, f64)>,
    target: Option<f64>,
}

impl PhaseTracker {
    pub fn new(config: TrackerConfig) -> Result<Self, Reject> {
        if !config.sample_rate_hz.is_finite()
            || config.sample_rate_hz <= 0.0
            || !config.maximum_gap_s.is_finite()
            || config.maximum_gap_s < 0.0
            || !config.prediction_error_hz.is_finite()
            || config.prediction_error_hz < 0.0
            || !config.innovation_limit_rad.is_finite()
            || !(0.0..PI).contains(&config.innovation_limit_rad)
        {
            return Err(Reject::Configuration);
        }
        Ok(Self {
            config,
            previous: None,
            target: None,
        })
    }
    pub fn reset(&mut self) {
        self.previous = None;
        self.target = None;
    }
    /// Choose a new target only during deliberate acquisition, never once per window.
    pub fn set_target(&mut self, target_rad: f64) -> Result<(), Reject> {
        if !target_rad.is_finite() {
            return Err(Reject::Configuration);
        }
        self.target = Some(target_rad);
        Ok(())
    }
    pub fn observe(&mut self, segment: u32, m: Measurement) -> Result<TrackedPhase, Reject> {
        let result = self.observe_inner(segment, m);
        if result.is_err() {
            self.reset();
        }
        result
    }
    fn observe_inner(&mut self, segment: u32, m: Measurement) -> Result<TrackedPhase, Reject> {
        if m.samples == 0
            || !m.phase_rad.is_finite()
            || !m.residual_hz.is_finite()
            || !m.phase_rms_rad.is_finite()
            || m.phase_rms_rad < 0.0
        {
            return Err(Reject::InvalidSample);
        }
        m.first_sample
            .checked_add(m.samples as u64)
            .ok_or(Reject::SampleOverflow)?;
        let (phase, innovation, dt, gap) = if let Some((old_segment, old, phase)) = self.previous {
            if segment != old_segment {
                return Err(Reject::SegmentChanged);
            }
            let old_end = old
                .first_sample
                .checked_add(old.samples as u64)
                .ok_or(Reject::SampleOverflow)?;
            if m.first_sample < old_end {
                return Err(Reject::OverlappingSamples);
            }
            let gap = m.first_sample - old_end;
            if gap as f64 / self.config.sample_rate_hz > self.config.maximum_gap_s {
                return Err(Reject::GapTooLong);
            }
            let dt = ((m.first_sample - old.first_sample) as f64
                + (m.samples as f64 - old.samples as f64) / 2.0)
                / self.config.sample_rate_hz;
            // Caller must bound phase evolution through command changes; a whole unseen cycle is unobservable.
            if TAU * self.config.prediction_error_hz * dt + old.phase_rms_rad + m.phase_rms_rad
                >= PI
            {
                return Err(Reject::PhaseAmbiguous);
            }
            let predicted = phase + TAU * (old.residual_hz + m.residual_hz) * 0.5 * dt;
            let innovation = wrap_phase(m.phase_rad - predicted);
            if innovation.abs() > self.config.innovation_limit_rad {
                return Err(Reject::PhaseAmbiguous);
            }
            (predicted + innovation, innovation, dt, gap)
        } else {
            (m.phase_rad, 0.0, 0.0, 0)
        };
        let target = *self.target.get_or_insert(phase);
        self.previous = Some((segment, m, phase));
        Ok(TrackedPhase {
            unwrapped_rad: phase,
            target_error_rad: phase - target,
            innovation_rad: innovation,
            elapsed_s: dt,
            known_gap_samples: gap,
        })
    }
}

#[derive(Clone, Copy, Debug)]
pub struct PiConfig {
    pub kp_ppb_per_rad: f64,
    pub ki_ppb_per_rad_second: f64,
    pub equilibrium_ppb: f64,
    pub maximum_absolute_ppb: f64,
    pub maximum_step_ppb: f64,
}

pub struct PhasePi {
    config: PiConfig,
    integral: f64,
}
#[derive(Clone, Copy, Debug)]
pub struct ControlTarget {
    pub ppb: f64,
    pub limited: bool,
}
impl PhasePi {
    pub fn new(config: PiConfig) -> Result<Self, Reject> {
        let vals = [
            config.kp_ppb_per_rad,
            config.ki_ppb_per_rad_second,
            config.equilibrium_ppb,
            config.maximum_absolute_ppb,
            config.maximum_step_ppb,
        ];
        if vals.iter().any(|x| !x.is_finite())
            || config.kp_ppb_per_rad < 0.0
            || config.ki_ppb_per_rad_second < 0.0
            || config.maximum_absolute_ppb <= 0.0
            || config.maximum_step_ppb <= 0.0
            || config.equilibrium_ppb.abs() > config.maximum_absolute_ppb
        {
            return Err(Reject::Configuration);
        }
        Ok(Self {
            config,
            integral: 0.0,
        })
    }
    pub fn reset_integral(&mut self) {
        self.integral = 0.0;
    }
    /// applied_ppb is readback-confirmed state, not the previously requested setting.
    pub fn update(
        &mut self,
        phase_error_rad: f64,
        dt_s: f64,
        applied_ppb: f64,
    ) -> Result<ControlTarget, Reject> {
        if !phase_error_rad.is_finite()
            || !dt_s.is_finite()
            || dt_s < 0.0
            || !applied_ppb.is_finite()
            || applied_ppb.abs() > self.config.maximum_absolute_ppb
        {
            return Err(Reject::Configuration);
        }
        let c = self.config;
        let integral = self.integral + phase_error_rad * dt_s;
        let raw = c.equilibrium_ppb
            - c.kp_ppb_per_rad * phase_error_rad
            - c.ki_ppb_per_rad_second * integral;
        if !raw.is_finite() {
            return Err(Reject::Configuration);
        }
        let target = raw
            .clamp(-c.maximum_absolute_ppb, c.maximum_absolute_ppb)
            .clamp(
                applied_ppb - c.maximum_step_ppb,
                applied_ppb + c.maximum_step_ppb,
            );
        let limited = target != raw;
        // Integrate only when unconstrained or when the error unwinds saturation.
        if !limited || (raw - target) * (-c.ki_ppb_per_rad_second * phase_error_rad) < 0.0 {
            self.integral = integral;
        }
        Ok(ControlTarget {
            ppb: target,
            limited,
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LockState {
    Acquiring,
    Qualifying,
    Locked,
    Holdover,
}

pub struct LockMonitor {
    phase_limit_rad: f64,
    hold_s: f64,
    valid_s: f64,
    state: LockState,
}
impl LockMonitor {
    pub fn new(phase_limit_rad: f64, hold_s: f64) -> Result<Self, Reject> {
        if !phase_limit_rad.is_finite()
            || !(0.0..PI).contains(&phase_limit_rad)
            || !hold_s.is_finite()
            || hold_s <= 0.0
        {
            return Err(Reject::Configuration);
        }
        Ok(Self {
            phase_limit_rad,
            hold_s,
            valid_s: 0.0,
            state: LockState::Acquiring,
        })
    }
    pub fn state(&self) -> LockState {
        self.state
    }
    pub fn invalidate(&mut self) {
        self.valid_s = 0.0;
        self.state = LockState::Holdover;
    }
    /// Only consecutive, gap-free, validated durations count; use unwrapped target error.
    pub fn observe(&mut self, error_rad: f64, uncertainty_rad: f64, duration_s: f64) -> LockState {
        if !error_rad.is_finite()
            || !uncertainty_rad.is_finite()
            || uncertainty_rad < 0.0
            || !duration_s.is_finite()
            || duration_s <= 0.0
        {
            self.invalidate();
            return self.state;
        }
        self.observe_bound(error_rad.abs() + uncertainty_rad, duration_s)
    }
    /// Qualify an already computed complete observed phase-error envelope.
    pub fn observe_bound(&mut self, bound_rad: f64, duration_s: f64) -> LockState {
        if !bound_rad.is_finite() || bound_rad < 0.0 || !duration_s.is_finite() || duration_s <= 0.0
        {
            self.invalidate();
            return self.state;
        }
        if bound_rad >= self.phase_limit_rad {
            self.valid_s = 0.0;
            self.state = LockState::Acquiring;
        } else {
            self.valid_s += duration_s;
            self.state = if self.valid_s >= self.hold_s {
                LockState::Locked
            } else {
                LockState::Qualifying
            };
        }
        self.state
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn tone(first: u64, n: usize, hz: f64, phase: f64) -> Vec<[f64; 2]> {
        let p0 = TAU * sample_cycles(first, hz / 250_000.0) + phase;
        (0..n)
            .map(|i| {
                let p = p0 + TAU * hz * i as f64 / 250_000.0;
                [p.cos(), p.sin()]
            })
            .collect()
    }
    fn estimator() -> PilotEstimator {
        PilotEstimator::new(EstimatorConfig::default()).unwrap()
    }
    fn tracker() -> PhaseTracker {
        PhaseTracker::new(TrackerConfig {
            sample_rate_hz: 250_000.0,
            maximum_gap_s: 0.1,
            prediction_error_hz: 0.5,
            innovation_limit_rad: 0.5,
        })
        .unwrap()
    }
    #[test]
    fn frequency_sign_phase_and_absolute_sample_reference() {
        for residual in [-2400.0, -3.125, 0.0, 17.5, 2400.0] {
            let first = 312_345;
            let n = 125_000;
            let m = estimator()
                .estimate(&tone(first, n, 20_000.0 + residual, 0.63), first)
                .unwrap();
            assert!((m.residual_hz - residual).abs() < 0.01, "{m:?}");
            let wanted = wrap_phase(
                0.63 + TAU * residual * (first as f64 + (n - 1) as f64 / 2.0) / 250_000.0,
            );
            assert!(
                wrap_phase(m.phase_rad - wanted).abs() < 0.002,
                "{m:?}, expected {wanted}"
            );
            assert!(m.coherence > 0.999);
        }
        assert!((relative_error_ppb(2_441e6, 2441.0).unwrap() - 1000.001).abs() < 0.00001);
    }
    #[test]
    fn follows_noise_without_false_accuracy_claim() {
        let mut iq = tone(0, 25_000, 20_003.125, -0.4);
        let mut seed = 91u64;
        for sample in &mut iq {
            for v in sample {
                seed ^= seed << 13;
                seed ^= seed >> 7;
                seed ^= seed << 17;
                *v += (seed as f64 / u64::MAX as f64 - 0.5) * 0.04;
            }
        }
        let m = estimator().estimate(&iq, 0).unwrap();
        assert!((m.residual_hz - 3.125).abs() < 0.01);
        assert!(m.snr_db > 30.0 && m.phase_rms_rad > 0.001);
    }
    #[test]
    fn sample_envelope_matches_direct_phase_including_ramp_and_noise() {
        for residual_hz in [-3.125, 0.0, 4.0] {
            let first = 12345;
            let mut iq = tone(first, 5000, 20_000.0 + residual_hz, 0.4);
            for (i, v) in iq.iter_mut().enumerate() {
                v[0] += 0.015 * (i as f64 * 0.173).sin();
                v[1] += 0.012 * (i as f64 * 0.231).cos();
            }
            let m = estimator().estimate(&iq, first).unwrap();
            let mean = iq
                .iter()
                .fold(Complex::new(0.0, 0.0), |a, v| a + Complex::new(v[0], v[1]))
                / iq.len() as f64;
            let mut direct_min = f64::INFINITY;
            let mut direct_max = f64::NEG_INFINITY;
            for (i, v) in iq.iter().enumerate() {
                let p = wrap_phase(
                    (Complex::new(v[0], v[1]) - mean).arg()
                        - TAU * sample_cycles(first + i as u64, 20_000.0 / 250_000.0),
                );
                let from_center = wrap_phase(p - m.phase_rad);
                direct_min = direct_min.min(from_center);
                direct_max = direct_max.max(from_center);
            }
            assert!((m.phase_min_from_center_rad - direct_min).abs() < 1e-9);
            assert!((m.phase_max_from_center_rad - direct_max).abs() < 1e-9);
            for center_error in [-0.3, 0.0, 0.2] {
                let direct_bound = (center_error + direct_min)
                    .abs()
                    .max((center_error + direct_max).abs());
                assert!((m.observed_phase_bound_rad(center_error) - direct_bound).abs() < 1e-9);
            }
            // An unwrapped whole-cycle error must never disappear in the envelope.
            assert!(m.observed_phase_bound_rad(TAU) > 6.0);
        }
    }
    #[test]
    fn asymmetric_envelope_is_not_replaced_by_a_symmetric_uncertainty() {
        let mut m = estimator()
            .estimate(&tone(0, 5000, 20_000.0, 0.0), 0)
            .unwrap();
        m.phase_min_from_center_rad = -0.1;
        m.phase_max_from_center_rad = 0.4;
        assert!((m.observed_phase_bound_rad(-0.3) - 0.4).abs() < 1e-12);
        let mut lock = LockMonitor::new(0.5, 0.1).unwrap();
        assert_eq!(
            lock.observe_bound(m.observed_phase_bound_rad(-0.3), 0.1),
            LockState::Locked
        );
        assert_eq!(lock.observe_bound(0.5, 0.1), LockState::Acquiring);
        assert_eq!(lock.observe_bound(f64::NAN, 0.1), LockState::Holdover);
    }
    #[test]
    fn rejects_empty_invalid_clipped_and_competing_pilots() {
        assert_eq!(estimator().estimate(&[], 0).unwrap_err(), Reject::TooShort);
        assert_eq!(
            estimator().estimate(&vec![[0.0; 2]; 1000], 0).unwrap_err(),
            Reject::NoPilot
        );
        let mut iq = tone(0, 25_000, 20_000.0, 0.0);
        iq[100][0] = f64::NAN;
        assert_eq!(
            estimator().estimate(&iq, 0).unwrap_err(),
            Reject::InvalidSample
        );
        let mut e = PilotEstimator::new(EstimatorConfig {
            clip_level: 0.9,
            ..EstimatorConfig::default()
        })
        .unwrap();
        assert_eq!(
            e.estimate(&tone(0, 1000, 20_000.0, 0.0), 0).unwrap_err(),
            Reject::Clipping
        );
        let mut iq = tone(0, 25_000, 20_000.0, 0.0);
        for (a, b) in iq.iter_mut().zip(tone(0, 25_000, 22_000.0, 0.0)) {
            a[0] += b[0];
            a[1] += b[1];
        }
        assert_eq!(
            estimator().estimate(&iq, 0).unwrap_err(),
            Reject::AmbiguousPilot
        );
    }
    #[test]
    fn rejects_phase_discontinuity_inside_window() {
        let mut iq = tone(0, 25_000, 20_000.0, 0.0);
        for v in &mut iq[12_500..] {
            let (i, q) = (v[0], v[1]);
            v[0] = -q;
            v[1] = i;
        }
        assert!(matches!(
            estimator().estimate(&iq, 0),
            Err(Reject::UnstablePhase | Reject::LowSnr | Reject::AmbiguousPilot)
        ));
    }
    #[test]
    fn continuous_phase_and_known_gap_use_original_index() {
        let mut e = estimator();
        let mut t = tracker();
        let a = e.estimate(&tone(0, 5000, 20_002.0, 0.2), 0).unwrap();
        let first = t.observe(7, a).unwrap();
        assert_eq!(first.target_error_rad, 0.0);
        let b = e.estimate(&tone(7500, 5000, 20_002.0, 0.2), 7500).unwrap();
        let second = t.observe(7, b).unwrap();
        assert_eq!(second.known_gap_samples, 2500);
        assert!((second.target_error_rad - TAU * 2.0 * 0.03).abs() < 0.001);
        assert!(second.innovation_rad.abs() < 0.001);
    }
    #[test]
    fn segment_change_and_ambiguous_phase_reset_tracking() {
        let mut e = estimator();
        let mut t = tracker();
        let a = e.estimate(&tone(0, 5000, 20_000.0, 0.0), 0).unwrap();
        t.observe(1, a).unwrap();
        let b = e.estimate(&tone(5000, 5000, 20_000.0, 0.0), 5000).unwrap();
        assert_eq!(t.observe(2, b).unwrap_err(), Reject::SegmentChanged);
        assert_eq!(t.observe(2, b).unwrap().target_error_rad, 0.0);
        let c = e
            .estimate(&tone(10_000, 5000, 20_000.0, 1.0), 10_000)
            .unwrap();
        assert_eq!(t.observe(2, c).unwrap_err(), Reject::PhaseAmbiguous);
    }
    #[test]
    fn rejects_gaps_too_long_to_bridge() {
        let mut e = estimator();
        let mut t = tracker();
        t.observe(1, e.estimate(&tone(0, 5000, 20_000.0, 0.0), 0).unwrap())
            .unwrap();
        assert_eq!(
            t.observe(
                1,
                e.estimate(&tone(250_000, 5000, 20_000.0, 0.0), 250_000)
                    .unwrap()
            )
            .unwrap_err(),
            Reject::GapTooLong
        );
    }
    #[test]
    fn pi_sign_limits_and_antiwindup() {
        let mut pi = PhasePi::new(PiConfig {
            kp_ppb_per_rad: 1.0,
            ki_ppb_per_rad_second: 1.0,
            equilibrium_ppb: 0.0,
            maximum_absolute_ppb: 1000.0,
            maximum_step_ppb: 100.0,
        })
        .unwrap();
        assert_eq!(pi.update(0.1, 1.0, 0.0).unwrap().ppb, -0.2);
        for _ in 0..100 {
            let r = pi.update(1000.0, 1.0, 0.0).unwrap();
            assert_eq!(r.ppb, -100.0);
            assert!(r.limited);
        }
        assert!((pi.update(0.0, 1.0, 0.0).unwrap().ppb + 0.1).abs() < 1e-10);
    }
    #[test]
    fn lock_requires_continuous_duration_and_never_wraps_cycle_slips() {
        let mut lock = LockMonitor::new(10f64.to_radians(), 10.0).unwrap();
        for _ in 0..9 {
            assert_eq!(lock.observe(0.01, 0.01, 1.0), LockState::Qualifying);
        }
        assert_eq!(lock.observe(0.01, 0.01, 1.0), LockState::Locked);
        assert_eq!(lock.observe(TAU, 0.01, 1.0), LockState::Acquiring);
        lock.invalidate();
        assert_eq!(lock.state(), LockState::Holdover);
        assert_eq!(lock.observe(0.01, 0.01, 1.0), LockState::Qualifying);
    }
    #[test]
    fn large_sample_coordinate_retains_adjacent_sample_phase() {
        let n = (1u64 << 54) + 97;
        let step = 0.080_000_123;
        assert!(
            (sample_cycles(n + 1, step) - sample_cycles(n, step) - step).abs() < 1e-12
                || (sample_cycles(n + 1, step) - sample_cycles(n, step) - step + 1.0).abs() < 1e-12
        );
    }
}
