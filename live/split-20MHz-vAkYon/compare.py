from pathlib import Path
import json
import matplotlib.pyplot as plt
import numpy as np

fig, axes = plt.subplots(2, 1, sharex=True, sharey=True, figsize=(9,5), layout='constrained')
results = {}
for ax, folder, label in zip(axes, [Path('../dual-20MHz-tjCt7g'),Path('.')], ['Slave via DAC_B','Master via splitter']):
    channels = []
    for ch in 'CD':
        data = np.loadtxt(folder / f'{ch}-full.csv', delimiter=',')
        assert np.isfinite(data).all() and np.all(np.diff(data[:,0])>0)
        if folder == Path('.'):
            parts = [np.loadtxt(f, delimiter=',',ndmin=2) for f in sorted(folder.glob(f'{ch}-[0-9][0-9].csv')) if f.stat().st_size>60]
            prefix = np.concatenate(parts)
            assert np.array_equal(prefix,data[:len(prefix)])
        channels.append(data)
    c,d = channels
    assert np.array_equal(c[:,0],d[:,0])
    t = c[:,0]-c[0,0]
    v = (c[:,1]-d[:,1])*1e12
    slope,offset=np.polyfit(t,v,1)
    residual=v-(slope*t+offset)
    results[label]=dict(samples=len(t),span_s=t[-1],max_gap_s=np.diff(t).max(),rms_ps=residual.std(),centered_rms_ps=v.std(),peak_to_peak_ps=np.ptp(v),slope_ps_s=slope)
    ax.plot(t,residual,lw=.55,color='#176683' if folder==Path('.') else '#836049')
    ax.set_title(f'{label}   ·   {residual.std():.1f} ps RMS',loc='left')
    ax.grid(alpha=.2)
axes[-1].set_xlabel('Elapsed time (s)')
fig.supylabel('Detrended C − D (ps)')
fig.savefig('comparison.png',dpi=150)
Path('comparison.json').write_text(json.dumps(results,indent=2))
print(json.dumps(results,indent=2))
