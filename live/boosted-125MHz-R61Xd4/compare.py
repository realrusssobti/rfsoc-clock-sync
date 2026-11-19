import json
from pathlib import Path
import numpy as np
import matplotlib.pyplot as plt
def stats(t,y):
 x=t-t[0];m,c=np.polyfit(x,y,1)
 return dict(samples=len(y),duration_s=x[-1],rms_ps=np.std(y),detrended_rms_ps=np.std(y-(m*x+c)),range_ps=np.ptp(y),slope_ps_per_s=m,max_gap_s=np.max(np.diff(x)))
a=np.loadtxt('D-full.csv',delimiter=',')
live=np.concatenate([np.loadtxt(f,delimiter=',',ndmin=2) for f in sorted(Path('.').glob('chunk*.csv')) if f.stat().st_size>50])
assert np.array_equal(a[:len(live)],live)
b=np.loadtxt(next(Path('..').glob('steered-10min-*/D-full.csv')),delimiter=',')
t=a[:,0]-a[0,0]; tb=b[:,0]-b[0,0]
yb=b[:,1]*1e12;y=a[:,1]*1e12
r=stats(t,y)
windows=[stats(tb[q],yb[q]) for i in range(10) if (q:=(tb>=i*60)&(tb<(i+1)*60)).any()]
metrics={'boosted125MHz':r,'125MHz_windows':windows}
Path('comparison.json').write_text(json.dumps(metrics,indent=2))
print(r)
for k in ['rms_ps','detrended_rms_ps','range_ps','slope_ps_per_s']:
 v=[x[k] for x in windows];print(k,min(v),np.median(v),max(v))
fig,ax=plt.subplots(figsize=(9,4),layout='constrained')
ax.plot(t,y-y.mean(),lw=.8,color='#12637b')
ax.set(title='Steered DAC_B at 125 MHz relative to the master',xlabel='Elapsed time (s)',ylabel='Timing relative to interval mean (ps)')
ax.grid(alpha=.2);fig.savefig('timing.png',dpi=150)
