## What's new in this version

- **The QR code always appears.** After copying your settings from an older Blender version, the
  panel could show "QR Code not available". The add-on now makes the QR code by itself, without
  extra Python packages.
- **Pair with a PIN.** The panel also shows a 6-character PIN. If you cannot scan the QR code, type
  the IP address and port in the app, tap Connect, and enter the PIN. This needs app 2.8.3.
- **Packages from another Blender version are repaired.** The add-on now detects Python packages
  that were copied from another Blender version and installs them again.

The Light edition has no changes; only its version number follows the full edition.

## Works with app 2.8.0 and newer

**This add-on works with Camera Controller app 2.8.0 and newer.** Pairing with the PIN needs app
2.8.3; older versions pair with the QR code. Your phone stays paired after the update; you do not
need to scan the QR code again.

## Which file do I need?

| File | System | Camera Streaming |
| --- | --- | --- |
| `blender_camera_controller-<version>-windows-x64.zip` | Windows (Intel/AMD) | H.264 Low Latency + MJPEG |
| `blender_camera_controller-<version>-windows-arm64.zip` | Windows on ARM | H.264 Low Latency + MJPEG |
| `blender_camera_controller-<version>-macos-arm64.zip` | macOS, Apple silicon | H.264 Low Latency + MJPEG |
| `blender_camera_controller-<version>-macos-x64.zip` | macOS, Intel | H.264 Low Latency + MJPEG |
| `blender_camera_controller-<version>-linux-mjpeg-only.zip` | **Linux** | **MJPEG only** |
| `blender_camera_controller_light-<version>.zip` | Any system | None (camera control only) |

Install: drag the ZIP onto the Blender window (Blender 4.2 or newer). Do not unzip it.

**Linux is MJPEG only.** H.264 encoding on Linux would require shipping an H.264 encoder that this
project cannot license, so the Linux package has no H.264 engine. Everything else works the same;
the phone shows the camera view with MJPEG. Screen capture needs an X11 session (Wayland is not
supported yet).

**macOS:** the H.264 engine is new; if it cannot start, the add-on falls back to MJPEG by itself.

`SHA256SUMS.txt` lists the checksum of every ZIP; the add-on's automatic updates verify it.
