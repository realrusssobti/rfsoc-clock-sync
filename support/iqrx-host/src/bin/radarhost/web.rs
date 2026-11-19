//! The browser view: a small HTTP server for one page, offline (no CDN).
//!
//!   GET /                    the page (page.html)
//!   GET /state               JSON: every board here, each receiver's stream
//!                            health, spectrum and survey
//!   GET /rd/<name>?after=N   the receiver's latest range-Doppler map once
//!                            newer than N (waits up to 10 s; 204 if none),
//!                            encoded as in live.rs
//!   GET /console?after=N     console output past line N (waits up to 10 s):
//!                            JSON {"end": <lines so far>, "lines": [...]}
//!   POST /command            a console command (the body), queued behind
//!                            the keyboard's; its output joins the console's
//!
//! Anyone who can reach the server can run commands, as at the keyboard
//! (except `quit`). A command needs the header `X-Radarhost: 1`, which a
//! browser sends cross-origin only after a preflight this server never
//! answers, so other web pages cannot send commands through a browser on
//! this machine. Each connection gets a thread.

use std::fmt::Write as _;
use std::collections::VecDeque;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::mpsc::Sender;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use anyhow::Result;

use crate::RxStats;
use crate::live::{Live, SPECTRUM_POINTS};

const PAGE: &str = include_str!("page.html");

/// What the page shows of one board, refreshed by the console after each
/// command.
#[derive(Clone)]
pub struct BoardView {
    pub name: String,
    pub role: &'static str,
    pub describe: String,
    pub freq_mhz: f64,
    pub rd: String,
    pub attached: bool,
    pub live: Option<Arc<Live>>,
    pub stats: Option<Arc<Mutex<RxStats>>>,
}

pub type Boards = Arc<Mutex<Vec<BoardView>>>;

/// Console output, kept for the page: the last `KEPT_LINES` lines.
struct Transcript {
    lines: VecDeque<String>,
    /// Lines written since the start.
    end: u64,
}

const KEPT_LINES: usize = 2000;
static TRANSCRIPT: Mutex<Transcript> = Mutex::new(Transcript { lines: VecDeque::new(), end: 0 });
static NEW_LINES: Condvar = Condvar::new();

/// Adds to the console transcript the page shows.
pub fn log(text: &str) {
    let mut t = TRANSCRIPT.lock().unwrap();
    for line in text.split('\n') {
        t.lines.push_back(line.to_string());
        t.end += 1;
        if t.lines.len() > KEPT_LINES {
            t.lines.pop_front();
        }
    }
    drop(t);
    NEW_LINES.notify_all();
}

/// Console output: to the terminal and the transcript. main.rs's
/// `println!` and `eprintln!` come here.
pub fn say(text: String, error: bool) {
    if error {
        std::eprintln!("{text}");
    } else {
        std::println!("{text}");
    }
    log(&text);
}

/// The transcript past line `after` once there is some, waiting up to
/// `wait`: (lines so far, the new lines, as many as are kept).
fn transcript_after(after: u64, wait: Duration) -> (u64, Vec<String>) {
    let t = TRANSCRIPT.lock().unwrap();
    let (t, _) = NEW_LINES.wait_timeout_while(t, wait, |t| t.end <= after).unwrap();
    let new = (t.end.saturating_sub(after) as usize).min(t.lines.len());
    (t.end, t.lines.iter().skip(t.lines.len() - new).cloned().collect())
}

pub fn serve(addr: &str, boards: Boards, commands: Sender<String>) -> Result<SocketAddr> {
    let listener = TcpListener::bind(addr)?;
    let local = listener.local_addr()?;
    thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let (boards, commands) = (boards.clone(), commands.clone());
            thread::spawn(move || {
                let _ = handle(stream, &boards, &commands);
            });
        }
    });
    Ok(local)
}

