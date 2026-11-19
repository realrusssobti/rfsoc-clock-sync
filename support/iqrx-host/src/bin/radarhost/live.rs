//! Live processing for the web view: each receiver's spectrum, its range-
//! Doppler maps, one per CPI, and the progress of a survey.
//!
//! Two kinds of map, chosen per receiver (`rd`):
//!
//! - `chirp <kHz> <PRI us>`: our own transmitter's chirp. Each PRI is range-
//!   compressed by a circular matched filter against one period of the chirp
//!   as tx-spi builds it (bench/radar.py `compress`), then a Hann-windowed
//!   FFT across the CPI's pulses gives Doppler. Each CPI is synchronised to
//!   the TX on its direct path (see `TxLock`): the carrier offset between
//!   the boards is removed and the delay shifted, to a fraction of a sample,
//!   so that the direct path sits at zero range and zero Doppler.
//! - `passive <batch us>`: any transmitter. The batches algorithm with the
//!   received signal as its own reference (the direct path dominates it):
//!   each batch is cross-correlated with the samples around it, then Doppler
//!   as above. Echoes appear at their delay and Doppler relative to the
//!   direct path, which sits at zero by construction.
//!
//! Range runs both ways from zero (fftshifted), half a PRI or batch each
//! side, in metres of bistatic range: the extra path an echo travels over
//! the direct path, c times its delay.
//!
//! Map values are dB relative to a full-scale signal concentrated in one cell
//! (0 dB = a full-scale chirp, or direct path, at one delay and Doppler).

use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use rustfft::FftPlanner;
use rustfft::num_complex::Complex32;

use crate::FS;

/// Points in the live spectrum.
pub const SPECTRUM_POINTS: usize = 256;
/// The spectrum averages this long between updates.
const SPECTRUM_EVERY: Duration = Duration::from_millis(250);
/// After a retune, samples in flight still belong to the old setting.
const SETTLE_SAMPLES: usize = (FS * 0.1) as usize;
/// Encoded maps carry dB in steps of this, over 255 steps below the peak.
const DB_STEP: f32 = 0.5;
/// The speed of light, m/s.
const C: f64 = 299_792_458.0;
/// The direct path must stand this far (dB) above the median delay bin
/// before a CPI is synchronised on it.
const LOCK_DB: f32 = 15.0;

#[derive(Clone, PartialEq)]
pub enum RdMode {
    Chirp { khz: f64, pri_us: u32 },
    Passive { batch_us: u32 },
}

impl RdMode {
    pub fn parse(text: &str) -> Option<Self> {
        let words: Vec<&str> = text.split_whitespace().collect();
        match words.as_slice() {
            ["chirp", khz, pri] => Some(RdMode::Chirp { khz: khz.parse().ok()?, pri_us: pri.parse().ok()? }),
            ["passive", batch] => Some(RdMode::Passive { batch_us: batch.parse().ok()? }),
            _ => None,
        }
    }

    /// Samples per pulse (chirp) or per batch (passive).
    fn block(&self) -> usize {
        let us = match self {
            RdMode::Chirp { pri_us, .. } => *pri_us,
            RdMode::Passive { batch_us } => *batch_us,
        };
        (us as f64 * FS / 1e6).round() as usize
    }
}

#[derive(Clone, Default)]
pub struct SurveyView {
    pub running: bool,
    pub from: f64,
    pub to: f64,
    /// (MHz, floor dBFS, p99 dB over floor, max dB over floor, bursty fraction)
    pub rows: Vec<[f64; 5]>,
    pub best: Option<f64>,
    pub finished_unix: f64,
}

