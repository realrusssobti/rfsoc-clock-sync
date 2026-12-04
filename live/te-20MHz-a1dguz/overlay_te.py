import numpy as np
import matplotlib.pyplot as plt

c,d=[np.loadtxt(f'{ch}-full.csv',delimiter=',') for ch in 'CD']
assert np.array_equal(c[:,0],d[:,0])
t=c[:,0]-c[0,0]
def residual(values):
    ps=values*1e12
    return ps-np.polyval(np.polyfit(t,ps,1),t)
x,y=map(residual,(c[:,1],d[:,1]))
ix=np.argmax(np.abs(y))
print('C rms, min, max, p2.5/p97.5',x.std(),x.min(),x.max(),np.percentile(x,[2.5,97.5]))
print('D biggest, time/C/D',t[ix],x[ix],y[ix])
for sign in (1,-1):
    a,b=sign*x,sign*y
    large=b>=np.percentile(b,95)
    print(sign,'D top 5%, C same sign, C top 10%',large.sum(),(large&(a>0)).sum(),(large&(a>=np.percentile(a,90))).sum())
print('r, diff rms',np.corrcoef(x,y)[0,1],(y-x).std())
fig,axes=plt.subplots(2,1,figsize=(10,6),layout='constrained')
for ax in axes:
    ax.plot(t,x,color='#00719c',lw=1.2,label='C · master 20 MHz')
    ax.plot(t,y,color='#c25a1e',lw=.95,alpha=.82,label='D · DAC_B 20 MHz')
    ax.axhline(0,color='gray',lw=.5)
    ax.set_ylabel('Timing residual (ps)')
    ax.grid(alpha=.18)
axes[0].set(xlim=(0,t[-1]),title='C and D after removing each channel’s linear drift')
axes[0].legend(ncol=2)
lo=max(0,min(t[ix]-1.5,t[-1]-3))
axes[0].axvspan(lo,lo+3,color='gray',alpha=.14)
axes[1].set(xlim=(lo,lo+3),xlabel='Elapsed time (s)',title='Three seconds around D’s largest excursion')
fig.savefig('C-D-detrended-overlay.png',dpi=160)
