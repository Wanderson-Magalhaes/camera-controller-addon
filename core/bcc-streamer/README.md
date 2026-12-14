# bcc-streamer — native low-latency H.264 engine

Rust process started by the Blender add-on (`video_stream.NativeStreamerProcess`)
when Streaming Codec = H.264. It is the add-on's only H.264 sender: it chooses
the output size, bitrate and encoder by itself. Wire format: `bcc-udp-h264-v2`
(AES-256-GCM). The add-on looks for it in `bin/<platform>/` (windows-x64,
windows-arm64, linux-x64, linux-arm64, macos-x64, macos-arm64).

```text
DXGI Desktop Duplication (event-driven, GPU)
→ copy of the monitor in a D3D11 texture
→ D3D11 video processor: crop + scale + BGRA→NV12 BT.709 in one pass (GPU)
→ Media Foundation hardware H.264 MFT (NVIDIA / AMD / Intel, same API),
  low-latency mode, CBR with a one-frame VBV, on-demand IDR
→ fragments + XOR parity → UDP (4 MB send buffer)
← 16-byte echo per frame rendered on the phone → capture-to-screen latency
```

No frame is copied to the CPU before it is encoded.

## Build

```powershell
cargo build --release   # -> native/bcc-streamer/target/release/bcc-streamer.exe (git-ignored)
cargo test
```

The add-on looks for `bin/<platform>/bcc-streamer(.exe)` inside its installed
folder, or the `BCC_STREAMER` environment variable.

`build.py` never packages the add-on's own `bin/` folder, and refuses to embed
in the app any add-on ZIP that contains `bin/` (the APK must not carry desktop
executables). Tests and releases put the engine into the ZIP explicitly:
`build.build_blender_addon_zip(..., native_binaries={"windows-x64": path})`;
the e2e scripts use `target/release/bcc-streamer.exe` by default.

## Self-tests

```powershell
bcc-streamer --selftest-capture out.pgm      # capture + GPU NV12, writes the luma plane
bcc-streamer --selftest-encode out.h264 5    # + Media Foundation encode, prints latency
```

## Process protocol

stdin (one JSON object per line, from the add-on only):

```json
{"cmd":"configure","area":{"left":0,"top":0,"width":1280,"height":720},"fps":60,"bitrate_kbps":0,"max_long_edge":1920}
{"cmd":"subscribe","ip":"192.168.0.5","port":43833,"w":2340,"h":1080,"fit":"contain","need_keyframe":false,"stats":{}}
{"cmd":"unsubscribe","ip":"192.168.0.5","port":43833}
{"cmd":"stop"}
```

stdout: `{"event":"ready",...}`, `{"event":"stats",...}` every second, `{"event":"error",...}`.
Closing stdin (Blender exited) ends the process.

## Not done yet

- Linux (PipeWire portal capture + VAAPI) and macOS (ScreenCaptureKit + VideoToolbox).
- Windows Graphics Capture as an alternative to DXGI.
- Encryption with a key from the QR code.
- Tested only on NVIDIA (RTX 4070 Ti SUPER); AMD and Intel MFTs use the same code path but are unmeasured.
