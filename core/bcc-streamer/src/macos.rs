//! macOS capture and encode building blocks.
//!
//! * Capture: ScreenCaptureKit. One `SCStream` per session crops the camera area (`sourceRect`),
//!   scales it to the output size and converts it to NV12 BT.709 on the GPU, the same work the
//!   D3D11 video processor does on Windows. Frames arrive on a dispatch queue; only the newest one
//!   is kept, so a slow encoder never builds a backlog.
//! * Encode: VideoToolbox H.264 in real-time, low-latency rate-control mode (Apple silicon and
//!   Intel Macs with a hardware encoder; VideoToolbox falls back to software otherwise), no frame
//!   reordering, constant bitrate. Output is converted from AVCC to Annex B with SPS/PPS in front
//!   of every keyframe, which is what the Android player expects.
//!
//! Screen Recording permission: macOS asks the first time; it is granted to the app that started
//! the engine (Blender). Without it `SCShareableContent` fails and the add-on reports the error.

use objc2::rc::Retained;
use objc2::runtime::ProtocolObject;
use objc2::{AllocAnyThread, DefinedClass, define_class, msg_send};
use objc2_core_foundation::{CFBoolean, CFDictionary, CFNumber, CFRetained, CFString, CFType, CGPoint, CGRect, CGSize};
use objc2_core_graphics::{CGDirectDisplayID, CGDisplayCopyDisplayMode, CGDisplayMode};
use objc2_core_media::{CMSampleBuffer, CMTime, CMVideoFormatDescriptionGetH264ParameterSetAtIndex, kCMSampleAttachmentKey_NotSync, kCMVideoCodecType_H264};
use objc2_core_video::{
    CVImageBuffer, CVPixelBuffer, CVPixelBufferCreate, CVPixelBufferGetBaseAddressOfPlane, CVPixelBufferGetBytesPerRowOfPlane,
    CVPixelBufferLockBaseAddress, CVPixelBufferLockFlags, CVPixelBufferUnlockBaseAddress, kCVImageBufferYCbCrMatrix_ITU_R_709_2,
    kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
};
use objc2_foundation::{NSArray, NSError, NSObject, NSObjectProtocol};
use objc2_screen_capture_kit::{
    SCContentFilter, SCDisplay, SCShareableContent, SCStream, SCStreamConfiguration, SCStreamOutput, SCStreamOutputType, SCWindow,
};
use objc2_video_toolbox::{
    VTCompressionSession, VTEncodeInfoFlags, VTSessionSetProperty, kVTCompressionPropertyKey_AllowFrameReordering,
    kVTCompressionPropertyKey_AverageBitRate, kVTCompressionPropertyKey_DataRateLimits, kVTCompressionPropertyKey_ExpectedFrameRate,
    kVTCompressionPropertyKey_MaxKeyFrameInterval, kVTCompressionPropertyKey_ProfileLevel, kVTCompressionPropertyKey_RealTime,
    kVTEncodeFrameOptionKey_ForceKeyFrame, kVTProfileLevel_H264_Main_AutoLevel, kVTVideoEncoderSpecification_EnableLowLatencyRateControl,
};
use std::ffi::c_void;
use std::ptr::NonNull;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Mutex};
use std::time::Duration;

/// A retained pixel buffer that may cross threads (CoreVideo buffers are thread-safe to retain,
/// read and hand to VideoToolbox; nothing here writes to them after capture).
pub struct Frame(pub CFRetained<CVImageBuffer>);
unsafe impl Send for Frame {}

// --------------------------------------------------------------------------------------------
// Displays

/// A display as ScreenCaptureKit and CoreGraphics see it.
pub struct DisplayInfo {
    pub display: Retained<SCDisplay>,
    pub id: CGDirectDisplayID,
    /// Frame in global points (origin top-left of the main display, y down).
    pub frame: CGRect,
    /// Backing pixels per point (2.0 on Retina).
    pub scale: f64,
}
unsafe impl Send for DisplayInfo {}

