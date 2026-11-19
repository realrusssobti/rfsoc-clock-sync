//! radarhost: drives the transmitter and receiver master boards (ESP32-S3
//! behind an STM32 each) attached to this machine, in the spirit of
//! esp_dist_array's `stm_monitor --console`.
//!
//!   radarhost                         interactive console
//!   radarhost [<board>] <command...>  run one command, e.g. `radarhost rx1 survey`
//!   radarhost ensure                  load and configure every board that
//!                                     needs it (run at boot and by a timer)
//!   radarhost --web[=<addr>] ...      also serve a live view in the browser
//!                                     (default 127.0.0.1:8080; see web.rs)
//!
//! Each machine knows only its own boards. A board is named and given a role
//! (`add tx1 tx 18002d`) and keeps its own settings in
//! ~/.config/radarhost/boards (or $RADARHOST_CONFIG). A transmitter and a
//! receiver on different machines agree only through the frequency and
//! waveform each is given, so a TX host can be set up over a cable, left
//! alone and kept running by `ensure`, with no network.
//!
//! A receiver's link is held open and kept forwarding while the console runs,
//! so its level and losses are always known; `record` writes the stream to a
//! file. The ESPs run from RAM; tx-spi and rx-spi are built into this binary
//! (build.rs) and loaded through the STM.
//!
//! Frequencies use the offset-LO arrangement measured in bench/REPORT.md: the
//! RX LO sits at the chosen frequency and the TX LO 1 MHz away, with the TX
//! generating its waveform 1 MHz back, so its LO leakage and IQ image land
//! outside the receiver's +-100 kHz. The TX LO goes above, unless that would
//! put it outside the ISM band while the waveform is inside it; then below.
//!
//! The default, 2483 MHz, was the quietest place in the ISM band in a survey
//! on 2026-10-01 (Wi-Fi bursts elsewhere, Bluetooth advertising at 2480);
//! `survey` repeats that.

use std::collections::BTreeMap;
use std::fs::File;
use std::io::{BufRead, BufWriter, Read, Write};
use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result, bail, ensure};
use iqrx_host::*;

/// Console output also goes to the web view's transcript.
macro_rules! println {
    () => { $crate::web::say(String::new(), false) };
    ($($t:tt)*) => { $crate::web::say(format!($($t)*), false) };
}
macro_rules! eprintln {
    ($($t:tt)*) => { $crate::web::say(format!($($t)*), true) };
}

mod live;
mod web;

use live::{Live, RdMode};

#[cfg(not(any(target_os = "macos", windows)))]
const BY_ID: &str = "/dev/serial/by-id";
#[cfg(not(any(target_os = "macos", windows)))]
const LINK_PREFIX: &str = "usb-wcsng_eSpDR_STM32_link_";
const FS: f64 = 250_000.0;
/// The TX LO sits this far from the receive frequency; the waveform is
/// generated the same distance back, so it lands on the RX LO and the TX's
/// own LO leakage falls outside the receiver's passband.
const TX_OFFSET_HZ: i64 = 1_000_000;
/// DAC samples per microsecond (40 MS/s).
const DAC_PER_US: u32 = 40;
/// Where `web` and `--web` serve the live view unless told otherwise.
const DEFAULT_WEB: &str = "127.0.0.1:8080";
/// ISM band edges, with room for a +-100 kHz waveform.
const ISM: (f64, f64) = (2400.1, 2483.4);

static TX_SPI: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/tx-spi.bin"));
static RX_SPI: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/rx-spi.bin"));

const HELP: &str = "\
Commands take an optional board name first (`tx1 status`); without one they go
to the board chosen with `use`, or the only board attached here.

boards                         configured boards and STM links present
add <name> tx|rx <id>          name a board and give it a role (any unique
                               part of its STM ID, from `boards`)
remove <name>                  forget a board
use <name>                     send the following commands to <name>
ensure [<name>...]             load and configure each board (default all)
                               whose firmware is not running; leaves running
                               ones alone

Transmitter:
freq <MHz>                     where the waveform lands (= the RX frequency);
                               TX LO 1 MHz away (default 2483)
chirp [<kHz> [<PRI us> [<amp>]]]  linear chirp (defaults 200 kHz, 400 us, 511)
tone <offset kHz> [<amp>]      CW tone, offset from freq
tx on|off                      transmit the waveform, or turn the TX chain off
txpower <n>                    vendor power step: 60 default, 12 max, ~130 min
amp <0..511>                   waveform amplitude (fine level control, exact)
status                         the transmitter's state
load                           reload tx-spi and apply the settings

Receiver:
freq <MHz>                     receive frequency (RX LO)
gain <0..82>                   RX gain index, about 1 dB a step: 70-82 most
                               sensitive, 48 for a strong direct path (the
                               wired bench); turns agc off
agc on|off                     automatic gain (default on): keeps the 0.1%
                               peaks between -20 and -3 dBFS, never while
                               recording or surveying; off keeps its gain
filter <0..63>                 RX analog RC filter code (no effect in-band)
record <file> [<seconds>]      write I/Q to <file> (.cs16) and <file>.json
stop                           stop recording
status                         stream health and settings
survey [<from> <to> <step>] [<dwell s>]
                               sweep the receiver across MHz (default the ISM
                               band, 1 MHz steps), rank by interference
rd chirp [<kHz> [<PRI us>]]    live range-Doppler: our chirp (default 200 400)
rd passive [<batch us>]        live range-Doppler: any transmitter, the direct
                               path as reference (default 400 us batches)
rd off                         no range-Doppler processing
cpi <ms>                       range-Doppler CPI length (default 250)
load                           reload rx-spi and apply the settings

web [<addr>]                   serve the live view, with a console that runs
                               these commands (default 127.0.0.1:8080;
                               0.0.0.0:8080 to reach it from other machines)

help | quit";

/// Words that cannot name a board.
const RESERVED: [&str; 28] = [
    "help", "quit", "exit", "boards", "add", "remove", "use", "ensure", "freq", "chirp", "tone", "tx",
    "txpower", "amp", "status", "load", "gain", "filter", "record", "stop", "survey", "rx", "all", "?",
    "rd", "cpi", "web", "agc",
];

// ---- boards and their settings ---------------------------------------------

#[derive(Clone, Copy, PartialEq)]
enum Role {
    Tx,
    Rx,
}

impl Role {
    fn name(self) -> &'static str {
        match self {
            Role::Tx => "tx",
            Role::Rx => "rx",
        }
    }
}

#[derive(Clone)]
struct Board {
    name: String,
    role: Role,
    /// The STM's unique ID, or any unique part of it.
    id: String,
    /// Receive frequency, or where the TX waveform lands.
    freq_mhz: f64,
    gain: u32,
    /// The RX worker sets the gain itself (see `Agc`); `gain` is where it
    /// starts.
    agc: bool,
    filter: u32,
    txpower: u32,
    amp: u32,
    /// "chirp <kHz> <PRI us>" or "tone <offset kHz>".
    waveform: String,
    tx_on: bool,
    /// Live range-Doppler processing: "chirp <kHz> <PRI us>", "passive
    /// <batch us>" or "off".
    rd: String,
    cpi_ms: u32,
}

impl Board {
    fn new(name: &str, role: Role, id: &str) -> Self {
        Self {
            name: name.into(),
            role,
            id: id.into(),
            freq_mhz: 2483.0,
            gain: 48,
            agc: true,
            filter: 63,
            txpower: 60,
            amp: 511,
            waveform: "chirp 200 400".into(),
            tx_on: true,
            rd: "chirp 200 400".into(),
            cpi_ms: 250,
        }
    }

    /// The board's STM link, if attached.
    fn path(&self) -> Result<String> {
        resolve(&self.id).with_context(|| format!("{} not attached", self.name))
    }

    fn rx_lo_hz(&self) -> i64 {
        (self.freq_mhz * 1e6).round() as i64
    }

    fn tx_lo_mhz(&self) -> i64 {
        let step = TX_OFFSET_HZ / 1_000_000;
        let above = self.freq_mhz.floor() as i64 + step;
        let in_ism = |f: f64| (ISM.0..=ISM.1).contains(&f);
        if in_ism(self.freq_mhz) && !in_ism(above as f64) { self.freq_mhz.ceil() as i64 - step } else { above }
    }

    /// The waveform's centre relative to the TX LO, so that it lands on freq.
    fn tx_centre_hz(&self) -> i64 {
        self.rx_lo_hz() - self.tx_lo_mhz() * 1_000_000
    }

    /// The commands that bring a tx-spi transmitter to these settings.
    fn tx_commands(&self) -> Result<Vec<String>> {
        let mut lines = vec![format!("freq {}", self.tx_lo_mhz()), format!("power {}", self.txpower)];
        let words: Vec<&str> = self.waveform.split_whitespace().collect();
        lines.push(match words.as_slice() {
            ["chirp", khz, pri] => {
                let period = pri.parse::<u32>()? * DAC_PER_US;
                let bw = (khz.parse::<f64>()? * 1e3).round() as i64;
                format!("chirp {period} {bw} {} {}", self.amp, self.tx_centre_hz())
            }
            ["tone", khz] => {
                let off = (khz.parse::<f64>()? * 1e3).round() as i64;
                format!("tone {} {}", self.tx_centre_hz() + off, self.amp)
            }
            _ => bail!("bad stored waveform `{}`", self.waveform),
        });
        if !self.tx_on {
            lines.push("off".into());
        }
        Ok(lines)
    }

