from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket
import sys

from .protocol import StreamError, inspect
from .recording import export_iq, record


def _dump(value, output=None):
    if output:
        with Path(output).open('x', encoding='utf-8') as stream:
            json.dump(value, stream, indent=2, allow_nan=False)
            stream.write('\n')
    else:
        print(json.dumps(value, indent=2, allow_nan=False))


def parser():
    p = argparse.ArgumentParser(description='Continuous RFSoC I/Q recording and offline cross-node calibration')
    sub = p.add_subparsers(dest='command', required=True)
    rec = sub.add_parser('record', help='connect to a board sender and record one finite epoch')
    rec.add_argument('host', help='board hostname, or local bind address with --listen')
    rec.add_argument('--listen', action='store_true', help='accept one inbound connection from crx-send --connect')
    rec.add_argument('output', type=Path)
    rec.add_argument('--port', type=int, default=9000)
    rec.add_argument('--timeout', type=float, default=10.0, help='socket inactivity timeout in seconds')
    ins = sub.add_parser('inspect', help='validate every block and require a clean END')
    ins.add_argument('recording', type=Path)
    ins.add_argument('--verify-pattern', action='store_true', help='verify FPGA I=n,Q=~n digital pattern in every channel')
    exp = sub.add_parser('export', help='export an uncorrected bounded channel window as ci16_le')
    exp.add_argument('recording', type=Path)
    exp.add_argument('output', type=Path)
    exp.add_argument('--start', type=int, default=0)
    exp.add_argument('--count', type=int, required=True)
    exp.add_argument('--channel', type=int, default=0)
    cal = sub.add_parser('calibrate', help='fit an overlapping broadband pilot; rejects tone/ambiguous timing')
    cal.add_argument('reference', type=Path)
    cal.add_argument('target', type=Path)
    cal.add_argument('output', type=Path)
    cal.add_argument('--reference-start', type=int, default=0)
    cal.add_argument('--target-start', type=int, default=0)
    cal.add_argument('--count', type=int, default=262144)
    cal.add_argument('--reference-channel', type=int, default=0)
    cal.add_argument('--target-channel', type=int, default=0)
    cal.add_argument('--max-delay', type=int, default=4096)
    app = sub.add_parser('apply', help='apply an epoch-bound calibration to a bounded target window')
    app.add_argument('target', type=Path)
    app.add_argument('calibration', type=Path)
    app.add_argument('output', type=Path, help='NumPy complex64 file (.npy) on reference sample grid')
    app.add_argument('--reference-start', type=int, required=True)
    app.add_argument('--count', type=int, required=True)
    app.add_argument('--allow-extrapolation', action='store_true', help='explicitly assume calibration holds outside fitted pilot window')
    return p


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == 'record':
            if not 0 < args.timeout < float('inf') or not 0 < args.port <= 65535:
                raise ValueError('positive finite timeout and valid port required')
            if args.listen:
                with socket.create_server((args.host, args.port), family=socket.AF_INET) as listener:
                    listener.settimeout(args.timeout)
                    print(f'Listening on {args.host}:{args.port}', file=sys.stderr, flush=True)
                    connection, _ = listener.accept()
            else:
                connection = socket.create_connection((args.host, args.port), timeout=args.timeout)
            with connection:
                connection.settimeout(args.timeout)
                with connection.makefile('rb', buffering=1 << 20) as stream:
                    _dump(record(stream, args.output))
        elif args.command == 'inspect':
            with args.recording.open('rb') as stream:
                _dump(inspect(stream, verify_pattern=args.verify_pattern))
        elif args.command == 'export':
            _dump(export_iq(args.recording, args.output, args.start, args.count, args.channel))
        elif args.command == 'calibrate':
            from .calibration import calibrate_files
            _dump(calibrate_files(args.reference, args.target, args.reference_start, args.target_start,
                                  args.count, args.reference_channel, args.target_channel, args.max_delay), args.output)
        elif args.command == 'apply':
            import numpy as np
            from .calibration import apply_file
            calibration = json.loads(args.calibration.read_text())
            values, metadata = apply_file(args.target, calibration, args.reference_start, args.count, args.allow_extrapolation)
            sidecar = Path(str(args.output) + '.json')
            if args.output.exists() or sidecar.exists():
                raise FileExistsError(args.output)
            with args.output.open('xb') as stream:
                np.save(stream, values, allow_pickle=False)
            metadata['calibration_file'] = str(args.calibration)
            _dump(metadata, sidecar)
        return 0
    except (StreamError, OSError, ValueError, KeyError, TypeError, OverflowError, ImportError) as exc:
        print(f'coherent-rx: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
