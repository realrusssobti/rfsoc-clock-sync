from pathlib import Path
import json,csv
import numpy as np
import matplotlib.pyplot as plt
def read(ch):
 a=np.loadtxt(ch+'-full.csv',delimiter=',')
 blocks=[np.loadtxt(f,delimiter=',',ndmin=2) for f in sorted(Path('.').glob(ch+'-[0-9][0-9].csv')) if f.stat().st_size>60]
 prefix=np.concatenate(blocks)
 assert np.array_equal(a[:len(prefix)],prefix)
 return a
a,b=read('C'),read('D')
ts,ic,id_=np.intersect1d(a[:,0],b[:,0],return_indices=True)
t=ts-ts[0];c=a[ic,1]*1e9;d=b[id_,1]*1e9;v=(c-d)*1000
def stats(t,v):
 m,k=np.polyfit(t,v,1)
 return dict(mean_ps=float(v.mean()),rms_ps=float(v.std()),detrended_rms_ps=float(np.std(v-(m*t+k))),pp_ps=float(np.ptp(v)),slope_ppb=float(m/1000),fit_change_ps=float(m*np.ptp(t)))
r=dict(samples=len(t),total_C=len(a),total_D=len(b),span_s=np.ptp(t),max_gap_s=np.diff(t).max(),C_minus_D=stats(t,v),C=stats(t,1000*c),D=stats(t,1000*d))
r['minute_rms_ps']=[float(np.std(v[(t>=i)&(t<i+60)])) for i in range(0,300,60)]
r['rms_deg_at_1GHz']=v.std()*0.36
fig,ax=plt.subplots(2,1,sharex=True,figsize=(10,6),layout='constrained')
ax[0].plot(t/60,c-c[0],label='C · master');ax[0].plot(t/60,d-d[0],label='D · DAC_B',alpha=.8);ax[0].legend();ax[0].set_ylabel('TE change (ns)')
ax[1].plot(t/60,v-v.mean(),lw=.6,color='#216579');ax[1].set(ylabel='C − D about mean (ps)',xlabel='Elapsed time (min)')
for p in ax:p.grid(alpha=.2)
fig.suptitle('20 MHz master steered to rubidium · slave tracking master')
fig.savefig('dual-TE.png',dpi=160);Path('results.json').write_text(json.dumps(r,indent=2));print(json.dumps(r,indent=2))
