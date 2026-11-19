"""Apply the frozen predictor to distinct remaining Sentinel D timing exports."""
import csv
import shutil
import subprocess
import tempfile
from pathlib import Path
import numpy as np
from wander_replay import bench, out, source, t, relative, period, bb, measure_coarse

root = bench/'bench-artifacts'
names = {'D-full.csv','D_full.csv','full-D.csv','previous_D.csv','prior-D.csv','interrupted_D_full.csv',
         *(f'sentinel-{n}-full.csv' for n in ('first','second','third'))}
excluded = {'2026-11-12/sentinel-15min','2026-11-12/sentinel-warm-trial/corrected'}
paths = sorted((p for p in root.rglob('*.csv') if p.name in names),
               key=lambda p:(p.name in {'prior-D.csv','previous_D.csv'},str(p)))
seen = set()
with tempfile.TemporaryDirectory() as tmp, (out/'remaining-summary.csv').open('w') as f, (out/'remaining-epochs.csv').open('w') as g:
    work = Path(tmp)
    shutil.copy(source,work)
    shutil.copy(out/'broadband_tracker.rs',work)
    exe = work/'tracker'
    subprocess.run(['rustc','-O','-A','dead_code',work/'broadband_tracker.rs','-o',exe],check=True)
    summary, detail = csv.writer(f), csv.writer(g)
    summary.writerow(['trace','scale','captures','updates','wrong_epochs','segments','max_abs_coarse_error_ns'])
    detail.writerow(['trace','scale','segment','elapsed_s','update','cycle_error'])
    for p in paths:
        if p.stat().st_size<100: continue
        data = np.loadtxt(p,delimiter=',',ndmin=2)
        if len(data)<2: continue
        time, tie = data.T
        key = (tuple(data[0]),tuple(data[-1]),len(data))
        if key in seen: continue
        seen.add(key)
        if str(p.parent.relative_to(root)) in excluded: continue
        assert np.all(np.isfinite(data)) and np.all(np.diff(time)>0),p
        time -= time[0]
        tie *= 1e9
        tie -= np.polyval(np.polyfit(time,tie,1),time)
        segments = np.split(np.arange(len(time)),np.flatnonzero(np.diff(time)>1)+1)
        for scale in (3,4):
            totals=np.zeros(3,int)
            max_coarse=0.
            for segment,idx in enumerate(segments):
                span=time[idx[-1]]-time[idx[0]]
                # Repeat the recorded five-second cadence if the oscillator file is longer.
                steps=np.resize(np.diff(t),int(span/4)+1)
                epochs=np.r_[0.,np.cumsum(steps)]
                epochs=epochs[epochs<=span]
                interp=np.interp(epochs+time[idx[0]],time[idx],tie[idx])
                delay=0.5*epochs+scale*(interp-interp[0])
                truth=delay+np.resize(relative,len(delay))
                wrapped=(truth+period/2)%period-period/2
                coarse=np.array([measure_coarse(d,bb[i%len(bb)]) for i,d in enumerate(delay)])
                coarse-=coarse[0]
                max_coarse=max(max_coarse,max(abs(coarse-delay)))
                stdin=''.join(f'{dt} {ph} {aid} {period}\n' for dt,ph,aid in zip(np.diff(epochs,prepend=0),wrapped,coarse))
                proc=subprocess.run([exe,'0.15','--forecast'],input=stdin,text=True,capture_output=True,check=True)
                _,resolved,_,used,_=np.array([s.split() for s in proc.stdout.splitlines()],float).T
                cycles=np.rint((resolved-truth)/period).astype(int)
                totals += [len(used),int(sum(used)),np.count_nonzero(cycles)]
                detail.writerows((p.relative_to(root),scale,segment,e+time[idx[0]],int(u),c) for e,u,c in zip(epochs,used,cycles))
            summary.writerow([p.relative_to(root),scale,*totals,len(segments),max_coarse])
