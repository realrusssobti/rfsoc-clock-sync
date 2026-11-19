# STM clock-control protocol

Version 1 remains integer ppb. Version 2 uses signed SiT5501 range-6 DFC
counts for exact sub-ppb control. Both versions share one actuator, mutation
watermark, and last-mutation replay history. The existing `K` envelope carries
either version; frame lengths remain 10 request bytes and 24 response bytes.

| Field | Version 1 | Version 2 |
|---|---|---|
| Byte 0 | `1` | `2` |
| Request bytes 6–9 | signed ppb | signed DFC counts |
| Response bytes 8–11 | requested ppb | requested DFC target |
| Operations | query 0, absolute 1, relative 2, nominal 3 | same |
| Other response fields | flags, status, IDs, raw programmed/readback codes | same |

One DFC count is nominally `100000 / 33554431 = 0.0029802323` ppb. Version 2
accepts absolute targets only within ±335544 counts, preserving the existing
±1000 ppb software envelope. Conversion values are not measured frequency.
Relative v2 commands add counts to the verified physical setting. Unknown state,
overflow, and out-of-envelope resulting targets are rejected without programming.

V1 query remains available after v2 programming and reports rounded ppb plus
exact programmed/readback codes. A v1 relative request cannot preserve a
fractional-ppb target, so it returns `Unknown` without programming unless the
current code is exactly representable by v1. V1 absolute/nominal and v2
absolute/nominal can recover unknown state. A rejected v1 relative operation
can retain flag 3 (physical state known): the rejection concerns the unavailable
integer-ppb base, not loss of the verified DFC value.

A replay must use the same version, operation, ID and value. New syntactically
valid mutations consume an ID even when rejected or failed; queries do not.
Cross-version ID reuse conflicts. Hardware failures clear verified applied state;
the terminal acknowledgment is cached without retrying I2C. No exactly-once
promise survives an STM reset.

Firmware uses `ControlState::handle_payload(payload, programming_closure)` to
validate and dispatch both versions. The closure programs and verifies a raw
DFC code with range and output-enable protections. `verified_code()` returns
the known applied setting for either protocol. Existing v1 startup assignments
remain supported.

Host examples (exclusive STM-port ownership, acquisition stopped):

```sh
clockctl --port <STM-port> query-dfc
clockctl --port <STM-port> set-dfc -1
clockctl --port <STM-port> nominal
```

`clockctl` stops/drains forwarding first and leaves it stopped. V2 itself does
not provide continuous-stream arbitration or sample-domain actuation timestamps.
