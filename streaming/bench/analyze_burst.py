#!/usr/bin/env python3
"""Validate two CRX recordings of one TX burst and measure held-out combining.

Run with PYTHONPATH=streaming/host. Requires NumPy/SciPy. A unique ON interval,
with OFF data on both sides in both epochs, resolves periodic-pilot ambiguity.
Raw recordings remain untouched. Output directory must not already exist.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import numpy as np
from scipy import signal
from coherent_rx.protocol import END, HEADER, Validator, StreamError, iter_frames, read_manifest
from coherent_rx.calibration import estimate, interpolate
from coherent_rx.tracking import fit_phase_predictor, apply_phase_predictor


def extract(path, output, channel):
    with path.open('rb') as stream:
        manifest, raw = read_manifest(stream)
        ids = [i for i in range(32) if manifest['channel_mask'] & (1 << i)]
        selected = ids.index(channel)
        frame_samples = manifest['samples_per_frame']
        frame_bytes = HEADER.size + frame_samples * len(ids) * 4
        remaining = path.stat().st_size - len(raw) - HEADER.size
        if remaining <= 0 or remaining % frame_bytes:
            raise StreamError('recording length does not contain whole frames and END')
        samples = remaining // frame_bytes * frame_samples
        data = np.lib.format.open_memmap(output, mode='w+', dtype=np.complex64, shape=(samples,))
        validator = Validator(manifest); digest = hashlib.sha256(raw); power = []
        peak_component = 0
        for frame, header, payload in iter_frames(stream, validator):
            digest.update(header); digest.update(payload)
            if frame.flags & END: continue
            iq = np.frombuffer(payload, dtype='<i2').reshape(-1, len(ids), 2)[:, selected]
            z = iq[:, 0].astype(np.float32) + 1j*iq[:, 1]
            data[frame.first_sample:frame.first_sample+frame.sample_count] = z
            power.append(float(np.var(z)))
            peak_component = max(peak_component, int(abs(iq.astype(np.int32)).max()))
        if stream.read(1) or validator.test_pattern or validator.samples != samples:
            raise StreamError('not a complete RF recording')
        data.flush()
    power = np.asarray(power)
    low, high = np.percentile(power, [10, 90])
    if high < 10*low: raise StreamError('burst contrast too low for unambiguous edges')
    active = np.flatnonzero(power > (low+high)/2)
    runs = np.split(active, np.flatnonzero(np.diff(active) != 1)+1)
    main = max(runs, key=len)
    # LO enable can produce a short transient before cyclic DMA starts. Retain
    # its location, but require one dominant data burst and no other long burst.
    if len(main) < 100 or any(len(r) > 60 for r in runs if r is not main):
        raise StreamError('expected one dominant TX burst; multiple long ON regions found')
    edges = [int(main[0]*frame_samples), int((main[-1]+1)*frame_samples)]
    np.save(output.with_suffix('.power.npy'), power)
    return data, manifest, dict(sha256=digest.hexdigest(), samples=samples,
                              peak_component=peak_component, burst_edges=edges,
                              activity_regions=[[int(r[0]*frame_samples),int((r[-1]+1)*frame_samples)] for r in runs])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('left', type=Path); p.add_argument('right', type=Path)
    p.add_argument('output', type=Path); p.add_argument('--channel', type=int, default=1)
    args = p.parse_args(); args.output.mkdir(parents=True, exist_ok=False)
    a, ma, ia = extract(args.left, args.output/'left.npy', args.channel)
    b, mb, ib = extract(args.right, args.output/'right.npy', args.channel)
    fs = ma['sample_rate_num']/ma['sample_rate_den']
    if fs != mb['sample_rate_num']/mb['sample_rate_den']: raise StreamError('sample rates differ')
    ea, eb = ia['burst_edges'], ib['burst_edges']
    if abs((eb[0]-ea[0])-(eb[1]-ea[1])) > 8192:
        raise StreamError('ON/OFF edge offsets disagree')
    sa, sb = ea[0]+100000, eb[0]+100000
    taps = signal.firwin(129, 500000, fs=fs, window=('kaiser', 8.6))
    ca = signal.oaconvolve(a[sa-128:sa+65536+128], taps, mode='same')[128:-128]
    cb = signal.oaconvolve(b[sb-128:sb+65536+128], taps, mode='same')[128:-128]
    cal = estimate(ca, cb, fs, 8192, sa, sb)
    cal['epoch_disambiguation'] = dict(reference_edges=ea, target_edges=eb,
                                      method='single common TX burst, both edges agree')
    (args.output/'calibration.json').write_text(json.dumps(cal, indent=2)+'\n')
    delay = cal['target_minus_reference_samples']
    # Extract one shared interval including 0.5 s mute margin on either side.
    lo, hi = ea[0]-int(.5*fs), ea[1]+int(.5*fs)
    bs = math.floor(lo+delay)-64
    if lo < 0 or hi > len(a) or bs < 0 or bs+hi-lo+130 > len(b):
        raise StreamError('insufficient shared pre/post mute interval')
    aa = np.asarray(a[lo:hi], complex)
    bb = interpolate(b[bs:bs+hi-lo+130], lo+delay-bs, hi-lo)
    taps = signal.firwin(129, 500000, fs=fs, window=('kaiser', 8.6))
    aa = signal.oaconvolve(aa, taps, mode='same')
    bb = signal.oaconvolve(bb, taps, mode='same')
    on, off = ea[0]-lo, ea[1]-lo
    # Exclude edge transients; noise weights use only the pre-burst interval.
    pre = slice(int(.02*fs), int(.2*fs)); post = slice(off+int(.1*fs), off+int(.3*fs))
    na, nb = float(np.var(aa[pre])), float(np.var(bb[pre]))
    nap, nbp = float(np.var(aa[post])), float(np.var(bb[post]))
    if max(abs(10*np.log10(nap/na)), abs(10*np.log10(nbp/nb))) > 1:
        raise StreamError('pre/post noise changed by more than 1 dB')
    training, guard, count = 100000, 128, 99000
    rows = []; failures = []
    # Average several disjoint OFF blocks, not one short noise realization.
    # Keep per-block spread: shared interference can make noise covariance vary.
    off_a = np.concatenate((aa[pre], aa[post])); off_b = np.concatenate((bb[pre], bb[post]))
    off_blocks = len(off_a)//count
    off_a = off_a[:off_blocks*count].reshape(off_blocks,count)
    off_b = off_b[:off_blocks*count].reshape(off_blocks,count)
    off_a = off_a-off_a.mean(axis=1,keepdims=True)
    off_b = off_b-off_b.mean(axis=1,keepdims=True)
    noise_pa = np.mean(abs(off_a)**2,axis=1)
    noise_pb = np.mean(abs(off_b)**2,axis=1)
    noise_products = off_a.conj()*off_b
    measured_na, measured_nb = float(noise_pa.mean()),float(noise_pb.mean())
    first = on+10000+training+guard
    last = off-10000-count
    aligned = np.lib.format.open_memmap(args.output/'tracked-right.npy', mode='w+',
                                        dtype=np.complex64, shape=(max(0,(last-first)//count+1)*count,))
    combined_output = np.lib.format.open_memmap(args.output/'combined.npy', mode='w+', dtype=np.complex64, shape=aligned.shape)
    for k, start in enumerate(range(first, last+1, count)):
        ts = start-guard-training
        try:
            model = fit_phase_predictor(aa[ts:ts+training], bb[ts:ts+training], fs)
            target = apply_phase_predictor(bb[start:start+count], model, training+guard)
        except StreamError as error:
            failures.append(dict(start=lo+start, error=str(error))); aligned[k*count:(k+1)*count] = np.nan
            combined_output[k*count:(k+1)*count] = np.nan
            continue
        ref = aa[start:start+count]-complex(*model['reference_dc'])
        ratio = model['amplitude_ratio']; cross = np.vdot(ref, target)
        pa, pb = float(np.mean(abs(ref)**2)), float(np.mean(abs(target)**2))
        coherence = float(abs(cross)/math.sqrt(np.vdot(ref,ref).real*np.vdot(target,target).real))
        phase_error = float(np.angle(cross)*180/np.pi)
        weight_a = (nb/ratio**2)/(na+nb/ratio**2)
        combined = weight_a*ref+(1-weight_a)*target
        # Same phase operation, interpolation, filter and weights for mute data.
        phase = model['phase_rad_at_training_start']+(training+guard+np.arange(count))*model['phase_rad_per_sample']
        noise_cross = np.mean(noise_products*np.exp(-1j*phase)[None,:],axis=1)/ratio
        nc_blocks = weight_a**2*noise_pa+(1-weight_a)**2*noise_pb/ratio**2+2*weight_a*(1-weight_a)*noise_cross.real
        nc = float(nc_blocks.mean())
        pc = float(np.mean(abs(combined)**2))
        snra, snrb = (pa-measured_na)/measured_na, (pb-measured_nb/ratio**2)/(measured_nb/ratio**2)
        snrc = (pc-nc)/nc
        gains_by_baseline = 10*np.log10(((pc-nc_blocks)/nc_blocks)/max(snra,snrb))
        rows.append(dict(reference_start=lo+start, time_s=(lo+start)/fs,
                         coherence=coherence, phase_error_deg=phase_error,
                         frequency_offset_hz=model['frequency_offset_hz'], amplitude_ratio=ratio,
                         weight_left=weight_a, snr_left_db=float(10*np.log10(snra)),
                         snr_right_db=float(10*np.log10(snrb)), snr_combined_db=float(10*np.log10(snrc)),
                         gain_over_better_db=float(10*np.log10(snrc/max(snra,snrb))),
                         gain_baseline_min_db=float(gains_by_baseline.min()),
                         gain_baseline_max_db=float(gains_by_baseline.max())))
        aligned[k*count:(k+1)*count] = target
        combined_output[k*count:(k+1)*count] = combined
    aligned.flush(); combined_output.flush()
    if not rows: raise StreamError('no valid held-out blocks')
    summary = dict(left=ia, right=ib, sample_rate_hz=fs, channel=args.channel,
                   passband_filter=dict(type='129-tap Kaiser FIR', cutoff_hz=500000,
                                        equivalent_noise_bandwidth_hz=float(fs*np.sum(taps*taps))),
                   training_samples=training, guard_samples=guard, heldout_block_samples=count,
                   corrected_reference_start=lo+first, corrected_samples=len(aligned),
                   blocks=len(rows), failures=failures, noise_pre=[na,nb], noise_post=[nap,nbp],
                   noise_baseline_blocks=off_blocks,
                   median_gain_baseline_range_db=[float(np.median([r['gain_baseline_min_db'] for r in rows])),float(np.median([r['gain_baseline_max_db'] for r in rows]))],
                   min_coherence=min(r['coherence'] for r in rows),
                   max_abs_phase_error_deg=max(abs(r['phase_error_deg']) for r in rows),
                   median_gain_over_better_db=float(np.median([r['gain_over_better_db'] for r in rows])),
                   min_gain_over_better_db=min(r['gain_over_better_db'] for r in rows),
                   limitation='Pilot-aided causal phase prediction; not fixed hardware phase lock. SNR uses same-epoch TX-off noise baseline.')
    (args.output/'heldout.json').write_text(json.dumps(rows,indent=2)+'\n')
    (args.output/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    print(json.dumps(summary,indent=2),flush=True)

if __name__ == '__main__': main()
