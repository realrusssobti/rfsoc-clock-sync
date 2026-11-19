#!/usr/bin/env bash
# Linux PTYs exercise the real CLI without opening any physical serial device.
# The repository is mounted read-only; builds live only in an ephemeral container.
set -euo pipefail

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
image=${CLOCK_E2E_IMAGE:-rust:1.95-bookworm@sha256:6258907abe69656e41cd992e0b705cdcfabcbbe3db374f92ed2d47121282d4a1}

docker run --rm --cap-drop=ALL \
    --mount "type=bind,source=$repo_root,target=/src,readonly" \
    --workdir /tmp "$image" sh -eu -c '
    mkdir /tmp/clock-control /tmp/iqrx-host
    cp /src/clock-control/Cargo.toml /src/clock-control/Cargo.lock /tmp/clock-control/
    cp -a /src/clock-control/src /src/clock-control/examples /tmp/clock-control/
    cp /src/iqrx-host/Cargo.toml /src/iqrx-host/Cargo.lock /src/iqrx-host/build.rs /tmp/iqrx-host/
    cp -a /src/iqrx-host/src /src/iqrx-host/tests /tmp/iqrx-host/
    cargo build --release --locked --manifest-path /tmp/iqrx-host/Cargo.toml --bin clockctl
    cargo build --release --locked --manifest-path /tmp/clock-control/Cargo.toml --example clock_peer
    python3 /tmp/iqrx-host/tests/clockctl_pty.py
    python3 /tmp/iqrx-host/tests/clockctl_model_pty.py
'
