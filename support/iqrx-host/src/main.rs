//! iqrx: reads the Rust receiver's USB stream, checks it and saves the I/Q.
//!
//! The output file is raw interleaved little-endian i16 I/Q (`.cs16`) at the
//! device's output rate, with the ESP's LO-minus-RF convention: a tone above
//! the LO appears at a negative frequency. Use `--conjugate` to flip it.

use std::fs::File;
use std::io::{BufWriter, Read, Write};
use std::path::PathBuf;
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail};
use clap::Parser;
use iqrx_host::Frame;

// Framing: keep in step with firmware/src/protocol.rs.
const MAGIC: &[u8; 4] = b"eSDR";
const HEADER_BYTES: usize = 16;
const KIND_IQ: u8 = b'I';
const KIND_STATUS: u8 = b'S';
const KIND_IQ12: u8 = b'J';
const MAX_PAYLOAD: usize = 4096;

const STATUS_NAMES: [&str; 16] = [
    "lo_hz", "radio", "pll_cap", "pll_first", "pll_length", "gain", "rf_gain", "bb_gain",
    "overruns", "block_drops", "frame_drops", "input_rate", "core1_load", "output_rate", "slips", "filter",
];

#[derive(Parser)]
#[command(about = "Capture I/Q from the Rust receiver over USB")]
struct Args {
    /// Serial port of the receiver.
    #[arg(short, long)]
    #[cfg_attr(not(windows), arg(default_value = "/dev/ttyACM0"))]
    port: String,
    /// Write I/Q here as interleaved i16 (.cs16).
    #[arg(short, long)]
    out: Option<PathBuf>,
    /// Stop after this many seconds (default: run until interrupted).
    #[arg(short, long)]
    seconds: Option<f64>,
    /// Print a power trace with this bin width in milliseconds.
    #[arg(long, value_name = "MS")]
    power: Option<f64>,
    /// Conjugate the samples so positive frequencies are above the LO.
    #[arg(long)]
    conjugate: bool,
    /// Tune the receiver first, in Hz (2210e6..2790e6).
    #[arg(long, value_name = "HZ")]
    lo: Option<f64>,
    /// Set the gain-table selector first (0..127).
    #[arg(long)]
    gain: Option<u32>,
    /// Set the baseband RC filter code first (0..63, higher is narrower).
    #[arg(long)]
    filter: Option<u32>,
    /// The port is the master board's STM32 (stm-link) relaying an rx-spi
    /// receiver: start its forwarding and pass commands through it.
    #[arg(long)]
    stm: bool,
}

#[derive(Default)]
struct Totals {
    frames: u64,
    pairs: u64,
    gaps: u64,
    resyncs: u64,
    energy: f64,
}

