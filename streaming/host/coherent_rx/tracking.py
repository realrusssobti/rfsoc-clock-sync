"""Short-horizon phase prediction from an already delay-aligned common pilot.

Training and application are separate: applying a predictor never observes the
reference receiver's held-out samples. This corrects residual phase wander; it
cannot establish epoch alignment, correct sample-rate drift, or synchronize RF
hardware. The caller must first establish unambiguous broadband pilot delay.
"""
from __future__ import annotations
import math
from .protocol import StreamError


def fit_phase_predictor(reference, target, sample_rate: float, block_samples: int = 2000) -> dict:
    import numpy as np
    a, b = np.asarray(reference, complex), np.asarray(target, complex)
    if a.ndim != 1 or a.shape != b.shape or len(a) < 4096:
        raise ValueError('equal one-dimensional training arrays of at least 4096 samples required')
    if not np.isfinite(a).all() or not np.isfinite(b).all() or not math.isfinite(sample_rate) or sample_rate <= 0:
        raise ValueError('finite samples and positive sample rate required')
    if type(block_samples) is not int or block_samples < 32 or len(a) // block_samples < 8:
        raise ValueError('at least eight integration blocks of at least 32 samples required')
    da, db = complex(a.mean()), complex(b.mean())
    a, b = a - da, b - db
    pa, pb = float(np.mean(abs(a)**2)), float(np.mean(abs(b)**2))
    if min(pa, pb) <= 0:
        raise StreamError('training pilot has no signal energy')
    groups = len(a) // block_samples
    products = (b[:groups*block_samples] * a[:groups*block_samples].conj()).reshape(groups, block_samples).sum(axis=1)
    positions = np.arange(groups) * block_samples + (block_samples - 1) / 2
    phase = np.unwrap(np.angle(products))
    slope, intercept = np.polyfit(positions, phase, 1, w=np.sqrt(abs(products)))
    residual = float(np.sqrt(np.mean((phase - (positions*slope + intercept))**2)))
    corrected = b * np.exp(-1j*(np.arange(len(b))*slope+intercept))
    coherence = float(abs(np.vdot(a, corrected))/math.sqrt(np.vdot(a,a).real*np.vdot(corrected,corrected).real))
    if coherence < 0.8 or residual > 0.2:
        raise StreamError(f'unreliable phase training: coherence={coherence:.4f}, phase RMS={residual:.4f}')
    return dict(schema_version=1, training_samples=len(a), sample_rate_hz=sample_rate,
                target_dc=[db.real, db.imag], reference_dc=[da.real, da.imag],
                amplitude_ratio=math.sqrt(pb/pa), phase_rad_at_training_start=float(intercept),
                phase_rad_per_sample=float(slope), frequency_offset_hz=float(slope*sample_rate/(2*math.pi)),
                training_coherence=coherence, training_phase_rms_rad=residual,
                max_prediction_samples=len(a))


def apply_phase_predictor(target, predictor: dict, start_offset: int):
    """Apply to held-out samples following training, with a bounded horizon.

    start_offset is relative to the first training sample. Output is DC-removed
    and amplitude-normalized to the reference training window.
    """
    import numpy as np
    b = np.asarray(target, complex)
    n = predictor['training_samples']
    if type(start_offset) is not int or start_offset < n or start_offset + len(b) > n + predictor['max_prediction_samples']:
        raise ValueError('application must be after training and within its prediction horizon')
    if b.ndim != 1 or not len(b) or not np.isfinite(b).all():
        raise ValueError('finite nonempty one-dimensional target samples required')
    phase = predictor['phase_rad_at_training_start'] + (start_offset + np.arange(len(b))) * predictor['phase_rad_per_sample']
    return (b - complex(*predictor['target_dc'])) * np.exp(-1j*phase) / predictor['amplitude_ratio']
