//! The streaming process the add-on starts.
//!
//! stdin, one JSON object per line (from the add-on, never from the network):
//!   {"cmd":"configure","area":{"left":0,"top":0,"width":1280,"height":720},"fps":60,"bitrate_kbps":0,"max_long_edge":1920,"key":"<64 hex>"}
//!   (the key arrives only through this local pipe; nothing is sent until it is set)
//!   {"cmd":"subscribe","ip":"192.168.0.5","port":43833,"w":2340,"h":1080,"fit":"contain","need_keyframe":false,"stats":{...}}
//!   {"cmd":"unsubscribe","ip":"192.168.0.5","port":43833}
//!   {"cmd":"stop"}
//! stdout, one JSON object per line: `ready`, `stats` (every second), `error`.
//! stdin closing (Blender exited) stops the process.
//!
//! This file is platform independent: commands, subscribers, echo/latency stats. The capture +
//! encode loop lives in `pipeline_windows.rs` (DXGI + D3D11 + Media Foundation) or
//! `pipeline_macos.rs` (ScreenCaptureKit + VideoToolbox), both child modules of this one.

#[cfg(windows)]
#[path = "pipeline_windows.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "pipeline_macos.rs"]
mod platform;
#[cfg(not(any(windows, target_os = "macos")))]
mod platform {
    use super::*;
    pub(super) fn pipeline(
        _: &Arc<Mutex<Shared>>, _: &Arc<Mutex<Stats>>, _: &Arc<AtomicBool>, _: &UdpSocket, _: Instant,
    ) -> Result<(), String> {
        Err("no capture engine for this system yet".into())
    }
}

use crate::geometry;
use crate::protocol;
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{HashMap, VecDeque};
use std::io::{BufRead, Write};
use std::net::{SocketAddr, UdpSocket};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const SUBSCRIBER_TIMEOUT: Duration = Duration::from_secs(3);
/// One keyframe per 150 ms at most, for all phones together: short enough that a phone holding
/// its picture after a loss resumes quickly, long enough not to flood Wi-Fi with keyframes.
const KEYFRAME_MIN_INTERVAL: Duration = Duration::from_millis(150);
const STATIC_REFRESH: Duration = Duration::from_millis(500);
/// Keep capture + encoder open this long after the last phone goes quiet, so a short
/// Wi-Fi drop or screen-off resumes instantly instead of reopening the GPU session.
const IDLE_SESSION_KEEP: Duration = Duration::from_secs(10);

#[derive(Deserialize, Clone, Copy, PartialEq, Eq, Debug)]
struct Area {
    left: i32,
    top: i32,
    width: i32,
    height: i32,
}

struct Subscriber {
    last_seen: Instant,
    width: i32,
    height: i32,
    width_fill: bool,
    stats: Value,
}

struct Shared {
    area: Option<Area>,
    key: Option<[u8; 32]>,
    fps: u32,
    bitrate_kbps: u32,
    max_long_edge: i32,
    subscribers: HashMap<SocketAddr, Subscriber>,
    keyframe_requested: bool,
    last_keyframe_request: Instant,
    events: VecDeque<String>,
}

impl Shared {
    fn event(&mut self, text: String) {
        self.events.push_back(text);
        while self.events.len() > 12 {
            self.events.pop_front();
        }
    }
}

#[derive(Default)]
struct Stats {
    encoder: String,
    adapter: String,
    width: u32,
    height: u32,
    bitrate_kbps: u32,
    restarts: u32,
    frames: u64,
    window_frames: u32,
    window_bytes: u64,
    fps: f64,
    kbps: f64,
    encode_samples: VecDeque<f64>,
    echo_samples: VecDeque<f64>,
    phone_samples: VecDeque<f64>,
    last_error: Option<String>,
}

fn push(samples: &mut VecDeque<f64>, value: f64, cap: usize) {
    samples.push_back(value);
    while samples.len() > cap {
        samples.pop_front();
    }
}

fn median(samples: &VecDeque<f64>) -> f64 {
    percentile(samples, 0.5)
}