fn handle(mut stream: TcpStream, boards: &Boards, commands: &Sender<String>) -> Result<()> {
    stream.set_read_timeout(Some(Duration::from_secs(10)))?;
    let mut request = Vec::new();
    let mut buf = [0u8; 1024];
    let head_end = loop {
        if let Some(at) = request.windows(4).position(|w| w == b"\r\n\r\n") {
            break at + 4;
        }
        if request.len() >= 8192 {
            return respond(&mut stream, "431 Request Header Fields Too Large", "text/plain", b"");
        }
        let n = stream.read(&mut buf)?;
        if n == 0 {
            return Ok(());
        }
        request.extend_from_slice(&buf[..n]);
    };
    let head = String::from_utf8_lossy(&request[..head_end]).to_string();
    let header = |name: &str| {
        head.lines().skip(1).find_map(|l| {
            let (k, v) = l.split_once(':')?;
            k.trim().eq_ignore_ascii_case(name).then(|| v.trim().to_string())
        })
    };
    let mut parts = head.split_whitespace();
    let (method, target) = (parts.next().unwrap_or(""), parts.next().unwrap_or("/"));
    let (path, query) = target.split_once('?').unwrap_or((target, ""));
    let after = || query.split('&').find_map(|kv| kv.strip_prefix("after=")).and_then(|v| v.parse::<u64>().ok()).unwrap_or(0);
    if method == "POST" && path == "/command" {
        if header("X-Radarhost").as_deref() != Some("1") {
            return respond(&mut stream, "403 Forbidden", "text/plain", b"commands need the X-Radarhost: 1 header\n");
        }
        let length: usize = header("Content-Length").and_then(|v| v.parse().ok()).unwrap_or(0);
        if length > 4096 {
            return respond(&mut stream, "413 Content Too Large", "text/plain", b"");
        }
        let mut body = request[head_end..].to_vec();
        while body.len() < length {
            let n = stream.read(&mut buf)?;
            if n == 0 {
                break;
            }
            body.extend_from_slice(&buf[..n]);
        }
        body.truncate(length);
        let line = String::from_utf8_lossy(&body).trim().to_string();
        // One line: the console reads commands a line at a time.
        if line.contains('\n') || line.is_empty() {
            return respond(&mut stream, "400 Bad Request", "text/plain", b"one command, one line\n");
        }
        return match commands.send(line) {
            Ok(()) => respond(&mut stream, "202 Accepted", "text/plain", b""),
            Err(_) => respond(&mut stream, "503 Service Unavailable", "text/plain", b"the console has stopped\n"),
        };
    }
    if method != "GET" {
        return respond(&mut stream, "405 Method Not Allowed", "text/plain", b"GET, or POST /command\n");
    }
    match path {
        "/" => respond(&mut stream, "200 OK", "text/html; charset=utf-8", PAGE.as_bytes()),
        "/state" => respond(&mut stream, "200 OK", "application/json", state_json(boards).as_bytes()),
        "/console" => {
            let (end, lines) = transcript_after(after(), Duration::from_secs(10));
            let lines: Vec<String> = lines.iter().map(|l| text(l)).collect();
            let body = format!("{{\"end\":{end},\"lines\":[{}]}}", lines.join(","));
            respond(&mut stream, "200 OK", "application/json", body.as_bytes())
        }
        _ if path.starts_with("/rd/") => {
            let name = &path[4..];
            let after = after();
            let live = boards.lock().unwrap().iter().find(|b| b.name == name).and_then(|b| b.live.clone());
            let Some(live) = live else {
                return respond(&mut stream, "404 Not Found", "text/plain", b"no live receiver of that name\n");
            };
            match live.frame_after(after, Duration::from_secs(10)) {
                Some((seq, frame)) if seq > after => respond(&mut stream, "200 OK", "application/octet-stream", &frame),
                _ => respond(&mut stream, "204 No Content", "text/plain", b""),
            }
        }
        _ => respond(&mut stream, "404 Not Found", "text/plain", b"not found\n"),
    }
}

