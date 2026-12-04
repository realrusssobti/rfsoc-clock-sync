import json
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER = struct.Struct('<IHHIIQQQIIIIII')
MANIFEST = dict(schema_version=1, node_id=12, config_id=9876,
                epoch_id=18446744073709550000, sample_rate_num=5000000,
                sample_rate_den=1, channel_mask=3, samples_per_frame=4096,
                sample_format='ci16_le', epoch_mode='independent',
                distributed_coherence='requires_pilot_calibration',
                clock_source='esp32_disciplined_20mhz')

def frame(sequence, *, sample=None, flags=1, node=12):
    return HEADER.pack(0x31585243, 1, 64, node, flags, MANIFEST['epoch_id'],
                       sequence, sequence*4096 if sample is None else sample,
                       4096, 3, 5000000, 1, 32768, 9876) + bytes([sequence % 256])*32768


class SenderTest(unittest.TestCase):
    def run_sender(self, data, *, frames=3, manifest=None, extra=(), receive=True, health=None, wire_manifest=None):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            (directory/'manifest.json').write_text(json.dumps(MANIFEST) if manifest is None else manifest)
            (directory/'frames.bin').write_bytes(data)
            listener = socket.socket()
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            listener.settimeout(3)
            received = bytearray()
            def recv():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    return
                with conn:
                    conn.settimeout(3)
                    while True:
                        chunk = conn.recv(1021)  # exercise fragmented reads
                        if not chunk:
                            break
                        received.extend(chunk)
            thread = threading.Thread(target=recv)
            if receive: thread.start()
            command = [str(ROOT/'crx-send'), '--manifest', str(directory/'manifest.json'),
                       '--connect', f'127.0.0.1:{listener.getsockname()[1]}',
                       '--mock', str(directory/'frames.bin'), '--frames', str(frames), *extra]
            if wire_manifest is not None:
                (directory/'wire.json').write_text(json.dumps(wire_manifest))
                command += ['--wire-manifest', str(directory/'wire.json')]
            health_parent = health_child = None
            if health is not None:
                health_parent, health_child = socket.socketpair()
                command += ['--health-fd', str(health_child.fileno())]
                def approve():
                    with health_parent:
                        health_parent.settimeout(3)
                        request = health_parent.recv(1)
                        if request == b'?':
                            health_parent.sendall(health)
                health_thread = threading.Thread(target=approve)
                health_thread.start()
            result = subprocess.run(command, capture_output=True, timeout=5,
                                    pass_fds=() if health_child is None else (health_child.fileno(),))
            if health_child is not None:
                health_child.close()
                health_thread.join(4)
            if receive: thread.join(4)
            listener.close()
            return result, bytes(received)

    def decode(self, data):
        self.assertEqual(data[:4], b'CRXM')
        length = struct.unpack_from('<I', data, 4)[0]
        self.assertEqual(json.loads(data[8:8+length]), MANIFEST)
        return data[8+length:]

    def test_wire_manifest_identity_changes_rejected_before_connect(self):
        for change in ({'epoch_id': 1}, {'config_id': 1}, {'node_id': 1},
                       {'channel_mask': 3}, {'channel_mask': 4}, {'sample_rate_num': 2500000}):
            with self.subTest(change=change):
                wire = dict(MANIFEST, channel_mask=2)
                wire.update(change)
                result, data = self.run_sender(frame(0), frames=1, wire_manifest=wire, receive=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(data)

    def test_selected_channel_still_rejects_source_fault_and_wrong_mask(self):
        for raw in (frame(0, flags=5), frame(0)[:44]+struct.pack('<I', 2)+frame(0)[48:]):
            result, data = self.run_sender(raw, frames=1, wire_manifest=dict(MANIFEST, channel_mask=2))
            self.assertNotEqual(result.returncode, 0)
            length = struct.unpack_from('<I', data, 4)[0]
            wire = data[8+length:]
            self.assertEqual(len(wire), 64)
            terminal = HEADER.unpack(wire)
            self.assertTrue(terminal[4] & 128)
            self.assertEqual(terminal[9], 2)

    def test_complete_exact_payload_and_u64_epoch(self):
        frames = b''.join(frame(i) for i in range(3))
        result, data = self.run_sender(frames)
        self.assertEqual(result.returncode, 0, result.stderr)
        wire = self.decode(data)
        self.assertEqual(wire[:-64], frames)
        terminal = HEADER.unpack(wire[-64:])
        self.assertEqual(terminal[4], 65)
        self.assertEqual(terminal[5], MANIFEST['epoch_id'])
        self.assertEqual(terminal[6:9], (3, 12288, 0))
        self.assertEqual(terminal[-2], 0)

    def test_final_health_rejection_prevents_successful_end(self):
        frames = b''.join(frame(i) for i in range(3))
        result, data = self.run_sender(frames, health=b'0')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(HEADER.unpack(self.decode(data)[-64:])[4] & 128)

    def test_selected_channel_health_rejection_uses_selected_abort_header(self):
        result, data = self.run_sender(frame(0), frames=1, health=b'0',
                                       wire_manifest=dict(MANIFEST, channel_mask=2))
        self.assertNotEqual(result.returncode, 0)
        terminal = HEADER.unpack(data[-64:])
        self.assertEqual(terminal[4], 193)
        self.assertEqual(terminal[9], 2)
        self.assertEqual(terminal[6:9], (1, 4096, 0))

    def test_final_health_approval_allows_end(self):
        frames = b''.join(frame(i) for i in range(3))
        result, data = self.run_sender(frames, health=b'1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(HEADER.unpack(self.decode(data)[-64:])[4], 65)

    def test_sample_discontinuity_aborts_before_bad_frame(self):
        result, data = self.run_sender(frame(0)+frame(1, sample=4097)+frame(2))
        self.assertNotEqual(result.returncode, 0)
        wire = self.decode(data)
        self.assertEqual(wire[:-64], frame(0))
        self.assertEqual(HEADER.unpack(wire[-64:])[4], 193)

    def test_sequence_gap_aborts(self):
        result, data = self.run_sender(frame(0)+frame(2))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(HEADER.unpack(self.decode(data)[-64:])[6], 1)

    def test_truncated_dma_frame_aborts(self):
        result, data = self.run_sender(frame(0)+frame(1)[:200])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(HEADER.unpack(self.decode(data)[-64:])[4], 193)

    def test_unexpected_eof_aborts(self):
        result, data = self.run_sender(frame(0))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(HEADER.unpack(self.decode(data)[-64:])[4], 193)

    def test_hardware_fault_flag_rejected(self):
        result, data = self.run_sender(frame(0, flags=5))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.decode(data)), 64)

    def test_test_pattern_requires_explicit_mode(self):
        result, _ = self.run_sender(frame(0, flags=16), frames=1)
        self.assertNotEqual(result.returncode, 0)
        result, data = self.run_sender(frame(0, flags=16), frames=1, extra=['--test-pattern'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(HEADER.unpack(self.decode(data)[-64:])[4], 80)

    def test_metadata_change_rejected(self):
        result, _ = self.run_sender(frame(0)+frame(1, node=13))
        self.assertNotEqual(result.returncode, 0)

    def test_malformed_or_ambiguous_manifests_not_connected(self):
        manifests = [json.dumps(MANIFEST)[:-1], json.dumps(MANIFEST)+' null',
                     json.dumps(MANIFEST)[:-1]+',"node_id":12}',
                     json.dumps(dict(MANIFEST, epoch_id=-1)),
                     json.dumps(dict(MANIFEST, epoch_id=2**64)),
                     json.dumps(dict(MANIFEST, sample_rate_num=5e6)),
                     json.dumps(dict(MANIFEST, epoch_mode='shared'))]
        for manifest in manifests:
            with self.subTest(manifest=manifest):
                result, data = self.run_sender(b'', manifest=manifest, receive=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(data, b'')

    def test_slow_receiver_has_bounded_write_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            (directory/'m.json').write_text(json.dumps(MANIFEST))
            with (directory/'f.bin').open('wb') as f:
                for sequence in range(1000):
                    f.write(frame(sequence))
            listener = socket.socket()
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            listener.bind(('127.0.0.1', 0)); listener.listen()
            connections = []
            def accept_without_reading():
                conn, _ = listener.accept()
                connections.append(conn)
            thread = threading.Thread(target=accept_without_reading); thread.start()
            result = subprocess.run([str(ROOT/'crx-send'), '--manifest', str(directory/'m.json'),
                                     '--connect', f'127.0.0.1:{listener.getsockname()[1]}', '--mock',
                                     str(directory/'f.bin'), '--frames', '1000', '--timeout-ms', '50'],
                                    capture_output=True, timeout=3)
            thread.join(); listener.close()
            for conn in connections:
                conn.close()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'ABORT', result.stderr)

    def test_peer_disconnect_is_error(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            (directory/'m.json').write_text(json.dumps(MANIFEST))
            (directory/'f.bin').write_bytes(frame(0)*1000)
            listener = socket.socket()
            listener.bind(('127.0.0.1', 0)); listener.listen()
            def reset():
                conn, _ = listener.accept()
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                conn.close()
            thread = threading.Thread(target=reset); thread.start()
            result = subprocess.run([str(ROOT/'crx-send'), '--manifest', str(directory/'m.json'),
                                     '--connect', f'127.0.0.1:{listener.getsockname()[1]}', '--mock',
                                     str(directory/'f.bin'), '--frames', '1000'], capture_output=True, timeout=5)
            thread.join(); listener.close()
            self.assertNotEqual(result.returncode, 0)

if __name__ == '__main__':
    unittest.main()
