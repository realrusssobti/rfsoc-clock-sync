mod clock_kalman;
use clock_kalman::ClockKalman;
use std::io::{self, BufRead};

fn main() {
    let mut filter = ClockKalman::default();
    let mut previous = 0.0;
    let threshold = std::env::args().nth(1).map(|s| s.parse::<f64>().unwrap());
    let mode = std::env::args().nth(2);
    let forecast = mode.as_deref() == Some("--forecast");
    let delayed = forecast || mode.as_deref() == Some("--delayed");
    let mut history = std::collections::VecDeque::new();
    let mut elapsed = 0.0;
    let mut scheduled = true; // First broadband capture is scheduled before acquisition.
    for (epoch, line) in io::stdin().lock().lines().enumerate() {
        let v: Vec<f64> = line.unwrap().split_whitespace().map(|s| s.parse().unwrap()).collect();
        let (dt, wrapped, coarse, period) = (v[0], v[1], v[2], v[3]);
        let prediction = filter.x[0] + dt * filter.x[1] + 0.5 * dt * dt * filter.x[2];
        let residual = (wrapped - prediction + period / 2.0).rem_euclid(period) - period / 2.0;
        let request = threshold.map_or(true, |limit| epoch < 2 || residual.abs() >= limit);
        let use_broadband = if delayed { scheduled } else { request };
        scheduled = threshold.map_or(true, |limit| epoch == 0 || residual.abs() >= limit);
        let reference = if use_broadband && coarse.is_finite() { coarse } else { prediction };
        let resolved = wrapped + period * ((reference - wrapped) / period).round();
        let frequency = if dt > 0.0 { (resolved - previous) / dt } else { 0.0 };
        filter.observe(dt, resolved, frequency, 0.0, false).unwrap();
        if forecast {
            elapsed += dt;
            history.push_back((elapsed, resolved));
            if history.len() > 5 {
                history.pop_front();
            }
            if history.len() >= 2 {
                // Forecast from recent mean speed and compare to the Kalman extrapolation.
                let (old_time, old_phase) = history[0];
                let speed = (resolved - old_phase) / (elapsed - old_time);
                let horizon = 5.0;
                let slow_prediction = resolved + horizon * speed;
                let kalman_prediction = filter.x[0] + horizon * filter.x[1]
                    + 0.5 * horizon * horizon * filter.x[2];
                scheduled = (slow_prediction - kalman_prediction).abs() >= threshold.unwrap();
            }
        }
        if threshold.is_some() {
            println!("{} {} {} {} {}", prediction, resolved, filter.x[1], u8::from(use_broadband), residual);
        } else {
            println!("{} {} {}", prediction, resolved, filter.x[1]);
        }
        previous = resolved;
    }
}
