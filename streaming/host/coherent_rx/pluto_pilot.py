"""Bounded Pluto pilot at a selected LO; without --transmit, validate files only.

The fixed broadband baseband waveform is reused at every supported LO. This
helper does not configure either RFSoC, the shared reference, or receiver MTS.
"""
from __future__ import annotations

import argparse
import array
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time


SERIAL = '1044730a1997000220002200b12f7b229e'
PILOT_SAMPLES = 1048576
PILOT_SAMPLE_RATE_HZ = 2500000
PILOT_SHA256 = '6d1ec673c39e5f9a746ae0b6859676f9e8846f177da6cc95a603a476c93cea36'
# The Pluto PLL can round a requested integer frequency by a few Hz. Bound
# that rounding explicitly and report its actual frequency before each burst.
MAX_LO_READBACK_ERROR_HZ = 10
# A 2 Hz sample-clock rounding bound is 0.8 ppm at the fixed 2.5 MS/s rate.
MAX_SAMPLE_RATE_READBACK_ERROR_HZ = 2


def validate_frequency(value):
    frequency = float(value)
    if not math.isfinite(frequency) or not 325e6 <= frequency <= 3800e6 or not frequency.is_integer():
        raise ValueError('Pluto frequency must be an integer number of Hz between 325 and 3800 MHz')
    return int(frequency)


def validate_options(args):
    args.frequency_hz = validate_frequency(args.frequency_hz)
    if not math.isfinite(args.seconds) or not 0 < args.seconds <= 120:
        raise ValueError('duration must be finite and within (0,120] seconds')
    if not math.isfinite(args.gain_db) or not -89.75 <= args.gain_db <= 0:
        raise ValueError('bench TX gain must be finite and within [-89.75,0] dB')
    if args.amplitude_scale not in (1, 2, 4):
        raise ValueError('amplitude scale must be 1, 2, or 4')
    controller=getattr(args,'controller_pid',None)
    if controller is not None and (type(controller) is not int or controller<=1):
        raise ValueError('controller PID must identify a live parent process')
    return args


def load_waveform(directory, amplitude_scale=1):
    """Verify the original fixed pilot before scaling its signed I/Q samples."""
    directory = Path(directory)
    manifest = json.loads((directory / 'manifest.json').read_text())
    raw = bytearray((directory / 'pilot.iq16').read_bytes())
    if (manifest.get('samples') != PILOT_SAMPLES or
            manifest.get('sample_rate_hz') != PILOT_SAMPLE_RATE_HZ or
            manifest.get('sha256') != PILOT_SHA256 or len(raw) != PILOT_SAMPLES * 4 or
            hashlib.sha256(raw).hexdigest() != PILOT_SHA256):
        raise RuntimeError('Fixed pilot length, sample rate, or hash mismatch')
    if amplitude_scale not in (1, 2, 4):
        raise ValueError('amplitude scale must be 1, 2, or 4')
    if amplitude_scale != 1:
        samples = array.array('h', raw)
        if sys.byteorder != 'little':
            samples.byteswap()
        samples = array.array('h', (value * amplitude_scale for value in samples))
        if sys.byteorder != 'little':
            samples.byteswap()
        raw = bytearray(samples.tobytes())
    return manifest, raw


def check_frequency_available(frequency, available):
    """Accept standard IIO [minimum step maximum] ranges or discrete lists."""
    value = str(available).strip()
    match = re.fullmatch(r'\[\s*(\d+)\s+(\d+)\s+(\d+)\s*\]', value)
    if match:
        low, step, high = map(int, match.groups())
        if not step or low > high:
            raise RuntimeError('Malformed Pluto LO frequency_available range')
        supported = low <= frequency <= high and (frequency - low) % step == 0
    elif re.fullmatch(r'\d+(?:\s+\d+)*', value):
        supported = frequency in map(int, value.split())
    else:
        raise RuntimeError('Malformed Pluto LO frequency_available attribute')
    if not supported:
        raise ValueError(f'Pluto LO does not advertise support for {frequency} Hz: {value}')


def set_powerdown(lo, value):
    lo.attrs['powerdown'].value = str(value)
    if lo.attrs['powerdown'].value.strip() != str(value):
        raise RuntimeError(f'Pluto LO powerdown={value} readback failed')


def configure_lo(lo, frequency_hz):
    """Verify LO tuning while muted, allowing at most 10 Hz of PLL rounding."""
    frequency = validate_frequency(frequency_hz)
    set_powerdown(lo, 1)
    if 'frequency_available' in lo.attrs:
        check_frequency_available(frequency, lo.attrs['frequency_available'].value)
    lo.attrs['frequency'].value = str(frequency)
    actual = int(lo.attrs['frequency'].value)
    if abs(actual - frequency) > MAX_LO_READBACK_ERROR_HZ:
        raise RuntimeError(f'Pluto LO readback {actual} Hz differs from requested {frequency} Hz')
    return actual


