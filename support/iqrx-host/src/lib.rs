//! Host side of the radar links: the stm-link request framing, the
//! receiver's frame stream (keep in step with firmware/src/protocol.rs and
//! stm-link/src/main.rs), and loading RAM images through the STM.

pub mod phase_lock;
pub mod clock_kalman;
pub mod chirp_lock;

use std::io::{ErrorKind, Read, Write};
use std::path::Path;
use std::process::Command;
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail, ensure};

pub const MAGIC: &[u8; 4] = b"eSDR";
pub const HEADER_BYTES: usize = 16;
pub const KIND_IQ: u8 = b'I';
pub const KIND_IQ12: u8 = b'J';
pub const KIND_STATUS: u8 = b'S';
pub const MAX_PAYLOAD: usize = 8192;

/// Versioned STM clock-control request carried by the existing `A5` framing.
pub const CLOCK_COMMAND: u8 = b'K';
pub const CLOCK_VERSION: u8 = clock_control::VERSION;
pub const CLOCK_REQUEST_BYTES: usize = clock_control::REQUEST_LEN;
pub const CLOCK_REPLY_BYTES: usize = clock_control::RESPONSE_LEN;
pub const CLOCK_UNKNOWN_CODE: i32 = clock_control::UNKNOWN_CODE;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum ClockOp {
    Query = 0,
    Absolute = 1,
    Relative = 2,
    Nominal = 3,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ClockRequest {
    pub op: ClockOp,
    pub request_id: u32,
    pub value_ppb: i32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ClockReply {
    pub status: u8,
    pub flags: u8,
    pub op: u8,
    pub request_id: u32,
    pub requested_ppb: i32,
    pub programmed_code: Option<i32>,
    pub readback_code: Option<i32>,
    pub watermark: u32,
}

impl ClockRequest {
    pub fn encode(self) -> [u8; CLOCK_REQUEST_BYTES] {
        let op = match self.op {
            ClockOp::Query => clock_control::Operation::Query,
            ClockOp::Absolute => clock_control::Operation::Absolute,
            ClockOp::Relative => clock_control::Operation::Relative,
            ClockOp::Nominal => clock_control::Operation::Nominal,
        };
        clock_control::Request {
            op,
            id: self.request_id,
            value_ppb: self.value_ppb,
        }
        .encode()
    }
}

impl ClockReply {
    pub fn decode(b: &[u8]) -> Result<Self> {
        let r = clock_control::Response::decode(b)
            .map_err(|e| anyhow::anyhow!("invalid clock reply: {e:?}"))?;
        let code = |v| (v != CLOCK_UNKNOWN_CODE).then_some(v);
        Ok(Self {
            status: r.status as u8,
            flags: r.flags,
            op: r.op as u8,
            request_id: r.id,
            requested_ppb: r.requested_ppb,
            programmed_code: code(r.programmed_code),
            readback_code: code(r.readback_code),
            watermark: r.watermark,
        })
    }
    pub fn accepted(self) -> bool {
        self.flags & 1 != 0
    }
    pub fn write_succeeded(self) -> bool {
        self.flags & 2 != 0
    }
    pub fn readback_succeeded(self) -> bool {
        self.flags & 4 != 0
    }
    pub fn applied_known(self) -> bool {
        self.flags & 8 != 0
    }
}

/// Read exactly one bounded STM reply after the caller has stopped/drained I/Q.
pub fn clock_request(
    port: &mut dyn serialport::SerialPort,
    req: ClockRequest,
) -> Result<ClockReply> {
    let payload = req.encode();
    let mut msg = vec![0xA5, CLOCK_COMMAND];
    msg.extend_from_slice(&(payload.len() as u16).to_le_bytes());
    msg.extend_from_slice(&payload);
    port.write_all(&msg)?;
    let deadline = Instant::now() + Duration::from_secs(2);
    let mut skipped = 0usize;
    let mut byte = [0u8; 1];
    loop {
        read_clock_exact(port, &mut byte, deadline)
            .context("timed out waiting for clock acknowledgment")?;
        if byte[0] != 0x5A {
            skipped += 1;
            ensure!(skipped <= 4096, "clock acknowledgment scan limit exceeded");
            continue;
        }
        let mut h = [0u8; 3];
        read_clock_exact(port, &mut h, deadline).context("truncated STM reply header")?;
        let len = u16::from_le_bytes([h[1], h[2]]) as usize;
        ensure!(len <= 64, "clock reply length exceeds limit: {len}");
        if h[0] != CLOCK_COMMAND && h[0] != b'T' {
            skipped += 4 + len;
            ensure!(skipped <= 4096, "clock acknowledgment scan limit exceeded");
            let mut discard = vec![0; len];
            read_clock_exact(port, &mut discard, deadline)?;
            continue;
        }
        ensure!(
            h[0] == CLOCK_COMMAND,
            "STM could not complete clock request (no ESP exchange)"
        );
        ensure!(
            len == CLOCK_REPLY_BYTES,
            "malformed clock acknowledgment length {len}"
        );
        let mut answer = vec![0; len];
        read_clock_exact(port, &mut answer, deadline).context("truncated clock acknowledgment")?;
        let reply = ClockReply::decode(&answer)?;
        validate_clock_reply(req, reply)?;
        break Ok(reply);
    }
}

fn read_clock_exact(
    port: &mut dyn serialport::SerialPort,
    buf: &mut [u8],
    deadline: Instant,
) -> Result<()> {
    let mut offset = 0;
    while offset < buf.len() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        ensure!(!remaining.is_zero(), "clock acknowledgment timeout");
        port.set_timeout(remaining)?;
        match port.read(&mut buf[offset..]) {
            Ok(0) => bail!(
                "clock acknowledgment ended before {} bytes were read",
                buf.len()
            ),
            Ok(n) => offset += n,
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(e) if e.kind() == ErrorKind::TimedOut => bail!("clock acknowledgment timeout"),
            Err(e) => return Err(e.into()),
        }
    }
    Ok(())
}

pub fn validate_clock_reply(req: ClockRequest, reply: ClockReply) -> Result<()> {
    ensure!(reply.flags & !0x0f == 0, "clock acknowledgment has reserved flags set");
    ensure!(!reply.readback_succeeded() || reply.write_succeeded(), "clock acknowledgment claims readback without a successful write");
    ensure!(!reply.write_succeeded() || reply.accepted(), "clock acknowledgment claims a write without acceptance");
    ensure!(!reply.applied_known() || reply.programmed_code.is_some(), "clock acknowledgment claims known applied state without a code");
    ensure!(
        reply.request_id == req.request_id,
        "clock acknowledgment ID mismatch: expected {}, got {}",
        req.request_id,
        reply.request_id
    );
    ensure!(
        reply.op == req.op as u8,
        "clock acknowledgment operation mismatch: expected {}, got {}",
        req.op as u8,
        reply.op
    );
    Ok(())
}


pub const STATUS_NAMES: [&str; 16] = [
    "lo_hz", "radio", "pll_cap", "pll_first", "pll_length", "gain", "rf_gain", "bb_gain",
    "overruns", "block_drops", "frame_drops", "input_rate", "core1_load", "output_rate", "slips", "filter",
];

pub type Port = Box<dyn serialport::SerialPort>;

/// Opens an STM32 link, stops any stream it is forwarding, and drains what
/// was in flight (until the port has been quiet for 100 ms).
pub fn open_stm(path: &str) -> Result<Port> {
    let mut port = serialport::new(path, 115_200)
        .timeout(Duration::from_millis(100))
        .open()
        .with_context(|| format!("opening {path}"))?;
    port.write_all(b"x")?;
    let mut scratch = [0u8; 4096];
    while port.read(&mut scratch).is_ok_and(|n| n > 0) {}
    port.set_timeout(Duration::from_secs(5))?;
    Ok(port)
}

/// One framed request to the STM (`A5 <cmd> <len> <payload>`) and its
/// answer's payload.
pub fn request(port: &mut dyn serialport::SerialPort, command: u8, payload: &[u8]) -> Result<Vec<u8>> {
    let mut message = vec![0xA5, command];
    message.extend_from_slice(&(payload.len() as u16).to_le_bytes());
    message.extend_from_slice(payload);
    port.write_all(&message)?;
    // Forwarded stream bytes may still be arriving ahead of the answer:
    // skip to `5A <command or T>` (within a generous bound).
    let mut header = [0u8; 4];
    let mut skipped = 0usize;
    let mut byte = [0u8; 1];
    loop {
        port.read_exact(&mut byte).context("no answer from the STM")?;
        if byte[0] == 0x5A {
            port.read_exact(&mut byte)?;
            if byte[0] == command || byte[0] == b'T' {
                header[0] = 0x5A;
                header[1] = byte[0];
                port.read_exact(&mut header[2..])?;
                break;
            }
        }
        skipped += 1;
        ensure!(skipped < 1 << 20, "no answer from the STM among the stream bytes");
    }
    if header[1] == b'T' {
        bail!("the ESP never armed an exchange: is its firmware running?");
    }
    let mut answer = vec![0u8; u16::from_le_bytes([header[2], header[3]]) as usize];
    port.read_exact(&mut answer)?;
    Ok(answer)
}

/// stm-link's `C` request: a command line for a streaming ESP, delivered
/// with the next chunk it forwards. Unanswered.
pub fn command_line(port: &mut dyn serialport::SerialPort, line: &str) -> Result<()> {
    let line = format!("{}\n", line.trim());
    let mut message = vec![0xA5, b'C'];
    message.extend_from_slice(&(line.len() as u16).to_le_bytes());
    message.extend_from_slice(line.as_bytes());
    port.write_all(&message)?;
    Ok(())
}

/// Bytes per tx-spi command exchange.
pub const TX_MESSAGE: usize = 64;

/// Sends one command to a tx-spi transmitter and returns its reply. The ESP
/// answers in the following exchange, so this sends the line and then an
/// empty one.
pub fn tx_command(port: &mut dyn serialport::SerialPort, line: &str) -> Result<String> {
    ensure!(line.len() < TX_MESSAGE, "command longer than {} bytes", TX_MESSAGE - 1);
    let exchange = |port: &mut dyn serialport::SerialPort, line: &str| -> Result<String> {
        let mut payload = [0u8; TX_MESSAGE];
        payload[..line.len()].copy_from_slice(line.as_bytes());
        let answer = request(port, b'X', &payload)?;
        let end = answer.iter().position(|&b| b == 0).unwrap_or(answer.len());
        Ok(String::from_utf8_lossy(&answer[..end]).into_owned())
    };
    exchange(port, line)?;
    exchange(port, "")
}

pub struct Frame {
    pub version: u8,
    pub kind: u8,
    pub seq: u32,
    pub payload: Vec<u8>,
}

/// Splits a byte stream into frames, resynchronising on the magic.
#[derive(Default)]
pub struct FrameParser {
    buffer: Vec<u8>,
    pub resyncs: u64,
    started: bool,
}

impl FrameParser {
    pub fn push(&mut self, bytes: &[u8], mut out: impl FnMut(Frame)) {
        self.buffer.extend_from_slice(bytes);
        let mut at = 0;
        while self.buffer.len() - at >= HEADER_BYTES {
            if &self.buffer[at..at + 4] != MAGIC {
                match find(&self.buffer[at + 1..], MAGIC) {
                    Some(skip) => at += 1 + skip,
                    None => at = self.buffer.len().saturating_sub(3),
                }
                if self.started {
                    self.resyncs += 1;
                }
                continue;
            }
            let h = &self.buffer[at..at + HEADER_BYTES];
            let kind = h[4];
            let version = h[5];
            let len = u16::from_le_bytes([h[6], h[7]]) as usize;
            let seq = u32::from_le_bytes(h[8..12].try_into().unwrap());
            if len > MAX_PAYLOAD || ![KIND_IQ, KIND_IQ12, KIND_STATUS, b'B', b'K'].contains(&kind) || !(version == 1 || (version == 2 && [KIND_IQ, KIND_IQ12].contains(&kind) && len >= 16)) {
                at += 1;
                continue;
            }
            if self.buffer.len() - at < HEADER_BYTES + len {
                break;
            }
            self.started = true;
            out(Frame { version, kind, seq, payload: self.buffer[at + HEADER_BYTES..at + HEADER_BYTES + len].to_vec() });
            at += HEADER_BYTES + len;
        }
        self.buffer.drain(..at);
    }
}

#[derive(Debug, Clone, Copy)]
pub struct SampleCoordinate {
    pub segment: u32,
    pub flags: u32,
    pub first_sample: u64,
}

impl Frame {
    /// Decode sample bytes according to the frame version. Raw .cs16 consumers
    /// discard v2 coordinates here; use indexed_iq when timing must be retained.
    pub fn samples(&self) -> Result<Vec<[i16; 2]>> {
        ensure!([KIND_IQ, KIND_IQ12].contains(&self.kind), "not an IQ frame");
        match self.version {
            1 => {
                let stride = if self.kind == KIND_IQ12 { 3 } else { 4 };
                ensure!(!self.payload.is_empty() && self.payload.len() % stride == 0, "invalid legacy IQ payload");
                Ok(iq_pairs(self.kind, &self.payload))
            }
            2 => {
                let (_, pairs) = self.indexed_iq()?;
                ensure!(!pairs.is_empty(), "empty indexed IQ payload");
                Ok(pairs)
            }
            _ => bail!("unsupported IQ version {}", self.version),
        }
    }

    pub fn indexed_iq(&self) -> Result<(SampleCoordinate, Vec<[i16; 2]>)> {
        ensure!(self.version == 2 && [KIND_IQ, KIND_IQ12].contains(&self.kind), "indexed IQ required");
        ensure!(self.payload.len() >= 16, "short indexed IQ");
        let p = &self.payload;
        let stride = if self.kind == KIND_IQ12 { 3 } else { 4 };
        ensure!((p.len() - 16) % stride == 0, "partial IQ pair");
        let meta = SampleCoordinate {
            segment: u32::from_le_bytes(p[..4].try_into()?),
            flags: u32::from_le_bytes(p[4..8].try_into()?),
            first_sample: u64::from_le_bytes(p[8..16].try_into()?),
        };
        ensure!(meta.flags & !3 == 0, "unknown IQ flags");
        Ok((meta, iq_pairs(self.kind, &p[16..])))
    }
}

/// I/Q pairs from an IQ or packed-IQ payload, as i16 (packed values are the
/// top 12 bits of the same i16 samples).
pub fn iq_pairs(kind: u8, payload: &[u8]) -> Vec<[i16; 2]> {
    if kind == KIND_IQ12 {
        payload
            .chunks_exact(3)
            .map(|b| {
                let i = (b[0] as u16 | (b[1] as u16 & 15) << 8) << 4;
                let q = ((b[1] as u16) >> 4 | (b[2] as u16) << 4) << 4;
                [i as i16, q as i16]
            })
            .collect()
    } else {
        payload.chunks_exact(4).map(|p| [i16::from_le_bytes([p[0], p[1]]), i16::from_le_bytes([p[2], p[3]])]).collect()
    }
}

pub fn status_words(payload: &[u8]) -> Vec<u32> {
    payload.chunks_exact(4).map(|c| u32::from_le_bytes(c.try_into().unwrap())).collect()
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

// ---- loading RAM images through the STM -----------------------------------

// Loader frames: keep in step with firmware/src/loader.rs.
const LOAD_PAYLOAD: usize = 4096;
const LOAD_FRAME: usize = 20 + LOAD_PAYLOAD + 4;
const LOADER_COMMAND: u32 = u32::from_le_bytes(*b"ESPL");
const LOADER_STATUS: u32 = u32::from_le_bytes(*b"ESPS");
const LOADER_NOP: u32 = 0;
const LOADER_WRITE: u32 = 1;
const LOADER_RUN: u32 = 2;
const LOADER_RESULTS: [&str; 5] = ["ok", "bad magic", "bad CRC", "bad address", "bad command"];
const NO_FRAME_YET: u32 = u32::MAX;

/// An ELF converted by `esptool elf2image --ram-only-header`, exactly what
/// `load-ram.sh` gives the ROM loader.
pub fn elf_to_image(elf: &Path) -> Result<Vec<u8>> {
    let image = std::env::temp_dir().join(format!(
        "{}-espload.bin",
        elf.file_name().and_then(|n| n.to_str()).unwrap_or("image")
    ));
    let status = Command::new("esptool")
        .args(["--chip", "esp32s3", "elf2image", "--ram-only-header", "-o"])
        .arg(&image)
        .arg(elf)
        .stdout(std::process::Stdio::null())
        .status()
        .context("running esptool elf2image")?;
    ensure!(status.success(), "esptool elf2image failed");
    Ok(std::fs::read(&image)?)
}

/// A RAM-only image's segments and entry point.
pub fn image_segments(bin: &[u8]) -> Result<(Vec<(u32, &[u8])>, u32)> {
    ensure!(bin.len() >= 24 && bin[0] == 0xE9, "not an ESP image");
    let count = bin[1] as usize;
    let entry = u32::from_le_bytes(bin[4..8].try_into()?);
    // 8-byte header, then the 16-byte extended header.
    let mut at = 24;
    let mut segments = Vec::new();
    for _ in 0..count {
        ensure!(at + 8 <= bin.len(), "truncated image");
        let address = u32::from_le_bytes(bin[at..at + 4].try_into()?);
        let length = u32::from_le_bytes(bin[at + 4..at + 8].try_into()?) as usize;
        at += 8;
        ensure!(at + length <= bin.len(), "truncated segment");
        segments.push((address, &bin[at..at + length]));
        at += length;
    }
    Ok((segments, entry))
}

/// Has the STM reset its ESP into `spi-loader`, sends the image in 4 KB
/// CRC-checked frames and starts it. `port` comes from `open_stm`. Returns
/// a one-line summary.
pub fn load_image(port: &mut dyn serialport::SerialPort, image: &[u8]) -> Result<String> {
    let (segments, entry) = image_segments(image)?;
    let total: usize = segments.iter().map(|(_, d)| d.len()).sum();
    let start = Instant::now();
    request(port, b'R', &[])?;
    let mut loader = Loader { port, seq: 0 };
    // The first frame finds the loader booting; its status reports no frame.
    loader.send(LOADER_NOP, 0, &[])?;
    for (address, data) in &segments {
        for (i, chunk) in data.chunks(LOAD_PAYLOAD).enumerate() {
            loader.send(LOADER_WRITE, address + (i * LOAD_PAYLOAD) as u32, chunk)?;
        }
    }
    // Collect the last write's status, then start the image.
    loader.send(LOADER_NOP, 0, &[])?;
    loader.send(LOADER_RUN, entry, &[])?;
    request(loader.port, b'Y', &[])?;
    let seconds = start.elapsed().as_secs_f64();
    Ok(format!(
        "loaded {} segments, {} bytes in {:.2} s ({:.0} kB/s); running at {:#010x}",
        segments.len(),
        total,
        seconds,
        total as f64 / seconds / 1e3,
        entry
    ))
}

struct Loader<'a> {
    port: &'a mut dyn serialport::SerialPort,
    seq: u32,
}

impl Loader<'_> {
    /// Sends one frame and checks the status that came back, which reports
    /// the previous frame.
    fn send(&mut self, command: u32, address: u32, payload: &[u8]) -> Result<()> {
        let mut frame = vec![0u8; LOAD_FRAME];
        self.seq += 1;
        for (i, word) in [LOADER_COMMAND, self.seq, command, address, payload.len() as u32].into_iter().enumerate() {
            frame[i * 4..i * 4 + 4].copy_from_slice(&word.to_le_bytes());
        }
        frame[20..20 + payload.len()].copy_from_slice(payload);
        let crc = crc32(&frame[..LOAD_FRAME - 4]);
        frame[LOAD_FRAME - 4..].copy_from_slice(&crc.to_le_bytes());

        let answer = request(&mut *self.port, b'X', &frame)?;
        let word = |i: usize| u32::from_le_bytes(answer[i * 4..i * 4 + 4].try_into().unwrap());
        ensure!(word(0) == LOADER_STATUS, "no loader on the ESP (status {:#010x}); is spi-loader flashed?", word(0));
        let (seq, result) = (word(1), word(2));
        if self.seq == 1 {
            return Ok(());
        }
        if result == NO_FRAME_YET || seq != self.seq - 1 {
            bail!("loader lost frame {} (it last saw {})", self.seq - 1, seq);
        }
        if result != 0 {
            let reason = LOADER_RESULTS.get(result as usize).copied().unwrap_or("unknown error");
            bail!("loader rejected frame {}: {}", seq, reason);
        }
        Ok(())
    }
}

