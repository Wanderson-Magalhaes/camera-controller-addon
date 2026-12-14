//! Hardware H.264 through Media Foundation: one API for NVIDIA, AMD and Intel.
//!
//! The NV12 texture from the video processor goes to the encoder as a DXGI
//! surface (same D3D11 device), so frames never touch the CPU before encoding.
//! Hardware MFTs are asynchronous: they announce `METransformNeedInput` and
//! `METransformHaveOutput`; the pipeline polls both so an encoded frame is sent
//! the moment it exists.

use crate::capture::Gpu;
use windows::Win32::Graphics::Direct3D11::ID3D11Texture2D;
use windows::Win32::Media::MediaFoundation::*;
use windows::Win32::System::Com::CoTaskMemFree;
use windows::Win32::System::Variant::VARIANT;
use windows::core::{GUID, Interface, PWSTR, Result};

pub struct EncoderConfig {
    pub width: u32,
    pub height: u32,
    pub fps: u32,
    pub bitrate_kbps: u32,
    pub gop: u32,
}

pub struct EncodedFrame {
    pub data: Vec<u8>,
    pub keyframe: bool,
    pub sample_time: i64,
}

pub enum EncoderEvent {
    NeedInput,
    Output(EncodedFrame),
}

pub struct MfEncoder {
    transform: IMFTransform,
    events: IMFMediaEventGenerator,
    codec: Option<ICodecAPI>,
    _manager: IMFDXGIDeviceManager,
    provides_samples: bool,
    output_size: u32,
    frame_duration: i64,
    sequence_header: Vec<u8>,
    pub name: String,
}

// The MFT is used from one pipeline thread only.
unsafe impl Send for MfEncoder {}

pub fn startup() -> Result<()> {
    unsafe { MFStartup(MF_VERSION, MFSTARTUP_FULL) }
}

fn pack(hi: u32, lo: u32) -> u64 {
    ((hi as u64) << 32) | lo as u64
}

fn friendly_name(activate: &IMFActivate) -> String {
    unsafe {
        let mut value = PWSTR::null();
        let mut len = 0u32;
        if activate.GetAllocatedString(&MFT_FRIENDLY_NAME_Attribute, &mut value, &mut len).is_ok() && !value.is_null() {
            let name = value.to_string().unwrap_or_default();
            CoTaskMemFree(Some(value.0 as *const _));
            return name;
        }
    }
    "H.264 encoder".into()
}

fn adapter_luid(activate: &IMFActivate) -> Option<(u32, i32)> {
    let mut buf = [0u8; 8];
    unsafe { activate.GetBlob(&MFT_ENUM_ADAPTER_LUID, &mut buf, None).ok()? };
    Some((u32::from_le_bytes(buf[0..4].try_into().ok()?), i32::from_le_bytes(buf[4..8].try_into().ok()?)))
}

/// Hardware H.264 encoder MFTs, the ones on `gpu`'s adapter first.
fn hardware_encoders(gpu: &Gpu) -> Result<Vec<IMFActivate>> {
    let input = MFT_REGISTER_TYPE_INFO { guidMajorType: MFMediaType_Video, guidSubtype: MFVideoFormat_NV12 };
    let output = MFT_REGISTER_TYPE_INFO { guidMajorType: MFMediaType_Video, guidSubtype: MFVideoFormat_H264 };
    let mut array: *mut Option<IMFActivate> = std::ptr::null_mut();
    let mut count = 0u32;
    unsafe {
        MFTEnumEx(
            MFT_CATEGORY_VIDEO_ENCODER,
            MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_SORTANDFILTER,
            Some(&input),
            Some(&output),
            &mut array,
            &mut count,
        )?;
        let mut all = Vec::new();
        for i in 0..count as usize {
            if let Some(activate) = (*array.add(i)).take() {
                all.push(activate);
            }
        }
        CoTaskMemFree(Some(array as *const _));
        all.sort_by_key(|a| if adapter_luid(a) == Some(gpu.adapter_luid) { 0 } else { 1 });
        Ok(all)
    }
}

