#!/usr/bin/env python3
"""Supervise an existing RFSoC image without reloading clocks or rerunning MTS.

Install alongside crx-send. This helper supports 10–1900 MHz and 2100–3800 MHz
with the existing 4 GS/s ADC clock. Retuning resets the NCO phase and creates a new acquisition epoch;
all spatial/phase calibrations must then be reacquired. It never configures the
ESP32, LMK clock rates, FPGA image, or ADC MTS.
"""
import argparse
import fcntl
import json
import math
import secrets
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import control as c


ADC_SAMPLE_RATE_HZ = 4_000_000_000


def tune_frequency(value):
    value = float(value)
    if not math.isfinite(value) or not (10_000_000 <= value <= 1_900_000_000 or
                                       2_100_000_000 <= value <= 3_800_000_000):
        raise ValueError('Frequency must be 10–1900 or 2100–3800 MHz; avoid the 2 GHz Nyquist boundary')
    return value


def tuning_plan(frequency_hz):
    """Preserve RF phase and frequency orientation in both Nyquist zones.

    At 4 GS/s, the positive-frequency component of a 2.4 GHz real input aliases
    to -1.6 GHz. Mixing by +1.6 GHz preserves its phase and offset sign. Pass
    the already-aliased NCO to RFdc: its API folds AND negates out-of-band
    frequencies in even zones, so simply passing -2400 MHz would conjugate IQ.
    AMD PG269: https://docs.amd.com/r/en-US/pg269-rf-data-converter/NCO-Frequency-Conversion
    Driver: XRFdc_SetMixerSettings in Xilinx/embeddedsw xrfdc_mixer.c.
    """
    frequency_hz = tune_frequency(frequency_hz)
    zone = 1 if frequency_hz < ADC_SAMPLE_RATE_HZ / 2 else 2
    nco_hz = -frequency_hz if zone == 1 else ADC_SAMPLE_RATE_HZ - frequency_hz
    return zone, nco_hz / 1e6


def check_existing_tuning(rfdc, hardware):
    """Verify provenance and live readback before any RFDC tuning writes."""
    if (hardware.get('adc_sample_rate_hz') != ADC_SAMPLE_RATE_HZ or
            hardware.get('rfdc_decimation') != 40 or hardware.get('pl_decimation') != 20):
        raise RuntimeError('Existing manifest requires the 4 GS/s ADC, RFDC /40 and PL /20 build')
    config = hardware['config']
    current = tune_frequency(config['rf_center_hz'])
    zone, nco = tuning_plan(current)
    if config.get('nyquist_zone') != zone or not math.isclose(
            float(config['nco_frequency_mhz']), nco, rel_tol=0, abs_tol=1e-5):
        raise RuntimeError('Prior manifest has inconsistent RF/NCO/Nyquist-zone tuning')
    rates = []
    for tile, block in c.CHANNELS:
        # XRFdc_GetPLLConfig exposes SampleRate in GS/s, not the decimated rate.
        rate = float(rfdc.adc_tiles[tile].PLLConfig['SampleRate']) * 1e9
        if not math.isclose(rate, ADC_SAMPLE_RATE_HZ, rel_tol=0, abs_tol=1):
            raise RuntimeError('RFDC sample-rate readback differs from the 4 GS/s build')
        rates.append(rate)
        adc = rfdc.adc_tiles[tile].blocks[block]
        if int(adc.DecimationFactor) != 40 or int(adc.NyquistZone) != zone:
            raise RuntimeError('RFDC Nyquist zone or decimation no longer matches the prior manifest')
        if not math.isclose(float(adc.MixerSettings['Freq']), nco, rel_tol=0, abs_tol=1e-5):
            raise RuntimeError('RFDC tuning no longer matches the prior manifest')
    return dict(frequency_hz=current, nyquist_zone=zone, nco_mhz=nco,
                adc_sample_rates_hz=rates)