    /// Every receiver setting in one command line: the STM holds a single
    /// pending line for the ESP, so separate lines would overwrite each other.
    fn rx_line(&self) -> String {
        format!("lo {}\ngain {}\nfilter {}", self.rx_lo_hz(), self.gain, self.filter)
    }

    fn describe(&self) -> String {
        match self.role {
            Role::Tx => format!(
                "{} at {} MHz (TX LO {} MHz), amp {}, txpower {}, {}",
                self.waveform,
                self.freq_mhz,
                self.tx_lo_mhz(),
                self.amp,
                self.txpower,
                if self.tx_on { "on" } else { "OFF" }
            ),
            Role::Rx => format!(
                "{} MHz, gain {}{}, filter {}; range-Doppler {}{}",
                self.freq_mhz,
                self.gain,
                if self.agc { " (agc)" } else { "" },
                self.filter,
                self.rd,
                if self.rd == "off" { String::new() } else { format!(", {} ms CPI", self.cpi_ms) }
            ),
        }
    }
}

fn config_path() -> Result<PathBuf> {
    if let Some(path) = std::env::var_os("RADARHOST_CONFIG") {
        return Ok(path.into());
    }
    #[cfg(windows)]
    {
        if let Some(appdata) = std::env::var_os("APPDATA") {
            return Ok(PathBuf::from(appdata).join("radarhost/boards"));
        }
        let home = std::env::var_os("USERPROFILE")
            .context("set APPDATA, USERPROFILE or RADARHOST_CONFIG to locate board settings")?;
        Ok(PathBuf::from(home).join(".config/radarhost/boards"))
    }
    #[cfg(not(windows))]
    {
        let home = std::env::var_os("HOME").unwrap_or_else(|| ".".into());
        Ok(PathBuf::from(home).join(".config/radarhost/boards"))
    }
}

/// The boards configured on this machine, kept as `[name]` sections of
/// `key = value` lines.
struct Config {
    boards: Vec<Board>,
}

impl Config {
    fn load() -> Result<Self> {
        let mut boards: Vec<Board> = Vec::new();
        let path = config_path()?;
        let Ok(text) = std::fs::read_to_string(&path) else { return Ok(Self { boards }) };
        for (n, line) in text.lines().enumerate() {
            let line = line.trim();
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            if let Some(name) = line.strip_prefix('[').and_then(|l| l.strip_suffix(']')) {
                boards.push(Board::new(name.trim(), Role::Rx, ""));
                continue;
            }
            let (Some((k, v)), Some(b)) = (line.split_once('='), boards.last_mut()) else {
                bail!("{}:{}: expected `[name]` or `key = value`", path.display(), n + 1);
            };
            let v = v.trim().to_string();
            match k.trim() {
                "role" => {
                    b.role = match v.as_str() {
                        "tx" => Role::Tx,
                        "rx" => Role::Rx,
                        _ => bail!("{}:{}: role is tx or rx", path.display(), n + 1),
                    }
                }
                "id" => b.id = v,
                "freq_mhz" => b.freq_mhz = v.parse().unwrap_or(b.freq_mhz),
                "gain" => b.gain = v.parse().unwrap_or(b.gain),
                "agc" => b.agc = v == "true",
                "filter" => b.filter = v.parse().unwrap_or(b.filter),
                "txpower" => b.txpower = v.parse().unwrap_or(b.txpower),
                "amp" => b.amp = v.parse().unwrap_or(b.amp),
                "waveform" => b.waveform = v,
                "tx_on" => b.tx_on = v == "true",
                "rd" => b.rd = v,
                "cpi_ms" => b.cpi_ms = v.parse().unwrap_or(b.cpi_ms),
                _ => {}
            }
        }
        Ok(Self { boards })
    }

    fn save(&self) -> Result<()> {
        let mut text = String::new();
        for b in &self.boards {
            text += &format!("[{}]\nrole = {}\nid = {}\nfreq_mhz = {}\n", b.name, b.role.name(), b.id, b.freq_mhz);
            text += &match b.role {
                Role::Tx => format!(
                    "waveform = {}\namp = {}\ntxpower = {}\ntx_on = {}\n",
                    b.waveform, b.amp, b.txpower, b.tx_on
                ),
                Role::Rx => format!(
                    "gain = {}\nagc = {}\nfilter = {}\nrd = {}\ncpi_ms = {}\n",
                    b.gain, b.agc, b.filter, b.rd, b.cpi_ms
                ),
            };
            text += "\n";
        }
        let path = config_path()?;
        std::fs::create_dir_all(path.parent().unwrap())?;
        // Write and rename, so `ensure` never reads half a file.
        let partial = path.with_extension("partial");
        std::fs::write(&partial, text)?;
        std::fs::rename(&partial, &path)?;
        Ok(())
    }

    fn get(&self, name: &str) -> Option<&Board> {
        self.boards.iter().find(|b| b.name == name)
    }

    fn get_mut(&mut self, name: &str) -> &mut Board {
        self.boards.iter_mut().find(|b| b.name == name).expect("board checked by the caller")
    }
}

/// STM links present: (ID, path).
#[cfg(not(any(target_os = "macos", windows)))]
fn links() -> Vec<(String, String)> {
    let mut found = Vec::new();
    if let Ok(dir) = std::fs::read_dir(BY_ID) {
        for entry in dir.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if let Some(rest) = name.strip_prefix(LINK_PREFIX) {
                let id = rest.trim_end_matches("-if00").to_string();
                found.push((id, format!("{BY_ID}/{name}")));
            }
        }
    }
    found.sort();
    found
}

// Windows may report a friendly name as the product; VID/PID and serial
// identify the board independently of that label and of its COM number.
#[cfg(any(windows, test))]
fn windows_link(port: serialport::SerialPortInfo) -> Option<(String, String)> {
    let serialport::SerialPortType::UsbPort(usb) = port.port_type else { return None };
    if (usb.vid, usb.pid) != (0x1209, 0x0001) {
        return None;
    }
    let id = usb.serial_number.filter(|id| !id.is_empty())?;
    Some((id.to_ascii_lowercase(), port.port_name))
}

/// macOS exposes both dial-in and callout ports; use only the callout device.
/// Match the STM firmware's USB identity, never the ESP's CP2102 adapter.
#[cfg(target_os = "macos")]
fn macos_link(port: serialport::SerialPortInfo) -> Option<(String, String)> {
    let serialport::SerialPortType::UsbPort(usb) = port.port_type else { return None };
    if !port.port_name.starts_with("/dev/cu.")
        || (usb.vid, usb.pid) != (0x1209, 0x0001)
        || usb.product.as_deref() != Some("eSpDR STM32 link")
    {
        return None;
    }
    let id = usb.serial_number.filter(|id| !id.is_empty())?;
    Some((id, port.port_name))
}

#[cfg(any(target_os = "macos", windows))]
fn links() -> Vec<(String, String)> {
    match serialport::available_ports() {
        Ok(ports) => {
            #[cfg(target_os = "macos")]
            let select = macos_link;
            #[cfg(windows)]
            let select = windows_link;
            let mut found: Vec<_> = ports.into_iter().filter_map(select).collect();
            found.sort();
            found
        }
        Err(error) => {
            eprintln!("Cannot enumerate serial ports: {error}");
            Vec::new()
        }
    }
}

#[cfg(all(test, target_os = "macos"))]
mod discovery_tests {
    use super::macos_link;
    use serialport::{SerialPortInfo, SerialPortType, UsbPortInfo};

    fn stm(path: &str) -> SerialPortInfo {
        SerialPortInfo {
            port_name: path.into(),
            port_type: SerialPortType::UsbPort(UsbPortInfo {
                vid: 0x1209,
                pid: 0x0001,
                serial_number: Some("18002d".into()),
                manufacturer: Some("wcsng".into()),
                product: Some("eSpDR STM32 link".into()),
            }),
        }
    }

    #[test]
    fn retains_board_identity_when_macos_port_changes() {
        for path in ["/dev/cu.usbmodem101", "/dev/cu.usbmodem202"] {
            assert_eq!(macos_link(stm(path)), Some(("18002d".into(), path.into())));
        }
        assert!(macos_link(stm("/dev/tty.usbmodem101")).is_none());
    }

    #[test]
    fn rejects_other_devices_and_missing_identity() {
        let mut port = stm("/dev/cu.usbmodem101");
        port.port_type = SerialPortType::BluetoothPort;
        assert!(macos_link(port).is_none());
        for field in ["vid", "pid", "product", "serial", "empty_serial"] {
            let mut port = stm("/dev/cu.usbmodem101");
            let SerialPortType::UsbPort(ref mut usb) = port.port_type else { unreachable!() };
            match field {
                "vid" => usb.vid = 0x10c4,
                "pid" => usb.pid = 0xea60,
                "product" => usb.product = Some("Other USB device".into()),
                "serial" => usb.serial_number = None,
                _ => usb.serial_number = Some(String::new()),
            }
            assert!(macos_link(port).is_none(), "{field}");
        }
    }
}

