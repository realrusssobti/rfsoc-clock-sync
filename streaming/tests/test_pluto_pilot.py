"""Pluto pilot tests with mocked IIO devices; never open or transmit hardware."""
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import signal
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from coherent_rx import pluto_pilot as pilot


class Attribute:
    def __init__(self, value, events, name, readback=None):
        self._value, self.events, self.name, self.readback = value, events, name, readback
    @property
    def value(self):
        return self._value if self.readback is None else self.readback
    @value.setter
    def value(self, value):
        self.events.append((self.name, value))
        self._value = value


def hardware(*, serial=pilot.SERIAL, available='[325000000 1 3800000000]', readback=None,
             sample_rate_readback=None):
    events = []
    def attr(value, name, **kwargs):
        return Attribute(value, events, name, **kwargs)
    lo = SimpleNamespace(attrs={
        'powerdown': attr('1', 'powerdown'),
        'frequency': attr('915000000', 'frequency', readback=readback)})
    if available is not None:
        lo.attrs['frequency_available'] = attr(available, 'frequency_available')
    chan = SimpleNamespace(attrs={name: attr(value, name, readback=sample_rate_readback if name == 'sampling_frequency' else None) for name, value in
                           [('hardwaregain', '-60'), ('sampling_frequency', '2500000'),
                            ('rf_bandwidth', '1000000')]})
    channels = [SimpleNamespace(id=name, output=True, scan_element=True, enabled=False, attrs={})
                for name in ('voltage0', 'voltage1')]
    channels.append(SimpleNamespace(id='altvoltage0', output=True, scan_element=False,
                                    attrs={'scale': attr('1', 'dds_scale')}))
    tx = SimpleNamespace(channels=channels, sample_size=4)
    phy = SimpleNamespace(find_channel=lambda name, output: {'altvoltage1': lo, 'voltage0': chan}.get(name))
    ctx = SimpleNamespace(attrs={'hw_serial': serial}, set_timeout=mock.Mock(),
                          find_device=lambda name: {'ad9361-phy': phy, 'cf-ad9361-dds-core-lpc': tx}.get(name))
    buf = mock.Mock()
    buf.write.side_effect = len
    buf.push.side_effect = lambda: events.append(('push', None))
    buf.cancel.side_effect = lambda: events.append(('cancel', None))
    module = SimpleNamespace(Context=mock.Mock(return_value=ctx), Buffer=mock.Mock(return_value=buf))
    return module, lo, buf, events


def options(**values):
    return SimpleNamespace(**dict(dict(frequency_hz=915e6, seconds=.01, gain_db=-60,
                                      amplitude_scale=1, transmit=True, uri='mock:pluto',
                                      iio_python_path=None), **values))


@contextmanager
def waveform():
    raw = struct.pack('<hhhh', 1, -2, 8191, -8191)
    digest = hashlib.sha256(raw).hexdigest()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        manifest = dict(samples=2, sample_rate_hz=pilot.PILOT_SAMPLE_RATE_HZ, sha256=digest, lo_hz=915000000)
        (path / 'manifest.json').write_text(json.dumps(manifest))
        (path / 'pilot.iq16').write_bytes(raw)
        with mock.patch.object(pilot, 'PILOT_SAMPLES', 2), mock.patch.object(pilot, 'PILOT_SHA256', digest):
            yield path, manifest, raw


