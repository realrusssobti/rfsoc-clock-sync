import numpy as np
import matplotlib.pyplot as plt
c,d=[np.loadtxt(k+'-full.csv',delimiter=',') for k in 'CD']
t=c[:,0]-c[0,0]
v=(c[:,1]-d[:,1])*1e12
j=np.argmax(abs(np.diff(v)))+1
# Restore only the observed integer number of 20 MHz periods, then use one global trend.
period_ps=50000
cycles=round((v[j]-v[j-1])/period_ps)
w=v.copy()
w[j:]-=cycles*period_ps
r=w-np.polyval(np.polyfit(t,w,1),t)
print(cycles,r.std(),np.ptp(w))
fig,ax=plt.subplots(2,1,sharex=True,figsize=(9,5),layout='constrained')
ax[0].plot(t,(v-v[0])/1e6);ax[0].set_ylabel('Raw C − D change (µs)')
ax[1].plot(t,r,lw=.55);ax[1].set_ylabel('Residual (ps)');ax[1].set_xlabel('Elapsed time (s)')
ax[1].set_title(f'After accounting for the {abs(cycles):,}-period step and removing one linear trend',loc='left',fontsize=10)
for a in ax:a.axvline(t[j],color='darkred',ls=':',lw=1);a.grid(alpha=.2)
fig.savefig('split-clock.png',dpi=150)
