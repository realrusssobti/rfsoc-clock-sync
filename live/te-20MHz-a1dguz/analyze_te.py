from pathlib import Path
import json
import numpy as np
import matplotlib.pyplot as plt
def channel(ch):
 a=np.loadtxt(ch+'-full.csv',delimiter=',')
 chunks=[f for f in sorted(Path('.').glob(ch+'-chunk-*.csv')) if f.stat().st_size>60]
 live=np.concatenate([np.loadtxt(f,delimiter=',',ndmin=2) for f in chunks])
 assert np.array_equal(live,a[:len(live)])
 return a
a,b=channel('C'),channel('D')
timestamps,ia,ib=np.intersect1d(a[:,0],b[:,0],return_indices=True)
t=timestamps-timestamps[0];c=a[ia,1]*1e9;d=b[ib,1]*1e9
s={'counts':[len(a),len(b),len(t)],'span_s':t[-1],'max_gap_s':np.diff(t).max()}
for name,v in [('C',c),('D',d),('D-C',d-c)]:
 m,k=np.polyfit(t,v,1);s[name]={'mean_ns':v.mean(),'slope_ns_per_s':m,'rms_about_mean_ps':1000*v.std(),'detrended_rms_ps':1000*np.std(v-(m*t+k)),'pk_pk_ns':np.ptp(v)}
fig,(top,bot)=plt.subplots(2,1,figsize=(9,6),sharex=True,layout='constrained')
top.plot(t,c,label='C · master 20 MHz');top.plot(t,d,label='D · DAC_B 20 MHz');top.set_ylabel('Sentinel TE (ns)');top.legend()
bot.plot(t,1000*(d-c-np.mean(d-c)),lw=.8);bot.set(xlabel='Elapsed time (s)',ylabel='D − C about mean (ps)')
for ax in (top,bot):ax.grid(alpha=.2)
fig.savefig('TE-comparison.png',dpi=160);Path('results.json').write_text(json.dumps(s,indent=2));print(json.dumps(s,indent=2))