/// CRC-32 (IEEE 802.3), as in the loader.
fn crc32(bytes: &[u8]) -> u32 {
    let mut crc = !0u32;
    for &b in bytes {
        crc ^= b as u32;
        for _ in 0..8 {
            crc = (crc >> 1) ^ (0xEDB8_8320 & (crc & 1).wrapping_neg());
        }
    }
    !crc
}

#[cfg(test)]
mod clock_tests {
    use super::*;

    #[test]
    fn request_is_versioned_little_endian_and_signed() {
        let encoded = ClockRequest {
            op: ClockOp::Relative,
            request_id: 0x1234_5678,
            value_ppb: -250,
        }
        .encode();
        assert_eq!(encoded, [1, 2, 0x78, 0x56, 0x34, 0x12, 6, 0xff, 0xff, 0xff]);
        assert_eq!(
            encoded,
            ClockRequest {
                op: ClockOp::Relative,
                request_id: 0x1234_5678,
                value_ppb: -250
            }
            .encode(),
            "retry must reuse identical ID and bytes"
        );
    }

    #[test]
    fn decodes_ack_and_unknown_code_sentinel() {
        let mut b = [0u8; CLOCK_REPLY_BYTES];
        b[0] = 1;
        b[1] = 0;
        b[2] = 0b1111;
        b[3] = ClockOp::Absolute as u8;
        b[4..8].copy_from_slice(&9u32.to_le_bytes());
        b[8..12].copy_from_slice(&100i32.to_le_bytes());
        b[12..16].copy_from_slice(&(-33_554_431i32).to_le_bytes());
        b[16..20].copy_from_slice(&CLOCK_UNKNOWN_CODE.to_le_bytes());
        b[20..24].copy_from_slice(&77u32.to_le_bytes());
        let r = ClockReply::decode(&b).unwrap();
        assert_eq!(r.request_id, 9);
        assert_eq!(r.op, ClockOp::Absolute as u8);
        assert_eq!(r.requested_ppb, 100);
        assert_eq!(r.programmed_code, Some(-33_554_431));
        assert_eq!(r.readback_code, None);
        assert_eq!(r.watermark, 77);
        assert!(
            r.accepted() && r.write_succeeded() && r.readback_succeeded() && r.applied_known()
        );
    }

