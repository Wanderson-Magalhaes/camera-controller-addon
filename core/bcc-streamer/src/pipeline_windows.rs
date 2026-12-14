//! Windows capture + encode loop: DXGI Desktop Duplication -> D3D11 video processor
//! (crop, scale, BGRA->NV12) -> Media Foundation hardware H.264.

use super::*;
use crate::capture::{Acquired, Converter, DesktopCapture, Gpu, find_output};
use crate::encoder::{EncoderConfig, EncoderEvent, MfEncoder, startup};
use windows::Win32::Foundation::RECT;

struct Session {
    capture: DesktopCapture,
    converter: Converter,
    encoder: MfEncoder,
    monitor: RECT,
    output: (u32, u32),
    bitrate: u32,
}

pub(super) fn pipeline(
    shared: &Arc<Mutex<Shared>>,
    stats: &Arc<Mutex<Stats>>,
    running: &Arc<AtomicBool>,
    socket: &UdpSocket,
    epoch: Instant,
) -> Result<(), String> {
    run(shared, stats, running, socket, epoch).map_err(|e| format!("{e:?}"))
}

fn run(
    shared: &Arc<Mutex<Shared>>,
    stats: &Arc<Mutex<Stats>>,
    running: &Arc<AtomicBool>,
    socket: &UdpSocket,
    epoch: Instant,
) -> windows::core::Result<()> {
    unsafe {
        let _ = windows::Win32::System::Com::CoInitializeEx(None, windows::Win32::System::Com::COINIT_MULTITHREADED);
    }
    startup()?;
    let mut session: Option<Session> = None;
    let mut ready_sent = false;
    let mut pending = 0u32;
    let mut outstanding: VecDeque<(Instant, u64)> = VecDeque::new();
    let mut frame_index = 0i64;
    let mut frame_id = 0u32;
    let mut dirty = true;
    let mut last_submit = Instant::now() - Duration::from_secs(1);
    let mut sealer: Option<(protocol::Sealer, [u8; 32])> = None;
    let mut idle_since: Option<Instant> = None;

    while running.load(Ordering::Relaxed) {
        // Snapshot the configuration and the most recent subscriber.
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
            // New random epoch per key: frame ids may restart, nonces never repeat.
            sealer = Some((protocol::Sealer::with_random_epoch(&key), key));
        }
        let seal = &sealer.as_ref().unwrap().0;
        if targets.is_empty() {
            let since = *idle_since.get_or_insert_with(Instant::now);
            if since.elapsed() >= IDLE_SESSION_KEEP && session.take().is_some() {
                pending = 0;
                outstanding.clear();
                shared.lock().unwrap().event("session closed (no phone for 10 s)".into());
            }
            std::thread::sleep(Duration::from_millis(30));
            continue;
        }
        if idle_since.take().is_some() {
            // A phone came back: start it on a keyframe.
            shared.lock().unwrap().keyframe_requested = true;
        }

        // Geometry: the area in monitor pixels, then the client crop/scale.
        let center = (area.left + area.width / 2, area.top + area.height / 2);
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

        let needs_new = match &session {
            None => true,
            Some(s) => {
                s.output != output
                    || s.bitrate != bitrate
                    || !(center.0 >= s.monitor.left && center.0 < s.monitor.right && center.1 >= s.monitor.top && center.1 < s.monitor.bottom)
            }
        };
        if needs_new {
            session = None;
            pending = 0;
            outstanding.clear();
            match open_session(center, output, fps, bitrate) {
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
                    session = Some(s);
                    dirty = true;
                }
                Err(e) => {
                    stats.lock().unwrap().last_error = Some(format!("{e:?}"));
                    emit(json!({"event": "error", "message": format!("{e:?}")}));
                    std::thread::sleep(Duration::from_millis(1000));
                    continue;
                }
            }
        }
        let s = session.as_mut().unwrap();
        let force_key = force_key || needs_new;

        // 1. Send every frame the encoder has finished, immediately. Block only while
        //    the encoder has not asked for input (nothing else could be done anyway).
        loop {
            let event = if pending == 0 { Some(s.encoder.wait()?) } else { s.encoder.poll()? };
            match event {
                None => break,
                Some(e) => handle_event(e, &mut pending, &mut outstanding, &mut frame_id, &targets, socket, stats, seal),
            }
        }

        // 2. Feed the encoder with the newest desktop image.
        if pending > 0 {
            if let Acquired::NewFrame = s.capture.acquire(2)? {
                dirty = true;
            }
            let since = last_submit.elapsed();
            let min_interval = Duration::from_secs_f64(0.8 / fps as f64);
            if s.capture.has_frame && ((dirty && since >= min_interval) || since >= STATIC_REFRESH || force_key) {
                let crop = RECT {
                    left: area.left - s.monitor.left + g.crop_left,
                    top: area.top - s.monitor.top + g.crop_top,
                    right: area.left - s.monitor.left + g.crop_left + g.crop_width,
                    bottom: area.top - s.monitor.top + g.crop_top + g.crop_height,
                };
                let texture = s.converter.convert(clamp(crop, &s.monitor))?;
                s.encoder.submit(&texture, frame_index, force_key)?;
                outstanding.push_back((Instant::now(), epoch.elapsed().as_micros() as u64));
                frame_index += 1;
                pending -= 1;
                dirty = false;
                last_submit = Instant::now();
            } else if force_key {
                shared.lock().unwrap().keyframe_requested = true; // not submitted yet: keep it
            }
        }
    }
    Ok(())
}

