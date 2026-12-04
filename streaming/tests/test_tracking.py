import unittest
import numpy as np
from coherent_rx.tracking import fit_phase_predictor, apply_phase_predictor
from coherent_rx.protocol import StreamError


class TrackingTests(unittest.TestCase):
    def test_predicts_disjoint_pilot_without_observing_reference_test_samples(self):
        rng = np.random.default_rng(73)
        n = 100000
        a = rng.normal(size=2*n) + 1j*rng.normal(size=2*n)
        t = np.arange(2*n)/5e6
        b = 1.7*a*np.exp(1j*(0.7 + 2*np.pi*(0.8*t + 0.2*t*t))) + (2-3j)
        model = fit_phase_predictor(a[:n], b[:n], 5e6)
        corrected = apply_phase_predictor(b[n:], model, n)
        reference = a[n:] - complex(*model['reference_dc'])
        error = np.sqrt(np.mean(abs(corrected-reference)**2)/np.mean(abs(reference)**2))
        self.assertLess(error, 0.015)
        with self.assertRaises(ValueError):
            apply_phase_predictor(b[n:], model, n-1)
        with self.assertRaises(ValueError):
            apply_phase_predictor(b[n:], model, n+1)

    def test_rejects_unrelated_noise(self):
        rng = np.random.default_rng(19)
        a = rng.normal(size=20000)+1j*rng.normal(size=20000)
        b = rng.normal(size=20000)+1j*rng.normal(size=20000)
        with self.assertRaises(StreamError):
            fit_phase_predictor(a, b, 5e6)

if __name__ == '__main__':
    unittest.main()
