import json
from pathlib import Path
import numpy as np
import matplotlib.pyplot as plt
a=np.loadtxt('D-full.csv',delimiter=',')
t=a[:,0]-a[0,0]
m=json.loads(Path('metrics.json').read_text())['feedback']
q=(t>=m['start_s'])&(t<=m['end_s'])
x=t[q]; y=a[q,1]*1e12; y-=y.mean()
print(len(y),x[0],x[-1],np.std(y),np.min(y),np.max(y),np.ptp(y),np.percentile(y,[2.5,97.5]))
fig,ax=plt.subplots(figsize=(9,4),layout='constrained')
ax.plot(x,y,lw=.8,color='#135975')
ax.axhline(0,color='gray',lw=.6)
ax.set(xlabel='Time since first Sentinel sample (s)',ylabel='Timing relative to interval mean (ps)',title='RFSoC DAC_B relative to master during steady wireless feedback')
ax.secondary_yaxis('right',functions=(lambda ps:ps*.36,lambda deg:deg/.36)).set_ylabel('Equivalent phase at 1 GHz (°)')
ax.grid(alpha=.18)
fig.savefig('locked-zoom.png',dpi=160)
