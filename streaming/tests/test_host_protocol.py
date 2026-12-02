import io
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from coherent_rx.protocol import (ABORT, END, EXTERNAL_EPOCH, HEADER, LOCAL_SYNC_VALID, LOCK_LOSS,
                                 OVERFLOW, Frame, StreamError, encode_manifest, inspect)
from coherent_rx.recording import record, read_window


def manifest(**overrides):
    return {'schema_version': 1, 'node_id': 7, 'epoch_id': 0xfedcba9876543210,
            'config_id': 42, 'sample_rate_num': 5000000, 'sample_rate_den': 1,
            'channel_mask': 3, 'samples_per_frame': 4096, 'sample_format': 'ci16_le',
            'epoch_mode': 'independent', 'distributed_coherence': 'requires_pilot_calibration',
            'clock_source': 'esp32_disciplined_20mhz', **overrides}


def frame(m, sequence=0, count=4096, flags=LOCAL_SYNC_VALID, **overrides):
    fields = dict(node_id=m['node_id'], flags=flags, epoch_id=m['epoch_id'], sequence=sequence,
                  first_sample=sequence * m['samples_per_frame'], sample_count=count,
                  channel_mask=m['channel_mask'], sample_rate_num=m['sample_rate_num'],
                  sample_rate_den=m['sample_rate_den'], payload_bytes=count * bin(m['channel_mask']).count('1') * 4,
                  config_id=m['config_id'])
    fields.update(overrides)
    return Frame(**fields)


def recording(m=None, frames=3):
    m = m or manifest()
    out = bytearray(encode_manifest(m))
    for i in range(frames):
        f = frame(m, sequence=i)
        out += f.pack() + bytes(f.payload_bytes)
    out += frame(m, sequence=frames, count=0, flags=END).pack()
    return bytes(out)


class PartialReads(io.BytesIO):
    def read(self, n=-1):
        return super().read(min(n, 19) if n >= 0 else n)


class ProtocolTests(unittest.TestCase):
    def test_layout_and_short_reads(self):
        self.assertEqual(HEADER.size, 64)
        f = frame(manifest())
        self.assertEqual(f.pack()[:4], b'CRX1')
        self.assertEqual(Frame.unpack(f.pack()), f)
        result = inspect(PartialReads(recording()))
        self.assertEqual(result['samples'], 3 * 4096)
        self.assertTrue(result['complete'])

    def test_rejects_faults_gaps_reconfiguration(self):
        m = manifest()
        cases = [dict(flags=OVERFLOW | LOCAL_SYNC_VALID), dict(flags=LOCK_LOSS | LOCAL_SYNC_VALID),
                 dict(flags=0), dict(flags=32 | LOCAL_SYNC_VALID), dict(flags=EXTERNAL_EPOCH | LOCAL_SYNC_VALID),
                 dict(first_sample=1), dict(sequence=1), dict(epoch_id=4), dict(config_id=9),
                 dict(payload_bytes=0), dict(sample_count=1), dict(sample_rate_den=2), dict(channel_mask=1)]
        for change in cases:
            with self.subTest(change=change):
                with self.assertRaises(StreamError):
                    inspect(io.BytesIO(encode_manifest(m) + frame(m, **change).pack()))
        with self.assertRaises(StreamError):
            inspect(io.BytesIO(encode_manifest(m) + frame(m, count=0, flags=ABORT | END).pack()))

    def test_rejects_truncation_and_trailing_data(self):
        data = recording()
        for cut in (1, 8, 64, 65, 1000, len(data) - 1):
            with self.subTest(cut=cut):
                with self.assertRaises(StreamError):
                    inspect(io.BytesIO(data[:-cut]))
        with self.assertRaises(StreamError):
            inspect(io.BytesIO(data + b'garbage'))

    def test_manifest_limits(self):
        with self.assertRaises(StreamError):
            inspect(io.BytesIO(b'CRXM' + struct.pack('<I', 2 << 20)))
        for changes in [dict(samples_per_frame=1 << 30), dict(channel_mask=0), dict(sample_rate_den=0),
                        dict(epoch_id=-1), dict(node_id=True), dict(distributed_coherence='synchronized')]:
            with self.subTest(changes=changes):
                with self.assertRaises(StreamError):
                    encode_manifest(manifest(**changes))

    def test_record_publishes_only_clean_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'node.crx'
            source = recording()
            result = record(PartialReads(source), path)
            self.assertTrue(result['complete'])
            self.assertEqual(path.read_bytes(), source)
            offsets = [json.loads(line)['offset'] for line in Path(str(path) + '.index.jsonl').read_text().splitlines()]
            self.assertEqual(len(offsets), 4)
            self.assertEqual(source[offsets[1]:offsets[1] + 4], b'CRX1')
            with self.assertRaises(FileExistsError):
                record(io.BytesIO(source), path)
            bad = Path(tmp) / 'bad.crx'
            with self.assertRaises(StreamError):
                record(io.BytesIO(source[:-64]), bad)
            self.assertFalse(bad.exists())
            self.assertTrue(Path(str(bad) + '.partial').exists())
            self.assertFalse(json.loads(Path(str(bad) + '.summary.json').read_text())['complete'])

    def test_tcp_fragmentation(self):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        data = recording(frames=2)
        def send():
            with listener:
                conn, _ = listener.accept()
                with conn:
                    for offset in range(0, len(data), 137):
                        conn.sendall(data[offset:offset + 137])
        thread = threading.Thread(target=send)
        thread.start()
        with tempfile.TemporaryDirectory() as tmp:
            with socket.create_connection(listener.getsockname(), timeout=5) as conn:
                with conn.makefile('rb') as source:
                    record(source, Path(tmp) / 'tcp.crx')
            self.assertEqual((Path(tmp) / 'tcp.crx').read_bytes(), data)
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_window_does_not_hide_later_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bad.crx'
            path.write_bytes(recording()[:-64])
            with self.assertRaises(StreamError):
                read_window(path, 0, 10)


if __name__ == '__main__':
    unittest.main()
