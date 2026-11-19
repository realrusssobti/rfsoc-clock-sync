"""Run with NumPy and rustc. All timestamps and delays below are seconds and ns."""
import csv
from pathlib import Path
import shutil
import subprocess
import tempfile
import numpy as np

out = Path(__file__).resolve().parent
bench = out.parents[1]
source = out.parents[1] / 'support/iqrx-host/src/clock_kalman.rs'
sentinel = bench / 'bench-artifacts/2026-11-12/sentinel-15min/D-full.csv'
raw = out.parent / 'stability-10min'
tone = np.load(raw / 'stability-raw.npz')
bb = np.load(raw / 'raw-captures.npz')['broadband']
fs, hz = float(tone['sample_rate_Hz']), float(tone['tone_Hz'])
period = 1e9/hz
t = tone['phase_rows'][:,0].copy()
t -= t[0]
pairs = tone['captures']
k = round(hz*pairs.shape[-1]/fs)
phasors = np.fft.rfft(pairs,axis=-1)[:,:,k]
relative = np.angle(phasors[:,0]*phasors[:,1].conj())*period/(2*np.pi)
relative -= relative[0]
clock_t, tie = np.loadtxt(sentinel,delimiter=',').T
clock_t -= clock_t[0]
tie *= 1e9
tie -= np.polyval(np.polyfit(clock_t,tie,1),clock_t)

def measure_coarse(delay, pair):
    a,b = pair
    freq = np.fft.rfftfreq(len(b),1/fs)
    shifted = np.fft.irfft(np.fft.rfft(b)*np.exp(-2j*np.pi*freq*delay*1e-9))
    a,b = a[2048:-2048],shifted[2048:-2048]
    size = 1 << (2*len(a)-1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(b-b.mean(),size)*np.fft.rfft(a-a.mean(),size).conj(),size)
    lag = np.argmax(corr)
    return (lag if lag<size//2 else lag-size)*1e9/fs

if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, (out/'wander-results.csv').open('w') as f:
        tmp = Path(tmp)
        shutil.copy(source,tmp)
        shutil.copy(out/'broadband_tracker.rs',tmp)
        exe = tmp/'tracker'
        subprocess.run(['rustc','-O','-A','dead_code',tmp/'broadband_tracker.rs','-o',exe],check=True)
        writer = csv.writer(f)
        writer.writerow(['wander_scale','window_start_s','interval_s','wrong_epochs','first_wrong_s','max_cycle_error','max_coarse_error_ns'])
        for scale in [1,2,3,4]:
            scores=[]
            for start in range(0,301,50):
                wander = np.interp(t+start,clock_t,tie)
                delay = 0.5*t + scale*(wander-wander[0])
                observed = relative+delay
                wrapped = (observed+period/2)%period-period/2
                coarse = np.array([measure_coarse(d,bb[i%len(bb)]) for i,d in enumerate(delay)])
                coarse -= coarse[0]
                err = max(abs(coarse-delay))
                runs = []
                for stride in range(1,len(t)):
                    epochs = np.arange(len(t))
                    used = (epochs==0) | ((epochs-1)%stride==0)
                    aids = np.where(used,coarse,np.nan)
                    stdin = ''.join(f'{dt} {phase} {aid} {period}\n' for dt,phase,aid in zip(np.diff(t,prepend=0),wrapped,aids))
                    rows = subprocess.run([exe],input=stdin,text=True,capture_output=True,check=True).stdout.splitlines()
                    resolved = np.array([float(row.split()[1]) for row in rows])
                    cycles = np.rint((resolved-observed)/period).astype(int)
                    wrong = np.flatnonzero(cycles)
                    writer.writerow([scale,start,5*stride,len(wrong),t[wrong[0]] if len(wrong) else '',max(abs(cycles)),err])
                    runs.append(bool(len(wrong)))
                scores.append(runs)
            failed = np.sum(scores,axis=0)
            print(scale,'first 20 failing-window counts',failed[:20], 'largest clean',max(5*(np.flatnonzero(failed==0)+1),default=0),'startup only',failed[-1],flush=True)