def select_prior(directory, node_id, config_id, epoch_id):
    """Find provenance matching live CSRs, never choose a manifest by its mtime."""
    matches = []
    for path in sorted(Path(directory).glob('*.json')):
        try:
            manifest = json.loads(path.read_text())
            if (manifest.get('node_id'), manifest.get('config_id'), manifest.get('epoch_id')) != (node_id, config_id, epoch_id):
                continue
            if manifest.get('channel_mask') != 3 or 'hardware' not in manifest:
                continue
            matches.append((path, manifest))
        except (OSError, ValueError, TypeError):
            continue
    if not matches:
        raise RuntimeError('No source manifest matches the loaded capture identity; initialize the board explicitly first')
    if any(m != matches[0][1] for _, m in matches[1:]):
        raise RuntimeError('Conflicting manifests for the loaded capture identity')
    return matches[0]


def prepare_existing(args, frequency_hz):
    import pynq
    import xrfdc  # Register the RFDC driver before Overlay(download=False).
    from xrfclk import xrfclk as xc

    csr = pynq.MMIO(c.CSR_BASE, 0x1000)
    if csr.read(0) != 0x43525831 or csr.read(4) != 1:
        raise RuntimeError('Compatible coherent RX image is not loaded')
    if csr.read(0x0c) & 1:
        raise RuntimeError('Another capture is running')
    prior_path, manifest = select_prior(Path(args.manifest).parent,
        csr.read(0x10), csr.read(0x14), csr.read(0x18) | (csr.read(0x1c) << 32))
    hardware = manifest['hardware']
    bitstream = Path(args.bitstream).resolve(strict=True)
    if c.sha256(bitstream) != hardware['bitstream_sha256'] or c.sha256(bitstream.with_suffix('.hwh')) != hardware['hwh_sha256']:
        raise RuntimeError('Existing manifest and selected bit/HWH do not match')
    overlay = pynq.Overlay(str(bitstream), download=False)
    if not xc.lmk_devices:
        xc._find_devices()
    if len(xc.lmk_devices) != 1:
        raise RuntimeError('Expected exactly one RFSoC4x2 LMK')
    monitor = c.LMKMonitor(xc.lmk_devices[0], {
        w >> 8: w & 255 for w in c.read_profile(c.HERE / 'config/LMK04828_external20_500.txt')})
    try:
        initial = monitor.check(sticky=False)
        if overlay.clocktreeMTS.MTSclkwiz.read(4) != 1:
            raise RuntimeError('PL MMCM is not locked')
        rfdc = overlay.usp_rf_data_converter_1
        c.check_rfdc(rfdc)
        prior_tuning = check_existing_tuning(rfdc, hardware)
        current = prior_tuning['frequency_hz']
        selected = tune_frequency(current if frequency_hz is None else frequency_hz)
        expected_zone, expected_nco = tuning_plan(selected)
        changed = selected != current
        if changed:
            # TILE mixer events do not alter tile/FIFO alignment; cross-board
            # phase is deliberately unspecified and needs fresh calibration.
            for tile, block in c.CHANNELS:
                adc = rfdc.adc_tiles[tile].blocks[block]
                if int(adc.NyquistZone) != expected_zone:
                    adc.NyquistZone = expected_zone
                settings = dict(adc.MixerSettings)
                settings.update(Freq=expected_nco, PhaseOffset=0.0,
                                EventSource=xrfdc.EVNT_SRC_TILE,
                                MixerMode=xrfdc.MIXER_MODE_R2C,
                                MixerType=xrfdc.MIXER_TYPE_FINE)
                adc.MixerSettings = settings
                adc.ResetNCOPhase()
                adc.UpdateEvent(xrfdc.EVENT_MIXER)
            for tile, block in c.CHANNELS:
                adc = rfdc.adc_tiles[tile].blocks[block]
                if int(adc.NyquistZone) != expected_zone:
                    raise RuntimeError('Nyquist-zone tuning readback failed')
                if not math.isclose(float(adc.MixerSettings['Freq']), expected_nco,
                                    rel_tol=0, abs_tol=1e-5):
                    raise RuntimeError('NCO tuning readback failed')
            hardware['config']['rf_center_hz'] = selected
            hardware['config']['nco_frequency_mhz'] = expected_nco
            hardware['config']['nyquist_zone'] = expected_zone
        hardware['capture_existing_sha256'] = c.sha256(__file__)
        previous_epoch = manifest['epoch_id']
        previous_config = manifest['config_id']
        manifest['config_id'], manifest['config_sha256'] = c.config_fingerprint(hardware)
        manifest['epoch_id'] = secrets.randbits(64)
        manifest['capture_reuse'] = dict(prior_manifest=str(prior_path), prior_epoch_id=previous_epoch,
            prior_config_id=previous_config, prior_tuning=prior_tuning,
            mts_rerun=False, clock_reprogrammed=False, overlay_downloaded=False,
            nco_retuned=changed, nyquist_zone_changed=expected_zone != prior_tuning['nyquist_zone'],
            calibration_required=True, initial_clock_readback=initial)
        # Clear historical loss flags only before the new supervised epoch.
        monitor.clear_sticky()
        monitor.check()
        c.program_csr(csr, manifest)
        Path(args.manifest).write_text(json.dumps(manifest, indent=2, allow_nan=False) + '\n')
        return overlay, csr, monitor, manifest
    except BaseException:
        monitor.close()
        raise


