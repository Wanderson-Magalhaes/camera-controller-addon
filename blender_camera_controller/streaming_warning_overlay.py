###############################################################################
# Camera Controller - Streaming Warning Overlay
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import math
import time

import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from .auto_crop_detector import (
    enum_display_monitors,
    get_best_view3d_context,
    get_scene_from_view,
    project_camera_frame_to_region,
)
from .utils import debug_print


warning_draw_handler = None
warning_overlay_active = False
_monitor_cache = None
_monitor_cache_timestamp = 0.0
_monitor_cache_ttl = 1.0
_warning_layout_cache = None
_frame_rect_cache = None
_capture_signature_cache = None
_warning_visibility_cache = {
    "visible": False,
    "show_hits": 0,
    "hide_hits": 0,
}


def _iter_view3d_areas():
    context = bpy.context
    for window in context.window_manager.windows:
        if not window.screen:
            continue
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                yield area


def _tag_redraw_view3d():
    for area in _iter_view3d_areas():
        area.tag_redraw()


def _capture_signature(capture_state):
    if not capture_state:
        return None
    return (
        int(capture_state.get("monitor_id", 0) or 0),
        int(round(float(capture_state.get("width", 0) or 0))),
        int(round(float(capture_state.get("height", 0) or 0))),
    )


def notify_streaming_warning_overlay_capture_changed(capture_state=None):
    global _warning_layout_cache, _frame_rect_cache, _capture_signature_cache

    signature = _capture_signature(capture_state)
    if signature == _capture_signature_cache:
        _tag_redraw_view3d()
        return

    _capture_signature_cache = signature
    _warning_layout_cache = None
    _frame_rect_cache = None
    _tag_redraw_view3d()


def _overlay_redraw_timer():
    if not warning_overlay_active:
        return None

    if _is_streaming_active():
        _tag_redraw_view3d()
        return 0.1

    return 0.25


def _is_streaming_active():
    try:
        from .streaming_manager import streaming_running

        return bool(streaming_running)
    except Exception:
        return False


def _get_monitor_map():
    global _monitor_cache, _monitor_cache_timestamp

    now = time.time()
    if _monitor_cache is None or now - _monitor_cache_timestamp >= _monitor_cache_ttl:
        monitors = enum_display_monitors()
        _monitor_cache = {int(item["monitor_id"]): item for item in monitors}
        _monitor_cache_timestamp = now
    return _monitor_cache


def _get_live_capture_state(scene):
    try:
        from .streaming_manager import streaming_server

        if streaming_server:
            capture_state = getattr(streaming_server, "_custom_capture_area", None)
            if hasattr(streaming_server, "lock"):
                with streaming_server.lock:
                    capture_state = getattr(streaming_server, "_custom_capture_area", None)
            if capture_state:
                monitor_id = int(capture_state.get("monitor_id", 0) or 0)
                crop_width = float(capture_state.get("width", 0) or 0)
                crop_height = float(capture_state.get("height", 0) or 0)
                if monitor_id > 0 and crop_width > 0 and crop_height > 0:
                    return {
                        "monitor_id": monitor_id,
                        "width": crop_width,
                        "height": crop_height,
                    }
    except Exception:
        pass

    selected_monitor_id = int(getattr(scene, "streaming_selected_monitor", 0) or 0)
    crop_width = float(getattr(scene, "streaming_crop_width", 0) or 0)
    crop_height = float(getattr(scene, "streaming_crop_height", 0) or 0)
    if selected_monitor_id <= 0 or crop_width <= 0 or crop_height <= 0:
        return None

    return {
        "monitor_id": selected_monitor_id,
        "width": crop_width,
        "height": crop_height,
    }


def _get_capture_percentage(scene):
    capture_state = _get_live_capture_state(scene)
    if not capture_state:
        return None

    monitor = _get_monitor_map().get(capture_state["monitor_id"])
    if not monitor:
        return None

    monitor_width, monitor_height = monitor.get("size", (0.0, 0.0))
    if monitor_width <= 0 or monitor_height <= 0:
        return None

    capture_area = capture_state["width"] * capture_state["height"]
    monitor_area = float(monitor_width) * float(monitor_height)
    if capture_area <= 0 or monitor_area <= 0:
        return None

    percentage = (capture_area / monitor_area) * 100.0
    return max(0.0, min(percentage, 100.0))


