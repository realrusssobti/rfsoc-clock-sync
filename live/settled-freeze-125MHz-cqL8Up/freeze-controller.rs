//! Live pilot measurement and bounded control; restores oscillator code and stops forwarding on returned errors.
use std::fs::File;
use std::io::{BufWriter, ErrorKind, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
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

use anyhow::{Context, Result, bail, ensure};
use clap::Parser;
use clock_control::{DFC_FS, ExactRequest, ExactResponse, MAX_CODE, Operation, RANGE_PPB, Status};
use iqrx_host::phase_lock::{
    EstimatorConfig, LockMonitor, LockState, PhasePi, PhaseTracker, PiConfig, PilotEstimator,
    TrackerConfig, relative_error_ppb,
};
use iqrx_host::{
    FrameParser, KIND_IQ, KIND_IQ12, KIND_STATUS, command_line, open_stm, request, status_words,
};

const SAMPLE_RATE: f64 = 250_000.0;
const ACK_TIMEOUT: Duration = Duration::from_secs(2);
const MAX_HOST_BACKLOG_BYTES: u32 = 32_768;

#[derive(Parser, Debug)]
#[command(
    about = "Measure and control received-pilot phase; restores the starting oscillator code on completion or returned error"
)]
struct Args {
    #[arg(long)]
    rx: String,
    #[arg(long, default_value_t = 30.0)]
    seconds: f64,
    /// Exact nominal transmitted RF frequency, including quantized DAC offset.
    #[arg(long)]
    pilot_hz: f64,
    #[arg(long)]
    rx_lo: u32,
    #[arg(long, default_value_t = 40)]
    gain: u32,
    #[arg(long)]
    out: PathBuf,
    /// Save the received framed stream, including indexed IQ and clock acknowledgments.
    #[arg(long)]
    raw_stream: Option<PathBuf>,
    /// Enable periodic LFM dechirping; bandwidth in Hz (0 keeps tone mode).
    #[arg(long, default_value_t = 0.0)]
    chirp_bandwidth: f64,
    /// Chirp period in receiver output samples (100 = 16000 DAC samples).
    #[arg(long, default_value_t = 100)]
    chirp_period: usize,
    /// Match the shared bell-shaped NLFM template instead of linear chirp.
    #[arg(long)]
    nonlinear_chirp: bool,
    /// Enable physical clock steering (default is measurement only).
    #[arg(long)]
    control: bool,
    /// Experimental phase/frequency/drift Kalman estimator with bounded PI phase steering.
    #[arg(long, requires = "control")]
    kalman: bool,
    /// Freeze the RF model after this many seconds, then predict for 60s with radios still running.
    #[arg(long, requires = "kalman")]
    holdover_after: Option<f64>,
    #[arg(long, default_value_t = 100.0)]
    window_ms: f64,
    #[arg(long, default_value_t = 0.1)]
    kp: f64,
    #[arg(long, default_value_t = 0.02)]
    ki: f64,
    #[arg(long, default_value_t = 10.0)]
    phase_limit_deg: f64,
    /// Delay before another command after a phase-control acknowledgment.
    #[arg(long, default_value_t = 300.0)]
    phase_settle_ms: f64,
    /// Minimum interval between oscillator commands.
    #[arg(long, default_value_t = 200.0)]
    update_ms: f64,
    /// Optional phase extrapolation for control only; not a calibrated actuator epoch.
    #[arg(long, default_value_t = 0.0)]
    phase_predict_ms: f64,
}
impl Args {
    fn validate(&self) -> Result<()> {
        if let Some(start) = self.holdover_after {
            ensure!(
                start.is_finite() && start >= 20.0 && self.seconds > start + 61.0,
                "holdover-after requires >=20s training and >61s remaining duration"
            );
        }
        ensure!(
            self.seconds.is_finite() && self.seconds > 0.0,
            "seconds must be positive"
        );
        ensure!(
            self.pilot_hz.is_finite() && self.pilot_hz > 2.0e9 && self.pilot_hz < 3.0e9,
            "pilot-hz must be the exact nominal RF frequency in Hz"
        );
        ensure!(
            (2_400_000_000..=2_500_000_000).contains(&self.rx_lo),
            "rx-lo outside 2.4–2.5 GHz"
        );
        ensure!(
            self.chirp_bandwidth.is_finite() && self.chirp_bandwidth >= 0.0,
            "invalid chirp bandwidth"
        );
        ensure!(
            !self.nonlinear_chirp || self.chirp_bandwidth > 0.0,
            "nonlinear chirp requires chirp bandwidth"
        );
        if self.chirp_bandwidth > 0.0 {
            iqrx_host::chirp_lock::ChirpEstimator::new(
                EstimatorConfig {
                    expected_beat_hz: nominal_rx_lo(self.rx_lo) - self.pilot_hz,
                    ..EstimatorConfig::default()
                },
                self.chirp_period,
                self.chirp_bandwidth,
            )
            .map_err(|e| anyhow::anyhow!("invalid chirp: {e:?}"))?;
            ensure!(
                self.window_ms * SAMPLE_RATE / 1000.0 >= (4 * self.chirp_period) as f64,
                "window must contain four chirps"
            );
        }
        ensure!(self.gain <= 127, "gain must be 0..127");
        ensure!(
            self.window_ms.is_finite() && (10.0..=500.0).contains(&self.window_ms),
            "window-ms must be 10..500"
        );
        ensure!(
            self.kp.is_finite() && self.kp >= 0.0 && self.ki.is_finite() && self.ki >= 0.0,
            "PI gains must be finite and nonnegative"
        );
        ensure!(
            self.phase_limit_deg.is_finite() && (0.0..180.0).contains(&self.phase_limit_deg),
            "phase limit must be between 0 and 180 degrees"
        );
        ensure!(
            self.phase_settle_ms.is_finite() && (0.0..=1000.0).contains(&self.phase_settle_ms),
            "phase-settle-ms must be 0..1000"
        );
        ensure!(
            self.update_ms.is_finite() && (20.0..=1000.0).contains(&self.update_ms),
            "update-ms must be 20..1000"
        );
        ensure!(
            self.phase_predict_ms.is_finite() && (0.0..=50.0).contains(&self.phase_predict_ms),
            "phase-predict-ms must be 0..50"
        );
        Ok(())
    }
}

