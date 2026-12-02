"""Offline calibration from an overlapping, nonperiodic broadband pilot.

An epoch offset, propagation delay and hardware delay cannot be distinguished by
this measurement. The fitted mapping aligns observations of the same pilot. Its
frequency slope is carrier-frequency offset, not a sample-rate-offset estimate.
"""
from __future__ import annotations

import math
from pathlib import Path

from .protocol import StreamError
from .recording import read_window

RADIUS = 32


def _np():
    import numpy as np
    return np


def interpolate(values, first_position: float, count: int):
    """Kaiser-windowed sinc interpolation on a uniform grid; never wrap endpoints."""
    np = _np()
    integer = math.floor(first_position)
    fraction = first_position - integer
    if integer - RADIUS < 0 or integer + count - 1 + RADIUS >= len(values):
        raise StreamError('insufficient samples for interpolation support')
    k = np.arange(-RADIUS, RADIUS + 1)
    taps = np.sinc(fraction - k) * np.kaiser(len(k), 8.6)
    taps /= taps.sum()
    result = np.zeros(count, dtype=np.complex128)
    for offset, tap in zip(k, taps):
        result += tap * values[integer + offset:integer + offset + count]
    return result


def _aligned(a, b, delay):
    start = max(0, math.ceil(RADIUS - delay))
    stop = min(len(a), math.floor(len(b) - 1 - RADIUS - delay) + 1)
    if stop - start < 1024:
        raise StreamError('insufficient common samples after alignment')
    return a[start:stop], interpolate(b, start + delay, stop - start), start