class PlutoPilotTests(unittest.TestCase):
    def test_loop_mutes_when_its_controller_exits(self):
        module,lo,buf,_=hardware()
        with mock.patch.object(pilot.os,'getppid',side_effect=[111,111,111,111,222]), \
             mock.patch.object(pilot.time,'sleep'), redirect_stdout(io.StringIO()), \
             self.assertRaisesRegex(RuntimeError,'controller exited'):
            pilot.transmit(options(loop=True),{'samples':2,'sample_rate_hz':2500000},bytearray(8),iio_module=module)
        self.assertEqual(lo.attrs['powerdown'].value,'1')
        buf.cancel.assert_called_once()
    def test_loop_refuses_to_start_after_expected_parent_is_gone(self):
        module,_,_,_=hardware()
        with mock.patch.object(pilot.os,'getppid',return_value=1), \
             self.assertRaisesRegex(RuntimeError,'controller exited'):
            pilot.transmit(options(loop=True,controller_pid=111),{},b'',iio_module=module)
        module.Context.assert_not_called()
    def test_frequency_and_duration_limits(self):
        for frequency in (325e6, 915e6, 2400e6, 3800e6):
            self.assertEqual(pilot.validate_frequency(frequency), frequency)
        for frequency in (324999999, 3800000001, 915000000.5, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                pilot.validate_frequency(frequency)
        for values in ({'seconds': 0}, {'seconds': 121}, {'seconds': float('nan')},
                       {'gain_db': 1}, {'gain_db': float('-inf')}):
            with self.assertRaises(ValueError):
                pilot.validate_options(options(**values))

    def test_original_waveform_is_verified_before_scaling(self):
        with waveform() as (path, manifest, raw):
            _, scaled = pilot.load_waveform(path, 4)
            self.assertEqual(struct.unpack('<hhhh', scaled), (4, -8, 32764, -32764))
            (path / 'pilot.iq16').write_bytes(raw[:-1])
            with self.assertRaisesRegex(RuntimeError, 'length, sample rate, or hash'):
                pilot.load_waveform(path)
            replacement = b'\0' * len(raw)
            (path / 'pilot.iq16').write_bytes(replacement)
            manifest['sha256'] = hashlib.sha256(replacement).hexdigest()
            (path / 'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaisesRegex(RuntimeError, 'hash mismatch'):
                pilot.load_waveform(path)

    def test_dry_run_uses_selected_frequency_without_importing_iio(self):
        with waveform() as (path, _, _), redirect_stdout(io.StringIO()) as output, \
             mock.patch.object(pilot.importlib, 'import_module') as imported:
            pilot.main(['--frequency-hz', '2400000000', '--waveform-dir', str(path)])
        imported.assert_not_called()
        plan = json.loads(output.getvalue())
        self.assertEqual(plan['lo_hz'], 2400000000)
        self.assertFalse(plan['transmit'])
        module, _, _, _ = hardware()
        with self.assertRaisesRegex(ValueError, '--transmit'):
            pilot.transmit(options(transmit=False), {}, b'', iio_module=module)
        module.Context.assert_not_called()

    def test_both_los_are_verified_before_rf_and_muted_before_buffer_cleanup(self):
        for frequency in (915000000, 2400000000):
            with self.subTest(frequency=frequency):
                module, lo, buf, events = hardware()
                with mock.patch.object(pilot.time, 'monotonic', side_effect=[0, 1]), redirect_stdout(io.StringIO()) as output:
                    pilot.transmit(options(frequency_hz=frequency),
                                   {'samples': 2, 'sample_rate_hz': 2500000}, bytearray(8), iio_module=module)
                self.assertEqual(lo.attrs['frequency'].value, str(frequency))
                self.assertEqual(lo.attrs['powerdown'].value, '1')
                self.assertLess(events.index(('frequency', str(frequency))), events.index(('push', None)))
                self.assertLess(events.index(('push', None)), events.index(('powerdown', '0')))
                self.assertEqual(events[-2:], [('powerdown', '1'), ('cancel', None)])
                self.assertIn('LO powerdown=1', output.getvalue())
                buf.write.assert_called_once_with(bytearray(8))

    def test_actual_lo_capability_range_and_readback_tolerance_are_enforced(self):
        for available, readback, expected in (
                ('[325000000 1 1000000000]', None, ValueError),
                ('[325000000 0 3800000000]', None, RuntimeError),
                ('nonsense', None, RuntimeError),
                ('[325000000 1 3800000000]', '2399999989', RuntimeError),
                ('[325000000 1 3800000000]', '2400000011', RuntimeError)):
            with self.subTest(available=available, readback=readback):
                module, lo, _, events = hardware(available=available, readback=readback)
                with self.assertRaises(expected), redirect_stdout(io.StringIO()):
                    pilot.transmit(options(frequency_hz=2400e6),
                                   {'samples': 2, 'sample_rate_hz': 2500000}, bytearray(8), iio_module=module)
                module.Buffer.assert_not_called()
                self.assertNotIn(('powerdown', '0'), events)
                self.assertEqual(lo.attrs['powerdown'].value, '1')
        pilot.check_frequency_available(2400000000, '915000000 2400000000')
        with self.assertRaises(ValueError):
            pilot.check_frequency_available(2400000001, '[325000000 1000 3800000000]')
        _, lo, _, _ = hardware(available=None)
        self.assertEqual(pilot.configure_lo(lo, 2400e6), 2400000000)

    def test_pll_rounding_is_accepted_and_actual_lo_is_reported(self):
        for actual in (2399999998, 2399999990, 2400000010):
            with self.subTest(actual=actual):
                module, lo, _, _ = hardware(readback=str(actual))
                with mock.patch.object(pilot.time, 'monotonic', side_effect=[0, 1]), redirect_stdout(io.StringIO()) as output:
                    pilot.transmit(options(frequency_hz=2400e6),
                                   {'samples': 2, 'sample_rate_hz': 2500000}, bytearray(8), iio_module=module)
                self.assertIn(f'LO requested=2400000000 Hz actual={actual} Hz', output.getvalue())
                self.assertEqual(lo.attrs['powerdown'].value, '1')

    def test_sample_clock_rounding_is_accepted_and_reported(self):
        for actual in (2499999, 2499998, 2500002):
            with self.subTest(actual=actual):
                module, lo, _, _ = hardware(sample_rate_readback=str(actual))
                with mock.patch.object(pilot.time, 'monotonic', side_effect=[0, 1]), redirect_stdout(io.StringIO()) as output:
                    pilot.transmit(options(), {'samples': 2, 'sample_rate_hz': 2500000},
                                   bytearray(8), iio_module=module)
                self.assertIn(f'sample rate requested=2500000 Hz actual={actual} Hz', output.getvalue())
                self.assertEqual(lo.attrs['powerdown'].value, '1')

    def test_sample_rate_error_outside_rounding_bound_prevents_rf(self):
        for actual in (2499997, 2500003):
            with self.subTest(actual=actual):
                module, lo, _, events = hardware(sample_rate_readback=str(actual))
                with self.assertRaisesRegex(RuntimeError, 'sample-rate readback'), redirect_stdout(io.StringIO()):
                    pilot.transmit(options(), {'samples': 2, 'sample_rate_hz': 2500000},
                                   bytearray(8), iio_module=module)
                module.Buffer.assert_not_called()
                self.assertNotIn(('powerdown', '0'), events)
                self.assertEqual(lo.attrs['powerdown'].value, '1')

    def test_unexpected_serial_never_configures_device(self):
        module, _, _, events = hardware(serial='some-other-device')
        with self.assertRaisesRegex(RuntimeError, 'Unexpected Pluto serial'):
            pilot.transmit(options(), {}, b'', iio_module=module)
        self.assertEqual(events, [])
        module.Buffer.assert_not_called()

    def test_buffer_failure_leaves_lo_muted(self):
        module, lo, buf, events = hardware()
        buf.push.side_effect = RuntimeError('DMA failed')
        with self.assertRaisesRegex(RuntimeError, 'DMA failed'), redirect_stdout(io.StringIO()):
            pilot.transmit(options(), {'samples': 2, 'sample_rate_hz': 2500000}, bytearray(8), iio_module=module)
        self.assertNotIn(('powerdown', '0'), events)
        self.assertEqual(lo.attrs['powerdown'].value, '1')
        buf.cancel.assert_called_once()

    def test_sigterm_mutes_and_restores_handlers(self):
        module, lo, buf, _ = hardware()
        previous = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
        def interrupt(_):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        with mock.patch.object(pilot.time, 'monotonic', return_value=0), \
             mock.patch.object(pilot.time, 'sleep', side_effect=interrupt), \
             redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exited:
            pilot.transmit(options(), {'samples': 2, 'sample_rate_hz': 2500000}, bytearray(8), iio_module=module)
        self.assertEqual(exited.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(lo.attrs['powerdown'].value, '1')
        buf.cancel.assert_called_once()
        self.assertEqual(previous, {number: signal.getsignal(number) for number in previous})


if __name__ == '__main__':
    unittest.main()
