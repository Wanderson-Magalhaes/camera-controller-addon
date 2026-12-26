# Camera Controller — Blender add-ons

Control Blender's camera from your phone with the **Camera Controller** Android app:
rotation, walk, height, zoom, World Tracking (ARCore), recording, and a live view of the
camera on the phone.

> [!IMPORTANT]
> ### Get the Camera Controller app on Google Play
>
> <a href="https://play.google.com/store/apps/details?id=com.wpm.blender_camera_controller"><img alt="Get it on Google Play" src="https://play.google.com/intl/en_us/badges/static/images/badges/en_badge_web_generic.png" height="72"></a>
>
> Try it for free in Demo mode, then unlock Plus with an access plan on Google Play.
>
> <sub>Prefer a permanent license instead of a Google Play plan? Buy a lifetime Plus license key on
> [Gumroad](https://blender-addons.gumroad.com/l/blender_camera_controller_addon) and register it in the app.</sub>

The Android app is **closed-source commercial software**. Only what is in this repository, the
Blender add-ons and their streaming engine, is open source, released under the GPL as Blender's
add-on guidelines require.

This repository holds the open-source parts:

| Folder | What it is |
|---|---|
| `blender_camera_controller/` | Full add-on: control + camera streaming (MJPEG, low-latency H.264) + QR code and PIN pairing |
| `blender_camera_controller_light/` | Light add-on: control only, no extra dependencies, no streaming |
| `core/bcc-streamer/` | Native low-latency streaming engine (Rust): GPU capture + hardware H.264 |
| `tools/package_release.py` | Builds the release ZIPs and `SHA256SUMS.txt` |

## Install

1. Download the ZIP for your system from **Releases**:
   - `blender_camera_controller-<version>-windows-x64.zip` (or `-windows-arm64`, `-macos-arm64`, `-macos-x64`): full add-on with the native H.264 engine;
   - `blender_camera_controller-<version>-linux-mjpeg-only.zip`: full add-on for **Linux, MJPEG only** (see below);
   - `blender_camera_controller_light-<version>.zip`: Light edition.
2. Drag the ZIP onto the Blender window, or *Edit → Preferences → Get Extensions → ⌄ → Install from Disk*. Do not unzip it.
3. Requires Blender 4.2 or newer.

### Updates

With **Allow Online Access** on (*Preferences → System → Network*), the add-on checks this
repository's latest release shortly after Blender starts and when you click **Check for Updates**
in its panel. A newer version is downloaded, its SHA-256 is checked against the release's
`SHA256SUMS.txt`, and it is installed only after you click **Install**.

## Security

- **Pairing:** the QR code in the panel carries a 256-bit pairing key and the computer's id. The
  phone stores it once (Android Keystore). Each connection derives a fresh session key
  (HMAC-SHA256 with a per-session salt); the pairing key never travels in the clear.
- **PIN:** a phone can pair with the 6-character PIN in the panel instead. The PIN drives a
  password-authenticated key exchange (CPace-style, 2048-bit MODP group), and the pairing key is
  sent sealed with its result. A recording cannot be used to guess the PIN; it is replaced after
  five wrong attempts, after each pairing and at every server start. See `pin_pairing.py`.
- **Control channel:** commands are sealed with AES-256-GCM and protected against replay.
  Blender accepts paired phones only and ignores any unencrypted command; this cannot be turned
  off. *Forget Paired Phones* revokes every pairing.
- **One phone at a time:** while a phone controls Blender, other phones are refused and told why.
- **H.264 video:** every UDP datagram is AES-256-GCM sealed.
- **Browser pages:** the camera view (MJPEG) and the Crop Configuration page require a private
  access token; without it every request is refused.
- **Updates:** downloaded only from this repository's releases, checked against `SHA256SUMS.txt`,
  installed only after the user clicks Install.
- **Light edition:** has no QR code, pairing or encryption. Its control channel accepts commands
  from any device on the local network while its server runs: use it only on a network you trust.

Report security problems privately to the address in the add-on's About panel rather than in a
public issue.

## Native engine (`core/bcc-streamer`)

- **Windows:** DXGI Desktop Duplication → D3D11 video processor (crop, scale, BGRA→NV12 on the
  GPU) → Media Foundation hardware H.264 (NVIDIA, AMD, Intel).
- **macOS 12.3+:** ScreenCaptureKit (crop, scale, NV12 on the GPU) → VideoToolbox low-latency
  H.264. macOS asks once for Screen Recording permission for Blender.

Frames never reach the CPU before encoding. See `core/bcc-streamer/README.md`.

```powershell
cd core/bcc-streamer
cargo build --release
cargo test
```

The add-on picks `bin/<platform>/bcc-streamer[.exe]` for the running system and architecture by itself.

### Linux: MJPEG only

There is no H.264 engine for Linux, on purpose. Windows and macOS encode with the H.264 encoder that
ships with the operating system (Media Foundation, VideoToolbox), which is licensed by Microsoft and
Apple. Linux has no such licensed system encoder, and this project cannot license one to ship, so
the Linux package streams MJPEG only. Everything else works the same. Screen capture on Linux needs
an X11 session (Wayland is not supported yet).

## License

GPL-3.0-or-later, see `LICENSE`. Third-party Rust crates keep their own (MIT/Apache-2.0) licenses.
