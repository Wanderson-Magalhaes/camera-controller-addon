//! `bcc-streamer --selftest-capture <out.pgm>`: proves capture + GPU conversion on this machine.

use crate::capture::{Acquired, Converter, DesktopCapture, Gpu, find_output};
use std::time::Instant;
use windows::Win32::Foundation::RECT;
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::*;
use windows::core::Result;

pub fn capture(out_path: &str) -> Result<()> {
    let (adapter, output, desktop) = find_output(0, 0)?;
    let gpu = Gpu::new(&adapter)?;
    println!("adapter: {}  monitor: {:?}", gpu.adapter_name, (desktop.left, desktop.top, desktop.right, desktop.bottom));
    let mut cap = DesktopCapture::new(gpu.clone(), output, desktop)?;
    let start = Instant::now();
    while !cap.has_frame && start.elapsed().as_secs() < 5 {
        if let Acquired::NewFrame = cap.acquire(100)? {
            break;
        }
    }
    if !cap.has_frame {
        println!("no desktop frame within 5 s (screen idle?)");
    }
    let mw = (desktop.right - desktop.left) as u32;
    let mh = (desktop.bottom - desktop.top) as u32;
    let (ow, oh) = (1280u32, 720u32);
    let mut conv = Converter::new(&gpu, &cap.monitor_copy, mw, mh, ow, oh, 4)?;
    let crop = RECT { left: 0, top: 0, right: mw as i32, bottom: mh as i32 };
    let t = Instant::now();
    let nv12 = conv.convert(crop)?;
    unsafe { gpu.context.Flush() };
    let convert_ms = t.elapsed().as_secs_f64() * 1000.0;

    // Read back the Y plane only to check the result (the real path never does this).
    let staging_desc = D3D11_TEXTURE2D_DESC {
        Width: ow,
        Height: oh,
        MipLevels: 1,
        ArraySize: 1,
        Format: DXGI_FORMAT_NV12,
        SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
        Usage: D3D11_USAGE_STAGING,
        BindFlags: 0,
        CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
        MiscFlags: 0,
    };
    let mut staging = None;
    unsafe {
        gpu.device.CreateTexture2D(&staging_desc, None, Some(&mut staging))?;
        let staging = staging.unwrap();
        gpu.context.CopyResource(&staging, &nv12);
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        gpu.context.Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))?;
        let mut pgm = format!("P5 {} {} 255\n", ow, oh).into_bytes();
        let mut min = 255u8;
        let mut max = 0u8;
        for y in 0..oh as usize {
            let row = std::slice::from_raw_parts((mapped.pData as *const u8).add(y * mapped.RowPitch as usize), ow as usize);
            min = min.min(*row.iter().min().unwrap());
            max = max.max(*row.iter().max().unwrap());
            pgm.extend_from_slice(row);
        }
        gpu.context.Unmap(&staging, 0);
        std::fs::write(out_path, pgm).ok();
        println!("NV12 {}x{} converted in {:.2} ms (submit); luma range {}..{}; wrote {}", ow, oh, convert_ms, min, max, out_path);
    }
    Ok(())
}

/// `bcc-streamer --selftest-encode <out.h264> [seconds]`: capture + GPU convert +
/// Media Foundation hardware encode, polled the way the real pipeline runs.
pub fn encode(out_path: &str, seconds: u64) -> Result<()> {
    use crate::encoder::{EncoderConfig, EncoderEvent, MfEncoder, startup};
    use std::collections::VecDeque;
    use std::time::Duration;

    startup()?;
    let (adapter, output, desktop) = find_output(0, 0)?;
    let gpu = Gpu::new(&adapter)?;
    let mut cap = DesktopCapture::new(gpu.clone(), output, desktop)?;
    let mw = (desktop.right - desktop.left) as u32;
    let mh = (desktop.bottom - desktop.top) as u32;
    let (ow, oh) = (1280u32, 720u32);
    let mut conv = Converter::new(&gpu, &cap.monitor_copy, mw, mh, ow, oh, 4)?;
    let crop = RECT { left: 0, top: 0, right: mw as i32, bottom: mh as i32 };
    let mut enc = MfEncoder::new(&gpu, &EncoderConfig { width: ow, height: oh, fps: 60, bitrate_kbps: 6000, gop: 120 })?;
    println!("adapter: {}  encoder: {}", gpu.adapter_name, enc.name);

    let mut file = Vec::new();
    let mut pending = 0u32;
    let mut outstanding: VecDeque<Instant> = VecDeque::new();
    let mut latencies = Vec::new();
    let (mut submitted, mut keyframes, mut dirty) = (0i64, 0u32, false);
    let mut last_submit = Instant::now() - Duration::from_secs(1);
    let start = Instant::now();

    let mut handle = |event: EncoderEvent, pending: &mut u32, outstanding: &mut VecDeque<Instant>| {
        match event {
            EncoderEvent::NeedInput => *pending += 1,
            EncoderEvent::Output(frame) => {
                if let Some(t) = outstanding.pop_front() {
                    latencies.push(t.elapsed().as_secs_f64() * 1000.0);
                }
                if frame.keyframe {
                    keyframes += 1;
                }
                file.extend_from_slice(&frame.data);
            }
        }
    };

    while start.elapsed().as_secs() < seconds {
        while let Some(event) = enc.poll()? {
            handle(event, &mut pending, &mut outstanding);
        }
        if pending > 0 {
            if let Acquired::NewFrame = cap.acquire(2)? {
                dirty = true;
            }
            let since = last_submit.elapsed();
            let due = since >= Duration::from_millis(13);
            let refresh = since >= Duration::from_millis(500);
            if cap.has_frame && ((dirty && due) || refresh) {
                let texture = conv.convert(crop)?;
                enc.submit(&texture, submitted, submitted == 0)?;
                outstanding.push_back(Instant::now());
                submitted += 1;
                pending -= 1;
                dirty = false;
                last_submit = Instant::now();
            }
        } else {
            let event = enc.wait()?;
            handle(event, &mut pending, &mut outstanding);
        }
    }
    drop(handle);
    std::fs::write(out_path, &file).ok();
    latencies.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let p = |q: f64| latencies.get(((latencies.len() as f64 * q) as usize).min(latencies.len().saturating_sub(1))).copied().unwrap_or(0.0);
    println!(
        "submitted {} frames, received {} ({} keyframes), {:.1} KB; submit->encoded p50 {:.2} ms p95 {:.2} ms; wrote {}",
        submitted,
        latencies.len(),
        keyframes,
        file.len() as f64 / 1024.0,
        p(0.5),
        p(0.95),
        out_path
    );
    Ok(())
}