fn backing_scale(id: CGDirectDisplayID, points_wide: f64) -> f64 {
    let mode = CGDisplayCopyDisplayMode(id);
    let pixels = CGDisplayMode::pixel_width(mode.as_deref()) as f64;
    if points_wide > 0.0 && pixels > 0.0 { pixels / points_wide } else { 1.0 }
}

/// The display that contains `point` (global points), or the first one. Blocks until
/// ScreenCaptureKit answers (it asks for Screen Recording permission the first time).
pub fn find_display(point: (f64, f64)) -> Result<DisplayInfo, String> {
    let (tx, rx) = channel::<Result<Retained<SCShareableContent>, String>>();
    let tx = Mutex::new(Some(tx));
    let handler = block2::RcBlock::new(move |content: *mut SCShareableContent, error: *mut NSError| {
        let result = if let Some(content) = unsafe { Retained::retain(content) } {
            Ok(content)
        } else if let Some(error) = unsafe { error.as_ref() } {
            Err(format!("Screen Recording unavailable: {}", error.localizedDescription()))
        } else {
            Err("ScreenCaptureKit returned no content".to_string())
        };
        if let Some(tx) = tx.lock().unwrap().take() {
            let _ = tx.send(result);
        }
    });
    unsafe { SCShareableContent::getShareableContentWithCompletionHandler(&handler) };
    let content = rx
        .recv_timeout(Duration::from_secs(20))
        .map_err(|_| "ScreenCaptureKit did not answer (Screen Recording permission?)".to_string())??;
    let displays = unsafe { content.displays() };
    let mut chosen: Option<Retained<SCDisplay>> = None;
    for display in displays.iter() {
        let f = unsafe { display.frame() };
        let inside = point.0 >= f.origin.x && point.0 < f.origin.x + f.size.width && point.1 >= f.origin.y && point.1 < f.origin.y + f.size.height;
        if inside || chosen.is_none() {
            let found = inside;
            chosen = Some(display);
            if found {
                break;
            }
        }
    }
    let display = chosen.ok_or("no display to capture")?;
    let frame = unsafe { display.frame() };
    let id = unsafe { display.displayID() };
    Ok(DisplayInfo { scale: backing_scale(id, frame.size.width), display, id, frame })
}

// --------------------------------------------------------------------------------------------
// Capture

/// Newest frame from the stream plus a counter of frames that carried new pixels.
#[derive(Default)]
pub struct FrameSlot {
    latest: Mutex<Option<Frame>>,
    pub sequence: AtomicU64,
}

impl FrameSlot {
    pub fn latest(&self) -> Option<CFRetained<CVImageBuffer>> {
        self.latest.lock().unwrap().as_ref().map(|f| f.0.clone())
    }
}

define_class!(
    // SAFETY: NSObject has no subclassing requirements; this class has no Drop.
    #[unsafe(super(NSObject))]
    #[name = "BCCStreamOutput"]
    #[ivars = Arc<FrameSlot>]
    struct StreamOutput;

    unsafe impl NSObjectProtocol for StreamOutput {}

    unsafe impl SCStreamOutput for StreamOutput {
        #[unsafe(method(stream:didOutputSampleBuffer:ofType:))]
        unsafe fn stream_didOutputSampleBuffer_ofType(&self, _stream: &SCStream, sample: &CMSampleBuffer, kind: SCStreamOutputType) {
            if kind != SCStreamOutputType::Screen {
                return;
            }
            // Idle frames (nothing changed on screen) carry no image buffer.
            if let Some(image) = unsafe { sample.image_buffer() } {
                *self.ivars().latest.lock().unwrap() = Some(Frame(image));
                self.ivars().sequence.fetch_add(1, Ordering::Relaxed);
            }
        }
    }
);

impl StreamOutput {
    fn new(slot: Arc<FrameSlot>) -> Retained<Self> {
        let this = Self::alloc().set_ivars(slot);
        unsafe { msg_send![super(this), init] }
    }
}

