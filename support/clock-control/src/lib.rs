#![cfg_attr(not(feature = "std"), no_std)]

//! Shared versioned STM clock-control protocol and SiT5501 range-6 conversion.

pub const VERSION: u8 = 1;
/// Exact signed DFC payloads; v1 continues to use integer ppb.
pub const VERSION_EXACT: u8 = 2;
/// Largest DFC magnitude inside the existing +/-1000 ppb software envelope.
pub const MAX_CODE: i32 = 335_544;
pub const REQUEST_LEN: usize = 10;
pub const RESPONSE_LEN: usize = 24;
pub const MAX_PPB: i32 = 1_000;
pub const RANGE_PPB: i64 = 100_000; // range 6: +/-100 ppm
pub const DFC_FS: i64 = (1 << 25) - 1;
pub const UNKNOWN_CODE: i32 = i32::MIN;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u8)]
pub enum Operation {
    Query = 0,
    Absolute = 1,
    Relative = 2,
    Nominal = 3,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u8)]
pub enum Status {
    Ok = 0,
    Invalid = 1,
    OutOfBounds = 2,
    DuplicateConflict = 3,
    WriteFailed = 4,
    ReadbackFailed = 5,
    Unknown = 6,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Request {
    pub op: Operation,
    pub id: u32,
    pub value_ppb: i32,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Response {
    pub status: Status,
    /// bit 0 accepted, 1 write succeeded, 2 readback matches, 3 applied state verified
    pub flags: u8,
    pub op: Operation,
    pub id: u32,
    pub requested_ppb: i32,
    pub programmed_code: i32,
    pub readback_code: i32,
    pub watermark: u32,
}

impl Request {
    pub fn decode(bytes: &[u8]) -> Result<Self, DecodeError> {
        if bytes.len() != REQUEST_LEN {
            return Err(DecodeError::Length);
        }
        if bytes[0] != VERSION {
            return Err(DecodeError::Version);
        }
        let op = match bytes[1] {
            0 => Operation::Query,
            1 => Operation::Absolute,
            2 => Operation::Relative,
            3 => Operation::Nominal,
            _ => return Err(DecodeError::Operation),
        };
        let id = u32::from_le_bytes(bytes[2..6].try_into().unwrap());
        let value_ppb = i32::from_le_bytes(bytes[6..10].try_into().unwrap());
        if matches!(op, Operation::Query | Operation::Nominal) && value_ppb != 0 {
            return Err(DecodeError::Value);
        }
        Ok(Self { op, id, value_ppb })
    }
    pub fn encode(self) -> [u8; REQUEST_LEN] {
        let mut b = [0; REQUEST_LEN];
        b[0] = VERSION;
        b[1] = self.op as u8;
        b[2..6].copy_from_slice(&self.id.to_le_bytes());
        b[6..10].copy_from_slice(&self.value_ppb.to_le_bytes());
        b
    }
}

impl Response {
    pub fn encode(self) -> [u8; RESPONSE_LEN] {
        let mut b = [0; RESPONSE_LEN];
        b[0] = VERSION;
        b[1] = self.status as u8;
        b[2] = self.flags;
        b[3] = self.op as u8;
        b[4..8].copy_from_slice(&self.id.to_le_bytes());
        b[8..12].copy_from_slice(&self.requested_ppb.to_le_bytes());
        b[12..16].copy_from_slice(&self.programmed_code.to_le_bytes());
        b[16..20].copy_from_slice(&self.readback_code.to_le_bytes());
        b[20..24].copy_from_slice(&self.watermark.to_le_bytes());
        b
    }
    pub fn decode(b: &[u8]) -> Result<Self, DecodeError> {
        if b.len() != RESPONSE_LEN {
            return Err(DecodeError::Length);
        }
        if b[0] != VERSION {
            return Err(DecodeError::Version);
        }
        let status = match b[1] {
            0 => Status::Ok,
            1 => Status::Invalid,
            2 => Status::OutOfBounds,
            3 => Status::DuplicateConflict,
            4 => Status::WriteFailed,
            5 => Status::ReadbackFailed,
            6 => Status::Unknown,
            _ => return Err(DecodeError::Status),
        };
        let op = match b[3] {
            0 => Operation::Query,
            1 => Operation::Absolute,
            2 => Operation::Relative,
            3 => Operation::Nominal,
            _ => return Err(DecodeError::Operation),
        };
        Ok(Self {
            status,
            flags: b[2],
            op,
            id: u32::from_le_bytes(b[4..8].try_into().unwrap()),
            requested_ppb: i32::from_le_bytes(b[8..12].try_into().unwrap()),
            programmed_code: i32::from_le_bytes(b[12..16].try_into().unwrap()),
            readback_code: i32::from_le_bytes(b[16..20].try_into().unwrap()),
            watermark: u32::from_le_bytes(b[20..24].try_into().unwrap()),
        })
    }
}

/// Version 2 has the same wire layout as v1, with the value expressed in DFC
/// counts. One count is nominally RANGE_PPB / DFC_FS ppb, not a measurement.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ExactRequest {
    pub op: Operation,
    pub id: u32,
    pub value_code: i32,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ExactResponse {
    pub status: Status,
    pub flags: u8,
    pub op: Operation,
    pub id: u32,
    pub requested_code: i32,
    pub programmed_code: i32,
    pub readback_code: i32,
    pub watermark: u32,
}

impl ExactRequest {
    pub fn decode(bytes: &[u8]) -> Result<Self, DecodeError> {
        if bytes.len() != REQUEST_LEN {
            return Err(DecodeError::Length);
        }
        if bytes[0] != VERSION_EXACT {
            return Err(DecodeError::Version);
        }
        let mut v1 = [0; REQUEST_LEN];
        v1.copy_from_slice(bytes);
        v1[0] = VERSION;
        let req = Request::decode(&v1)?;
        Ok(Self {
            op: req.op,
            id: req.id,
            value_code: req.value_ppb,
        })
    }
    pub fn encode(self) -> [u8; REQUEST_LEN] {
        let mut bytes = Request {
            op: self.op,
            id: self.id,
            value_ppb: self.value_code,
        }
        .encode();
        bytes[0] = VERSION_EXACT;
        bytes
    }
}

impl ExactResponse {
    pub fn encode(self) -> [u8; RESPONSE_LEN] {
        let mut bytes = Response {
            status: self.status,
            flags: self.flags,
            op: self.op,
            id: self.id,
            requested_ppb: self.requested_code,
            programmed_code: self.programmed_code,
            readback_code: self.readback_code,
            watermark: self.watermark,
        }
        .encode();
        bytes[0] = VERSION_EXACT;
        bytes
    }
    pub fn decode(bytes: &[u8]) -> Result<Self, DecodeError> {
        if bytes.len() != RESPONSE_LEN {
            return Err(DecodeError::Length);
        }
        if bytes[0] != VERSION_EXACT {
            return Err(DecodeError::Version);
        }
        let mut v1 = [0; RESPONSE_LEN];
        v1.copy_from_slice(bytes);
        v1[0] = VERSION;
        let response = Response::decode(&v1)?;
        Ok(Self {
            status: response.status,
            flags: response.flags,
            op: response.op,
            id: response.id,
            requested_code: response.requested_ppb,
            programmed_code: response.programmed_code,
            readback_code: response.readback_code,
            watermark: response.watermark,
        })
    }
}

/// Parser resynchronization after a partial or oversized envelope. Legacy
/// raw controls remain disabled until the next framing magic byte.
#[derive(Clone, Copy, Debug, Default)]
pub struct Resync {
    discard_until_magic: bool,
}
impl Resync {
    pub fn discard_until_magic(&mut self) {
        self.discard_until_magic = true;
    }
    pub fn accept(&mut self, byte: u8, magic: u8) -> bool {
        if !self.discard_until_magic {
            return true;
        }
        if byte == magic {
            self.discard_until_magic = false;
            return true;
        }
        false
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum DecodeError {
    Length,
    Version,
    Operation,
    Value,
    Status,
}

#[derive(Debug)]
pub enum DfcError<E> {
    InvalidCode,
    Read(E),
    Write(E),
}

/// Replace the SiT5501's DFC registers while preserving register 0x01 bits 15:10,
/// including software output-enable bit 10.
pub fn write_dfc<I: embedded_hal::i2c::I2c>(
    bus: &mut I,
    address: u8,
    code: i32,
) -> Result<(), DfcError<I::Error>> {
    if !(-(1 << 25)..=(1 << 25) - 1).contains(&code) {
        return Err(DfcError::InvalidCode);
    }
    let mut msw = [0u8; 2];
    bus.write_read(address, &[1], &mut msw)
        .map_err(DfcError::Read)?;
    let current = u16::from_be_bytes(msw);
    let raw = (code as u32) & 0x03ff_ffff;
    let dfc_msw = ((((raw >> 24) & 3) << 8) | ((raw >> 16) & 0xff)) as u16;
    let next = (current & !0x03ff) | dfc_msw;
    bus.write(
        address,
        &[
            0,
            (raw >> 8) as u8,
            raw as u8,
            (next >> 8) as u8,
            next as u8,
        ],
    )
    .map_err(DfcError::Write)
}

/// Read the two auto-incremented DFC registers and sign-extend the 26-bit value.
pub fn read_dfc<I: embedded_hal::i2c::I2c>(bus: &mut I, address: u8) -> Result<i32, I::Error> {
    let mut bytes = [0u8; 4];
    bus.write_read(address, &[0], &mut bytes)?;
    let raw = (((u16::from_be_bytes([bytes[2], bytes[3]]) & 0x03ff) as u32) << 16)
        | u16::from_be_bytes([bytes[0], bytes[1]]) as u32;
    Ok(if raw & (1 << 25) != 0 {
        (raw | !0x03ff_ffff) as i32
    } else {
        raw as i32
    })
}

/// Convert ppb to signed 26-bit DFC using symmetric range-6 full scale and round-to-nearest, ties away from zero.
pub fn ppb_to_code(ppb: i32) -> Option<i32> {
    if ppb.unsigned_abs() > MAX_PPB as u32 {
        return None;
    }
    let n = ppb as i64 * DFC_FS;
    let d = RANGE_PPB;
    let rounded = if n >= 0 {
        (n + d / 2) / d
    } else {
        (n - d / 2) / d
    };
    Some(rounded as i32)
}

/// Convert signed 26-bit DFC to nearest ppb using the same calibration model.
pub fn code_to_ppb(code: i32) -> Option<i32> {
    if !(-(1 << 25)..=(1 << 25) - 1).contains(&code) {
        return None;
    }
    let n = code as i64 * RANGE_PPB;
    let d = DFC_FS;
    Some(if n >= 0 {
        ((n + d / 2) / d) as i32
    } else {
        ((n - d / 2) / d) as i32
    })
}

/// Single-entry duplicate cache with monotonic mutation IDs. Query IDs are
/// echoed but do not affect the watermark. The watermark resets only when the
/// STM restarts; retrying across a reset is not exactly-once.
#[derive(Clone, Copy, Debug)]
pub struct ProgramFailure {
    pub status: Status,
    pub write_succeeded: bool,
    pub programmed_code: Option<i32>,
    pub readback_code: Option<i32>,
    pub readback_matches: bool,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct ControlState {
    pub last_requested_ppb: Option<i32>,
    pub applied_ppb: Option<i32>,
    pub programmed_code: Option<i32>,
    pub readback_code: Option<i32>,
    pub watermark: u32,
    cached: Option<(Request, Response)>,
    exact_cached: Option<(ExactRequest, ExactResponse)>,
    exact_applied_code: Option<i32>,
    last_requested_code: Option<i32>,
}
impl ControlState {
    pub fn handle<F>(&mut self, req: Request, mut write_read: F) -> Response
    where
        F: FnMut(i32) -> Result<(i32, i32), ProgramFailure>,
    {
        if req.op == Operation::Query {
            let status = if self.verified_code().is_some() {
                Status::Ok
            } else {
                Status::Unknown
            };
            return self.response(status, req, 0, self.last_requested_ppb.unwrap_or(0));
        }
        if let Some((old, ack)) = self.cached {
            if req.id == old.id {
                return if req == old {
                    ack
                } else {
                    self.response(Status::DuplicateConflict, req, 0, req.value_ppb)
                };
            }
        }
        if req.id <= self.watermark {
            return self.response(Status::DuplicateConflict, req, 0, req.value_ppb);
        }
        // Consume a syntactically valid mutation ID even for a terminal reject or I2C error.
        self.watermark = req.id;
        self.exact_cached = None;
        let target = match req.op {
            Operation::Absolute => req.value_ppb,
            Operation::Nominal => 0,
            Operation::Relative => match self.applied_ppb {
                None => {
                    let a = self.response(Status::Unknown, req, 0, req.value_ppb);
                    self.cached = Some((req, a));
                    return a;
                }
                Some(p) => match p.checked_add(req.value_ppb) {
                    Some(v) => v,
                    None => {
                        let a = self.response(Status::OutOfBounds, req, 0, req.value_ppb);
                        self.cached = Some((req, a));
                        return a;
                    }
                },
            },
            Operation::Query => unreachable!(),
        };
        if target.unsigned_abs() > MAX_PPB as u32 {
            let a = self.response(Status::OutOfBounds, req, 0, target);
            self.cached = Some((req, a));
            return a;
        }
        self.last_requested_ppb = Some(target);
        let code = ppb_to_code(target).unwrap();
        self.last_requested_code = Some(code);
        self.exact_applied_code = None;
        let ack = match write_read(code) {
            Ok((programmed, readback)) => {
                self.programmed_code = Some(programmed);
                self.readback_code = Some(readback);
                if programmed == code && readback == code {
                    self.applied_ppb = Some(target);
                    self.response(Status::Ok, req, 15, target)
                } else {
                    self.applied_ppb = None;
                    self.response(Status::ReadbackFailed, req, 3, target)
                }
            }
            Err(failure) => {
                self.applied_ppb = None;
                self.programmed_code = if failure.write_succeeded {
                    failure.programmed_code
                } else {
                    None
                };
                self.readback_code = failure.readback_code;
                let flags = 1
                    | if failure.write_succeeded { 2 } else { 0 }
                    | if failure.readback_matches { 4 } else { 0 };
                self.response(failure.status, req, flags, target)
            }
        };
        self.cached = Some((req, ack));
        ack
    }
    /// Dispatch either protocol version through one shared actuator and replay
    /// state. Malformed payloads never consume a mutation ID or invoke hardware.
    pub fn handle_payload<F>(&mut self, bytes: &[u8], write_read: F) -> [u8; RESPONSE_LEN]
    where
        F: FnMut(i32) -> Result<(i32, i32), ProgramFailure>,
    {
        let exact = bytes.first() == Some(&VERSION_EXACT);
        if exact {
            if let Ok(req) = ExactRequest::decode(bytes) {
                return self.handle_exact(req, write_read).encode();
            }
        } else if let Ok(req) = Request::decode(bytes) {
            return self.handle(req, write_read).encode();
        }
        let op = match bytes.get(1) {
            Some(1) => Operation::Absolute,
            Some(2) => Operation::Relative,
            Some(3) => Operation::Nominal,
            _ => Operation::Query,
        };
        let id = bytes
            .get(2..6)
            .and_then(|b| b.try_into().ok())
            .map(u32::from_le_bytes)
            .unwrap_or(0);
        let mut response = Response {
            status: Status::Invalid,
            flags: 0,
            op,
            id,
            requested_ppb: 0,
            programmed_code: self.programmed_code.unwrap_or(UNKNOWN_CODE),
            readback_code: self.readback_code.unwrap_or(UNKNOWN_CODE),
            watermark: self.watermark,
        }
        .encode();
        if exact {
            response[0] = VERSION_EXACT;
        }
        response
    }

    /// Verified physical code, including sub-ppb targets set through v2.
    /// Retains compatibility with startup code that initializes applied_ppb.
    pub fn verified_code(&self) -> Option<i32> {
        self.exact_applied_code
            .or_else(|| self.applied_ppb.and_then(ppb_to_code))
    }

    pub fn handle_exact<F>(&mut self, req: ExactRequest, mut write_read: F) -> ExactResponse
    where
        F: FnMut(i32) -> Result<(i32, i32), ProgramFailure>,
    {
        if req.op == Operation::Query {
            let status = if self.verified_code().is_some() {
                Status::Ok
            } else {
                Status::Unknown
            };
            let target = self
                .last_requested_code
                .or_else(|| self.last_requested_ppb.and_then(ppb_to_code))
                .unwrap_or(0);
            return self.exact_response(status, req, 0, target);
        }
        if let Some((old, ack)) = self.exact_cached {
            if req.id == old.id {
                return if req == old {
                    ack
                } else {
                    self.exact_response(Status::DuplicateConflict, req, 0, req.value_code)
                };
            }
        }
        if req.id <= self.watermark {
            return self.exact_response(Status::DuplicateConflict, req, 0, req.value_code);
        }
        self.watermark = req.id;
        self.cached = None;
        let target = match req.op {
            Operation::Absolute => Some(req.value_code),
            Operation::Nominal => Some(0),
            Operation::Relative => {
                let Some(current) = self.verified_code() else {
                    let ack = self.exact_response(Status::Unknown, req, 0, req.value_code);
                    self.exact_cached = Some((req, ack));
                    return ack;
                };
                current.checked_add(req.value_code)
            }
            Operation::Query => unreachable!(),
        };
        let Some(target) = target.filter(|v| v.unsigned_abs() <= MAX_CODE as u32) else {
            let ack = self.exact_response(
                Status::OutOfBounds,
                req,
                0,
                target.unwrap_or(req.value_code),
            );
            self.exact_cached = Some((req, ack));
            return ack;
        };
        self.last_requested_code = Some(target);
        self.last_requested_ppb = code_to_ppb(target);
        self.applied_ppb = None;
        self.exact_applied_code = None;
        let ack = match write_read(target) {
            Ok((programmed, readback)) => {
                self.programmed_code = Some(programmed);
                self.readback_code = Some(readback);
                if programmed == target && readback == target {
                    self.exact_applied_code = Some(target);
                    // v1 relative commands cannot preserve a fractional-ppb target.
                    self.applied_ppb =
                        code_to_ppb(target).filter(|p| ppb_to_code(*p) == Some(target));
                    self.exact_response(Status::Ok, req, 15, target)
                } else {
                    self.exact_response(Status::ReadbackFailed, req, 3, target)
                }
            }
            Err(failure) => {
                self.programmed_code = if failure.write_succeeded {
                    failure.programmed_code
                } else {
                    None
                };
                self.readback_code = failure.readback_code;
                let flags = 1
                    | if failure.write_succeeded { 2 } else { 0 }
                    | if failure.readback_matches { 4 } else { 0 };
                self.exact_response(failure.status, req, flags, target)
            }
        };
        self.exact_cached = Some((req, ack));
        ack
    }

    fn exact_response(
        &self,
        status: Status,
        req: ExactRequest,
        flags: u8,
        target: i32,
    ) -> ExactResponse {
        ExactResponse {
            status,
            flags: flags | if self.verified_code().is_some() { 8 } else { 0 },
            op: req.op,
            id: req.id,
            requested_code: target,
            programmed_code: self.programmed_code.unwrap_or(UNKNOWN_CODE),
            readback_code: self.readback_code.unwrap_or(UNKNOWN_CODE),
            watermark: self.watermark,
        }
    }

    fn response(&self, status: Status, req: Request, flags: u8, target: i32) -> Response {
        Response {
            status,
            flags: flags | if self.verified_code().is_some() { 8 } else { 0 },
            op: req.op,
            id: req.id,
            requested_ppb: target,
            programmed_code: self.programmed_code.unwrap_or(UNKNOWN_CODE),
            readback_code: self.readback_code.unwrap_or(UNKNOWN_CODE),
            watermark: self.watermark,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn conversion_sign_boundaries_and_rounding() {
        assert_eq!(ppb_to_code(0), Some(0));
        assert!(ppb_to_code(1001).is_none());
        assert!(ppb_to_code(-1001).is_none());
        assert!(ppb_to_code(i32::MIN).is_none());
        assert_eq!(ppb_to_code(1000), Some(335544));
        assert_eq!(ppb_to_code(-1000), Some(-335544));
        assert_eq!(ppb_to_code(1), Some(336));
        assert_eq!(ppb_to_code(-1), Some(-336));
        assert_eq!(code_to_ppb(335544), Some(1000));
        assert_eq!(code_to_ppb(-335544), Some(-1000));
        for ppb in -MAX_PPB..=MAX_PPB {
            assert_eq!(code_to_ppb(ppb_to_code(ppb).unwrap()), Some(ppb));
        }
    }
    #[test]
    fn request_round_trip_and_malformed() {
        let r = Request {
            op: Operation::Relative,
            id: 0x12345678,
            value_ppb: -37,
        };
        assert_eq!(Request::decode(&r.encode()), Ok(r));
        assert_eq!(Request::decode(&[0; 9]), Err(DecodeError::Length));
        let mut b = r.encode();
        b[0] = 2;
        assert_eq!(Request::decode(&b), Err(DecodeError::Version));
        let mut b = r.encode();
        b[1] = 9;
        assert_eq!(Request::decode(&b), Err(DecodeError::Operation));
        let mut b = Request {
            op: Operation::Query,
            id: 1,
            value_ppb: 1,
        }
        .encode();
        assert_eq!(Request::decode(&b), Err(DecodeError::Value));
        b[1] = 3;
        b[6] = 0;
        assert_eq!(Request::decode(&b).unwrap().op, Operation::Nominal);
    }
    #[test]
    fn response_round_trip_and_matching_fields() {
        let r = Response {
            status: Status::ReadbackFailed,
            flags: 9,
            op: Operation::Absolute,
            id: 77,
            requested_ppb: -42,
            programmed_code: -123,
            readback_code: UNKNOWN_CODE,
            watermark: 22,
        };
        assert_eq!(Response::decode(&r.encode()), Ok(r));
        assert_eq!(r.encode().len(), 24);
        assert_eq!(Response::decode(&[0; 23]), Err(DecodeError::Length));
    }
    #[test]
    fn state_machine_duplicates_conflicts_relative_and_failures() {
        let mut s = ControlState::default();
        let rel = Request {
            op: Operation::Relative,
            id: 1,
            value_ppb: 1,
        };
        assert_eq!(
            s.handle(rel, |_| panic!("relative unknown")).status,
            Status::Unknown
        );
        let abs = Request {
            op: Operation::Absolute,
            id: 2,
            value_ppb: 100,
        };
        let ok = s.handle(abs, |c| Ok((c, c)));
        assert_eq!(ok.flags & 15, 15);
        assert_eq!(s.handle(abs, |_| panic!("cached")), ok);
        assert_eq!(
            s.handle(
                Request {
                    value_ppb: 99,
                    ..abs
                },
                |_| panic!("conflicting duplicate")
            )
            .status,
            Status::DuplicateConflict
        );
        let query = s.handle(
            Request {
                op: Operation::Query,
                id: 3,
                value_ppb: 0,
            },
            |_| panic!("query"),
        );
        assert_eq!(query.status, Status::Ok);
        assert_eq!(query.watermark, 2);
        assert_eq!(s.handle(abs, |_| panic!("cached after query")), ok);
        assert_eq!(
            s.handle(
                Request {
                    op: Operation::Absolute,
                    id: 1,
                    value_ppb: 50
                },
                |_| panic!("stale id")
            )
            .status,
            Status::DuplicateConflict
        );
        assert_eq!(
            s.handle(
                Request {
                    op: Operation::Absolute,
                    id: 0,
                    value_ppb: 50
                },
                |_| panic!("zero id")
            )
            .status,
            Status::DuplicateConflict
        );
        let rel = Request {
            op: Operation::Relative,
            id: 4,
            value_ppb: -150,
        };
        let failed = s.handle(rel, |_| {
            Err(ProgramFailure {
                status: Status::WriteFailed,
                write_succeeded: false,
                programmed_code: None,
                readback_code: None,
                readback_matches: false,
            })
        });
        assert_eq!(failed.status, Status::WriteFailed);
        assert_eq!(s.applied_ppb, None);
        assert_eq!(
            s.handle(rel, |_| panic!("failed mutation reply cached")),
            failed
        );
        assert_eq!(
            s.handle(
                Request {
                    op: Operation::Absolute,
                    id: 3,
                    value_ppb: 0
                },
                |_| panic!("older than watermark")
            )
            .status,
            Status::DuplicateConflict
        );
        let rel = Request {
            op: Operation::Relative,
            id: 5,
            value_ppb: 1,
        };
        assert_eq!(s.handle(rel, |_| panic!("unknown")).status, Status::Unknown);
        let abs = Request {
            op: Operation::Absolute,
            id: 6,
            value_ppb: 1001,
        };
        assert_eq!(
            s.handle(abs, |_| panic!("bounds")).status,
            Status::OutOfBounds
        );
        let abs = Request {
            op: Operation::Absolute,
            id: 7,
            value_ppb: -100,
        };
        let failed_readback = s.handle(abs, |c| {
            Err(ProgramFailure {
                status: Status::ReadbackFailed,
                write_succeeded: true,
                programmed_code: Some(c),
                readback_code: None,
                readback_matches: false,
            })
        });
        assert_eq!(failed_readback.status, Status::ReadbackFailed);
        assert_eq!(failed_readback.flags & 15, 3);
        assert_eq!(failed_readback.programmed_code, ppb_to_code(-100).unwrap());
        assert_eq!(
            s.handle(abs, |_| panic!("readback failure cached")),
            failed_readback
        );
        assert!(s.programmed_code.is_some());
        let query = s.handle(
            Request {
                op: Operation::Query,
                id: 8,
                value_ppb: 0,
            },
            |_| panic!("query"),
        );
        assert_eq!(query.status, Status::Unknown);
        assert_eq!(query.flags & 8, 0);
        let nominal = Request {
            op: Operation::Nominal,
            id: 8,
            value_ppb: 0,
        };
        assert_eq!(s.handle(nominal, |c| Ok((c, c))).status, Status::Ok);
        let relative = Request {
            op: Operation::Relative,
            id: 9,
            value_ppb: 1,
        };
        assert_eq!(s.handle(relative, |c| Ok((c, c))).status, Status::Ok);
    }
    #[test]
    fn relative_overflow_and_bounds_reject_without_actuation() {
        let mut s = ControlState::default();
        let a = Request {
            op: Operation::Absolute,
            id: 1,
            value_ppb: 1000,
        };
        s.handle(a, |c| Ok((c, c)));
        let r = Request {
            op: Operation::Relative,
            id: 2,
            value_ppb: i32::MAX,
        };
        assert_eq!(
            s.handle(r, |_| panic!("overflow rejected")).status,
            Status::OutOfBounds
        );
        let r = Request {
            op: Operation::Relative,
            id: 3,
            value_ppb: 1,
        };
        assert_eq!(
            s.handle(r, |_| panic!("out of range rejected")).status,
            Status::OutOfBounds
        );
    }
    #[test]
    fn state_machine_readback_mismatch() {
        let mut s = ControlState::default();
        let a = Request {
            op: Operation::Absolute,
            id: 1,
            value_ppb: 10,
        };
        let x = s.handle(a, |c| Ok((c, c + 1)));
        assert_eq!(x.status, Status::ReadbackFailed);
        assert_eq!(x.flags & 15, 3);
        assert_eq!(x.flags & 8, 0);
        assert_eq!(s.readback_code, Some(x.programmed_code + 1));
        assert_eq!(s.programmed_code, Some(x.programmed_code));
    }

    fn exact(op: Operation, id: u32, value_code: i32) -> ExactRequest {
        ExactRequest { op, id, value_code }
    }

    #[test]
    fn payload_dispatch_preserves_units_and_rejects_malformed_without_writes() {
        let mut state = ControlState::default();
        let req = exact(Operation::Absolute, 1, -1);
        let reply = state.handle_payload(&req.encode(), |c| {
            assert_eq!(c, -1);
            Ok((c, c))
        });
        assert_eq!(ExactResponse::decode(&reply).unwrap().requested_code, -1);
        let req = Request {
            op: Operation::Absolute,
            id: 2,
            value_ppb: 1,
        };
        let reply = state.handle_payload(&req.encode(), |c| {
            assert_eq!(c, 336);
            Ok((c, c))
        });
        assert_eq!(Response::decode(&reply).unwrap().requested_ppb, 1);
        let malformed = exact(Operation::Nominal, 3, 1).encode();
        let reply = state.handle_payload(&malformed, |_| panic!("malformed"));
        let reply = ExactResponse::decode(&reply).unwrap();
        assert_eq!(reply.status, Status::Invalid);
        assert_eq!(reply.id, 3);
        assert_eq!(reply.flags, 0);
        assert_eq!(reply.watermark, 2);
        assert_eq!(state.verified_code(), Some(336));
        let reply = state.handle_payload(&[], |_| panic!("empty"));
        assert_eq!(Response::decode(&reply).unwrap().status, Status::Invalid);
        let mut unknown = req.encode();
        unknown[0] = 99;
        let reply = state.handle_payload(&unknown, |_| panic!("unknown version"));
        assert_eq!(Response::decode(&reply).unwrap().status, Status::Invalid);
    }

    #[test]
    fn exact_wire_roundtrip_and_version_isolation() {
        let req = exact(Operation::Absolute, 0x8765_4321, -1);
        assert_eq!(ExactRequest::decode(&req.encode()), Ok(req));
        assert_eq!(Request::decode(&req.encode()), Err(DecodeError::Version));
        assert_eq!(ExactRequest::decode(&[0; 9]), Err(DecodeError::Length));
        assert_eq!(
            ExactRequest::decode(&exact(Operation::Query, 1, 1).encode()),
            Err(DecodeError::Value)
        );
        assert_eq!(
            ExactRequest::decode(
                &Request {
                    op: Operation::Query,
                    id: 0,
                    value_ppb: 0
                }
                .encode()
            ),
            Err(DecodeError::Version)
        );
        let mut bad = req.encode();
        bad[1] = 99;
        assert_eq!(ExactRequest::decode(&bad), Err(DecodeError::Operation));
        let mut state = ControlState::default();
        let ack = state.handle_exact(req, |code| Ok((code, code)));
        assert_eq!(ExactResponse::decode(&ack.encode()), Ok(ack));
        assert_eq!(Response::decode(&ack.encode()), Err(DecodeError::Version));
        assert_eq!(ExactResponse::decode(&[0; 23]), Err(DecodeError::Length));
    }

    #[test]
    fn exact_sub_ppb_retry_and_cross_protocol_watermark() {
        let mut state = ControlState::default();
        let req = exact(Operation::Absolute, 1, 1);
        let ack = state.handle_exact(req, |code| {
            assert_eq!(code, 1);
            Ok((code, code))
        });
        assert_eq!(ack.flags, 15);
        assert_eq!(state.verified_code(), Some(1));
        assert_eq!(state.applied_ppb, None);
        assert_eq!(
            state.handle_exact(req, |_| panic!("duplicate must not program")),
            ack
        );
        let query = state.handle(
            Request {
                op: Operation::Query,
                id: 2,
                value_ppb: 0,
            },
            |_| panic!("query"),
        );
        assert_eq!(query.status, Status::Ok);
        assert_eq!(query.flags & 8, 8);
        assert_eq!(query.programmed_code, 1);
        assert_eq!(query.watermark, 1);
        assert_eq!(
            state.handle_exact(req, |_| panic!("query cannot evict retry")),
            ack
        );
        assert_eq!(
            state
                .handle(
                    Request {
                        op: Operation::Absolute,
                        id: 1,
                        value_ppb: 1
                    },
                    |_| panic!("cross-version replay")
                )
                .status,
            Status::DuplicateConflict
        );
        assert_eq!(
            state
                .handle_exact(exact(Operation::Absolute, 1, 2), |_| panic!("conflict"))
                .status,
            Status::DuplicateConflict
        );
        let v1_relative = Request {
            op: Operation::Relative,
            id: 2,
            value_ppb: 1,
        };
        assert_eq!(
            state
                .handle(v1_relative, |_| panic!("must not round fractional target"))
                .status,
            Status::Unknown
        );
        assert_eq!(state.verified_code(), Some(1));
        assert_eq!(
            state
                .handle_exact(req, |_| panic!("stale exact retry"))
                .status,
            Status::DuplicateConflict
        );
        let req = exact(Operation::Relative, 3, -2);
        assert_eq!(
            state
                .handle_exact(req, |code| {
                    assert_eq!(code, -1);
                    Ok((code, code))
                })
                .requested_code,
            -1
        );
        let nominal = Request {
            op: Operation::Nominal,
            id: 4,
            value_ppb: 0,
        };
        assert_eq!(state.handle(nominal, |c| Ok((c, c))).status, Status::Ok);
        assert_eq!(state.verified_code(), Some(0));
        assert_eq!(
            state.handle_exact(req, |_| panic!("stale after v1")).status,
            Status::DuplicateConflict
        );
        assert_eq!(
            state
                .handle_exact(exact(Operation::Query, 99, 0), |_| panic!("query"))
                .requested_code,
            0
        );
    }

    #[test]
    fn exact_bounds_overflow_and_failure_recovery() {
        assert!((MAX_CODE as i64) * RANGE_PPB <= (MAX_PPB as i64) * DFC_FS);
        assert!((MAX_CODE as i64 + 1) * RANGE_PPB > (MAX_PPB as i64) * DFC_FS);
        let mut state = ControlState::default();
        for (i, code) in [MAX_CODE + 1, -MAX_CODE - 1, i32::MAX, i32::MIN]
            .into_iter()
            .enumerate()
        {
            assert_eq!(
                state
                    .handle_exact(exact(Operation::Absolute, i as u32 + 1, code), |_| panic!(
                        "out of bounds"
                    ))
                    .status,
                Status::OutOfBounds
            );
        }
        assert_eq!(
            state
                .handle_exact(exact(Operation::Absolute, 5, MAX_CODE), |c| Ok((c, c)))
                .flags,
            15
        );
        assert_eq!(
            state
                .handle_exact(exact(Operation::Relative, 6, i32::MAX), |_| panic!(
                    "overflow"
                ))
                .status,
            Status::OutOfBounds
        );
        assert_eq!(state.verified_code(), Some(MAX_CODE));
        let req = exact(Operation::Absolute, 7, -MAX_CODE);
        let failure = state.handle_exact(req, |c| {
            Err(ProgramFailure {
                status: Status::ReadbackFailed,
                write_succeeded: true,
                programmed_code: Some(c),
                readback_code: None,
                readback_matches: false,
            })
        });
        assert_eq!(failure.flags, 3);
        assert_eq!(failure.programmed_code, -MAX_CODE);
        assert_eq!(state.verified_code(), None);
        assert_eq!(
            state.handle_exact(req, |_| panic!("failure retry")),
            failure
        );
        assert_eq!(
            state
                .handle_exact(exact(Operation::Relative, 8, 1), |_| panic!(
                    "unknown state"
                ))
                .status,
            Status::Unknown
        );
        assert_eq!(
            state
                .handle_exact(exact(Operation::Nominal, 9, 0), |c| Ok((c, c)))
                .flags,
            15
        );
        assert_eq!(
            state
                .handle(
                    Request {
                        op: Operation::Relative,
                        id: 10,
                        value_ppb: 1
                    },
                    |c| Ok((c, c))
                )
                .status,
            Status::Ok
        );
        assert_eq!(state.verified_code(), ppb_to_code(1));
        let mismatch = state.handle_exact(exact(Operation::Absolute, 11, 123), |c| Ok((c, c + 1)));
        assert_eq!(mismatch.status, Status::ReadbackFailed);
        assert_eq!(mismatch.flags, 3);
        assert_eq!(state.verified_code(), None);
    }

    #[derive(Default)]
    struct MockI2c {
        regs: [u16; 3],
        writes: usize,
        fail_read: bool,
        fail_write: bool,
    }
    impl embedded_hal::i2c::ErrorType for MockI2c {
        type Error = embedded_hal::i2c::ErrorKind;
    }
    impl embedded_hal::i2c::I2c for MockI2c {
        fn transaction(
            &mut self,
            _address: u8,
            operations: &mut [embedded_hal::i2c::Operation<'_>],
        ) -> Result<(), Self::Error> {
            let mut reg = 0usize;
            for op in operations {
                match op {
                    embedded_hal::i2c::Operation::Write(data) => {
                        if data.is_empty() {
                            continue;
                        }
                        reg = data[0] as usize;
                        if data.len() > 1 {
                            if self.fail_write {
                                return Err(embedded_hal::i2c::ErrorKind::Other);
                            }
                            for chunk in data[1..].chunks_exact(2) {
                                self.regs[reg] = u16::from_be_bytes([chunk[0], chunk[1]]);
                                reg += 1;
                            }
                            self.writes += 1;
                        }
                    }
                    embedded_hal::i2c::Operation::Read(data) => {
                        if self.fail_read {
                            return Err(embedded_hal::i2c::ErrorKind::Other);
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
    #[test]
    fn i2c_driver_preserves_oe_and_roundtrips_signed_dfc() {
        let mut mock = MockI2c::default();
        mock.regs[1] = 0xa400;
        write_dfc(&mut mock, 0x60, -1).unwrap();
        assert_eq!(mock.regs[1], 0xa7ff);
        assert_eq!(mock.writes, 1);
        assert_eq!(read_dfc(&mut mock, 0x60).unwrap(), -1);
        write_dfc(&mut mock, 0x60, -335544).unwrap();
        assert_eq!(read_dfc(&mut mock, 0x60).unwrap(), -335544);
        write_dfc(&mut mock, 0x60, 335544).unwrap();
        assert_eq!(read_dfc(&mut mock, 0x60).unwrap(), 335544);
        let before = mock.writes;
        assert!(matches!(
            write_dfc(&mut mock, 0x60, 1 << 25),
            Err(DfcError::InvalidCode)
        ));
        assert_eq!(mock.writes, before);
        let mut read_fault = MockI2c {
            fail_read: true,
            ..MockI2c::default()
        };
        assert!(matches!(
            write_dfc(&mut read_fault, 0x60, 0),
            Err(DfcError::Read(_))
        ));
        assert_eq!(read_fault.writes, 0);
        let mut write_fault = MockI2c {
            fail_write: true,
            ..MockI2c::default()
        };
        assert!(matches!(
            write_dfc(&mut write_fault, 0x60, 0),
            Err(DfcError::Write(_))
        ));
    }

    #[test]
    fn malformed_frame_resync_suppresses_legacy_control_bytes() {
        let mut p = Resync::default();
        p.discard_until_magic();
        assert!(!p.accept(b'f', 0xa5));
        assert!(!p.accept(b'2', 0xa5));
        assert!(!p.accept(b'u', 0xa5));
        assert!(p.accept(0xa5, 0xa5));
        assert!(p.accept(b'x', 0xa5));
    }
}