pub struct LiveState {
    /// Processing settings, kept in step with the board's by the console.
    pub mode: Option<RdMode>,
    pub cpi_ms: u32,
    /// Bumped on every retune; a CPI that spans one is dropped.
    pub generation: u64,
    /// dBFS per bin, DC in the middle.
    pub spectrum: Vec<f32>,
    pub frame: Option<Arc<Vec<u8>>>,
    pub frame_seq: u64,
    /// What the latest map shows: (peak dB, its Doppler Hz, its range m).
    pub peak: (f32, f64, f64),
    /// The latest chirp CPI's synchronisation to the TX, if it found one.
    pub lock: Option<TxLock>,
    pub survey: SurveyView,
}

/// Where the TX's direct path was found in a CPI before it was moved to zero
/// range and Doppler. The delay is modulo the PRI: the phase of the TX's
/// chirp train against the CPI's first sample.
#[derive(Clone, Copy)]
pub struct TxLock {
    pub delay_us: f64,
    /// The carrier offset between the boards (TX minus RX), plus any
    /// Doppler of the direct path itself, which is none.
    pub cfo_hz: f64,
    /// The direct path's height over the median delay bin, pulses summed.
    pub snr_db: f32,
}

/// One receiver's live view, shared by its processor, the console and the
/// web server.
pub struct Live {
    pub state: Mutex<LiveState>,
    pub new_frame: Condvar,
}

impl Live {
    pub fn new(mode: Option<RdMode>, cpi_ms: u32) -> Arc<Self> {
        Arc::new(Self {
            state: Mutex::new(LiveState {
                mode,
                cpi_ms,
                generation: 0,
                spectrum: Vec::new(),
                frame: None,
                frame_seq: 0,
                peak: (f32::NAN, 0.0, 0.0),
                lock: None,
                survey: SurveyView::default(),
            }),
            new_frame: Condvar::new(),
        })
    }

    pub fn retune(&self) {
        self.state.lock().unwrap().generation += 1;
    }

    /// The latest map once its sequence number passes `after`, waiting up to
    /// `wait`.
    pub fn frame_after(&self, after: u64, wait: Duration) -> Option<(u64, Arc<Vec<u8>>)> {
        let state = self.state.lock().unwrap();
        let (state, _) = self
            .new_frame
            .wait_timeout_while(state, wait, |s| s.frame_seq <= after || s.frame.is_none())
            .unwrap();
        state.frame.clone().map(|f| (state.frame_seq, f))
    }
}