fn percentile(samples: &VecDeque<f64>, q: f64) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    let mut v: Vec<f64> = samples.iter().copied().collect();
    v.sort_by(|a, b| a.partial_cmp(b).unwrap());
    v[((v.len() as f64 * q) as usize).min(v.len() - 1)]
}

fn emit(value: Value) {
    let mut out = std::io::stdout().lock();
    let _ = writeln!(out, "{value}");
    let _ = out.flush();
}

pub fn run() -> i32 {
    let epoch = Instant::now();
    let shared = Arc::new(Mutex::new(Shared {
        area: None,
        key: None,
        fps: 60,
        bitrate_kbps: 0,
        max_long_edge: 1920,
        subscribers: HashMap::new(),
        keyframe_requested: true,
        last_keyframe_request: Instant::now() - Duration::from_secs(10),
        events: VecDeque::new(),
    }));
    let stats = Arc::new(Mutex::new(Stats::default()));
    let running = Arc::new(AtomicBool::new(true));

    let socket = match video_socket() {
        Ok(s) => s,
        Err(e) => {
            emit(json!({"event": "error", "message": format!("UDP socket: {e}")}));
            return 1;
        }
    };
    let _ = socket.set_read_timeout(Some(Duration::from_millis(200)));

    // Echo receiver: the phone returns 16 bytes per rendered frame.
    {
        let socket = socket.try_clone().expect("socket clone");
        let stats = stats.clone();
        let running = running.clone();
        std::thread::spawn(move || {
            let mut buf = [0u8; 64];
            while running.load(Ordering::Relaxed) {
                if let Ok((n, _)) = socket.recv_from(&mut buf) {
                    if let Some((pts_us, phone_us)) = protocol::parse_echo(&buf[..n]) {
                        let now_us = epoch.elapsed().as_micros() as u64;
                        if now_us >= pts_us {
                            let ms = (now_us - pts_us) as f64 / 1000.0;
                            if ms < 5000.0 {
                                let mut s = stats.lock().unwrap();
                                push(&mut s.echo_samples, ms, 120);
                                push(&mut s.phone_samples, phone_us as f64 / 1000.0, 120);
                            }
                        }
                    }
                }
            }
        });
    }

    // Commands from the add-on.
    {
        let shared = shared.clone();
        let running = running.clone();
        std::thread::spawn(move || {
            let stdin = std::io::stdin();
            for line in stdin.lock().lines() {
                let Ok(line) = line else { break };
                let Ok(cmd) = serde_json::from_str::<Value>(&line) else { continue };
                if !handle_command(&shared, &cmd) {
                    break;
                }
            }
            // `stop`, or stdin closed because Blender exited: leave at once, even if the
            // pipeline is blocked waiting on the encoder.
            running.store(false, Ordering::Relaxed);
            std::process::exit(0);
        });
    }

    // Stats once a second.
    {
        let shared = shared.clone();
        let stats = stats.clone();
        let running = running.clone();
        std::thread::spawn(move || {
            while running.load(Ordering::Relaxed) {
                std::thread::sleep(Duration::from_secs(1));
                let (client, events) = {
                    let sh = shared.lock().unwrap();
                    let client = sh.subscribers.values().max_by_key(|s| s.last_seen).map(|s| s.stats.clone());
                    (client, sh.events.iter().cloned().collect::<Vec<_>>())
                };
                let mut s = stats.lock().unwrap();
                s.fps = s.window_frames as f64;
                s.kbps = s.window_bytes as f64 * 8.0 / 1000.0;
                s.window_frames = 0;
                s.window_bytes = 0;
                emit(json!({
                    "event": "stats",
                    "encoder": s.encoder, "adapter": s.adapter,
                    "frames_encoded": s.frames, "fps": s.fps, "kbps": s.kbps,
                    "encode_ms": median(&s.encode_samples),
                    "width": s.width, "height": s.height, "bitrate_kbps": s.bitrate_kbps,
                    "restarts": s.restarts,
                    "to_screen_ms": median(&s.echo_samples),
                    "to_screen_p95_ms": percentile(&s.echo_samples, 0.95),
                    "phone_receive_to_render_ms": median(&s.phone_samples),
                    "last_error": s.last_error, "events": events,
                    "client": client.unwrap_or(Value::Null),
                }));
            }
        });
    }

    let result = platform::pipeline(&shared, &stats, &running, &socket, epoch);
    running.store(false, Ordering::Relaxed);
    if let Err(e) = result {
        emit(json!({"event": "error", "message": e}));
        return 1;
    }
    0
}