pub struct ScreenCapture {
    stream: Retained<SCStream>,
    config: Retained<SCStreamConfiguration>,
    _output: Retained<StreamOutput>,
    _queue: dispatch2::DispatchRetained<dispatch2::DispatchQueue>,
    pub slot: Arc<FrameSlot>,
}
unsafe impl Send for ScreenCapture {}

fn wait_for_completion(start: impl FnOnce(&block2::DynBlock<dyn Fn(*mut NSError)>)) -> Result<(), String> {
    let (tx, rx) = channel::<Result<(), String>>();
    let tx = Mutex::new(Some(tx));
    let handler = block2::RcBlock::new(move |error: *mut NSError| {
        let result = match unsafe { error.as_ref() } {
            Some(e) => Err(e.localizedDescription().to_string()),
            None => Ok(()),
        };
        if let Some(tx) = tx.lock().unwrap().take() {
            let _ = tx.send(result);
        }
    });
    start(&handler);
    rx.recv_timeout(Duration::from_secs(10)).map_err(|_| "ScreenCaptureKit did not answer".to_string())?
}

impl ScreenCapture {
    /// Capture `source` (points, relative to the display) scaled to `width` x `height` NV12.
    pub fn new(display: &DisplayInfo, source: CGRect, width: u32, height: u32, fps: u32) -> Result<Self, String> {
        unsafe {
            let excluded: Retained<NSArray<SCWindow>> = NSArray::new();
            let filter = SCContentFilter::initWithDisplay_excludingWindows(SCContentFilter::alloc(), &display.display, &excluded);
            let config = SCStreamConfiguration::new();
            config.setWidth(width as usize);
            config.setHeight(height as usize);
            config.setSourceRect(source);
            config.setScalesToFit(true);
            config.setPixelFormat(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange);
            config.setColorMatrix(kCVImageBufferYCbCrMatrix_ITU_R_709_2);
            config.setMinimumFrameInterval(CMTime::new(1, fps.max(1) as i32));
            config.setQueueDepth(3);
            config.setShowsCursor(false);
            let stream = SCStream::initWithFilter_configuration_delegate(SCStream::alloc(), &filter, &config, None);
            let slot = Arc::new(FrameSlot::default());
            let output = StreamOutput::new(slot.clone());
            let queue = dispatch2::DispatchQueue::new("bcc.capture", None);
            stream
                .addStreamOutput_type_sampleHandlerQueue_error(ProtocolObject::from_ref(&*output), SCStreamOutputType::Screen, Some(&*queue))
                .map_err(|e| format!("addStreamOutput: {}", e.localizedDescription()))?;
            wait_for_completion(|h| stream.startCaptureWithCompletionHandler(Some(h)))?;
            Ok(Self { stream, config, _output: output, _queue: queue, slot })
        }
    }

    /// Move the captured area without restarting the stream.
    pub fn set_source(&self, source: CGRect) -> Result<(), String> {
        unsafe {
            self.config.setSourceRect(source);
            wait_for_completion(|h| self.stream.updateConfiguration_completionHandler(&self.config, Some(h)))
        }
    }
}

impl Drop for ScreenCapture {
    fn drop(&mut self) {
        let _ = wait_for_completion(|h| unsafe { self.stream.stopCaptureWithCompletionHandler(Some(h)) });
    }
}

// --------------------------------------------------------------------------------------------
// Encoder

pub struct EncodedFrame {
    pub data: Vec<u8>,
    pub keyframe: bool,
}

pub struct VtEncoder {
    session: CFRetained<VTCompressionSession>,
    sender: *mut Sender<EncodedFrame>,
    receiver: Receiver<EncodedFrame>,
    fps: u32,
    frame_index: i64,
    pub name: String,
}
unsafe impl Send for VtEncoder {}

fn number_i32(value: i32) -> CFRetained<CFNumber> {
    CFNumber::new_i32(value)
}