def preflight(bitstream, directory):
    """Read current capture/RFDC identity; no MTS, NCO or clock-rate writes."""
    import pynq
    import xrfdc
    from xrfclk import xrfclk as xc
    csr = pynq.MMIO(c.CSR_BASE, 0x1000)
    if (csr.read(0), csr.read(4)) != (0x43525831, 1):
        raise RuntimeError('Compatible image not loaded')
    prior, manifest = select_prior(directory, csr.read(0x10), csr.read(0x14),
                                   csr.read(0x18) | (csr.read(0x1c) << 32))
    hardware = manifest['hardware']
    if (c.sha256(bitstream) != hardware['bitstream_sha256'] or
            c.sha256(Path(bitstream).with_suffix('.hwh')) != hardware['hwh_sha256']):
        raise RuntimeError('Bitstream/HWH provenance mismatch')
    overlay = pynq.Overlay(str(bitstream), download=False)
    if not xc.lmk_devices:
        xc._find_devices()
    if len(xc.lmk_devices) != 1:
        raise RuntimeError('Expected one LMK')
    monitor = c.LMKMonitor(xc.lmk_devices[0], {
        w >> 8: w & 255 for w in c.read_profile(c.HERE / 'config/LMK04828_external20_500.txt')})
    try:
        tuning = check_existing_tuning(overlay.usp_rf_data_converter_1, hardware)
        result = dict(prior_manifest=str(prior), epoch_id=manifest['epoch_id'],
            node_id=manifest['node_id'], running=bool(csr.read(0x0c) & 1),
            clock_readback=monitor.check(sticky=False),
            pl_locked=overlay.clocktreeMTS.MTSclkwiz.read(4) == 1,
            rfdc=c.check_rfdc(overlay.usp_rf_data_converter_1),
            frequency_hz=tuning['frequency_hz'], nyquist_zone=tuning['nyquist_zone'],
            adc_sample_rates_hz=tuning['adc_sample_rates_hz'],
            nco_mhz=[float(overlay.usp_rf_data_converter_1.adc_tiles[t].blocks[b].MixerSettings['Freq']) for t,b in c.CHANNELS],
            mts_rerun=False, clock_reprogrammed=False, overlay_downloaded=False)
        return result
    finally:
        monitor.close()


def main():
    # Do not consume control.main's --manifest as --manifest-directory.
    parser = argparse.ArgumentParser(description=__doc__, add_help=False, allow_abbrev=False)
    parser.add_argument('--frequency-hz', type=tune_frequency)
    parser.add_argument('--preflight', action='store_true')
    parser.add_argument('--manifest-directory', default='.')
    own, remaining = parser.parse_known_args()
    if own.preflight:
        p = argparse.ArgumentParser()
        p.add_argument('--bitstream', required=True)
        args = p.parse_args(remaining)
        with open('/run/coherent-rx.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Another controller owns this board; preflight will not disturb its monitoring')
            print(json.dumps(preflight(args.bitstream, own.manifest_directory), allow_nan=False))
        return
    sys.argv = [sys.argv[0]] + remaining
    c.prepare = lambda args: prepare_existing(args, own.frequency_hz)
    # SSH/host shutdown must unwind control.main's sender/clock-monitor cleanup.
    def stop(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    c.main()


if __name__ == '__main__':
    main()
