use std::io::{ErrorKind, Read, Write};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail, ensure};
use clap::{Parser, Subcommand};
use iqrx_host::{ClockOp, ClockRequest, clock_request};

const MAX_ABS_PPB: i32 = clock_control::MAX_PPB;
const RESPONSE_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Parser)]
#[command(about = "Query and adjust the STM-managed SiT5501 clock pull (ppb or exact DFC counts)")]
struct Args {
    /// STM CDC serial device (use the STM link port, never the ESP CP2102 CDC port)
    #[arg(short, long)]
    port: String,
    /// Must exceed the current watermark; reuse only to retry the identical operation and value.
    #[arg(long)]
    request_id: Option<u32>,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    Query,
    /// Query exact programmed DFC state using protocol v2.
    QueryDfc,
    /// Set absolute signed DFC code (one count is approximately 0.00298 ppb).
    SetDfc {
        #[arg(allow_negative_numbers = true)]
        code: i32,
    },
    Set {
        #[arg(allow_negative_numbers = true)]
        ppb: i32,
    },
    Add {
        #[arg(allow_negative_numbers = true)]
        ppb: i32,
    },
    Nominal,
}

fn main() -> Result<()> {
    let args = Args::parse();
    let exact = matches!(args.command, Command::QueryDfc | Command::SetDfc { .. });
    let (op, value) = match args.command {
        Command::Query | Command::QueryDfc => (ClockOp::Query, 0),
        Command::SetDfc { code } => (ClockOp::Absolute, code),
        Command::Set { ppb } => (ClockOp::Absolute, ppb),
        Command::Add { ppb } => (ClockOp::Relative, ppb),
        Command::Nominal => (ClockOp::Nominal, 0),
    };
    if exact && op == ClockOp::Absolute {
        ensure!(
            value.unsigned_abs() <= clock_control::MAX_CODE as u32,
            "absolute DFC code must be within ±{}",
            clock_control::MAX_CODE
        );
    } else if op == ClockOp::Absolute {
        ensure!(
            (-MAX_ABS_PPB..=MAX_ABS_PPB).contains(&value),
            "absolute pull must be within ±{MAX_ABS_PPB} ppb"
        );
    }
    if let Some(id) = args.request_id {
        println!(
            "request_id={id} (reuse --request-id {id} with the same command to retry; retries after STM reset are not safe)"
        );
        std::io::stdout().flush()?;
    } else if op == ClockOp::Query {
        println!("query request_id={}", args.request_id.unwrap_or(0));
        std::io::stdout().flush()?;
    } else {
        println!("querying current request watermark before mutation");
        std::io::stdout().flush()?;
    }
    let mut port = serialport::new(&args.port, 115_200)
        .timeout(Duration::from_millis(50))
        .open()
        .with_context(|| {
            format!(
                "opening STM serial port {}; close radarhost first",
                args.port
            )
        })?;
    // The STM's x byte stops forwarding. Drain only to a quiet boundary, with hard time/byte bounds.
    port.write_all(b"x").context("stopping STM forwarding")?;
    let start = Instant::now();
    let mut total = 0usize;
    let mut last_data = Instant::now();
    let mut buf = [0u8; 1024];
    while start.elapsed() < Duration::from_secs(2) && total < 64 * 1024 {
        match port.read(&mut buf) {
            Ok(n) => {
                ensure!(n > 0, "STM serial port closed while draining stream");
                total += n;
                last_data = Instant::now();
            }
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(e) if e.kind() != ErrorKind::TimedOut => {
                return Err(e).context("draining STM stream");
            }
            Err(_) => {}
        }
        if last_data.elapsed() >= Duration::from_millis(150) {
            break;
        }
    }
    ensure!(
        last_data.elapsed() >= Duration::from_millis(150),
        "could not establish a quiet stream boundary within bounds"
    );
    port.set_timeout(RESPONSE_TIMEOUT)?;
    if exact {
        return run_exact(&mut *port, op, value, args.request_id);
    }
    let reply = if op == ClockOp::Query {
        clock_request(
            &mut *port,
            ClockRequest {
                op,
                request_id: args.request_id.unwrap_or(0),
                value_ppb: 0,
            },
        )?
    } else {
        let state = clock_request(
            &mut *port,
            ClockRequest {
                op: ClockOp::Query,
                request_id: 0,
                value_ppb: 0,
            },
        )
        .context("could not read clock request watermark")?;
        let id = match args.request_id {
            Some(id) => id,
            None => state
                .watermark
                .checked_add(1)
                .context("clock request ID space exhausted")?,
        };
        if args.request_id.is_none() {
            println!("request_id={id}");
            std::io::stdout().flush()?;
        }
        clock_request(&mut *port, ClockRequest { op, request_id: id, value_ppb: value })
            .context("clock command failed; retry only with the same --request-id and exact same command, before any STM reset")?
    };
    let code = |v: Option<i32>| v.map_or_else(|| "unknown".to_owned(), |x| x.to_string());
    let ppb_est = |v: Option<i32>| {
        v.and_then(clock_control::code_to_ppb)
            .map_or_else(|| "unknown".to_owned(), |x| x.to_string())
    };
    println!(
        "request_id={} status={} requested_ppb={} programmed_ppb_est={} programmed_code_dfc={} readback_ppb_est={} readback_code_dfc={} accepted={} write_succeeded={} readback_succeeded={} applied_known={}",
        reply.request_id,
        reply.status,
        reply.requested_ppb,
        ppb_est(reply.programmed_code),
        code(reply.programmed_code),
        ppb_est(reply.readback_code),
        code(reply.readback_code),
        reply.accepted(),
        reply.write_succeeded(),
        reply.readback_succeeded(),
        reply.applied_known()
    );
    println!("request_watermark={}", reply.watermark);
    if reply.status == 6 {
        bail!("device clock state is unknown");
    }
    ensure!(
        reply.status == 0,
        "device reported clock status {}",
        reply.status
    );
    if op != ClockOp::Query
        && (!reply.accepted() || !reply.write_succeeded() || !reply.readback_succeeded())
    {
        bail!(
            "request was not fully written and read back; this does not indicate oscillator settling or measured frequency accuracy"
        );
    }
    Ok(())
}

