###############################################################################
# Camera Controller - Recording Telemetry Overlay
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import time

import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from .camera_utils import get_camera_render_frame_info, is_camera_view
from .module_access import get_main_module
from .utils import debug_print, get_scene_fps_value


_draw_handler = None
_active = False
_stats = {
    "window_start": 0.0,
    "displayed_frames": 0.0,
    "samples": 0,
}
_status = {
    "heavy": False,
    "actual_fps": 0.0,
    "target_fps": 0.0,
    "message": None,
}

_WINDOW_SECONDS = 0.75
_MIN_WINDOW_SAMPLES = 2
_TARGET_FPS_MARGIN = 2.0
_TARGET_FPS_CLEAR_MARGIN = 1.0


def _iter_view3d_areas():
    context = bpy.context
    window_manager = getattr(context, "window_manager", None)
    if not window_manager:
        return
    for window in window_manager.windows:
        screen = getattr(window, "screen", None)
        if not screen:
            continue
        for area in screen.areas:
            if area.type == "VIEW_3D":
                yield area


def _tag_redraw_view3d():
    for area in _iter_view3d_areas():
        area.tag_redraw()


def _is_enabled(scene=None):
    scene = scene or getattr(bpy.context, "scene", None)
    return bool(scene and getattr(scene, "recording_telemetry_enabled_light", True))


def _reset_stats():
    now = time.time()
    _stats["window_start"] = now
    _stats["displayed_frames"] = 0.0
    _stats["samples"] = 0
    _status["heavy"] = False
    _status["actual_fps"] = 0.0
    _status["target_fps"] = 0.0
    _status["message"] = None


def _viewport_uses_solid_shading(context):
    space_data = getattr(context, "space_data", None)
    shading = getattr(space_data, "shading", None)
    shading_type = getattr(shading, "type", "")
    return shading_type in {"SOLID", "WIREFRAME"}


def _build_status_message(context):
    if not _status["heavy"]:
        return None

    fps_prefix = f"FPS {_status['actual_fps']:.1f}/{_status['target_fps']:.0f}"
    if _viewport_uses_solid_shading(context):
        return f"{fps_prefix} - Disable heavy scene elements."
    return f"{fps_prefix} - Switch to Solid View."


def _refresh_status_message(scene):
    message = _build_status_message(bpy.context)

    changed = message != _status["message"]
    _status["message"] = message
    if changed:
        _tag_redraw_view3d()


def start_recording_telemetry(scene=None):
    global _active, _draw_handler

    scene = scene or getattr(bpy.context, "scene", None)
    _reset_stats()

    if not _is_enabled(scene):
        stop_recording_telemetry()
        return

    if _draw_handler is None:
        _draw_handler = bpy.types.SpaceView3D.draw_handler_add(
            recording_telemetry_draw_callback,
            (bpy.context,),
            "WINDOW",
            "POST_PIXEL",
        )
    _active = True
    _refresh_status_message(scene)
    _tag_redraw_view3d()
    debug_print("Recording telemetry started")


def stop_recording_telemetry():
    global _active, _draw_handler

    _active = False
    _reset_stats()
    if _draw_handler is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_draw_handler, "WINDOW")
        except Exception as exc:
            debug_print(f"Error removing recording telemetry draw handler: {exc}")
        _draw_handler = None
    _tag_redraw_view3d()


