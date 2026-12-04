import numpy as np
import matplotlib.pyplot as plt
fig,axes=plt.subplots(2,1,sharex=True,sharey=True,figsize=(8,5),layout='constrained')
for ax,v in zip(axes,(.76,.95)):
    a=np.loadtxt(f'{v}.csv',delimiter=',')
    p=np.loadtxt(f'{v}-prefix.csv',delimiter=',')
    assert np.array_equal(p,a[:len(p)]) and np.isfinite(a).all() and np.all(np.diff(a[:,0])>0)
    t=a[:,0]-a[0,0]
    y=a[:,1]*1e12
    r=y-np.polyval(np.polyfit(t,y,1),t)
    print(v,len(y),t[-1],np.std(r),np.std(y),np.ptp(y),np.max(abs(np.diff(y))),np.diff(t).max())
    ax.plot(t,r,lw=.7)
    ax.set_title(f'{v:.2f} V   ·   {np.std(r):.1f} ps RMS',loc='left')
    ax.grid(alpha=.2)
axes[-1].set_xlabel('Time (s)')
fig.supylabel('Detrended C − D (ps)')
fig.savefig('comparison.png',dpi=150)
