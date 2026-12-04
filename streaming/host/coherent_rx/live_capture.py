"""Validated, bounded live I/Q from the two bench RFSoCs.

Transport validates every received frame; the rolling window may evict old
samples, but never rewrites sample counters or silently bridges a gap. Samples
are provisional until a clean END; a live fault invalidates the current epoch.
The listener and SSH control are separate threads so display processing cannot
stall network draining. This module never controls the ESP32/reference source.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import copy
import json
import math
import os
from pathlib import Path
import re
import shlex
import socket
import threading
import time
import uuid

import numpy as np

from .protocol import END, TEST_PATTERN, StreamError, Validator, iter_frames, read_manifest


@dataclass
class CaptureConfig:
    left_host: str = '192.168.3.1'
    right_host: str = '192.168.4.1'
    username: str = 'xilinx'
    deployment_root: str = '/home/xilinx/crx-stream-db61ea2'
    bitstream: str = 'firmware/coherent_rx_stopfix.bit'
    left_port: int = 9000
    right_port: int = 9001
    retention_samples: int = 10_000_000
    connect_timeout: float = 45.0
    stream_timeout: float = 5.0
    ssh_password_env: str = 'CRX_SSH_PASSWORD'
    recording_directory: str | None = None
    recording_limit_bytes: int = 2_000_000_000  # Per board; hard-fail on quota.

    def __post_init__(self):
        for host in (self.left_host, self.right_host):
            if not re.fullmatch(r'[A-Za-z0-9_.-]+', host) or host.startswith('-'):
                raise ValueError('Invalid board hostname')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', self.username):
            raise ValueError('Invalid SSH username')
        if not all(type(p) is int and 0 <= p < 65536 for p in (self.left_port, self.right_port)):
            raise ValueError('Invalid capture ports')
        if self.left_port == self.right_port and self.left_port != 0:
            raise ValueError('Capture ports must differ')
        if type(self.retention_samples) is not int or not 4096 <= self.retention_samples <= 50_000_000:
            raise ValueError('Retention must be 4096–50,000,000 samples per receiver')
        if self.connect_timeout <= 0 or self.stream_timeout <= 0:
            raise ValueError('Capture timeouts must be positive')
        if self.recording_limit_bytes < 1_000_000:
            raise ValueError('Recording quota must be at least one MB')


@dataclass(frozen=True)
class SampleWindow:
    samples: np.ndarray
    first_sample: int
    manifest: dict
    received_monotonic: float

    @property
    def sample_rate(self):
        return self.manifest['sample_rate_num'] / self.manifest['sample_rate_den']

    @property
    def identity(self):
        return {k: self.manifest[k] for k in ('node_id', 'epoch_id', 'config_id', 'channel_mask')}


class RollingSamples:
    """Contiguous sample-indexed retention, independent of network buffering."""
    def __init__(self, capacity):
        if type(capacity) is not int or capacity < 1:
            raise ValueError('Positive integer retention capacity required')
        self.capacity = capacity
        self.lock = threading.RLock()
        self.chunks = deque()
        self.manifest = None
        self.next_sample = 0
        self.retained = 0
        self.evicted_samples = 0
        self.last_received = None
        self.frames = 0
        self.error = None
        self.ended = False

    def begin(self, manifest):
        with self.lock:
            if self.manifest is not None:
                raise StreamError('A rolling buffer cannot change epochs')
            self.manifest = copy.deepcopy(manifest)

    def append(self, first_sample, samples):
        values = np.asarray(samples, dtype=np.complex64)
        if values.ndim != 1 or not len(values) or not np.isfinite(values).all():
            raise StreamError('Invalid sample block')
        with self.lock:
            if self.manifest is None or self.error or self.ended:
                raise StreamError('No valid active stream')
            if first_sample != self.next_sample:
                raise StreamError(f'Live sample discontinuity: {first_sample} != {self.next_sample}')
            self.chunks.append((first_sample, values.copy()))
            self.next_sample += len(values)
            self.retained += len(values)
            self.frames += 1
            self.last_received = time.monotonic()
            while self.retained > self.capacity:
                at, old = self.chunks.popleft()
                remove = min(len(old), self.retained - self.capacity)
                if remove != len(old):
                    self.chunks.appendleft((at + remove, old[remove:]))
                self.retained -= remove
                self.evicted_samples += remove

    def snapshot(self):
        with self.lock:
            rate = None if self.manifest is None else self.manifest['sample_rate_num']/self.manifest['sample_rate_den']
            return dict(manifest=copy.deepcopy(self.manifest), frames=self.frames,
                        first_sample=self.next_sample-self.retained, next_sample=self.next_sample,
                        retained_samples=self.retained, evicted_samples=self.evicted_samples,
                        retained_seconds=None if rate is None else self.retained/rate,
                        received_age_s=None if self.last_received is None else time.monotonic()-self.last_received,
                        complete=self.ended and self.error is None, error=self.error,
                        live_samples_provisional=not self.ended)

    def window(self, start, count):
        if type(start) is not int or type(count) is not int or count <= 0:
            raise ValueError('Integer start and positive count required')
        with self.lock:
            if self.error:
                raise StreamError(self.error)
            if self.manifest is None or start < self.next_sample-self.retained or start+count > self.next_sample:
                raise StreamError('Requested samples are not retained yet or have been evicted')
            out = np.empty(count, dtype=np.complex64)
            copied = 0
            for at, values in self.chunks:
                lo, hi = max(start, at), min(start+count, at+len(values))
                if hi > lo:
                    out[lo-start:hi-start] = values[lo-at:hi-at]
                    copied += hi-lo
            if copied != count:
                raise StreamError('Retained sample window contains a gap')
            return SampleWindow(out, start, copy.deepcopy(self.manifest), self.last_received)

    def latest(self, count):
        with self.lock:
            return self.window(self.next_sample-count, count)


def source_address(board_host):
    """Ask the routing table; do not hard-code the Mac USB interface address."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((board_host, 9))
        return probe.getsockname()[0]


