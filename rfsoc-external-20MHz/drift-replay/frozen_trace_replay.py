"""Replay the warm corrected recording with the fixed forecast trigger."""
import csv
import shutil
import subprocess
import tempfile
from pathlib import Path
import numpy as np
from wander_replay import bench, out, source, t, relative, period, bb, measure_coarse

trace = bench / 'bench-artifacts/2026-11-12/sentinel-warm-trial/corrected/D-full.csv'
time, tie = np.loadtxt(trace, delimiter=',').T
time -= time[0]
tie *= 1e9
tie -= np.polyval(np.polyfit(time, tie, 1), time)
epochs = t[t <= time[-1]]
wander = np.interp(epochs, time, tie)
with tempfile.TemporaryDirectory() as work, (out/'frozen-warm-results.csv').open('w') as f:
    work = Path(work)
    shutil.copy(source, work)
    shutil.copy(out/'broadband_tracker.rs', work)
    exe = work/'tracker'
    subprocess.run(['rustc','-O','-A','dead_code',work/'broadband_tracker.rs','-o',exe], check=True)
    writer = csv.writer(f)
    writer.writerow(['wander_scale','elapsed_s','broadband_used','true_phase_ns','resolved_ns','cycle_error'])
    for scale in (3,4):
        delay = 0.5*epochs + scale*(wander-wander[0])
        truth = relative[:len(epochs)] + delay
        wrapped = (truth+period/2)%period-period/2
        coarse = np.array([measure_coarse(d,bb[i%len(bb)]) for i,d in enumerate(delay)])
        coarse -= coarse[0]
        stdin = ''.join(f'{dt} {phase} {aid} {period}\n' for dt,phase,aid in zip(np.diff(epochs,prepend=0),wrapped,coarse))
        proc = subprocess.run([exe,'0.15','--forecast'],input=stdin,text=True,capture_output=True,check=True)
        _, resolved, _, used, _ = np.array([s.split() for s in proc.stdout.splitlines()],float).T
        cycles = np.rint((resolved-truth)/period).astype(int)
        writer.writerows(zip([scale]*len(epochs),epochs,used.astype(int),truth,resolved,cycles))
        print(scale,len(used),sum(used),[(round(e,2),c) for e,c in zip(epochs,cycles) if c])