def _get_frame_rect_region():
    view_ctx = get_best_view3d_context()
    if not view_ctx:
        return None

    scene = get_scene_from_view(view_ctx)
    camera = scene.camera if scene and scene.camera and scene.camera.type == "CAMERA" else None
    if not camera:
        return None

    region_3d = view_ctx["region_3d"]
    if not region_3d or region_3d.view_perspective != "CAMERA":
        return None

    frame = project_camera_frame_to_region(scene, view_ctx["region"], region_3d, camera)
    if not frame:
        return None

    return frame.get("visible_rect_region") or frame.get("rect_region")


def _capsule_points(x, y, width, height, segments=16):
    radius = height / 2.0
    left_center = (x + radius, y + radius)
    right_center = (x + width - radius, y + radius)
    points = []

    for index in range(segments + 1):
        angle = math.pi / 2.0 + (math.pi * index / segments)
        points.append(
            (
                left_center[0] + math.cos(angle) * radius,
                left_center[1] + math.sin(angle) * radius,
            )
        )

    for index in range(segments + 1):
        angle = -math.pi / 2.0 + (math.pi * index / segments)
        points.append(
            (
                right_center[0] + math.cos(angle) * radius,
                right_center[1] + math.sin(angle) * radius,
            )
        )

    return points


def _draw_capsule(x, y, width, height, fill_color, border_color):
    points = _capsule_points(x, y, width, height)
    gpu.state.blend_set("ALPHA")
    try:
        shader = gpu.shader.from_builtin("UNIFORM_COLOR")
        shader.bind()

        shader.uniform_float("color", fill_color)
        fill_batch = batch_for_shader(shader, "TRI_FAN", {"pos": points})
        fill_batch.draw(shader)

        outline_points = points + [points[0]]
        shader.uniform_float("color", border_color)
        outline_batch = batch_for_shader(shader, "LINE_STRIP", {"pos": outline_points})
        outline_batch.draw(shader)
    finally:
        gpu.state.blend_set("NONE")


def _snap_pixel(value):
    return int(round(value))


def _stabilize_layout(box_x, box_y, box_width, box_height, *, percentage, region):
    global _warning_layout_cache

    current = {
        "x": box_x,
        "y": box_y,
        "width": box_width,
        "height": box_height,
        "percentage": percentage,
        "region_size": (int(region.width), int(region.height)),
    }

    previous = _warning_layout_cache
    if not previous:
        _warning_layout_cache = current
        return current

    same_context = (
        previous.get("percentage") == current["percentage"]
        and previous.get("region_size") == current["region_size"]
        and previous.get("width") == current["width"]
        and previous.get("height") == current["height"]
    )
    if same_context:
        if abs(current["x"] - previous["x"]) <= 2:
            current["x"] = previous["x"]
        if abs(current["y"] - previous["y"]) <= 2:
            current["y"] = previous["y"]

    _warning_layout_cache = current
    return current


def _should_show_warning(percentage):
    global _warning_visibility_cache

    # Show the warning as soon as the capture reaches 40% of the monitor area,
    # but keep a small hide hysteresis so brief layout jitter does not flicker.
    threshold = 40.0
    show_required_hits = 1
    hide_required_hits = 2

    state = _warning_visibility_cache
    if percentage is None:
        state["show_hits"] = 0
        state["hide_hits"] += 1
        if state["hide_hits"] >= hide_required_hits:
            state["visible"] = False
        return state["visible"]

    if state["visible"]:
        state["show_hits"] = 0
        if percentage < threshold:
            state["hide_hits"] += 1
            if state["hide_hits"] >= hide_required_hits:
                state["visible"] = False
                state["hide_hits"] = 0
        else:
            state["hide_hits"] = 0
        return state["visible"]

    state["hide_hits"] = 0
    if percentage >= threshold:
        state["show_hits"] += 1
        if state["show_hits"] >= show_required_hits:
            state["visible"] = True
            state["show_hits"] = 0
    else:
        state["show_hits"] = 0

    return state["visible"]