fn exact_request(
    port: &mut dyn serialport::SerialPort,
    req: clock_control::ExactRequest,
) -> Result<clock_control::ExactResponse> {
    let bytes = iqrx_host::request(port, b'K', &req.encode())?;
    let reply = clock_control::ExactResponse::decode(&bytes)
        .map_err(|e| anyhow::anyhow!("invalid exact clock acknowledgment: {e:?}"))?;
    validate_exact_reply(req, reply)?;
    Ok(reply)
}

fn validate_exact_reply(
    req: clock_control::ExactRequest,
    reply: clock_control::ExactResponse,
) -> Result<()> {
    use clock_control::{MAX_CODE, Operation, Status, UNKNOWN_CODE};
    ensure!(reply.id == req.id, "exact clock acknowledgment ID mismatch");
    ensure!(
        reply.op == req.op,
        "exact clock acknowledgment operation mismatch"
    );
    ensure!(
        reply.flags & !15 == 0,
        "exact clock acknowledgment has reserved flags"
    );
    ensure!(
        reply.flags & 4 == 0 || reply.flags & 2 != 0,
        "readback without write"
    );
    ensure!(
        reply.flags & 2 == 0 || reply.flags & 1 != 0,
        "write without acceptance"
    );
    if reply.flags & 8 != 0 {
        ensure!(
            reply.programmed_code != UNKNOWN_CODE && reply.programmed_code == reply.readback_code,
            "verified exact state lacks matching codes"
        );
        ensure!(
            reply.programmed_code.unsigned_abs() <= MAX_CODE as u32,
            "verified exact state exceeds bounds"
        );
    }
    if reply.status == Status::Ok {
        ensure!(
            reply.flags & 8 != 0,
            "successful exact acknowledgment lacks verified state"
        );
        if req.op != Operation::Query {
            ensure!(reply.flags == 15, "exact mutation did not fully complete");
            ensure!(
                reply.watermark == req.id,
                "exact mutation watermark mismatch"
            );
            if req.op == Operation::Absolute {
                ensure!(
                    reply.requested_code == req.value_code,
                    "exact target mismatch"
                );
            }
            ensure!(
                reply.programmed_code == reply.requested_code,
                "programmed exact code differs from target"
            );
        }
    }
    Ok(())
}