fn maximum_phase_step(args: &Args) -> f64 {
    // Budget the complete command/settling interval plus the permitted observation gap.
    let prediction_interval =
        args.window_ms.max(args.update_ms).max(args.phase_settle_ms) / 1000.0 + 0.05;
    (0.15 / prediction_interval * 1e9 / args.pilot_hz).min(1.0)
}

fn predict_control_error(error_rad: f64, residual_hz: f64, prediction_ms: f64) -> (f64, f64, bool) {
    // Limit extrapolation to less than the tracker's phase-innovation gate.
    let raw_forecast = std::f64::consts::TAU * residual_hz * prediction_ms / 1000.0;
    let forecast = raw_forecast.clamp(-0.5, 0.5);
    (error_rad + forecast, forecast, forecast != raw_forecast)
}

fn frozen_correction(frequency_ppb: f64, drift_ppb_s: f64, elapsed_s: f64) -> Result<f64> {
    ensure!(
        [frequency_ppb, drift_ppb_s, elapsed_s]
            .iter()
            .all(|v| v.is_finite())
            && elapsed_s >= 0.0
            && drift_ppb_s.abs() < 0.05,
        "invalid frozen clock model"
    );
    let target = -(frequency_ppb + drift_ppb_s * (elapsed_s + 0.1));
    ensure!(
        target.abs() < 20.0,
        "frozen correction exceeds bench envelope"
    );
    Ok(target)
}

fn main() -> Result<()> {
    let args = Args::parse();
    args.validate()?;
    install_stop_handler()?;
    let file = File::options()
        .write(true)
        .create_new(true)
        .open(&args.out)
        .with_context(|| format!("creating new output {}", args.out.display()))?;
    let mut log = BufWriter::new(file);
    let mut raw_stream = args
        .raw_stream
        .as_ref()
        .map(|path| {
            File::options()
                .write(true)
                .create_new(true)
                .open(path)
                .map(BufWriter::new)
                .with_context(|| format!("creating raw stream {}", path.display()))
        })
        .transpose()?;
    writeln!(
        log,
        "host_seconds,event,segment,first_sample,samples,beat_hz,residual_hz,error_ppb,phase_rad,phase_error_rad,phase_rms_rad,snr_db,applied_code,request_id,stm_before_us,stm_after_us,state,detail,phase_peak_rad,observed_bound_rad,phase_min_from_center_rad,phase_max_from_center_rad,raw_excursion_warning"
    )?;
    let mut port = open_stm(&args.rx)?;
    let query = ExactRequest {
        op: Operation::Query,
        id: 0,
        value_code: 0,
    };
    let initial = idle_request(&mut *port, query)?;
    ensure!(
        initial.status == Status::Ok && initial.flags & 8 != 0,
        "starting clock state is unknown"
    );
    let epoch = Instant::now();
    log_event(
        &mut log,
        epoch,
        "START",
        initial.programmed_code,
        initial.id,
        0,
        0,
        "ACQUIRING",
        &format!(
            "unix_epoch_s={:.6} args={args:?} rx_lo_nominal={:.9} sample_rate_hz={SAMPLE_RATE} minimum_snr_db=20 maximum_fit_rms_rad=0.25 search_half_width_hz=10000 clip_level=32752 phase_hold_s=10 frequency_phase_gate_hz=0.5 frequency_good_windows=3 maximum_gap_s=0.05 innovation_limit_rad=0.75 prediction_base_error_hz=0.25 control_forecast_limit_rad=0.5 phase_criterion=coherent_window_center raw_diagnostic=max_abs_full_band_sample_error phase_step_ppb={:.9} frequency_gain=0.5 frequency_step_ppb=100 frequency_settle_ms=500 maximum_absolute_ppb=1000 host_backlog_bytes={MAX_HOST_BACKLOG_BYTES}",
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .context("host clock precedes Unix epoch")?
                .as_secs_f64(),
            nominal_rx_lo(args.rx_lo),
            maximum_phase_step(&args)
        ),
    )?;
    let result = run(&args, &mut *port, &mut log, &mut raw_stream, epoch, initial);
    let restore = restore_start(&mut *port, initial.programmed_code);
    let raw_flush = raw_stream.as_mut().map(|f| f.flush()).transpose();
    match &restore {
        Ok(reply) => {
            log_event(
                &mut log,
                epoch,
                "RESTORE",
                reply.programmed_code,
                reply.id,
                0,
                0,
                "STOPPED",
                "starting DFC restored and forwarding stopped",
            )?;
            eprintln!(
                "Restored starting DFC {} and stopped forwarding",
                reply.programmed_code
            );
        }
        Err(e) => {
            let _ = log_event(
                &mut log,
                epoch,
                "RESTORE_FAILED",
                initial.programmed_code,
                0,
                0,
                0,
                "FAULT",
                &e.to_string(),
            );
            eprintln!("RESTORATION FAILED: {e:#}");
        }
    }
    log.flush()?;
    if let Err(e) = restore {
        return Err(e.context("could not restore starting oscillator state"));
    }
    raw_flush.context("flushing raw stream")?;
    result
}

