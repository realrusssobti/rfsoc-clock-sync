"""Exact repeating-pilot detection on an already aligned receiver pair.

Tracking acquires timing and carrier offset from the left receiver only. The SAME
template is then projected onto both inputs, retaining right * conjugate(left)
spatial phase. No target-dependent receiver delay or phase correction is made.
Known-position calibration may independently acquire each code's timing once.
Pilot timing is modulo its repeat period; it is not a time-of-flight or range.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np


MIN_ENVELOPE_SCORE = 0.15
MIN_PEAK_RATIO = 2.0
MIN_COMPLEX_MATCH = 0.35
MIN_PAIR_COHERENCE = 0.80
MAX_PHASE_SPREAD_DEG = 20.0
MIN_CALIBRATION_MATCH = 0.60


class PilotMatcher:
    """Cache the exact bundled waveform and its full-cycle envelope FFT.

    65,536 samples at 5 MS/s is the recommended window. The cyclic envelope
    search is independent of Pluto LO phase/CFO; complex matching then verifies
    code identity in BOTH receivers. A coherent tone or a different broadband
    waveform cannot pass merely because it appears in both receivers.
    """

    def __init__(self, pilot_path=None, manifest_path=None, *, sample_rate_hz=5e6,
                 max_cfo_hz=100000.0):
        directory = Path(__file__).with_name('data')
        pilot_path = Path(pilot_path) if pilot_path is not None else directory / 'pilot.iq16'
        manifest_path = Path(manifest_path) if manifest_path is not None else directory / 'manifest.json'
        metadata = json.loads(manifest_path.read_text())
        raw = pilot_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != metadata['sha256']:
            raise ValueError('pilot waveform SHA-256 does not match its manifest')
        iq = np.frombuffer(raw, dtype='<i2')
        if len(iq) != 2 * int(metadata['samples']):
            raise ValueError('pilot waveform length does not match its manifest')
        self.sample_rate_hz = float(sample_rate_hz)
        self.max_cfo_hz = float(max_cfo_hz)
        self.pilot_sample_rate_hz = float(metadata['sample_rate_hz'])
        ratio = self.sample_rate_hz / self.pilot_sample_rate_hz
        if (not math.isfinite(ratio) or ratio != 2 or
                not math.isfinite(self.max_cfo_hz) or not 0 < self.max_cfo_hz < self.sample_rate_hz / 4):
            raise ValueError('pilot matcher requires the 5 MS/s receiver / 2.5 MS/s pilot and a bounded CFO')
        waveform = iq[0::2].astype(np.float64) + 1j * iq[1::2]
        waveform /= np.sqrt(np.mean(abs(waveform)**2))
        # Exact periodic Fourier interpolation. The supplied pilot is well
        # inside Nyquist, and its repeat boundary is intentionally circular.
        spectrum = np.fft.fftshift(np.fft.fft(waveform))
        padded = np.pad(spectrum, (len(waveform)//2, len(waveform)//2))
        self._template = (2 * np.fft.ifft(np.fft.ifftshift(padded))).astype(np.complex64)
        envelope = abs(self._template).astype(np.float64)**2
        envelope -= envelope.mean()
        self._envelope_fft = np.fft.rfft(envelope)
        self._envelope_variance = float(np.mean(envelope**2))
        self._cycle_samples = len(self._template)
        self.repeat_period_s = len(waveform) / self.pilot_sample_rate_hz
        self.waveform_sha256 = metadata['sha256']
        self._occupied_hz = tuple(float(v) for v in metadata['occupied_baseband_hz'])
        self._notch_hz = float(metadata['dc_notch_hz'])

    def _segment(self, first, count):
        positions = (first + np.arange(count)) % self._cycle_samples
        indices = positions.astype(np.int64)
        fraction = positions - indices
        return ((1-fraction) * self._template[indices] +
                fraction * self._template[(indices+1) % self._cycle_samples])

    def reference_window(self, first_sample, count, *, baseband_offset_hz=200000.0):
        """Return synthetic known-pilot IQ, never transmitted by this module.

        Fractional ``first_sample`` selects circular waveform timing. The
        carrier also uses this sample origin, making consecutive calls phase
        continuous. Receiver noise, channel phase and delay belong to callers.
        """
        first, offset = float(first_sample), float(baseband_offset_hz)
        if (not math.isfinite(first) or not math.isfinite(offset) or
                type(count) is not int or not 1 <= count <= 262144):
            raise ValueError('finite timing/offset and 1 to 262144 reference samples required')
        time = (first+np.arange(count))/self.sample_rate_hz
        return self._segment(first,count)*np.exp(2j*np.pi*offset*time)

    def estimate_alignment(self, a, b, *, start_a, start_b, sample_rate_hz=5e6,
                           center_frequency_hz, frequency_hz, max_delay=65536):
        """Establish an RX index map from a known-position calibration pilot.

        This is a CALIBRATION-ONLY operation. Each receiver is identified
        independently against the known code; only their timing difference is
        retained. Independent phase/CFO estimates are never applied to samples.
        Freeze the returned index map before measuring a moving source, then
        validate its aligned pair with ``measure_pair``. The result includes
        calibration-source propagation and hardware delay, not absolute range.
        """
        if (type(start_a) is not int or type(start_b) is not int or
                start_a < 0 or start_b < 0):
            raise ValueError('calibration window origins must be nonnegative integer sample indices')
        if type(max_delay) is not int or not 1 <= max_delay < self._cycle_samples//2:
            raise ValueError('calibration delay bound must be positive and shorter than half the pilot period')
        # Using a self-pair reuses the exact-code/CFO validation without making
        # assumptions about the other receiver's analog transfer response.
        measurements = [self.measure_pair(values,values,sample_rate_hz=sample_rate_hz,
                            center_frequency_hz=center_frequency_hz,frequency_hz=frequency_hz)
                        for values in (a,b)]
        for side, measurement in zip(('left','right'),measurements):
            if not measurement['pilot_detected'] or measurement['pilot_match_left'] < MIN_CALIBRATION_MATCH:
                raise ValueError(f'{side} calibration requires a unique strong match to the known pilot code')
        left, right = measurements
        local_delay = ((left['pilot_timing_samples']-right['pilot_timing_samples']+
                        self._cycle_samples/2) % self._cycle_samples)-self._cycle_samples/2
        if abs(local_delay) >= max_delay:
            raise ValueError('known-pilot timing difference lies outside the bounded calibration delay search')
        # Reserve the live interpolator's 64-sample input support on both ends.
        first = max(64,math.ceil(64-local_delay))
        stop = min(len(a)-66,math.floor(len(b)-local_delay)-66)
        if stop-first < 8192:
            raise ValueError('insufficient common pilot samples after bounded calibration alignment')
        return dict(schema_version=1,method='known_pilot_code_timing_alignment',
            mapping='target_index = reference_index + target_minus_reference_samples',
            target_minus_reference_samples=float(start_b-start_a+local_delay),
            local_delay_samples=float(local_delay),reference_valid_start=start_a+first,
            reference_valid_stop=start_a+stop,nominal_sample_rate_hz=float(sample_rate_hz),
            calibration_only=True,phase_correction_applied=False,
            pilot_waveform_sha256=self.waveform_sha256,
            quality=dict(left_code_match=left['pilot_match_left'],right_code_match=right['pilot_match_left'],
                left_envelope_score=left['pilot_envelope_score'],right_envelope_score=right['pilot_envelope_score'],
                left_peak_ratio=left['pilot_peak_ratio'],right_peak_ratio=right['pilot_peak_ratio'],
                left_cfo_hz=left['pilot_cfo_hz'],right_cfo_hz=right['pilot_cfo_hz'],
                relative_cfo_hz=right['pilot_cfo_hz']-left['pilot_cfo_hz']),
            limitation='Freeze this known-position calibration map; periodic code timing is not absolute time of flight.')

    def _timing(self, samples):
        envelope = abs(samples)**2
        envelope -= envelope.mean()
        energy = float(np.dot(envelope, envelope))
        if energy <= 1e-24:
            return 0.0, 0.0, 0.0
        correlation = np.fft.irfft(self._envelope_fft * np.conj(
            np.fft.rfft(envelope, n=self._cycle_samples)), n=self._cycle_samples)
        lag = int(np.argmax(correlation))
        peak = float(correlation[lag])
        before, after = correlation[(lag-1) % self._cycle_samples], correlation[(lag+1) % self._cycle_samples]
        curvature = before - 2*peak + after
        fraction = float(np.clip(.5*(before-after)/curvature, -.5, .5)) if curvature < 0 else 0.0
        score = float(np.clip(peak / math.sqrt(energy * len(samples) * self._envelope_variance), 0, 1))
        # Neighboring samples are one broad autocorrelation peak, not competing
        # identities. Exclude its support before assessing cyclic uniqueness.
        correlation[(lag + np.arange(-32, 33)) % self._cycle_samples] = 0
        ratio = peak / max(float(correlation.max()), 1e-24)
        return (lag + fraction) % self._cycle_samples, score, ratio

    def _carrier(self, samples, template, nominal_offset):
        product = samples * template.conj()
        freq = np.fft.fftfreq(len(samples), 1/self.sample_rate_hz)
        spectrum = abs(np.fft.fft(product))
        permitted = np.abs(freq-nominal_offset) <= self.max_cfo_hz
        selected = np.flatnonzero(permitted)
        coarse = float(freq[selected[np.argmax(spectrum[permitted])]])
        time = np.arange(len(samples)) / self.sample_rate_hz
        demodulated = product * np.exp(-2j*np.pi*coarse*time)
        block = 2048
        groups = len(samples)//block
        values = demodulated[:groups*block].reshape(groups, block).sum(axis=1)
        times = (np.arange(groups)*block + (block-1)/2) / self.sample_rate_hz
        slope = np.polyfit(times, np.unwrap(np.angle(values)), 1,
                           w=np.sqrt(abs(values)))[0]
        return coarse + float(slope)/(2*np.pi)

    def _cross_spectrum(self, a, b, template, carrier_hz, center_frequency_hz):
        """Code-conditioned channel phase with independent block scatter.

        Transfer estimates against the known code reject narrow unrelated
        emitters. The phase uncertainty is RMS block scatter, not a standard
        error calculated by pretending correlated FFT bins are independent.
        """
        block = 4096
        groups = len(a)//block
        window = np.hanning(block)
        time = np.arange(groups*block)/self.sample_rate_hz
        rotation = np.exp(-2j*np.pi*carrier_hz*time)
        aa = np.fft.fft((a[:groups*block]*rotation).reshape(groups,block)*window,axis=1)
        bb = np.fft.fft((b[:groups*block]*rotation).reshape(groups,block)*window,axis=1)
        tt = np.fft.fft(template[:groups*block].reshape(groups,block)*window,axis=1)
        ta, tb = aa*tt.conj(), bb*tt.conj()
        ea, eb, et = (np.mean(abs(v)**2,axis=0) for v in (aa,bb,tt))
        ca, cb = ta.mean(axis=0), tb.mean(axis=0)
        eps = np.finfo(float).tiny
        support_a = abs(ca)**2/np.maximum(ea*et,eps)
        support_b = abs(cb)**2/np.maximum(eb*et,eps)
        coherence = np.clip(np.sqrt(support_a*support_b),0,1)
        frequency = np.fft.fftfreq(block,1/self.sample_rate_hz)
        valid = ((frequency >= self._occupied_hz[0]+10000) &
                 (frequency <= self._occupied_hz[1]-10000) &
                 (abs(frequency) >= self._notch_hz+10000) &
                 (support_a >= .5) & (support_b >= .5) &
                 (et > et.max()*.01))
        indices = np.flatnonzero(valid)
        indices = indices[np.argsort(frequency[indices])]
        indices = indices[::max(1,math.ceil(len(indices)/180))]
        if len(indices) < 16:
            return None
        phase = np.angle(cb[indices]*ca[indices].conj())
        # The template phase cancels in each block, while code-coherence above
        # excludes bins whose apparent pair coherence comes from another tone.
        blocks = np.angle(tb[:,indices]*ta[:,indices].conj())
        residual = np.angle(np.exp(1j*(blocks-phase)))
        scatter = np.sqrt(np.mean(residual**2,axis=0))
        return dict(schema_version=1,method='pilot_matched_cross_spectrum',
                    rf_frequency_hz=(center_frequency_hz+carrier_hz+frequency[indices]).tolist(),
                    phase_rad=phase.tolist(),coherence=coherence[indices].tolist(),
                    phase_sigma_rad=scatter.tolist(),block_phase_rad=blocks.tolist(),
                    independent_blocks=groups,block_duration_s=block/self.sample_rate_hz)

    def measure_pair(self, left, right, *, sample_rate_hz=5e6,
                     center_frequency_hz, frequency_hz, start_sample=None):
        """Return a JSON-safe pilot measurement; invalid matches have no phase.

        ``start_sample`` is retained as capture provenance, never converted to
        transmitter time. Inputs must already share the frozen RX index map.
        A fresh left-derived code timing is not a new cross-receiver alignment.
        """
        fs, center, frequency = map(float,(sample_rate_hz,center_frequency_hz,frequency_hz))
        if fs != self.sample_rate_hz or not all(math.isfinite(v) and v > 0 for v in (fs,center,frequency)):
            raise ValueError('finite positive frequencies and the configured sample rate are required')
        if abs(frequency-center)+self.max_cfo_hz+max(map(abs,self._occupied_hz)) >= fs/2:
            raise ValueError('pilot plus CFO search must fit inside the receiver sample band')
        a, b = np.asarray(left,dtype=np.complex128),np.asarray(right,dtype=np.complex128)
        if a.ndim != 1 or b.shape != a.shape or not 8192 <= len(a) <= min(262144,self._cycle_samples//4):
            raise ValueError('equal one-dimensional pilot windows of 8192 to 262144 samples are required')
        if not np.isfinite(a).all() or not np.isfinite(b).all():
            raise ValueError('pilot I/Q samples must be finite')
        if start_sample is not None and (not math.isfinite(float(start_sample)) or start_sample < 0):
            raise ValueError('start_sample must be finite and nonnegative')
        a, b = a-a.mean(), b-b.mean()
        result = dict(schema_version=1,method='known_periodic_pilot_common_template',
            sample_rate_hz=fs,center_frequency_hz=center,frequency_hz=frequency,
            bandwidth_hz=self._occupied_hz[1]-self._occupied_hz[0],sample_count=len(a),
            duration_s=len(a)/fs,phase_rad=None,phase_deg=None,coherence=0.0,
            phase_spread_deg=180.0,phase_sigma_deg=180.0,pilot_detected=False,detected=False,
            pilot_match_left=0.0,pilot_match_right=0.0,pilot_envelope_score=0.0,pilot_peak_ratio=0.0,
            pilot_cfo_hz=None,pilot_timing_samples=None,pilot_repeat_period_s=self.repeat_period_s,
            pilot_waveform_sha256=self.waveform_sha256,pilot_cross_spectrum=None,
            pilot_timing_label='waveform phase modulo repeat period; not time of flight',
            range_m=None,quality_reasons=[],phase_convention='right_times_conjugate_left',
            power_left=float(np.mean(abs(a)**2)),power_right=float(np.mean(abs(b)**2)),
            start_sample=None if start_sample is None else float(start_sample),
            limitation='Periodic pilot timing combines unknown transmit time and propagation; absolute range is unavailable.')
        timing, score, ratio = self._timing(a)
        result.update(pilot_envelope_score=score,pilot_peak_ratio=ratio)
        if score < MIN_ENVELOPE_SCORE or ratio < MIN_PEAK_RATIO:
            result['quality_reasons']=['pilot_code_not_detected' if score < MIN_ENVELOPE_SCORE else 'ambiguous_pilot_timing']
            return result
        template = self._segment(timing,len(a))
        carrier = self._carrier(a,template,frequency-center)
        cfo = carrier-(frequency-center)
        common = template*np.exp(2j*np.pi*carrier*np.arange(len(a))/fs)
        energy = float(np.vdot(common,common).real)
        coefficients = [np.vdot(common,v)/math.sqrt(max(energy*float(np.vdot(v,v).real),1e-24)) for v in (a,b)]
        matches = [float(min(1,abs(v))) for v in coefficients]
        result.update(pilot_match_left=matches[0],pilot_match_right=matches[1],
                      pilot_cfo_hz=cfo,pilot_timing_samples=timing,peak_frequency_hz=frequency+cfo)
        if min(matches) < MIN_COMPLEX_MATCH or abs(cfo) > self.max_cfo_hz:
            result['quality_reasons']=['pilot_complex_match_failed']
            return result
        block=2048;groups=len(a)//block
        ca,cb=[(v[:groups*block]*common[:groups*block].conj()).reshape(groups,block).sum(axis=1) for v in (a,b)]
        cross=cb*ca.conj()
        phase=float(np.angle(coefficients[1]*coefficients[0].conjugate()))
        coherence=float(min(1,abs(cross.sum())/math.sqrt(max(float(np.vdot(ca,ca).real*np.vdot(cb,cb).real),1e-24))))
        spread=float(np.degrees(np.sqrt(np.average(np.angle(cross*np.exp(-1j*phase))**2,weights=abs(cross)))))
        reasons=[]
        if coherence < MIN_PAIR_COHERENCE: reasons.append('low_pilot_pair_coherence')
        if spread > MAX_PHASE_SPREAD_DEG: reasons.append('unstable_pilot_relative_phase')
        result.update(pilot_detected=True,detected=not reasons,phase_rad=phase,phase_deg=math.degrees(phase),
                      coherence=coherence,phase_spread_deg=spread,phase_sigma_deg=spread,
                      integrated_blocks=groups,quality_reasons=reasons,
                      pilot_cross_spectrum=self._cross_spectrum(a,b,template,carrier,center))
        return result

    match = measure_pair