/// Runs for as long as the receiver's worker sends it samples.
pub fn processor(live: Arc<Live>, samples: Receiver<Vec<[i16; 2]>>) {
    let mut planner = FftPlanner::<f32>::new();
    let spectrum_fft = planner.plan_fft_forward(SPECTRUM_POINTS);
    let hann_s = hann(SPECTRUM_POINTS);
    let spectrum_norm = hann_s.iter().sum::<f32>().powi(2);
    let mut spectrum_acc = vec![0f32; SPECTRUM_POINTS];
    let mut spectrum_blocks = 0usize;
    let mut spectrum_buf: Vec<Complex32> = Vec::with_capacity(SPECTRUM_POINTS);
    let mut spectrum_due = Instant::now() + SPECTRUM_EVERY;

    let mut cpi: Vec<Complex32> = Vec::new();
    let mut generation = u64::MAX;
    let mut skip = 0usize;
    loop {
        let chunk = match samples.recv_timeout(Duration::from_secs(1)) {
            Ok(c) => c,
            Err(RecvTimeoutError::Timeout) => continue,
            Err(RecvTimeoutError::Disconnected) => return,
        };
        let (mode, cpi_ms, now_generation, surveying) = {
            let s = live.state.lock().unwrap();
            (s.mode.clone(), s.cpi_ms, s.generation, s.survey.running)
        };
        if now_generation != generation {
            generation = now_generation;
            cpi.clear();
            spectrum_acc.iter_mut().for_each(|v| *v = 0.0);
            spectrum_blocks = 0;
            spectrum_buf.clear();
            skip = SETTLE_SAMPLES;
        }
        for &[i, q] in &chunk {
            if skip > 0 {
                skip -= 1;
                continue;
            }
            // The ESP's LO-minus-RF convention, undone: RF above the LO positive.
            let z = Complex32::new(i as f32 / 32768.0, -(q as f32) / 32768.0);
            spectrum_buf.push(z);
            if spectrum_buf.len() == SPECTRUM_POINTS {
                for (v, w) in spectrum_buf.iter_mut().zip(&hann_s) {
                    *v *= *w;
                }
                spectrum_fft.process(&mut spectrum_buf);
                for (acc, v) in spectrum_acc.iter_mut().zip(&spectrum_buf) {
                    *acc += v.norm_sqr();
                }
                spectrum_blocks += 1;
                spectrum_buf.clear();
            }
            if mode.is_some() && !surveying {
                cpi.push(z);
            }
        }
        if Instant::now() >= spectrum_due && spectrum_blocks > 0 {
            let n = spectrum_blocks as f32 * spectrum_norm;
            let half = SPECTRUM_POINTS / 2;
            let db: Vec<f32> =
                (0..SPECTRUM_POINTS).map(|k| db10(spectrum_acc[(k + half) % SPECTRUM_POINTS] / n)).collect();
            live.state.lock().unwrap().spectrum = db;
            spectrum_acc.iter_mut().for_each(|v| *v = 0.0);
            spectrum_blocks = 0;
            spectrum_due = Instant::now() + SPECTRUM_EVERY;
        }
        let Some(mode) = mode else {
            cpi.clear();
            continue;
        };
        let block = mode.block();
        let want = ((cpi_ms as f64 * 1e-3 * FS) as usize / block).max(4) * block;
        if cpi.len() < want + block {
            continue;
        }
        // Passive batches look one block past their own; keep it for the next CPI.
        let (map, lock) = range_doppler(&mut planner, &mode, &cpi[..want + block]);
        cpi.drain(..want);
        let mut s = live.state.lock().unwrap();
        if s.generation != generation || s.mode.as_ref() != Some(&mode) {
            continue;
        }
        s.peak = map.peak();
        s.lock = lock;
        s.frame_seq += 1;
        s.frame = Some(Arc::new(map.encode(s.frame_seq)));
        drop(s);
        live.new_frame.notify_all();
    }
}

struct Map {
    /// Rows: Doppler bins, low to high, zero in the middle; columns: range
    /// bins, low to high, zero at column `delay_bins / 2`.
    db: Vec<f32>,
    doppler_bins: usize,
    delay_bins: usize,
    hz_per_bin: f64,
    m_per_bin: f64,
}

impl Map {
    fn peak(&self) -> (f32, f64, f64) {
        let (at, &peak) =
            self.db.iter().enumerate().max_by(|a, b| a.1.total_cmp(b.1)).unwrap_or((0, &f32::NAN));
        let (row, col) = (at / self.delay_bins, at % self.delay_bins);
        (
            peak,
            (row as f64 - (self.doppler_bins / 2) as f64) * self.hz_per_bin,
            (col as f64 - (self.delay_bins / 2) as f64) * self.m_per_bin,
        )
    }

    /// 32-byte little-endian header (u32 seq, Doppler bins, range bins; f32
    /// dB of byte 0, dB per byte, Hz per Doppler bin, m per range bin; u32
    /// the zero-range column), then one byte per cell, row by row (0 = 255
    /// steps below the peak).
    fn encode(&self, seq: u64) -> Vec<u8> {
        let peak = self.db.iter().copied().fold(f32::MIN, f32::max);
        let lo = peak - 255.0 * DB_STEP;
        let mut out = Vec::with_capacity(32 + self.db.len());
        out.extend_from_slice(&(seq as u32).to_le_bytes());
        out.extend_from_slice(&(self.doppler_bins as u32).to_le_bytes());
        out.extend_from_slice(&(self.delay_bins as u32).to_le_bytes());
        out.extend_from_slice(&lo.to_le_bytes());
        out.extend_from_slice(&DB_STEP.to_le_bytes());
        out.extend_from_slice(&(self.hz_per_bin as f32).to_le_bytes());
        out.extend_from_slice(&(self.m_per_bin as f32).to_le_bytes());
        out.extend_from_slice(&((self.delay_bins / 2) as u32).to_le_bytes());
        out.extend(self.db.iter().map(|&d| ((d - lo) / DB_STEP).round().clamp(0.0, 255.0) as u8));
        out
    }
}