fn main() -> Result<()> {
    let args = Args::parse();
    let mut port = serialport::new(&args.port, 115_200)
        .timeout(Duration::from_millis(500))
        .open()
        .with_context(|| format!("opening {}", args.port))?;
    // On USB-Serial-JTAG, RTS=1 with DTR=0 resets the chip, which on these
    // boards lands in the ROM loader and loses the RAM-loaded firmware.
    // Opening asserts both lines; release RTS first so that state never
    // occurs.
    port.write_request_to_send(false)?;
    port.write_data_terminal_ready(false)?;
    if args.stm {
        // Forward before warmup so it also drains the ESP's queued frames.
        port.write_all(b"f")?;
    }
    // Frames queued before the port was opened are stale: drop the first
    // moments of the stream, then follow the sequence numbers from there.
    let warmup = Instant::now() + Duration::from_millis(200);
    let mut chunk = [0u8; 1 << 14];
    while Instant::now() < warmup {
        let _ = port.read(&mut chunk);
    }
    // Settings, then a short wait for the retune before the stream counts.
    let mut commands = Vec::new();
    if let Some(hz) = args.lo {
        commands.push(format!("lo {}\n", hz.round() as u64));
    }
    if let Some(gain) = args.gain {
        commands.push(format!("gain {gain}\n"));
    }
    if let Some(code) = args.filter {
        commands.push(format!("filter {code}\n"));
    }
    for command in &commands {
        if args.stm {
            // stm-link's `C` request: the line rides to the ESP in the next chunk.
            let mut request = vec![0xA5, b'C'];
            request.extend_from_slice(&(command.len() as u16).to_le_bytes());
            request.extend_from_slice(command.as_bytes());
            port.write_all(&request)?;
        } else {
            port.write_all(command.as_bytes())?;
        }
        let settle = Instant::now() + Duration::from_millis(100);
        while Instant::now() < settle {
            let _ = port.read(&mut chunk);
        }
    }
    let mut out = match &args.out {
        Some(path) => Some(BufWriter::new(File::create(path)?)),
        None => None,
    };

    let started = Instant::now();
    let mut buffer: Vec<u8> = Vec::with_capacity(1 << 16);
    let mut expected_seq: Option<u32> = None;
    let mut total = Totals::default();
    let mut second = Totals::default();
    let mut last_report = Instant::now();
    let mut output_rate = 125_000.0;
    let mut power_bin = (0usize, 0f64);
    let mut discarding = true; // the first bytes may be mid-frame

    loop {
        if let Some(limit) = args.seconds
            && started.elapsed().as_secs_f64() >= limit
        {
            break;
        }
        let n = match port.read(&mut chunk) {
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::TimedOut => 0,
            Err(e) => return Err(e.into()),
        };
        buffer.extend_from_slice(&chunk[..n]);

        // Parse every complete frame in the buffer.
        let mut at = 0;
        while buffer.len() - at >= HEADER_BYTES {
            if &buffer[at..at + 4] != MAGIC {
                match find(&buffer[at + 1..], MAGIC) {
                    Some(skip) => at += 1 + skip,
                    None => at = buffer.len().saturating_sub(3),
                }
                if !discarding {
                    total.resyncs += 1;
                }
                continue;
            }
            let header = &buffer[at..at + HEADER_BYTES];
            let kind = header[4];
            let version = header[5];
            let len = u16::from_le_bytes([header[6], header[7]]) as usize;
            let seq = u32::from_le_bytes(header[8..12].try_into().unwrap());
            if len > MAX_PAYLOAD || ![KIND_IQ, KIND_IQ12, KIND_STATUS].contains(&kind)
                || !(version == 1 || (version == 2 && [KIND_IQ, KIND_IQ12].contains(&kind) && len >= 16)) {

                at += 1;
                continue;
            }
            if buffer.len() - at < HEADER_BYTES + len {
                break;
            }
            discarding = false;
            let payload = &buffer[at + HEADER_BYTES..at + HEADER_BYTES + len];
            at += HEADER_BYTES + len;

            if kind == KIND_STATUS {
                let words: Vec<u32> = payload
                    .chunks_exact(4)
                    .map(|c| u32::from_le_bytes(c.try_into().unwrap()))
                    .collect();
                if let Some(&rate) = words.get(13) {
                    output_rate = rate as f64;
                }
                let fields: Vec<String> = words
                    .iter()
                    .zip(STATUS_NAMES)
                    .map(|(v, name)| format!("{name}={v}"))
                    .collect();
                eprintln!("[device] {}", fields.join(" "));
                if words.get(1).is_some_and(|&radio| radio != 0) {
                    bail!("receiver bring-up failed (radio={})", words[1]);
                }
                continue;
            }

            if let Some(expected) = expected_seq
                && seq != expected
            {
                let lost = seq.wrapping_sub(expected) as u64;
                second.gaps += lost;
            }
            expected_seq = Some(seq.wrapping_add(1));

            let frame = Frame { version, kind, seq, payload: payload.to_vec() };
            let pairs = match frame.samples() {
                Ok(pairs) => pairs,
                Err(e) => {
                    eprintln!("[host] rejected IQ frame {seq}: {e}");
                    second.gaps += 1;
                    continue;
                }
            };
            let mut samples = Vec::with_capacity(pairs.len() * 4);
            for [i, mut q] in pairs {
                if args.conjugate {
                    q = q.saturating_neg();
                }
                let energy = (i as f64).powi(2) + (q as f64).powi(2);
                second.energy += energy;
                second.pairs += 1;
                if let Some(ms) = args.power {
                    power_bin.0 += 1;
                    power_bin.1 += energy;
                    if power_bin.0 as f64 >= output_rate * ms / 1000.0 {
                        let t = (total.pairs + second.pairs) as f64 / output_rate;
                        println!("{t:10.3} {:7.2}", dbfs(power_bin.1 / power_bin.0 as f64));
                        power_bin = (0, 0.0);
                    }
                }
                samples.extend_from_slice(&i.to_le_bytes());
                samples.extend_from_slice(&q.to_le_bytes());
            }
            if let Some(out) = out.as_mut() {
                out.write_all(&samples)?;
            }
            second.frames += 1;
        }
        buffer.drain(..at);

        if last_report.elapsed() >= Duration::from_secs(1) {
            let secs = last_report.elapsed().as_secs_f64();
            eprintln!(
                "[host]   {:.0} S/s  {:.1} dBFS rms  lost_frames={} resyncs={}",
                second.pairs as f64 / secs,
                dbfs(second.energy / second.pairs.max(1) as f64),
                total.gaps + second.gaps,
                total.resyncs,
            );
            total.frames += second.frames;
            total.pairs += second.pairs;
            total.gaps += second.gaps;
            total.energy += second.energy;
            second = Totals::default();
            last_report = Instant::now();
        }
    }

    total.frames += second.frames;
    total.pairs += second.pairs;
    total.gaps += second.gaps;
    if args.stm {
        port.write_all(b"x")?;
    }
    if let Some(mut out) = out {
        out.flush()?;
    }
    eprintln!(
        "done: {} frames, {} pairs ({:.2} s at {:.0} S/s), {} frames lost, {} resyncs",
        total.frames,
        total.pairs,
        total.pairs as f64 / output_rate,
        output_rate,
        total.gaps,
        total.resyncs
    );
    Ok(())
}

/// Mean |x|^2 in dB relative to a full-scale i16 sine.
fn dbfs(mean_energy: f64) -> f64 {
    10.0 * (mean_energy.max(1e-12) / (32768.0f64 * 32768.0)).log10()
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}
