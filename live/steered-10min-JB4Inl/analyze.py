from pathlib import Path
import json,csv
import numpy as np
import matplotlib.pyplot as plt
def read(path):return np.loadtxt(path,delimiter=',',ndmin=2)
a=read('D-full.csv')
live=np.concatenate([read(p) for p in sorted(Path('.').glob('chunk-*.csv')) if p.stat().st_size>50])
assert np.array_equal(live,a[:len(live)])
x=a[:,0]-a[0,0]; y=(a[:,1]-a[0,1])*1e9
p=read('preflight.csv'); pre_slope=np.polyfit(p[:,0]-p[0,0],p[:,1]*1e9,1)[0]
m,c=np.polyfit(x,y,1)
res=y-(m*x+c)
edges=[float(np.mean(y[x<10])),float(np.mean(y[x>x[-1]-10]))]
block=[]
for lo in range(0,600,60):
 sel=(x>=lo)&(x<lo+60)
 block.append(float(np.polyfit(x[sel],y[sel],1)[0]))
r=list(csv.DictReader(open('feedback.csv')))
import re
epoch=float(re.search(r'unix_epoch_s=([0-9.]+)',r[0]['detail']).group(1))
during=[v for v in r if a[0,0]<=epoch+float(v['host_seconds'])<=a[-1,0]]
from collections import Counter
stats=dict(span_s=x[-1],samples=len(x),max_gap_s=np.diff(x).max(),incremental_samples=len(live),free_ppb=pre_slope,slope_ppb=m,fitted_change_ns=m*x[-1],last10_minus_first10_ns=edges[1]-edges[0],range_ns=np.ptp(y),rms_from_mean_ps=1000*np.std(y),detrended_rms_ps=1000*np.std(res),minute_slopes_ppb=block,receiver_states=Counter(v['state'] for v in during if v['event']=='MEASURE'),events=Counter(v['event'] for v in during))
Path('metrics.json').write_text(json.dumps(stats,indent=2))
fig,ax=plt.subplots(figsize=(10,4.7),layout='constrained')
ax.plot(x/60,y,lw=.6,alpha=.65,label='Sentinel D relative to C')
ax.plot(x/60,m*x+c,color='#a94329',lw=2,label='Linear fit')
ax.set(xlabel='Time with steering active (min)',ylabel='Timing change from first sample (ns)',title='RFSoC DAC_B relative to the master clock')
ax.grid(alpha=.18);ax.legend();fig.savefig('steered-drift.png',dpi=160)
print(json.dumps(stats,indent=2))
