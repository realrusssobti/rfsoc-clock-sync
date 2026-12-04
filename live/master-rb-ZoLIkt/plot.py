import numpy as np,json
import matplotlib.pyplot as plt
from pathlib import Path
a=np.loadtxt('C-full.csv',delimiter=',');t=a[:,0]-a[0,0]; y=(a[:,1]-a[0,1])*1e9
r=json.loads(Path('results.json').read_text())['windows']
fig,(ax,zoom)=plt.subplots(2,1,figsize=(9,6),layout='constrained')
ax.plot(t,y,lw=.8)
for v in r[1:]:
 ax.axvline(v['start_epoch']-a[0,0],ls=':',color='gray')
ax.set(title='Master 20 MHz clock relative to Sentinel internal Rb',ylabel='Change in TE (ns)',xlabel='Elapsed time (s)')
v=r[-1];q=(t>=v['start_epoch']-a[0,0]+5)&(t<=v['end_epoch']-a[0,0]);zoom.plot(t[q]-t[q][0],(y[q]-y[q].mean())*1e3,lw=.8)
zoom.set(title='Final verification with correction held',ylabel='TE about mean (ps)',xlabel='Time in fitted verification window (s)')
for axis in (ax,zoom):axis.grid(alpha=.2)
fig.savefig('discipline.png',dpi=150)