def estimate(a, b, sample_rate: float, max_delay: int, start_a: int = 0, start_b: int = 0) -> dict:
    """Estimate B-index minus A-index, gain, and residual carrier frequency."""
    import numpy as np
    from scipy import signal
    a, b = np.asarray(a, dtype=np.complex128), np.asarray(b, dtype=np.complex128)
    if a.ndim != 1 or b.ndim != 1 or len(a) != len(b) or len(a) < 4096:
        raise ValueError('equal one-dimensional pilot windows of at least 4096 samples are required')
    if not np.isfinite(a).all() or not np.isfinite(b).all() or not math.isfinite(sample_rate) or sample_rate <= 0:
        raise ValueError('finite samples and a positive nominal sample rate are required')
    if type(max_delay) is not int or not 1 <= max_delay <= len(a) // 4:
        raise ValueError('max_delay must be between 1 and one quarter of the window')
    reference_dc, target_dc = complex(a.mean()), complex(b.mean())
    a, b = a - reference_dc, b - target_dc
    # Bandwidth gate rejects a tone even when its correlation has a clear-looking
    # maximum due to finite-window edges or amplitude noise.
    nperseg = min(4096, len(a) // 4)
    freq, power = signal.welch(a, fs=sample_rate, nperseg=nperseg, return_onesided=False)
    total = power.sum()
    if not total > 0:
        raise StreamError('pilot has no signal energy')
    effective_bins = float(total * total / np.dot(power, power))
    spectral_center = float(np.dot(freq, power) / total)
    bandwidth = float(np.sqrt(np.dot((freq - spectral_center) ** 2, power) / total))
    if effective_bins < 16 or bandwidth / sample_rate < 0.02:
        raise StreamError('pilot is insufficiently broadband; a tone cannot establish cross-node delay')
    correlation = signal.correlate(b, a, mode='full', method='fft')
    lags = np.arange(-max_delay, max_delay + 1)
    # Normalize by the actual energy in each lag's overlap, avoiding edge bias.
    ea = np.concatenate(([0.0], np.cumsum(np.abs(a) ** 2)))
    eb = np.concatenate(([0.0], np.cumsum(np.abs(b) ** 2)))
    a0, b0 = np.maximum(-lags, 0), np.maximum(lags, 0)
    lengths = len(a) - np.abs(lags)
    norm = np.sqrt((ea[a0 + lengths] - ea[a0]) * (eb[b0 + lengths] - eb[b0]))
    scores = np.abs(correlation[len(a) - 1 + lags]) / np.maximum(norm, np.finfo(float).tiny)
    peak = int(np.argmax(scores))
    integer_delay = int(lags[peak])
    if abs(integer_delay) == max_delay:
        raise StreamError('correlation peak lies at search boundary; increase bounded search or select overlapping windows')
    guard = max(2, int(math.ceil(sample_rate / (2 * bandwidth))))
    sidelobes = scores[np.abs(lags - integer_delay) > guard]
    ratio = float(scores[peak] / max(float(sidelobes.max(initial=0)), 1e-15))
    if scores[peak] < 0.60 or ratio < 1.20:
        raise StreamError(f'ambiguous or weak pilot match (correlation={scores[peak]:.3f}, peak ratio={ratio:.3f})')
    if integer_delay >= 0:
        xa, xb = a[:len(a) - integer_delay], b[integer_delay:]
    else:
        xa, xb = a[-integer_delay:], b[:len(b) + integer_delay]
    freq, cross = signal.csd(xa, xb, fs=sample_rate, nperseg=nperseg, return_onesided=False)
    _, pa = signal.welch(xa, fs=sample_rate, nperseg=nperseg, return_onesided=False)
    _, pb = signal.welch(xb, fs=sample_rate, nperseg=nperseg, return_onesided=False)
    coh = np.abs(cross) ** 2 / np.maximum(pa * pb, np.finfo(float).tiny)
    order = np.argsort(freq)
    freq, cross, pa, coh = freq[order], cross[order], pa[order], coh[order]
    good = (coh > 0.8) & (pa > pa.max() * 0.01)
    if good.sum() < 16 or np.ptp(freq[good]) < sample_rate * 0.05:
        raise StreamError('insufficient coherent pilot bandwidth for fractional delay')
    phase = np.unwrap(np.angle(cross[good]))
    weights = np.sqrt(np.abs(cross[good]))
    slope, intercept = np.polyfit(freq[good] / sample_rate, phase, 1, w=weights)
    fractional_delay = float(-slope / (2 * np.pi))
    if abs(fractional_delay) > 0.75:
        raise StreamError('fractional-delay fit disagrees with coarse correlation')
    delay = integer_delay + fractional_delay
    ref, target, first = _aligned(a, b, delay)
    # Fit phase over short integration blocks after aligning the broadband pilot.
    block = min(2048, max(256, len(ref) // 32))
    groups = len(ref) // block
    products = (target[:groups * block] * np.conj(ref[:groups * block])).reshape(groups, block).sum(axis=1)
    times = (start_b + first + delay + np.arange(groups) * block + (block - 1) / 2) / sample_rate
    phases = np.unwrap(np.angle(products))
    pfit = np.polyfit(times - times[0], phases, 1, w=np.sqrt(np.abs(products)))
    omega = float(pfit[0])
    target_times = (start_b + first + delay + np.arange(len(target))) / sample_rate
    derotated = target * np.exp(-1j * omega * target_times)
    gain = np.vdot(ref, derotated) / np.vdot(ref, ref)
    if abs(gain) < 1e-12:
        raise StreamError('pilot gain is zero')
    corrected = derotated / gain
    residual = corrected - ref
    normalized_error = float(np.sqrt(np.vdot(residual, residual).real / np.vdot(ref, ref).real))
    coherence = float(abs(np.vdot(ref, corrected)) / np.sqrt(np.vdot(ref, ref).real * np.vdot(corrected, corrected).real))
    phase_residual = phases - np.polyval(pfit, times - times[0])
    phase_rms = float(np.sqrt(np.mean(phase_residual ** 2)))
    if coherence < 0.95 or phase_rms > 0.2:
        raise StreamError(f'calibration unstable or poor fit (coherence={coherence:.4f}, phase RMS={phase_rms:.4f} rad)')
    return {
        'schema_version': 1,
        'method': 'broadband_correlation_cross_spectrum_sinc_cfo',
        'mapping': 'target_index = reference_index + target_minus_reference_samples',
        'target_minus_reference_samples': float(start_b - start_a + delay),
        'local_integer_delay': integer_delay,
        'local_fractional_delay': fractional_delay,
        'target_frequency_offset_hz': omega / (2 * np.pi),
        'gain_at_target_sample_zero': [float(gain.real), float(gain.imag)],
        'reference_dc': [reference_dc.real, reference_dc.imag],
        'target_dc': [target_dc.real, target_dc.imag],
        'nominal_sample_rate_hz': sample_rate,
        'reference_valid_start': start_a + first,
        'reference_valid_stop': start_a + first + len(ref),
        'quality': {'coarse_correlation': float(scores[peak]), 'peak_to_sidelobe_ratio': ratio,
                    'effective_spectral_bins': effective_bins, 'rms_bandwidth_hz': bandwidth,
                    'coherence': coherence, 'normalized_rms_error': normalized_error,
                    'phase_residual_rms_rad': phase_rms},
        'assumptions': ['Overlapping, nonperiodic broadband pilot received by both nodes.',
                        'Nominal sample rates equal; sample-rate offset is not estimated or corrected.',
                        'Delay and gain stationary within the fitted window; CFO constant within it.',
                        'Index offset combines independent epoch offset, propagation and hardware delays.',
                        'No absolute UTC epoch or deterministic cross-board NCO phase is inferred.'],
    }


def identity(manifest: dict, channel: int) -> dict:
    return {**{k: manifest[k] for k in ('node_id', 'epoch_id', 'config_id', 'sample_rate_num', 'sample_rate_den', 'channel_mask')},
            'channel': channel}


def calibrate_files(reference: Path, target: Path, start_a: int, start_b: int,
                    count: int, channel_a: int, channel_b: int, max_delay: int) -> dict:
    ma, a = read_window(reference, start_a, count, channel_a)
    mb, b = read_window(target, start_b, count, channel_b)
    if ma['sample_rate_num'] * mb['sample_rate_den'] != mb['sample_rate_num'] * ma['sample_rate_den']:
        raise StreamError('nominal sample rates differ; resampling is required before this estimator')
    result = estimate(a, b, ma['sample_rate_num'] / ma['sample_rate_den'], max_delay, start_a, start_b)
    result['reference'] = identity(ma, channel_a)
    result['target'] = identity(mb, channel_b)
    result['pilot_windows'] = {'reference_start': start_a, 'target_start': start_b, 'count': count}
    return result


def apply_file(target: Path, calibration: dict, reference_start: int, count: int, allow_extrapolation: bool = False):
    """Return corrected complex64 B on A's grid; calibration is epoch-bound."""
    import numpy as np
    if count <= 0 or count > (1 << 24) or reference_start < 0:
        raise ValueError('invalid output window')
    if calibration.get('schema_version') != 1 or calibration.get('method') != 'broadband_correlation_cross_spectrum_sinc_cfo':
        raise StreamError('unsupported calibration schema or method')
    extrapolated = reference_start < calibration['reference_valid_start'] or reference_start + count > calibration['reference_valid_stop']
    if extrapolated and not allow_extrapolation:
        raise StreamError('output exceeds calibrated window; use repeated pilot calibration or explicitly allow extrapolation')
    delay = float(calibration['target_minus_reference_samples'])
    position = reference_start + delay
    source_start = math.floor(position) - RADIUS
    source_count = count + 2 * RADIUS + 1
    if source_start < 0:
        raise StreamError('requested aligned window precedes target recording')
    ident = calibration['target']
    manifest, data = read_window(target, source_start, source_count, ident['channel'])
    if identity(manifest, ident['channel']) != ident:
        raise StreamError('calibration belongs to a different target epoch/configuration/channel')
    sample_rate = manifest['sample_rate_num'] / manifest['sample_rate_den']
    if sample_rate != calibration['nominal_sample_rate_hz']:
        raise StreamError('calibration sample rate mismatch')
    omega = 2 * np.pi * calibration['target_frequency_offset_hz']
    gain = complex(*calibration['gain_at_target_sample_zero'])
    if not math.isfinite(delay) or not math.isfinite(omega) or not np.isfinite(gain) or abs(gain) < 1e-12:
        raise StreamError('nonfinite or zero calibration parameters')
    reference_dc = complex(*calibration['reference_dc'])
    target_dc = complex(*calibration['target_dc'])
    if not np.isfinite(reference_dc) or not np.isfinite(target_dc):
        raise StreamError('nonfinite calibration DC values')
    aligned = interpolate(data - target_dc, position - source_start, count)
    aligned *= np.exp(-1j * omega * (position + np.arange(count)) / sample_rate) / gain
    aligned += reference_dc
    return aligned.astype(np.complex64), {
        'reference': calibration['reference'], 'reference_first_sample': reference_start,
        'sample_count': count, 'target': ident, 'sample_format': 'complex64_npy',
        'calibration_applied': True, 'extrapolated': extrapolated,
        'sample_rate_offset_corrected': False,
    }
