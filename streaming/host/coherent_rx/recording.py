"""Streaming recording, inspection, and bounded sample-window access."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
from typing import BinaryIO

from .protocol import END, StreamError, Validator, iter_frames, read_manifest


def record(stream: BinaryIO, output: Path) -> dict:
    """Record a finite epoch; publish the requested file only after a valid END.

    A network failure leaves .partial data and an incomplete summary. Disk usage
    grows with acquisition duration, but RAM use is bounded by one DMA frame.
    """
    output = Path(output)
    partial = Path(str(output) + '.partial')
    index = Path(str(output) + '.index.jsonl')
    index_partial = Path(str(index) + '.partial')
    summary_path = Path(str(output) + '.summary.json')
    for path in (output, partial, index, index_partial, summary_path):
        if path.exists():
            raise FileExistsError(path)
    summary = {'complete': False, 'frames': 0, 'samples': 0}
    digest = hashlib.sha256()
    try:
        with partial.open('xb') as data, index_partial.open('x', encoding='utf-8') as idx:
            manifest, raw = read_manifest(stream)
            data.write(raw)
            digest.update(raw)
            summary['manifest'] = manifest
            validator = Validator(manifest)
            for frame, header, payload in iter_frames(stream, validator):
                offset = data.tell()
                data.write(header)
                data.write(payload)
                digest.update(header)
                digest.update(payload)
                idx.write(json.dumps({'offset': offset, **asdict(frame)}, separators=(',', ':')) + '\n')
                summary.update(frames=validator.sequence, samples=validator.samples)
            data.flush()
            idx.flush()
            os.fsync(data.fileno())
            os.fsync(idx.fileno())
        summary['recording_sha256'] = digest.hexdigest()
        summary['duration_nominal_seconds'] = summary['samples'] * manifest['sample_rate_den'] / manifest['sample_rate_num']
        partial.rename(output)
        index_partial.rename(index)
        summary['complete'] = True
    except Exception as exc:
        summary['error'] = str(exc)
        raise
    finally:
        # A separate summary never converts an incomplete .partial into a valid run.
        with summary_path.open('x', encoding='utf-8') as target:
            json.dump(summary, target, indent=2, allow_nan=False)
            target.write('\n')
    return summary


def channel_ids(mask: int) -> list[int]:
    return [channel for channel in range(32) if mask & (1 << channel)]


def read_window(path: Path, start: int, count: int, channel: int = 0):
    """Return complex float64 samples after validating the entire recording.

    Selection is bounded (maximum 2**24 samples); gaps, faults, missing END and
    trailing data invalidate even a window preceding the fault.
    """
    import numpy as np
    if type(start) is not int or start < 0 or type(count) is not int or not 0 < count <= (1 << 24):
        raise ValueError('window start must be nonnegative and count between 1 and 2**24')
    result = np.empty(count, dtype=np.complex128)
    copied = 0
    with Path(path).open('rb') as stream:
        manifest, _ = read_manifest(stream)
        ids = channel_ids(manifest['channel_mask'])
        if channel not in ids:
            raise ValueError(f'channel {channel} absent; available channels: {ids}')
        selected = ids.index(channel)
        validator = Validator(manifest)
        for frame, _, payload in iter_frames(stream, validator):
            if frame.flags & END:
                continue
            left = max(start, frame.first_sample)
            right = min(start + count, frame.first_sample + frame.sample_count)
            if right > left:
                iq = np.frombuffer(payload, dtype='<i2').reshape(frame.sample_count, len(ids), 2)
                section = iq[left - frame.first_sample:right - frame.first_sample, selected]
                target = slice(left - start, right - start)
                result[target] = section[:, 0].astype(np.float64) + 1j * section[:, 1]
                copied += right - left
        if stream.read(1):
            raise StreamError('trailing bytes after END')
    if copied != count:
        raise StreamError(f'window extends past recording: requested {count}, received {copied}')
    if validator.test_pattern:
        raise StreamError('test-pattern data cannot be used as RF pilot I/Q')
    return manifest, result


def export_iq(path: Path, output: Path, start: int, count: int, channel: int) -> dict:
    """Export a bounded uncorrected channel as ci16_le, with sample-index metadata."""
    import numpy as np
    manifest, values = read_window(path, start, count, channel)
    iq = np.empty((count, 2), dtype='<i2')
    iq[:, 0], iq[:, 1] = values.real, values.imag
    output = Path(output)
    sidecar = Path(str(output) + '.json')
    if output.exists() or sidecar.exists():
        raise FileExistsError(output)
    metadata = {'source': str(path), 'manifest': manifest, 'channel': channel,
                'first_sample': start, 'sample_count': count, 'sample_format': 'ci16_le', 'calibration_applied': False}
    with output.open('xb') as stream:
        stream.write(iq.tobytes())
    with sidecar.open('x') as stream:
        json.dump(metadata, stream, indent=2)
        stream.write('\n')
    return metadata
