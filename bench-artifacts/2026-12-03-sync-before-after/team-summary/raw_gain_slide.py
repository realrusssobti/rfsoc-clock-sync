from pathlib import Path
import re,json
r=Path('/Users/rsobti/Documents/rfsoc-tools/captures/bringup');p=Path('/Users/rsobti/Documents/rfsoc-tools/team-summary/rfsoc-sync-summary-with-gain.html');s=p.read_text()
def chart(folder):
 rows=json.loads((r/folder/'heldout.json').read_text());t0=rows[0]['time_s'];x=lambda t:58+t/8*490;y=lambda v:108-(v+15)/20*90
 o='<svg class="gain" viewBox="0 0 570 135">'
 for v in [-15,-10,-5,0,5]:o+=f'<line x1="58" x2="548" y1="{y(v)}" y2="{y(v)}" stroke="#dae3ed"/><text x="50" y="{y(v)+4}" text-anchor="end">{v} dB</text>'
 for t in [0,2,4,6,8]:o+=f'<text x="{x(t)}" y="130" text-anchor="middle">{t} s</text>'
 for key,col in [('raw_gain_db','#d05b31'),('initial_phase_only_gain_db','#22a875'),('gain_over_better_db','#285ac7')]:
  d=' '.join(('M' if i==0 else 'L')+f"{x(z['time_s']-t0):.2f},{y(z[key]):.2f}" for i,z in enumerate(rows));o+=f'<path d="{d}" fill="none" stroke="{col}" stroke-width="1.5"/>'
 return o+'</svg>'
i=iter(['before-combining-comparison','after-combining-comparison']);s=re.sub(r'<svg class="gain".*?</svg>',lambda m:chart(next(i)),s)
s=s.replace('Restoring sync stabilizes cross-board RF phase','Clock sync enables combining without phase tracking').replace('Pilot-tracked combining gain vs. better receiver','Combining gain vs. better receiver — same dB scale')
s=s.replace('Raw phase after delay alignment; initial phase removed only. Separate vertical scales (degrees).','<span style="color:#d05b31">━ Raw: no phase correction</span> &nbsp; <span style="color:#22a875">━ One initial phase calibration</span> &nbsp; <span style="color:#285ac7">━ Continuous pilot tracking</span>')
s=s.replace('After sync: 16.2° peak-to-peak variation · 3.6° standard deviation','Without tracking: sync-down cancels to −13 dB; sync-restored stays above +2.2 dB')
s=s.replace('Median gain: 2.4 dB before → 3.2 dB after (≈3 dB); after coherence ≥0.9988, phase error ≤1.83°','Median raw gain: −0.44 → +2.79 dB. After sync: initial-phase-only +3.20 dB ≈ pilot-tracked +3.21 dB.')
s=s.replace('32.77 s continuous I/Q per board at 5 MS/s; 8 s pilot. Before condition reflects operator-reported sync outage.','All modes use pilot-derived sample-delay alignment and amplitude/noise weighting. Phase plots: initial phase removed; separate scales.')
s=s.replace('Gain uses measured TX-off noise; baseline sensitivity: before 1.78–2.81 dB, after 3.11–3.36 dB (not confidence intervals).','32.77 s I/Q per board at 5 MS/s; 8 s pilot. Gain uses measured TX-off noise; ≈3 dB precision, not evidence of super-ideal gain.')
s=s.replace('Short-run result; long-term stability and repeatability after restart unverified. Bench data: 3 Dec 2026.','Sync outage is operator-reported. No MTS rerun. Long-term/restart stability unverified. Bench data: 3 Dec 2026.')
s=s.replace('font-size:35px','font-size:33px').replace('.takeaway{font-size:22px','.takeaway{font-size:21px')
p.with_name('rfsoc-sync-raw-vs-pilot.html').write_text(s)