/// The STM link whose ID contains `id`: (full ID, path).
fn find_link(id: &str) -> Result<(String, String)> {
    ensure!(!id.is_empty(), "no STM ID given (see `boards`)");
    let matches: Vec<_> = links().into_iter().filter(|(b, _)| b.contains(id)).collect();
    match matches.as_slice() {
        [link] => Ok(link.clone()),
        [] => bail!("no STM link matching {id} (see `boards`)"),
        _ => bail!("{id} matches more than one board"),
    }
}

fn resolve(id: &str) -> Result<String> {
    Ok(find_link(id)?.1)
}

/// Opens a board's STM link. The port is opened exclusively, so a board in
/// use by another radarhost (a console, or `ensure`) is refused, not shared.
fn open_board(board: &Board) -> Result<Port> {
    open_stm(&board.path()?).with_context(|| format!("{} is in use or unavailable", board.name))
}

/// Loads `image` through an open STM link.
fn load_firmware(port: &mut dyn serialport::SerialPort, role: Role) -> Result<String> {
    let (image, name) = match role {
        Role::Tx => (TX_SPI, "tx-spi"),
        Role::Rx => (RX_SPI, "rx-spi"),
    };
    ensure!(!image.is_empty(), "this radarhost was built without {name} (build firmware/, then radarhost)");
    load_image(port, image).with_context(|| format!("loading {name}"))
}

/// Sends a board's settings to its transmitter, one command at a time.
/// Returns the last reply.
fn apply_tx(port: &mut dyn serialport::SerialPort, board: &Board) -> Result<String> {
    let mut reply = String::new();
    for line in board.tx_commands()? {
        reply = tx_command(port, &line)?;
        ensure!(!reply.starts_with("err"), "tx {}: {reply}", board.name);
    }
    Ok(reply)
}

/// Is tx-spi running behind this link? Its `status` answers `ok ...`; the
/// loader, or an ESP that never armed an exchange, does not.
fn tx_running(port: &mut dyn serialport::SerialPort) -> bool {
    tx_command(port, "status").is_ok_and(|r| r.starts_with("ok"))
}

/// Watches a receiver link for up to `wait`, forwarding: Some(the latest
/// status words, if any) once I/Q arrives, None if nothing streams. With
/// `line`, sends that command line once a second meanwhile, and with `want`
/// (LO Hz, gain) waits until the status reports it.
fn rx_watch(port: &mut dyn serialport::SerialPort, wait: Duration, line: Option<&str>, want: Option<(i64, u32)>) -> Result<Option<Vec<u32>>> {
    port.set_timeout(Duration::from_millis(50))?;
    port.write_all(b"f")?;
    let mut parser = FrameParser::default();
    let mut chunk = vec![0u8; 1 << 15];
    let (mut iq, mut status) = (false, None::<Vec<u32>>);
    let start = Instant::now();
    let mut sent = None::<Instant>;
    while start.elapsed() < wait {
        if let Some(line) = line
            && sent.is_none_or(|t| t.elapsed() >= Duration::from_secs(1))
        {
            command_line(port, line)?;
            sent = Some(Instant::now());
        }
        let n = match port.read(&mut chunk) {
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::TimedOut => 0,
            Err(e) => return Err(e.into()),
        };
        parser.push(&chunk[..n], |frame| {
            if frame.kind == KIND_STATUS {
                status = Some(status_words(&frame.payload));
            } else {
                iq = true;
            }
        });
        let settled = match (want, &status) {
            (None, _) => true,
            (Some((lo, gain)), Some(s)) => s.len() > 5 && (s[0] as i64 - lo).abs() < 1000 && s[5] == gain,
            (Some(_), None) => false,
        };
        if iq && settled {
            port.write_all(b"x")?;
            return Ok(Some(status.unwrap_or_default()));
        }
    }
    port.write_all(b"x")?;
    Ok(None)
}

/// Brings one board to a running, configured state, leaving it alone if its
/// firmware already runs. Returns what it did. A board whose link another
/// radarhost holds is someone's session: skipped, not an error.
fn ensure_board(board: &Board) -> Result<String> {
    let mut port = match open_board(board) {
        Ok(port) => port,
        Err(e) => return Ok(format!("skipped: {e:#}")),
    };
    match board.role {
        Role::Tx => {
            if tx_running(&mut *port) {
                return Ok("running".into());
            }
            load_firmware(&mut *port, Role::Tx)?;
            // tx-spi needs a moment before it arms its first exchange.
            thread::sleep(Duration::from_millis(300));
            apply_tx(&mut *port, board)?;
            Ok(format!("loaded tx-spi: {}", board.describe()))
        }
        Role::Rx => {
            if rx_watch(&mut *port, Duration::from_millis(2000), None, None)?.is_some() {
                return Ok("running".into());
            }
            drop(port);
            let mut port = open_board(board)?;
            load_firmware(&mut *port, Role::Rx)?;
            let line = board.rx_line();
            rx_watch(&mut *port, Duration::from_secs(5), Some(&line), Some((board.rx_lo_hz(), board.gain)))?
                .context("rx-spi loaded, but the receiver did not confirm its settings")?;
            Ok(format!("loaded rx-spi: {}", board.describe()))
        }
    }
}

// ---- receiver worker -------------------------------------------------------

enum RxCmd {
    Line(String),
    Record { path: PathBuf, seconds: Option<f64>, meta: String },
    Stop,
    Capture { seconds: f64, reply: Sender<Vec<[i16; 2]>> },
    Release(Sender<()>),
    Reopen(String, Sender<Result<()>>),
    /// Also send every block of samples here (the live view's processor),
    /// and tell that view when the gain changes under it.
    Tap(Sender<Vec<[i16; 2]>>, Arc<Live>),
    /// Automatic gain on or off.
    Agc(bool),
    /// Hold the automatic gain where it is (a survey), or let it go on.
    AgcHold(bool),
}

/// Automatic gain in the receiver worker. Each half second of samples it
/// takes the level that 0.1% of them reach (the larger of |I| and |Q|) and,
/// outside -20..-3 dBFS, steps the gain to bring it to -10 (the gain table
/// runs about 1 dB a step, bench/REPORT.md). The 0.1% level rather than the
/// peak lets an occasional burst clip rather than cost the whole band its
/// sensitivity. It never acts while a recording or capture runs, or held.
struct Agc {
    on: bool,
    held: bool,
    /// The gain index in force, once known (from our own `gain` lines, else
    /// the receiver's status).
    gain: Option<u32>,
    /// Samples per 1 dB amplitude bin below full scale.
    histogram: [u32; AGC_BINS],
    samples: usize,
    /// Samples still to pass after a change before measuring.
    settle: usize,
}

const AGC_BINS: usize = 100;
const AGC_WINDOW: usize = (FS * 0.5) as usize;
const AGC_SETTLE: usize = (FS * 0.15) as usize;
const AGC_TARGET_DBFS: f64 = -10.0;
const AGC_BAND_DBFS: (f64, f64) = (-20.0, -3.0);
const AGC_MAX_GAIN: u32 = 82;

impl Agc {
    fn restart(&mut self) {
        self.histogram = [0; AGC_BINS];
        self.samples = 0;
        self.settle = AGC_SETTLE;
    }

    fn push(&mut self, pairs: &[[i16; 2]]) {
        for &[i, q] in pairs {
            if self.settle > 0 {
                self.settle -= 1;
                continue;
            }
            let m = i.unsigned_abs().max(q.unsigned_abs()).max(1) as f32;
            let below = (-20.0 * (m / 32768.0).log10()).max(0.0) as usize;
            self.histogram[below.min(AGC_BINS - 1)] += 1;
            self.samples += 1;
        }
    }

    /// After a full window, the gain to change to, if any.
    fn decide(&mut self) -> Option<u32> {
        if self.samples < AGC_WINDOW {
            return None;
        }
        let gain = self.gain?;
        let (mut seen, mut level) = (0usize, -(AGC_BINS as f64));
        for (b, &n) in self.histogram.iter().enumerate() {
            seen += n as usize;
            if seen * 1000 > self.samples {
                level = -(b as f64);
                break;
            }
        }
        self.restart();
        if (AGC_BAND_DBFS.0..=AGC_BAND_DBFS.1).contains(&level) {
            return None;
        }
        let step = (AGC_TARGET_DBFS - level).round().clamp(-15.0, 10.0) as i64;
        let next = (gain as i64 + step).clamp(0, AGC_MAX_GAIN as i64) as u32;
        (next != gain).then_some(next)
    }
}

/// The gain index in a command line sent to the receiver, if it sets one.
fn gain_in(line: &str) -> Option<u32> {
    line.lines().find_map(|l| l.trim().strip_prefix("gain ")).and_then(|g| g.trim().parse().ok())
}

#[derive(Default)]
struct RxStats {
    connected: bool,
    status: Vec<u32>,
    rate: f64,
    level_dbfs: f64,
    peak_dbfs: f64,
    lost_frames: u64,
    resyncs: u64,
    recording: Option<(PathBuf, u64)>,
    /// The gain the automatic gain has set, while it is on.
    agc_gain: Option<u32>,
}