/// Any CF object as the generic `CFType` VideoToolbox property values take.
fn cf<T: AsRef<CFType> + ?Sized>(value: &T) -> &CFType {
    value.as_ref()
}

fn opaque(dictionary: &CFDictionary<CFString, CFType>) -> &CFDictionary {
    dictionary.as_ref()
}

fn set_property(session: &VTCompressionSession, key: &CFString, value: &CFType) -> Result<(), String> {
    let status = unsafe { VTSessionSetProperty(cf(session), key, Some(value)) };
    if status == 0 { Ok(()) } else { Err(format!("VTSessionSetProperty({key}) failed: {status}")) }
}

/// AVCC sample -> Annex B access unit; SPS/PPS first on keyframes.
unsafe fn annex_b(sample: &CMSampleBuffer) -> Option<EncodedFrame> {
    const START: [u8; 4] = [0, 0, 0, 1];
    let block = unsafe { sample.data_buffer() }?;
    let total = unsafe { block.data_length() };
    let mut avcc = vec![0u8; total];
    if unsafe { block.copy_data_bytes(0, total, NonNull::new(avcc.as_mut_ptr().cast())?) } != 0 {
        return None;
    }
    let keyframe = unsafe {
        match sample.sample_attachments_array(false) {
            Some(array) if array.count() > 0 => {
                let dict = array.value_at_index(0) as *const CFDictionary;
                dict.as_ref().is_none_or(|d| !d.contains_ptr_key((kCMSampleAttachmentKey_NotSync as *const CFString).cast()))
            }
            _ => true,
        }
    };
    let mut out = Vec::with_capacity(total + 64);
    let mut length_size = 4usize;
    if let Some(format) = unsafe { sample.format_description() } {
        let mut count = 0usize;
        let mut header: std::ffi::c_int = 4;
        unsafe {
            CMVideoFormatDescriptionGetH264ParameterSetAtIndex(&format, 0, std::ptr::null_mut(), std::ptr::null_mut(), &mut count, &mut header)
        };
        length_size = header.clamp(1, 4) as usize;
        if keyframe {
            for index in 0..count {
                let mut pointer: *const u8 = std::ptr::null();
                let mut size = 0usize;
                let status = unsafe {
                    CMVideoFormatDescriptionGetH264ParameterSetAtIndex(&format, index, &mut pointer, &mut size, std::ptr::null_mut(), std::ptr::null_mut())
                };
                if status == 0 && !pointer.is_null() {
                    out.extend_from_slice(&START);
                    out.extend_from_slice(unsafe { std::slice::from_raw_parts(pointer, size) });
                }
            }
        }
    }
    let mut offset = 0usize;
    while offset + length_size <= avcc.len() {
        let mut nal = 0usize;
        for byte in &avcc[offset..offset + length_size] {
            nal = (nal << 8) | *byte as usize;
        }
        offset += length_size;
        if nal == 0 || offset + nal > avcc.len() {
            break;
        }
        out.extend_from_slice(&START);
        out.extend_from_slice(&avcc[offset..offset + nal]);
        offset += nal;
    }
    Some(EncodedFrame { data: out, keyframe })
}

unsafe extern "C-unwind" fn on_encoded(refcon: *mut c_void, _frame: *mut c_void, status: i32, _flags: VTEncodeInfoFlags, sample: *mut CMSampleBuffer) {
    if status != 0 || sample.is_null() || refcon.is_null() {
        return;
    }
    let sender = unsafe { &*(refcon as *const Sender<EncodedFrame>) };
    if let Some(frame) = unsafe { annex_b(&*sample) } {
        let _ = sender.send(frame);
    }
}