fn nominal_rx_lo(hz: u32) -> f64 {
    let scaled = (hz as u64 * 4 * 65536 + 3 * 40_000_000 / 2) / (3 * 40_000_000);
    3.0 * 40_000_000.0 * scaled as f64 / (4.0 * 65536.0)
}
fn ppb(code: i32) -> f64 {
    code as f64 * RANGE_PPB as f64 / DFC_FS as f64
}
fn code(ppb: f64) -> i32 {
    (ppb * DFC_FS as f64 / RANGE_PPB as f64)
        .round()
        .clamp(-(MAX_CODE as f64), MAX_CODE as f64) as i32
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
fn log_event(
    w: &mut impl Write,
    start: Instant,
    event: &str,
    applied: i32,
    id: u32,
    before: u64,
    after: u64,
    state: &str,
    detail: &str,
) -> Result<()> {
    let detail = detail.replace('"', "'").replace(['\n', '\r'], " ");
    writeln!(
        w,
        "{:.6},{event},,,,,,,,,,,{applied},{id},{before},{after},{state},\"{detail}\",,,,,",
        start.elapsed().as_secs_f64()
    )?;
    Ok(())
}

struct Pending {
    request: ExactRequest,
    sent: Instant,
    phase: bool,
}

fn discard_observations(
    samples: &mut Vec<[f64; 2]>,
    tracker: &mut PhaseTracker,
    pi: &mut Option<PhasePi>,
    last_pi_center: &mut Option<(u32, u64, usize)>,
    lock: &mut LockMonitor,
    frequency_good: &mut u32,
) {
    samples.clear();
    tracker.reset();
    *pi = None;
    *last_pi_center = None;
    lock.invalidate();
    *frequency_good = 0;
}

fn run(
    args: &Args,
    port: &mut dyn serialport::SerialPort,
    log: &mut impl Write,
    raw_stream: &mut Option<BufWriter<File>>,
    epoch: Instant,
    initial: ExactResponse,
) -> Result<()> {
    // One pending C payload; the ESP has an eight-entry command queue.
    command_line(
        port,
        &format!("lo {}\ngain {}\nsync 1", args.rx_lo, args.gain),
    )?;
    port.write_all(b"p")?;
    port.set_timeout(Duration::from_millis(20))?;
    let config = EstimatorConfig {
        expected_beat_hz: nominal_rx_lo(args.rx_lo) - args.pilot_hz,
        clip_level: 32752.0,
        ..EstimatorConfig::default()
    };
    let mut estimator =
        PilotEstimator::new(config).map_err(|e| anyhow::anyhow!("pilot configuration: {e:?}"))?;
    let mut chirp = if args.chirp_bandwidth > 0.0 {
        Some(
            iqrx_host::chirp_lock::ChirpEstimator::new(
                config,
                args.chirp_period,
                args.chirp_bandwidth,
            )
            .map_err(|e| anyhow::anyhow!("chirp configuration: {e:?}"))?
            .with_nonlinear(args.nonlinear_chirp),
        )
    } else {
        None
    };
    let maximum_phase_step_ppb = maximum_phase_step(args);
    let mut tracker = PhaseTracker::new(TrackerConfig {
        sample_rate_hz: SAMPLE_RATE,
        maximum_gap_s: 0.05,
        prediction_error_hz: 0.25 + maximum_phase_step_ppb * args.pilot_hz * 1e-9,
        innovation_limit_rad: 0.75,
    })
    .map_err(|e| anyhow::anyhow!("tracker configuration: {e:?}"))?;
    let mut lock = LockMonitor::new(args.phase_limit_deg.to_radians(), 10.0)
        .map_err(|e| anyhow::anyhow!("lock configuration: {e:?}"))?;
    let mut kalman = iqrx_host::clock_kalman::ClockKalman::default();
    let mut kalman_center: Option<(u32, u64, usize, Instant)> = None;
    let mut kalman_origin_pending = true;
    let mut last_kalman_update: Option<Instant> = None;
    let mut frozen: Option<(f64, f64, Instant)> = None;
    let mut last_holdover_tick: Option<u64> = None;
    let mut pi: Option<PhasePi> = None;
    let mut last_pi_center: Option<(u32, u64, usize)> = None;
    let mut outer = FrameParser::default();
    let mut inner = FrameParser::default();
    let mut outer_seq: Option<u32> = None;
    let mut inner_seq: Option<u32> = None;
    let mut applied = initial.programmed_code;
    let mut watermark = initial.watermark;
    let mut pending: Option<Pending> = None;
    let mut last_command: Option<Instant> = None;
    let mut settle_until = Instant::now() + Duration::from_secs(2);
    let mut status_ready = false;
    let mut saw_indexed = false;
    let mut last_data = Instant::now();
    let mut counters: Option<[u32; 4]> = None;
    let mut status_stale = Instant::now();
    let mut samples: Vec<[f64; 2]> = Vec::new();
    let mut window_first = 0;
    let mut segment = 0;
    let mut next_sample: Option<u64> = None;
    let window_samples = ((args.window_ms * SAMPLE_RATE / 1000.0).round() as usize).max(64);
    let mut frequency_good = 0;
    let mut valid_windows = 0;
    let mut lock_windows = 0;
    let mut last_diag = Instant::now();
    let mut bytes = [0u8; 16384];
    let mut hold_started: Option<Instant> = None;
    let mut hold_finished = false;
    while epoch.elapsed().as_secs_f64() < args.seconds && !STOP.load(Ordering::Relaxed) {
        if !hold_finished && hold_started.is_none() && epoch.elapsed().as_secs_f64() >= 115.0 && pending.is_none() {
            hold_started = Some(Instant::now());
            log_event(log, epoch, "FREEZE", applied, watermark, 0, 0, "HELD", "last acknowledged code held")?;
        }
        if hold_started.is_some_and(|start| start.elapsed() >= Duration::from_secs(60)) {
            hold_started = None;
            hold_finished = true;
            last_pi_center = None;
            log_event(log, epoch, "RESUME", applied, watermark, 0, 0, "RESUMING", "PI writes enabled")?;
        }
        if frozen.is_none()
            && args
                .holdover_after
                .is_some_and(|start| epoch.elapsed().as_secs_f64() >= start)
            && pending.is_none()
            && Instant::now() >= settle_until
        {
            let center = kalman_center.context("no RF model available for holdover")?;
            ensure!(
                center.3.elapsed().as_secs_f64() < 2.0,
                "RF model stale before holdover"
            );
            let frequency = kalman.x[1] + kalman.x[2] * center.3.elapsed().as_secs_f64();
            frozen_correction(frequency, kalman.x[2], 0.0)?;
            frozen = Some((frequency, kalman.x[2], Instant::now()));
            log_event(
                log,
                epoch,
                "HOLDOVER_MODEL",
                applied,
                0,
                0,
                0,
                "OPEN_LOOP",
                &format!(
                    "natural_ppb={frequency:.12} drift_ppb_s={:.12} frequency_variance={:.12} RF_measurements_validation_only=true",
                    kalman.x[2], kalman.p[1][1]
                ),
            )?;
            log.flush()?;
        }
        if let Some((frequency, drift, start)) = frozen {
            let elapsed = start.elapsed().as_secs_f64();
            if elapsed >= 60.0 && pending.is_none() {
                log_event(
                    log,
                    epoch,
                    "HOLDOVER_END",
                    applied,
                    0,
                    0,
                    0,
                    "STOPPED",
                    "60s frozen model complete",
                )?;
                break;
            }
            let tick = elapsed.floor() as u64;
            if last_holdover_tick != Some(tick)
                && pending.is_none()
                && Instant::now() >= settle_until
            {
                let target_code = code(frozen_correction(frequency, drift, elapsed)?);
                last_holdover_tick = Some(tick);
                if target_code != applied {
                    let id = watermark.checked_add(1).context("request IDs exhausted")?;
                    let req = ExactRequest {
                        op: Operation::Absolute,
                        id,
                        value_code: target_code,
                    };
                    send_live(port, req)?;
                    pending = Some(Pending {
                        request: req,
                        sent: Instant::now(),
                        phase: true,
                    });
                    last_command = Some(Instant::now());
                    log_event(
                        log,
                        epoch,
                        "REQUEST",
                        applied,
                        id,
                        0,
                        0,
                        "OPEN_LOOP",
                        &format!("holdover target_code={target_code} elapsed_s={elapsed:.6}"),
                    )?;
                }
            }
        }

        if status_ready && status_stale.elapsed() > Duration::from_secs(2) {
            status_ready = false;
            discard_observations(
                &mut samples,
                &mut tracker,
                &mut pi,
                &mut last_pi_center,
                &mut lock,
                &mut frequency_good,
            );
            log_event(
                log,
                epoch,
                "STATUS_STALE",
                applied,
                0,
                0,
                0,
                "HOLDOVER",
                "receiver status older than two seconds",
            )?;
        }
        if let Some(p) = &pending {
            ensure!(
                p.sent.elapsed() < ACK_TIMEOUT,
                "live clock acknowledgment timeout for request {}",
                p.request.id
            );
        }
        ensure!(
            last_data.elapsed() < Duration::from_secs(3),
            "no received stream for three seconds"
        );
        if !saw_indexed {
            ensure!(
                epoch.elapsed() < Duration::from_secs(8),
                "indexed IQ not received; check RX firmware and p framing"
            );
        }
        let n = match port.read(&mut bytes) {
            Ok(0) => bail!("receiver port closed"),
            Ok(n) => {
                last_data = Instant::now();
                n
            }
            Err(e) if matches!(e.kind(), ErrorKind::TimedOut | ErrorKind::WouldBlock) => continue,
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(e) => return Err(e.into()),
        };
        if let Some(raw) = raw_stream.as_mut() {
            raw.write_all(&bytes[..n])?;
        }
        let mut frames = Vec::new();
        outer.push(&bytes[..n], |f| frames.push(f));
        for f in frames {
            if outer_seq.is_some_and(|s| f.seq != s.wrapping_add(1)) {
                samples.clear();
                tracker.reset();
                pi = None;
                lock.invalidate();
                frequency_good = 0;
                inner = FrameParser::default();
                log_event(
                    log,
                    epoch,
                    "OUTER_GAP",
                    applied,
                    0,
                    0,
                    0,
                    "HOLDOVER",
                    "outer transport sequence discontinuity",
                )?;
            }
            outer_seq = Some(f.seq);
            if f.kind == b'K' {
                let p = pending
                    .take()
                    .context("unsolicited live clock acknowledgment")?;
                ensure!(
                    f.version == 1 && f.payload.len() == 40,
                    "invalid live clock acknowledgment frame"
                );
                let reply = ExactResponse::decode(&f.payload[..24])
                    .map_err(|e| anyhow::anyhow!("invalid live acknowledgment: {e:?}"))?;
                validate_reply(p.request, reply)?;
                let before = u64::from_le_bytes(f.payload[24..32].try_into()?);
                let after = u64::from_le_bytes(f.payload[32..40].try_into()?);
                ensure!(after >= before, "STM timestamp moved backward");
                applied = reply.programmed_code;
                watermark = reply.watermark;
                // ACK timing gates further commands, not phase observation; measured transients remain in qualification.
                settle_until = Instant::now()
                    + Duration::from_secs_f64(if p.phase {
                        args.phase_settle_ms / 1000.0
                    } else {
                        0.5
                    });
                if !p.phase {
                    samples.clear();
                    lock.invalidate();
                }
                log_event(
                    log,
                    epoch,
                    "ACK",
                    applied,
                    reply.id,
                    before,
                    after,
                    "SETTLING",
                    "STM write bracket; not an ESP sample timestamp",
                )?;
                continue;
            }
            ensure!(
                f.kind == b'B' && f.version == 1,
                "expected framed SPI data, got kind {} version {}",
                f.kind,
                f.version
            );
            let mut inner_frames = Vec::new();
            inner.push(&f.payload, |frame| inner_frames.push(frame));
            for frame in inner_frames {
                if frame.kind == KIND_STATUS {
                    let w = status_words(&frame.payload);
                    ensure!(w.len() >= 16, "short receiver status");
                    ensure!(w[1] == 0, "receiver radio failure {}", w[1]);
                    let ready = w[0].abs_diff(nominal_rx_lo(args.rx_lo).round() as u32) <= 1
                        && w[5] == args.gain
                        && w[13] == SAMPLE_RATE as u32;
                    let now = [w[8], w[9], w[10], w[14]];
                    if counters.is_some_and(|old| old != now) {
                        samples.clear();
                        tracker.reset();
                        pi = None;
                        lock.invalidate();
                        frequency_good = 0;
                        log_event(
                            log,
                            epoch,
                            "RX_GAP",
                            applied,
                            0,
                            0,
                            0,
                            "HOLDOVER",
                            "receiver loss counters changed",
                        )?;
                    }
                    counters = Some(now);
                    if !ready {
                        discard_observations(
                            &mut samples,
                            &mut tracker,
                            &mut pi,
                            &mut last_pi_center,
                            &mut lock,
                            &mut frequency_good,
                        );
                        if status_ready {
                            log_event(
                                log,
                                epoch,
                                "STATUS_MISMATCH",
                                applied,
                                0,
                                0,
                                0,
                                "HOLDOVER",
                                "receiver LO, gain or sample rate does not match",
                            )?;
                        }
                    }
                    status_ready = ready;
                    status_stale = Instant::now();
                    continue;
                }
                if ![KIND_IQ, KIND_IQ12].contains(&frame.kind) {
                    continue;
                }
                if frame.version != 2 {
                    continue;
                }
                saw_indexed = true;
                let (meta, iq) = frame.indexed_iq()?;
                let known_gap = next_sample.is_some_and(|n| meta.first_sample != n);
                let seq_gap = inner_seq.is_some_and(|s| frame.seq != s.wrapping_add(1));
                inner_seq = Some(frame.seq);
                if meta.segment != segment || meta.flags != 0 || known_gap || seq_gap {
                    if let Some(chirp) = chirp.as_mut() {
                        chirp.reset();
                    }
                    samples.clear();
                    lock.invalidate();
                    if meta.segment != segment || meta.flags != 0 {
                        tracker.reset();
                        pi = None;
                        frequency_good = 0;
                    }
                    if known_gap || seq_gap {
                        log_event(
                            log,
                            epoch,
                            "SAMPLE_GAP",
                            applied,
                            0,
                            0,
                            0,
                            "HOLDOVER",
                            "indexed sample or IQ frame gap",
                        )?;
                    }
                }
                segment = meta.segment;
                next_sample = meta.first_sample.checked_add(iq.len() as u64);
                ensure!(next_sample.is_some(), "sample index overflow");
                if !status_ready
                    || status_stale.elapsed() > Duration::from_secs(2)
                    || meta.flags & 2 != 0
                {
                    // Sample coordinates advance even when IQ is unusable; discard the old partial window.
                    discard_observations(
                        &mut samples,
                        &mut tracker,
                        &mut pi,
                        &mut last_pi_center,
                        &mut lock,
                        &mut frequency_good,
                    );
                    continue;
                }
                // Continue estimates through actuation; qualification and subsequent commands are gated below.
                for (i, pair) in iq.into_iter().enumerate() {
                    if samples.is_empty() {
                        window_first = meta.first_sample + i as u64;
                    }
                    samples.push([pair[0] as f64, pair[1] as f64]);
                    if samples.len() < window_samples {
                        continue;
                    }
                    let measured = match chirp.as_mut() {
                        Some(chirp) => chirp.estimate(&samples, window_first),
                        None => estimator.estimate(&samples, window_first),
                    };
                    samples.clear();
                    let m = match measured {
                        Ok(m) => m,
                        Err(e) => {
                            tracker.reset();
                            pi = None;
                            lock.invalidate();
                            frequency_good = 0;
                            log_event(
                                log,
                                epoch,
                                "REJECT",
                                applied,
                                0,
                                0,
                                0,
                                "HOLDOVER",
                                &format!("{e:?}"),
                            )?;
                            continue;
                        }
                    };
                    valid_windows += 1;
                    let err = relative_error_ppb(args.pilot_hz, m.residual_hz)
                        .map_err(|e| anyhow::anyhow!("frequency model: {e:?}"))?;
                    let fresh = port.bytes_to_read()? <= MAX_HOST_BACKLOG_BYTES;
                    let settled = Instant::now() >= settle_until && pending.is_none() && fresh;
                    let mut phase_error = None;
                    let mut state = "FREQUENCY_ACQUIRE";
                    if m.residual_hz.abs() < 0.5 && settled {
                        frequency_good += 1;
                    } else if pi.is_none() {
                        frequency_good = 0;
                    }
                    if !args.control
                        || frequency_good >= 3
                        || pi.is_some()
                        || (args.kalman && kalman.is_initialized())
                    {
                        match tracker.observe(segment, m) {
                            Ok(t) => {
                                phase_error = Some(t.target_error_rad);
                                if t.elapsed_s == 0.0 {
                                    kalman_origin_pending = true;
                                }
                                if args.control && pi.is_none() {
                                    last_pi_center = None;
                                    pi = Some(
                                        PhasePi::new(PiConfig {
                                            kp_ppb_per_rad: args.kp,
                                            ki_ppb_per_rad_second: args.ki,
                                            equilibrium_ppb: ppb(applied),
                                            maximum_absolute_ppb: 1000.0,
                                            maximum_step_ppb: maximum_phase_step_ppb,
                                        })
                                        .map_err(|e| anyhow::anyhow!("PI configuration: {e:?}"))?,
                                    );
                                }
                                // Continuous corrections may qualify, but queued old data may not.
                                if t.known_gap_samples == 0 && fresh {
                                    state = match lock.observe(
                                        t.target_error_rad,
                                        0.0,
                                        m.samples as f64 / SAMPLE_RATE,
                                    ) {
                                        LockState::Locked => {
                                            lock_windows += 1;
                                            "LOCKED_COHERENT"
                                        }
                                        LockState::Qualifying => "QUALIFYING",
                                        _ => "PHASE_ACQUIRE",
                                    };
                                } else {
                                    lock.invalidate();
                                    state = if fresh { "SETTLING" } else { "HOLDOVER" };
                                }
                                if args.control && hold_started.is_none()
                                    && !args.kalman
                                    && settled
                                    && t.elapsed_s > 0.0
                                    && last_command.is_none_or(|v| {
                                        v.elapsed()
                                            >= Duration::from_secs_f64(args.update_ms / 1000.0)
                                    })
                                {
                                    if let Some(controller) = &mut pi {
                                        let control_dt = match last_pi_center {
                                            Some((old_segment, first, len))
                                                if old_segment == segment
                                                    && m.first_sample >= first =>
                                            {
                                                ((m.first_sample - first) as f64
                                                    + (m.samples as f64 - len as f64) * 0.5)
                                                    / SAMPLE_RATE
                                            }
                                            _ => t.elapsed_s,
                                        };
                                        last_pi_center = Some((segment, m.first_sample, m.samples));
                                        let (control_error, forecast, forecast_limited) =
                                            predict_control_error(
                                                t.target_error_rad,
                                                m.residual_hz,
                                                args.phase_predict_ms,
                                            );
                                        let target = controller
                                            .update(control_error, control_dt, ppb(applied))
                                            .map_err(|e| anyhow::anyhow!("PI update: {e:?}"))?;
                                        let target_code = code(target.ppb);
                                        if target_code != applied {
                                            let id = watermark
                                                .checked_add(1)
                                                .context("request IDs exhausted")?;
                                            let req = ExactRequest {
                                                op: Operation::Absolute,
                                                id,
                                                value_code: target_code,
                                            };
                                            send_live(port, req)?;
                                            pending = Some(Pending {
                                                request: req,
                                                sent: Instant::now(),
                                                phase: true,
                                            });
                                            last_command = Some(Instant::now());
                                            log_event(
                                                log,
                                                epoch,
                                                "REQUEST",
                                                applied,
                                                id,
                                                0,
                                                0,
                                                "SETTLING",
                                                &format!(
                                                    "phase target_code={target_code} limited={} measured_error_rad={:.9} control_error_rad={control_error:.9} forecast_rad={forecast:.9} forecast_limited={forecast_limited}",
                                                    target.limited, t.target_error_rad
                                                ),
                                            )?;
                                        }
                                    }
                                }
                            }
                            Err(e) => {
                                pi = None;
                                frequency_good = 0;
                                lock.invalidate();
                                state = "HOLDOVER";
                                log_event(
                                    log,
                                    epoch,
                                    "PHASE_RESET",
                                    applied,
                                    0,
                                    0,
                                    0,
                                    state,
                                    &format!("{e:?}"),
                                )?;
                            }
                        }
                    }
                    if args.kalman
                        && frozen.is_none()
                        && settled
                        && let Some(phase_rad) = phase_error
                    {
                        let now = Instant::now();
                        let dt = match kalman_center {
                            Some((old_segment, first, len, _))
                                if old_segment == segment && m.first_sample >= first =>
                            {
                                ((m.first_sample - first) as f64
                                    + (m.samples as f64 - len as f64) * 0.5)
                                    / SAMPLE_RATE
                            }
                            Some((_, _, _, old_host)) => now.duration_since(old_host).as_secs_f64(),
                            None => 0.0,
                        };
                        if kalman_origin_pending {
                            log_event(
                                log,
                                epoch,
                                "KALMAN_REBASE",
                                applied,
                                0,
                                0,
                                0,
                                "REACQUIRING",
                                "new RF phase origin; natural frequency and drift retained",
                            )?;
                        }
                        kalman
                            .observe(
                                dt,
                                phase_rad / std::f64::consts::TAU / args.pilot_hz * 1e9,
                                err,
                                ppb(applied),
                                kalman_origin_pending,
                            )
                            .map_err(anyhow::Error::msg)?;
                        kalman_center = Some((segment, m.first_sample, m.samples, now));
                        kalman_origin_pending = false;
                        if last_kalman_update.is_none_or(|v| {
                            v.elapsed() >= Duration::from_secs_f64(args.update_ms / 1000.0)
                        }) {
                            let control_dt = last_kalman_update
                                .map_or(0.0, |v| v.elapsed().as_secs_f64())
                                .min(1.0);
                            last_kalman_update = Some(now);
                            let target = kalman.target(control_dt, ppb(applied));
                            ensure!(
                                target.is_finite() && target.abs() < 20.0,
                                "Kalman correction exceeds bench envelope"
                            );
                            let target_code = code(target.clamp(
                                ppb(applied) - maximum_phase_step_ppb,
                                ppb(applied) + maximum_phase_step_ppb,
                            ));
                            log_event(
                                log,
                                epoch,
                                "KALMAN",
                                applied,
                                0,
                                0,
                                0,
                                "ESTIMATING",
                                &format!(
                                    "phase_ns={:.9} natural_ppb={:.9} drift_ppb_s={:.9} innovation_ns={:.9} frequency_variance={:.12} target_code={target_code} rebased_phase_not_absolute=true",
                                    kalman.x[0],
                                    kalman.x[1],
                                    kalman.x[2],
                                    kalman.innovation_ns,
                                    kalman.p[1][1]
                                ),
                            )?;
                            if target_code != applied {
                                let id =
                                    watermark.checked_add(1).context("request IDs exhausted")?;
                                let req = ExactRequest {
                                    op: Operation::Absolute,
                                    id,
                                    value_code: target_code,
                                };
                                send_live(port, req)?;
                                pending = Some(Pending {
                                    request: req,
                                    sent: Instant::now(),
                                    phase: true,
                                });
                                last_command = Some(Instant::now());
                                log_event(
                                    log,
                                    epoch,
                                    "REQUEST",
                                    applied,
                                    id,
                                    0,
                                    0,
                                    "SETTLING",
                                    &format!("kalman target_code={target_code}"),
                                )?;
                            }
                        }
                    }
                    if args.control && hold_started.is_none()
                        && frozen.is_none()
                        && !(args.kalman && kalman.is_initialized())
                        && pi.is_none()
                        && settled
                        && m.residual_hz.abs() >= 0.5
                        && last_command.is_none_or(|v| {
                            v.elapsed() >= Duration::from_secs_f64(args.update_ms / 1000.0)
                        })
                    {
                        let delta = (-0.5 * err).clamp(-100.0, 100.0);
                        let requested = ppb(applied) + delta;
                        ensure!(
                            requested.abs() <= 1000.0,
                            "frequency correction exceeds ±1000 ppb actuator range"
                        );
                        let target_code = code(requested);
                        if target_code != applied {
                            let id = watermark.checked_add(1).context("request IDs exhausted")?;
                            let req = ExactRequest {
                                op: Operation::Absolute,
                                id,
                                value_code: target_code,
                            };
                            send_live(port, req)?;
                            pending = Some(Pending {
                                request: req,
                                sent: Instant::now(),
                                phase: false,
                            });
                            last_command = Some(Instant::now());
                            tracker.reset();
                            lock.invalidate();
                            frequency_good = 0;
                            log_event(
                                log,
                                epoch,
                                "REQUEST",
                                applied,
                                id,
                                0,
                                0,
                                "SETTLING",
                                &format!("frequency target_code={target_code}"),
                            )?;
                        }
                    }
                    let phase_text = phase_error.map_or_else(String::new, |x| format!("{x:.9}"));
                    let observed_bound = phase_error.map_or_else(String::new, |x| {
                        format!("{:.9}", m.observed_phase_bound_rad(x))
                    });
                    let raw_warning = phase_error.map_or_else(String::new, |x| {
                        (m.observed_phase_bound_rad(x) >= args.phase_limit_deg.to_radians())
                            .to_string()
                    });
                    let phase_min = m.phase_min_from_center_rad;
                    let phase_max = m.phase_max_from_center_rad;
                    let peak = m.phase_peak_rad;
                    let waveform_detail = chirp.as_ref().map_or_else(String::new, |c| {
                        format!("chirp_delay_samples={:.6}", c.delay_samples)
                    });
                    writeln!(
                        log,
                        "{:.6},MEASURE,{segment},{},{},{:.9},{:.9},{err:.9},{:.9},{phase_text},{:.9},{:.3},{applied},,,,{state},{waveform_detail},{peak:.9},{observed_bound},{phase_min:.9},{phase_max:.9},{raw_warning}",
                        epoch.elapsed().as_secs_f64(),
                        m.first_sample,
                        m.samples,
                        m.beat_hz,
                        m.residual_hz,
                        m.phase_rad,
                        m.phase_rms_rad,
                        m.snr_db
                    )?;
                    if last_diag.elapsed() >= Duration::from_secs(1) {
                        eprintln!(
                            "{state} residual={:+.3} Hz error={:+.3} ppb phase={} deg SNR={:.1} dB DFC={applied}",
                            m.residual_hz,
                            err,
                            phase_error
                                .map_or_else(|| "?".into(), |v| format!("{:+.2}", v.to_degrees())),
                            m.snr_db
                        );
                        log.flush()?;
                        last_diag = Instant::now();
                    }
                }
            }
        }
    }
    let interrupted = STOP.load(Ordering::Relaxed);
    ensure!(
        interrupted || valid_windows > 0,
        "no valid pilot windows; inspect REJECT and receiver status in CSV"
    );
    log_event(
        log,
        epoch,
        if interrupted {
            "INTERRUPTED"
        } else {
            "COMPLETE"
        },
        applied,
        watermark,
        0,
        0,
        "STOPPED",
        &format!(
            "valid_windows={valid_windows} coherent_locked_windows={lock_windows}; lock uses coherent window-center phase error; raw sample excursions remain a separate diagnostic; empirical, not calibrated uncertainty"
        ),
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn coherent_lock_survives_raw_spikes_but_resets_on_coherent_error() {
        let mut iq: Vec<_> = (0..5000)
            .map(|i| {
                let phase = std::f64::consts::TAU * 20000.0 * i as f64 / SAMPLE_RATE
                    + if i == 123 { 0.3 } else { 0.0 };
                [1000.0 * phase.cos(), 1000.0 * phase.sin()]
            })
            .collect();
        let m = PilotEstimator::new(EstimatorConfig::default())
            .unwrap()
            .estimate(&iq, 0)
            .unwrap();
        assert!(m.observed_phase_bound_rad(m.phase_rad) > 10_f64.to_radians());
        let mut lock = LockMonitor::new(10_f64.to_radians(), 10.0).unwrap();
        for _ in 0..499 {
            assert_ne!(lock.observe(m.phase_rad, 0.0, 0.02), LockState::Locked);
        }
        lock.observe(m.phase_rad, 0.0, 0.02);
        assert_eq!(lock.observe(m.phase_rad, 0.0, 0.02), LockState::Locked);
        assert_eq!(
            lock.observe(11_f64.to_radians(), 0.0, 0.02),
            LockState::Acquiring
        );
        assert_eq!(lock.observe(f64::NAN, 0.0, 0.02), LockState::Holdover);
        iq[123] = [f64::NAN, 0.0];
        assert!(
            PilotEstimator::new(EstimatorConfig::default())
                .unwrap()
                .estimate(&iq, 0)
                .is_err()
        );
    }

    #[test]
    fn unusable_iq_discards_partial_window_and_all_qualification() {
        let mut samples = vec![[1.0, 0.0]; 17];
        let mut tracker = PhaseTracker::new(TrackerConfig {
            sample_rate_hz: SAMPLE_RATE,
            maximum_gap_s: 0.05,
            prediction_error_hz: 1.0,
            innovation_limit_rad: 0.75,
        })
        .unwrap();
        tracker.set_target(1.0).unwrap();
        let mut pi = Some(
            PhasePi::new(PiConfig {
                kp_ppb_per_rad: 0.1,
                ki_ppb_per_rad_second: 0.02,
                equilibrium_ppb: 0.0,
                maximum_absolute_ppb: 1000.0,
                maximum_step_ppb: 1.0,
            })
            .unwrap(),
        );
        let mut center = Some((1, 0, 17));
        let mut lock = LockMonitor::new(0.1, 10.0).unwrap();
        assert_eq!(lock.observe(0.0, 0.0, 10.0), LockState::Locked);
        let mut frequency_good = 3;

        discard_observations(
            &mut samples,
            &mut tracker,
            &mut pi,
            &mut center,
            &mut lock,
            &mut frequency_good,
        );
        assert!(samples.is_empty());
        assert!(pi.is_none());
        assert!(center.is_none());
        assert_eq!(frequency_good, 0);
        assert_eq!(lock.state(), LockState::Holdover);
        assert_eq!(lock.observe(0.0, 0.0, 0.1), LockState::Qualifying);

        let iq: Vec<_> = (0..1000)
            .map(|i| {
                let phase = std::f64::consts::TAU * 20_000.0 * i as f64 / SAMPLE_RATE;
                [phase.cos(), phase.sin()]
            })
            .collect();
        let measurement = PilotEstimator::new(EstimatorConfig::default())
            .unwrap()
            .estimate(&iq, 10_000)
            .unwrap();
        let phase = tracker.observe(1, measurement).unwrap();
        assert_eq!(phase.target_error_rad, 0.0);
        assert_eq!(phase.elapsed_s, 0.0);
    }

    #[test]
    fn frozen_prediction_has_no_observation_input_and_is_bounded() {
        assert!((frozen_correction(5.0, 0.001, 10.0).unwrap() + 5.0101).abs() < 1e-12);
        assert!(frozen_correction(5.0, f64::NAN, 1.0).is_err());
        assert!(frozen_correction(19.9, 0.01, 60.0).is_err());
        let args = [
            "phaselock",
            "--rx",
            "test",
            "--pilot-hz",
            "2441000000",
            "--rx-lo",
            "2441020000",
            "--out",
            "test.csv",
            "--holdover-after",
            "180",
        ];
        assert!(Args::try_parse_from(args).is_err());
        let mut valid = args.to_vec();
        valid.extend(["--kalman", "--control", "--seconds", "245"]);
        assert!(Args::try_parse_from(valid).unwrap().validate().is_ok());
    }

    #[test]
    fn kalman_requires_explicit_control() {
        let mut args = vec![
            "phaselock",
            "--rx",
            "test",
            "--pilot-hz",
            "2441000000",
            "--rx-lo",
            "2441020000",
            "--out",
            "test.csv",
            "--kalman",
        ];
        assert!(Args::try_parse_from(&args).is_err());
        args.push("--control");
        let parsed = Args::try_parse_from(&args).unwrap();
        assert!(parsed.kalman && parsed.control);
        assert!(parsed.validate().is_ok());
    }

    #[test]
    fn monitor_is_default_and_arguments_are_bounded() {
        let args = Args::try_parse_from([
            "phaselock",
            "--rx",
            "test",
            "--pilot-hz",
            "2441000000",
            "--rx-lo",
            "2441020000",
            "--out",
            "test.csv",
        ])
        .unwrap();
        assert!(!args.control);
        assert!(!args.kalman);
        assert!(args.raw_stream.is_none());
        assert_eq!(args.update_ms, 200.0);
        assert!(args.validate().is_ok());
        let bad = Args {
            window_ms: 0.0,
            ..args
        };
        assert!(bad.validate().is_err());
    }
    #[test]
    fn cadence_bounds_and_prediction_interval() {
        let mut args = Args::try_parse_from([
            "phaselock",
            "--rx",
            "test",
            "--pilot-hz",
            "2441000000",
            "--rx-lo",
            "2441020000",
            "--out",
            "test.csv",
            "--window-ms",
            "20",
            "--update-ms",
            "50",
            "--phase-settle-ms",
            "20",
        ])
        .unwrap();
        assert!(args.validate().is_ok());
        let fast = maximum_phase_step(&args);
        args.update_ms = 1000.0;
        assert!(args.validate().is_ok());
        assert!(maximum_phase_step(&args) < fast);
        args.update_ms = 19.0;
        assert!(args.validate().is_err());
        args.update_ms = 1001.0;
        assert!(args.validate().is_err());
    }
    #[test]
    fn phase_prediction_is_signed_bounded_and_optional() {
        let measured = 0.07;
        assert_eq!(
            predict_control_error(measured, 10.0, 0.0),
            (measured, 0.0, false)
        );
        let (positive, forecast, limited) = predict_control_error(measured, 0.25, 20.0);
        assert!((forecast - std::f64::consts::TAU * 0.25 * 0.02).abs() < 1e-12);
        assert!((positive - measured - forecast).abs() < 1e-12);
        assert!(!limited);
        assert!(predict_control_error(measured, -0.25, 20.0).0 < measured);
        assert_eq!(
            predict_control_error(measured, 1000.0, 50.0),
            (measured + 0.5, 0.5, true)
        );
        let mut args = Args::try_parse_from([
            "phaselock",
            "--rx",
            "test",
            "--pilot-hz",
            "2441000000",
            "--rx-lo",
            "2441020000",
            "--out",
            "test.csv",
        ])
        .unwrap();
        assert_eq!(args.phase_predict_ms, 0.0);
        args.phase_predict_ms = 50.0;
        assert!(args.validate().is_ok());
        args.phase_predict_ms = 50.1;
        assert!(args.validate().is_err());
        args.phase_predict_ms = f64::NAN;
        assert!(args.validate().is_err());
    }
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
    fn exact_code_and_rx_frequency_are_not_integer_ppb_or_requested_hz() {
        assert!((ppb(1) - 0.002980232).abs() < 1e-9);
        assert_eq!(code(ppb(12345)), 12345);
        assert!(nominal_rx_lo(2_441_020_000) != 2_441_020_000.0);
    }
}
