"""Two-receiver phase interferometry with explicit calibration and ambiguity.

Input is delay-aligned, phase-UNCORRECTED complex I/Q. Freeze the index mapping
obtained from a known-position broadband calibration source; correlating and
phase-normalizing each unknown emitter would erase the quantity we measure.
With analytic I+jQ, cross = right * conj(left) and a source toward the right
has positive geometric phase: phi = 2*pi*f*d*sin(theta)/c. theta is measured
clockwise from forward broadside. ``phase_sign`` explicitly supports hardware
that conjugates this convention. Calibrate/check the sign with a known source.

Two antennas provide ambiguous far-field bearing rays, not range or 2-D
positions. A mixture of emitters in one selected band is not separable here.
Geometry reference (array phase and grating-lobe ambiguity):
https://www.analog.com/en/resources/analog-dialogue/articles/phased-array-antenna-patterns-part1.html
"""
from __future__ import annotations

import hashlib
import json
import math
import time

import numpy as np

C = 299792458.0
MIN_COHERENCE = 0.80
MAX_PHASE_SPREAD_DEG = 20.0
# Finite model floors prevent an exactly repeated synthetic/noiseless pilot
# from claiming infinite delay precision. Neither floor represents bench QA.
MIN_DELAY_SIGMA_S = 1e-10
MIN_SPECTRAL_PHASE_SIGMA_RAD = 1e-4
LIKELIHOOD_INTERPRETATION = (
    'Peak-normalized relative model evidence, not confidence or a posterior probability. '
    'Conditioned on entered calibration geometry; placement error, multipath and phase drift '
    'can bias it. Front/back mirrors remain indistinguishable.')


def _positive(value, name):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f'{name} must be finite and positive')
    return value


def _finite(value, name):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f'{name} must be finite')
    return value


def _wrap(value):
    return (value + math.pi) % (2 * math.pi) - math.pi


