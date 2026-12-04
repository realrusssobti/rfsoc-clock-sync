"""Known-code tracking tests; no radio access or transmission."""
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'host'))
from coherent_rx.pilot_tracking import PilotMatcher
from coherent_rx.calibration import interpolate


class PilotTrackingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.matcher=PilotMatcher()
        cls.count=65536
        cls.time=np.arange(cls.count)/5e6

    def measure(self,a,b,**kwargs):
        return self.matcher.measure_pair(a,b,center_frequency_hz=2_399_800_000,
                                         frequency_hz=2_400_000_000,**kwargs)

    def pilot(self,first=47823.3,cfo=0.0):
        return self.matcher.reference_window(first,self.count,baseband_offset_hz=200000+cfo)

    def wrong_code(self,seed=48):
        rng=np.random.default_rng(seed)
        raw=rng.normal(size=self.count)+1j*rng.normal(size=self.count)
        frequency=np.fft.fftfreq(self.count,1/5e6)
        transformed=np.fft.fft(raw)
        transformed[(abs(frequency)>400000)|(abs(frequency)<20000)]=0
        values=np.fft.ifft(transformed)*np.exp(2j*np.pi*200000*self.time)
        return values/np.sqrt(np.mean(abs(values)**2))

    def test_known_code_with_common_cfo_preserves_spatial_phase(self):
        for cfo in (-30000.0,0.0,27500.0):
            with self.subTest(cfo=cfo):
                a=self.pilot(cfo=cfo);phase=.73
                result=self.measure(a,1.8*a*np.exp(1j*phase))
                self.assertTrue(result['detected'])
                self.assertTrue(result['pilot_detected'])
                self.assertGreater(result['pilot_match_left'],.99)
                self.assertGreater(result['pilot_match_right'],.99)
                self.assertGreater(result['pilot_peak_ratio'],2)
                self.assertAlmostEqual(result['phase_rad'],phase,places=9)
                self.assertLess(abs(result['pilot_cfo_hz']-cfo),2)
                self.assertLess(result['phase_spread_deg'],.001)
                self.assertIsNone(result['range_m'])
                self.assertIn('not time of flight',result['pilot_timing_label'])
                json.dumps(result,allow_nan=False)

    def test_repeating_pilot_wraps_without_inventing_transmit_time(self):
        first=self.matcher._cycle_samples-32000.25
        a=self.pilot(first=first,cfo=15000)
        result=self.measure(a,a*np.exp(-.4j),start_sample=3_000_000_000)
        self.assertTrue(result['detected'])
        error=(result['pilot_timing_samples']-first+self.matcher._cycle_samples/2)%self.matcher._cycle_samples-self.matcher._cycle_samples/2
        self.assertLess(abs(error),.1)
        self.assertEqual(result['start_sample'],3e9)
        self.assertAlmostEqual(result['pilot_repeat_period_s'],.4194304)
        self.assertIsNone(result['range_m'])

    def test_cw_and_wrong_broadband_code_are_rejected_even_when_mutually_coherent(self):
        rng=np.random.default_rng(918)
        tone=np.exp(2j*np.pi*200000*self.time)
        noisy_tone=10*tone+.001*(rng.normal(size=self.count)+1j*rng.normal(size=self.count))
        for signal in (tone,noisy_tone,self.wrong_code(),100*self.wrong_code(29)):
            with self.subTest(power=float(np.mean(abs(signal)**2))):
                result=self.measure(signal,signal*np.exp(.6j))
                self.assertFalse(result['pilot_detected'])
                self.assertFalse(result['detected'])
                self.assertIsNone(result['phase_rad'])
                self.assertIsNone(result['pilot_cross_spectrum'])
                self.assertTrue(result['quality_reasons'])

    def test_left_code_detection_does_not_authorize_an_unmatched_right_receiver(self):
        a=self.pilot(cfo=-22000)
        result=self.measure(a,self.wrong_code())
        self.assertGreater(result['pilot_envelope_score'],.9)
        self.assertFalse(result['pilot_detected'])
        self.assertIn('pilot_complex_match_failed',result['quality_reasons'])
        self.assertIsNone(result['phase_rad'])

    def test_modulated_wrong_phase_code_cannot_pass_just_by_matching_envelope(self):
        a=self.pilot()
        rng=np.random.default_rng(331)
        # Exact intensity envelope but unrelated complex symbol phase.
        fake=a*np.exp(1j*rng.uniform(-np.pi,np.pi,self.count))
        result=self.measure(fake,fake*np.exp(.5j))
        self.assertGreater(result['pilot_envelope_score'],.9)
        self.assertFalse(result['pilot_detected'])
        self.assertIn('pilot_complex_match_failed',result['quality_reasons'])

    def test_strong_interference_does_not_create_a_false_phase(self):
        a=self.pilot(cfo=20000)
        noise=self.wrong_code(718)
        result=self.measure(a+20*noise,a*np.exp(.4j)+20*noise*np.exp(-1.8j))
        self.assertFalse(result['pilot_detected'])
        self.assertIsNone(result['phase_rad'])

    def test_small_pilot_clock_error_is_tolerated(self):
        positions=47823.3+np.arange(self.count)*(2499999/2500000)
        integer=positions.astype(np.int64);fraction=positions-integer
        template=self.matcher._template
        a=((1-fraction)*template[integer]+fraction*template[integer+1])*np.exp(2j*np.pi*175000*self.time)
        result=self.measure(a,a*np.exp(.8j))
        self.assertTrue(result['detected'])
        self.assertGreater(result['pilot_match_left'],.99)
        self.assertAlmostEqual(result['phase_rad'],.8,places=9)

    def test_motion_phase_and_new_sample_delay_are_not_fitted_away(self):
        first=47823.3;carrier=178000;phase=.9;delay=.35
        a=self.matcher.reference_window(first,self.count,baseband_offset_hz=carrier)
        original=self.measure(a,a*np.exp(.2j))
        b=self.matcher.reference_window(first-delay,self.count,baseband_offset_hz=carrier)*np.exp(1j*phase)
        moved=self.measure(a,b)
        self.assertTrue(moved['detected'])
        expected=phase-2*np.pi*carrier*delay/5e6
        self.assertAlmostEqual(moved['phase_rad'],expected,delta=.01)
        self.assertGreater(abs(moved['phase_rad']-original['phase_rad']),.5)
        # This is a left-only pilot timing, so motion at right cannot change it.
        self.assertEqual(original['pilot_timing_samples'],moved['pilot_timing_samples'])
        self.assertEqual(original['pilot_cfo_hz'],moved['pilot_cfo_hz'])

    def test_unaligned_right_is_rejected_instead_of_silently_realigned(self):
        a=self.pilot(first=100000.3)
        b=self.pilot(first=100100.3)*np.exp(.7j)
        result=self.measure(a,b)
        self.assertFalse(result['pilot_detected'])
        self.assertIsNone(result['phase_rad'])

    def test_cross_spectrum_reports_block_scatter_and_correct_phase_slope(self):
        first=47823.3;carrier=200000;phase=.9;delay=.35
        a=self.matcher.reference_window(first,self.count,baseband_offset_hz=carrier)
        b=self.matcher.reference_window(first-delay,self.count,baseband_offset_hz=carrier)*np.exp(1j*phase)
        result=self.measure(a,b);spectrum=result['pilot_cross_spectrum']
        self.assertEqual(spectrum['method'],'pilot_matched_cross_spectrum')
        f=np.asarray(spectrum['rf_frequency_hz'])-2_399_800_000
        measured=np.unwrap(spectrum['phase_rad'])
        expected=phase-2*np.pi*f*delay/5e6
        self.assertLess(np.sqrt(np.mean((measured-expected)**2)),.003)
        self.assertLessEqual(len(f),180)
        self.assertEqual(len(spectrum['block_phase_rad']),16)
        blocks=np.asarray(spectrum['block_phase_rad'])
        expected_scatter=np.sqrt(np.mean(np.angle(np.exp(1j*(blocks-measured)))**2,axis=0))
        np.testing.assert_allclose(spectrum['phase_sigma_rad'],expected_scatter)

    def test_saved_live_pilots_match_with_expected_pluto_cfo(self):
        directory=Path(__file__).resolve().parents[2]/'bench-artifacts/2026-12-03-emitter-map'
        if not (directory/'915-iq-window.npz').exists():
            self.skipTest('optional local bench captures unavailable')
        for band,expected_cfo in [('915',-11143.2),('2400',-29659.5)]:
            with self.subTest(band=band),np.load(directory/(band+'-iq-window.npz')) as recording:
                metadata=json.loads(str(recording['metadata']))
                result=self.matcher.measure_pair(recording['left'],recording['right'],
                    center_frequency_hz=metadata['calibration']['center_frequency_hz'],
                    frequency_hz=metadata['settings']['frequency_hz'])
                self.assertTrue(result['detected'])
                self.assertGreater(min(result['pilot_match_left'],result['pilot_match_right']),.98)
                self.assertAlmostEqual(result['pilot_cfo_hz'],expected_cfo,delta=2)
                self.assertLess(result['phase_spread_deg'],1)
                self.assertGreater(len(result['pilot_cross_spectrum']['rf_frequency_hz']),100)

    def test_corrupted_waveform_is_rejected(self):
        directory=Path(__file__).resolve().parents[1]/'host/coherent_rx/data'
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'bad.iq16';path.write_bytes(b'not the pilot')
            with self.assertRaisesRegex(ValueError,'SHA-256'):
                PilotMatcher(path,directory/'manifest.json')

    def alignment(self,a,b,**kwargs):
        return self.matcher.estimate_alignment(a,b,start_a=1_000_000,start_b=2_000_000,
            center_frequency_hz=2_399_800_000,frequency_hz=2_400_000_000,**kwargs)

    def test_known_source_alignment_recovers_epoch_map_without_phase_correction(self):
        first=200000.3;phase=.8
        for delay in (1234.375,-2300.2):
            with self.subTest(delay=delay):
                a=self.pilot(first=first,cfo=-29000)
                b=self.pilot(first=first-delay,cfo=-29000)*np.exp(1j*phase)
                result=self.alignment(a,b)
                self.assertAlmostEqual(result['target_minus_reference_samples'],1_000_000+delay,delta=.1)
                self.assertFalse(result['phase_correction_applied'])
                self.assertTrue(result['calibration_only'])
                start=result['reference_valid_start']-1_000_000;count=32768
                aligned=interpolate(b,start+result['local_delay_samples'],count)
                measurement=self.measure(a[start:start+count],aligned)
                self.assertTrue(measurement['detected'])
                self.assertAlmostEqual(measurement['phase_rad'],phase,delta=.02)
                self.assertGreater(result['quality']['left_code_match'],.99)
                self.assertGreater(result['quality']['right_code_match'],.99)
                json.dumps(result,allow_nan=False)

    def test_known_source_alignment_tolerates_different_receiver_responses(self):
        first=200000.3;delay=1234.375;carrier=180000;phase=.8
        a=self.matcher.reference_window(first,self.count,baseband_offset_hz=carrier)
        template=self.matcher._segment(first-delay,self.count)
        frequency=np.fft.fftfreq(self.count,1/5e6)
        # Deliberately very different gains in the two occupied sidebands.
        # Raw sample coherence is about .74, below the old .95 alignment gate.
        shaped=np.fft.ifft(np.fft.fft(template)*np.where(frequency>0,2.0,.1))
        b=shaped*np.exp(2j*np.pi*carrier*(first-delay+np.arange(self.count))/5e6+1j*phase)
        result=self.alignment(a,b)
        self.assertAlmostEqual(result['local_delay_samples'],delay,delta=.2)
        self.assertGreater(result['quality']['right_code_match'],.6)
        self.assertLess(result['quality']['right_code_match'],.8)
        start=result['reference_valid_start']-1_000_000;count=32768
        aligned=interpolate(b,start+result['local_delay_samples'],count)
        measurement=self.measure(a[start:start+count],aligned)
        self.assertTrue(measurement['detected'])
        self.assertAlmostEqual(measurement['phase_rad'],phase,delta=.04)

    def test_calibration_alignment_wraps_the_pilot_period(self):
        first=12.3;delay=1016.375
        a=self.pilot(first=first,cfo=20000)
        b=self.pilot(first=first-delay+self.matcher._cycle_samples,cfo=20000)
        result=self.alignment(a,b)
        self.assertAlmostEqual(result['local_delay_samples'],delay,delta=.1)

    def test_calibration_alignment_rejects_out_of_bound_or_period_ambiguous_delays(self):
        a=self.pilot(first=200000.3);b=self.pilot(first=199000.3)
        with self.assertRaisesRegex(ValueError,'outside the bounded'):
            self.alignment(a,b,max_delay=500)
        with self.assertRaisesRegex(ValueError,'half the pilot period'):
            self.alignment(a,b,max_delay=self.matcher._cycle_samples//2)

    def test_calibration_alignment_requires_known_code_in_each_receiver(self):
        a=self.pilot();tone=np.exp(2j*np.pi*200000*self.time)
        for b in (tone,self.wrong_code()):
            with self.assertRaisesRegex(ValueError,'right calibration requires'):
                self.alignment(a,b)

    def test_invalid_input_and_zero_signal(self):
        for a,b in ((np.zeros(100),np.zeros(100)),(np.zeros(8192),np.zeros(8193)),
                    (np.full(8192,np.nan),np.zeros(8192))):
            with self.assertRaises(ValueError):self.measure(a,b)
        result=self.measure(np.zeros(8192),np.zeros(8192))
        self.assertFalse(result['pilot_detected'])
        json.dumps(result,allow_nan=False)
        with self.assertRaises(ValueError):self.measure(self.pilot(),self.pilot(),sample_rate_hz=1e6)


if __name__=='__main__':
    unittest.main()
