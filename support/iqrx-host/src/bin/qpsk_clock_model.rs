//! Existing tuned Kalman/PI model exposed to the bench observer.
use iqrx_host::clock_kalman::ClockKalman;
use std::io::{self, BufRead, Write};
fn main() {
    let mut k = ClockKalman::default();
    for line in io::stdin().lock().lines() {
        let line = line.unwrap();
        let v: Vec<f64> = line
            .split_whitespace()
            .map(|x| x.parse().unwrap())
            .collect();
        assert_eq!(v.len(), 9);
        k.observe(v[0], v[1], v[2], v[3], v[4] != 0.).unwrap();
        let saved = k.x;
        k.x[0] += (k.x[1] * v[6] + 0.5 * k.x[2] * v[6] * v[6]) + v[7];
        k.x[1] += k.x[2] * v[6];
        let target = if v[4] != 0. {
            -k.x[1]
        } else {
            k.target(v[8], v[5])
        };
        k.x = saved;
        println!(
            "{} {} {} {} {}",
            k.x[0], k.x[1], k.x[2], target, k.innovation_ns
        );
        io::stdout().flush().unwrap();
    }
}
