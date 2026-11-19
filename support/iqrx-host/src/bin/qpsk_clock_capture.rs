//! Receive QPSK while applying externally estimated bounded DFC targets.
use anyhow::{Context, Result, bail, ensure};
use clap::Parser;
use clock_control::{ExactRequest, ExactResponse, MAX_CODE, Operation, Status};
use iqrx_host::{
    FrameParser, KIND_IQ, KIND_IQ12, KIND_STATUS, command_line, open_stm, request, status_words,
};
use std::{
    fs::File,
    io::{ErrorKind, Write},
    path::PathBuf,
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
const ACK_TIMEOUT: Duration = Duration::from_secs(2);
static STOP: AtomicBool = AtomicBool::new(false);
#[cfg(unix)]
extern "C" fn stop_signal(_: std::ffi::c_int) {
    STOP.store(true, Ordering::Relaxed);
}
fn install_stop_handler() -> Result<()> {
    #[cfg(windows)]
    ctrlc::set_handler(|| STOP.store(true, Ordering::Relaxed))
        .context("could not install console stop handler")?;
    #[cfg(unix)]
    {
        unsafe extern "C" {
            fn signal(sig: std::ffi::c_int, handler: usize) -> usize;
        }
        // SIGINT/SIGTERM only set a lock-free flag; serial restoration runs on the normal path.
        for sig in [2, 15] {
            ensure!(
                unsafe { signal(sig, stop_signal as *const () as usize) } != usize::MAX,
                "could not install stop signal handler"
            );
        }
    }
    Ok(())
}

#[derive(Parser)]
struct Args {
    #[arg(long)]
    out: PathBuf,
    #[arg(long)]
    log: PathBuf,
    #[arg(long)]
    target: Option<PathBuf>,
    #[arg(long, default_value_t = 110.0)]
    seconds: f64,
}
fn epoch() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs_f64()
}
fn bounded(target: i32, current: i32) -> Result<i32> {
    ensure!(
        (target as f64 * 0.0029802322387695312).abs() < 20.,
        "target exceeds 20 ppb"
    );
    Ok(target.clamp(current - 168, current + 168))
}
fn main() -> Result<()> {
    let a = Args::parse();
    ensure!(a.seconds > 0. && a.seconds <= 300., "invalid duration");
    install_stop_handler()?;
    let mut iq = File::create_new(&a.out)?;
    let mut log = File::create_new(&a.log)?;
    writeln!(log, "host_epoch,event,sample,code,id,detail")?;
    let mut port = open_stm("/dev/cu.usbmodem21101")?;
    let initial = idle_request(
        &mut *port,
        ExactRequest {
            op: Operation::Query,
            id: 0,
            value_code: 0,
        },
    )?;
    ensure!(
        initial.status == Status::Ok && initial.flags & 8 != 0,
        "unknown initial clock"
    );
    let mut samples = 0u64;
    let mut code = initial.programmed_code;
    let mut id = initial.watermark;
    let result = (|| -> Result<()> {
        command_line(&mut *port, "lo 2441000000\ngain 20\nsync 1\n")?;
        port.write_all(b"p")?;
        port.set_timeout(Duration::from_millis(30))?;
        writeln!(log, "{},START,0,{code},{id},gain20", epoch())?;
        let start = Instant::now();
        let mut last_cmd = start - Duration::from_secs(1);
        let mut pending: Option<(ExactRequest, Instant)> = None;
        let mut outer = FrameParser::default();
        let mut inner = FrameParser::default();
        let mut seq = None;
        let mut iseq = None;
        let mut counters = None;
        let mut coord = None;
        let mut buf = [0u8; 32768];
        while start.elapsed().as_secs_f64() < a.seconds && !STOP.load(Ordering::Relaxed) {
            let n = match port.read(&mut buf) {
                Ok(n) => n,
                Err(e) if matches!(e.kind(), ErrorKind::TimedOut | ErrorKind::WouldBlock) => 0,
                Err(e) => return Err(e.into()),
            };
            let mut frames = Vec::new();
            outer.push(&buf[..n], |f| frames.push(f));
            for f in frames {
                if let Some(s) = seq {
                    ensure!(f.seq == s, "outer frame loss");
                }
                seq = Some(f.seq.wrapping_add(1));
                if f.kind == b'K' {
                    ensure!(f.version == 1 && f.payload.len() == 40, "bad ACK frame");
                    let (req, _) = pending.take().context("unsolicited ACK")?;
                    let reply = ExactResponse::decode(&f.payload[..24])
                        .map_err(|e| anyhow::anyhow!("ACK {e:?}"))?;
                    validate_reply(req, reply)?;
                    code = reply.programmed_code;
                    id = reply.watermark;
                    writeln!(
                        log,
                        "{},ACK,{samples},{code},{id},stm_before={} stm_after={}",
                        epoch(),
                        u64::from_le_bytes(f.payload[24..32].try_into()?),
                        u64::from_le_bytes(f.payload[32..40].try_into()?)
                    )?;
                    continue;
                }
                ensure!(f.kind == b'B' && f.version == 1, "bad outer frame");
                let mut frames = Vec::new();
                inner.push(&f.payload, |f| frames.push(f));
                for f in frames {
                    if start.elapsed() < Duration::from_secs(1) {
                        continue;
                    }
                    if f.kind == KIND_STATUS {
                        let w = status_words(&f.payload);
                        ensure!(w.len() >= 16 && w[1] == 0, "radio status failure");
                        writeln!(log, "{},STATUS,{samples},{code},{id},{w:?}", epoch())?;
                        let now = [w[8], w[9], w[10], w[14]];
                        if let Some(old) = counters {
                            ensure!(old == now, "receiver counters changed");
                        }
                        counters = Some(now);
                        ensure!(w[5] == 20 && w[13] == 250000, "receiver settings changed");
                    } else if [KIND_IQ, KIND_IQ12].contains(&f.kind) {
                        if let Some(s) = iseq {
                            ensure!(
                                f.seq == s,
                                "inner IQ frame loss: expected {} got {}",
                                s,
                                f.seq
                            );
                        }
                        iseq = Some(f.seq.wrapping_add(1));
                        let pairs = f.samples()?;
                        if f.version == 2 {
                            let (m, _) = f.indexed_iq()?;
                            if let Some((seg, next)) = coord {
                                ensure!(
                                    seg == m.segment && next == m.first_sample,
                                    "sample coordinate gap"
                                );
                            }
                            coord = Some((m.segment, m.first_sample + pairs.len() as u64));
                        }
                        let mut bytes = Vec::with_capacity(pairs.len() * 4);
                        for [i, q] in pairs {
                            bytes.extend_from_slice(&i.to_le_bytes());
                            bytes.extend_from_slice(&q.wrapping_neg().to_le_bytes());
                        }
                        samples += (bytes.len() / 4) as u64;
                        iq.write_all(&bytes)?;
                    }
                }
            }
            if let Some((_, at)) = pending {
                ensure!(at.elapsed() < ACK_TIMEOUT, "live ACK timed out");
            }
            if pending.is_none() && last_cmd.elapsed() >= Duration::from_millis(500) {
                if let Some(path) = &a.target {
                    if let Ok(s) = std::fs::read_to_string(path) {
                        let fields: Vec<_> = s.split_whitespace().collect();
                        ensure!(fields.len() == 2, "invalid target");
                        let stamp: f64 = fields[0].parse()?;
                        let target: i32 = fields[1].parse()?;
                        if epoch() - stamp < 2. && epoch() >= stamp {
                            let next = bounded(target, code)?;
                            if next != code {
                                let req = ExactRequest {
                                    op: Operation::Absolute,
                                    id: id.checked_add(1).context("id exhausted")?,
                                    value_code: next,
                                };
                                send_live(&mut *port, req)?;
                                pending = Some((req, Instant::now()));
                                last_cmd = Instant::now();
                                writeln!(
                                    log,
                                    "{},REQUEST,{samples},{next},{},fresh_target",
                                    epoch(),
                                    req.id
                                )?;
                            }
                        }
                    }
                }
            }
            ensure!(outer.resyncs == 0 && inner.resyncs == 0, "parser resync");
        }
        Ok(())
    })();
    let restored = restore_start(&mut *port, initial.programmed_code);
    match restored {
        Ok(r) => writeln!(
            log,
            "{},RESTORE,{samples},{},{},verified",
            epoch(),
            r.programmed_code,
            r.id
        )?,
        Err(e) => {
            writeln!(log, "{},RESTORE_FAILED,{samples},{code},{id},{e}", epoch())?;
            return Err(e);
        }
    }
    result?;
    eprintln!("Saved {samples} samples; 0 frames lost, 0 resyncs; starting DFC restored");
    Ok(())
}
fn validate_reply(req: ExactRequest, r: ExactResponse) -> Result<()> {
    ensure!(
        r.id == req.id && r.op == req.op,
        "clock acknowledgment identity mismatch"
    );
    ensure!(r.flags & !15 == 0, "unknown acknowledgment flags");
    ensure!(
        r.flags & 4 == 0 || r.flags & 2 != 0,
        "readback without write"
    );
    ensure!(
        r.flags & 2 == 0 || r.flags & 1 != 0,
        "write without acceptance"
    );
    if r.flags & 8 != 0 {
        ensure!(
            r.programmed_code == r.readback_code
                && r.programmed_code.unsigned_abs() <= MAX_CODE as u32,
            "invalid verified oscillator state"
        );
    }
    ensure!(
        matches!(r.status, Status::Ok | Status::Unknown),
        "clock request failed: {:?}",
        r.status
    );
    if req.op != Operation::Query {
        ensure!(
            r.status == Status::Ok && r.flags == 15 && r.watermark == req.id,
            "clock update not fully acknowledged"
        );
        ensure!(
            r.requested_code == req.value_code && r.programmed_code == req.value_code,
            "clock acknowledgment target mismatch"
        );
    }
    Ok(())
}
fn idle_request(port: &mut dyn serialport::SerialPort, req: ExactRequest) -> Result<ExactResponse> {
    port.set_timeout(ACK_TIMEOUT)?;
    let bytes = request(port, b'K', &req.encode())?;
    let reply = ExactResponse::decode(&bytes)
        .map_err(|e| anyhow::anyhow!("invalid exact acknowledgment: {e:?}"))?;
    validate_reply(req, reply)?;
    Ok(reply)
}
fn send_live(port: &mut dyn serialport::SerialPort, req: ExactRequest) -> Result<()> {
    let p = req.encode();
    let mut bytes = vec![0xa5, b'L', p.len() as u8, 0];
    bytes.extend_from_slice(&p);
    port.write_all(&bytes)?;
    Ok(())
}
fn stop_drain(port: &mut dyn serialport::SerialPort) -> Result<()> {
    port.write_all(b"x")?;
    port.set_timeout(Duration::from_millis(40))?;
    let start = Instant::now();
    let mut last = Instant::now();
    let mut total = 0;
    let mut b = [0; 8192];
    loop {
        ensure!(
            start.elapsed() < Duration::from_secs(3) && total < 2_000_000,
            "stream did not stop within drain bounds"
        );
        match port.read(&mut b) {
            Ok(0) => bail!("port closed during drain"),
            Ok(n) => {
                total += n;
                last = Instant::now();
            }
            Err(e) if matches!(e.kind(), ErrorKind::TimedOut | ErrorKind::WouldBlock) => {}
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(e) => return Err(e.into()),
        }
        if last.elapsed() >= Duration::from_millis(160) {
            return Ok(());
        }
    }
}
fn restore_start(port: &mut dyn serialport::SerialPort, starting: i32) -> Result<ExactResponse> {
    stop_drain(port)?;
    let state = idle_request(
        port,
        ExactRequest {
            op: Operation::Query,
            id: 0,
            value_code: 0,
        },
    )?;
    if state.status == Status::Ok && state.flags & 8 != 0 && state.programmed_code == starting {
        return Ok(state);
    }
    let id = state
        .watermark
        .checked_add(1)
        .context("request IDs exhausted during restoration")?;
    idle_request(
        port,
        ExactRequest {
            op: Operation::Absolute,
            id,
            value_code: starting,
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn acknowledgment_must_match_request_and_target() {
        let req = ExactRequest {
            op: Operation::Absolute,
            id: 9,
            value_code: 100,
        };
        let reply = ExactResponse {
            status: Status::Ok,
            flags: 15,
            op: Operation::Absolute,
            id: 9,
            requested_code: 100,
            programmed_code: 100,
            readback_code: 100,
            watermark: 9,
        };
        assert!(validate_reply(req, reply).is_ok());
        assert!(validate_reply(req, ExactResponse { id: 10, ..reply }).is_err());
        assert!(
            validate_reply(
                req,
                ExactResponse {
                    readback_code: 99,
                    ..reply
                }
            )
            .is_err()
        );
        assert!(validate_reply(req, ExactResponse { flags: 8, ..reply }).is_err());
    }
    #[test]
    fn bounded_target() {
        assert_eq!(bounded(-2000, 0).unwrap(), -168);
        assert_eq!(bounded(-100, -90).unwrap(), -100);
        assert!(bounded(10000, 0).is_err());
    }
}