def validate_center_frequency(frequency_hz):
    if not math.isfinite(frequency_hz) or not (10e6 <= frequency_hz <= 1900e6 or 2100e6 <= frequency_hz <= 3800e6):
        raise ValueError('Receiver center must be 10–1900 or 2100–3800 MHz; the Nyquist boundary is excluded')


def remote_command(config, side, host_address, port, session_id, frequency_hz):
    if side not in ('left', 'right') or not re.fullmatch('[a-f0-9]{32}', session_id):
        raise ValueError('Invalid acquisition identity')
    root = config.deployment_root
    args = ['env', 'PYTHONPATH='+root+'/runtime', 'XILINX_XRT=/usr', 'BOARD=RFSoC4x2',
            '/usr/local/share/pynq-venv/bin/python3', '-u', 'streaming/board/capture_existing.py',
            '--config', 'node.json', '--bitstream', config.bitstream,
            '--dtbo', 'streaming/board/coherent-rx-overlay.dtbo',
            '--manifest', f'{side}-aoa-{session_id}.json',
            '--connect', f'{host_address}:{port}', '--channel', '1']
    if frequency_hz is not None:
        validate_center_frequency(frequency_hz)
        args += ['--frequency-hz', str(float(frequency_hz))]
    inner = 'cd '+shlex.quote(root)+' && exec '+shlex.join(args)
    return 'sudo -p CRX_SUDO_PASSWORD: sh -c '+shlex.quote(inner)