struct Recording {
    path: PathBuf,
    out: BufWriter<File>,
    until: Option<Instant>,
    samples: u64,
    lost_at_start: u64,
    meta: String,
    started: f64,
    wire_versions: [bool; 2],
    indexed_discontinuities: u64,
}

fn rx_worker(path: Option<String>, commands: Receiver<RxCmd>, stats: Arc<Mutex<RxStats>>) {
    let mut port: Option<Port> = None;
    let mut tap: Option<(Sender<Vec<[i16; 2]>>, Arc<Live>)> = None;
    let mut agc = Agc { on: false, held: false, gain: None, histogram: [0; AGC_BINS], samples: 0, settle: AGC_SETTLE };
    let open = |path: &str| -> Result<Port> {
        let mut p = open_stm(path)?;
        p.set_timeout(Duration::from_millis(50))?;
        p.write_all(b"f")?;
        Ok(p)
    };
    if let Some(p) = path.as_deref() {
        match open(p) {
            Ok(p) => port = Some(p),
            Err(e) => eprintln!("rx: {e:#}"),
        }
    }
    let mut parser = FrameParser::default();
    let mut expected: Option<u32> = None;
    let mut recording: Option<Recording> = None;
    let mut capture: Option<(Instant, Vec<[i16; 2]>, Sender<Vec<[i16; 2]>>)> = None;
    let mut second = (Instant::now(), 0u64, 0f64, 0i32);
    // Frames queued while the STM was not forwarding arrive first, with
    // gaps that are not losses: ignore the first half second of a link.
    let mut opened = Instant::now();
    let mut chunk = vec![0u8; 1 << 15];
    loop {
        while let Ok(cmd) = commands.try_recv() {
            match cmd {
                RxCmd::Line(line) => {
                    if let Some(p) = port.as_mut() {
                        let _ = command_line(&mut **p, &line);
                    }
                    if let Some(g) = gain_in(&line) {
                        agc.gain = Some(g);
                    }
                    agc.restart();
                }
                RxCmd::Agc(on) => {
                    agc.on = on;
                    agc.restart();
                    stats.lock().unwrap().agc_gain = if on { agc.gain } else { None };
                }
                RxCmd::AgcHold(held) => {
                    agc.held = held;
                    agc.restart();
                }
                RxCmd::Record { path, seconds, meta } => {
                    finish(&mut recording, &stats);
                    match File::create(&path) {
                        Ok(f) => {
                            let lost = stats.lock().unwrap().lost_frames;
                            let started = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs_f64();
                            recording = Some(Recording {
                                path,
                                out: BufWriter::new(f),
                                until: seconds.map(|s| Instant::now() + Duration::from_secs_f64(s)),
                                samples: 0,
                                lost_at_start: lost,
                                meta,
                                started,
                                wire_versions: [false; 2],
                                indexed_discontinuities: 0,
                            });
                        }
                        Err(e) => eprintln!("record: {e}"),
                    }
                }
                RxCmd::Stop => finish(&mut recording, &stats),
                RxCmd::Capture { seconds, reply } => {
                    capture = Some((Instant::now() + Duration::from_secs_f64(seconds), Vec::new(), reply));
                }
                RxCmd::Release(ack) => {
                    finish(&mut recording, &stats);
                    if let Some(mut p) = port.take() {
                        let _ = p.write_all(b"x");
                    }
                    stats.lock().unwrap().connected = false;
                    let _ = ack.send(());
                }
                RxCmd::Tap(sender, live) => tap = Some((sender, live)),
                RxCmd::Reopen(path, ack) => {
                    let result = open(&path).map(|p| port = Some(p));
                    opened = Instant::now();
                    parser = FrameParser::default();
                    expected = None;
                    let _ = ack.send(result);
                }
            }
        }
        let Some(p) = port.as_mut() else {
            stats.lock().unwrap().connected = false;
            thread::sleep(Duration::from_millis(50));
            continue;
        };
        let n = match p.read(&mut chunk) {
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::TimedOut => 0,
            Err(e) => {
                eprintln!("rx: link lost: {e}");
                port = None;
                continue;
            }
        };
        let mut lost_now = 0;
        let settling = opened.elapsed() < Duration::from_millis(500);
        parser.push(&chunk[..n], |frame| {
            if frame.kind == KIND_STATUS {
                stats.lock().unwrap().status = status_words(&frame.payload);
                return;
            }
            if ![KIND_IQ, KIND_IQ12].contains(&frame.kind) {
                return;
            }
            if let Some(e) = expected
                && frame.seq != e
                && !settling
            {
                lost_now += frame.seq.wrapping_sub(e) as u64;
            }
            expected = Some(frame.seq.wrapping_add(1));
            let pairs = match frame.samples() {
                Ok(pairs) => pairs,
                Err(e) => {
                    eprintln!("rx: rejected IQ frame {}: {e}", frame.seq);
                    lost_now += 1;
                    return;
                }
            };
            if let Some((t, _)) = &tap {
                let _ = t.send(pairs.clone());
            }
            if agc.on && !agc.held && recording.is_none() && capture.is_none() {
                agc.push(&pairs);
            }
            for &[i, q] in &pairs {
                let e = i as f64 * i as f64 + q as f64 * q as f64;
                second.2 += e;
                second.3 = second.3.max(i.unsigned_abs().max(q.unsigned_abs()) as i32);
            }
            second.1 += pairs.len() as u64;
            if let Some(r) = recording.as_mut() {
                r.wire_versions[(frame.version - 1) as usize] = true;
                if frame.version == 2 && u32::from_le_bytes(frame.payload[4..8].try_into().unwrap()) != 0 {
                    r.indexed_discontinuities += 1;
                }
                let mut bytes = Vec::with_capacity(pairs.len() * 4);
                for [i, q] in &pairs {
                    bytes.extend_from_slice(&i.to_le_bytes());
                    bytes.extend_from_slice(&q.to_le_bytes());
                }
                let _ = r.out.write_all(&bytes);
                r.samples += pairs.len() as u64;
            }
            if let Some((_, buf, _)) = capture.as_mut() {
                buf.extend_from_slice(&pairs);
            }
        });
        {
            let mut s = stats.lock().unwrap();
            s.connected = true;
            s.lost_frames += lost_now;
            s.resyncs = parser.resyncs;
            s.recording = recording.as_ref().map(|r| (r.path.clone(), r.samples));
            if second.0.elapsed() >= Duration::from_secs(1) {
                let secs = second.0.elapsed().as_secs_f64();
                s.rate = second.1 as f64 / secs;
                s.level_dbfs = 10.0 * (second.2 / second.1.max(1) as f64 / 32768f64.powi(2)).max(1e-12).log10();
                s.peak_dbfs = 20.0 * (second.3.max(1) as f64 / 32768.0).log10();
                second = (Instant::now(), 0, 0.0, 0);
            }
        }
        if agc.on && agc.gain.is_none() {
            let s = stats.lock().unwrap();
            agc.gain = STATUS_NAMES.iter().position(|n| *n == "gain").and_then(|i| s.status.get(i)).copied();
        }
        if let (true, Some(gain), Some(p)) = (agc.on, agc.decide(), port.as_mut()) {
            if command_line(&mut **p, &format!("gain {gain}")).is_ok() {
                agc.gain = Some(gain);
                stats.lock().unwrap().agc_gain = Some(gain);
                if let Some((_, live)) = &tap {
                    live.retune();
                }
            }
        }
        if recording.as_ref().and_then(|r| r.until).is_some_and(|t| Instant::now() >= t) {
            finish(&mut recording, &stats);
        }
        if capture.as_ref().is_some_and(|(t, _, _)| Instant::now() >= *t) {
            let (_, buf, reply) = capture.take().unwrap();
            let _ = reply.send(buf);
        }
    }
}

fn finish(recording: &mut Option<Recording>, stats: &Arc<Mutex<RxStats>>) {
    let Some(mut r) = recording.take() else { return };
    let _ = r.out.flush();
    let lost = stats.lock().unwrap().lost_frames - r.lost_at_start;
    let sidecar = r.path.with_extension(
        r.path.extension().map(|e| format!("{}.json", e.to_string_lossy())).unwrap_or_else(|| "json".into()),
    );
    let status = stats.lock().unwrap().status.clone();
    let device: BTreeMap<_, _> = STATUS_NAMES.iter().zip(&status).collect();
    let device = device.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join(" ");
    let wire_versions = r.wire_versions.iter().enumerate()
        .filter_map(|(i, seen)| seen.then_some((i + 1).to_string()))
        .collect::<Vec<_>>().join(", ");
    let json = format!(
        "{{\n  \"format\": \"cs16: interleaved little-endian i16 I, Q\",\n  \"convention\": \"ESP LO-minus-RF: conjugate for RF-above-LO positive\",\n  \"sample_rate_hz\": {FS},\n  \"samples\": {},\n  \"wire_versions\": [{wire_versions}],\n  \"indexed_discontinuities\": {},\n  \"sample_coordinates_preserved\": false,\n  \"sample_coordinate_note\": \"cs16 contains samples only; indexed metadata is stripped and sample gaps are not filled\",\n  \"frames_lost\": {lost},\n  \"start_unix_s\": {:.3},\n{},\n  \"rx_device_status\": \"{device}\"\n}}\n",
        r.samples, r.indexed_discontinuities, r.started, r.meta
    );
    let _ = std::fs::write(&sidecar, json);
    println!(
        "\nrecorded {} samples ({:.2} s) to {}{}",
        r.samples,
        r.samples as f64 / FS,
        r.path.display(),
        if lost > 0 { format!(", {lost} FRAMES LOST") } else { String::new() }
    );
    stats.lock().unwrap().recording = None;
}

