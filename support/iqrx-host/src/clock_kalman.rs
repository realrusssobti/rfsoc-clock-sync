//! Experimental RF clock estimator: phase ns, unactuated frequency ppb, drift ppb/s.
//! Noise settings are bench hypotheses, not calibrated uncertainty bounds.
#[derive(Clone, Copy, Debug)]
pub struct KalmanNoise {
    pub phase_variance: f64,
    pub phase_wander: f64,
    pub frequency_wander: f64,
    pub drift_wander: f64,
}
impl Default for KalmanNoise {
    fn default() -> Self {
        Self {
            phase_variance: 9e-06,
            phase_wander: 1e-05,
            frequency_wander: 2e-06,
            drift_wander: 2e-09,
        }
    }
}
#[derive(Debug)]
pub struct ClockKalman {
    pub x: [f64; 3],
    pub p: [[f64; 3]; 3],
    pub innovation_ns: f64,
    pub integral_ns_s: f64,
    initialized: bool,
    pub noise: KalmanNoise,
    pub gains: [f64; 3],
}
impl Default for ClockKalman {
    fn default() -> Self {
        Self {
            x: [0.0; 3],
            p: [[0.0; 3]; 3],
            innovation_ns: 0.0,
            integral_ns_s: 0.0,
            initialized: false,
            noise: KalmanNoise::default(),
            gains: [0.4, 0.002, 0.0],
        }
    }
}
impl ClockKalman {
    pub fn is_initialized(&self) -> bool {
        self.initialized
    }
    pub fn observe(
        &mut self,
        dt: f64,
        phase_ns: f64,
        residual_ppb: f64,
        applied_ppb: f64,
        new_origin: bool,
    ) -> Result<(), &'static str> {
        if ![dt, phase_ns, residual_ppb, applied_ppb]
            .iter()
            .all(|v| v.is_finite())
            || !(0.0..=60.0).contains(&dt)
        {
            return Err("invalid clock observation");
        }
        if !self.initialized {
            self.x = [phase_ns, residual_ppb - applied_ppb, 0.0];
            self.p = [
                [self.noise.phase_variance, 0.0, 0.0],
                [0.0, 0.0225, 0.0],
                [0.0, 0.0, 0.0001],
            ];
            self.initialized = true;
        } else {
            let f = [[1.0, dt, 0.5 * dt * dt], [0.0, 1.0, dt], [0.0, 0.0, 1.0]];
            self.x[0] += (self.x[1] + applied_ppb) * dt + 0.5 * self.x[2] * dt * dt;
            self.x[1] += self.x[2] * dt;
            let old = self.p;
            for i in 0..3 {
                for j in 0..3 {
                    self.p[i][j] = (0..3)
                        .map(|a| (0..3).map(|b| f[i][a] * old[a][b] * f[j][b]).sum::<f64>())
                        .sum();
                    // Independent phase/frequency wander plus integrated white drift noise.
                    self.p[i][j] += self.noise.drift_wander
                        * match (i, j) {
                            (0, 0) => dt.powi(5) / 20.0,
                            (0, 1) | (1, 0) => dt.powi(4) / 8.0,
                            (0, 2) | (2, 0) => dt.powi(3) / 6.0,
                            (1, 1) => dt.powi(3) / 3.0,
                            (1, 2) | (2, 1) => dt * dt / 2.0,
                            _ => dt,
                        };
                }
            }
            self.p[0][0] += self.noise.phase_wander * dt;
            self.p[1][1] += self.noise.frequency_wander * dt;
        }
        if new_origin {
            // Lost carrier cycles cannot be recovered by filtering. Rebase phase only.
            self.x[0] = phase_ns;
            self.integral_ns_s = 0.0;
            for j in 0..3 {
                self.p[0][j] = 0.0;
                self.p[j][0] = 0.0;
            }
            self.p[0][0] = self.noise.phase_variance;
            // Use a frequency observation only on reacquisition, avoiding repeated
            // double counting of phase and frequency derived from the same IQ window.
            self.update(1, residual_ppb - applied_ppb, 0.0225);
        }
        self.innovation_ns = phase_ns - self.x[0];
        self.update(0, phase_ns, self.noise.phase_variance);
        Ok(())
    }
    fn update(&mut self, h: usize, z: f64, r: f64) {
        let old = self.p;
        let innovation = z - self.x[h];
        let s = old[h][h] + r;
        for i in 0..3 {
            let k = old[i][h] / s;
            self.x[i] += k * innovation;
            for j in 0..3 {
                self.p[i][j] = old[i][j] - k * old[h][j];
            }
        }
    }
    pub fn target(&mut self, dt: f64, applied_ppb: f64) -> f64 {
        // Anti-windup: phase feedback is limited to 0.2 ppb; nominal frequency feedforward remains separate.
        self.integral_ns_s = (self.integral_ns_s + self.x[0] * dt).clamp(-20.0, 20.0);
        // Frequency is the filtered derivative of phase, avoiding a noisy finite difference.
        -self.x[1]
            - (self.gains[0] * self.x[0]
                + self.gains[1] * self.integral_ns_s
                + self.gains[2] * (self.x[1] + applied_ppb))
                .clamp(-0.2, 0.2)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn derivative_uses_filtered_residual_and_feedback_stays_bounded() {
        let mut k = ClockKalman::default();
        assert!(!k.is_initialized());
        k.observe(0.0, 0.0, 0.2, -4.8, true).unwrap();
        assert!(k.is_initialized());
        k.gains = [0.0, 0.0, 0.25];
        assert!((k.target(0.5, -4.8) + 5.05).abs() < 1e-10);
        assert!((k.target(0.5, -5.2) + 4.95).abs() < 1e-10);
        k.x[0] = 1000.0;
        k.gains = [0.4, 0.002, 0.0];
        assert!((k.target(1.0, -5.0) + 5.2).abs() < 1e-10);
        assert_eq!(k.integral_ns_s, 20.0);
    }

    #[test]
    fn learns_corrected_frequency_and_drift() {
        let mut k = ClockKalman::default();
        let mut phase = 0.0;
        for n in 0..6000 {
            let t = n as f64 * 0.02;
            let natural = 5.0 + 0.001 * t;
            let applied = if n < 1000 { -4.8 } else { -5.1 };
            if n > 0 {
                phase += (natural - 0.00001 + applied) * 0.02;
            }
            k.observe(0.02, phase, natural + applied, applied, n == 0)
                .unwrap();
        }
        assert!((k.x[1] - 5.11998).abs() < 0.003, "{:?}", k.x);
        assert!((k.x[2] - 0.001).abs() < 0.0003, "{:?}", k.x);
    }
    #[test]
    fn closes_phase_loop_and_rebases_after_fade() {
        let mut k = ClockKalman::default();
        let (mut phase, mut applied) = (0.0, 0.0);
        for n in 0..10000 {
            let t = n as f64 * 0.02;
            let natural = 5.0 + 0.0005 * t;
            if n > 0 {
                phase += (natural + applied) * 0.02;
            }
            let rebase = n == 0 || n == 5000;
            if n == 5000 {
                phase = 0.0;
            }
            k.observe(0.02, phase, natural + applied, applied, rebase)
                .unwrap();
            if n % 25 == 0 {
                applied = k.target(0.5, applied);
            }
        }
        assert!(phase.abs() < 0.1, "{phase}");
        assert!((applied + 5.1).abs() < 0.01);
        assert!(k.observe(f64::NAN, 0.0, 0.0, 0.0, false).is_err());
    }
}