    #[test]
    fn rejects_truncated_and_wrong_version_acknowledgments() {
        assert!(ClockReply::decode(&[0; 19]).is_err());
        let mut b = [0; CLOCK_REPLY_BYTES];
        b[0] = 2;
        assert!(ClockReply::decode(&b).is_err());
    }

    #[test]
    fn rejects_stale_or_wrong_operation_ack_and_preserves_device_failure() {
        let req = ClockRequest {
            op: ClockOp::Relative,
            request_id: 42,
            value_ppb: 100,
        };
        let mut reply = ClockReply {
            status: 4,
            flags: 1,
            op: ClockOp::Relative as u8,
            request_id: 42,
            requested_ppb: 100,
            programmed_code: None,
            readback_code: None,
            watermark: 42,
        };
        assert!(validate_clock_reply(req, reply).is_ok()); // Device failure remains reportable to caller.
        reply.request_id += 1;
        assert!(validate_clock_reply(req, reply).is_err());
        reply.request_id = req.request_id;
        reply.op = ClockOp::Query as u8;
        assert!(validate_clock_reply(req, reply).is_err());
        reply.op = ClockOp::Relative as u8;
        reply.flags = 0x80;
        assert!(validate_clock_reply(req, reply).is_err());
        reply.flags = 4;
        assert!(validate_clock_reply(req, reply).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn clock_request_accepts_fragmented_framed_reply() {
        use serialport::SerialPort;
        use std::thread;
        let (mut host, mut device) = serialport::TTYPort::pair().unwrap();
        device.set_timeout(Duration::from_secs(1)).unwrap();
        let req = ClockRequest {
            op: ClockOp::Absolute,
            request_id: 17,
            value_ppb: -10,
        };
        let writer = thread::spawn(move || {
            let mut wire_request = [0u8; 4 + CLOCK_REQUEST_BYTES];
            device.read_exact(&mut wire_request).unwrap();
            assert_eq!(
                &wire_request[..4],
                &[0xA5, CLOCK_COMMAND, CLOCK_REQUEST_BYTES as u8, 0]
            );
            assert_eq!(&wire_request[4..], &req.encode());
            let answer = clock_control::Response {
                status: clock_control::Status::Ok,
                flags: 15,
                op: clock_control::Operation::Absolute,
                id: 17,
                requested_ppb: -10,
                programmed_code: -3355,
                readback_code: -3355,
                watermark: 17,
            }
            .encode();
            let mut frame = vec![0, 0x5A, CLOCK_COMMAND, CLOCK_REPLY_BYTES as u8, 0];
            frame.extend_from_slice(&answer);
            for part in frame.chunks(3) {
                device.write_all(part).unwrap();
                thread::sleep(Duration::from_millis(2));
            }
        });
        let reply = clock_request(&mut host, req).unwrap();
        writer.join().unwrap();
        assert_eq!(reply.request_id, 17);
        assert_eq!(reply.readback_code, Some(-3355));
        assert!(reply.accepted() && reply.write_succeeded() && reply.readback_succeeded());
    }

    #[cfg(unix)]
    #[test]
    fn partial_reply_cannot_extend_total_deadline() {
        use serialport::SerialPort;
        use std::thread;
        let (mut host, mut device) = serialport::TTYPort::pair().unwrap();
        device.set_timeout(Duration::from_secs(1)).unwrap();
        let writer = thread::spawn(move || {
            thread::sleep(Duration::from_millis(70));
            device.write_all(&[1]).unwrap();
            thread::sleep(Duration::from_millis(90));
            let _ = device.write_all(&[2]);
        });
        let mut bytes = [0u8; 2];
        let result = read_clock_exact(&mut host, &mut bytes, Instant::now() + Duration::from_millis(120));
        writer.join().unwrap();
        assert!(result.is_err(), "a late second byte must not complete the reply");
    }
}

#[cfg(test)]
mod stream_tests {
    use super::*;

    fn wire_frame(kind: u8, version: u8, seq: u32, payload: &[u8]) -> Vec<u8> {
        let mut bytes = Vec::from(*MAGIC);
        bytes.extend_from_slice(&[kind, version]);
        bytes.extend_from_slice(&(payload.len() as u16).to_le_bytes());
        bytes.extend_from_slice(&seq.to_le_bytes());
        bytes.extend_from_slice(&[0; 4]);
        bytes.extend_from_slice(payload);
        bytes
    }

    fn prefix(segment: u32, flags: u32, first_sample: u64) -> Vec<u8> {
        let mut bytes = segment.to_le_bytes().to_vec();
        bytes.extend_from_slice(&flags.to_le_bytes());
        bytes.extend_from_slice(&first_sample.to_le_bytes());
        bytes
    }

    #[test]
    fn outer_chunks_and_clock_acks_preserve_fragmented_inner_iq() {
        // Fixed signed 12-bit fixtures exercise both signs and saturation edges.
        let fixtures = [
            ([0x01, 0xf0, 0xff], [16, -16]),
            ([0x00, 0x08, 0x80], [-32768, -32768]),
            ([0xff, 0xf7, 0x7f], [32752, 32752]),
            ([0x00, 0x00, 0x00], [0, 0]),
        ];
        let base = u32::MAX as u64 + 100;
        let mut inner_wire = Vec::new();
        let mut expected_pairs = Vec::new();
        for seq in 0..6u32 {
            let mut payload = prefix(23, if seq == 0 { 1 } else { 0 }, base + seq as u64 * 1024);
            for i in 0..1024 {
                let (packed, expected) = fixtures[(i + seq as usize) % fixtures.len()];
                payload.extend_from_slice(&packed);
                expected_pairs.push(expected);
            }
            inner_wire.extend(wire_frame(KIND_IQ12, 2, seq, &payload));
        }
        // Each 8192-byte transport chunk splits an inner frame. ACKs interrupt
        // the transport, never the reconstructed inner byte stream.
        assert_ne!(8192 % (HEADER_BYTES + 16 + 1024 * 3), 0);
        let ack = clock_control::ExactResponse {
            status: clock_control::Status::Ok,
            flags: 15,
            op: clock_control::Operation::Absolute,
            id: 9,
            requested_code: -1,
            programmed_code: -1,
            readback_code: -1,
            watermark: 9,
        }.encode();
        let mut wire = Vec::new();
        for (seq, chunk) in inner_wire.chunks(8192).enumerate() {
            wire.extend(wire_frame(b'B', 1, seq as u32, chunk));
            if seq == 0 { wire.extend(wire_frame(b'K', 1, 0, &ack)); }
        }
        for fragment in [1, 7, 64, 127, 4096, wire.len()] {
            let mut outer = FrameParser::default();
            let mut inner = FrameParser::default();
            let mut iq_frames = Vec::new();
            let mut acknowledgments = Vec::new();
            let mut chunks = Vec::new();
            for part in wire.chunks(fragment) {
                outer.push(part, |frame| match frame.kind {
                    b'B' => {
                        chunks.push(frame.seq);
                        inner.push(&frame.payload, |iq| iq_frames.push(iq));
                    }
                    b'K' => acknowledgments.push(clock_control::ExactResponse::decode(&frame.payload).unwrap()),
                    _ => panic!("unexpected outer frame"),
                });
            }
            assert_eq!(chunks, [0, 1, 2]);
            assert_eq!(acknowledgments.len(), 1);
            assert_eq!(acknowledgments[0].requested_code, -1);
            assert_eq!(iq_frames.len(), 6);
            let mut pairs = Vec::new();
            for (seq, frame) in iq_frames.into_iter().enumerate() {
                assert_eq!(frame.version, 2);
                assert_eq!(frame.seq, seq as u32);
                let (coordinate, samples) = frame.indexed_iq().unwrap();
                assert_eq!(coordinate.segment, 23);
                assert_eq!(coordinate.flags, if seq == 0 { 1 } else { 0 });
                assert_eq!(coordinate.first_sample, base + seq as u64 * 1024);
                pairs.extend(samples);
            }
            assert_eq!(pairs, expected_pairs, "USB fragment length {fragment}");
            assert_eq!(outer.resyncs, 0);
            assert_eq!(inner.resyncs, 0);
            assert!(outer.buffer.is_empty());
            assert!(inner.buffer.is_empty());
        }
    }

    #[test]
    fn indexed_iq_rejects_bad_metadata_and_partial_pairs() {
        for kind in [KIND_IQ, KIND_IQ12] {
            for len in 0..16 {
                let frame = Frame { version: 2, kind, seq: 0, payload: vec![0; len] };
                assert!(frame.indexed_iq().is_err(), "short prefix {kind} {len}");
            }
            for flags in [4, 8, u32::MAX] {
                let frame = Frame { version: 2, kind, seq: 0, payload: prefix(1, flags, 0) };
                assert!(frame.indexed_iq().is_err(), "reserved flags {flags}");
            }
            let stride = if kind == KIND_IQ { 4 } else { 3 };
            for len in 1..stride {
                let mut payload = prefix(1, 0, 0);
                payload.extend(vec![0; len]);
                assert!(Frame { version: 2, kind, seq: 0, payload }.indexed_iq().is_err());
            }
            for version in [0, 1, 3, 255] {
                assert!(Frame { version, kind, seq: 0, payload: prefix(1, 0, 0) }.indexed_iq().is_err());
            }
        }
        for kind in [KIND_STATUS, b'B', b'K', b'?'] {
            assert!(Frame { version: 2, kind, seq: 0, payload: prefix(1, 0, 0) }.indexed_iq().is_err());
        }
        let mut payload = prefix(u32::MAX, 3, u64::MAX - 1);
        payload.extend_from_slice(&[0x00, 0x80, 0xff, 0x7f, 0xff, 0xff, 0x01, 0x00]);
        let frame = Frame { version: 2, kind: KIND_IQ, seq: 0, payload };
        let (meta, pairs) = frame.indexed_iq().unwrap();
        assert_eq!(meta.flags, 3);
        assert_eq!(meta.segment, u32::MAX);
        assert_eq!(meta.first_sample, u64::MAX - 1);
        assert_eq!(pairs, [[i16::MIN, i16::MAX], [-1, 1]]);
    }

    #[test]
    fn parser_resynchronizes_after_bad_headers_and_preserves_legacy_v1() {
        let legacy_payload = [0xff, 0xff, 0x01, 0x00];
        let good = wire_frame(KIND_IQ, 1, 12, &legacy_payload);
        let invalid = [
            wire_frame(KIND_IQ, 3, 0, &[0; 16]),
            wire_frame(b'B', 2, 0, &[0; 16]),
            wire_frame(b'K', 2, 0, &[0; 24]),
            wire_frame(KIND_STATUS, 2, 0, &[0; 16]),
            wire_frame(KIND_IQ12, 2, 0, &[0; 15]),
            wire_frame(b'?', 1, 0, &[0; 16]),
            wire_frame(KIND_IQ, 1, 0, &vec![0; MAX_PAYLOAD + 1]),
        ];
        for bad in invalid {
            let mut parser = FrameParser::default();
            let mut frames = Vec::new();
            parser.push(&good, |f| frames.push(f));
            let mut tail = bad;
            tail.extend_from_slice(&good);
            for part in tail.chunks(5) { parser.push(part, |f| frames.push(f)); }
            assert_eq!(frames.len(), 2);
            assert!(parser.resyncs > 0);
            for frame in frames {
                assert_eq!(frame.version, 1);
                assert_eq!(frame.seq, 12);
                assert_eq!(iq_pairs(frame.kind, &frame.payload), [[-1, 1]]);
                assert!(frame.indexed_iq().is_err());
            }
            assert!(parser.buffer.is_empty());
        }
    }
    #[test]
    fn versioned_samples_strip_index_prefix_and_validate_all_consumers() {
        let sample_bytes = [0x01, 0x00, 0xff, 0xff];
        let expected = vec![[1, -1]];
        let legacy = Frame { version: 1, kind: KIND_IQ, seq: 0, payload: sample_bytes.to_vec() };
        assert_eq!(legacy.samples().unwrap(), expected);
        let mut indexed = Frame { version: 2, kind: KIND_IQ, seq: 1, payload: prefix(100, 3, u64::MAX) };
        indexed.payload.extend_from_slice(&sample_bytes);
        assert_eq!(indexed.samples().unwrap(), expected);
        let packed = [0x01, 0xf0, 0xff];
        let mut indexed12 = Frame { version: 2, kind: KIND_IQ12, seq: 2, payload: prefix(100, 0, 5) };
        indexed12.payload.extend_from_slice(&packed);
        assert_eq!(indexed12.samples().unwrap(), [[16, -16]]);
        assert_eq!(Frame { version: 1, kind: KIND_IQ12, seq: 3, payload: packed.to_vec() }.samples().unwrap(), [[16, -16]]);
        indexed.payload[4] = 4;
        assert!(indexed.samples().is_err());
        for version in [0, 3, 255] {
            assert!(Frame { version, kind: KIND_IQ, seq: 0, payload: sample_bytes.to_vec() }.samples().is_err());
        }
        for version in [1, 2] {
            for kind in [KIND_STATUS, b'B', b'K'] {
                assert!(Frame { version, kind, seq: 0, payload: sample_bytes.to_vec() }.samples().is_err());
            }
        }
        for kind in [KIND_IQ, KIND_IQ12] {
            let stride = if kind == KIND_IQ { 4 } else { 3 };
            for len in 0..stride {
                assert!(Frame { version: 1, kind, seq: 0, payload: vec![0; len] }.samples().is_err());
                let mut payload = prefix(1, 0, 0);
                payload.extend(vec![0; len]);
                assert!(Frame { version: 2, kind, seq: 0, payload }.samples().is_err());
            }
        }
    }

}