impl VtEncoder {
    pub fn new(width: u32, height: u32, fps: u32, bitrate_kbps: u32) -> Result<Self, String> {
        let (tx, rx) = channel();
        let sender = Box::into_raw(Box::new(tx));
        let spec = CFDictionary::<CFString, CFType>::from_slices(
            &[unsafe { kVTVideoEncoderSpecification_EnableLowLatencyRateControl }],
            &[cf(CFBoolean::new(true))],
        );
        let mut raw: *mut VTCompressionSession = std::ptr::null_mut();
        let status = unsafe {
            VTCompressionSession::create(
                None,
                width as i32,
                height as i32,
                kCMVideoCodecType_H264,
                Some(opaque(&spec)),
                None,
                None,
                Some(on_encoded),
                sender.cast(),
                NonNull::from(&mut raw),
            )
        };
        let Some(session) = NonNull::new(raw).filter(|_| status == 0) else {
            drop(unsafe { Box::from_raw(sender) });
            return Err(format!("VTCompressionSessionCreate failed: {status}"));
        };
        let session = unsafe { CFRetained::from_raw(session) };
        let encoder = Self { session, sender, receiver: rx, fps: fps.max(1), frame_index: 0, name: "VideoToolbox H.264".into() };
        let bitrate = bitrate_kbps.max(500) as i32 * 1000;
        let s = &*encoder.session;
        unsafe {
            set_property(s, kVTCompressionPropertyKey_RealTime, cf(CFBoolean::new(true)))?;
            set_property(s, kVTCompressionPropertyKey_AllowFrameReordering, cf(CFBoolean::new(false)))?;
            set_property(s, kVTCompressionPropertyKey_ProfileLevel, cf(kVTProfileLevel_H264_Main_AutoLevel))?;
            set_property(s, kVTCompressionPropertyKey_AverageBitRate, cf(&*number_i32(bitrate)))?;
            set_property(s, kVTCompressionPropertyKey_ExpectedFrameRate, cf(&*number_i32(fps as i32)))?;
            set_property(s, kVTCompressionPropertyKey_MaxKeyFrameInterval, cf(&*number_i32(fps as i32 * 2)))?;
            // Cap any one second at the target too (bytes per 1 s window): a 1-frame-ish VBV like
            // the Windows encoder, so keyframes do not burst past what Wi-Fi carries.
            let limits = objc2_core_foundation::CFArray::from_retained_objects(&[number_i32(bitrate / 8), number_i32(1)]);
            let _ = set_property(s, kVTCompressionPropertyKey_DataRateLimits, cf(&*limits));
            let _ = s.prepare_to_encode_frames();
        }
        Ok(encoder)
    }

    pub fn encode(&mut self, image: &CVImageBuffer, force_keyframe: bool) -> Result<(), String> {
        let pts = unsafe { CMTime::new(self.frame_index, self.fps as i32) };
        let duration = unsafe { CMTime::new(1, self.fps as i32) };
        self.frame_index += 1;
        let options = force_keyframe.then(|| {
            CFDictionary::<CFString, CFType>::from_slices(&[unsafe { kVTEncodeFrameOptionKey_ForceKeyFrame }], &[cf(CFBoolean::new(true))])
        });
        let status = unsafe {
            self.session.encode_frame(image, pts, duration, options.as_deref().map(opaque), std::ptr::null_mut(), std::ptr::null_mut())
        };
        if status == 0 { Ok(()) } else { Err(format!("VTCompressionSessionEncodeFrame failed: {status}")) }
    }

    pub fn try_recv(&self) -> Option<EncodedFrame> {
        self.receiver.try_recv().ok()
    }

    pub fn recv_timeout(&self, timeout: Duration) -> Option<EncodedFrame> {
        self.receiver.recv_timeout(timeout).ok()
    }

    /// Wait until every submitted frame has come out (self-test only).
    pub fn flush(&self) {
        unsafe {
            let _ = self.session.complete_frames(CMTime::new(i64::MAX, 1));
        }
    }
}

impl Drop for VtEncoder {
    fn drop(&mut self) {
        unsafe {
            self.session.invalidate();
            drop(Box::from_raw(self.sender));
        }
    }
}

// --------------------------------------------------------------------------------------------
// Self-test (runs headless on CI: no screen capture, only the encoder)

