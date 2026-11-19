"""Replay sparse broadband acquisition aids on the existing tone timeline."""
from pathlib import Path
import csv
import shutil
import subprocess
import tempfile
import numpy as np

out = Path(__file__).resolve().parent
folder = out.parent / 'stability-10min'
tones = np.load(folder / 'stability-raw.npz')
broadband = np.load(folder / 'raw-captures.npz')['broadband']
fs, carrier = float(tones['sample_rate_Hz']), float(tones['tone_Hz'])
period = 1e9 / carrier
time = tones['phase_rows'][:, 0].copy()
time -= time[0]
truth = 0.5 * time

def shifted(pair, delay_ns):
    freq = np.fft.rfftfreq(pair.shape[-1], 1/fs)
    return np.fft.irfft(np.fft.rfft(pair[1]) * np.exp(-2j*np.pi*freq*delay_ns*1e-9))

def coarse_delay(a, b):
    # Linear cross-correlation on the central samples avoids shifted edges.
    a, b = a[2048:-2048], b[2048:-2048]
    size = 1 << (2*len(a)-1).bit_length()
    cross = np.fft.rfft(b-b.mean(), size) * np.conj(np.fft.rfft(a-a.mean(), size))
    corr = np.fft.irfft(cross, size)
    lags = np.arange(-len(a)+1, len(a))
    k = lags[np.argmax(corr[lags])]
    return k * 1e9/fs

angles = []
for pair, delay in zip(tones['captures'], truth):
    k = round(carrier * len(pair[0]) / fs)
    angles.append(np.angle(np.fft.rfft(pair[0])[k] * np.conj(np.fft.rfft(shifted(pair,delay))[k])))
wrapped = np.angle(np.exp(1j*(angles-np.asarray(angles[0]))))*period/(2*np.pi)
indices = [0,1,20,40,60,80,100,120]
anchors = {i: coarse_delay(pair[0],shifted(pair,truth[i])) for i,pair in zip(indices,broadband)}
origin = anchors[0]
anchors = {i: delay-origin for i,delay in anchors.items()}
source = out.parents[1] / 'support/iqrx-host/src/clock_kalman.rs'
with tempfile.TemporaryDirectory() as tmp, (out/'broadband-results.csv').open('w') as file:
    tmp = Path(tmp)
    for path in (source,out/'broadband_tracker.rs'):
        shutil.copy(path,tmp)
    exe = tmp/'tracker'
    subprocess.run(['rustc','-A','dead_code',tmp/'broadband_tracker.rs','-o',exe],check=True)
    writer = csv.writer(file)
    writer.writerow(['mode','time_s','injected_ns','coarse_ns','resolved_ns','prediction_ns','posterior_ppb','cycle_error'])
    for mode, used in [('no_aid',{}),('startup_only',dict(list(anchors.items())[:2])),('eight_anchors',anchors)]:
        coarse = [used.get(i,np.nan) for i in range(len(time))]
        rows = zip(np.diff(time,prepend=0),wrapped,coarse)
        inputs = ''.join(f'{dt} {phase} {aid} {period}\n' for dt,phase,aid in rows)
        lines = subprocess.run([exe],input=inputs,text=True,capture_output=True,check=True).stdout.splitlines()
        pred,resolved,rate = np.array([line.split() for line in lines],float).T
        measured = truth + (wrapped-truth+period/2)%period-period/2
        cycles = np.rint((resolved-measured)/period).astype(int)
        for row in zip(time,truth,coarse,resolved,pred,rate,cycles):
            writer.writerow([mode,*row])
        err = (measured-pred)[time>=60]*1000
        print(mode,'wrong epochs',np.count_nonzero(cycles),'last cycle error',cycles[-1],'last ppb',rate[-1],'RMS/max ps',np.sqrt(np.mean(err**2)),max(abs(err)))
print('coarse errors ps',[(i,round(1000*(v-truth[i]),3)) for i,v in anchors.items()])
