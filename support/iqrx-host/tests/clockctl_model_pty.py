#!/usr/bin/env python3
"""Drive the real clockctl binary through a PTY and a stateful Rust model peer.

Build the peer and CLI first. The peer retains ControlState and mock SiT5501
registers across CLI processes, so retries and recovery exercise the production
state machine and write_dfc/read_dfc implementation rather than canned ACKs.
It does not model the STM executor, DMA/USB streaming, or physical hardware.
Linux only: serialport cannot open macOS PTYs with its baud ioctl.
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


def framed(payload):
    return b"\x5aK" + struct.pack("<H", len(payload)) + payload


class ModelPeer:
    def __init__(self, binary):
        self.process = subprocess.Popen(
            [str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        self.writes = 0

    def readline(self):
        if not select.select([self.process.stdout], [], [], 5)[0]:
            raise TimeoutError("clock peer did not answer within 5 seconds")
        response = self.process.stdout.readline()
        if not response:
            raise RuntimeError("clock peer exited unexpectedly")
        return response.strip()

    def command(self, command):
        self.process.stdin.write(command + "\n")
        self.process.stdin.flush()
        response = self.readline()
        assert response.startswith("READY "), f"peer command failed: {response}"

    def exchange(self, payload):
        self.process.stdin.write(payload.hex() + "\n")
        self.process.stdin.flush()
        line = self.readline()
        response_hex, writes, register_code, output_enabled, range_code = line.split()
        self.writes = int(writes)
        self.register_code = int(register_code)
        self.output_enabled = bool(int(output_enabled))
        self.range_code = int(range_code)
        response = bytes.fromhex(response_hex)
        assert len(response) == 24, f"model returned {len(response)}-byte reply"
        assert self.output_enabled, "DFC write changed the preserved output-enable bit"
        assert self.range_code == 6, f"expected range 6, got {self.range_code}"
        return response

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=2)


def run_cli(binary, peer, args, expected_requests, success, snippets):
    master, slave = pty.openpty()
    tty.setraw(slave)
    process = subprocess.Popen(
        [str(binary), "--port", os.ttyname(slave), *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
    )
    data = bytearray()
    requests = []
    saw_stop = False
    start = time.monotonic()
    try:
        while process.poll() is None:
            assert time.monotonic() - start < 8, f"hung: {args}"
            if not select.select([master], [], [], .05)[0]:
                continue
            try:
                data.extend(os.read(master, 4096))
            except OSError as error:
                if error.errno == errno.EIO:
                    continue
                raise
            while data:
                if data[0] == ord("x"):
                    saw_stop = True
                    del data[0]
                    continue
                assert len(data) < 4 or data[0] == 0xA5, f"unexpected serial bytes {data[:8]!r}"
                if len(data) < 4:
                    break
                assert data[1] == ord("K"), f"unexpected command {data[1]}"
                length = int.from_bytes(data[2:4], "little")
                if len(data) < 4 + length:
                    break
                payload = bytes(data[4:4 + length])
                del data[:4 + length]
                assert saw_stop, "clock request was sent before the stream-stop byte"
                assert length == 10, f"unexpected request size {length}"
                version, op, request_id, value = struct.unpack("<BBIi", payload)
                assert version == 1
                observed = (op, request_id, value)
                assert len(requests) < len(expected_requests), f"extra request {observed}"
                assert observed == expected_requests[len(requests)], (
                    f"expected {expected_requests[len(requests)]}, got {observed}"
                )
                requests.append(observed)
                os.write(master, framed(peer.exchange(payload)))
        stdout, stderr = process.communicate(timeout=2)
        output = stdout + stderr
        assert requests == expected_requests, f"missing request(s): {requests}\n{output}"
        assert (process.returncode == 0) == success, f"exit {process.returncode}\n{output}"
        for snippet in snippets:
            assert snippet in output, f"missing {snippet!r}\n{output}"
        print("PASS", " ".join(args))
        return peer.writes
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
        os.close(master)
        os.close(slave)


def main():
    if sys.platform != "linux":
        print("SKIP: modeled executable PTY suite requires Linux")
        return 77
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clockctl", type=Path, default=(
        Path(__file__).resolve().parents[1] / "target/release/clockctl"))
    parser.add_argument("--peer", type=Path, default=(
        Path(__file__).resolve().parents[2] / "clock-control/target/release/examples/clock_peer"))
    args = parser.parse_args()
    cli, peer_bin = args.clockctl.resolve(), args.peer.resolve()
    assert cli.is_file(), f"build clockctl first: missing {cli}"
    assert peer_bin.is_file(), f"build clock_peer first: missing {peer_bin}"
    peer = ModelPeer(peer_bin)
    try:
        writes = 0
        # Startup nominal state is known; query does not alter the watermark.
        writes = run_cli(cli, peer, ["query"], [(0, 0, 0)], True,
                         ["status=0", "requested_ppb=0", "request_watermark=0"])
        # Signed absolute, then relative actuation through the mock register driver.
        writes = run_cli(cli, peer, ["set", "-10"], [(0, 0, 0), (1, 1, -10)], True,
                         ["requested_ppb=-10", "write_succeeded=true"])
        assert writes == 1, f"absolute request expected one I2C write, got {writes}"
        assert peer.register_code == -3355, f"unexpected signed mock DFC value {peer.register_code}"
        writes = run_cli(cli, peer, ["add", "25"], [(0, 0, 0), (2, 2, 25)], True,
                         ["requested_ppb=15"])
        assert writes == 2, "relative request did not use the shared state and register model"
        assert peer.register_code == 5033, f"unexpected relative mock DFC value {peer.register_code}"
        # Identical request ID/value is acknowledged from cache without another write.
        writes = run_cli(cli, peer, ["--request-id", "2", "add", "25"],
                         [(0, 0, 0), (2, 2, 25)], True, ["requested_ppb=15"])
        assert writes == 2, "duplicate retry caused an additional I2C write"
        # Query is interposed; cached retry remains valid. A same-ID changed payload conflicts.
        run_cli(cli, peer, ["query"], [(0, 0, 0)], True, ["request_watermark=2"])
        run_cli(cli, peer, ["--request-id", "2", "add", "25"],
                [(0, 0, 0), (2, 2, 25)], True, ["requested_ppb=15"])
        assert peer.writes == 2, "retry after an intervening query caused another I2C write"
        run_cli(cli, peer, ["--request-id", "2", "add", "24"],
                [(0, 0, 0), (2, 2, 24)], False, ["status=3", "accepted=false"])
        run_cli(cli, peer, ["--request-id", "1", "set", "20"],
                [(0, 0, 0), (1, 1, 20)], False, ["status=3", "accepted=false"])
        run_cli(cli, peer, ["--request-id", "3", "add", "1000"],
                [(0, 0, 0), (2, 3, 1000)], False, ["status=2", "accepted=false"])
        assert peer.writes == 2, "conflicting or stale request mutated the clock registers"
        assert peer.register_code == 5033, "rejected request changed the mock DFC registers"

        # I2C write failure makes applied state unknown; relative is blocked until nominal.
        peer.command("fail_write")
        run_cli(cli, peer, ["set", "30"], [(0, 0, 0), (1, 4, 30)], False,
                ["status=4", "accepted=true", "applied_known=false"])
        writes = peer.writes
        run_cli(cli, peer, ["--request-id", "4", "set", "30"],
                [(0, 0, 0), (1, 4, 30)], False, ["status=4", "accepted=true"])
        assert peer.writes == writes, "retry of failed mutation caused an extra I2C write"
        writes = peer.writes
        run_cli(cli, peer, ["add", "1"], [(0, 0, 0), (2, 5, 1)], False,
                ["status=6", "accepted=false"])
        assert peer.writes == writes, "relative request actuated while state was unknown"
        run_cli(cli, peer, ["nominal"], [(0, 0, 0), (3, 6, 0)], True,
                ["status=0", "requested_ppb=0"])
        assert peer.register_code == 0

        # Readback failure records a successful write but unknown application; nominal recovers.
        peer.command("fail_readback")
        run_cli(cli, peer, ["set", "-40"], [(0, 0, 0), (1, 7, -40)], False,
                ["status=5", "write_succeeded=true", "readback_succeeded=false"])
        run_cli(cli, peer, ["add", "1"], [(0, 0, 0), (2, 8, 1)], False,
                ["status=6", "accepted=false"])
        run_cli(cli, peer, ["nominal"], [(0, 0, 0), (3, 9, 0)], True,
                ["status=0", "readback_code_dfc=0"])
        assert peer.register_code == 0
        assert peer.writes == 5, f"expected five successful I2C writes, got {peer.writes}"
        print("Modeled CLI E2E cases passed; persistent Rust ControlState and mock I2C used")
        return 0
    finally:
        peer.close()


if __name__ == "__main__":
    sys.exit(main())
