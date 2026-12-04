import json
from pathlib import Path
r=Path('/Users/rsobti/Documents/rfsoc-tools/captures/bringup');p=Path('/Users/rsobti/Documents/rfsoc-tools/team-summary/rfsoc-sync-summary.html');s=p.read_text()
def gain(folder,color):
 rows=json.loads((r/folder/'heldout.json').read_text());t0=rows[0]['time_s'];x=lambda t:58+t/8*490;y=lambda v:108-(v-1.5)/2.5*90
 o='<p class="gainlabel">Pilot-tracked combining gain vs. better receiver</p><svg class="gain" viewBox="0 0 570 135">'
 for v in [2,3,4]:o+=f'<line x1="58" x2="548" y1="{y(v)}" y2="{y(v)}" stroke="#dae3ed"/><text x="50" y="{y(v)+4}" text-anchor="end">{v} dB</text>'
 for t in [0,2,4,6,8]:o+=f'<text x="{x(t)}" y="130" text-anchor="middle">{t} s</text>'
 d=' '.join(('M' if i==0 else 'L')+f"{x(row['time_s']-t0):.2f},{y(row['gain_over_better_db']):.2f}" for i,row in enumerate(rows))
 return o+f'<path d="{d}" stroke="{color}" stroke-width="2" fill="none"/></svg>'
s=s.replace('</svg></section>','</svg>'+gain('stopfix-analysis-1','#ba542c')+'</section>',1)
pos=s.index('AFTER — SYNC RESTORED');a=s[:pos];b=s[pos:].replace('</svg></section>','</svg>'+gain('after-sync-analysis-1','#087d78')+'</section>',1);s=a+b
s=s.replace('padding:32px 48px','padding:26px 48px').replace('font-size:38px','font-size:35px').replace('margin-top:32px','margin-top:22px').replace('margin:12px 0','margin:8px 0').replace('height:230px','height:172px').replace('font-size:31px','font-size:28px').replace('margin-top:30px','margin-top:15px').replace('font-size:26px','font-size:22px').replace('margin-top:16px','margin-top:10px').replace('margin-top:25px','margin-top:13px').replace('font-size:15px','font-size:13px')
s=s.replace('</style>','.gainlabel{font-size:15px;font-weight:bold;margin:8px 0 0}.gain{height:130px}.note{font-size:14px}.tracked{font-size:18px}</style>')
s=s.replace('Pilot-tracked: coherence ≥0.9988 · phase error ≤1.83° · approximately 3 dB combining gain','Median gain: 2.4 dB before → 3.2 dB after (≈3 dB); after coherence ≥0.9988, phase error ≤1.83°')
s=s.replace('Short-run result; long-term stability and repeatable phase after restart remain unverified. Bench data: 3 Dec 2026.','Gain uses measured TX-off noise; baseline sensitivity: before 1.78–2.81 dB, after 3.11–3.36 dB (not confidence intervals).<br>Short-run result; long-term stability and repeatability after restart unverified. Bench data: 3 Dec 2026.')
p= p.with_name('rfsoc-sync-summary-with-gain.html');p.write_text(s)
