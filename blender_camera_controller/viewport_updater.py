###############################################################################
# Camera Controller - Viewport Updater Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import bpy
from bpy.app.handlers import persistent

from .auto_crop_detector import apply_auto_capture_to_scene, build_auto_crop_sample
from .utils import debug_print


viewport_update_active = False
last_capture_area = None
last_error_message = None
pending_capture_area = None
pending_capture_hits = 0


@persistent
def on_project_load(dummy):
    """Reset the capture area signature and error states on project load to ensure fresh detection."""
    global last_capture_area, last_error_message, pending_capture_area, pending_capture_hits
    last_capture_area = None
    last_error_message = None
    pending_capture_area = None
    pending_capture_hits = 0
    debug_print("Viewport updater state reset due to project load")


def _capture_signature(capture_area):
    if not capture_area:
        return None
    return (
        int(capture_area.get("left", 0)),
        int(capture_area.get("top", 0)),
        int(capture_area.get("width", 0)),
        int(capture_area.get("height", 0)),
        int(capture_area.get("monitor_id", 0)),
    )


def _signatures_within_tolerance(current_signature, reference_signature, tolerance=2):
    if not current_signature or not reference_signature:
        return False
    if current_signature[4] != reference_signature[4]:
        return False
    return all(
        abs(int(current_signature[index]) - int(reference_signature[index])) <= tolerance
        for index in range(4)
    )


def update_capture_area():
    """Timer callback that keeps the streaming crop synced with the visible camera frame."""
    global last_capture_area, last_error_message, pending_capture_area, pending_capture_hits

    try:
        from .streaming_manager import streaming_running, streaming_server, apply_streaming_inner_crop, update_streaming_crop_area

        if not streaming_running or not streaming_server:
            debug_print("Stopping automatic viewport monitoring because streaming is inactive")
            return None

        scene = getattr(bpy.context, "scene", None)
        if not scene or getattr(scene, "streaming_use_manual_fallback", False):
            debug_print("Stopping automatic viewport monitoring because manual fallback is active")
            return None

        sample = build_auto_crop_sample()
        apply_auto_capture_to_scene(scene, sample)

        if not sample.get("ok"):
            error_message = sample.get("error", "Automatic framing is unavailable.")
            if error_message != last_error_message:
                debug_print(f"Automatic framing unavailable: {error_message}")
                last_error_message = error_message
            return 0.5

        last_error_message = None
        capture_area = apply_streaming_inner_crop(scene, sample["capture_absolute"])
        signature = _capture_signature(capture_area)
        if last_capture_area is None:
            update_streaming_crop_area(capture_area)
            last_capture_area = signature
            pending_capture_area = None
            pending_capture_hits = 0
            debug_print(
                "Updated automatic capture area: "
                f"{capture_area['width']}x{capture_area['height']} "
                f"at ({capture_area['left']}, {capture_area['top']})"
            )
        elif _signatures_within_tolerance(signature, last_capture_area):
            pending_capture_area = None
            pending_capture_hits = 0
        elif signature == pending_capture_area:
            pending_capture_hits += 1
            if pending_capture_hits >= 2:
                update_streaming_crop_area(capture_area)
                last_capture_area = signature
                pending_capture_area = None
                pending_capture_hits = 0
                debug_print(
                    "Updated automatic capture area: "
                    f"{capture_area['width']}x{capture_area['height']} "
                    f"at ({capture_area['left']}, {capture_area['top']})"
                )
        else:
            pending_capture_area = signature
            pending_capture_hits = 1

        return 0.25

    except Exception as e:
        debug_print(f"Error updating automatic capture area: {e}")
        return 0.5


def start_viewport_monitoring():
    """Start monitoring viewport changes for automatic crop updates."""
    global viewport_update_active

    if viewport_update_active:
        return

    viewport_update_active = True
    bpy.app.timers.register(update_capture_area, persistent=True)
    if on_project_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(on_project_load)
    debug_print("Started automatic viewport monitoring")


def stop_viewport_monitoring():
    """Stop monitoring viewport changes."""
    global viewport_update_active, last_capture_area, last_error_message, pending_capture_area, pending_capture_hits

    viewport_update_active = False
    last_capture_area = None
    last_error_message = None
    pending_capture_area = None
    pending_capture_hits = 0

    if bpy.app.timers.is_registered(update_capture_area):
        bpy.app.timers.unregister(update_capture_area)

    if on_project_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(on_project_load)

    debug_print("Stopped automatic viewport monitoring")