// ---- console ---------------------------------------------------------------

/// Marks a survey finished in the live view when the sweep ends, by error
/// or not.
struct SurveyGuard(Option<Arc<Live>>);

impl Drop for SurveyGuard {
    fn drop(&mut self) {
        if let Some(live) = &self.0 {
            let mut s = live.state.lock().unwrap();
            s.survey.running = false;
            s.survey.finished_unix = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs_f64();
            s.generation += 1;
        }
    }
}

/// A receiver's stream, held open by its worker thread.
struct RxLink {
    commands: Sender<RxCmd>,
    stats: Arc<Mutex<RxStats>>,
    started: Instant,
    /// The live view's processing, while the web view is on.
    live: Option<Arc<Live>>,
}

struct Console {
    config: Config,
    /// The board chosen with `use`.
    current: Option<String>,
    txs: BTreeMap<String, Port>,
    rxs: BTreeMap<String, RxLink>,
    /// What the web view shows, while it is on.
    web: Option<web::Boards>,
    /// Where the web view's commands go: the console's own queue.
    web_commands: Option<Sender<Input>>,
}

/// A line for the console, from the keyboard or the web view.
enum Input {
    Keyboard(String),
    Web(String),
    /// The keyboard has gone (end of input).
    Closed,
}

/// Saves one board's settings into the file as it is now, so that two
/// radarhosts on one machine, driving different boards, keep each other's.
fn store(board: &Board) -> Result<()> {
    let mut config = Config::load()?;
    match config.boards.iter_mut().find(|b| b.name == board.name) {
        Some(b) => *b = board.clone(),
        None => config.boards.push(board.clone()),
    }
    config.save()
}

fn check_freq(f: f64) -> Result<()> {
    ensure!((2400.0..=2499.0).contains(&f), "the boards tune 2400..2500 MHz (TX LO = freq + 1)");
    if !(ISM.0..=ISM.1).contains(&f) {
        println!("note: {f} MHz is outside the 2400-2483.5 MHz ISM band; fine on a wired bench only");
    }
    Ok(())
}

impl Console {
    fn board(&self, name: &str) -> Board {
        self.config.get(name).expect("board checked by the caller").clone()
    }

    /// The board a command goes to when none is named: the one chosen with
    /// `use`, else the only one attached, else the only one configured.
    fn default_board(&self) -> Result<String> {
        if let Some(c) = &self.current {
            return Ok(c.clone());
        }
        let attached: Vec<_> = self.config.boards.iter().filter(|b| b.path().is_ok()).collect();
        if let [b] = attached.as_slice() {
            return Ok(b.name.clone());
        }
        match self.config.boards.as_slice() {
            [b] => Ok(b.name.clone()),
            [] => bail!("no boards configured: see `boards`, then `add <name> tx|rx <id>`"),
            all => bail!(
                "which board? {} (name it first, or `use <name>`)",
                all.iter().map(|b| b.name.as_str()).collect::<Vec<_>>().join(", ")
            ),
        }
    }

    // -- transmitters

    fn tx_port(&mut self, name: &str) -> Result<&mut Port> {
        if !self.txs.contains_key(name) {
            let port = open_board(&self.board(name))?;
            self.txs.insert(name.into(), port);
        }
        Ok(self.txs.get_mut(name).unwrap())
    }

    /// Brings a transmitter to its stored settings. A failed exchange drops
    /// the link, so the next command opens it afresh.
    fn apply_tx(&mut self, name: &str) -> Result<String> {
        let board = self.board(name);
        let result = apply_tx(&mut **self.tx_port(name)?, &board);
        if result.is_err() {
            self.txs.remove(name);
        }
        result
    }

    fn run_tx(&mut self, name: &str, words: &[&str]) -> Result<()> {
        let verb = words[0];
        let arg = |n: usize| words.get(n).copied();
        let num = |n: usize| -> Result<f64> {
            arg(n).context("missing argument")?.parse::<f64>().context("not a number")
        };
        let b = self.config.get_mut(name);
        match verb {
            "freq" => {
                let f = num(1)?;
                check_freq(f)?;
                b.freq_mhz = f;
            }
            "chirp" => {
                let khz = if arg(1).is_some() { num(1)? } else { 200.0 };
                let pri = if arg(2).is_some() { num(2)? as u32 } else { 400 };
                if arg(3).is_some() {
                    b.amp = num(3)? as u32;
                }
                ensure!(pri * DAC_PER_US <= 16383, "PRI at most 409 us (the DAC buffer)");
                ensure!(khz <= 200.0, "the receiver passes +-100 kHz");
                if pri % 4 != 0 {
                    println!("note: a PRI that is a multiple of 4 us is a whole number of RX samples");
                }
                b.waveform = format!("chirp {khz} {pri}");
                b.tx_on = true;
            }
            "tone" => {
                if arg(2).is_some() {
                    b.amp = num(2)? as u32;
                }
                b.waveform = format!("tone {}", num(1)?);
                b.tx_on = true;
            }
            "tx" => {
                b.tx_on = match arg(1) {
                    Some("on") => true,
                    Some("off") => false,
                    _ => bail!("tx on|off"),
                };
            }
            "txpower" => b.txpower = num(1)? as u32,
            "amp" => {
                let a = num(1)? as u32;
                ensure!(a <= 511, "amplitude 0..511");
                b.amp = a;
            }
            "status" => {
                let board = self.board(name);
                // Anything but `ok ...` is not tx-spi: the loader, after a reset.
                match tx_command(&mut **self.tx_port(name)?, "status") {
                    Ok(r) if r.starts_with("ok") => println!("{name}: {r}\n{name}: {}", board.describe()),
                    _ => {
                        self.txs.remove(name);
                        println!("{name}: tx-spi not running (`load` or `ensure` starts it)\n{name}: stored: {}", board.describe());
                    }
                }
                return Ok(());
            }
            "load" => {
                self.txs.remove(name);
                let mut port = open_board(&self.board(name))?;
                println!("{name}: {}", load_firmware(&mut *port, Role::Tx)?);
                // tx-spi needs a moment before it arms its first exchange.
                thread::sleep(Duration::from_millis(300));
                self.txs.insert(name.into(), port);
            }
            "gain" | "agc" | "filter" | "record" | "stop" | "survey" | "rd" | "cpi" => {
                bail!("{name} is a transmitter; `{verb}` is for a receiver")
            }
            _ => bail!("unknown command `{verb}` (try `help`)"),
        }
        let reply = self.apply_tx(name)?;
        println!("{name}: {reply}\n{name}: {}", self.board(name).describe());
        Ok(())
    }

    // -- receivers

    /// The receiver's stream, started on first use.
    fn rx(&mut self, name: &str) -> &RxLink {
        if !self.rxs.contains_key(name) {
            let path = match self.board(name).path() {
                Ok(p) => Some(p),
                Err(e) => {
                    println!("{e:#}");
                    None
                }
            };
            let (commands, receiver) = mpsc::channel();
            let stats = Arc::new(Mutex::new(RxStats::default()));
            {
                let stats = stats.clone();
                thread::spawn(move || rx_worker(path, receiver, stats));
            }
            let _ = commands.send(RxCmd::Agc(self.board(name).agc));
            self.rxs.insert(name.into(), RxLink { commands, stats, started: Instant::now(), live: None });
            if self.web.is_some() {
                self.start_live(name);
            }
            // Let the stream start.
            thread::sleep(Duration::from_millis(400));
        }
        &self.rxs[name]
    }

    /// Starts a receiver's live processing, fed by its worker.
    fn start_live(&mut self, name: &str) {
        let board = self.board(name);
        let Some(link) = self.rxs.get_mut(name) else { return };
        if link.live.is_some() {
            return;
        }
        let live = Live::new(RdMode::parse(&board.rd), board.cpi_ms);
        let (tap, samples) = mpsc::channel();
        {
            let live = live.clone();
            thread::spawn(move || live::processor(live, samples));
        }
        let _ = link.commands.send(RxCmd::Tap(tap, live.clone()));
        link.live = Some(live);
    }

    fn live(&self, name: &str) -> Option<Arc<Live>> {
        self.rxs.get(name).and_then(|l| l.live.clone())
    }

    fn rx_send(&mut self, name: &str, cmd: RxCmd) -> Result<()> {
        let retunes = matches!(cmd, RxCmd::Line(_));
        self.rx(name).commands.send(cmd).context("receiver worker gone")?;
        if retunes && let Some(live) = self.live(name) {
            live.retune();
        }
        Ok(())
    }