/// One CPI's map, and for a chirp, how it was synchronised to the TX. `x`
/// holds the CPI plus one more block.
fn range_doppler(planner: &mut FftPlanner<f32>, mode: &RdMode, x: &[Complex32]) -> (Map, Option<TxLock>) {
    let n = mode.block();
    let pulses = x.len() / n - 1;
    // The receiver's DC offset would otherwise fill every delay at zero Doppler.
    let mean = x.iter().sum::<Complex32>() / x.len() as f32;
    let x: Vec<Complex32> = x.iter().map(|v| v - mean).collect();

    // Fast time: one row of range bins per pulse or batch, zero range in the
    // middle, scaled so a full-scale signal's peak is 1.
    let (rows, lock) = match mode {
        RdMode::Chirp { khz, .. } => {
            let fft = planner.plan_fft_forward(n);
            let ifft = planner.plan_fft_inverse(n);
            let mut reference = chirp(n, khz * 1e3);
            fft.process(&mut reference);
            let scale = 1.0 / (n * n) as f32;
            // Each PRI matched-filtered, its output advanced by `shift`
            // samples (a fraction is fine: the chirp train is periodic, so
            // the shift is a phase ramp across the spectrum).
            let compress = |x: &[Complex32], shift: f64| -> Vec<Vec<Complex32>> {
                let ramp: Vec<Complex32> = (0..n)
                    .map(|k| {
                        let k = if k < n / 2 { k as f64 } else { k as f64 - n as f64 };
                        let phase = 2.0 * std::f64::consts::PI * k * shift / n as f64;
                        Complex32::new(phase.cos() as f32, phase.sin() as f32) * scale
                    })
                    .collect();
                (0..pulses)
                    .map(|p| {
                        let mut row = x[p * n..(p + 1) * n].to_vec();
                        fft.process(&mut row);
                        for ((v, r), a) in row.iter_mut().zip(&reference).zip(&ramp) {
                            *v *= r.conj() * a;
                        }
                        ifft.process(&mut row);
                        row.rotate_right(n / 2);
                        row
                    })
                    .collect()
            };
            // Find the direct path: the strongest range bin, pulses summed.
            // Its phase from pulse to pulse gives the carrier offset
            // (unambiguous within half the PRF); with that removed, its peak
            // gives the delay to a fraction of a bin.
            let rows = compress(&x, 0.0);
            match direct_path(&rows) {
                Some((bin, _, snr_db)) => {
                    let mut turn = Complex32::default();
                    for p in 1..pulses {
                        turn += rows[p][bin] * rows[p - 1][bin].conj();
                    }
                    let cfo_hz = turn.arg() as f64 / (2.0 * std::f64::consts::PI) * FS / n as f64;
                    let step = -2.0 * std::f64::consts::PI * cfo_hz / FS;
                    let x: Vec<Complex32> = x
                        .iter()
                        .enumerate()
                        .map(|(k, v)| {
                            let phase = step * k as f64;
                            v * Complex32::new(phase.cos() as f32, phase.sin() as f32)
                        })
                        .collect();
                    let (_, at, _) = direct_path(&compress(&x, 0.0)).unwrap_or((bin, bin as f64, snr_db));
                    let shift = at - (n / 2) as f64;
                    let delay_us = shift.rem_euclid(n as f64) * 1e6 / FS;
                    (compress(&x, shift), Some(TxLock { delay_us, cfo_hz, snr_db }))
                }
                None => (rows, None),
            }
        }
        RdMode::Passive { .. } => {
            // The reference is the middle n samples of a 2n window, so lags
            // 0..n of the window against it are delays -n/2..n/2.
            let size = 2 * n;
            let fft = planner.plan_fft_forward(size);
            let ifft = planner.plan_fft_inverse(size);
            let scale = 1.0 / (n * size) as f32;
            let rows: Vec<Vec<Complex32>> = (0..pulses)
                .map(|b| {
                    let mut reference = x[b * n + n / 2..b * n + n / 2 + n].to_vec();
                    reference.resize(size, Complex32::default());
                    let mut surveillance = x[b * n..b * n + size].to_vec();
                    fft.process(&mut reference);
                    fft.process(&mut surveillance);
                    for (s, r) in surveillance.iter_mut().zip(&reference) {
                        *s *= r.conj() * scale;
                    }
                    ifft.process(&mut surveillance);
                    surveillance.truncate(n);
                    surveillance
                })
                .collect();
            (rows, None)
        }
    };

    // Slow time: a Hann-windowed FFT down each range bin.
    let delay_bins = n;
    let window = hann(pulses);
    let gain = window.iter().sum::<f32>();
    let fft = planner.plan_fft_forward(pulses);
    let mut db = vec![0f32; pulses * delay_bins];
    let mut column = vec![Complex32::default(); pulses];
    for d in 0..delay_bins {
        for p in 0..pulses {
            column[p] = rows[p][d] * (window[p] / gain);
        }
        fft.process(&mut column);
        for k in 0..pulses {
            // Centre zero Doppler.
            let row = (k + pulses / 2) % pulses;
            db[row * delay_bins + d] = db10(column[k].norm_sqr());
        }
    }
    let map = Map { db, doppler_bins: pulses, delay_bins, hz_per_bin: FS / (n * pulses) as f64, m_per_bin: C / FS };
    (map, lock)
}

