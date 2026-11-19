#!/usr/bin/env python3
"""Exercise the clockctl executable with a simulated CDC peer, never hardware.

Build the host binaries first, then run this script on Linux. macOS is skipped
because serialport's device-open baud ioctl is unsupported by pseudoterminals.
Native Rust tests use an already opened TTY pair to cover fragmented replies on
macOS too. The pure Rust tests separately exercise firmware state and the driver.
"""

import argparse
import errno
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import sys
import time
import tty


UNKNOWN = -(1 << 31)


def reply(op, request_id, *, status=0, flags=8, target=0, code=0,
          readback=0, watermark=7, version=1):
    payload = struct.pack("<BBBBIiiiI", version, status, flags, op, request_id,
                          target, code, readback, watermark)
    return b"\x5aK" + struct.pack("<H", len(payload)) + payload


def run_case(binary, name, arguments, exchanges, success, contains):
    master, slave = pty.openpty()
    tty.setraw(slave)
    process = None
    try:
        process = subprocess.Popen(
            [str(binary), "--port", os.ttyname(slave), *arguments],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        buffered = bytearray()
        received = []
        saw_stop = False
        start = time.monotonic()
        while process.poll() is None:
            assert time.monotonic() - start < 6, f"{name}: process hung"
            if not select.select([master], [], [], 0.05)[0]:
                continue
            try:
                data = os.read(master, 4096)
            except OSError as error:
                if error.errno == errno.EIO:
                    continue
                raise
            buffered.extend(data)
            while buffered:
                if buffered[0] == ord("x"):
                    saw_stop = True
                    del buffered[0]
                    continue
                assert buffered[0] == 0xA5, f"{name}: unexpected byte {buffered[0]}"
                if len(buffered) < 4:
                    break
                assert buffered[1] == ord("K"), f"{name}: unexpected command"
                length = int.from_bytes(buffered[2:4], "little")
                assert length == 10, f"{name}: unexpected payload length {length}"
                if len(buffered) < 4 + length:
                    break
                version, op, request_id, value = struct.unpack(
                    "<BBIi", buffered[4:4 + length]
                )
                del buffered[:4 + length]
                assert version == 1 and saw_stop, f"{name}: missing version/stop"
                actual = (op, request_id, value)
                assert len(received) < len(exchanges), f"{name}: extra request {actual}"
                expected, response = exchanges[len(received)]
                assert actual == expected, f"{name}: expected {expected}, got {actual}"
                received.append(actual)
                if response is not None:
                    os.write(master, response)
        stdout, stderr = process.communicate(timeout=1)
        output = stdout + stderr
        assert received == [request for request, _ in exchanges], (
            f"{name}: incomplete exchanges {received}\n{output}"
        )
        assert (process.returncode == 0) == success, (
            f"{name}: exit {process.returncode}\n{output}"
        )
        for expected in contains:
            assert expected in output, f"{name}: missing {expected!r}\n{output}"
        print(f"PASS {name}")
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate()
        os.close(master)
        os.close(slave)


def main():
    if sys.platform != "linux":
        print("SKIP: executable PTY suite requires Linux; macOS serialport open "
              "returns ENOTTY for pseudoterminals (no hardware used)")
        return 77
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=(
        Path(__file__).resolve().parents[1] / "target/release/clockctl"
    ))
    binary = parser.parse_args().binary.resolve()
    assert binary.is_file(), f"build clockctl first: missing {binary}"
    query = ((0, 0, 0), reply(0, 0))
    cases = [
        ("query cached status", ["query"], [query], True,
         ["request_watermark=7", "applied_known=true", "write_succeeded=false"]),
        ("negative absolute and automatic ID", ["set", "-10"],
         [query, ((1, 8, -10), reply(1, 8, flags=15, target=-10,
                                  code=-3355, readback=-3355, watermark=8))], True,
         ["request_id=8", "requested_ppb=-10", "programmed_ppb_est=-10"]),
        ("negative relative and explicit retry ID", ["--request-id", "7", "add", "-10"],
         [query, ((2, 7, -10), reply(2, 7, flags=15, target=100,
                                  code=33554, readback=33554))], True,
         ["request_id=7", "requested_ppb=100", "accepted=true"]),
        ("stale ID rejection", ["--request-id", "6", "add", "10"],
         [query, ((2, 6, 10), reply(2, 6, status=3, target=10))], False,
         ["status=3", "accepted=false"]),
        ("write failure preserves acceptance", ["set", "10"],
         [query, ((1, 8, 10), reply(1, 8, status=4, flags=1, target=10,
                                  code=UNKNOWN, readback=UNKNOWN, watermark=8))], False,
         ["status=4", "accepted=true", "write_succeeded=false"]),
        ("readback failure preserves write result", ["set", "10"],
         [query, ((1, 8, 10), reply(1, 8, status=5, flags=3, target=10,
                                  code=3355, readback=UNKNOWN, watermark=8))], False,
         ["status=5", "write_succeeded=true", "readback_succeeded=false"]),
        ("nominal operation", ["nominal"],
         [query, ((3, 8, 0), reply(3, 8, flags=15, watermark=8))], True,
         ["requested_ppb=0", "readback_code_dfc=0"]),
        ("acknowledgment ID mismatch", ["query"],
         [((0, 0, 0), reply(0, 99))], False, ["ID mismatch"]),
        ("acknowledgment operation mismatch", ["query"],
         [((0, 0, 0), reply(1, 0))], False, ["operation mismatch"]),
        ("unsupported acknowledgment version", ["query"],
         [((0, 0, 0), reply(0, 0, version=2))], False, ["invalid clock reply"]),
        ("acknowledgment timeout", ["query"],
         [((0, 0, 0), None)], False, ["timed out"]),
    ]
    for case in cases:
        run_case(binary, *case)
    print(f"{len(cases)} simulated executable cases passed; no hardware used")
    return 0


if __name__ == "__main__":
    sys.exit(main())
