###############################################################################
# Camera Controller - Camera Leveler Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import blf
import bpy
import gpu
import math
import os
from gpu_extras.batch import batch_for_shader
from .utils import debug_print
from .camera_utils import (
    is_camera_view,
    get_camera_render_frame_info
)

# Global state for camera leveler
camera_leveler_active = False
leveler_draw_handler = None
last_stable_horizon_angle = None

LEVELER_SIZE_FACTOR = 0.24
LEVELER_GROUP_Y_OFFSET_FACTOR = 0.0
LEVELER_TEXT_OFFSET_FACTOR = 0.15
LEVELER_TEXT_SIZE_FACTOR = 0.08075
LEVELER_TEXT_COLOR = (1.0, 1.0, 1.0, 1.0)
LEVELER_TEXT_WARNING_COLOR = (1.0, 0.77, 0.28, 1.0)
LEVELER_TEXT_SHADOW_COLOR = (0.0, 0.0, 0.0, 0.72)

LEVELER_IMAGE_FILENAMES = {
    "bg": "bg.png",
    "leveler": "leveler.png",
    "locked": "locked.png",
    "error_limit": "error_limit.png",
}

_leveler_images = {}
_leveler_textures = {}
_leveler_image_shader = None
_leveler_resource_error_logged = False
_leveler_shader_name = None


def _get_leveler_asset_path(key):
    filename = LEVELER_IMAGE_FILENAMES[key]
    return os.path.join(os.path.dirname(__file__), "images", "leveler", filename)


def _load_leveler_image(key):
    image = _leveler_images.get(key)
    if image is not None:
        return image

    path = _get_leveler_asset_path(key)
    image = bpy.data.images.load(path, check_existing=True)
    _leveler_images[key] = image
    return image


def _get_leveler_texture(key):
    texture = _leveler_textures.get(key)
    if texture is not None:
        return texture

    image = _load_leveler_image(key)
    texture = gpu.texture.from_image(image)
    _leveler_textures[key] = texture
    return texture


def ensure_leveler_resources():
    global _leveler_image_shader, _leveler_shader_name

    if _leveler_image_shader is None:
        shader_candidates = (
            'IMAGE_SCENE_LINEAR_TO_REC709_SRGB',
            'IMAGE',
        )
        last_error = None
        for shader_name in shader_candidates:
            try:
                _leveler_image_shader = gpu.shader.from_builtin(shader_name)
                _leveler_shader_name = shader_name
                debug_print(f"Camera leveler image shader: {shader_name}")
                break
            except Exception as exc:
                last_error = exc
        if _leveler_image_shader is None:
            raise RuntimeError(f"Unable to create leveler image shader: {last_error}")

    resources = {}
    for key in LEVELER_IMAGE_FILENAMES:
        resources[key] = _get_leveler_texture(key)
    return resources


def release_leveler_resources():
    global _leveler_image_shader, _leveler_resource_error_logged, _leveler_shader_name

    _leveler_images.clear()
    _leveler_textures.clear()
    _leveler_image_shader = None
    _leveler_shader_name = None
    _leveler_resource_error_logged = False


def stabilize_line_angle(raw_angle, is_available):
    """
    Stabilize the displayed horizon angle across frames.

    A line has 180-degree symmetry, so we choose the equivalent representation
    nearest to the previous visible frame. When the leveler is unavailable we keep
    the last stable angle for textual continuity.
    """
    global last_stable_horizon_angle

    if not is_available or raw_angle is None:
        if last_stable_horizon_angle is not None:
            return last_stable_horizon_angle
        return 0.0

    candidates = [raw_angle + (math.pi * offset) for offset in (-2, -1, 0, 1, 2)]
    if last_stable_horizon_angle is None:
        chosen = raw_angle
    else:
        chosen = min(candidates, key=lambda angle: abs(angle - last_stable_horizon_angle))

    while chosen > math.pi / 2:
        chosen -= math.pi
    while chosen < -math.pi / 2:
        chosen += math.pi

    last_stable_horizon_angle = chosen
    return chosen


def draw_leveler_texture(texture, center_x, center_y, size, rotation_radians=0.0):
    """Draw a cached PNG texture centered on the leveler pivot."""
    shader = _leveler_image_shader
    if shader is None or texture is None:
        return

    half_size = size / 2.0
    cos_angle = math.cos(rotation_radians)
    sin_angle = math.sin(rotation_radians)

    local_vertices = (
        (-half_size, -half_size),
        (half_size, -half_size),
        (half_size, half_size),
        (-half_size, half_size),
    )

    vertices = []
    for local_x, local_y in local_vertices:
        world_x = center_x + (local_x * cos_angle) - (local_y * sin_angle)
        world_y = center_y + (local_x * sin_angle) + (local_y * cos_angle)
        vertices.append((world_x, world_y))

    tex_coords = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))

    batch = batch_for_shader(
        shader,
        'TRI_FAN',
        {
            "pos": vertices,
            "texCoord": tex_coords,
        }
    )

    shader.bind()
    shader.uniform_sampler("image", texture)
    batch.draw(shader)


def _format_leveler_angle(angle_degrees):
    """Format the HUD angle with stable zero handling."""
    if abs(angle_degrees) < 0.05:
        return "0°"
    return f"{angle_degrees:+.1f}°"