impl MfEncoder {
    pub fn new(gpu: &Gpu, cfg: &EncoderConfig) -> Result<Self> {
        let candidates = hardware_encoders(gpu)?;
        let mut last_error = None;
        for activate in candidates {
            match Self::open(gpu, cfg, &activate) {
                Ok(encoder) => return Ok(encoder),
                Err(e) => last_error = Some(e),
            }
        }
        Err(last_error.unwrap_or_else(|| windows::core::Error::new(MF_E_TOPO_CODEC_NOT_FOUND, "no hardware H.264 encoder")))
    }

    fn open(gpu: &Gpu, cfg: &EncoderConfig, activate: &IMFActivate) -> Result<Self> {
        unsafe {
            let name = friendly_name(activate);
            let transform: IMFTransform = activate.ActivateObject()?;
            let attributes = transform.GetAttributes()?;
            attributes.SetUINT32(&MF_TRANSFORM_ASYNC_UNLOCK, 1)?;
            let _ = attributes.SetUINT32(&MF_LOW_LATENCY, 1);

            let mut token = 0u32;
            let mut manager = None;
            MFCreateDXGIDeviceManager(&mut token, &mut manager)?;
            let manager = manager.unwrap();
            manager.ResetDevice(&gpu.device, token)?;
            transform.ProcessMessage(MFT_MESSAGE_SET_D3D_MANAGER, manager.as_raw() as usize)?;

            let codec: Option<ICodecAPI> = transform.cast().ok();
            if let Some(api) = &codec {
                let bps = cfg.bitrate_kbps.saturating_mul(1000);
                // Each setting is best effort: vendors support different subsets.
                let _ = api.SetValue(&CODECAPI_AVLowLatencyMode, &VARIANT::from(true));
                let _ = api.SetValue(&CODECAPI_AVEncCommonRateControlMode, &VARIANT::from(eAVEncCommonRateControlMode_CBR.0 as u32));
                let _ = api.SetValue(&CODECAPI_AVEncCommonMeanBitRate, &VARIANT::from(bps));
                let _ = api.SetValue(&CODECAPI_AVEncCommonMaxBitRate, &VARIANT::from(bps));
                // One frame of VBV: no frame (keyframes included) bigger than one interval of
                // bandwidth, so a keyframe never floods the Wi-Fi queue.
                let _ = api.SetValue(&CODECAPI_AVEncCommonBufferSize, &VARIANT::from(bps / cfg.fps.max(1)));
                let _ = api.SetValue(&CODECAPI_AVEncMPVGOPSize, &VARIANT::from(cfg.gop));
                let _ = api.SetValue(&CODECAPI_AVEncMPVDefaultBPictureCount, &VARIANT::from(0u32));
                let _ = api.SetValue(&CODECAPI_AVEncCommonQualityVsSpeed, &VARIANT::from(0u32)); // fastest
            }

            let output_type = MFCreateMediaType()?;
            output_type.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
            output_type.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_H264)?;
            output_type.SetUINT32(&MF_MT_AVG_BITRATE, cfg.bitrate_kbps.saturating_mul(1000))?;
            output_type.SetUINT64(&MF_MT_FRAME_SIZE, pack(cfg.width, cfg.height))?;
            output_type.SetUINT64(&MF_MT_FRAME_RATE, pack(cfg.fps, 1))?;
            output_type.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, pack(1, 1))?;
            output_type.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
            output_type.SetUINT32(&MF_MT_MPEG2_PROFILE, eAVEncH264VProfile_Main.0 as u32)?;
            output_type.SetUINT32(&MF_MT_YUV_MATRIX, MFVideoTransferMatrix_BT709.0 as u32)?;
            output_type.SetUINT32(&MF_MT_VIDEO_NOMINAL_RANGE, MFNominalRange_16_235.0 as u32)?;
            transform.SetOutputType(0, &output_type, 0)?;

