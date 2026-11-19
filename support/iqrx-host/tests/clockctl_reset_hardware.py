#!/usr/bin/env python3
"""Live regression: set +/-10 ppb, warm-reset STM, verify nominal and fresh IDs.

Requires the STM clock-control image, clockctl and probe-rs. Leaves nominal/idle.
"""
import argparse
import json
from pathlib import Path
import subprocess
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--probe", required=True)
    parser.add_argument("--cycles", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.cycles < 1:
        parser.error("--cycles must be positive")
    host = Path(__file__).resolve().parents[1] / "target/release/clockctl"
    records = []

    def run(command):
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            records.append({"command": list(map(str, command)), "error": "timeout"})
            raise
        records.append({"command": list(map(str, command)), "exit": result.returncode,
                        "stdout": result.stdout, "stderr": result.stderr})
        return result

    def clock(*command):
        result = run([str(host), "--port", args.port, *command])
        assert result.returncode == 0, result.stderr
        assert "status=0 " in result.stdout, result.stdout
        assert "applied_known=true" in result.stdout, result.stdout
        return result.stdout

    try:
        clock("nominal")
        for cycle in range(args.cycles):
            ppb = 10 if cycle % 2 == 0 else -10
            output = clock("set", str(ppb))
            assert f"requested_ppb={ppb} " in output, output
            code = 3355 if ppb > 0 else -3355
            assert f"programmed_code_dfc={code} " in output, output
            assert f"readback_code_dfc={code} " in output, output
            assert "readback_succeeded=true" in output, output
            reset = run(["probe-rs", "reset", "--chip", "STM32F746ZE",
                         "--probe", args.probe, "--protocol", "swd", "--speed", "1000"])
            assert reset.returncode == 0, reset.stderr
            time.sleep(1)
            output = clock("query")
            assert "requested_ppb=0 " in output, output
            assert "programmed_code_dfc=0 " in output, output
            assert "readback_code_dfc=0 " in output, output
            assert "request_watermark=0" in output, output
            print(f"warm reset {cycle + 1}/{args.cycles}: nominal verified", flush=True)
    finally:
        try:
            clock("nominal")
        finally:
            args.output.write_text(json.dumps(records, indent=2) + "\n")


if __name__ == "__main__":
    main()