fn clamp(r: RECT, monitor: &RECT) -> RECT {
    let w = monitor.right - monitor.left;
    let h = monitor.bottom - monitor.top;
    RECT { left: r.left.clamp(0, w), top: r.top.clamp(0, h), right: r.right.clamp(0, w), bottom: r.bottom.clamp(0, h) }
}

fn open_session(center: (i32, i32), output: (u32, u32), fps: u32, bitrate: u32) -> windows::core::Result<Session> {
    let (adapter, out, monitor) = find_output(center.0, center.1)?;
    let gpu = Gpu::new(&adapter)?;
    let capture = DesktopCapture::new(gpu.clone(), out, monitor)?;
    let mw = (monitor.right - monitor.left) as u32;
    let mh = (monitor.bottom - monitor.top) as u32;
    let converter = Converter::new(&gpu, &capture.monitor_copy, mw, mh, output.0, output.1, 4)?;
    let encoder = MfEncoder::new(&gpu, &EncoderConfig { width: output.0, height: output.1, fps, bitrate_kbps: bitrate, gop: fps * 2 })?;
    Ok(Session { capture, converter, encoder, monitor, output, bitrate })
}

fn handle_event(
    event: EncoderEvent,
    pending: &mut u32,
    outstanding: &mut VecDeque<(Instant, u64)>,
    frame_id: &mut u32,
    targets: &[SocketAddr],
    socket: &UdpSocket,
    stats: &Arc<Mutex<Stats>>,
    seal: &protocol::Sealer,
) {
    match event {
        EncoderEvent::NeedInput => *pending += 1,
        EncoderEvent::Output(frame) => {
            let (submitted, pts_us) = outstanding.pop_front().unwrap_or((Instant::now(), 0));
            let packets = seal.packetize(&frame.data, *frame_id, frame.keyframe, pts_us);
            *frame_id = frame_id.wrapping_add(1);
            for addr in targets {
                for packet in &packets {
                    let _ = socket.send_to(packet, addr);
                }
            }
            let mut s = stats.lock().unwrap();
            push(&mut s.encode_samples, submitted.elapsed().as_secs_f64() * 1000.0, 60);
            s.frames += 1;
            s.window_frames += 1;
            s.window_bytes += frame.data.len() as u64;
        }
    }
}
