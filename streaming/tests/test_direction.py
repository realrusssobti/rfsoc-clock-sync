import copy
import math
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from coherent_rx.direction import C, bearing_candidates, estimate_bearings, make_calibration, measure_pair


FS = 5e6
RF = 915e6
CENTER = RF-200000
CONTEXT = {'left': {'node_id': 1, 'epoch_id': 91, 'config_id': 7, 'channel': 1},
           'right': {'node_id': 2, 'epoch_id': 57, 'config_id': 7, 'channel': 1}}


def pair(angle, spacing, instrument=.62, broadband=False, sign=1, snr=30, seed=45):
    """Analytic I+jQ from a rightward source leads on the right receiver."""
    rng = np.random.default_rng(seed)
    n = 65536
    t = np.arange(n)/FS
    if broadband:
        f = np.fft.fftfreq(n, 1/FS)
        spectrum = rng.normal(size=n)+1j*rng.normal(size=n)
        spectrum[abs(f-200000)>40000] = 0
        source = np.fft.ifft(spectrum)
        source /= np.sqrt(np.mean(abs(source)**2))
    else:
        source = np.exp(2j*np.pi*200000*t)
    phi = instrument+2*np.pi*RF*spacing/C*np.sin(np.deg2rad(angle))
    noise_scale = math.sqrt(10**(-snr/10)/2)
    a = source+noise_scale*(rng.normal(size=n)+1j*rng.normal(size=n))
    b = 1.4*source*np.exp(1j*sign*phi)+noise_scale*(rng.normal(size=n)+1j*rng.normal(size=n))
    return a, b


def measurement(angle, spacing, **kwargs):
    return measure_pair(*pair(angle, spacing, **kwargs), sample_rate_hz=FS,
                        center_frequency_hz=CENTER, frequency_hz=RF)


def calibrate(spacing, **kwargs):
    return make_calibration(measurement(0, spacing), known_bearing_deg=0,
                            spacing_m=spacing, context=CONTEXT,
                            alignment_delay_samples=1234.25, now=100, **kwargs)


def bearings(m, spacing, calibration, **kwargs):
    return estimate_bearings(m, spacing_m=spacing, context=CONTEXT,
                             alignment_delay_samples=1234.25,
                             calibration=calibration, now=101, **kwargs)


