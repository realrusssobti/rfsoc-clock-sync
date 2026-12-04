from pathlib import Path
import sys
repo=Path('/Users/rsobti/Documents/academic/wcsng/rfsoc-clock-sync')
s=(repo/'streaming/bench/analyze_burst.py').read_text()
s=s.replace("        ref = aa[start:start+count]", "        if k == 0: fixed_phase = model['phase_rad_at_training_start']+(training+guard)*model['phase_rad_per_sample']\n        ref = aa[start:start+count]")
pos="        aligned[k*count:(k+1)*count] = target"
extra='''        for label, angle in [('raw',0.0),('initial_phase_only',fixed_phase)]:
            untracked=(bb[start:start+count]-complex(*model['target_dc']))/ratio*np.exp(-1j*angle)
            mixed=weight_a*ref+(1-weight_a)*untracked
            ncu=weight_a**2*measured_na+(1-weight_a)**2*measured_nb/ratio**2+2*weight_a*(1-weight_a)*float(np.mean(noise_products*np.exp(-1j*angle)).real)/ratio
            snru=(float(np.mean(abs(mixed)**2))-ncu)/ncu
            rows[-1][label+'_gain_db']=float(10*np.log10(max(snru,1e-12)/max(snra,snrb)))
'''
s=s.replace(pos,extra+pos)
exec(compile(s,str(repo/'streaming/bench/analyze_burst.py'),'exec'))
