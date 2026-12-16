## What's fixed in this version

- **Opening a project directly no longer gets stuck.** If you opened Blender by double-clicking
  a `.blend` file, the Camera Controller panel could stay on "Installing Dependencies... 0/16"
  forever and the add-on never finished starting. It now starts normally however you open Blender.
- **Light edition: the zoom matches your camera again.** In the same situation, the Light
  edition's zoom slider ignored the camera's lens and started at 0. It now reads the lens when
  the project opens.

## Works with app 2.8.0

**This add-on works with Camera Controller app 2.8.0 with no issues.** There is no new app
version: keep the app you have. Version 2.8.1 only fixes the add-on; the connection between the
app and Blender is unchanged, so every app feature works exactly as before. Your phone stays
paired after the update; you do not need to scan the QR code again.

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
