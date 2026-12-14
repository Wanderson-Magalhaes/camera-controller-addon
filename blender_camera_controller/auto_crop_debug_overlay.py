###############################################################################
# Camera Controller - Auto Crop Debug Overlay
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import time

import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from .auto_crop_detector import build_auto_crop_sample
from .utils import debug_print


overlay_draw_handler = None
overlay_active = False
_overlay_cache = None
_overlay_cache_timestamp = 0.0
_overlay_cache_ttl = 0.25


def _get_best_view3d_area():
    context = bpy.context
    window = getattr(context, "window", None)
    screen = getattr(window, "screen", None)
    if screen:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                return area

    for win in context.window_manager.windows:
        if not win.screen:
            continue
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                return area
    return None


def _iter_view3d_areas():
    context = bpy.context
    for win in context.window_manager.windows:
        if not win.screen:
            continue
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                yield area


def _tag_redraw_view3d():
    for area in _iter_view3d_areas():
        area.tag_redraw()


def _should_draw(scene):
    try:
        from .streaming_manager import streaming_running
    except Exception:
        streaming_running = False

    return bool(
        scene
        and getattr(scene, "debug_mode", False)
        and getattr(scene, "streaming_auto_crop_debug_overlay", True)
        and streaming_running
    )


def _get_cached_sample(scene):
    global _overlay_cache, _overlay_cache_timestamp

    now = time.time()
    if _overlay_cache is None or now - _overlay_cache_timestamp >= _overlay_cache_ttl:
        if getattr(scene, "streaming_use_manual_fallback", False):
            _overlay_cache = {
                "ok": False,
                "error": "Manual Settings enabled.",
                "status": "Auto Crop is paused while Manual Settings is active.",
            }
        else:
            try:
                _overlay_cache = build_auto_crop_sample()
            except Exception as exc:
                _overlay_cache = {
                    "ok": False,
                    "error": f"Auto Crop debug error: {exc}",
                }
        _overlay_cache_timestamp = now

    return _overlay_cache


def _build_lines(scene):
    sample = _get_cached_sample(scene)
    if sample.get("ok"):
        capture = sample["capture_absolute"]
        monitor = sample.get("monitor", {})
        return [
            "Auto Crop Debug",
            f"Status: {sample.get('status', 'Automatic framing ready.')}",
            f"Monitor: {capture.get('monitor_id', monitor.get('monitor_id', 0))}",
            f"Left: {capture.get('left', 0)}",
            f"Top: {capture.get('top', 0)}",
            f"Width: {capture.get('width', 0)}",
            f"Height: {capture.get('height', 0)}",
        ]

    return [
        "Auto Crop Debug",
        f"Status: {sample.get('error', 'Automatic framing unavailable.')}",
    ]


def _draw_background(x, y, width, height):
    try:
        gpu.state.blend_set("ALPHA")
        shader = gpu.shader.from_builtin("UNIFORM_COLOR")
        shader.bind()
        shader.uniform_float("color", (0.02, 0.02, 0.02, 0.60))

        vertices = (
            (x, y),
            (x + width, y),
            (x + width, y + height),
            (x, y + height),
        )
        batch = batch_for_shader(shader, "TRI_FAN", {"pos": vertices})
        batch.draw(shader)
    finally:
        gpu.state.blend_set("NONE")


def draw_auto_crop_debug_overlay():
    scene = getattr(bpy.context, "scene", None)
    if not _should_draw(scene):
        return

    area = _get_best_view3d_area()
    if not area:
        return

    width = area.width
    height = area.height
    font_id = 0

    font_size = max(11, min(18, int(height * 0.018)))
    line_gap = max(4, int(font_size * 0.35))
    padding = max(10, int(font_size * 0.75))
    margin_left = max(16, int(width * 0.015))
    margin_bottom = max(18, int(height * 0.02))

    blf.size(font_id, font_size)
    lines = _build_lines(scene)

    max_line_width = 0
    for line in lines:
        line_width, _ = blf.dimensions(font_id, line)
        max_line_width = max(max_line_width, line_width)

    line_height = font_size + line_gap
    box_width = max_line_width + padding * 2
    box_height = len(lines) * line_height + padding * 2 - line_gap
    box_x = margin_left
    box_y = margin_bottom

    _draw_background(box_x, box_y, box_width, box_height)

    blf.color(font_id, 1.0, 1.0, 1.0, 0.95)
    text_x = box_x + padding
    text_y = box_y + box_height - padding - font_size

    for index, line in enumerate(lines):
        if index == 0:
            blf.color(font_id, 0.55, 0.85, 1.0, 1.0)
        else:
            blf.color(font_id, 1.0, 1.0, 1.0, 0.95)
        blf.position(font_id, text_x, text_y - (index * line_height), 0)
        blf.draw(font_id, line)


def _draw_callback():
    try:
        draw_auto_crop_debug_overlay()
    except Exception as exc:
        debug_print(f"Auto crop debug overlay draw error: {exc}")


def start_auto_crop_debug_overlay():
    global overlay_draw_handler, overlay_active

    if overlay_active:
        return

    overlay_draw_handler = bpy.types.SpaceView3D.draw_handler_add(
        _draw_callback,
        (),
        "WINDOW",
        "POST_PIXEL",
    )
    overlay_active = True
    _tag_redraw_view3d()


def stop_auto_crop_debug_overlay():
    global overlay_draw_handler, overlay_active, _overlay_cache, _overlay_cache_timestamp

    if overlay_draw_handler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(overlay_draw_handler, "WINDOW")
        overlay_draw_handler = None

    overlay_active = False
    _overlay_cache = None
    _overlay_cache_timestamp = 0.0
    _tag_redraw_view3d()


def cleanup_auto_crop_debug_overlay():
    stop_auto_crop_debug_overlay()
