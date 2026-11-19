//! txctl: sends one command to a `tx-spi` transmitter through the master
//! board's STM32 and prints its reply.
//!
//!   txctl -p /dev/serial/by-id/usb-wcsng_eSpDR_STM32_link_* chirp 16000 200000 511
//!
//! Each command is a 64-byte SPI exchange (stm-link's `X` request); the ESP
//! answers a command in the following exchange, so this sends the command
//! and then an empty line to collect the reply. See firmware/src/txcmd.rs.

use std::io::{Read, Write};
use std::time::Duration;

use anyhow::{Context, Result, bail, ensure};
use clap::Parser;

/// Bytes per exchange, as tx-spi's `MESSAGE`.
const MESSAGE: usize = 64;

#[derive(Parser)]
#[command(about = "Send a command to a tx-spi transmitter through its STM32")]
struct Args {
    /// The STM32's USB serial port.
    #[arg(short, long, env = "STM")]
    port: String,
    /// The command, e.g. `power 40` or `chirp 16000 200000 511`.
    #[arg(required = true, trailing_var_arg = true, allow_hyphen_values = true)]
    command: Vec<String>,
}

fn main() -> Result<()> {
    let args = Args::parse();
    let line = args.command.join(" ");
    ensure!(line.len() < MESSAGE, "command longer than {} bytes", MESSAGE - 1);
    let mut port = serialport::new(&args.port, 115_200)
        .timeout(Duration::from_millis(100))
        .open()
        .with_context(|| format!("opening {}", args.port))?;
    port.write_all(b"x")?;
    let mut scratch = [0u8; 4096];
    while port.read(&mut scratch).is_ok_and(|n| n > 0) {}
    port.set_timeout(Duration::from_secs(5))?;

    exchange(&mut *port, &line)?;
    let reply = exchange(&mut *port, "")?;
    validate_reply(&line, &reply)?;
    println!("{reply}");
    Ok(())
}

/// Accept only the reply grammar emitted by txcmd for this command. A RAM
/// loader can answer SPI exchanges too, but its `ESPS...` bytes are not an ACK.
fn validate_reply(command: &str, reply: &str) -> Result<()> {
    ensure!(!reply.starts_with("err"), "transmitter rejected {command:?}: {reply:?}");
    let words: Vec<_> = reply.split(' ').collect();
    let unsigned = |word: &str| {
        !word.is_empty() && word.bytes().all(|b| b.is_ascii_digit()) && word.parse::<u32>().is_ok()
    };
    let signed = |word: &str| {
        unsigned(word.strip_prefix('-').unwrap_or(word)) && word.parse::<i32>().is_ok()
    };
    let valid = if command.split_whitespace().next() == Some("clockinfo") {
        matches!(words.as_slice(), ["pll", pll, "dac", dac, "n", n, "k", k]
            if unsigned(pll) && unsigned(dac) && unsigned(n) && signed(k))
    } else {
        matches!(words.as_slice(), ["ok", mhz, "MHz,", "power", power, rate, "MS/s,", samples, "samples,", passes, "passes"]
            if unsigned(mhz)
                && power.strip_suffix(',').is_some_and(unsigned)
                && unsigned(rate) && unsigned(samples) && unsigned(passes))
    };
    ensure!(valid, "unexpected transmitter reply to {command:?}: {reply:?}; is tx-spi loaded and running?");
    Ok(())
}

/// One exchange: sends `line`, returns what the ESP sent (its reply to the
/// previous line).
fn exchange(port: &mut dyn serialport::SerialPort, line: &str) -> Result<String> {
    let mut payload = [0u8; MESSAGE];
    payload[..line.len()].copy_from_slice(line.as_bytes());
    let mut request = vec![0xA5, b'X'];
    request.extend_from_slice(&(MESSAGE as u16).to_le_bytes());
    request.extend_from_slice(&payload);
    port.write_all(&request)?;
    let mut header = [0u8; 4];
    port.read_exact(&mut header).context("no answer from the STM")?;
    ensure!(header[0] == 0x5A, "unexpected bytes from the STM: {:02x?}", header);
    if header[1] == b'T' {
        bail!("the ESP never armed an exchange: is tx-spi running?");
    }
    ensure!(header[1] == b'X', "unexpected STM reply kind: {:02x?}", header);
    let length = u16::from_le_bytes([header[2], header[3]]) as usize;
    ensure!(length == MESSAGE, "unexpected STM reply length: {length}, expected {MESSAGE}");
    let mut answer = [0u8; MESSAGE];
    port.read_exact(&mut answer)?;
    let end = answer.iter().position(|&b| b == 0).unwrap_or(answer.len());
    ensure!(answer[end..].iter().all(|&b| b == 0), "nonzero bytes after transmitter reply terminator; is tx-spi running?");
    Ok(std::str::from_utf8(&answer[..end]).context("non-text transmitter reply; is tx-spi running?")?.to_owned())
}

#[cfg(test)]
mod tests {
    use super::validate_reply;

    #[test]
    fn accepts_firmware_success_replies_for_each_command_shape() {
        let status = "ok 2440 MHz, power 100, 40 MS/s, 16000 samples, 0 passes";
        for command in ["status", "freq 2440", "power 100", "tone 1000000 511", "off", "stop", "loop", "rate 40", "chirp 16000 200000 511", "impulse 4 32", "ladder 4 32 1", "burst 3"] {
            validate_reply(command, status).unwrap();
        }
        validate_reply("status", "ok 2500 MHz, power 255, 80 MS/s, 16383 samples, 255 passes").unwrap();
        validate_reply("clockinfo", "pll 3233109 dac 40000000 n 16000 k 400").unwrap();
        validate_reply("clockinfo", "pll 3233109 dac 80000000 n 16000 k -200").unwrap();
    }

    #[test]
    fn rejects_device_errors_and_loader_replies() {
        for command in ["status", "clockinfo", "off"] {
            for reply in ["err", "err clockinfo", "ESPSus", "ESPSkinf\u{1}", "", "ok\u{1}", "\u{fffd}"] {
                assert!(validate_reply(command, reply).is_err(), "accepted {command:?}: {reply:?}");
            }
        }
    }

    #[test]
    fn rejects_wrong_reply_shape_and_malformed_fields() {
        for reply in [
            "ok 2440 MHz, power 100, 40 MS/s, 16000 samples, 0 passes",
            "pll 3233109 dac 40000000 n 16000 cycles 400",
            "pll 3233109 dac 40000000 n 16000 k 400 trailing",
            "pll 3233109 dac 40000000 n 16000 k 4.0",
            "pll 3233109 dac 40000000 n 16000 k 2147483648",
            "pll 3233109 dac -40000000 n 16000 k 400",
            "pll 4294967296 dac 40000000 n 16000 k 400",
            "pll 3233109 dac 40000000 n 16000 k 400\u{1}",
        ] {
            assert!(validate_reply("clockinfo", reply).is_err(), "accepted {reply:?}");
        }
        for reply in [
            "pll 3233109 dac 40000000 n 16000 k 400",
            "ok",
            "ok 2440 MHz, power 100, 40 MS/s, 16000 samples, 0 passes extra",
            "ok 2440 MHz, power 100 40 MS/s, 16000 samples, 0 passes",
            "ok 2440 MHz, power 100, NaN MS/s, 16000 samples, 0 passes",
            "ok 2440 MHz, power 100, 40 MS/s, -1 samples, 0 passes",
            "ok 2440 MHz, power 100, 40 MS/s, 16000 samples, 0 passes\n",
        ] {
            assert!(validate_reply("status", reply).is_err(), "accepted {reply:?}");
        }
    }
}