    /// Starts the web view at `addr`, with live processing for every
    /// receiver here.
    fn start_web(&mut self, addr: &str) -> Result<()> {
        ensure!(self.web.is_none(), "the web view is already on");
        let boards: web::Boards = Arc::new(Mutex::new(Vec::new()));
        // The web view's commands join the console's queue.
        let (commands, received) = mpsc::channel::<String>();
        if let Some(queue) = self.web_commands.clone() {
            thread::spawn(move || {
                for line in received {
                    if queue.send(Input::Web(line)).is_err() {
                        return;
                    }
                }
            });
        }
        let local = web::serve(addr, boards.clone(), commands).with_context(|| format!("serving on {addr}"))?;
        self.web = Some(boards);
        let receivers: Vec<String> =
            self.config.boards.iter().filter(|b| b.role == Role::Rx && b.path().is_ok()).map(|b| b.name.clone()).collect();
        for name in &receivers {
            self.rx(name);
            self.start_live(name);
        }
        self.sync_web();
        if local.ip().is_unspecified() {
            println!("live view: http://<this machine>:{}/", local.port());
        } else {
            println!("live view: http://{local}/");
        }
        Ok(())
    }

    /// Brings each live view's processing settings, and what the page
    /// shows, in step with the boards.
    fn sync_web(&mut self) {
        let Some(boards) = self.web.clone() else { return };
        let mut views = Vec::new();
        for b in &self.config.boards {
            let link = self.rxs.get(&b.name);
            let live = link.and_then(|l| l.live.clone());
            if let Some(live) = &live {
                let mut s = live.state.lock().unwrap();
                let mode = RdMode::parse(&b.rd);
                if s.mode != mode || s.cpi_ms != b.cpi_ms {
                    s.mode = mode;
                    s.cpi_ms = b.cpi_ms;
                    s.generation += 1;
                }
            }
            views.push(web::BoardView {
                name: b.name.clone(),
                role: b.role.name(),
                describe: b.describe(),
                freq_mhz: b.freq_mhz,
                rd: b.rd.clone(),
                attached: b.path().is_ok(),
                live,
                stats: link.map(|l| l.stats.clone()),
            });
        }
        *boards.lock().unwrap() = views;
    }

    /// The board's settings as the receiver should have them: with the
    /// automatic gain's choice, while it is on.
    fn rx_settings(&mut self, name: &str) -> Board {
        let mut board = self.board(name);
        if board.agc && let Some(g) = self.rx(name).stats.lock().unwrap().agc_gain {
            board.gain = g;
        }
        board
    }

    fn apply_rx(&mut self, name: &str) -> Result<()> {
        let line = self.rx_settings(name).rx_line();
        self.rx_send(name, RxCmd::Line(line))
    }

    /// Applies the receiver settings and waits (up to 5 s, resending each
    /// second) until its status reports them: after a load, the ESP needs a
    /// moment before it streams.
    fn apply_rx_confirmed(&mut self, name: &str) -> Result<()> {
        let board = self.rx_settings(name);
        let want = (board.rx_lo_hz(), board.gain);
        for _ in 0..5 {
            self.apply_rx(name)?;
            let until = Instant::now() + Duration::from_secs(1);
            while Instant::now() < until {
                thread::sleep(Duration::from_millis(100));
                let status = self.rx(name).stats.lock().unwrap().status.clone();
                if status.len() > 5 && (status[0] as i64 - want.0).abs() < 1000 && status[5] == want.1 {
                    return Ok(());
                }
            }
        }
        bail!("{name}: the receiver did not confirm its settings (is rx-spi running? `load`)")
    }

    /// Has the worker let go of the link (for a load, or `ensure`).
    fn release_rx(&mut self, name: &str) -> Result<()> {
        let (ack, done) = mpsc::channel();
        self.rx_send(name, RxCmd::Release(ack))?;
        done.recv()?;
        Ok(())
    }

    fn reopen_rx(&mut self, name: &str) -> Result<()> {
        let path = self.board(name).path()?;
        let (ack, done) = mpsc::channel();
        self.rx_send(name, RxCmd::Reopen(path, ack))?;
        done.recv()??;
        self.apply_rx_confirmed(name)
    }

    fn capture(&mut self, name: &str, seconds: f64) -> Result<Vec<[i16; 2]>> {
        let (reply, result) = mpsc::channel();
        self.rx_send(name, RxCmd::Capture { seconds, reply })?;
        Ok(result.recv_timeout(Duration::from_secs_f64(seconds + 10.0))?)
    }

    /// A recording's settings: the receiver's alone, since what it hears may
    /// be our transmitter, someone else's, or nothing in particular.
    /// The gain is the one in force: the automatic gain holds still while
    /// a recording runs.
    fn meta(&mut self, name: &str) -> String {
        let b = self.rx_settings(name);
        format!(
            "  \"board\": \"{}\",\n  \"stm_id\": \"{}\",\n  \"rx_freq_mhz\": {},\n  \"rx_lo_hz\": {},\n  \"rx_gain\": {},\n  \"rx_agc\": {},\n  \"rx_filter\": {}",
            b.name,
            b.id,
            b.freq_mhz,
            b.rx_lo_hz(),
            b.gain,
            b.agc,
            b.filter,
        )
    }

    fn run_rx(&mut self, name: &str, words: &[&str]) -> Result<()> {
        let verb = words[0];
        let arg = |n: usize| words.get(n).copied();
        let num = |n: usize| -> Result<f64> {
            arg(n).context("missing argument")?.parse::<f64>().context("not a number")
        };
        match verb {
            "freq" => {
                let f = num(1)?;
                check_freq(f)?;
                self.config.get_mut(name).freq_mhz = f;
                self.apply_rx(name)?;
                println!("{name}: RX LO {} Hz", self.board(name).rx_lo_hz());
            }
            "gain" => {
                let g = num(1)? as u32;
                ensure!(g <= 127, "gain 0..127 (84..127 repeat the low end)");
                if g > 82 {
                    println!("note: indices above 82 restart near the bottom of the gain table");
                }
                let b = self.config.get_mut(name);
                b.gain = g;
                if b.agc {
                    b.agc = false;
                    println!("{name}: agc off");
                }
                self.rx_send(name, RxCmd::Agc(false))?;
                self.rx_send(name, RxCmd::Line(format!("gain {g}")))?;
            }
            "agc" => {
                let on = match arg(1) {
                    Some("on") => true,
                    Some("off") => false,
                    _ => bail!("agc on|off"),
                };
                // Off keeps the gain it had reached.
                let reached = self.rx(name).stats.lock().unwrap().agc_gain;
                let b = self.config.get_mut(name);
                if !on && let Some(g) = reached {
                    b.gain = g;
                }
                b.agc = on;
                self.rx_send(name, RxCmd::Agc(on))?;
                println!("{name}: {}", self.board(name).describe());
            }
            "filter" => {
                let c = num(1)? as u32;
                ensure!(c <= 63, "filter 0..63");
                self.config.get_mut(name).filter = c;
                self.rx_send(name, RxCmd::Line(format!("filter {c}")))?;
            }
            "record" => {
                let path = PathBuf::from(arg(1).context("record <file> [<seconds>]")?);
                let seconds = if arg(2).is_some() { Some(num(2)?) } else { None };
                let meta = self.meta(name);
                self.rx_send(name, RxCmd::Record { path: path.clone(), seconds, meta })?;
                println!(
                    "{name}: recording to {}{}",
                    path.display(),
                    seconds.map(|s| format!(" for {s} s")).unwrap_or_else(|| " until `stop`".into())
                );
            }
            "stop" => self.rx_send(name, RxCmd::Stop)?,
            "status" => {
                // Give a fresh stream's statistics a full second.
                let age = self.rx(name).started.elapsed();
                thread::sleep(Duration::from_millis(1600).saturating_sub(age));
                let board = self.board(name);
                let s = self.rx(name).stats.lock().unwrap();
                if !s.connected {
                    println!("{name}: not connected; stored: {}", board.describe());
                } else {
                    let w = |k: &str| STATUS_NAMES.iter().position(|n| *n == k).and_then(|i| s.status.get(i)).copied().unwrap_or(0);
                    println!(
                        "{name}: {:.0} S/s, level {:.1} dBFS rms / {:.1} peak, lost frames {}, resyncs {}; LO {} Hz gain {} filter {} radio {}{}",
                        s.rate, s.level_dbfs, s.peak_dbfs, s.lost_frames, s.resyncs, w("lo_hz"), w("gain"), w("filter"), w("radio"),
                        if s.rate > 0.0 && s.peak_dbfs > -1.0 { " — CLIPPING, lower the gain" } else { "" }
                    );
                    if s.rate == 0.0 {
                        println!("{name}: no samples: is rx-spi running? (`load` or `ensure` starts it)");
                    }
                    if let Some((p, n)) = &s.recording {
                        println!("{name}: recording {} ({:.1} s so far)", p.display(), *n as f64 / FS);
                    }
                }
            }
            "survey" => {
                // Every frequency at one gain, so the floors compare.
                self.rx_send(name, RxCmd::AgcHold(true))?;
                let result = self.survey(name, &words[1..]);
                self.rx_send(name, RxCmd::AgcHold(false))?;
                result?
            }
            "rd" => {
                let rd = match words[1..] {
                    ["off"] => "off".to_string(),
                    ["chirp", ..] => {
                        let khz = if arg(2).is_some() { num(2)? } else { 200.0 };
                        let pri = if arg(3).is_some() { num(3)? as u32 } else { 400 };
                        ensure!((4..=409).contains(&pri), "PRI 4..409 us, as the TX");
                        format!("chirp {khz} {pri}")
                    }
                    ["passive", ..] => {
                        let batch = if arg(2).is_some() { num(2)? as u32 } else { 400 };
                        ensure!((40..=4000).contains(&batch), "batch 40..4000 us");
                        format!("passive {batch}")
                    }
                    _ => bail!("rd chirp [<kHz> [<PRI us>]] | rd passive [<batch us>] | rd off"),
                };
                self.config.get_mut(name).rd = rd;
                println!("{name}: {}", self.board(name).describe());
            }
            "cpi" => {
                let ms = num(1)? as u32;
                ensure!((20..=5000).contains(&ms), "CPI 20..5000 ms");
                self.config.get_mut(name).cpi_ms = ms;
                println!("{name}: {}", self.board(name).describe());
            }
            "load" => {
                self.rx(name);
                self.release_rx(name)?;
                let mut port = open_board(&self.board(name))?;
                println!("{name}: {}", load_firmware(&mut *port, Role::Rx)?);
                drop(port);
                self.reopen_rx(name)?;
                println!("{name}: {}", self.board(name).describe());
            }
            "chirp" | "tone" | "tx" | "txpower" | "amp" => bail!("{name} is a receiver; `{verb}` is for a transmitter"),
            _ => bail!("unknown command `{verb}` (try `help`)"),
        }
        Ok(())
    }