/// UDP socket with a 4 MB send buffer: Windows' default (~64 KB) silently drops the
/// tail of a keyframe burst. DSCP CS5 asks Wi-Fi for the video access category
/// (Windows ignores it without a QoS policy; harmless).
fn video_socket() -> std::io::Result<UdpSocket> {
    use socket2::{Domain, Protocol, Socket, Type};
    let socket = Socket::new(Domain::IPV4, Type::DGRAM, Some(Protocol::UDP))?;
    socket.set_send_buffer_size(4 * 1024 * 1024)?;
    let _ = socket.set_tos_v4(0xA0);
    socket.bind(&"0.0.0.0:0".parse::<SocketAddr>().unwrap().into())?;
    Ok(socket.into())
}

/// Returns false on `stop`.
fn handle_command(shared: &Arc<Mutex<Shared>>, cmd: &Value) -> bool {
    let mut sh = shared.lock().unwrap();
    match cmd.get("cmd").and_then(Value::as_str) {
        Some("configure") => {
            if let Some(area) = cmd.get("area").and_then(|a| serde_json::from_value::<Area>(a.clone()).ok()) {
                if area.width > 0 && area.height > 0 {
                    sh.area = Some(area);
                }
            }
            if let Some(fps) = cmd.get("fps").and_then(Value::as_u64) {
                sh.fps = fps.clamp(1, 240) as u32;
            }
            if let Some(b) = cmd.get("bitrate_kbps").and_then(Value::as_u64) {
                sh.bitrate_kbps = b as u32;
            }
            if let Some(m) = cmd.get("max_long_edge").and_then(Value::as_i64) {
                sh.max_long_edge = m as i32;
            }
            if let Some(key) = cmd.get("key").and_then(Value::as_str).and_then(protocol::parse_key) {
                sh.key = Some(key);
            }
        }
        Some("subscribe") => {
            let ip = cmd.get("ip").and_then(Value::as_str).unwrap_or("");
            let port = cmd.get("port").and_then(Value::as_u64).unwrap_or(0);
            let Ok(addr) = format!("{ip}:{port}").parse::<SocketAddr>() else { return true };
            if port == 0 {
                return true;
            }
            let is_new = !sh.subscribers.contains_key(&addr);
            let entry = sh.subscribers.entry(addr).or_insert(Subscriber {
                last_seen: Instant::now(),
                width: 0,
                height: 0,
                width_fill: false,
                stats: Value::Null,
            });
            entry.last_seen = Instant::now();
            entry.width = cmd.get("w").and_then(Value::as_i64).unwrap_or(0) as i32;
            entry.height = cmd.get("h").and_then(Value::as_i64).unwrap_or(0) as i32;
            entry.width_fill = cmd.get("fit").and_then(Value::as_str) == Some("width_fill");
            if let Some(stats) = cmd.get("stats") {
                entry.stats = stats.clone();
            }
            let wants = is_new || cmd.get("need_keyframe").and_then(Value::as_bool).unwrap_or(false);
            if is_new {
                sh.event(format!("subscriber {addr}"));
            }
            if wants && sh.last_keyframe_request.elapsed() >= KEYFRAME_MIN_INTERVAL {
                sh.last_keyframe_request = Instant::now();
                sh.keyframe_requested = true;
            }
        }
        Some("unsubscribe") => {
            let ip = cmd.get("ip").and_then(Value::as_str).unwrap_or("");
            let port = cmd.get("port").and_then(Value::as_u64).unwrap_or(0);
            if let Ok(addr) = format!("{ip}:{port}").parse::<SocketAddr>() {
                sh.subscribers.remove(&addr);
            }
        }
        Some("stop") => return false,
        _ => {}
    }
    true
}
