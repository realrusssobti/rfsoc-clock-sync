import numpy as np
import matplotlib.pyplot as plt
a=np.loadtxt('D.csv',delimiter=',')
p=np.loadtxt('prefix.csv',delimiter=',')
assert np.array_equal(a[:len(p)],p) and np.isfinite(a).all() and np.all(np.diff(a[:,0])>0)
t=a[:,0]-a[0,0]
v=a[:,1]*1e12
fit=np.polyval(np.polyfit(t,v,1),t)
print(len(t),t[-1],np.diff(t).max(),np.std(v-fit),np.std(v),np.ptp(v),np.max(abs(np.diff(v))),fit[-1]-fit[0])
fig,ax=plt.subplots(figsize=(8,3.2),layout='constrained')
ax.plot(t,v-v.mean(),lw=.75)
ax.set(xlabel='Elapsed time (s)',ylabel='D − C about mean (ps)',title='Split master clock · 20 MHz differential TIE')
ax.grid(alpha=.2)
fig.savefig('diff.png',dpi=160)
