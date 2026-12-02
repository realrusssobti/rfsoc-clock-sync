"""Bounded CRX1 framing and continuity validation; no acquisition-time inference."""
from __future__ import annotations

from dataclasses import dataclass, asdict
import json
import struct
from typing import BinaryIO, Iterator

HEADER = struct.Struct('<IHHIIQQQIIIIII')
PREAMBLE = struct.Struct('<4sI')
MAGIC = 0x31585243
LOCAL_SYNC_VALID = 1
EXTERNAL_EPOCH = 2
OVERFLOW = 4
LOCK_LOSS = 8
TEST_PATTERN = 16
END = 64
ABORT = 128
KNOWN_FLAGS = LOCAL_SYNC_VALID | EXTERNAL_EPOCH | OVERFLOW | LOCK_LOSS | TEST_PATTERN | END | ABORT
MAX_MANIFEST = 1 << 20
MAX_FRAME = 16 << 20


class StreamError(ValueError):
    """Malformed, discontinuous, faulted, or incomplete acquisition."""


def read_exact(stream: BinaryIO, count: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < count:
        part = stream.read(count - len(chunks))
        if not part:
            raise StreamError(f'truncated stream: needed {count} bytes, received {len(chunks)}')
        chunks.extend(part)
    return bytes(chunks)


def _uint(obj: dict, key: str, bits: int, positive: bool = False) -> int:
    value = obj.get(key)
    if type(value) is not int or not (int(positive) <= value < 1 << bits):
        raise StreamError(f'{key} must be a {bits}-bit {"positive " if positive else ""}unsigned integer')
    return value


def validate_manifest(manifest: dict) -> dict:
    if not isinstance(manifest, dict):
        raise StreamError('manifest must be a JSON object')
    if manifest.get('schema_version') != 1 or type(manifest.get('schema_version')) is not int:
        raise StreamError('unsupported manifest schema_version')
    for name, bits in [('node_id', 32), ('epoch_id', 64), ('config_id', 32)]:
        _uint(manifest, name, bits)
    for name in ('sample_rate_num', 'sample_rate_den', 'channel_mask', 'samples_per_frame'):
        _uint(manifest, name, 32, positive=True)
    if manifest['sample_format'] != 'ci16_le':
        raise StreamError('sample_format must be ci16_le')
    if manifest.get('epoch_mode') not in ('independent', 'external'):
        raise StreamError('epoch_mode must be independent or external')
    if manifest.get('epoch_mode') == 'independent' and manifest.get('distributed_coherence') != 'requires_pilot_calibration':
        raise StreamError('independent epochs must declare requires_pilot_calibration')
    size = manifest['samples_per_frame'] * bin(manifest['channel_mask']).count('1') * 4
    if size + HEADER.size > MAX_FRAME:
        raise StreamError('declared frame exceeds maximum supported size')
    return manifest


def encode_manifest(manifest: dict) -> bytes:
    validate_manifest(manifest)
    body = json.dumps(manifest, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(body) > MAX_MANIFEST:
        raise StreamError('manifest too large')
    return PREAMBLE.pack(b'CRXM', len(body)) + body


def read_manifest(stream: BinaryIO) -> tuple[dict, bytes]:
    prefix = read_exact(stream, PREAMBLE.size)
    magic, size = PREAMBLE.unpack(prefix)
    if magic != b'CRXM' or not 0 < size <= MAX_MANIFEST:
        raise StreamError('invalid CRXM preamble or manifest length')
    body = read_exact(stream, size)
    try:
        manifest = json.loads(body, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
        validate_manifest(manifest)
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise StreamError(f'invalid manifest: {exc}') from exc
    return manifest, prefix + body


@dataclass(frozen=True)
class Frame:
    node_id: int
    flags: int
    epoch_id: int
    sequence: int
    first_sample: int
    sample_count: int
    channel_mask: int
    sample_rate_num: int
    sample_rate_den: int
    payload_bytes: int
    config_id: int

    def pack(self) -> bytes:
        return HEADER.pack(MAGIC, 1, HEADER.size, *asdict(self).values())

    @classmethod
    def unpack(cls, data: bytes) -> 'Frame':
        magic, version, size, *fields = HEADER.unpack(data)
        if (magic, version, size) != (MAGIC, 1, HEADER.size):
            raise StreamError('invalid CRX1 header magic, version, or size')
        return cls(*fields)


class Validator:
    def __init__(self, manifest: dict):
        self.manifest = validate_manifest(manifest)
        self.sequence = 0
        self.samples = 0
        self.ended = False
        self.test_pattern: bool | None = None

    def check(self, frame: Frame) -> None:
        if self.ended:
            raise StreamError('data after END')
        for name in ('node_id', 'epoch_id', 'config_id', 'channel_mask', 'sample_rate_num', 'sample_rate_den'):
            if getattr(frame, name) != self.manifest[name]:
                raise StreamError(f'frame {name} changed or differs from manifest')
        if frame.sequence != self.sequence or frame.first_sample != self.samples:
            raise StreamError(f'discontinuity: expected sequence/sample {self.sequence}/{self.samples}, '
                              f'got {frame.sequence}/{frame.first_sample}')
        if frame.flags & ~KNOWN_FLAGS:
            raise StreamError('unknown or reserved frame flags')
        if frame.flags & (OVERFLOW | LOCK_LOSS | ABORT):
            raise StreamError(f'acquisition fault flags 0x{frame.flags:x}')
        if frame.flags & END:
            if frame.sample_count or frame.payload_bytes:
                raise StreamError('END must have zero samples and payload')
            self.ended = True
            return
        if not frame.flags & (LOCAL_SYNC_VALID | TEST_PATTERN):
            raise StreamError('RF data without LOCAL_SYNC_VALID')
        external = self.manifest['epoch_mode'] == 'external'
        if bool(frame.flags & EXTERNAL_EPOCH) != external:
            raise StreamError('epoch mode differs from frame flags')
        pattern = bool(frame.flags & TEST_PATTERN)
        if self.test_pattern is not None and pattern != self.test_pattern:
            raise StreamError('test-pattern mode changed within epoch')
        self.test_pattern = pattern
        if frame.sample_count != self.manifest['samples_per_frame']:
            raise StreamError('unexpected data frame sample count')
        expected = frame.sample_count * bin(frame.channel_mask).count('1') * 4
        if frame.payload_bytes != expected or expected + HEADER.size > MAX_FRAME:
            raise StreamError('invalid payload length')
        if self.samples + frame.sample_count >= 1 << 64 or self.sequence == (1 << 64) - 1:
            raise StreamError('sample or sequence counter overflow')
        self.samples += frame.sample_count
        self.sequence += 1


def iter_frames(stream: BinaryIO, validator: Validator) -> Iterator[tuple[Frame, bytes, bytes]]:
    while not validator.ended:
        raw_header = read_exact(stream, HEADER.size)
        frame = Frame.unpack(raw_header)
        validator.check(frame)
        payload = read_exact(stream, frame.payload_bytes)
        yield frame, raw_header, payload


def verify_test_payload(frame: Frame, payload: bytes) -> None:
    if frame.flags & END:
        return
    if not frame.flags & TEST_PATTERN:
        raise StreamError('pattern verification requires TEST_PATTERN data')
    channels = bin(frame.channel_mask).count('1')
    for word, (i, q) in enumerate(struct.iter_unpack('<HH', payload)):
        sample = frame.first_sample + word // channels
        expected = sample & 0xffff
        if i != expected or q != (expected ^ 0xffff):
            raise StreamError(f'test-pattern mismatch at sample {sample}, channel index {word % channels}')


def inspect(stream: BinaryIO, require_eof: bool = True, verify_pattern: bool = False) -> dict:
    manifest, _ = read_manifest(stream)
    validator = Validator(manifest)
    for frame, _, payload in iter_frames(stream, validator):
        if verify_pattern:
            verify_test_payload(frame, payload)
    if require_eof and stream.read(1):
        raise StreamError('trailing bytes after END')
    return {'manifest': manifest, 'complete': True, 'frames': validator.sequence,
            'samples': validator.samples,
            'duration_nominal_seconds': validator.samples * manifest['sample_rate_den'] / manifest['sample_rate_num'],
            'test_pattern': bool(validator.test_pattern)}
