import json,csv,re
from pathlib import Path
import numpy as np
import matplotlib.pyplot as plt
data=np.loadtxt('D-full.csv',delimiter=',',ndmin=2)
inc=np.concatenate([np.loadtxt(x+'.csv',delimiter=',',ndmin=2) for x in ['baseline','control','recovery']])
assert np.array_equal(data[:len(inc)],inc)
t=data[:,0]-data[0,0]; y=(data[:,1]-data[0,1])*1e9
rows=list(csv.DictReader(open('observed-feedback.csv')))
# Map controller events to the Sentinel export through their recorded wall clocks.
epoch=float(re.search(r'unix_epoch_s=([0-9.]+)',rows[0]['detail']).group(1))
offset=epoch-data[0,0]
start=offset+float(next(r['host_seconds'] for r in rows if r['event']=='ACK' and int(r['applied_code'])!=0))
end=offset+float(next(r['host_seconds'] for r in rows if r['event']=='RESTORE'))
states=[r for r in rows if r['event']=='MEASURE' and r['state']=='LOCKED_COHERENT']
fig,ax=plt.subplots(figsize=(9,4.7),layout='constrained')
ax.axvspan(start,end,color='#d7eee9',label='First correction to nominal restore (approx.)')
ax.plot(t,y,color='#184d64',linewidth=1,label='RFSoC DAC_B relative to master')
metrics={'first_correction_s':start,'restore_s':end,'samples':len(t),'max_gap_s':float(np.diff(t).max()),'verified_incremental_samples':len(inc),'locked_windows':len(states)}
for name,lo,hi in [('baseline',3,start-4),('feedback',start+18,end-5),('recovery',end+6,t[-1]-2)]:
 sel=(t>=lo)&(t<=hi)
 x=t[sel];z=y[sel]
 m,c=np.polyfit(x,z,1)
 metrics[name]={'start_s':float(x[0]),'end_s':float(x[-1]),'slope_ppb':m,'residual_rms_ns':np.std(z-(m*x+c))}
 ax.plot(x,m*x+c,'--',c='#bb552d',lw=1.5)
ax.set(title='Wireless clock discipline observed at RFSoC DAC_B',xlabel='Elapsed time (s)',ylabel='D relative to C, change in TIE (ns)')
ax.grid(alpha=.2);ax.legend()
fig.savefig('sentinel-sync.png',dpi=150);Path('metrics.json').write_text(json.dumps(metrics,indent=2));print(metrics)
