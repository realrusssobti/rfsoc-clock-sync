//! Stateful host peer for the clockctl executable PTY test.
//!
//! Input is one line of request-payload hex, or `fail_write` / `fail_readback`
//! to inject the next hardware error. Output is response-payload hex and the
//! number of mock I2C writes. This exercises the production protocol state
//! machine and DFC register driver without opening hardware. It does not model
//! the STM executor, DMA/USB streaming, or physical hardware behavior.

use std::io::{self, BufRead};

use clock_control::{
    read_dfc, write_dfc, ControlState, DfcError, ProgramFailure, Request, Status, RESPONSE_LEN,
};
use embedded_hal::i2c::{ErrorKind, ErrorType, I2c, Operation as I2cOperation};

#[derive(Default)]
struct MockI2c {
    regs: [u16; 3],
    writes: usize,
    fail_write: bool,
    fail_readback: bool,
    wrote_this_request: bool,
}

impl ErrorType for MockI2c {
    type Error = ErrorKind;
}

impl I2c for MockI2c {
    fn transaction(
        &mut self,
        _address: u8,
        operations: &mut [I2cOperation<'_>],
    ) -> Result<(), Self::Error> {
        let mut reg = 0usize;
        for operation in operations {
            match operation {
                I2cOperation::Write(data) => {
                    if data.is_empty() {
                        continue;
                    }
                    reg = data[0] as usize;
                    if data.len() > 1 {
                        if self.fail_write {
                            self.fail_write = false;
                            return Err(ErrorKind::Other);
                        }
                        for chunk in data[1..].chunks_exact(2) {
                            self.regs[reg] = u16::from_be_bytes([chunk[0], chunk[1]]);
                            reg += 1;
                        }
                        self.writes += 1;
                        self.wrote_this_request = true;
                    }
                }
                I2cOperation::Read(data) => {
                    if self.fail_readback && self.wrote_this_request {
                        self.fail_readback = false;
                        self.wrote_this_request = false;
                        return Err(ErrorKind::Other);
                    }
                    for chunk in data.chunks_exact_mut(2) {
                        chunk.copy_from_slice(&self.regs[reg].to_be_bytes());
                        reg += 1;
                    }
                }
            }
        }
        Ok(())
    }
}

fn main() {
    let mut state = ControlState::default();
    let mut bus = MockI2c::default();
    // The real STM reports the clock as known after its startup nominal write.
    // Seed those same verified register/state values without counting a test request.
    bus.regs[1] = 0xa400; // preserve the normal output-enable bit through DFC writes
    bus.regs[2] = 6; // startup range-6 configuration
    write_dfc(&mut bus, 0x60, 0).expect("mock nominal init");
    state.last_requested_ppb = Some(0);
    state.applied_ppb = Some(0);
    state.programmed_code = Some(0);
    state.readback_code = Some(read_dfc(&mut bus, 0x60).expect("mock nominal readback"));
    bus.writes = 0;

    for line in io::stdin().lock().lines() {
        let line = match line {
            Ok(v) => v,
            Err(_) => break,
        };
        match line.trim() {
            "fail_write" => {
                bus.fail_write = true;
                println!("READY {}", bus.writes);
                continue;
            }
            "fail_readback" => {
                bus.fail_readback = true;
                bus.wrote_this_request = false;
                println!("READY {}", bus.writes);
                continue;
            }
            _ => {}
        }
        let bytes = match decode_hex(line.trim()) {
            Some(v) => v,
            None => {
                println!("ERROR invalid hex");
                continue;
            }
        };
        let req = match Request::decode(&bytes) {
            Ok(v) => v,
            Err(_) => {
                println!("ERROR invalid request");
                continue;
            }
        };
        bus.wrote_this_request = false;
        let response = state.handle(req, |code| {
            match read_range(&mut bus) {
                Ok(6) => {}
                Ok(_) => return Err(program_failure(Status::Unknown, false, None, None, false)),
                Err(_) => {
                    return Err(program_failure(
                        Status::ReadbackFailed,
                        false,
                        None,
                        None,
                        false,
                    ));
                }
            }
            match write_dfc(&mut bus, 0x60, code) {
                Ok(()) => {}
                Err(DfcError::Read(_)) => {
                    return Err(program_failure(
                        Status::ReadbackFailed,
                        false,
                        None,
                        None,
                        false,
                    ));
                }
                Err(DfcError::Write(_)) => {
                    return Err(program_failure(
                        Status::WriteFailed,
                        false,
                        None,
                        None,
                        false,
                    ));
                }
                Err(DfcError::InvalidCode) => {
                    return Err(program_failure(
                        Status::OutOfBounds,
                        false,
                        None,
                        None,
                        false,
                    ));
                }
            }
            let programmed = match read_dfc(&mut bus, 0x60) {
                Ok(value) => value,
                Err(_) => {
                    return Err(program_failure(
                        Status::ReadbackFailed,
                        true,
                        Some(code),
                        None,
                        false,
                    ));
                }
            };
            let matches = programmed == code;
            match read_range(&mut bus) {
                Ok(6) => Ok((code, programmed)),
                Ok(_) => Err(program_failure(
                    Status::Unknown,
                    true,
                    Some(code),
                    Some(programmed),
                    matches,
                )),
                Err(_) => Err(program_failure(
                    Status::ReadbackFailed,
                    true,
                    Some(code),
                    Some(programmed),
                    matches,
                )),
            }
        });
        let payload = response.encode();
        debug_assert_eq!(payload.len(), RESPONSE_LEN);
        let register_code = read_dfc(&mut bus, 0x60).expect("mock register read");
        let output_enabled = bus.regs[1] & 0x0400 != 0;
        println!(
            "{} {} {} {} {}",
            to_hex(&payload),
            bus.writes,
            register_code,
            output_enabled as u8,
            bus.regs[2] & 0x000f
        );
    }
}

fn program_failure(
    status: Status,
    write_succeeded: bool,
    programmed_code: Option<i32>,
    readback_code: Option<i32>,
    readback_matches: bool,
) -> ProgramFailure {
    ProgramFailure {
        status,
        write_succeeded,
        programmed_code,
        readback_code,
        readback_matches,
    }
}

fn read_range(bus: &mut MockI2c) -> Result<u8, ErrorKind> {
    let mut bytes = [0u8; 2];
    bus.write_read(0x60, &[0x02], &mut bytes)?;
    Ok((u16::from_be_bytes(bytes) & 0x0f) as u8)
}

fn decode_hex(s: &str) -> Option<Vec<u8>> {
    if s.len() % 2 != 0 {
        return None;
    }
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).ok())
        .collect()
}

fn to_hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &byte in bytes {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 15) as usize] as char);
    }
    out
}
