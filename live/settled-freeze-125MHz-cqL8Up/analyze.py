import csv,json,re
from pathlib import Path
import numpy as np
import matplotlib.pyplot as plt
rows=list(csv.DictReader(open('feedback.csv')))
def event(key):return next(r for r in rows if r['event']==key)
epoch=float(re.search(r'unix_epoch_s=([0-9.]+)',event('START')['detail']).group(1))
a=np.loadtxt('D-full.csv',delimiter=',')
chunks=np.concatenate([np.loadtxt(p,delimiter=',',ndmin=2) for p in sorted(Path().glob('chunk*.csv')) if p.stat().st_size>50])
assert np.array_equal(a[:len(chunks)],chunks)
ev={name:float(ts) for ts,name in csv.reader(open('events.csv'))}
# Anchor controller elapsed time to the midpoint of the Sentinel start request.
start=(ev['sentinel_start_request']+ev['sentinel_start_confirm'])/2
t=a[:,0]-a[0,0]-(epoch-start)
y=a[:,1]*1e12
freeze,resume=[float(event(k)['host_seconds']) for k in ['FREEZE','RESUME']]
def events_in(lo,hi,k):return [r for r in rows if r['event']==k and lo<=float(r['host_seconds'])<hi]
codes={int(r['applied_code']) for r in events_in(freeze,resume,'MEASURE')}
summary=dict(frozen_s=resume-freeze,held_code=event('FREEZE')['applied_code'],resumed_code=event('RESUME')['applied_code'],frozen_observed_codes=sorted(codes),frozen_requests=len(events_in(freeze,resume,'REQUEST')),frozen_acks=len(events_in(freeze,resume,'ACK')),span_s=float(np.ptp(t)),max_gap_s=float(np.diff(t).max()),windows={})
fig,axs=plt.subplots(3,1,figsize=(9,8),layout='constrained')
shown=t<float(event('COMPLETE')['host_seconds'])-1
axs[0].plot(t[shown],y[shown]/1000,lw=.7);axs[0].axvspan(freeze,resume,color='#f6d391',alpha=.55);axs[0].set(xlabel='Controller elapsed time (s, approximate)',ylabel='D relative to C (ns)',title='125 MHz DAC_B with steering paused for one minute')
for label,lo in [('Steering',freeze-55),('Frozen',freeze+5),('Resumed',resume+20)]:
 q=(t>=lo)&(t<lo+50)
 x=t[q];z=y[q];m,c=np.polyfit(x,z,1);z=z-(m*x+c)
 dt=np.median(np.diff(x));win=np.hanning(len(x));f=np.fft.rfftfreq(len(x),dt)
 psd=2*dt*abs(np.fft.rfft(z*win))**2/sum(win**2)
 band=(f>=.8)&(f<=1.3)
 peak=np.flatnonzero(band)[np.argmax(psd[band])]
 summary['windows'][label]=dict(start_s=lo,n=len(x),slope_ps_s=m,detrended_rms_ps=np.std(z),band_rms_ps=np.sqrt(sum(psd[band])*(f[1]-f[0])),band_peak_hz=f[peak],writes=len(events_in(lo,lo+50,'ACK')),locked_windows=sum(r['state']=='LOCKED_COHERENT' for r in events_in(lo,lo+50,'MEASURE')))
 axs[1].plot(x-x[0],z,lw=.9,label=label);axs[2].plot(f,psd,lw=1,label=label)
axs[1].set(xlim=(0,5),xlabel='Time within each analysis window (s)',ylabel='Detrended timing (ps)')
axs[2].axvspan(.8,1.3,color='gray',alpha=.1);axs[2].set(xlim=(0,3),xlabel='Frequency (Hz)',ylabel='Timing PSD (ps²/Hz)')
for ax in axs:ax.grid(alpha=.18)
axs[1].legend();axs[2].legend()
fig.savefig('freeze-comparison.png',dpi=150)
Path('results.json').write_text(json.dumps(summary,indent=2));print(json.dumps(summary,indent=2))