def sample_custom_playback_telemetry(scene, time_delta, frame_delta, frame_to_set, current_frame_int):
    if not _active or not _is_enabled(scene):
        return

    try:
        frame_changed = int(frame_to_set) != int(current_frame_int)
        target_fps = max(1e-6, float(get_scene_fps_value(scene) or 24.0))

        _stats["samples"] += 1
        if frame_changed:
            _stats["displayed_frames"] += 1.0

        now = time.time()
        elapsed = max(1e-6, now - _stats["window_start"])
        if elapsed < _WINDOW_SECONDS:
            _refresh_status_message(scene)
            return

        displayed = _stats["displayed_frames"]
        samples = _stats["samples"]
        previous_heavy = _status["heavy"]
        actual_fps = displayed / elapsed
        enter_heavy = actual_fps < (target_fps - _TARGET_FPS_MARGIN)
        keep_heavy = previous_heavy and actual_fps < (target_fps - _TARGET_FPS_CLEAR_MARGIN)

        _status["actual_fps"] = actual_fps
        _status["target_fps"] = target_fps
        _status["heavy"] = (
            samples >= _MIN_WINDOW_SAMPLES
            and (enter_heavy or keep_heavy)
        )

        _stats["window_start"] = now
        _stats["displayed_frames"] = 0.0
        _stats["samples"] = 0

        _refresh_status_message(scene)
        if previous_heavy != _status["heavy"]:
            _tag_redraw_view3d()
    except Exception as exc:
        debug_print(f"Recording telemetry sample error: {exc}")


def _draw_rect(x, y, width, height, fill_color, border_color):
    gpu.state.blend_set("ALPHA")
    try:
        shader = gpu.shader.from_builtin("UNIFORM_COLOR")
        shader.bind()
        vertices = (
            (x, y),
            (x + width, y),
            (x + width, y + height),
            (x, y + height),
        )
        shader.uniform_float("color", fill_color)
        batch_for_shader(shader, "TRI_FAN", {"pos": vertices}).draw(shader)
        shader.uniform_float("color", border_color)
        outline = vertices + (vertices[0],)
        batch_for_shader(shader, "LINE_STRIP", {"pos": outline}).draw(shader)
    finally:
        gpu.state.blend_set("NONE")


def recording_telemetry_draw_callback(context):
    try:
        main = get_main_module()
        scene = getattr(context, "scene", None) or getattr(bpy.context, "scene", None)
        if (
            not _active
            or main is None
            or not getattr(main, "recording", False)
            or not _is_enabled(scene)
            or not is_camera_view(context)
        ):
            return

        message = _build_status_message(context)
        if not message:
            if _status["message"] is not None:
                _status["message"] = None
                _tag_redraw_view3d()
            return
        if message != _status["message"]:
            _status["message"] = message

        frame_info = get_camera_render_frame_info(context)
        if not frame_info:
            return

        font_id = 0
        font_size = max(9, min(13, int(frame_info["height"] * 0.026)))
        blf.size(font_id, font_size)
        text_width, text_height = blf.dimensions(font_id, message)

        padding_x = max(9, int(font_size * 0.75))
        padding_y = max(5, int(font_size * 0.35))
        box_width = min(frame_info["width"] * 0.88, text_width + (padding_x * 2))
        box_height = text_height + (padding_y * 2)
        box_x = frame_info["center_x"] - (box_width / 2.0)
        box_y = frame_info["center_y"] - (frame_info["height"] / 2.0) + max(10, frame_info["height"] * 0.03)

        fill_color = (0.20, 0.08, 0.04, 0.78) if _status["heavy"] else (0.09, 0.09, 0.09, 0.70)
        border_color = (1.0, 0.55, 0.18, 0.95) if _status["heavy"] else (1.0, 0.82, 0.30, 0.85)
        _draw_rect(box_x, box_y, box_width, box_height, fill_color, border_color)

        text_x = box_x + (box_width - text_width) / 2.0
        text_y = box_y + ((box_height - text_height) / 2.0) + (font_size * 0.18)
        blf.color(font_id, 0.0, 0.0, 0.0, 0.65)
        blf.position(font_id, text_x + 1.0, text_y - 1.0, 0)
        blf.draw(font_id, message)
        blf.color(font_id, 1.0, 0.94, 0.82, 1.0)
        blf.position(font_id, text_x, text_y, 0)
        blf.draw(font_id, message)
    except Exception as exc:
        debug_print(f"Recording telemetry draw error: {exc}")
