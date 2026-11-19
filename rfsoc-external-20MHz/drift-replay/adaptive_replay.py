"""Evaluate broadband triggering. Pass --delayed for next-capture scheduling."""
import argparse
import csv
import shutil
import subprocess
import tempfile
from pathlib import Path
import numpy as np
from wander_replay import out, source, t, tie, clock_t, period, relative, measure_coarse, bb

parser = argparse.ArgumentParser()
modes = parser.add_mutually_exclusive_group()
modes.add_argument("--delayed", action="store_true")
modes.add_argument("--forecast", action="store_true")
args = parser.parse_args()
mode_args = ["--forecast"] if args.forecast else ["--delayed"] if args.delayed else []
filename = "adaptive" + (mode_args[0][1:] if mode_args else "") + "-results.csv"

with tempfile.TemporaryDirectory() as tmp, (out/filename).open('w') as f:
    tmp = Path(tmp)
    shutil.copy(source,tmp)
    shutil.copy(out/'broadband_tracker.rs',tmp)
    exe = tmp/'tracker'
    subprocess.run(['rustc','-O',tmp/'broadband_tracker.rs','-A','dead_code','-o',exe],check=True)
    writer = csv.writer(f)
    writer.writerow(['scale','start_s','threshold_ns','updates','wrong_epochs','first_wrong_s'])
    for scale in [3,4]:
        for start in range(0,301,50):
            wander = np.interp(t+start,clock_t,tie)
            delay = 0.5*t + scale*(wander-wander[0])
            observed = relative+delay
            wrapped = (observed+period/2)%period-period/2
            coarse = np.array([measure_coarse(d,bb[i%len(bb)]) for i,d in enumerate(delay)])
            coarse -= coarse[0]
            stdin = ''.join(f'{dt} {phase} {aid} {period}\n' for dt,phase,aid in zip(np.diff(t,prepend=0),wrapped,coarse))
            for step in range(41):
                limit = step/20
                rows = subprocess.run([exe,str(limit),*mode_args],input=stdin,text=True,capture_output=True,check=True).stdout.splitlines()
                pred,resolved,rate,requested,residual = np.array([s.split() for s in rows],float).T
                wrong = np.flatnonzero(np.rint((resolved-observed)/period))
                writer.writerow([scale,start,limit,int(sum(requested)),len(wrong),t[wrong[0]] if len(wrong) else ''])