fn respond(stream: &mut TcpStream, status: &str, kind: &str, body: &[u8]) -> Result<()> {
    write!(
        stream,
        "HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",
        body.len()
    )?;
    stream.write_all(body)?;
    Ok(())
}

fn state_json(boards: &Boards) -> String {
    let boards = boards.lock().unwrap().clone();
    #[cfg(windows)]
    let host = std::env::var("COMPUTERNAME").unwrap_or_default();
    #[cfg(not(windows))]
    let host = std::fs::read_to_string("/etc/hostname").unwrap_or_default();
    let mut j = format!("{{\"host\":{},\"boards\":[", text(host.trim()));
    for (i, b) in boards.iter().enumerate() {
        if i > 0 {
            j.push(',');
        }
        let _ = write!(
            j,
            "{{\"name\":{},\"role\":{},\"describe\":{},\"freq_mhz\":{},\"rd\":{},\"attached\":{}",
            text(&b.name),
            text(b.role),
            text(&b.describe),
            num(b.freq_mhz),
            text(&b.rd),
            b.attached
        );
        if let Some(stats) = &b.stats {
            let s = stats.lock().unwrap();
            let _ = write!(
                j,
                ",\"stream\":{{\"connected\":{},\"rate\":{},\"level_dbfs\":{},\"peak_dbfs\":{},\"lost_frames\":{},\"agc_gain\":{},\"recording\":{}}}",
                s.connected,
                num(s.rate),
                num(s.level_dbfs),
                num(s.peak_dbfs),
                s.lost_frames,
                s.agc_gain.map(|g| g.to_string()).unwrap_or_else(|| "null".into()),
                match &s.recording {
                    Some((p, n)) => format!("{{\"path\":{},\"seconds\":{}}}", text(&p.display().to_string()), num(*n as f64 / crate::FS)),
                    None => "null".into(),
                }
            );
        }
        if let Some(live) = &b.live {
            let s = live.state.lock().unwrap();
            let spectrum: Vec<String> = s.spectrum.iter().map(|v| num(*v as f64)).collect();
            let rows: Vec<String> =
                s.survey.rows.iter().map(|r| format!("[{}]", r.iter().map(|v| num(*v)).collect::<Vec<_>>().join(","))).collect();
            let _ = write!(
                j,
                ",\"live\":{{\"cpi_ms\":{},\"frame_seq\":{},\"peak\":[{},{},{}],\"lock\":{},\"spectrum_points\":{SPECTRUM_POINTS},\"spectrum_hz\":{},\"spectrum\":[{}],\"survey\":{{\"running\":{},\"from\":{},\"to\":{},\"best\":{},\"finished_unix\":{},\"rows\":[{}]}}}}",
                s.cpi_ms,
                s.frame_seq,
                num(s.peak.0 as f64),
                num(s.peak.1),
                num(s.peak.2),
                match &s.lock {
                    Some(l) => format!(
                        "{{\"delay_us\":{},\"cfo_hz\":{},\"snr_db\":{}}}",
                        num(l.delay_us),
                        num(l.cfo_hz),
                        num(l.snr_db as f64)
                    ),
                    None => "null".into(),
                },
                num(crate::FS),
                spectrum.join(","),
                s.survey.running,
                num(s.survey.from),
                num(s.survey.to),
                s.survey.best.map(num).unwrap_or_else(|| "null".into()),
                num(s.survey.finished_unix),
                rows.join(",")
            );
        }
        j.push('}');
    }
    j.push_str("]}");
    j
}

/// A JSON number; NaN and infinities become null.
fn num(v: f64) -> String {
    if v.is_finite() { format!("{}", (v * 1000.0).round() / 1000.0) } else { "null".into() }
}

/// A JSON string.
fn text(s: &str) -> String {
    let mut out = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}