def transmit(args, manifest, raw, *, iio_module=None):
    """Transmit only when explicitly requested; always mute on owned-TX exit."""
    validate_options(args)
    if not args.transmit:
        raise ValueError('Transmission requires --transmit')
    controller_pid=getattr(args,'controller_pid',None) or os.getppid()
    if getattr(args,'loop',False) and os.getppid()!=controller_pid:
        raise RuntimeError('Pilot controller exited before TX started')
    if iio_module is None:
        if args.iio_python_path is not None:
            path = Path(args.iio_python_path).resolve(strict=True)
            if not path.is_dir():
                raise ValueError('--iio-python-path must be a Python bindings directory')
            sys.path.insert(0, str(path))
        iio_module = importlib.import_module('iio')
    ctx = iio_module.Context(args.uri)
    ctx.set_timeout(5000)
    if ctx.attrs.get('hw_serial') != SERIAL:
        raise RuntimeError('Unexpected Pluto serial; refusing to configure TX')
    phy = ctx.find_device('ad9361-phy')
    if phy is None:
        raise RuntimeError('Pluto AD9361 device is missing')
    lo = phy.find_channel('altvoltage1', True)
    if lo is None:
        raise RuntimeError('Pluto TX LO channel is missing')
    buf = None
    handlers = {}
    def interrupted(signum, frame):
        raise SystemExit(128 + signum)
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            handlers[signum] = signal.signal(signum, interrupted)
        actual_frequency_hz = configure_lo(lo, args.frequency_hz)
        chan = phy.find_channel('voltage0', True)
        tx = ctx.find_device('cf-ad9361-dds-core-lpc')
        if chan is None or tx is None:
            raise RuntimeError('Pluto TX streaming device or channel is missing')
        chan.attrs['hardwaregain'].value = str(args.gain_db)
        chan.attrs['sampling_frequency'].value = str(manifest['sample_rate_hz'])
        actual_sample_rate_hz = int(chan.attrs['sampling_frequency'].value)
        if abs(actual_sample_rate_hz - manifest['sample_rate_hz']) > MAX_SAMPLE_RATE_READBACK_ERROR_HZ:
            raise RuntimeError(f"Pluto pilot sample-rate readback {actual_sample_rate_hz} Hz differs from requested {manifest['sample_rate_hz']} Hz")
        chan.attrs['rf_bandwidth'].value = '1000000'
        # Disable DDS fallback tones before creating the cyclic DMA buffer.
        for channel in tx.channels:
            if channel.output and 'scale' in channel.attrs:
                channel.attrs['scale'].value = '0'
            if channel.scan_element:
                channel.enabled = channel.id in ('voltage0', 'voltage1')
        if tx.sample_size != 4:
            raise RuntimeError('Expected interleaved 16-bit I/Q TX layout')
        buf = iio_module.Buffer(tx, manifest['samples'], cyclic=True)
        if buf.write(raw) != len(raw):
            raise RuntimeError('Short TX buffer write')
        # Queue valid samples while muted; tuning/readback must precede RF.
        buf.push()
        if getattr(args,'loop',False) and os.getppid()!=controller_pid:
            raise RuntimeError('Pilot controller exited before TX started')
        set_powerdown(lo, 0)
        started = time.monotonic()
        print(f'TX started; LO requested={args.frequency_hz} Hz actual={actual_frequency_hz} Hz; '
              f"sample rate requested={manifest['sample_rate_hz']} Hz actual={actual_sample_rate_hz} Hz", flush=True)
        while True:
            if getattr(args, 'loop', False):
                if os.getppid() != controller_pid:
                    raise RuntimeError('Pilot controller exited; stopping looped TX')
                time.sleep(.1)
                continue
            remaining = args.seconds - (time.monotonic() - started)
            if remaining <= 0:
                break
            time.sleep(min(.1, remaining))
    finally:
        try:
            try:
                set_powerdown(lo, 1)
            finally:
                if buf is not None:
                    try:
                        buf.cancel()
                    finally:
                        del buf
            print('TX stopped; LO powerdown=1', flush=True)
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--uri', default='usb:0.11.5')
    parser.add_argument('--seconds', type=float, default=10)
    parser.add_argument('--gain-db', type=float, default=-60)
    parser.add_argument('--amplitude-scale', type=int, choices=(1, 2, 4), default=1)
    parser.add_argument('--frequency-hz', type=float, default=915e6)
    parser.add_argument('--waveform-dir', type=Path, default=Path(__file__).parent / 'data', help='Trusted pilot assets; defaults to bundled waveform')
    parser.add_argument('--iio-python-path', type=Path)
    parser.add_argument('--transmit', action='store_true')
    parser.add_argument('--loop', action='store_true', help='Repeat until stopped; automatically mute if the controller exits')
    parser.add_argument('--controller-pid',type=int,help='Expected parent PID for the loop watchdog')
    args = parser.parse_args(argv)
    try:
        validate_options(args)
    except ValueError as exc:
        parser.error(str(exc))
    manifest, raw = load_waveform(args.waveform_dir, args.amplitude_scale)
    print(json.dumps(dict(uri=args.uri, lo_hz=args.frequency_hz,
                          sample_rate_hz=manifest['sample_rate_hz'], gain_db=args.gain_db,
                          seconds=args.seconds, transmit=args.transmit,
                          loop=args.loop,
                          amplitude_scale=args.amplitude_scale, waveform_sha256=PILOT_SHA256)), flush=True)
    if args.transmit:
        transmit(args, manifest, raw)


if __name__ == '__main__':
    main()
