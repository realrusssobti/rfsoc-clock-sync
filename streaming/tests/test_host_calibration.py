import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from coherent_rx.calibration import apply_file, calibrate_files, estimate
from coherent_rx.protocol import END, StreamError, encode_manifest
from coherent_rx.recording import export_iq, read_window
from test_host_protocol import manifest, frame


def pilots(n=65536, delay=13.375, cfo=2.3, gain=0.8 * np.exp(0.7j), rate=1e6):
    rng = np.random.default_rng(815)
    padded = n + 2048
    freqs = np.fft.fftfreq(padded)
    spectrum = rng.normal(size=padded) + 1j * rng.normal(size=padded)
    spectrum[np.abs(freqs) > .18] = 0
    source = np.fft.ifft(spectrum)
    source *= 4000 / np.sqrt(np.mean(abs(source) ** 2))
    target = np.fft.ifft(np.fft.fft(source) * np.exp(-2j * np.pi * freqs * delay))
    source = source[1024:1024 + n]
    target = target[1024:1024 + n] * gain * np.exp(2j * np.pi * cfo * np.arange(n) / rate)
    return source, target


def write_iq(path, samples, node, epoch=23):
    m = manifest(node_id=node, epoch_id=epoch, sample_rate_num=1000000, channel_mask=1)
    assert len(samples) % 4096 == 0
    out = bytearray(encode_manifest(m))
    for sequence, offset in enumerate(range(0, len(samples), 4096)):
        part = samples[offset:offset + 4096]
        iq = np.column_stack((part.real, part.imag)).round().astype('<i2')
        out += frame(m, sequence=sequence).pack() + iq.tobytes()
    out += frame(m, sequence=len(samples) // 4096, count=0, flags=END).pack()
    path.write_bytes(out)


class CalibrationTests(unittest.TestCase):
    def test_fractional_delay_gain_frequency(self):
        a, b = pilots()
        result = estimate(a, b, 1e6, 128)
        self.assertAlmostEqual(result['target_minus_reference_samples'], 13.375, delta=.025)
        self.assertAlmostEqual(result['target_frequency_offset_hz'], 2.3, delta=.02)
        gain = complex(*result['gain_at_target_sample_zero'])
        self.assertAlmostEqual(abs(gain), .8, delta=.005)
        self.assertAlmostEqual(np.angle(gain), .7, delta=.015)
        self.assertGreater(result['quality']['coherence'], .999)

    def test_negative_delay_and_independent_window_indices(self):
        a, b = pilots(delay=-21.23, cfo=-1.1)
        result = estimate(a, b, 1e6, 128, start_a=10000, start_b=71000)
        self.assertAlmostEqual(result['target_minus_reference_samples'], 61000 - 21.23, delta=.025)
        self.assertAlmostEqual(result['target_frequency_offset_hz'], -1.1, delta=.02)

    def test_rejects_tone_and_ambiguous_repetition(self):
        n = np.arange(32768)
        tone = np.exp(2j * np.pi * .13 * n)
        with self.assertRaisesRegex(StreamError, 'broadband'):
            estimate(tone, tone * 1j, 1e6, 128)
        rng = np.random.default_rng(42)
        repeat = np.tile(rng.normal(size=64) + 1j * rng.normal(size=64), 512)
        with self.assertRaisesRegex(StreamError, 'ambiguous|boundary'):
            estimate(repeat, np.roll(repeat, 5), 1e6, 256)
        with self.assertRaises(StreamError):
            estimate(rng.normal(size=32768), rng.normal(size=32768), 1e6, 128)

    def test_rejects_search_boundary(self):
        a, b = pilots(delay=128, cfo=0)
        with self.assertRaisesRegex(StreamError, 'boundary'):
            estimate(a, b, 1e6, 128)

    def test_independent_epochs_broadband_pilot_then_narrowband_payload(self):
        # Independent capture starts combine epoch skew and path delay. Calibrate
        # only the broadband section, then explicitly extrapolate onto a tone.
        a, _ = pilots(cfo=0)
        n = np.arange(len(a))
        a[len(a)//2:] = 4000 * np.exp(2j * np.pi * .071 * n[len(a)//2:])
        delay, cfo, gain = 127.25, 2.3, .8 * np.exp(.7j)
        b = np.fft.ifft(np.fft.fft(a) * np.exp(-2j * np.pi * np.fft.fftfreq(len(a)) * delay))
        b *= gain * np.exp(2j * np.pi * cfo * n / 1e6)
        with tempfile.TemporaryDirectory() as tmp:
            pa, pb = Path(tmp) / 'a.crx', Path(tmp) / 'b.crx'
            write_iq(pa, a, 1, epoch=555)
            write_iq(pb, b, 2, epoch=9876543210)
            cal = calibrate_files(pa, pb, 10000, 10200, 16384, 0, 0, 256)
            self.assertAlmostEqual(cal['target_minus_reference_samples'], delay, delta=.03)
            self.assertNotEqual(cal['reference']['epoch_id'], cal['target']['epoch_id'])
            with self.assertRaises(StreamError):
                apply_file(pb, cal, 40000, 10000)
            aligned, metadata = apply_file(pb, cal, 40000, 10000, allow_extrapolation=True)
            _, reference = read_window(pa, 40000, 10000)
            self.assertTrue(metadata['extrapolated'])
            error = np.sqrt(np.mean(abs(aligned-reference)**2) / np.mean(abs(reference)**2))
            self.assertLess(error, .02)

    def test_file_calibration_and_apply_and_export(self):
        a, b = pilots()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pa, pb = root / 'a.crx', root / 'b.crx'
            write_iq(pa, a, node=1)
            write_iq(pb, b, node=2, epoch=24)
            cal = calibrate_files(pa, pb, 0, 0, len(a), 0, 0, 128)
            values, metadata = apply_file(pb, cal, 1000, 10000)
            _, expected = read_window(pa, 1000, 10000)
            error = np.sqrt(np.mean(abs(values - expected) ** 2) / np.mean(abs(expected) ** 2))
            self.assertLess(error, .01)
            self.assertTrue(metadata['calibration_applied'])
            with self.assertRaisesRegex(StreamError, 'calibrated window'):
                apply_file(pb, cal, 0, 100)
            wrong = json.loads(json.dumps(cal))
            wrong['target']['epoch_id'] = 999
            with self.assertRaisesRegex(StreamError, 'different target epoch'):
                apply_file(pb, wrong, 1000, 100)
            export = root / 'window.iq'
            export_iq(pa, export, 4100, 100, 0)
            iq = np.fromfile(export, dtype='<i2').reshape(-1, 2)
            self.assertEqual(iq.shape, (100, 2))
            np.testing.assert_array_equal(iq[:, 0], np.rint(a[4100:4200].real).astype(np.int16))


if __name__ == '__main__':
    unittest.main()
