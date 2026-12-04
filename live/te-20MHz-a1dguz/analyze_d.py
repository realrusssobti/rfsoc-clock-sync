import numpy as np
import matplotlib.pyplot as plt
a=np.loadtxt('D-full.csv',delimiter=',')
t=a[:,0]-a[0,0]
y=a[:,1]*1e12
m,c=np.polyfit(t,y,1)
z=y-(m*t+c)
f=np.fft.rfftfreq(len(z),np.median(np.diff(t)))
p=abs(np.fft.rfft(z*np.hanning(len(z))))**2
peak=np.argmax(p[1:])+1
print('slope ps/s',m,'rms ps',np.std(z),'range',np.min(z),np.max(z),'percentiles',np.percentile(z,[2.5,97.5]),'peak Hz',f[peak],'1Hz band fraction',p[(f>=.8)&(f<=1.3)].sum()/p[1:].sum())
a2=np.loadtxt('C-full.csv',delimiter=',');assert np.array_equal(a[:,0],a2[:,0]); w=a2[:,1]*1e12;w-=np.polyval(np.polyfit(t,w,1),t);print('corr',np.corrcoef(z,w)[0,1])
fig,ax=plt.subplots(figsize=(9,3.8),layout='constrained')
ax.plot(t,z,lw=.8,color='#145e72');ax.axhline(0,lw=.5,color='gray')
ax.set(xlabel='Elapsed time (s)',ylabel='D timing residual (ps)',title='DAC_B at 20 MHz relative to Sentinel · linear drift removed')
ax.grid(alpha=.18);fig.savefig('D-alone.png',dpi=160)