fn run_exact(
    port: &mut dyn serialport::SerialPort,
    op: ClockOp,
    value: i32,
    supplied_id: Option<u32>,
) -> Result<()> {
    use clock_control::{DFC_FS, ExactRequest, Operation, RANGE_PPB, Status, UNKNOWN_CODE};
    let reply = if op == ClockOp::Query {
        exact_request(
            port,
            ExactRequest {
                op: Operation::Query,
                id: supplied_id.unwrap_or(0),
                value_code: 0,
            },
        )?
    } else {
        let state = exact_request(
            port,
            ExactRequest {
                op: Operation::Query,
                id: 0,
                value_code: 0,
            },
        )
        .context("could not read exact clock request watermark")?;
        ensure!(
            matches!(state.status, Status::Ok | Status::Unknown),
            "device rejected exact state query: {:?}",
            state.status
        );
        let id = supplied_id
            .or_else(|| state.watermark.checked_add(1))
            .context("clock request ID space exhausted")?;
        if supplied_id.is_none() {
            println!("request_id={id}");
            std::io::stdout().flush()?;
        }
        exact_request(port, ExactRequest { op: Operation::Absolute, id, value_code: value })
            .context("exact clock command failed; retry only with the same --request-id and exact same command, before any STM reset")?
    };
    let estimated_ppb = |code: i32| {
        if code == UNKNOWN_CODE {
            "unknown".to_owned()
        } else {
            format!("{:.9}", code as f64 * RANGE_PPB as f64 / DFC_FS as f64)
        }
    };
    println!(
        "request_id={} status={:?} requested_code_dfc={} programmed_code_dfc={} readback_code_dfc={} programmed_ppb_est={} flags={} applied_known={} request_watermark={}",
        reply.id,
        reply.status,
        reply.requested_code,
        reply.programmed_code,
        reply.readback_code,
        estimated_ppb(reply.programmed_code),
        reply.flags,
        reply.flags & 8 != 0,
        reply.watermark
    );
    ensure!(
        reply.status == Status::Ok,
        "device reported exact clock status {:?}",
        reply.status
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_cli_and_ack_validation() {
        let set = Args::try_parse_from(["clockctl", "--port", "test", "set-dfc", "-1"]).unwrap();
        assert!(matches!(set.command, Command::SetDfc { code: -1 }));
        assert!(matches!(
            Args::try_parse_from(["clockctl", "--port", "test", "query-dfc"])
                .unwrap()
                .command,
            Command::QueryDfc
        ));
        let req = clock_control::ExactRequest {
            op: clock_control::Operation::Absolute,
            id: 7,
            value_code: -1,
        };
        let mut state = clock_control::ControlState::default();
        let reply = state.handle_exact(req, |c| Ok((c, c)));
        validate_exact_reply(req, reply).unwrap();
        let mut bad = reply;
        bad.id += 1;
        assert!(validate_exact_reply(req, bad).is_err());
        let mut bad = reply;
        bad.programmed_code = 0;
        assert!(validate_exact_reply(req, bad).is_err());
        let mut bad = reply;
        bad.requested_code = 0;
        assert!(validate_exact_reply(req, bad).is_err());
        let mut bad = reply;
        bad.flags = 7;
        assert!(validate_exact_reply(req, bad).is_err());
        let mut bad = reply;
        bad.watermark = 6;
        assert!(validate_exact_reply(req, bad).is_err());
    }

    #[test]
    fn negative_set_and_add_parse_without_separator() {
        let set = Args::try_parse_from(["clockctl", "--port", "test", "set", "-10"]).unwrap();
        assert!(matches!(set.command, Command::Set { ppb: -10 }));
        let add = Args::try_parse_from(["clockctl", "--port", "test", "add", "-5"]).unwrap();
        assert!(matches!(add.command, Command::Add { ppb: -5 }));
    }
}