class LiveCapture:
    def __init__(self, config=None):
        self.config = config or CaptureConfig()
        self._guard = threading.RLock()
        self._stop = threading.Event()
        self._listeners = {}
        self._connections = {}
        self._threads = []
        self._processes = {}
        self.buffers = {}
        self._logs = {'left': deque(maxlen=30), 'right': deque(maxlen=30)}
        self.state = 'idle'
        self.error = None
        self.session_id = None
        self.frequency_hz = None

    def start(self, frequency_hz=None):
        # Fail before opening any socket if this optional control dependency is missing.
        try:
            import pexpect  # noqa: F401
        except ImportError as exc:
            raise RuntimeError('Live hardware capture requires pexpect; install the live extra') from exc
        with self._guard:
            if self.state in ('starting', 'streaming', 'stopping') or any(t.is_alive() for t in self._threads):
                raise RuntimeError('Capture already active or still stopping')
            if frequency_hz is not None:
                validate_center_frequency(frequency_hz)
            self._stop.clear()
            self.error = None
            self.state = 'starting'
            self.session_id = uuid.uuid4().hex
            self.frequency_hz = frequency_hz
            self.buffers = {side: RollingSamples(self.config.retention_samples) for side in ('left','right')}
            self._logs = {side: deque(maxlen=30) for side in ('left','right')}
            self._threads = []
            self._listeners = {}
            self._connections = {}
            self._processes = {}
            endpoints = {}
            try:
                for side in ('left','right'):
                    address = source_address(getattr(self.config, side+'_host'))
                    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    listener.bind((address, getattr(self.config, side+'_port')))
                    listener.listen(1)
                    listener.settimeout(0.5)
                    self._listeners[side] = listener
                    endpoints[side] = (address, listener.getsockname()[1])
            except Exception:
                for listener in self._listeners.values():
                    listener.close()
                self.state = 'error'
                raise
            for side in ('left','right'):
                for target, args in ((self._receive, (side,)), (self._control, (side, *endpoints[side]))):
                    thread = threading.Thread(target=target, args=args, daemon=True, name=f'crx-{side}-{target.__name__}')
                    self._threads.append(thread)
                    thread.start()
        return self.status()

    def _fail(self, side, error):
        message = f'{side}: {error}'
        with self._guard:
            if self._stop.is_set():
                return
            self.error = message
            self.state = 'error'
            for buffer in self.buffers.values():
                with buffer.lock:
                    buffer.error = message
            self._stop.set()
            self._close_sockets()

    def _close_sockets(self):
        for connection in list(self._connections.values()):
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        for listener in list(self._listeners.values()):
            listener.close()

    def _receive(self, side):
        record = None
        path = None
        recorded = 0
        complete = False
        try:
            deadline = time.monotonic()+self.config.connect_timeout
            while not self._stop.is_set():
                try:
                    connection, peer = self._listeners[side].accept()
                    break
                except socket.timeout:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Board did not connect before the capture deadline')
            else:
                return
            if peer[0] != socket.gethostbyname(getattr(self.config, side+'_host')):
                connection.close()
                raise StreamError('Connection is not from the configured board')
            connection.settimeout(self.config.stream_timeout)
            with self._guard:
                self._connections[side] = connection
            with connection, connection.makefile('rb') as stream:
                manifest, raw = read_manifest(stream)
                if manifest['node_id'] != (1 if side == 'left' else 2) or manifest['channel_mask'] != 2:
                    raise StreamError('Expected configured receiver identity and ADC_B only')
                if manifest['sample_rate_num']/manifest['sample_rate_den'] != 5_000_000:
                    raise StreamError('Expected nominal 5 MS/s stream')
                selected = manifest.get('hardware',{}).get('config',{}).get('rf_center_hz')
                if self.frequency_hz is not None and selected != self.frequency_hz:
                    raise StreamError('Board capture frequency differs from the requested center')
                self.buffers[side].begin(manifest)
                if self.config.recording_directory:
                    directory = Path(self.config.recording_directory)
                    directory.mkdir(parents=True, exist_ok=True)
                    path = directory/f'{side}-{self.session_id}.crx.partial'
                    record = path.open('xb')
                    record.write(raw)
                    recorded = len(raw)
                validator = Validator(manifest)
                for frame, header, payload in iter_frames(stream, validator):
                    if frame.flags & TEST_PATTERN:
                        raise StreamError('Test patterns cannot feed the emitter display')
                    if record:
                        length = len(header)+len(payload)
                        if recorded+length > self.config.recording_limit_bytes:
                            raise StreamError('Raw recording quota reached; acquisition stopped')
                        record.write(header)
                        record.write(payload)
                        recorded += length
                    if frame.flags & END:
                        complete = True
                        with self.buffers[side].lock:
                            self.buffers[side].ended = True
                        break
                    iq = np.frombuffer(payload, dtype='<i2').reshape(-1,2)
                    samples = iq[:,0].astype(np.float32)+1j*iq[:,1]
                    self.buffers[side].append(frame.first_sample, samples)
                    with self._guard:
                        if not self._stop.is_set() and all(b.frames for b in self.buffers.values()):
                            self.state = 'streaming'
                if complete and stream.read(1):
                    complete = False
                    raise StreamError('Trailing bytes after END')
                if not self._stop.is_set():
                    self._fail(side, 'Stream ended; a fresh epoch and calibration are required')
        except Exception as exc:
            if not self._stop.is_set():
                self._fail(side, str(exc))
        finally:
            if record:
                record.close()
                if complete:
                    path.rename(path.with_suffix(''))
                summary = dict(complete=complete, bytes=recorded, error=self.error,
                               manifest=self.buffers[side].snapshot()['manifest'])
                path.with_suffix('.summary.json').write_text(json.dumps(summary, indent=2)+'\n')

    def _control(self, side, host_address, port):
        import pexpect
        config = self.config
        host = getattr(config, side+'_host')
        password = os.environ.get(config.ssh_password_env)
        command = remote_command(config, side, host_address, port, self.session_id, self.frequency_hz)
        args = ['-tt', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=5',
                '-o', 'ServerAliveCountMax=2', '-o', 'StrictHostKeyChecking=yes',
                f'{config.username}@{host}', command]
        child = None
        try:
            child = pexpect.spawn('ssh', args, encoding='utf8', timeout=1, echo=False)
            with self._guard:
                self._processes[side] = child
            while not self._stop.is_set():
                result = child.expect([r'(?i)password:', 'CRX_SUDO_PASSWORD:', pexpect.EOF, pexpect.TIMEOUT])
                if child.before:
                    text = child.before.replace(password, '[redacted]') if password else child.before
                    self._logs[side].extend(line for line in text.splitlines() if line.strip())
                if result in (0,1):
                    if password is None:
                        raise RuntimeError(f'SSH/sudo needs credentials; set {config.ssh_password_env} in the server environment')
                    child.sendline(password)
                elif result == 2:
                    child.close()
                    if child.exitstatus != 0:
                        raise RuntimeError('Board supervisor exited unsuccessfully: '+'; '.join(self._logs[side])[-1500:])
                    if not self._stop.is_set():
                        raise RuntimeError('Board supervisor ended unexpectedly')
                    break
        except Exception as exc:
            self._fail(side, str(exc))
        finally:
            if child is not None and child.isalive():
                # CTRL-C unwinds Python's finally before terminating the SSH PTY.
                child.sendcontrol('c')
                try:
                    child.expect(pexpect.EOF, timeout=5)
                except (pexpect.TIMEOUT, pexpect.EOF):
                    pass
                child.close(force=True)

    def stop(self):
        with self._guard:
            if self.state == 'idle':
                return self.status()
            was_error = self.state == 'error'
            if not was_error:
                self.state = 'stopping'
            self._stop.set()
            self._close_sockets()
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=7)
        with self._guard:
            if any(t.is_alive() for t in self._threads):
                self.state = 'error'
                self.error = 'Capture control has not stopped; do not start another epoch'
            elif not was_error:
                self.state = 'stopped'
        return self.status()

    def status(self):
        with self._guard:
            return dict(state=self.state, error=self.error, session_id=self.session_id,
                        frequency_hz=self.frequency_hz, calibration_required=True,
                        receivers={side: dict(host=getattr(self.config, side+'_host'),
                                   **buffer.snapshot(), control_log=list(self._logs[side]))
                                   for side,buffer in self.buffers.items()})

    def latest(self, side, count):
        return self.buffers[side].latest(count)

    def window(self, side, start, count):
        return self.buffers[side].window(start,count)

    def latest_pair(self, count):
        """Independent windows for calibration; they are NOT time-aligned."""
        return {side:self.latest(side,count) for side in ('left','right')}

    def aligned_window(self, delay_samples, count, *, reference_start=None):
        """Apply a calibrated right_index=left_index+delay mapping, no phase fit."""
        from .calibration import interpolate
        if not math.isfinite(delay_samples) or type(count) is not int or not 1 <= count <= 2**22:
            raise ValueError('Finite delay and bounded positive sample count required')
        left, right = self.buffers['left'].snapshot(), self.buffers['right'].snapshot()
        if not left['manifest'] or not right['manifest']:
            raise StreamError('Both streams are required')
        stop = min(left['next_sample'], math.floor(right['next_sample']-delay_samples)-66)
        start = stop-count if reference_start is None else reference_start
        if type(start) is not int or start < 0:
            raise ValueError('Reference window start must be a nonnegative integer')
        bstart = math.floor(start+delay_samples)-64
        a = self.window('left',start,count)
        b = self.window('right',bstart,count+130)
        if a.sample_rate != b.sample_rate:
            raise StreamError('Receiver nominal sample rates differ')
        aligned = interpolate(b.samples, start+delay_samples-bstart, count)
        return dict(left=a.samples, right=aligned, left_start=start,
                    right_start=start+delay_samples, manifests={'left':a.manifest,'right':b.manifest},
                    sample_rate_hz=a.sample_rate, delay_samples=delay_samples,
                    received_monotonic=min(a.received_monotonic,b.received_monotonic))
