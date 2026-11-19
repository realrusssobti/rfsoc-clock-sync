//! Matched periodic LFM timing followed by full-band dechirped phase fitting.
//! The fitted delay is a waveform coordinate, not a calibrated propagation delay.
#[path = "../../waveforms/bell.rs"]
mod bell;

use crate::phase_lock::{EstimatorConfig, Measurement, PilotEstimator, Reject};
use rustfft::num_complex::Complex;
use std::f64::consts::{PI, TAU};

pub struct ChirpEstimator {
    config: EstimatorConfig,
    period: usize,
    bandwidth: f64,
    tone: PilotEstimator,
    pub delay_samples: f64,
    previous_delay: Option<f64>,
    nonlinear: bool,
}
impl ChirpEstimator {
    pub fn new(mut config: EstimatorConfig, period: usize, bandwidth: f64) -> Result<Self, Reject> {
        if period < 16
            || period > 4096
            || !bandwidth.is_finite()
            || bandwidth <= 0.0
            || config.expected_beat_hz.abs() + bandwidth / 2.0 + 500.0 >= 100_000.0
        {
            return Err(Reject::Configuration);
        }
        // A repetitive chirp has delay/Doppler ambiguities separated by its repetition rate.
        config.search_half_width_hz = (config.sample_rate_hz / period as f64 / 4.0).min(500.0);
        let tone = PilotEstimator::new(EstimatorConfig {
            clip_level: f64::INFINITY,
            ..config
        })?;
        Ok(Self {
            config,
            period,
            bandwidth,
            tone,
            delay_samples: 0.0,
            previous_delay: None,
            nonlinear: false,
        })
    }
    pub fn with_nonlinear(mut self, nonlinear: bool) -> Self {
        self.nonlinear = nonlinear;
        self
    }
    pub fn reset(&mut self) {
        self.previous_delay = None;
    }
    fn modulation(&self, sample: f64, delay: f64) -> f64 {
        let x = (sample - delay).rem_euclid(self.period as f64) / self.period as f64;
        // TX up-chirp becomes a down-chirp with the receiver's LO-minus-RF convention.
        if self.nonlinear {
            -TAU * self.bandwidth * self.period as f64 / self.config.sample_rate_hz
                * bell::cycles(x)
        } else {
            -PI * self.bandwidth * self.period as f64 / self.config.sample_rate_hz * (x * x - x)
        }
    }
    pub fn estimate(&mut self, iq: &[[f64; 2]], first: u64) -> Result<Measurement, Reject> {
        if iq.len() < self.period * 4 {
            return Err(Reject::TooShort);
        }
        if iq.iter().flatten().any(|x| !x.is_finite()) {
            return Err(Reject::InvalidSample);
        }
        if iq
            .iter()
            .flatten()
            .any(|x| x.abs() >= self.config.clip_level)
        {
            return Err(Reject::Clipping);
        }
        first
            .checked_add(iq.len() as u64)
            .ok_or(Reject::SampleOverflow)?;
        let mean = iq
            .iter()
            .fold(Complex::new(0.0, 0.0), |a, p| a + Complex::new(p[0], p[1]))
            / iq.len() as f64;
        let signal: Vec<_> = iq.iter().map(|p| Complex::new(p[0], p[1]) - mean).collect();
        // Four periods limit CFO decorrelation during timing acquisition. Search every
        // window: sample-clock drift changes fractional delay even without a stream gap.
        let start = iq.len() / 2 - self.period * 2;
        let short: Vec<_> = signal[start..start + self.period * 4]
            .iter()
            .enumerate()
            .map(|(j, z)| {
                z * Complex::from_polar(
                    1.0,
                    -TAU * self.config.expected_beat_hz * (start + j) as f64
                        / self.config.sample_rate_hz,
                )
            })
            .collect();
        let score = |delay: f64| -> f64 {
            short
                .iter()
                .enumerate()
                .map(|(j, z)| {
                    z * Complex::from_polar(1.0, -self.modulation((start + j) as f64, delay))
                })
                .sum::<Complex<f64>>()
                .norm_sqr()
        };
        let scores: Vec<_> = (0..self.period).map(|i| score(i as f64)).collect();
        let best_index = (0..self.period)
            .max_by(|a, b| scores[*a].total_cmp(&scores[*b]))
            .unwrap();
        let peak = scores[best_index];
        let exclusion = (2.0 * self.config.sample_rate_hz / self.bandwidth).ceil() as usize;
        if scores.iter().enumerate().any(|(i, s)| {
            let d = i.abs_diff(best_index);
            d.min(self.period - d) > exclusion && *s > 0.8 * peak
        }) {
            self.reset();
            return Err(Reject::AmbiguousPilot);
        }
        let best = best_index as f64;
        let (mut lo, mut hi) = (best - 1.0, best + 1.0);
        for _ in 0..20 {
            let a = lo + (hi - lo) / 3.0;
            let b = hi - (hi - lo) / 3.0;
            if score(a) > score(b) {
                hi = b;
            } else {
                lo = a;
            }
        }
        let delay = (lo + hi) / 2.0;
        let dechirped: Vec<_> = signal
            .iter()
            .enumerate()
            .map(|(i, z)| {
                let v = z * Complex::from_polar(1.0, -self.modulation(i as f64, delay));
                [v.re, v.im]
            })
            .collect();
        let measurement = self.tone.estimate(&dechirped, first)?;
        self.delay_samples =
            (delay + (first % self.period as u64) as f64).rem_euclid(self.period as f64);
        if self.previous_delay.is_some_and(|old| {
            let d = (self.delay_samples - old).abs();
            d.min(self.period as f64 - d) > 0.5
        }) {
            self.reset();
            return Err(Reject::PhaseAmbiguous);
        }
        self.previous_delay = Some(self.delay_samples);
        Ok(measurement)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn signal(first: u64, delay: f64, cfo: f64, phase: f64) -> Vec<[f64; 2]> {
        let est = ChirpEstimator::new(
            EstimatorConfig {
                expected_beat_hz: 20355.224609375,
                ..EstimatorConfig::default()
            },
            100,
            120000.0,
        )
        .unwrap();
        (0..5000)
            .map(|i| {
                let n = (first + i) as f64;
                let a =
                    TAU * (20355.224609375 + cfo) * n / 250000.0 + est.modulation(n, delay) + phase;
                [1000.0 * a.cos(), 1000.0 * a.sin()]
            })
            .collect()
    }
    #[test]
    fn fractional_timing_and_frequency_across_indexed_windows() {
        let mut e = ChirpEstimator::new(
            EstimatorConfig {
                expected_beat_hz: 20355.224609375,
                ..EstimatorConfig::default()
            },
            100,
            120000.0,
        )
        .unwrap();
        for first in [0, 5037, 10111] {
            let m = e.estimate(&signal(first, 37.42, 11.0, 0.4), first).unwrap();
            assert!((m.residual_hz - 11.0).abs() < 0.1);
            let wanted = 0.4 + TAU * 11.0 * (first as f64 + 2499.5) / 250000.0;
            assert!((m.phase_rad - wanted).sin().abs() < 0.01);
            assert!(m.phase_rms_rad < 0.02);
            assert!((e.delay_samples - 37.42).abs() < 0.1);
        }
    }
    #[test]
    fn rejects_clipping_and_wrong_waveform() {
        let mut e = ChirpEstimator::new(
            EstimatorConfig {
                clip_level: 32752.0,
                ..EstimatorConfig::default()
            },
            100,
            120000.0,
        )
        .unwrap();
        let mut s = signal(0, 2.0, 0.0, 0.0);
        s[7][0] = 32760.0;
        assert_eq!(e.estimate(&s, 0).unwrap_err(), Reject::Clipping);
        let tone: Vec<_> = (0..5000)
            .map(|i| {
                let p = TAU * 20000.0 * i as f64 / 250000.0;
                [1000.0 * p.cos(), 1000.0 * p.sin()]
            })
            .collect();
        assert!(e.estimate(&tone, 0).is_err());
    }
    #[test]
    fn preserves_common_phase_changes_and_rejects_delay_hops() {
        let mut e = ChirpEstimator::new(
            EstimatorConfig {
                expected_beat_hz: 20355.224609375,
                ..EstimatorConfig::default()
            },
            100,
            120000.0,
        )
        .unwrap();
        let a = e.estimate(&signal(0, 37.42, 0.0, 0.2), 0).unwrap();
        let b = e.estimate(&signal(5000, 37.42, 0.0, 0.4), 5000).unwrap();
        assert!((b.phase_rad - a.phase_rad - 0.2).abs() < 0.01);
        assert_eq!(
            e.estimate(&signal(10000, 41.0, 0.0, 0.4), 10000)
                .unwrap_err(),
            Reject::PhaseAmbiguous
        );
        e.reset();
        assert!(e.estimate(&signal(15000, 41.0, 0.0, 0.4), 15000).is_ok());
    }
    #[test]
    fn additive_noise_is_retained_in_full_band_bound() {
        let mut e = ChirpEstimator::new(
            EstimatorConfig {
                expected_beat_hz: 20355.224609375,
                ..EstimatorConfig::default()
            },
            100,
            120000.0,
        )
        .unwrap();
        let mut iq = signal(0, 37.42, 0.0, 0.2);
        let mut rng = 1234567u32;
        for pair in &mut iq {
            for x in pair {
                rng = rng.wrapping_mul(1664525).wrapping_add(1013904223);
                *x += (rng as f64 / u32::MAX as f64 - 0.5) * 30.0;
            }
        }
        let m = e.estimate(&iq, 0).unwrap();
        assert!(m.phase_rms_rad > 0.005 && m.phase_rms_rad < 0.02);
        assert!(m.observed_phase_bound_rad(0.0) > 0.015);
        assert!((m.phase_rad - 0.2).abs() < 0.01);
    }
    #[test]
    fn nonlinear_template_tracks_phase_frequency_and_fractional_delay() {
        let config = EstimatorConfig {
            expected_beat_hz: 20355.224609375,
            ..EstimatorConfig::default()
        };
        let model = ChirpEstimator::new(config, 100, 120000.0)
            .unwrap()
            .with_nonlinear(true);
        let mut estimator = ChirpEstimator::new(config, 100, 120000.0)
            .unwrap()
            .with_nonlinear(true);
        for (first, phase) in [(0u64, 0.2), (5037, 0.4), (10111, 0.1)] {
            let iq: Vec<_> = (0..5000)
                .map(|i| {
                    let n = (first + i) as f64;
                    let a = TAU * (config.expected_beat_hz + 11.0) * n / 250000.0
                        + model.modulation(n, 37.42)
                        + phase;
                    [1000.0 * a.cos(), 1000.0 * a.sin()]
                })
                .collect();
            let m = estimator.estimate(&iq, first).unwrap();
            let wanted = phase + TAU * 11.0 * (first as f64 + 2499.5) / 250000.0;
            assert!((m.phase_rad - wanted).sin().abs() < 0.01);
            assert!((m.residual_hz - 11.0).abs() < 0.1);
            assert!((estimator.delay_samples - 37.42).abs() < 0.1);
            assert!(m.phase_rms_rad < 0.02);
            assert!(
                ChirpEstimator::new(config, 100, 120000.0)
                    .unwrap()
                    .estimate(&iq, first)
                    .is_err()
            );
        }
    }
    #[test]
    fn nonlinear_phase_table_closes_with_matching_boundary_slope() {
        let h = 1.0 / 4096.0;
        assert_eq!(bell::cycles(0.0), bell::cycles(1.0));
        assert!(
            ((bell::cycles(h) - bell::cycles(0.0)) / h
                - (bell::cycles(1.0) - bell::cycles(1.0 - h)) / h)
                .abs()
                < 1e-5
        );
        for i in 0..4096 {
            assert!(bell::cycles(i as f64 / 4096.0).is_finite());
        }
    }
}
