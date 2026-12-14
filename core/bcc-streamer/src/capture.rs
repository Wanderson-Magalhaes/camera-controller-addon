//! Windows capture that never leaves the GPU.
//!
//! DXGI Desktop Duplication → copy of the whole monitor in a GPU texture →
//! D3D11 video processor: crop + scale + BGRA→NV12 in one pass → NV12 texture
//! handed to the encoder. Nothing is read back to the CPU.

use windows::Win32::Foundation::{HMODULE, RECT};
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_UNKNOWN, D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_11_1};
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::*;
use windows::Win32::Graphics::Dxgi::*;
use windows::core::{Interface, Result};

/// One D3D11 device on the adapter that drives the captured monitor; shared with the encoder.
#[derive(Clone)]
pub struct Gpu {
    pub device: ID3D11Device,
    pub context: ID3D11DeviceContext,
    pub video_device: ID3D11VideoDevice,
    pub video_context: ID3D11VideoContext,
    pub adapter_luid: (u32, i32),
    pub adapter_name: String,
}

/// The output (monitor) containing a desktop point, and its adapter.
pub fn find_output(x: i32, y: i32) -> Result<(IDXGIAdapter1, IDXGIOutput1, RECT)> {
    unsafe {
        let factory: IDXGIFactory1 = CreateDXGIFactory1()?;
        let mut first = None;
        let mut a = 0;
        while let Ok(adapter) = factory.EnumAdapters1(a) {
            let mut o = 0;
            while let Ok(output) = adapter.EnumOutputs(o) {
                let desc = output.GetDesc()?;
                let r = desc.DesktopCoordinates;
                let output1: IDXGIOutput1 = output.cast()?;
                if x >= r.left && x < r.right && y >= r.top && y < r.bottom {
                    return Ok((adapter, output1, r));
                }
                if first.is_none() {
                    first = Some((adapter.clone(), output1, r));
                }
                o += 1;
            }
            a += 1;
        }
        first.ok_or_else(|| windows::core::Error::new(DXGI_ERROR_NOT_FOUND, "no display output"))
    }
}

impl Gpu {
    pub fn new(adapter: &IDXGIAdapter1) -> Result<Self> {
        unsafe {
            let mut device = None;
            let mut context = None;
            D3D11CreateDevice(
                adapter,
                D3D_DRIVER_TYPE_UNKNOWN,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT,
                Some(&[D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0]),
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )?;
            let device = device.unwrap();
            let context = context.unwrap();
            // Media Foundation uses the same device from its own threads.
            let mt: ID3D11Multithread = device.cast()?;
            let _ = mt.SetMultithreadProtected(true);
            let desc = adapter.GetDesc1()?;
            let name_len = desc.Description.iter().position(|c| *c == 0).unwrap_or(desc.Description.len());
            Ok(Self {
                video_device: device.cast()?,
                video_context: context.cast()?,
                device,
                context,
                adapter_luid: (desc.AdapterLuid.LowPart, desc.AdapterLuid.HighPart),
                adapter_name: String::from_utf16_lossy(&desc.Description[..name_len]),
            })
        }
    }

    pub fn texture(&self, width: u32, height: u32, format: DXGI_FORMAT, bind: D3D11_BIND_FLAG) -> Result<ID3D11Texture2D> {
        let desc = D3D11_TEXTURE2D_DESC {
            Width: width,
            Height: height,
            MipLevels: 1,
            ArraySize: 1,
            Format: format,
            SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
            Usage: D3D11_USAGE_DEFAULT,
            BindFlags: bind.0 as u32,
            CPUAccessFlags: 0,
            MiscFlags: 0,
        };
        let mut texture = None;
        unsafe { self.device.CreateTexture2D(&desc, None, Some(&mut texture))? };
        Ok(texture.unwrap())
    }
}

pub enum Acquired {
    /// The desktop changed; the monitor copy is up to date.
    NewFrame,
    /// Nothing new within the timeout (or only the cursor moved).
    Timeout,
}

/// Desktop Duplication of one monitor into a persistent GPU copy.
pub struct DesktopCapture {
    gpu: Gpu,
    output: IDXGIOutput1,
    duplication: Option<IDXGIOutputDuplication>,
    /// Monitor rectangle in desktop coordinates.
    pub desktop: RECT,
    /// Whole-monitor BGRA copy; the video processor crops from it.
    pub monitor_copy: ID3D11Texture2D,
    pub has_frame: bool,
}

impl DesktopCapture {
    pub fn new(gpu: Gpu, output: IDXGIOutput1, desktop: RECT) -> Result<Self> {
        let width = (desktop.right - desktop.left) as u32;
        let height = (desktop.bottom - desktop.top) as u32;
        let monitor_copy = gpu.texture(width, height, DXGI_FORMAT_B8G8R8A8_UNORM, D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE)?;
        let mut capture = Self { gpu, output, duplication: None, desktop, monitor_copy, has_frame: false };
        capture.duplicate()?;
        Ok(capture)
    }

    fn duplicate(&mut self) -> Result<()> {
        self.duplication = None;
        self.duplication = Some(unsafe { self.output.DuplicateOutput(&self.gpu.device)? });
        Ok(())
    }

