import csv,json,re
from pathlib import Path
import numpy as np
import matplotlib.pyplot as plt
a=np.loadtxt('D-full.csv',delimiter=',')
t=a[:,0]-a[0,0];dt=np.median(np.diff(t));y=a[:,1]*1e12
y-=np.polyval(np.polyfit(t,y,1),t)
rows=list(csv.DictReader(open('feedback.csv')))
epoch=float(re.search(r'unix_epoch_s=([0-9.]+)',rows[0]['detail']).group(1))
acks=[r for r in rows if r['event']=='ACK']
times=np.array([float(r['host_seconds']) for r in acks])+epoch-a[0,0]
codes=np.array([int(r['applied_code']) for r in acks]);steps=np.diff(codes,prepend=codes[0])
def spectrum(z):
 w=np.hanning(len(z));p=abs(np.fft.rfft(w*(z-z.mean())))**2
 return np.fft.rfftfreq(len(z),dt),p
f,p=spectrum(y)
idx=np.argmax(p[1:])+1
cross=np.correlate(y,y,'full')[len(y)-1:]; cross/=cross[0]
def cor(x,z):return np.corrcoef(x,z)[0,1]
def correlate(shift):
 edges=np.r_[t-dt/2,t[-1]+dt/2]+shift
 n=np.histogram(times,edges)[0]
 signed=np.histogram(times,edges,weights=steps)[0]
 mag=np.histogram(times,edges,weights=abs(steps))[0]
 extreme=abs(y)>=np.percentile(abs(y),95)
 return [cor(y,signed),cor(abs(y),mag),n[extreme].mean(),n[~extreme].mean()]
# Interior range of logger supports all offsets; sweep also covers observed clocks offset.
shifts=np.arange(-8,8.001,dt)
res=np.array([correlate(s) for s in shifts])
print('dominant Hz, period, 3-bin power fraction',f[idx],1/f[idx],sum(p[idx-1:idx+2])/sum(p[1:]))
print('peaks',[(round(f[i],3),round(p[i]/sum(p[1:]),3)) for i in np.argsort(p[1:])[-8:]+1])
print('acf',[(i,round(cross[i],3)) for i in range(1,16)])
sel=(times>=0)&(times<=t[-1]);print('ack rate, gaps ms p10/50/90',sel.sum()/t[-1],np.percentile(np.diff(times[sel])*1000,[10,50,90]))
print('nominal',correlate(0),'offset -6',correlate(-6),'sweep max abs',abs(res[:,:2]).max(axis=0))
fig,axes=plt.subplots(2,1,figsize=(9,5.5),layout='constrained')
axes[0].plot(t,y,lw=1);axes[0].set(xlim=(10,13),ylabel='Detrended TIE (ps)',xlabel='Sentinel elapsed time (s)')
axes[1].plot(f,p/p.sum());axes[1].set(xlabel='Frequency in recorded timing trace (Hz)',ylabel='Fraction of spectral power per bin')
for ax in axes:ax.grid(alpha=.2)
fig.savefig('spike-spectrum.png',dpi=150)