    /// Interference survey: the receiver swept, each frequency judged by its
    /// in-band noise level and how bursty it is (0.5 ms power bins), DC
    /// region excluded. A transmitter on this machine is not touched; turn it
    /// off first if it should not count.
    fn survey(&mut self, name: &str, args: &[&str]) -> Result<()> {
        let n = |i: usize, d: f64| args.get(i).and_then(|v| v.parse().ok()).unwrap_or(d);
        let (from, to, step, dwell) = (n(0, 2402.0), n(1, 2482.0), n(2, 1.0), n(3, 1.0));
        for tx in self.config.boards.iter().filter(|b| b.role == Role::Tx && b.tx_on && b.path().is_ok()) {
            if (from - 1.0..=to + 1.0).contains(&tx.freq_mhz) {
                println!("note: {} here is set to transmit at {} MHz and will show up (`{} tx off` first)", tx.name, tx.freq_mhz, tx.name);
            }
        }
        println!("{name}: gain {} (sensitive gains show more interference: 70+ recommended)", self.board(name).gain);
        println!("   MHz   floor dBFS   p99 over floor   max over floor   bursty time");
        // The live view follows the sweep; the guard marks it finished
        // however the sweep ends.
        let live = self.live(name);
        if let Some(live) = &live {
            live.state.lock().unwrap().survey =
                live::SurveyView { running: true, from, to, ..Default::default() };
        }
        let _guard = SurveyGuard(live.clone());
        let mut rows = Vec::new();
        let mut f = from;
        while f <= to + 1e-9 {
            self.rx_send(name, RxCmd::Line(format!("lo {}", (f * 1e6).round() as i64)))?;
            thread::sleep(Duration::from_millis(250));
            let x = self.capture(name, dwell)?;
            if x.len() < 10_000 {
                self.apply_rx(name)?;
                bail!("no samples from {name}: is rx-spi loaded (`load`)?");
            }
            let (floor, p99, max, frac) = interference(&x);
            println!("{f:7.1}   {floor:8.1}   {p99:12.1}   {max:14.1}   {:9.1}%", frac * 100.0);
            rows.push((f, floor, p99, max, frac));
            if let Some(live) = &live {
                live.state.lock().unwrap().survey.rows.push([f, floor, p99, max, frac]);
            }
            f += step;
        }
        // Rank by the 99th-percentile power: it catches both a raised floor
        // and frequent bursts.
        let score = |r: &(f64, f64, f64, f64, f64)| r.1 + r.2;
        let mut ranked: Vec<_> = rows.iter().filter(|r| (ISM.0..=ISM.1).contains(&r.0)).collect();
        ranked.sort_by(|a, b| score(a).partial_cmp(&score(b)).unwrap());
        if let (Some(live), Some(best)) = (&live, ranked.first()) {
            live.state.lock().unwrap().survey.best = Some(best.0);
        }
        if let Some(best) = ranked.first() {
            println!(
                "quietest in the ISM band: {} MHz (floor {:.1} dBFS, p99 +{:.1} dB); then {}",
                best.0,
                best.1,
                best.2,
                ranked.iter().skip(1).take(4).map(|r| format!("{}", r.0)).collect::<Vec<_>>().join(", ")
            );
        }
        self.apply_rx(name)
    }

    // -- boards

    fn list_boards(&self) {
        let present = links();
        for b in &self.config.boards {
            let state = match find_link(&b.id) {
                Ok((_, path)) => path,
                Err(_) => "not attached".into(),
            };
            println!("{:<10} {}  {}  {}", b.name, b.role.name(), b.id, state);
            println!("{:<10}     {}", "", b.describe());
        }
        for (id, path) in present {
            if !self.config.boards.iter().any(|b| !b.id.is_empty() && id.contains(&b.id)) {
                println!("{:<10} --  {id}  {path}", "(unnamed)");
            }
        }
        if self.config.boards.is_empty() {
            println!("name each board with `add <name> tx|rx <id>` (any unique part of the ID)");
        }
    }

    fn add(&mut self, words: &[&str]) -> Result<()> {
        let usage = "add <name> tx|rx <id>";
        let (name, role, id) = match words {
            [name, role, id] => (*name, *role, *id),
            _ => bail!(usage),
        };
        ensure!(
            name.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_') && !RESERVED.contains(&name),
            "`{name}` cannot name a board (letters, digits, - and _, not a command)"
        );
        ensure!(self.config.get(name).is_none(), "{name} already exists (`remove {name}` first)");
        let role = match role {
            "tx" => Role::Tx,
            "rx" => Role::Rx,
            _ => bail!(usage),
        };
        let (full, path) = find_link(id)?;
        if let Some(other) = self.config.boards.iter().find(|b| full.contains(&b.id)) {
            bail!("that board is already {}", other.name);
        }
        let board = Board::new(name, role, &full);
        store(&board)?;
        println!("{name}: {} on {path}\n{name}: {}", role.name(), board.describe());
        Ok(())
    }

    /// `ensure` from the console: lets go of each board's link first, since
    /// the port is exclusive.
    fn ensure(&mut self, names: &[&str]) -> Result<()> {
        for name in names {
            ensure!(self.config.get(name).is_some(), "no board named {name}");
        }
        let targets: Vec<Board> = self
            .config
            .boards
            .iter()
            .filter(|b| names.is_empty() || names.contains(&b.name.as_str()))
            .cloned()
            .collect();
        let mut failed = 0;
        for b in &targets {
            if b.path().is_err() {
                println!("{}: not attached", b.name);
                continue;
            }
            self.txs.remove(&b.name);
            let held = self.rxs.contains_key(&b.name);
            if held {
                self.release_rx(&b.name)?;
            }
            match ensure_board(b) {
                Ok(what) => println!("{}: {what}", b.name),
                Err(e) => {
                    failed += 1;
                    println!("{}: {e:#}", b.name);
                }
            }
            if held && let Err(e) = self.reopen_rx(&b.name) {
                println!("{}: {e:#}", b.name);
            }
        }
        ensure!(failed == 0, "{failed} board(s) not brought up");
        Ok(())
    }

    fn run(&mut self, line: &str) -> Result<bool> {
        let owned = command_words(line)?;
        let words: Vec<&str> = owned.iter().map(String::as_str).collect();
        self.run_words(&words)
    }

    fn run_words(&mut self, words: &[&str]) -> Result<bool> {
        let Some(&first) = words.first() else { return Ok(true) };
        // Another radarhost may have changed the file since.
        self.config = Config::load()?;
        match first {
            "help" | "?" => println!("{HELP}"),
            "quit" | "exit" => return Ok(false),
            "boards" => self.list_boards(),
            "add" => self.add(&words[1..])?,
            "remove" => {
                let name = *words.get(1).context("remove <name>")?;
                ensure!(self.config.get(name).is_some(), "no board named {name}");
                self.config.boards.retain(|b| b.name != name);
                self.config.save()?;
                self.txs.remove(name);
                if let Some(link) = self.rxs.remove(name) {
                    let _ = link.commands.send(RxCmd::Stop);
                }
                if self.current.as_deref() == Some(name) {
                    self.current = None;
                }
                println!("{name} removed");
            }
            "use" => {
                let name = *words.get(1).context("use <name>")?;
                ensure!(self.config.get(name).is_some(), "no board named {name} (see `boards`)");
                self.current = Some(name.into());
            }
            "ensure" => self.ensure(&words[1..])?,
            "web" => self.start_web(words.get(1).copied().unwrap_or(DEFAULT_WEB))?,
            _ => {
                let (name, rest) = if self.config.get(first).is_some() {
                    (first.to_string(), &words[1..])
                } else {
                    (self.default_board()?, &words[..])
                };
                if rest.is_empty() {
                    self.current = Some(name);
                    return Ok(true);
                }
                match self.board(&name).role {
                    Role::Tx => self.run_tx(&name, rest)?,
                    Role::Rx => self.run_rx(&name, rest)?,
                }
                store(&self.board(&name))?;
            }
        }
        self.sync_web();
        Ok(true)
    }
}

