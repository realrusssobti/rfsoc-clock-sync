"""Run with python3 replay.py (requires NumPy and rustc)."""
from pathlib import Path
import csv
import subprocess
import tempfile
import numpy as np

out = Path(__file__).resolve().parent
source = out.parents[1] / 'support/iqrx-host/src/clock_kalman.rs'
data = np.load(out.parent / "stability-10min/stability-raw.npz")
fs, tone = float(data["sample_rate_Hz"]), float(data["tone_Hz"])
pairs = data["captures"]
t = data["phase_rows"][:, 0].copy()
t -= t[0]
n = pairs.shape[-1]
bins = np.fft.rfftfreq(n, 1 / fs)
tone_bin = round(tone * n / fs)
spec = np.fft.rfft(pairs, axis=-1)
driver = r'''
mod clock_kalman;
use clock_kalman::ClockKalman;
use std::io::{self, BufRead};
fn main() {
    let mut k = ClockKalman::default();
    let mut prev = 0.0;
    for line in io::stdin().lock().lines() {
        let v: Vec<f64> = line.unwrap().split_whitespace().map(|x| x.parse().unwrap()).collect();
        let (dt, phase) = (v[0], v[1]);
        let predicted = k.x[0] + dt*k.x[1] + 0.5*dt*dt*k.x[2];
        let freq = if dt == 0.0 {0.0} else {(phase-prev)/dt};
        k.observe(dt,phase,freq,0.0,false).unwrap();
        println!("{} {}", predicted, k.x[1]);
        prev = phase;
    }
}
'''
with tempfile.TemporaryDirectory() as tmp, (out / "results.csv").open("w") as f:
    tmp = Path(tmp)
    (tmp / "clock_kalman.rs").write_bytes(source.read_bytes())
    (tmp / "main.rs").write_text(driver)
    exe = tmp / "tracker"
    subprocess.run(["rustc", "-A", "dead_code", tmp / "main.rs", "-o", exe], check=True)
    writer = csv.writer(f)
    writer.writerow(["case","time_s","true_delay_ns","predicted_delay_ns","measured_unwrapped_ns","corrected_unwrapped_error_ns","true_rate_ppb","estimated_rate_ppb"])
    for name, initial, slope in [("control",0,0),("positive",0.1,0),("negative",-0.1,0),("ramp",-0.1,0.0004),("alias",0.5,0)]:
        delay = initial*t + 0.5*slope*t*t
        # Fractional circular shift of actual periodic tone snapshots. Within-burst
        # change at 0.5 ppb is below 0.009 ps, so use a single shift per burst.
        measured = []
        for i, ns in enumerate(delay):
            b = np.fft.irfft(spec[i,1] * np.exp(-2j*np.pi*bins*ns*1e-9), n=n)
            measured.append(np.angle(spec[i,0,tone_bin] * np.conj(np.fft.rfft(b)[tone_bin])))
        ns_per_rad = 1e9/(2*np.pi*tone)
        obs = np.unwrap(measured)*ns_per_rad
        obs -= obs[0]
        inputs = ''.join(f'{dt} {p}\n' for dt,p in zip(np.diff(t,prepend=t[0]), obs))
        proc = subprocess.run([exe], input=inputs,text=True,capture_output=True,check=True)
        pred, rate = np.array([line.split() for line in proc.stdout.splitlines()], float).T
        # Use the known injected cycle count only for scoring, never for tracking.
        noise = np.angle(np.exp(1j*(obs-delay)/ns_per_rad))*ns_per_rad
        residual = delay + noise - pred
        truth_rate = initial+slope*t
        for row in zip(t,delay,pred,obs,residual,truth_rate,rate):
            writer.writerow([name,*row])
        steady = t >= 60
        print(name, 'final rate',rate[-1], 'true',truth_rate[-1], 'rms ps',1e3*np.sqrt(np.mean(residual[steady]**2)), 'max ps',1e3*abs(residual[steady]).max(),'first-minute peak ps',1e3*abs(residual[~steady]).max())
