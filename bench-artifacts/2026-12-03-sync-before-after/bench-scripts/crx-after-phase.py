from pathlib import Path
import json,math,numpy as np
from coherent_rx.calibration import interpolate
r=Path('/Users/rsobti/Documents/rfsoc-tools/captures/bringup/after-sync-analysis-1')
a=np.load(r/'left.npy',mmap_mode='r');b=np.load(r/'right.npy',mmap_mode='r');cal=json.loads((r/'calibration.json').read_text());rows=json.loads((r/'heldout.json').read_text());delay=cal['target_minus_reference_samples'];fs=5e6
ph=[]
for row in rows:
 s=row['reference_start'];n=10000;bs=math.floor(s+delay)-64
 x=np.asarray(a[s:s+n],complex);y=interpolate(b[bs:bs+n+130],s+delay-bs,n)
 x-=x.mean();y-=y.mean();ph.append(np.angle(np.vdot(x,y)))
t=np.array([x['time_s']-rows[0]['time_s'] for x in rows]);phase=np.unwrap(ph);phase-=phase[0];deg=np.rad2deg(phase);freq=np.array([x['frequency_offset_hz'] for x in rows]);fixed=deg-360*freq[0]*t
stats={'median_relative_cfo_hz':float(np.median(freq)),'cfo_range_hz':[float(freq.min()),float(freq.max())],'phase_turns_over_run':float(deg[-1]/360),'duration_s':float(t[-1]),'initial_cfo_hz':float(freq[0]),'fixed_initial_cfo_max_unwrapped_residual_deg':float(abs(fixed).max()),'fixed_initial_cfo_final_residual_deg':float(fixed[-1])}
print(json.dumps(stats,indent=2));(r/'phase-lock-assessment.json').write_text(json.dumps(stats,indent=2)+'\n')
data=json.dumps({'t':t.tolist(),'raw':deg.tolist(),'fixed':fixed.tolist()})
html='''<html><head><style>body{margin:0;color:var(--foreground);font-family:var(--font-sans)}svg{width:100%;height:220px}text{fill:var(--muted-foreground);font-size:11px}p{font-size:12px;color:var(--muted-foreground)}h3{font-size:14px}</style></head><body><h3>Measured cross-board phase drift after delay alignment</h3><svg id="a" viewBox="0 0 700 220"></svg><h3>Residual after one initial phase/frequency calibration</h3><svg id="b" viewBox="0 0 700 220"></svg><p>Unwrapped phase sampled from 2 ms pilot windows, every 19.8 ms. Second plot removes the first 20 ms training frequency estimate and initial phase; no ongoing tracking.</p><script>const d=DATA;function plot(id,key){const s=document.getElementById(id),v=d[key],lo=Math.min(0,...v),hi=Math.max(...v),x=t=>62+t/d.t.at(-1)*620,y=v=>180-(v-lo)/(hi-lo)*160;let a='';for(let i=0;i<5;i++){let v=lo+(hi-lo)*i/4;a+=`<line x1="62" x2="682" y1="${y(v)}" y2="${y(v)}" stroke="var(--border)"/><text x="55" y="${y(v)+4}" text-anchor="end">${v.toFixed(0)}°</text>`;}for(let t=0;t<=8;t+=2)a+=`<text x="${x(t)}" y="205" text-anchor="middle">${t} s</text>`;a+=`<path d="${v.map((v,i)=>(i?'L':'M')+x(d.t[i])+','+y(v)).join(' ')}" fill="none" stroke="var(--chart-1)" stroke-width="2"/>`;s.innerHTML=a;}plot('a','raw');plot('b','fixed');</script></body></html>'''.replace('DATA',data)
(r/'phase-lock-report.html').write_text(html)