def draw_leveler_angle_text(center_x, center_y, size, angle_degrees, warning=False):
    """Draw the current angle centered in the lower half of the leveler."""
    try:
        font_id = 0
        font_size = max(1, int(size * LEVELER_TEXT_SIZE_FACTOR))
        label = _format_leveler_angle(angle_degrees)
        text_color = LEVELER_TEXT_WARNING_COLOR if warning else LEVELER_TEXT_COLOR

        blf.size(font_id, font_size)
        text_width, text_height = blf.dimensions(font_id, label)

        text_x = center_x - (text_width / 2.0)
        text_y = center_y - (size * LEVELER_TEXT_OFFSET_FACTOR) - (text_height / 2.0)

        blf.color(font_id, *LEVELER_TEXT_SHADOW_COLOR)
        blf.position(font_id, text_x + 1.0, text_y - 1.0, 0)
        blf.draw(font_id, label)

        blf.color(font_id, *text_color)
        blf.position(font_id, text_x, text_y, 0)
        blf.draw(font_id, label)
    except Exception as exc:
        debug_print(f"Error drawing leveler angle text: {exc}")


def draw_camera_leveler(context):
    """
    Draw the camera leveler overlay using cached PNG layers.

    The expensive work (loading disk assets and creating GPU textures) is done
    only once. Each frame we only compute the angle, size and draw a few quads.
    """
    global _leveler_resource_error_logged

    if not context.scene.huds_enabled_light or not context.scene.camera_leveler_visible_light:
        debug_print("HUDs disabled or camera leveler hidden in settings")
        return False

    if not camera_leveler_active or not is_camera_view(context):
        debug_print("Camera leveler not active or not in camera view")
        return False

    frame_info = get_camera_render_frame_info(context)
    if not frame_info:
        debug_print("Could not get camera frame information")
        return False

    try:
        resources = ensure_leveler_resources()
    except Exception as exc:
        if not _leveler_resource_error_logged:
            debug_print(f"Error preparing leveler image resources: {exc}")
            _leveler_resource_error_logged = True
        return False

    center_x = frame_info['center_x']
    center_y = frame_info['center_y']
    render_width = frame_info['width']
    render_height = frame_info['height']
    raw_horizon_angle = frame_info['horizon_angle']
    leveler_available = frame_info.get('leveler_available', False)
    leveler_warning = frame_info.get('leveler_warning', False)
    pitch_degrees = frame_info.get('leveler_pitch_degrees', 0.0)

    leveler_scale = float(getattr(context.scene, "camera_leveler_scale_light", 100.0)) / 100.0
    leveler_size = min(render_width, render_height) * LEVELER_SIZE_FACTOR * leveler_scale
    center_y += leveler_size * LEVELER_GROUP_Y_OFFSET_FACTOR
    horizon_angle = stabilize_line_angle(raw_horizon_angle, leveler_available)
    angle_degrees = math.degrees(horizon_angle)
    lock_horizon_enabled = bool(getattr(context.scene, "lock_horizon_light", False))

    debug_print(
        f"Drawing image leveler at ({center_x:.1f}, {center_y:.1f}), "
        f"size={leveler_size:.1f}, pitch={pitch_degrees:.1f}°, "
        f"available={leveler_available}, warning={leveler_warning}, "
        f"angle={angle_degrees:.1f}°, locked={lock_horizon_enabled}"
    )

    gpu.state.blend_set('ALPHA')
    try:
        if leveler_warning:
            draw_leveler_texture(resources["bg"], center_x, center_y, leveler_size)
            draw_leveler_texture(resources["error_limit"], center_x, center_y, leveler_size)
        else:
            draw_leveler_texture(resources["bg"], center_x, center_y, leveler_size)
            draw_leveler_texture(resources["leveler"], center_x, center_y, leveler_size, horizon_angle)
            if lock_horizon_enabled:
                draw_leveler_texture(resources["locked"], center_x, center_y, leveler_size)
    finally:
        gpu.state.blend_set('NONE')

    draw_leveler_angle_text(
        center_x,
        center_y,
        leveler_size,
        angle_degrees,
        warning=leveler_warning
    )
    return True


def leveler_draw_callback(context):
    """Draw callback for the camera leveler overlay."""
    try:
        draw_camera_leveler(context)
    except Exception as exc:
        debug_print(f"Error in leveler draw callback: {exc}")


def start_camera_leveler():
    """Start the camera leveler overlay."""
    global camera_leveler_active, leveler_draw_handler, last_stable_horizon_angle

    if camera_leveler_active:
        debug_print("Camera leveler is already active")
        return

    try:
        ensure_leveler_resources()
    except Exception as exc:
        debug_print(f"Leveler assets will be loaded lazily after startup: {exc}")

    leveler_draw_handler = bpy.types.SpaceView3D.draw_handler_add(
        leveler_draw_callback, (bpy.context,), 'WINDOW', 'POST_PIXEL'
    )

    last_stable_horizon_angle = None
    camera_leveler_active = True
    debug_print("Camera leveler started")

    try:
        if bpy.context and bpy.context.screen:
            for area in bpy.context.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except Exception as exc:
        debug_print(f"Error in start_camera_leveler redraw: {exc}")


def stop_camera_leveler():
    """Stop the camera leveler overlay."""
    global camera_leveler_active, leveler_draw_handler, last_stable_horizon_angle

    if not camera_leveler_active:
        debug_print("Camera leveler is not active")
        return

    if leveler_draw_handler:
        bpy.types.SpaceView3D.draw_handler_remove(leveler_draw_handler, 'WINDOW')
        leveler_draw_handler = None

    last_stable_horizon_angle = None
    camera_leveler_active = False
    debug_print("Camera leveler stopped")

    try:
        if bpy.context and bpy.context.screen:
            for area in bpy.context.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except Exception as exc:
        debug_print(f"Error in stop_camera_leveler redraw: {exc}")


def is_camera_leveler_active():
    """Check if the camera leveler is currently active."""
    return camera_leveler_active


def cleanup_camera_leveler():
    """Clean up camera leveler resources."""
    stop_camera_leveler()
    release_leveler_resources()
