//! macOS capture + encode loop: ScreenCaptureKit (crop, scale, NV12 on the GPU) ->
//! VideoToolbox low-latency H.264. Same commands, geometry, pacing and wire format as Windows.
//!
//! Coordinates: the add-on sends the area in global screen pixels, like on Windows. ScreenCaptureKit
//! works in points, so the area is divided by the display's backing scale (2 on Retina).

use super::*;
use crate::macos::{DisplayInfo, ScreenCapture, VtEncoder, find_display, points_rect};

/// Frames handed to VideoToolbox but not out yet. Two keeps the encoder busy without queueing.
const MAX_IN_FLIGHT: usize = 2;

struct Session {
    capture: ScreenCapture,
    encoder: VtEncoder,
    display: DisplayInfo,
    output: (u32, u32),
    bitrate: u32,
    crop: (i32, i32, i32, i32),
}

pub(super) fn pipeline(
    shared: &Arc<Mutex<Shared>>,
    stats: &Arc<Mutex<Stats>>,
    running: &Arc<AtomicBool>,
    socket: &UdpSocket,
    epoch: Instant,
) -> Result<(), String> {
    let mut session: Option<Session> = None;
    let mut ready_sent = false;
    let mut outstanding: VecDeque<(Instant, u64)> = VecDeque::new();
    let mut frame_id = 0u32;
    let mut last_sequence = 0u64;
    let mut last_submit = Instant::now() - Duration::from_secs(1);
    let mut sealer: Option<(protocol::Sealer, [u8; 32])> = None;
    let mut idle_since: Option<Instant> = None;

    while running.load(Ordering::Relaxed) {
        let (area, key, fps, bitrate_cfg, max_edge, view, targets, force_key) = {
            let mut sh = shared.lock().unwrap();
            let now = Instant::now();
            let expired: Vec<SocketAddr> =
                sh.subscribers.iter().filter(|(_, s)| now - s.last_seen > SUBSCRIBER_TIMEOUT).map(|(a, _)| *a).collect();
            for addr in expired {
                sh.subscribers.remove(&addr);
                sh.event(format!("subscriber {addr} expired"));
            }
            let view = sh.subscribers.values().max_by_key(|s| s.last_seen).map(|s| (s.width, s.height, s.width_fill));
            let targets: Vec<SocketAddr> = sh.subscribers.keys().copied().collect();
            let force = std::mem::take(&mut sh.keyframe_requested);
            (sh.area, sh.key, sh.fps, sh.bitrate_kbps, sh.max_long_edge, view, targets, force)
        };
        let (Some(area), Some(key)) = (area, key) else {
            std::thread::sleep(Duration::from_millis(30));
            continue;
        };
        if sealer.as_ref().is_none_or(|(_, k)| *k != key) {
            sealer = Some((protocol::Sealer::with_random_epoch(&key), key));
        }
        let seal = &sealer.as_ref().unwrap().0;
        if targets.is_empty() {
            let since = *idle_since.get_or_insert_with(Instant::now);
            if since.elapsed() >= IDLE_SESSION_KEEP && session.take().is_some() {
                outstanding.clear();
                shared.lock().unwrap().event("session closed (no phone for 10 s)".into());
            }
            std::thread::sleep(Duration::from_millis(30));
            continue;
        }
        if idle_since.take().is_some() {
            shared.lock().unwrap().keyframe_requested = true;
        }

        let g = match view {
            Some((w, h, true)) if w > 0 && h > 0 => geometry::width_fill(area.width, area.height, w, h, max_edge)
                .unwrap_or_else(|| geometry::contain(area.width, area.height, max_edge)),
            _ => geometry::contain(area.width, area.height, max_edge),
        };
        let g = geometry::even(g);
        let output = (g.output_width as u32, g.output_height as u32);
        let bitrate = if bitrate_cfg > 0 {
            bitrate_cfg
        } else {
            ((output.0 as f64 * output.1 as f64 * fps as f64 * 0.1 / 1000.0) as u32).clamp(1500, 25000)
        };
        let crop = (area.left + g.crop_left, area.top + g.crop_top, g.crop_width, g.crop_height);

        let needs_new = match &session {
            None => true,
            Some(s) => {
                let f = s.display.frame;
                let center = ((area.left + area.width / 2) as f64 / s.display.scale, (area.top + area.height / 2) as f64 / s.display.scale);
                s.output != output
                    || s.bitrate != bitrate
                    || !(center.0 >= f.origin.x && center.0 < f.origin.x + f.size.width && center.1 >= f.origin.y && center.1 < f.origin.y + f.size.height)
            }
        };
        if needs_new {
            session = None;
            outstanding.clear();
            match open_session(area, crop, output, fps, bitrate) {
                Ok(s) => {
                    let mut st = stats.lock().unwrap();
                    st.encoder = s.encoder.name.clone();
                    st.adapter = String::new();
                    st.width = output.0;
                    st.height = output.1;
                    st.bitrate_kbps = bitrate;
                    st.restarts += 1;
                    drop(st);
                    shared.lock().unwrap().event(format!("encoder start {}x{} {} kbit/s", output.0, output.1, bitrate));
                    if !ready_sent {
                        emit(json!({"event": "ready", "protocol": protocol::PROTOCOL_ID, "encoder": s.encoder.name}));
                        ready_sent = true;
                    }
                    last_sequence = 0;
                    session = Some(s);
                }
                Err(e) => {
                    stats.lock().unwrap().last_error = Some(e.clone());
                    emit(json!({"event": "error", "message": e}));
                    std::thread::sleep(Duration::from_millis(1000));
                    continue;
                }
            }
        }
        let s = session.as_mut().unwrap();
        if s.crop != crop {
            // The camera frame moved on screen: move the capture rectangle, keep the stream.
            let rect = points_rect(&s.display, crop.0 as f64, crop.1 as f64, crop.2 as f64, crop.3 as f64);
            if let Err(e) = s.capture.set_source(rect) {
                shared.lock().unwrap().event(format!("capture move failed: {e}"));
            }
            s.crop = crop;
        }
        let force_key = force_key || needs_new;

        // 1. Send every frame VideoToolbox has finished.
        let wait = if outstanding.len() >= MAX_IN_FLIGHT { Duration::from_millis(20) } else { Duration::ZERO };
        let mut first = true;
        loop {
            let frame = if first && !wait.is_zero() { s.encoder.recv_timeout(wait) } else { s.encoder.try_recv() };
            first = false;
            let Some(frame) = frame else { break };
            let (submitted, pts_us) = outstanding.pop_front().unwrap_or((Instant::now(), 0));
            let packets = seal.packetize(&frame.data, frame_id, frame.keyframe, pts_us);
            frame_id = frame_id.wrapping_add(1);
            for addr in &targets {
                for packet in &packets {
                    let _ = socket.send_to(packet, addr);
                }
            }
            let mut st = stats.lock().unwrap();
            push(&mut st.encode_samples, submitted.elapsed().as_secs_f64() * 1000.0, 60);
            st.frames += 1;
            st.window_frames += 1;
            st.window_bytes += frame.data.len() as u64;
        }

        // 2. Feed the encoder with the newest captured frame.
        if outstanding.len() < MAX_IN_FLIGHT {
            let sequence = s.capture.slot.sequence.load(Ordering::Relaxed);
            let dirty = sequence != last_sequence;
            let since = last_submit.elapsed();
            let min_interval = Duration::from_secs_f64(0.8 / fps as f64);
            if (dirty && since >= min_interval) || since >= STATIC_REFRESH || force_key {
                if let Some(image) = s.capture.slot.latest() {
                    s.encoder.encode(&image, force_key)?;
                    outstanding.push_back((Instant::now(), epoch.elapsed().as_micros() as u64));
                    last_sequence = sequence;
                    last_submit = Instant::now();
                } else if force_key {
                    shared.lock().unwrap().keyframe_requested = true;
                }
            } else {
                std::thread::sleep(Duration::from_millis(1));
            }
        }
    }
    Ok(())
}

fn open_session(area: Area, crop: (i32, i32, i32, i32), output: (u32, u32), fps: u32, bitrate: u32) -> Result<Session, String> {
    // Find the display from the area's centre; points = pixels / scale of that display.
    let guess = find_display(((area.left + area.width / 2) as f64, (area.top + area.height / 2) as f64))?;
    let display = if guess.scale > 1.01 {
        find_display(((area.left + area.width / 2) as f64 / guess.scale, (area.top + area.height / 2) as f64 / guess.scale))?
    } else {
        guess
    };
    let rect = points_rect(&display, crop.0 as f64, crop.1 as f64, crop.2 as f64, crop.3 as f64);
    let capture = ScreenCapture::new(&display, rect, output.0, output.1, fps)?;
    let encoder = VtEncoder::new(output.0, output.1, fps, bitrate)?;
    Ok(Session { capture, encoder, display, output, bitrate, crop })
}
