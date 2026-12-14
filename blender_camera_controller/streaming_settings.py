###############################################################################
# Camera Controller - Streaming Settings
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################

JPEG_QUALITY_DEFAULT = 80
JPEG_QUALITY_VALUES = (100, 90, 80, 70, 60, 50, 40, 30, 20, 10)
JPEG_QUALITY_VALUE_SET = frozenset(JPEG_QUALITY_VALUES)

JPEG_QUALITY_ENUM_ITEMS = tuple(
    (
        str(value),
        f"{value}%" + (" (Default)" if value == JPEG_QUALITY_DEFAULT else ""),
        (
            f"Encode new streaming frames at {value}% JPEG quality; lower values "
            "reduce bandwidth and decoding load on less powerful phones"
        ),
    )
    for value in JPEG_QUALITY_VALUES
)


def normalize_jpeg_quality(value, default=JPEG_QUALITY_DEFAULT):
    """Return an allowed JPEG quality, falling back safely for invalid values."""
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        normalized = int(default)

    if normalized in JPEG_QUALITY_VALUE_SET:
        return normalized

    try:
        fallback = int(default)
    except (TypeError, ValueError):
        fallback = JPEG_QUALITY_DEFAULT
    return fallback if fallback in JPEG_QUALITY_VALUE_SET else JPEG_QUALITY_DEFAULT


# Screen capture backend (Windows only; other platforms always use MSS).
CAPTURE_BACKEND_DXGI = "DXGI"
CAPTURE_BACKEND_MSS = "MSS"
CAPTURE_BACKEND_DEFAULT = CAPTURE_BACKEND_DXGI
CAPTURE_BACKENDS = (CAPTURE_BACKEND_DXGI, CAPTURE_BACKEND_MSS)

CAPTURE_BACKEND_ENUM_ITEMS = (
    (
        CAPTURE_BACKEND_DXGI,
        "DXGI (Default)",
        (
            "Capture with DXGI Desktop Duplication for lower latency and CPU use; "
            "falls back to MSS automatically when DXGI is unavailable (area across "
            "two displays, rotated display, Remote Desktop)"
        ),
    ),
    (
        CAPTURE_BACKEND_MSS,
        "MSS",
        "Always capture with MSS (GDI), the compatibility mode used before DXGI",
    ),
)


def normalize_capture_backend(value):
    """Return an allowed capture backend id, falling back to the default."""
    value = str(value or "").upper()
    return value if value in CAPTURE_BACKENDS else CAPTURE_BACKEND_DEFAULT


# Streaming codec. MJPEG over HTTP stays the default and the fallback; H.264
# over UDP comes from the native engine (bcc-streamer, see video_stream.py),
# which sets size, bitrate and encoder by itself.
STREAMING_CODEC_MJPEG = "MJPEG"
STREAMING_CODEC_H264 = "H264"
STREAMING_CODEC_DEFAULT = STREAMING_CODEC_MJPEG
STREAMING_CODECS = (STREAMING_CODEC_MJPEG, STREAMING_CODEC_H264)

STREAMING_CODEC_ENUM_ITEMS = (
    (
        STREAMING_CODEC_MJPEG,
        "MJPEG (Default)",
        "JPEG frames over HTTP; works with every app version",
    ),
    (
        STREAMING_CODEC_H264,
        "H.264 Low Latency (Experimental)",
        (
            "Hardware H.264 over UDP to the app's native player, about 10x less "
            "bandwidth than MJPEG at the same quality. Uses the add-on's native "
            "engine; the app falls back to MJPEG when this system has none or "
            "it cannot play it"
        ),
    ),
)

def normalize_streaming_codec(value):
    value = str(value or "").upper()
    return value if value in STREAMING_CODECS else STREAMING_CODEC_DEFAULT