class DirectionTests(unittest.TestCase):
    def test_known_right_source_and_back_front_ambiguity(self):
        spacing = C/RF*.45
        result = bearings(measurement(32, spacing), spacing, calibrate(spacing))
        self.assertTrue(result['valid'])
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(len(result['candidates']), 2)
        self.assertAlmostEqual(result['candidates'][0]['bearing_deg'], 32, delta=.1)
        self.assertAlmostEqual(result['candidates'][1]['bearing_deg'], 148, delta=.1)
        self.assertGreater(result['candidates'][0]['direction_x'], 0)
        self.assertIsNone(result['range_m'])

    def test_broadband_left_bearing_preserves_unknown_emitter_phase(self):
        spacing = .12
        result = bearings(measurement(-24, spacing, broadband=True), spacing, calibrate(spacing))
        self.assertAlmostEqual(result['candidates'][0]['bearing_deg'], -24, delta=.2)
        # A per-target complex gain normalization would incorrectly yield zero.
        self.assertGreater(abs(result['geometric_phase_deg']), 40)

    def test_full_spatial_aliases_in_two_metre_setup(self):
        spacing = 2.0
        result = bearings(measurement(19, spacing), spacing, calibrate(spacing))
        self.assertTrue(result['spatial_alias_risk'])
        self.assertGreater(len(result['candidates']), 20)
        self.assertLess(min(abs(x['bearing_deg']-19) for x in result['candidates']), .1)
        self.assertGreater(result['far_field_distance_m'], 24)
        self.assertTrue(result['range_unknown'])

    def test_known_off_broadside_geometry_is_not_zeroed(self):
        spacing = .13
        cal = make_calibration(measurement(20, spacing), known_bearing_deg=20,
                               spacing_m=spacing, context=CONTEXT,
                               alignment_delay_samples=1234.25, now=100)
        result = bearings(measurement(-10, spacing), spacing, cal)
        self.assertAlmostEqual(result['candidates'][0]['bearing_deg'], -10, delta=.1)

    def test_spherical_calibrator_removes_exact_known_path_difference(self):
        spacing, distance, angle = 2.0, 2.5, 35
        path = math.sqrt(distance**2+spacing**2/4+distance*spacing*math.sin(math.radians(angle)))-math.sqrt(distance**2+spacing**2/4-distance*spacing*math.sin(math.radians(angle)))
        m = measurement(0, spacing)
        m['phase_rad'] = .62+2*math.pi*RF/C*path
        cal = make_calibration(m, known_bearing_deg=angle, known_source_range_m=distance,
                               spacing_m=spacing, context=CONTEXT,
                               alignment_delay_samples=1234.25, now=100)
        self.assertAlmostEqual(cal['instrument_phase_rad'], .62, delta=1e-8)
        self.assertEqual(cal['geometry_model'], 'spherical_known_range')

    def test_calibration_gates_spectrum_only_until_known_reference(self):
        m = measurement(20, .1)
        result = bearings(m, .1, None)
        self.assertEqual(result['status'], 'uncalibrated')
        self.assertEqual(result['candidates'], [])
        self.assertGreater(len(m['spectrum']['frequency_hz']), 16)
        self.assertGreater(m['spectral_contrast_db'], 20)

    def test_expiration_and_all_configuration_bindings(self):
        m, cal = measurement(10, .1), calibrate(.1)
        args = dict(spacing_m=.1, context=CONTEXT, alignment_delay_samples=1234.25, calibration=cal)
        self.assertEqual(estimate_bearings(m, now=131, **args)['status'], 'calibration_expired')
        self.assertEqual(estimate_bearings(m, now=99, **args)['status'], 'calibration_expired')
        for key, value in [('spacing_m',.11), ('alignment_delay_samples',1234.5), ('phase_sign',-1)]:
            altered=dict(args);altered[key]=value
            self.assertEqual(estimate_bearings(m, now=101, **altered)['status'], 'calibration_mismatch')
        ctx=copy.deepcopy(CONTEXT);ctx['right']['epoch_id']+=1
        self.assertEqual(estimate_bearings(m, now=101, **dict(args,context=ctx))['status'],'calibration_mismatch')
        for key in ['frequency_hz','center_frequency_hz','bandwidth_hz','sample_rate_hz']:
            changed=dict(m);changed[key]+=1
            self.assertEqual(estimate_bearings(changed,now=101,**args)['status'],'calibration_mismatch')

    def test_noise_and_zero_do_not_produce_a_bearing(self):
        rng=np.random.default_rng(19)
        for a,b in [(rng.normal(size=65536)+1j*rng.normal(size=65536),rng.normal(size=65536)+1j*rng.normal(size=65536)),(np.zeros(65536),np.zeros(65536))]:
            m=measure_pair(a,b,sample_rate_hz=FS,center_frequency_hz=CENTER,frequency_hz=RF)
            self.assertFalse(m['detected'])
            self.assertEqual(bearings(m,.1,calibrate(.1))['status'],'insufficient_signal')
            with self.assertRaisesRegex(ValueError,'stable coherent'):
                make_calibration(m,known_bearing_deg=0,spacing_m=.1,context=CONTEXT,alignment_delay_samples=0)

    def test_same_fft_noise_is_not_reported_perfectly_coherent(self):
        rng=np.random.default_rng(18)
        m=measure_pair(rng.normal(size=4096),rng.normal(size=4096),sample_rate_hz=FS,center_frequency_hz=CENTER,frequency_hz=RF)
        self.assertEqual(m['integrated_blocks'],8)
        self.assertLess(m['coherence'],.5)

    def test_dc_offset_does_not_masquerade_as_a_source(self):
        a=np.full(65536,100+3j);b=np.full(65536,40-50j)
        m=measure_pair(a,b,sample_rate_hz=FS,center_frequency_hz=RF,frequency_hz=RF)
        self.assertFalse(m['detected'])

    def test_phase_sign_is_explicit(self):
        spacing=.12
        m0=measurement(0,spacing,sign=-1)
        cal=make_calibration(m0,known_bearing_deg=0,spacing_m=spacing,context=CONTEXT,
                             alignment_delay_samples=1234.25,now=100,phase_sign=-1)
        result=bearings(measurement(30,spacing,sign=-1),spacing,cal,phase_sign=-1)
        self.assertAlmostEqual(result['candidates'][0]['bearing_deg'],30,delta=.1)

    def test_endfire_deduplication_and_impossible_phase(self):
        result=bearing_candidates(math.pi,spacing_m=C/RF/2,frequency_hz=RF)
        self.assertEqual(sorted(round(x['bearing_deg']) for x in result),[-90,90])
        self.assertEqual(bearing_candidates(math.pi,spacing_m=C/RF/8,frequency_hz=RF),[])
        with self.assertRaises(ValueError):bearing_candidates(0,spacing_m=0,frequency_hz=RF)
        with self.assertRaises(ValueError):bearing_candidates(float('nan'),spacing_m=.1,frequency_hz=RF)
        with self.assertRaises(ValueError):measure_pair(*pair(0,.1),sample_rate_hz=FS,center_frequency_hz=RF-1e6,frequency_hz=RF)


if __name__=='__main__':
    unittest.main()
