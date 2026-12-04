"""Deliberately stall a bench stream; the output is fault evidence, not RF data."""
import argparse
import socket
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()
    # Reserve the evidence file before accepting a connection; never overwrite.
    with args.output.open("xb") as stream, socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        listener.bind(("0.0.0.0", args.port))
        listener.listen(1)
        listener.settimeout(180)
        connection, address = listener.accept()
        print(f"Accepted {address}", flush=True)
        with connection:
            connection.settimeout(15)
            total, stalled = 0, False
            while True:
                block = connection.recv(65536)
                if not block:
                    break
                stream.write(block)
                total += len(block)
                if total >= 1048576 and not stalled:
                    print(f"Pausing reads for 3 seconds after {total} bytes", flush=True)
                    time.sleep(3)
                    stalled = True
            print(f"EOF after {total} bytes; stall injected: {stalled}", flush=True)
            if not stalled:
                raise RuntimeError("Stream ended before fault injection")


if __name__ == "__main__":
    main()
