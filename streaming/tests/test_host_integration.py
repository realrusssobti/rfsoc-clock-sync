"""Native C sender -> TCP -> Python recorder interoperability."""
import io
import json
import os
from pathlib import Path
import socket
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from coherent_rx.protocol import TEST_PATTERN, StreamError, inspect, read_manifest, iter_frames, Validator
from coherent_rx.recording import record
from test_host_protocol import manifest, frame

SENDER = Path(__file__).resolve().parents[1] / 'board' / 'crx-send'


class NativeIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SENDER.is_file():
            raise unittest.SkipTest('build streaming/board/crx-send to run native interoperability tests')

    def run_sender(self, raw, frames, pattern=False, config=None, wire_config=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m = config or manifest()
            (root / 'manifest.json').write_text(json.dumps(m))
            (root / 'raw.bin').write_bytes(raw)
            output = root / 'output.crx'
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen(1)
                listener.settimeout(5)
                command = [str(SENDER), '--manifest', str(root / 'manifest.json'), '--mock', str(root / 'raw.bin'),
                           '--connect', f'127.0.0.1:{listener.getsockname()[1]}', '--frames', str(frames)]
                if wire_config is not None:
                    (root/'wire.json').write_text(json.dumps(wire_config))
                    command += ['--wire-manifest', str(root/'wire.json')]
                if pattern:
                    command.append('--test-pattern')
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                error = None
                try:
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(5)
                        with conn.makefile('rb') as stream:
                            try:
                                record(stream, output)
                            except StreamError as exc:
                                error = exc
                    stdout, stderr = process.communicate(timeout=5)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
            complete = output.exists()
            saved = output.read_bytes() if complete else Path(str(output) + '.partial').read_bytes()
            summary = json.loads(Path(str(output) + '.summary.json').read_text())
            return process.returncode, saved, summary, error, stderr

    def test_selected_channel_exact_iq_indices_and_end(self):
        source = manifest()
        header = struct.Struct('<IHHIIQQQIIIIII')
        raw = bytearray()
        expected = [bytearray(), bytearray()]
        for seq in range(3):
            payload = bytearray()
            for j in range(4096):
                index = seq*4096+j
                for channel in (0, 1):
                    iq = struct.pack('<hh', index-6000+channel*100, 7000-index-channel*200)
                    payload.extend(iq); expected[channel].extend(iq)
            raw.extend(header.pack(0x31585243, 1, 64, source['node_id'], 1,
                                   source['epoch_id'], seq, seq*4096, 4096, 3,
                                   5000000, 1, 32768, source['config_id']))
            raw.extend(payload)
        for channel in (0, 1):
            with self.subTest(channel=channel):
                selected = dict(source, channel_mask=1 << channel)
                code, saved, summary, error, stderr = self.run_sender(bytes(raw), 3, config=source, wire_config=selected)
                self.assertEqual(code, 0, stderr); self.assertIsNone(error)
                self.assertTrue(summary['complete'])
                stream = io.BytesIO(saved); actual, _ = read_manifest(stream)
                self.assertEqual(actual, selected)
                frames = list(iter_frames(stream, Validator(actual)))
                self.assertEqual(b''.join(payload for _, _, payload in frames), expected[channel])
                self.assertEqual([f.first_sample for f, _, _ in frames], [0, 4096, 8192, 12288])
                self.assertEqual([f.payload_bytes for f, _, _ in frames], [16384]*3+[0])
                self.assertTrue(all(f.channel_mask == 1 << channel for f, _, _ in frames))
                self.assertEqual(frames[-1][0].flags, 65)

    @unittest.skipUnless(shutil.which('iverilog') and shutil.which('vvp'), 'Icarus required for RTL transport integration')
    def test_rtl_to_c_sender_to_python_recorder(self):
        fpga = Path(__file__).resolve().parents[1] / 'fpga'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(['iverilog', '-g2012', '-s', 'tb_frames', '-o', str(root/'sim'),
                            *map(str, sorted((fpga/'rtl').glob('*.sv'))), str(fpga/'sim/tb_frames.sv')],
                           check=True, capture_output=True, timeout=20)
            subprocess.run(['vvp', str(root/'sim'), '+output='+str(root/'frames.bin')],
                           check=True, capture_output=True, timeout=20)
            raw = (root/'frames.bin').read_bytes()
        config = manifest(node_id=1, epoch_id=123)
        code, saved, summary, error, stderr = self.run_sender(raw, 2, pattern=True, config=config)
        self.assertEqual(code, 0, stderr)
        self.assertIsNone(error)
        result = inspect(io.BytesIO(saved), verify_pattern=True)
        self.assertEqual(result['samples'], 8192)
        self.assertTrue(summary['complete'])

    def test_listening_cli_accepts_native_sender(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m = manifest()
            (root/'manifest.json').write_text(json.dumps(m))
            raw = frame(m).pack() + bytes(32768)
            (root/'raw.bin').write_bytes(raw)
            with socket.socket() as reserve:
                reserve.bind(('127.0.0.1', 0))
                port = reserve.getsockname()[1]
            environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]/'host'))
            process = subprocess.Popen([sys.executable, '-m', 'coherent_rx', 'record', '127.0.0.1',
                                        str(root/'node.crx'), '--listen', '--port', str(port), '--timeout', '3'],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
            try:
                self.assertIn(b'Listening on', process.stderr.readline())
                sender = subprocess.run([str(SENDER), '--manifest', str(root/'manifest.json'),
                                         '--connect', f'127.0.0.1:{port}', '--mock', str(root/'raw.bin'), '--frames', '1'],
                                        capture_output=True, timeout=5)
                self.assertEqual(sender.returncode, 0, sender.stderr)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertTrue(json.loads(stdout)['complete'])
                with (root/'node.crx').open('rb') as stream:
                    self.assertEqual(inspect(stream)['samples'], 4096)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()

    def test_c_sender_rf_frames(self):
        m = manifest()
        raw = b''.join(frame(m, sequence=i).pack() + bytes([i]) * 32768 for i in range(3))
        code, saved, summary, error, stderr = self.run_sender(raw, 3)
        self.assertEqual(code, 0, stderr)
        self.assertIsNone(error)
        self.assertTrue(summary['complete'])
        self.assertEqual(inspect(io.BytesIO(saved))['samples'], 12288)
        size = struct.unpack_from('<I', saved, 4)[0]
        self.assertEqual(saved[8 + size:-64], raw)

    def test_c_sender_fault_cannot_publish_valid_run(self):
        m = manifest()
        raw = frame(m).pack() + bytes(32768) + frame(m, sequence=1, first_sample=4097).pack() + bytes(32768)
        code, saved, summary, error, _ = self.run_sender(raw, 2)
        self.assertNotEqual(code, 0)
        self.assertIsInstance(error, StreamError)
        self.assertFalse(summary['complete'])
        self.assertEqual(summary['frames'], 1)

    def test_selected_channel_fault_still_prevents_publication(self):
        m = manifest()
        for bad in (frame(m, sequence=1, first_sample=4097), frame(m, sequence=1, flags=5)):
            raw = frame(m).pack()+bytes(32768)+bad.pack()+bytes(32768)
            code, saved, summary, error, _ = self.run_sender(raw, 2, wire_config=dict(m, channel_mask=2))
            self.assertNotEqual(code, 0)
            self.assertIsInstance(error, StreamError)
            self.assertFalse(summary['complete'])
            self.assertEqual(summary['frames'], 1)
            # The recorder rejects ABORT before persisting its terminal header.
            size = struct.unpack_from('<I', saved, 4)[0]
            self.assertEqual(len(saved), 8+size+64+16384)
            first = struct.unpack_from('<IHHIIQQQIIIIII', saved, 8+size)
            self.assertEqual(first[9], 2)
            self.assertEqual(first[6:9], (0, 0, 4096))

    def test_c_sender_pattern_wrap_and_corruption_detection(self):
        m = manifest()
        raw = bytearray()
        for seq in range(18):
            raw.extend(frame(m, sequence=seq, flags=TEST_PATTERN).pack())
            for sample in range(seq * 4096, (seq + 1) * 4096):
                i = sample & 65535
                raw.extend(struct.pack('<HHHH', i, i ^ 65535, i, i ^ 65535))
        code, saved, summary, error, stderr = self.run_sender(bytes(raw), 18, pattern=True)
        self.assertEqual(code, 0, stderr)
        self.assertIsNone(error)
        self.assertTrue(inspect(io.BytesIO(saved), verify_pattern=True)['test_pattern'])
        corrupted = bytearray(saved)
        size = struct.unpack_from('<I', saved, 4)[0]
        corrupted[8 + size + 64 + 4095 * 8] ^= 1
        with self.assertRaisesRegex(StreamError, 'test-pattern mismatch at sample 4095'):
            inspect(io.BytesIO(corrupted), verify_pattern=True)


if __name__ == '__main__':
    unittest.main()