def _context_key(context):
    if not isinstance(context, dict) or not all(context.get(k) for k in ('left', 'right')):
        raise ValueError('context must identify left and right receiver epochs/configurations')
    # Include all identity fields supplied by the caller (node, epoch, config,
    # channel, sample rate). Never silently discard fields that could change.
    return hashlib.sha256(json.dumps(context, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def _pilot_spectrum(value):
    """Validate optional matched-code evidence; arbitrary RF spectra cannot rank aliases."""
    if not isinstance(value, dict) or value.get('schema_version') != 1 or value.get('method') != 'pilot_matched_cross_spectrum':
        raise ValueError('A supported matched-pilot cross-spectrum is required')
    names = ('rf_frequency_hz', 'phase_rad', 'coherence', 'phase_sigma_rad')
    result = {name: np.asarray(value[name], dtype=float) for name in names}
    frequency = result['rf_frequency_hz']
    if frequency.ndim != 1 or not 8 <= len(frequency) <= 4096:
        raise ValueError('Insufficient or excessive pilot spectral bins')
    if any(array.shape != frequency.shape or not np.isfinite(array).all() for array in result.values()):
        raise ValueError('Invalid pilot cross-spectrum arrays')
    if np.any(frequency <= 0) or np.any(np.diff(frequency) <= 0):
        raise ValueError('Pilot frequencies must be positive and strictly increasing')
    if np.any((result['coherence'] < 0) | (result['coherence'] > 1)) or np.any(result['phase_sigma_rad'] < 0):
        raise ValueError('Invalid pilot phase uncertainty or coherence')
    blocks = np.asarray(value['block_phase_rad'], dtype=float)
    count = value['independent_blocks']
    if (type(count) is not int or not 4 <= count <= 256 or
            blocks.shape != (count, len(frequency)) or not np.isfinite(blocks).all()):
        raise ValueError('At least four independent pilot phase blocks are required')
    result.update(block_phase_rad=blocks, independent_blocks=count,
                  block_duration_s=_positive(value['block_duration_s'], 'pilot block duration'))
    return result


def _calibrate_pilot_spectrum(value, phase_sign, path_difference):
    spectrum = _pilot_spectrum(value)
    geometry = 2*np.pi*spectrum['rf_frequency_hz']*path_difference/C
    spectrum['phase_rad'] = np.angle(np.exp(1j*(phase_sign*spectrum['phase_rad']-geometry)))
    spectrum['block_phase_rad'] = np.angle(np.exp(1j*(phase_sign*spectrum['block_phase_rad']-geometry)))
    return dict(schema_version=1, method='pilot_matched_cross_spectrum', phase_reference='instrument',
                **{name: item.tolist() if isinstance(item, np.ndarray) else item for name, item in spectrum.items()})


def _phase_slope(frequency, phase, weights):
    """One weighted phase-vs-frequency fit, without a per-bin independence claim."""
    weights = weights/weights.sum()
    x = frequency-float(np.dot(weights, frequency))
    y = phase-float(np.dot(weights, phase))
    variance = float(np.dot(weights, x*x))
    if variance <= 0:
        raise ValueError('Pilot has no usable frequency span')
    slope = float(np.dot(weights, x*y)/variance)
    residual = float(np.sqrt(np.dot(weights, (y-slope*x)**2)))
    return slope/(2*np.pi), residual, math.sqrt(variance)


def _delay_uncertainty(spectrum, frequency, weights):
    """Block averages reduce noise; correlated frequency bins do not multiply evidence."""
    count = spectrum['independent_blocks']
    phase_error = np.unwrap(np.angle(np.exp(1j*(spectrum['block_phase_rad']-spectrum['phase_rad']))), axis=1)
    fits = [_phase_slope(frequency, block, weights) for block in phase_error]
    block_sigma = float(np.std([fit[0] for fit in fits], ddof=1))/math.sqrt(count)
    bandwidth = fits[0][2]
    phase_sigma = float(np.sqrt(np.average(spectrum['phase_sigma_rad']**2, weights=weights)))/math.sqrt(count)
    # Deliberately omit sqrt(number of FFT bins): adjacent transfer estimates
    # and frequency-dependent errors may be correlated.
    return max(MIN_DELAY_SIGMA_S, block_sigma,
               max(MIN_SPECTRAL_PHASE_SIGMA_RAD, phase_sigma)/(2*np.pi*bandwidth))


def _relative_likelihoods(candidates, measurement, calibration, phase_sign):
    """Rank carrier-phase aliases only with independent calibrated group-delay evidence."""
    result = dict(likelihood_source='phase_only_aliases_equal', aliases_resolvable=False,
                  likelihood_note='Single-frequency phase cannot distinguish these aliases; all have equal relative likelihood.',
                  likelihood_interpretation=LIKELIHOOD_INTERPRETATION,
                  differential_delay_s=None, differential_delay_sigma_s=None)
    values = np.ones(len(candidates))
    try:
        observed = _pilot_spectrum(measurement.get('pilot_cross_spectrum'))
        instrument = _pilot_spectrum(calibration.get('pilot_instrument_response'))
        # Estimated pilot CFO shifts RF-bin centers slightly between windows.
        # Interpolate only within calibration support, never across a wide gap.
        reference_good = instrument['coherence'] >= MIN_COHERENCE
        reference_frequency = instrument['rf_frequency_hz'][reference_good]
        if len(reference_frequency) < 8:
            raise ValueError('Too few coherent calibration bins')
        frequency = observed['rf_frequency_hz']
        right = np.searchsorted(reference_frequency, frequency, side='right')
        left = np.clip(right-1, 0, len(reference_frequency)-1)
        right = np.clip(right, 0, len(reference_frequency)-1)
        nominal_step = float(np.median(np.diff(instrument['rf_frequency_hz'])))
        good = ((observed['coherence'] >= MIN_COHERENCE) &
                (frequency >= reference_frequency[0]) & (frequency <= reference_frequency[-1]) &
                (reference_frequency[right]-reference_frequency[left] <= 3*nominal_step))
        if np.count_nonzero(good) < 8:
            raise ValueError('Too little overlapping calibrated pilot bandwidth')
        frequency = frequency[good]
        target = {name: item[:, good] if name == 'block_phase_rad' else item[good]
                  if isinstance(item, np.ndarray) else item for name, item in observed.items()}
        reference = dict(independent_blocks=instrument['independent_blocks'])
        for name in ('phase_rad', 'coherence', 'phase_sigma_rad'):
            source = instrument[name][reference_good]
            if name == 'phase_rad':
                source = np.unwrap(source)
            reference[name] = np.interp(frequency, reference_frequency, source)
        reference['block_phase_rad'] = np.asarray([
            np.interp(frequency, reference_frequency, np.unwrap(block[reference_good]))
            for block in instrument['block_phase_rad']])
        weights = np.minimum(target['coherence'], reference['coherence'])
        residual_phase = np.unwrap(np.angle(np.exp(1j*(phase_sign*target['phase_rad']-reference['phase_rad']))))
        delay, phase_residual, rms_bandwidth = _phase_slope(frequency, residual_phase, weights)
        sigma = math.sqrt(_delay_uncertainty(target, frequency, weights)**2 +
                          _delay_uncertainty(reference, frequency, weights)**2 +
                          (phase_residual/(2*np.pi*rms_bandwidth))**2)
        # Mirror directions share the exact same path difference and score.
        predicted = np.asarray([candidate['path_difference_m']/C for candidate in candidates])
        log_values = -.5*((predicted-delay)/sigma)**2
        values = np.exp(np.maximum(log_values-log_values.max(), -700))
        result.update(likelihood_source='calibrated_pilot_group_delay',
                      differential_delay_s=delay, differential_delay_sigma_s=sigma,
                      likelihood_note='Relative likelihood uses calibrated pilot phase slope across frequency; front/back mirrors stay tied.')
        if float(np.min(np.abs(predicted-delay))) > 3*sigma:
            values[:] = 1
            result.update(likelihood_source='pilot_delay_model_mismatch',
                          likelihood_note='Pilot delay disagrees with every phase candidate beyond the model uncertainty; possible multipath or calibration drift. No alias is preferred.')
        elif float(values.max()-values.min()) < .01:
            values[:] = 1
            result.update(likelihood_source='insufficient_differential_delay_precision',
                          likelihood_note='Calibrated delay precision does not meaningfully distinguish the aliases; all are shown tied.')
        else:
            aliases = {}
            for candidate, value in zip(candidates, values):
                aliases[candidate['alias_order']] = float(value)
            ordered = sorted(aliases.values(), reverse=True)
            result['aliases_resolvable'] = (len(ordered) > 1 and ordered[1] < math.exp(-2) and
                                            2*sigma < 1/measurement['frequency_hz'])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        if measurement.get('pilot_cross_spectrum') is not None:
            result['likelihood_note'] = 'Pilot evidence cannot rank aliases: '+str(exc)+'. Equal weights retained.'
    total = float(values.sum())
    for candidate, value in zip(candidates, values):
        candidate.update(relative_likelihood=float(value), normalized_weight=float(value/total))
    return result


def measure_pair(left, right, *, sample_rate_hz, center_frequency_hz,
                 frequency_hz, bandwidth_hz=100000.0, max_baseband_hz=500000.0):
    """Measure selected-band phase without estimating/correcting emitter phase.

    Welch integration uses nonoverlapping windows so coherence is not the
    identically-one single-FFT statistic. The selected band must fit within the
    validated receiver passband. DC and its neighboring bins are excluded;
    tune CW away from DC instead of treating converter offset as an emitter.
    SNR is a local spectral-contrast estimate, not calibrated absolute SNR.
    Phase spread describes variation among integration blocks, not a CI.
    """
    fs = _positive(sample_rate_hz, 'sample_rate_hz')
    center = _positive(center_frequency_hz, 'center_frequency_hz')
    frequency = _positive(frequency_hz, 'frequency_hz')
    bandwidth = _positive(bandwidth_hz, 'bandwidth_hz')
    usable = min(_positive(max_baseband_hz, 'max_baseband_hz'), fs / 2)
    offset = frequency - center
    if abs(offset) + bandwidth / 2 > usable:
        raise ValueError('selected band lies outside the usable receiver passband')
    a, b = np.asarray(left, dtype=np.complex128), np.asarray(right, dtype=np.complex128)
    if a.ndim != 1 or b.shape != a.shape or len(a) < 4096 or len(a) > 2**22:
        raise ValueError('equal one-dimensional windows of 4096 to 2**22 samples required')
    if not np.isfinite(a).all() or not np.isfinite(b).all():
        raise ValueError('I/Q samples must be finite')
    nfft = min(2048, 2 ** int(math.floor(math.log2(len(a) // 8))))
    groups = len(a) // nfft
    window = np.hanning(nfft)
    aa = a[:groups*nfft].reshape(groups, nfft)
    bb = b[:groups*nfft].reshape(groups, nfft)
    aa = aa - aa.mean(axis=1, keepdims=True)
    bb = bb - bb.mean(axis=1, keepdims=True)
    aa = np.fft.fftshift(np.fft.fft(aa*window, axis=1), axes=1)
    bb = np.fft.fftshift(np.fft.fft(bb*window, axis=1), axes=1)
    freq = np.fft.fftshift(np.fft.fftfreq(nfft, 1/fs))
    norm = fs * float(np.sum(window**2))
    pa = np.mean(abs(aa)**2, axis=0) / norm
    pb = np.mean(abs(bb)**2, axis=0) / norm
    crosses = bb * aa.conj() / norm
    cross = crosses.mean(axis=0)
    dc_guard = 2 * fs / nfft
    valid = (abs(freq) <= usable) & (abs(freq) > dc_guard)
    selected = valid & (abs(freq-offset) <= bandwidth/2)
    if not selected.any():
        raise ValueError('selected band has no non-DC FFT bins; widen it or tune away from DC')
    p_left, p_right = float(pa[selected].sum()), float(pb[selected].sum())
    cross_band = complex(cross[selected].sum())
    denominator = math.sqrt(p_left*p_right)
    coherence = min(1.0, abs(cross_band)/denominator) if denominator > 1e-24 else 0.0
    phase = float(np.angle(cross_band))
    block_cross = crosses[:, selected].sum(axis=1)
    weights = abs(block_cross)
    residual = np.angle(block_cross*np.exp(-1j*phase))
    phase_spread = float(np.rad2deg(np.sqrt(np.average(residual**2, weights=weights)))) if weights.sum() > 1e-24 else 180.0
    # Ignore receiver noise-only windows even when tiny arithmetic residues have
    # a well-defined angle. Correlated spurs/multipath still require bench QA.
    reasons = []
    if denominator <= 1e-24:
        reasons.append('no_signal_energy')
    if coherence < MIN_COHERENCE:
        reasons.append('low_coherence')
    if phase_spread > MAX_PHASE_SPREAD_DEG:
        reasons.append('unstable_relative_phase')
    power = (pa + pb) / 2
    outside = valid & ~selected
    floor = float(np.median(power[outside])) if outside.any() else float(np.median(power[valid]))
    peak_index = int(np.flatnonzero(selected)[np.argmax(power[selected])])
    contrast = float(10*np.log10(max(float(power[peak_index]), 1e-30)/max(floor, 1e-30)))
    display = np.flatnonzero(valid)
    # Spectra retain at most 512 bins for inexpensive JSON polling.
    display = display[::max(1, math.ceil(len(display)/512))]
    return dict(schema_version=1, sample_rate_hz=fs, center_frequency_hz=center,
                frequency_hz=frequency, bandwidth_hz=bandwidth,
                phase_rad=phase, phase_deg=math.degrees(phase),
                coherence=coherence, phase_spread_deg=phase_spread, phase_sigma_deg=phase_spread,
                sample_count=len(a), integrated_blocks=groups,
                duration_s=len(a)/fs, frequency_resolution_hz=fs/nfft,
                peak_frequency_hz=float(center+freq[peak_index]),
                spectral_contrast_db=contrast,
                power_left=float(p_left*fs/nfft), power_right=float(p_right*fs/nfft),
                detected=not reasons, quality_reasons=reasons,
                spectrum=dict(frequency_hz=(center+freq[display]).tolist(),
                              left_db=(10*np.log10(np.maximum(pa[display], 1e-30))).tolist(),
                              right_db=(10*np.log10(np.maximum(pb[display], 1e-30))).tolist()),
                phase_convention='right_times_conjugate_left',
                limitation='Selected-band dominant bearing only; overlapping emitters and multipath are unresolved.')


def make_calibration(measurement, *, known_bearing_deg, spacing_m, context,
                     alignment_delay_samples, now=None, max_age_s=30.0, phase_sign=1,
                     known_source_range_m=None):
    """Remove known geometry from a known-position source's observed phase.

    ``alignment_delay_samples`` identifies the frozen right-index minus
    left-index mapping, not a newly fitted delay for every target. It may include
    the calibration source's propagation delay: that fixed, frequency-specific
    phase contribution is included in instrument_phase_rad. This includes the
    baseband-frequency-dependent phase caused by the fixed interpolation delay;
    a calibration at one frequency must never be transferred to another. A new mapping,
    frequency, epoch, spacing, or I/Q convention requires recalibration.
    """
    spacing = _positive(spacing_m, 'spacing_m')
    bearing = _finite(known_bearing_deg, 'known_bearing_deg')
    if not -180 <= bearing <= 180:
        raise ValueError('known_bearing_deg must be between -180 and 180')
    if phase_sign not in (-1, 1):
        raise ValueError('phase_sign must be +1 or -1')
    if not measurement.get('detected'):
        raise ValueError('calibration requires a stable coherent known-position source')
    frequency = _positive(measurement['frequency_hz'], 'frequency_hz')
    age = _positive(max_age_s, 'max_age_s')
    created = _finite(time.time() if now is None else now, 'now')
    source_range = None if known_source_range_m is None else _positive(known_source_range_m, 'known_source_range_m')
    sine = math.sin(math.radians(bearing))
    if source_range is None:
        path_difference = spacing*sine
    else:
        # Exact point-source path difference for a source position specified
        # relative to the array midpoint. At broadside this is identically zero.
        left_range = math.sqrt(source_range**2+spacing**2/4+source_range*spacing*sine)
        right_range = math.sqrt(source_range**2+spacing**2/4-source_range*spacing*sine)
        if min(left_range, right_range) < 1e-6:
            raise ValueError('calibration source cannot coincide with a receiver')
        path_difference = left_range-right_range
    geometry = 2*math.pi*frequency/C * path_difference
    instrument = _wrap(phase_sign*_finite(measurement['phase_rad'], 'phase_rad')-geometry)
    calibration = dict(schema_version=1, method='known_bearing_fixed_phase',
                created_at=created, max_age_s=age, known_bearing_deg=bearing,
                spacing_m=spacing, frequency_hz=frequency,
                center_frequency_hz=measurement['center_frequency_hz'],
                bandwidth_hz=measurement['bandwidth_hz'], sample_rate_hz=measurement['sample_rate_hz'],
                alignment_delay_samples=_finite(alignment_delay_samples, 'alignment_delay_samples'),
                context_key=_context_key(context), context=json.loads(json.dumps(context, allow_nan=False)),
                phase_sign=phase_sign, instrument_phase_rad=instrument,
                phase_spread_deg=measurement['phase_spread_deg'], coherence=measurement['coherence'],
                known_source_range_m=source_range,
                geometry_model='spherical_known_range' if source_range is not None else 'far_field_horizontal_baseline',
                limitation='No hardware phase-drift correction; age limit is a policy, not a stability guarantee.')
    if measurement.get('pilot_cross_spectrum') is not None:
        try:
            calibration['pilot_instrument_response'] = _calibrate_pilot_spectrum(
                measurement['pilot_cross_spectrum'], phase_sign, path_difference)
        except (KeyError, TypeError, ValueError) as exc:
            calibration['pilot_likelihood_unavailable'] = str(exc)
    return calibration


def bearing_candidates(phase_rad, *, spacing_m, frequency_hz, phase_spread_deg=0.0):
    """All far-field front/back and integer-cycle aliases on a horizontal plane."""
    spacing, frequency = _positive(spacing_m, 'spacing_m'), _positive(frequency_hz, 'frequency_hz')
    phase = _wrap(_finite(phase_rad, 'phase_rad'))
    spread = abs(_finite(phase_spread_deg, 'phase_spread_deg'))
    scale = 2*math.pi*spacing*frequency/C
    # Bound output work for impossible GUI input while retaining all aliases
    # for practical bench arrays (up to 512 half wavelengths).
    if scale > 512*math.pi:
        raise ValueError('spacing exceeds supported 256 wavelengths')
    first = math.ceil((-scale-phase)/(2*math.pi)-1e-12)
    last = math.floor((scale-phase)/(2*math.pi)+1e-12)
    result = []
    for alias in range(first, last+1):
        sine = (phase+2*math.pi*alias)/scale
        if abs(sine) > 1+1e-10:
            continue
        theta = math.degrees(math.asin(max(-1.0, min(1.0, sine))))
        error_sine = math.radians(spread)/scale
        lo = math.degrees(math.asin(max(-1, min(1, sine-error_sine))))
        hi = math.degrees(math.asin(max(-1, min(1, sine+error_sine))))
        choices = [('front', theta), ('rear', (180-theta+180)%360-180)]
        for hemisphere, angle in choices:
            if any(abs((angle-r['bearing_deg']+180)%360-180) < 1e-7 for r in result):
                continue
            result.append(dict(bearing_deg=angle, hemisphere=hemisphere, alias_order=alias,
                               path_difference_m=spacing*sine,
                               direction_x=math.sin(math.radians(angle)),
                               direction_y=math.cos(math.radians(angle)),
                               angular_spread_deg=max(abs(theta-lo), abs(hi-theta))))
    return result


def estimate_bearings(measurement, *, spacing_m, context, alignment_delay_samples,
                      calibration=None, now=None, phase_sign=1):
    """Return gated bearing hypotheses; never silently choose one alias."""
    spacing = _positive(spacing_m, 'spacing_m')
    frequency = _positive(measurement['frequency_hz'], 'frequency_hz')
    timestamp = _finite(time.time() if now is None else now, 'now')
    result = dict(status='uncalibrated', valid=False, candidates=[], range_m=None,
                  frequency_hz=frequency, spacing_m=spacing, wavelength_m=C/frequency,
                  far_field_distance_m=2*spacing**2/(C/frequency),
                  range_unknown=True, far_field_assumed=True,
                  spatial_alias_risk=spacing >= C/(2*frequency), front_back_ambiguous=True,
                  coherence=measurement['coherence'], phase_deg=measurement['phase_deg'],
                  phase_spread_deg=measurement['phase_spread_deg'], calibration_age_s=None,
                  reason='A known-bearing calibration is required.',
                  bearing_convention='0 degrees forward broadside, +90 degrees toward right receiver',
                  limitation='Far-field bearing hypotheses only; unknown range cannot verify far-field validity. No unique emitter location.')
    if calibration is None:
        return result
    mismatch = []
    if calibration.get('schema_version') != 1 or calibration.get('method') != 'known_bearing_fixed_phase':
        mismatch.append('calibration schema')
    if calibration.get('context_key') != _context_key(context):
        mismatch.append('receiver epoch/configuration')
    expected = dict(spacing_m=spacing, frequency_hz=frequency, phase_sign=phase_sign,
                    alignment_delay_samples=_finite(alignment_delay_samples, 'alignment_delay_samples'),
                    center_frequency_hz=measurement['center_frequency_hz'],
                    bandwidth_hz=measurement['bandwidth_hz'], sample_rate_hz=measurement['sample_rate_hz'])
    for key, value in expected.items():
        if calibration.get(key) != value:
            mismatch.append(key)
    if mismatch:
        result.update(status='calibration_mismatch', reason='Recalibrate: '+', '.join(mismatch)+'.')
        return result
    age = timestamp-_finite(calibration['created_at'], 'calibration.created_at')
    result['calibration_age_s'] = age
    if age < 0 or age > _positive(calibration['max_age_s'], 'calibration.max_age_s'):
        result.update(status='calibration_expired', reason='Calibration expired; phase stability must be rechecked.')
        return result
    if not measurement.get('detected'):
        result.update(status='insufficient_signal', reason=', '.join(measurement.get('quality_reasons', ['poor signal'])))
        return result
    phase = _wrap(phase_sign*measurement['phase_rad']-calibration['instrument_phase_rad'])
    spread = math.hypot(measurement['phase_spread_deg'], calibration['phase_spread_deg'])
    candidates = bearing_candidates(phase, spacing_m=spacing, frequency_hz=frequency,
                                    phase_spread_deg=spread)
    if not candidates:
        result.update(status='inconsistent_phase', reason='Measured phase has no physical bearing for this spacing; check calibration and multipath.')
        return result
    result.update(status='ambiguous' if len(candidates)>1 else 'bearing', valid=True,
                  candidates=candidates, geometric_phase_deg=math.degrees(phase),
                  phase_spread_deg=spread,
                  reason='All phase-consistent bearings shown; two receivers do not resolve front/back or range.')
    result.update(_relative_likelihoods(candidates, measurement, calibration, phase_sign))
    return result
