###############################################################################
# Camera Controller - Screen Capture Source Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Pick the screen capture backend and pace the streaming capture loop.

On Windows the preferred backend is DXGI Desktop Duplication: it reads only
the capture area from the GPU (~1.5 ms instead of ~11 ms for GDI/MSS) and the
loop wakes when the compositor presents a new frame instead of on a fixed
sleep, which is where the latency gain comes from. Whenever DXGI cannot serve
the area (area across two displays, rotated display, Remote Desktop, another
app holding the duplication) the source falls back to MSS and retries DXGI
later. Other platforms always use MSS.
"""

import platform
import time

import numpy as np

try:
    from .streaming_settings import (
        CAPTURE_BACKEND_DEFAULT,
        CAPTURE_BACKEND_DXGI,
        CAPTURE_BACKEND_MSS,
        normalize_capture_backend,
    )
except ImportError:  # Loaded outside the add-on package (lab bench)
    from streaming_settings import (
        CAPTURE_BACKEND_DEFAULT,
        CAPTURE_BACKEND_DXGI,
        CAPTURE_BACKEND_MSS,
        normalize_capture_backend,
    )

IS_WINDOWS = platform.system() == 'Windows'

# Longest blocking wait for a new desktop frame, so the loop still notices
# stop requests and crop changes while the screen is static.
DXGI_WAIT_MS = 100
# A frame is published when it arrives at least this fraction of the target
# frame time after the previous one; faster displays (120/144 Hz) are capped.
DXGI_MIN_INTERVAL_FRACTION = 0.8
# A frame held back by the cap is published anyway after this long, so the
# last change before the screen goes static always reaches the phone.
DXGI_HELD_FLUSH_FRACTION = 1.5
DXGI_RETRY_MIN_SECONDS = 3.0
DXGI_RETRY_MAX_SECONDS = 30.0


def _area_key(area):
    return tuple(int(area[k]) for k in ('left', 'top', 'width', 'height'))


def _mss_frame(screenshot):
    """Return ``(frame, colorspace)`` for an MSS screenshot without copying."""
    width, height = screenshot.size
    if hasattr(screenshot, 'raw') and screenshot.raw:
        # MSS exposes a contiguous BGRA buffer. libjpeg-turbo accepts BGRA
        # directly, avoiding a BGRA -> BGR copy per frame.
        frame = np.frombuffer(screenshot.raw, dtype=np.uint8).reshape((height, width, 4))
        return frame, 'BGRA'
    frame = np.asarray(screenshot)
    if frame.ndim != 3:
        raise ValueError(f"Unsupported screenshot shape: {frame.shape}")
    if frame.shape[2] >= 4:
        return frame[:, :, :4], 'BGRA'
    if frame.shape[2] == 3:
        return frame, 'BGR'
    raise ValueError(f"Unsupported screenshot channel count: {frame.shape[2]}")


class ScreenCaptureSource:
    """Return paced frames of a desktop area from DXGI or MSS.

    ``sct`` is an open MSS instance owned by the caller. Only the capture
    thread calls ``next_frame``; ``set_backend`` may be called from any thread.
    """

    def __init__(self, sct, backend=CAPTURE_BACKEND_DEFAULT, log=print):
        self._sct = sct
        self._log = log
        self.requested_backend = normalize_capture_backend(backend)
        self.active_backend = CAPTURE_BACKEND_MSS
        self.fallback_reason = None
        self.last_capture_ms = 0.0
        self._dxgi = None
        self._dxgi_area = None
        self._dxgi_retry_at = 0.0
        self._dxgi_retry_delay = DXGI_RETRY_MIN_SECONDS
        self._last_publish = 0.0
        self._held = False
        self._held_frame = None

    def set_backend(self, backend):
        self.requested_backend = normalize_capture_backend(backend)

    def close(self):
        self._close_dxgi()

    def next_frame(self, area, frame_time):
        """Wait for the next frame slot and return ``(frame, colorspace)``.

        Returns ``None`` when DXGI reports no desktop change; the caller should
        simply ask again. The frame buffer is reused by the next call.
        """
        self._sync_backend(area)
        if self._dxgi is not None:
            return self._next_dxgi_frame(frame_time)
        return self._next_mss_frame(area, frame_time)

    # -- backend selection --------------------------------------------------
    def _sync_backend(self, area):
        if self.requested_backend != CAPTURE_BACKEND_DXGI or not IS_WINDOWS:
            self._close_dxgi()
            self.active_backend = CAPTURE_BACKEND_MSS
            self.fallback_reason = None
            return

        key = _area_key(area)
        if self._dxgi is not None:
            if key != self._dxgi_area:
                try:
                    self._dxgi.set_area(area)
                except Exception as exc:
                    self._fall_back(exc)
                    return
                self._dxgi_area = key
                self._last_publish = 0.0
                self._held = False
            return

        now = time.perf_counter()
        if key == self._dxgi_area and now < self._dxgi_retry_at:
            return
        if key != self._dxgi_area:
            # A new area (e.g. Blender moved back onto one display) may work
            # now, so retry right away and restart the backoff.
            self._dxgi_retry_delay = DXGI_RETRY_MIN_SECONDS
        self._dxgi_area = key
        try:
            try:
                from .windows_screen_capture import DXGIRegionCapture
            except ImportError:  # Loaded outside the add-on package (lab bench)
                from windows_screen_capture import DXGIRegionCapture
            self._dxgi = DXGIRegionCapture(area)
        except Exception as exc:
            self._fall_back(exc)
            return
        self.active_backend = CAPTURE_BACKEND_DXGI
        self.fallback_reason = None
        self._dxgi_retry_delay = DXGI_RETRY_MIN_SECONDS
        self._last_publish = 0.0
        self._held = False

    def _fall_back(self, exc):
        reason = str(exc) or exc.__class__.__name__
        if reason != self.fallback_reason:
            self._log(f"[Streaming] DXGI capture unavailable, using MSS: {reason}")
        self._close_dxgi()
        self.active_backend = CAPTURE_BACKEND_MSS
        self.fallback_reason = reason
        self._dxgi_retry_at = time.perf_counter() + self._dxgi_retry_delay
        self._dxgi_retry_delay = min(self._dxgi_retry_delay * 2.0, DXGI_RETRY_MAX_SECONDS)

    def _close_dxgi(self):
        capture = self._dxgi
        self._dxgi = None
        self._held = False
        if capture is not None:
            try:
                capture.close()
            except Exception:
                pass

    # -- pacing -------------------------------------------------------------
    def _next_dxgi_frame(self, frame_time):
        while True:
            if self._held:
                wait = self._last_publish + frame_time * DXGI_HELD_FLUSH_FRACTION - time.perf_counter()
                if wait <= 0:
                    return self._publish_dxgi(self._held_frame, time.perf_counter())
                timeout_ms = max(1, int(wait * 1000.0))
            else:
                timeout_ms = DXGI_WAIT_MS

            try:
                frame = self._dxgi.grab(timeout_ms)
            except Exception as exc:
                self._fall_back(exc)
                return None
            if frame is None:
                if self._held:
                    continue
                return None

            arrived = time.perf_counter()
            if arrived - self._last_publish >= frame_time * DXGI_MIN_INTERVAL_FRACTION:
                return self._publish_dxgi(frame, arrived)
            # Too soon for the FPS cap. Keep it: a newer frame replaces it,
            # otherwise it is flushed so the final image is never lost.
            self._held = True
            self._held_frame = frame

    def _publish_dxgi(self, frame, now):
        self._held = False
        self._held_frame = None
        self._last_publish = now
        self.last_capture_ms = self._dxgi.last_copy_ms
        return frame, 'BGRA'

    def _next_mss_frame(self, area, frame_time):
        remaining = frame_time - (time.perf_counter() - self._last_publish)
        if remaining > 0:
            # Sleep until the next capture instead of polling every millisecond.
            time.sleep(remaining)
        start = time.perf_counter()
        frame = _mss_frame(self._sct.grab(area))
        self._last_publish = start
        self.last_capture_ms = (time.perf_counter() - start) * 1000.0
        return frame