fn synthetic_frame(width: usize, height: usize, index: usize) -> Result<CFRetained<CVPixelBuffer>, String> {
    let mut raw: *mut CVPixelBuffer = std::ptr::null_mut();
    let status = unsafe { CVPixelBufferCreate(None, width, height, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, None, NonNull::from(&mut raw)) };
    let buffer = NonNull::new(raw).filter(|_| status == 0).ok_or(format!("CVPixelBufferCreate failed: {status}"))?;
    let buffer = unsafe { CFRetained::from_raw(buffer) };
    unsafe {
        CVPixelBufferLockBaseAddress(&buffer, CVPixelBufferLockFlags(0));
        let luma = CVPixelBufferGetBaseAddressOfPlane(&buffer, 0) as *mut u8;
        let luma_stride = CVPixelBufferGetBytesPerRowOfPlane(&buffer, 0);
        let chroma = CVPixelBufferGetBaseAddressOfPlane(&buffer, 1) as *mut u8;
        let chroma_stride = CVPixelBufferGetBytesPerRowOfPlane(&buffer, 1);
        for y in 0..height {
            let row = std::slice::from_raw_parts_mut(luma.add(y * luma_stride), width);
            for (x, value) in row.iter_mut().enumerate() {
                // A moving gradient and a moving bar: every frame differs, like a turning camera.
                let bar = ((x + index * 8) % width) < width / 10;
                *value = if bar { 235 } else { (16 + ((x + y + index * 4) % 200)) as u8 };
            }
        }
        for y in 0..height / 2 {
            let row = std::slice::from_raw_parts_mut(chroma.add(y * chroma_stride), width);
            for (x, value) in row.iter_mut().enumerate() {
                *value = (128 + ((x as i32 + index as i32) % 64) - 32) as u8;
            }
        }
        CVPixelBufferUnlockBaseAddress(&buffer, CVPixelBufferLockFlags(0));
    }
    Ok(buffer)
}

/// Encode `frames` synthetic 1280x720 frames and write the Annex B stream to `out`.
pub fn selftest_encode_synthetic(out: &str, frames: usize) -> Result<(), String> {
    let (width, height, fps) = (1280u32, 720u32, 60u32);
    let mut encoder = VtEncoder::new(width, height, fps, 5500)?;
    let mut stream = Vec::new();
    let (mut received, mut keyframes) = (0usize, 0usize);
    let started = std::time::Instant::now();
    for index in 0..frames {
        let frame = synthetic_frame(width as usize, height as usize, index)?;
        encoder.encode(&frame, index == frames / 2)?;
        while let Some(encoded) = encoder.try_recv() {
            received += 1;
            keyframes += encoded.keyframe as usize;
            stream.extend_from_slice(&encoded.data);
        }
    }
    encoder.flush();
    while let Some(encoded) = encoder.recv_timeout(Duration::from_millis(500)) {
        received += 1;
        keyframes += encoded.keyframe as usize;
        stream.extend_from_slice(&encoded.data);
    }
    std::fs::write(out, &stream).map_err(|e| e.to_string())?;
    println!(
        "{{\"frames_in\":{frames},\"frames_out\":{received},\"keyframes\":{keyframes},\"bytes\":{},\"seconds\":{:.3},\"encoder\":\"{}\"}}",
        stream.len(),
        started.elapsed().as_secs_f64(),
        encoder.name
    );
    if received != frames || keyframes < 2 {
        return Err(format!("expected {frames} frames with >= 2 keyframes, got {received} frames, {keyframes} keyframes"));
    }
    Ok(())
}

/// A rectangle in display-relative points from global pixel coordinates.
pub fn points_rect(display: &DisplayInfo, left_px: f64, top_px: f64, width_px: f64, height_px: f64) -> CGRect {
    let s = display.scale.max(0.5);
    CGRect {
        origin: CGPoint { x: left_px / s - display.frame.origin.x, y: top_px / s - display.frame.origin.y },
        size: CGSize { width: width_px / s, height: height_px / s },
    }
}