            let input_type = MFCreateMediaType()?;
            input_type.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
            input_type.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_NV12)?;
            input_type.SetUINT64(&MF_MT_FRAME_SIZE, pack(cfg.width, cfg.height))?;
            input_type.SetUINT64(&MF_MT_FRAME_RATE, pack(cfg.fps, 1))?;
            input_type.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, pack(1, 1))?;
            input_type.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
            input_type.SetUINT32(&MF_MT_YUV_MATRIX, MFVideoTransferMatrix_BT709.0 as u32)?;
            input_type.SetUINT32(&MF_MT_VIDEO_NOMINAL_RANGE, MFNominalRange_16_235.0 as u32)?;
            transform.SetInputType(0, &input_type, 0)?;

            let info = transform.GetOutputStreamInfo(0)?;
            let events: IMFMediaEventGenerator = transform.cast()?;
            transform.ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)?;
            transform.ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)?;

            let mut encoder = Self {
                transform,
                events,
                codec,
                _manager: manager,
                provides_samples: info.dwFlags & MFT_OUTPUT_STREAM_PROVIDES_SAMPLES.0 as u32 != 0,
                output_size: info.cbSize.max(cfg.width * cfg.height),
                frame_duration: 10_000_000 / cfg.fps.max(1) as i64,
                sequence_header: Vec::new(),
                name,
            };
            encoder.refresh_sequence_header();
            Ok(encoder)
        }
    }

    fn refresh_sequence_header(&mut self) {
        unsafe {
            if let Ok(t) = self.transform.GetOutputCurrentType(0) {
                if let Ok(size) = t.GetBlobSize(&MF_MT_MPEG_SEQUENCE_HEADER) {
                    let mut header = vec![0u8; size as usize];
                    if t.GetBlob(&MF_MT_MPEG_SEQUENCE_HEADER, &mut header, None).is_ok() {
                        self.sequence_header = header;
                    }
                }
            }
        }
    }

    /// Next encoder event without blocking; `None` when nothing is pending.
    pub fn poll(&mut self) -> Result<Option<EncoderEvent>> {
        self.event(MF_EVENT_FLAG_NO_WAIT)
    }

    /// Block until the encoder asks for input or has output.
    pub fn wait(&mut self) -> Result<EncoderEvent> {
        loop {
            if let Some(e) = self.event(MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS(0))? {
                return Ok(e);
            }
        }
    }

    fn event(&mut self, flags: MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS) -> Result<Option<EncoderEvent>> {
        let event = match unsafe { self.events.GetEvent(flags) } {
            Ok(e) => e,
            Err(e) if e.code() == MF_E_NO_EVENTS_AVAILABLE => return Ok(None),
            Err(e) => return Err(e),
        };
        let kind = unsafe { event.GetType()? };
        if kind == METransformNeedInput.0 as u32 {
            return Ok(Some(EncoderEvent::NeedInput));
        }
        if kind == METransformHaveOutput.0 as u32 {
            return Ok(self.take_output()?.map(EncoderEvent::Output));
        }
        Ok(None)
    }

    /// Queue one NV12 texture. Call only after `NeedInput`.
    pub fn submit(&mut self, texture: &ID3D11Texture2D, frame_index: i64, force_keyframe: bool) -> Result<()> {
        unsafe {
            if force_keyframe {
                if let Some(api) = &self.codec {
                    let _ = api.SetValue(&CODECAPI_AVEncVideoForceKeyFrame, &VARIANT::from(1u32));
                }
            }
            let buffer = MFCreateDXGISurfaceBuffer(&ID3D11Texture2D::IID, texture, 0, false)?;
            let sample = MFCreateSample()?;
            sample.AddBuffer(&buffer)?;
            sample.SetSampleTime(frame_index * self.frame_duration)?;
            sample.SetSampleDuration(self.frame_duration)?;
            self.transform.ProcessInput(0, &sample, 0)
        }
    }

    fn take_output(&mut self) -> Result<Option<EncodedFrame>> {
        unsafe {
            let own_sample = if self.provides_samples {
                None
            } else {
                let sample = MFCreateSample()?;
                sample.AddBuffer(&MFCreateMemoryBuffer(self.output_size)?)?;
                Some(sample)
            };
            let mut buffers = [MFT_OUTPUT_DATA_BUFFER {
                dwStreamID: 0,
                pSample: core::mem::ManuallyDrop::new(own_sample),
                dwStatus: 0,
                pEvents: core::mem::ManuallyDrop::new(None),
            }];
            let mut status = 0u32;
            let result = self.transform.ProcessOutput(0, &mut buffers, &mut status);
            let sample = core::mem::ManuallyDrop::take(&mut buffers[0].pSample);
            drop(core::mem::ManuallyDrop::take(&mut buffers[0].pEvents));
            match result {
                Ok(()) => {}
                Err(e) if e.code() == MF_E_TRANSFORM_STREAM_CHANGE => {
                    let new_type = self.transform.GetOutputAvailableType(0, 0)?;
                    self.transform.SetOutputType(0, &new_type, 0)?;
                    self.refresh_sequence_header();
                    return Ok(None);
                }
                Err(e) if e.code() == MF_E_TRANSFORM_NEED_MORE_INPUT => return Ok(None),
                Err(e) => return Err(e),
            }
            let Some(sample) = sample else { return Ok(None) };
            let keyframe = sample.GetUINT32(&MFSampleExtension_CleanPoint).unwrap_or(0) != 0;
            let sample_time = sample.GetSampleTime().unwrap_or(0);
            let buffer = sample.ConvertToContiguousBuffer()?;
            let mut ptr = std::ptr::null_mut();
            let mut len = 0u32;
            buffer.Lock(&mut ptr, None, Some(&mut len))?;
            let bytes = std::slice::from_raw_parts(ptr, len as usize).to_vec();
            buffer.Unlock()?;
            let mut data = bytes;
            if keyframe && !contains_sps(&data) && !self.sequence_header.is_empty() {
                let mut with_header = self.sequence_header.clone();
                with_header.extend_from_slice(&data);
                data = with_header;
            }
            if keyframe && self.sequence_header.is_empty() {
                self.sequence_header = extract_parameter_sets(&data);
            }
            Ok(Some(EncodedFrame { data, keyframe, sample_time }))
        }
    }
}