    /// Wait up to `timeout_ms` for the compositor to present a new desktop frame.
    pub fn acquire(&mut self, timeout_ms: u32) -> Result<Acquired> {
        if self.duplication.is_none() {
            self.duplicate()?;
        }
        let duplication = self.duplication.as_ref().unwrap();
        let mut info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut resource = None;
        match unsafe { duplication.AcquireNextFrame(timeout_ms, &mut info, &mut resource) } {
            Ok(()) => {}
            Err(e) if e.code() == DXGI_ERROR_WAIT_TIMEOUT => return Ok(Acquired::Timeout),
            Err(e) if e.code() == DXGI_ERROR_ACCESS_LOST => {
                // Resolution change, UAC, full-screen app: duplicate again next call.
                self.duplication = None;
                return Ok(Acquired::Timeout);
            }
            Err(e) => return Err(e),
        }
        // LastPresentTime == 0: only the cursor changed, or the first (black) frame
        // after DuplicateOutput. Never use it as an image.
        let result = if info.LastPresentTime != 0 {
            if let Some(resource) = resource {
                let texture: ID3D11Texture2D = resource.cast()?;
                unsafe { self.gpu.context.CopyResource(&self.monitor_copy, &texture) };
                self.has_frame = true;
                Acquired::NewFrame
            } else {
                Acquired::Timeout
            }
        } else {
            Acquired::Timeout
        };
        unsafe { duplication.ReleaseFrame()? };
        Ok(result)
    }
}

/// Crop + scale + BGRA→NV12 (BT.709 limited range) on the GPU video processor.
pub struct Converter {
    gpu: Gpu,
    processor: ID3D11VideoProcessor,
    input_view: ID3D11VideoProcessorInputView,
    outputs: Vec<(ID3D11Texture2D, ID3D11VideoProcessorOutputView)>,
    next: usize,
    pub out_width: u32,
    pub out_height: u32,
}

impl Converter {
    pub fn new(gpu: &Gpu, source: &ID3D11Texture2D, in_width: u32, in_height: u32, out_width: u32, out_height: u32, ring: usize) -> Result<Self> {
        unsafe {
            let content = D3D11_VIDEO_PROCESSOR_CONTENT_DESC {
                InputFrameFormat: D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
                InputFrameRate: DXGI_RATIONAL { Numerator: 60, Denominator: 1 },
                InputWidth: in_width,
                InputHeight: in_height,
                OutputFrameRate: DXGI_RATIONAL { Numerator: 60, Denominator: 1 },
                OutputWidth: out_width,
                OutputHeight: out_height,
                Usage: D3D11_VIDEO_USAGE_OPTIMAL_SPEED,
            };
            let enumerator = gpu.video_device.CreateVideoProcessorEnumerator(&content)?;
            let processor = gpu.video_device.CreateVideoProcessor(&enumerator, 0)?;
            let input_desc = D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC {
                FourCC: 0,
                ViewDimension: D3D11_VPIV_DIMENSION_TEXTURE2D,
                Anonymous: D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0 { Texture2D: D3D11_TEX2D_VPIV { MipSlice: 0, ArraySlice: 0 } },
            };
            let mut input_view = None;
            gpu.video_device.CreateVideoProcessorInputView(source, &enumerator, &input_desc, Some(&mut input_view))?;
            let output_desc = D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC {
                ViewDimension: D3D11_VPOV_DIMENSION_TEXTURE2D,
                Anonymous: D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0 { Texture2D: D3D11_TEX2D_VPOV { MipSlice: 0 } },
            };
            let mut outputs = Vec::with_capacity(ring);
            for _ in 0..ring {
                let texture = gpu.texture(out_width, out_height, DXGI_FORMAT_NV12, D3D11_BIND_RENDER_TARGET)?;
                let mut view = None;
                gpu.video_device.CreateVideoProcessorOutputView(&texture, &enumerator, &output_desc, Some(&mut view))?;
                outputs.push((texture, view.unwrap()));
            }
            let vc = &gpu.video_context;
            // Input: full-range RGB. Output: BT.709 YCbCr, 16-235 (what decoders assume).
            vc.VideoProcessorSetStreamColorSpace(&processor, 0, &D3D11_VIDEO_PROCESSOR_COLOR_SPACE { _bitfield: 0 });
            vc.VideoProcessorSetOutputColorSpace(&processor, &D3D11_VIDEO_PROCESSOR_COLOR_SPACE { _bitfield: (1 << 2) | (1 << 4) });
            vc.VideoProcessorSetStreamAutoProcessingMode(&processor, 0, false);
            let full = RECT { left: 0, top: 0, right: out_width as i32, bottom: out_height as i32 };
            vc.VideoProcessorSetStreamDestRect(&processor, 0, true, Some(&full));
            vc.VideoProcessorSetOutputTargetRect(&processor, true, Some(&full));
            Ok(Self {
                gpu: gpu.clone(),
                processor,
                input_view: input_view.unwrap(),
                outputs,
                next: 0,
                out_width,
                out_height,
            })
        }
    }

    /// Convert `source_rect` (monitor pixels) into the next NV12 texture of the ring.
    pub fn convert(&mut self, source_rect: RECT) -> Result<ID3D11Texture2D> {
        let (texture, view) = &self.outputs[self.next];
        self.next = (self.next + 1) % self.outputs.len();
        unsafe {
            let vc = &self.gpu.video_context;
            vc.VideoProcessorSetStreamSourceRect(&self.processor, 0, true, Some(&source_rect));
            let stream = D3D11_VIDEO_PROCESSOR_STREAM {
                Enable: true.into(),
                pInputSurface: core::mem::ManuallyDrop::new(Some(self.input_view.clone())),
                ..Default::default()
            };
            let streams = [stream];
            let result = vc.VideoProcessorBlt(&self.processor, view, 0, &streams);
            let [mut stream] = streams;
            core::mem::ManuallyDrop::drop(&mut stream.pInputSurface);
            result?;
        }
        Ok(texture.clone())
    }
}