/// The strongest range bin of compressed pulses, pulses summed in power, if
/// it stands `LOCK_DB` over the median: (bin, bin refined to a fraction by a
/// parabola through the log power of it and its neighbours, dB over median).
fn direct_path(rows: &[Vec<Complex32>]) -> Option<(usize, f64, f32)> {
    let n = rows.first()?.len();
    let mut power = vec![0f32; n];
    for row in rows {
        for (p, v) in power.iter_mut().zip(row) {
            *p += v.norm_sqr();
        }
    }
    let (bin, &peak) = power.iter().enumerate().max_by(|a, b| a.1.total_cmp(b.1))?;
    let mut sorted = power.clone();
    sorted.sort_by(f32::total_cmp);
    let snr_db = db10(peak) - db10(sorted[n / 2]);
    if !(snr_db >= LOCK_DB) {
        return None;
    }
    let (l, c, r) = (power[(bin + n - 1) % n].max(1e-30).ln(), peak.ln(), power[(bin + 1) % n].max(1e-30).ln());
    let curve = l - 2.0 * c + r;
    let frac = if curve < 0.0 { (0.5 * (l - r) / curve).clamp(-0.5, 0.5) } else { 0.0 };
    Some((bin, bin as f64 + frac as f64, snr_db))
}

/// One period of the chirp as the TX builds it (bench/radar.py `reference`).
fn chirp(n: usize, bandwidth: f64) -> Vec<Complex32> {
    (0..n)
        .map(|k| {
            let k = k as f64;
            let cycles = bandwidth / FS * (k * k / (2.0 * n as f64) - k / 2.0);
            let phase = 2.0 * std::f64::consts::PI * cycles;
            Complex32::new(phase.cos() as f32, phase.sin() as f32)
        })
        .collect()
}

fn hann(n: usize) -> Vec<f32> {
    (0..n).map(|k| (0.5 - 0.5 * (2.0 * std::f64::consts::PI * k as f64 / n as f64).cos()) as f32).collect()
}

