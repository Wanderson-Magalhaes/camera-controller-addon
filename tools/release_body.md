## What's fixed in this version

- **Mac: starting the server no longer closes Blender.** On macOS, the full edition could close
  Blender when you started the server, with the message "Invalid dylib load". The add-on now uses
  a system encryption library that macOS allows.
- **A clear message instead of a failure.** If the encryption the phone connection needs is not
  available on your computer, the add-on now tells you so and does not start the server.

The Light edition has no changes; only its version number follows the full edition.

## Works with app 2.8.0 and newer

**This add-on works with Camera Controller app 2.8.0, 2.8.1, and 2.8.2.** The connection between
the app and Blender is unchanged. Your phone stays paired after the update; you do not need to
scan the QR code again.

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