/// NAL units of an Annex-B buffer as (type, start, end) without start codes.
fn nal_units(data: &[u8]) -> Vec<(u8, usize, usize)> {
    let mut starts = Vec::new();
    let mut i = 0;
    while i + 3 <= data.len() {
        if data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 1 {
            starts.push((i, i + 3));
            i += 3;
        } else {
            i += 1;
        }
    }
    let mut out = Vec::new();
    for (n, &(_, s)) in starts.iter().enumerate() {
        let mut end = if n + 1 < starts.len() { starts[n + 1].0 } else { data.len() };
        while end > s && data[end - 1] == 0 {
            end -= 1; // the extra zero of a 4-byte start code
        }
        if s < data.len() {
            out.push((data[s] & 0x1F, s, end));
        }
    }
    out
}

fn contains_sps(data: &[u8]) -> bool {
    nal_units(data).iter().any(|(t, _, _)| *t == 7)
}

fn extract_parameter_sets(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    for (t, s, e) in nal_units(data) {
        if t == 7 || t == 8 {
            out.extend_from_slice(&[0, 0, 0, 1]);
            out.extend_from_slice(&data[s..e]);
        }
    }
    out
}

#[allow(dead_code)]
pub fn guid_name(g: &GUID) -> String {
    format!("{g:?}")
}