def draw_streaming_warning_overlay():
    global _frame_rect_cache

    scene = getattr(bpy.context, "scene", None)
    if not scene:
        return
    if not _is_streaming_active():
        return
    if not getattr(scene, "streaming_show_resolution_warning", True):
        return

    percentage = _get_capture_percentage(scene)
    if not _should_show_warning(percentage):
        _frame_rect_cache = None
        return

    percentage_label = int(round(percentage))

    frame_rect = _get_frame_rect_region()
    if frame_rect:
        _frame_rect_cache = frame_rect
    else:
        frame_rect = _frame_rect_cache
    if not frame_rect:
        return

    region = getattr(bpy.context, "region", None)
    if not region:
        return

    frame_left, frame_bottom, frame_right, _ = frame_rect
    frame_center_x = (frame_left + frame_right) / 2.0
    frame_width = max(1.0, frame_right - frame_left)

    font_id = 0
    font_size = max(9, min(14, int(min(region.height, frame_width) * 0.0144)))
    line_gap = max(3, int(font_size * 0.28))
    padding_x = max(12, int(font_size * 1.05))
    padding_y = max(7, int(font_size * 0.55))
    gap_below_frame = max(10, int(font_size * 0.75))

    lines = [
        f"Warning: capture area is {percentage_label}% of the monitor area. Try keeping it at 40% or less to avoid lower streaming FPS.",
    ]

    blf.size(font_id, font_size)
    max_text_width = 0.0
    for line in lines:
        line_width, _ = blf.dimensions(font_id, line)
        max_text_width = max(max_text_width, line_width)

    line_height = font_size + line_gap
    box_width = max_text_width + padding_x * 2
    box_height = len(lines) * line_height + padding_y * 2 - line_gap
    box_x = frame_center_x - (box_width / 2.0)
    box_x = max(12.0, min(box_x, region.width - box_width - 12.0))
    box_y = max(12.0, frame_bottom - box_height - gap_below_frame)

    # Snap all text layout coordinates to integer pixels to avoid BLF subpixel shimmer.
    box_x = _snap_pixel(box_x)
    box_y = _snap_pixel(box_y)
    box_width = _snap_pixel(box_width)
    box_height = _snap_pixel(box_height)

    layout_state = _stabilize_layout(
        box_x,
        box_y,
        box_width,
        box_height,
        percentage=percentage_label,
        region=region,
    )

    _draw_capsule(
        layout_state["x"],
        layout_state["y"],
        layout_state["width"],
        layout_state["height"],
        fill_color=(0.88, 0.35, 0.38, 0.16),
        border_color=(1.0, 0.48, 0.50, 0.95),
    )

    text_x = _snap_pixel(layout_state["x"] + padding_x)
    text_y = _snap_pixel(layout_state["y"] + layout_state["height"] - padding_y - font_size)
    line_height = _snap_pixel(line_height)
    for index, line in enumerate(lines):
        if index == 0:
            blf.color(font_id, 1.0, 0.88, 0.89, 1.0)
        else:
            blf.color(font_id, 1.0, 1.0, 1.0, 0.95)
        blf.position(font_id, text_x, _snap_pixel(text_y - (index * line_height)), 0)
        blf.draw(font_id, line)


def _draw_callback():
    try:
        draw_streaming_warning_overlay()
    except Exception as exc:
        debug_print(f"Streaming warning overlay draw error: {exc}")


def start_streaming_warning_overlay():
    global warning_draw_handler, warning_overlay_active

    if warning_overlay_active:
        return

    warning_draw_handler = bpy.types.SpaceView3D.draw_handler_add(
        _draw_callback,
        (),
        "WINDOW",
        "POST_PIXEL",
    )
    warning_overlay_active = True
    if not bpy.app.timers.is_registered(_overlay_redraw_timer):
        bpy.app.timers.register(_overlay_redraw_timer, first_interval=0.1)
    _tag_redraw_view3d()


def stop_streaming_warning_overlay():
    global warning_draw_handler, warning_overlay_active, _monitor_cache, _monitor_cache_timestamp, _warning_layout_cache, _warning_visibility_cache, _frame_rect_cache, _capture_signature_cache

    if warning_draw_handler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(warning_draw_handler, "WINDOW")
        warning_draw_handler = None

    warning_overlay_active = False
    if bpy.app.timers.is_registered(_overlay_redraw_timer):
        bpy.app.timers.unregister(_overlay_redraw_timer)
    _monitor_cache = None
    _monitor_cache_timestamp = 0.0
    _warning_layout_cache = None
    _frame_rect_cache = None
    _capture_signature_cache = None
    _warning_visibility_cache = {
        "visible": False,
        "show_hits": 0,
        "hide_hits": 0,
    }
    _tag_redraw_view3d()


def cleanup_streaming_warning_overlay():
    stop_streaming_warning_overlay()