/// Double quotes group console arguments; backslashes remain literal for Windows paths.
fn command_words(line: &str) -> Result<Vec<String>> {
    let mut words = Vec::new();
    let mut word = String::new();
    let mut quoted = false;
    let mut started = false;
    for ch in line.chars() {
        if ch == '"' {
            quoted = !quoted;
            started = true;
        } else if ch.is_whitespace() && !quoted {
            if started {
                words.push(std::mem::take(&mut word));
                started = false;
            }
        } else {
            word.push(ch);
            started = true;
        }
    }
    ensure!(!quoted, "unclosed double quote in command");
    if started {
        words.push(word);
    }
    Ok(words)
}

#[cfg(test)]
mod windows_tests {
    use super::*;
    use serialport::{SerialPortInfo, SerialPortType, UsbPortInfo};

    #[test]
    fn discovers_stable_identity_without_product_label() {
        for path in ["COM3", "COM12"] {
            let mut port = SerialPortInfo {
                port_name: path.into(),
                port_type: SerialPortType::UsbPort(UsbPortInfo {
                    vid: 0x1209, pid: 0x0001, serial_number: Some("18002D".into()),
                    manufacturer: None, product: Some("USB Serial Device".into()),
                }),
            };
            assert_eq!(windows_link(port.clone()), Some(("18002d".into(), path.into())));
            if let SerialPortType::UsbPort(ref mut usb) = port.port_type { usb.vid = 0x10c4; }
            assert!(windows_link(port).is_none());
        }
        for serial in [None, Some(String::new())] {
            let port = SerialPortInfo {
                port_name: "COM4".into(),
                port_type: SerialPortType::UsbPort(UsbPortInfo {
                    vid: 0x1209, pid: 0x0001, serial_number: serial,
                    manufacturer: None, product: None,
                }),
            };
            assert!(windows_link(port).is_none());
        }
        let port = SerialPortInfo { port_name: "COM4".into(), port_type: SerialPortType::BluetoothPort };
        assert!(windows_link(port).is_none());
    }

    #[test]
    fn parses_windows_paths_and_rejects_unclosed_quotes() {
        assert_eq!(command_words(r#"rx1 record "C:\My Documents\run.cs16" 60"#).unwrap(),
            ["rx1", "record", r"C:\My Documents\run.cs16", "60"]);
        assert_eq!(command_words(r"record C:\data\O'Brien.cs16").unwrap(),
            ["record", r"C:\data\O'Brien.cs16"]);
        assert_eq!(command_words("status").unwrap(), ["status"]);
        assert!(command_words("record \"unfinished").is_err());
    }
}

/// (floor dBFS, p99 dB over floor, max dB over floor, fraction of 0.5 ms
/// bins more than 3 dB over the floor) of a capture, after a 2 kHz DC block.
fn interference(x: &[[i16; 2]]) -> (f64, f64, f64, f64) {
    let a = 2.0 * std::f64::consts::PI * 2000.0 / FS;
    let (mut li, mut lq) = (x[0][0] as f64, x[0][1] as f64);
    let mut bins = Vec::new();
    let (mut acc, mut n) = (0.0, 0);
    for &[i, q] in x {
        li += a * (i as f64 - li);
        lq += a * (q as f64 - lq);
        let (hi, hq) = (i as f64 - li, q as f64 - lq);
        acc += hi * hi + hq * hq;
        n += 1;
        if n == 125 {
            bins.push(acc / 125.0);
            acc = 0.0;
            n = 0;
        }
    }
    bins.drain(..bins.len().min(20)); // let the DC block settle
    let mut sorted = bins.clone();
    sorted.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let med = sorted[sorted.len() / 2].max(1e-9);
    let p99 = sorted[(sorted.len() * 99) / 100];
    let db = |v: f64| 10.0 * (v / med).log10();
    let floor = 10.0 * (med / 32768f64.powi(2)).log10();
    let frac = bins.iter().filter(|&&b| db(b) > 3.0).count() as f64 / bins.len() as f64;
    (floor, db(p99), db(*sorted.last().unwrap()), frac)
}


fn main() -> Result<()> {
    let mut args: Vec<String> = std::env::args().skip(1).collect();
    // `--web` or `--web=<addr>`: the console, with the live view.
    let web = args.iter().position(|a| a == "--web" || a.starts_with("--web=")).map(|i| {
        let flag = args.remove(i);
        flag.strip_prefix("--web=").unwrap_or(DEFAULT_WEB).to_string()
    });
    let mut console = Console {
        config: Config::load()?,
        current: None,
        txs: BTreeMap::new(),
        rxs: BTreeMap::new(),
        web: None,
        web_commands: None,
    };

    // `radarhost <board>` alone opens the console on that board.
    let on_board = args.len() == 1 && console.config.get(&args[0]).is_some();
    if web.is_some() && !args.is_empty() && !on_board {
        bail!("--web goes with the console: `radarhost --web` or `radarhost --web <board>`");
    }
    if !args.is_empty() && !on_board {
        let words: Vec<&str> = args.iter().map(String::as_str).collect();
        if let Err(e) = console.run_words(&words) {
            eprintln!("error: {e:#}");
            std::process::exit(1);
        }
        // A timed recording runs to its end.
        if args.iter().any(|a| a == "record") {
            thread::sleep(Duration::from_millis(200));
            while console.rxs.values().any(|l| l.stats.lock().unwrap().recording.is_some()) {
                thread::sleep(Duration::from_millis(100));
            }
        }
        return Ok(());
    }
    if on_board {
        console.current = Some(args[0].clone());
    }

    // The console starts each attached receiver's stream at its stored
    // settings; transmitters are left as they are.
    let receivers: Vec<String> =
        console.config.boards.iter().filter(|b| b.role == Role::Rx && b.path().is_ok()).map(|b| b.name.clone()).collect();
    for name in &receivers {
        console.apply_rx(name)?;
    }
    // The keyboard and the web view feed one queue; commands run in turn.
    let (inputs, queue) = mpsc::channel();
    console.web_commands = Some(inputs.clone());
    thread::spawn(move || {
        let stdin = std::io::stdin();
        loop {
            let mut line = String::new();
            match stdin.lock().read_line(&mut line) {
                Ok(n) if n > 0 => {
                    if inputs.send(Input::Keyboard(line)).is_err() {
                        return;
                    }
                }
                _ => {
                    let _ = inputs.send(Input::Closed);
                    return;
                }
            }
        }
    });
    if let Some(addr) = &web {
        console.start_web(addr)?;
    }
    let summary: Vec<String> = console
        .config
        .boards
        .iter()
        .map(|b| format!("{} {}{}", b.name, b.role.name(), if b.path().is_ok() { "" } else { " (not attached)" }))
        .collect();
    println!(
        "radarhost: {}. `help` for commands.",
        if summary.is_empty() { "no boards configured; see `boards` and `add`".into() } else { summary.join(", ") }
    );
    let mut keyboard = true;
    loop {
        let prompt = match &console.current {
            Some(name) => format!("radarhost[{name}]> "),
            None => "radarhost> ".to_string(),
        };
        if keyboard {
            print!("{prompt}");
            std::io::stdout().flush()?;
        }
        let line = match queue.recv() {
            Ok(Input::Keyboard(line)) => {
                web::log(&format!("{prompt}{}", line.trim()));
                line
            }
            Ok(Input::Web(line)) => {
                // The keyboard's prompt is showing: finish its line.
                if keyboard {
                    std::io::stdout().write_all(b"\n")?;
                }
                println!("{prompt}{line}   (from the web view)");
                if command_words(&line).is_ok_and(|words| matches!(words.first().map(String::as_str), Some("quit" | "exit"))) {
                    println!("error: quit at the machine's own console");
                    continue;
                }
                line
            }
            // No keyboard (started in the background, or it went away):
            // with the web view on, keep serving it and its commands.
            Ok(Input::Closed) if console.web.is_some() => {
                if keyboard {
                    std::io::stdout().write_all(b"\n")?;
                }
                keyboard = false;
                continue;
            }
            Ok(Input::Closed) | Err(_) => break,
        };
        match console.run(line.trim()) {
            Ok(true) => {}
            Ok(false) => break,
            Err(e) => println!("error: {e:#}"),
        }
    }
    for link in console.rxs.values() {
        let _ = link.commands.send(RxCmd::Stop);
    }
    thread::sleep(Duration::from_millis(200));
    Ok(())
}