fn db10(power: f32) -> f32 {
    10.0 * power.max(1e-20).log10()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A chirp train at a fractional delay and a carrier offset, with an
    /// echo, comes out locked: direct path at zero range and Doppler, the
    /// echo where it belongs relative to it.
    #[test]
    fn chirp_locks_to_the_direct_path() {
        let mode = RdMode::Chirp { khz: 200.0, pri_us: 400 };
        let n = mode.block();
        let pulses = 64;
        let one = chirp(n, 200e3);
        // Fractionally delayed copy of the periodic train: a phase ramp.
        let delayed = |shift: f64| -> Vec<Complex32> {
            let mut planner = FftPlanner::<f32>::new();
            let mut s = one.clone();
            planner.plan_fft_forward(n).process(&mut s);
            for (k, v) in s.iter_mut().enumerate() {
                let k = if k < n / 2 { k as f64 } else { k as f64 - n as f64 };
                let ph = -2.0 * std::f64::consts::PI * k * shift / n as f64;
                *v *= Complex32::new(ph.cos() as f32, ph.sin() as f32) / n as f32;
            }
            planner.plan_fft_inverse(n).process(&mut s);
            s
        };
        let (direct, echo) = (delayed(37.3), delayed(37.3 + 5.0));
        let (cfo, doppler) = (-224.0, 150.0);
        let x: Vec<Complex32> = (0..(pulses + 1) * n)
            .map(|k| {
                let t = k as f64 / FS;
                let rot = |f: f64| {
                    let ph = 2.0 * std::f64::consts::PI * f * t;
                    Complex32::new(ph.cos() as f32, ph.sin() as f32)
                };
                direct[k % n] * 0.5 * rot(cfo) + echo[k % n] * 0.01 * rot(cfo + doppler)
            })
            .collect();
        let (map, lock) = range_doppler(&mut FftPlanner::new(), &mode, &x);
        let lock = lock.expect("locked");
        assert!((lock.cfo_hz - cfo).abs() < 1.0, "cfo {}", lock.cfo_hz);
        assert!((lock.delay_us - 37.3 * 4.0).abs() < 0.5, "delay {}", lock.delay_us);
        let (_, hz, m) = map.peak();
        assert!(hz.abs() < 1e-6 && m.abs() < 1e-6, "direct path at {hz} Hz {m} m");
        // The echo: 5 bins out, 150 Hz (the nearest Doppler bin).
        let row = ((doppler / map.hz_per_bin).round() as i64 + (pulses / 2) as i64) as usize;
        let col = n / 2 + 5;
        let at = map.db[row * n + col];
        let median = {
            let mut v = map.db.clone();
            v.sort_by(f32::total_cmp);
            v[v.len() / 2]
        };
        assert!(at > median + 30.0, "echo {at} dB, median {median}");
        // Fractional alignment leaves the direct path's neighbours well down.
        let zero = (pulses / 2) * n + n / 2;
        assert!(map.db[zero] - map.db[zero + 1] > 10.0 && map.db[zero] - map.db[zero - 1] > 10.0);
    }

    #[test]
    fn passive_puts_the_direct_path_at_zero() {
        let mode = RdMode::Passive { batch_us: 400 };
        let n = mode.block();
        // Noise-like signal from a simple LCG.
        let mut seed = 1u32;
        let mut r = || {
            seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
            (seed >> 8) as f32 / (1u32 << 24) as f32 - 0.5
        };
        let x: Vec<Complex32> = (0..33 * n).map(|_| Complex32::new(r(), r())).collect();
        let (map, lock) = range_doppler(&mut FftPlanner::new(), &mode, &x);
        assert!(lock.is_none());
        let (_, hz, m) = map.peak();
        assert!(hz.abs() < 1e-6 && m.abs() < 1e-6, "direct path at {hz} Hz {m} m");
    }
}
