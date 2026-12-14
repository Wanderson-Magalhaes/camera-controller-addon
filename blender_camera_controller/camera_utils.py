###############################################################################
# Camera Controller - Camera Utils Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import math
from mathutils import Vector
from bpy_extras.view3d_utils import location_3d_to_region_2d

LEVELER_WARNING_PITCH_DEGREES = 85.0
LEVELER_UNAVAILABLE_PITCH_DEGREES = 89.5


def _clamp(value, minimum, maximum):
    return max(minimum, min(maximum, value))


def _normalize_line_angle(angle):
    """Normalize a line orientation to the canonical [-90, 90] degree interval."""
    while angle <= -math.pi / 2:
        angle += math.pi
    while angle > math.pi / 2:
        angle -= math.pi
    return angle

def get_render_frame_corners(context):
    """
    Get the 2D coordinates of the render frame corners in the viewport.
    
    Args:
        context: Blender context
        
    Returns:
        list: List of 4 Vector objects representing the corners of the render frame,
              or None if the calculation fails
    """
    scene = context.scene
    if not scene.camera:
        return None
    
    # Get the current 3D region
    if not context.space_data or not context.space_data.region_3d:
        return None
        
    region = context.region
    region_3d = context.space_data.region_3d
    
    camera = scene.camera
    frame_corners_3d = [
        camera.matrix_world @ corner
        for corner in camera.data.view_frame(scene=scene)
    ]
    
    # Convert 3D coordinates to 2D region coordinates
    frame_corners_2d = []
    for corner in frame_corners_3d:
        corner_2d = location_3d_to_region_2d(region, region_3d, corner)
        if corner_2d:
            frame_corners_2d.append(corner_2d)
        else:
            return None
    
    return frame_corners_2d

def is_camera_view(context):
    """
    Check if the current view is through the camera.
    
    Args:
        context: Blender context
        
    Returns:
        bool: True if in camera view, False otherwise
    """
    space = context.space_data
    return (space and space.region_3d and space.region_3d.view_perspective == 'CAMERA')

def get_camera_leveler_state_from_basis(camera_basis):
    """
    Build the global-leveler state for a camera basis matrix.

    The input must be a 3x3 rotation matrix whose columns represent the camera's
    world-space local axes.
    """
    camera_forward = (camera_basis @ Vector((0.0, 0.0, -1.0))).normalized()
    camera_up = (camera_basis @ Vector((0.0, 1.0, 0.0))).normalized()
    camera_right = (camera_basis @ Vector((1.0, 0.0, 0.0))).normalized()
    world_up = Vector((0, 0, 1))

    vertical_alignment = _clamp(camera_forward.dot(world_up), -1.0, 1.0)
    absolute_pitch_degrees = math.degrees(math.asin(abs(vertical_alignment)))

    horizon_direction = world_up.cross(camera_forward)
    horizon_length = horizon_direction.length

    is_warning = absolute_pitch_degrees >= LEVELER_WARNING_PITCH_DEGREES
    is_available = (
        absolute_pitch_degrees < LEVELER_UNAVAILABLE_PITCH_DEGREES and
        horizon_length > 1e-6
    )

    if is_available:
        horizon_direction.normalize()
        horizon_right_component = horizon_direction.dot(camera_right)
        horizon_up_component = horizon_direction.dot(camera_up)
        horizon_angle = _normalize_line_angle(
            math.atan2(horizon_up_component, horizon_right_component)
        )
    else:
        horizon_angle = None

    return {
        "available": is_available,
        "warning": is_warning,
        "pitch_degrees": absolute_pitch_degrees,
        "vertical_alignment": vertical_alignment,
        "horizon_angle": horizon_angle,
    }


def get_camera_leveler_state(context):
    """
    Build the global-leveler state for the active camera.

    The returned angle is the actual horizon-line direction in screen space, not
    the direction of projected world-up. The horizon becomes undefined when the
    camera is nearly vertical, so that condition is exposed explicitly.
    """
    scene = context.scene
    if not scene.camera:
        return None
    
    camera = scene.camera
    camera_basis = camera.matrix_world.to_3x3()
    return get_camera_leveler_state_from_basis(camera_basis)

def get_camera_render_frame_info(context):
    """
    Get comprehensive information about the camera's render frame in the viewport.
    
    Args:
        context: Blender context
        
    Returns:
        dict: Dictionary containing camera frame information, or None if calculation fails
              Keys:
              - corners: List of 4 Vector objects (corners of render frame)
              - center_x: X coordinate of frame center
              - center_y: Y coordinate of frame center
              - width: Width of render frame
              - height: Height of render frame
              - aspect_ratio: Width/height ratio
              - in_camera_view: Boolean indicating if in camera view
              - horizon_angle: World horizon angle in radians
    """
    # Check if in camera view
    in_camera_view = is_camera_view(context)
    
    # Get render frame corners
    corners = get_render_frame_corners(context)
    if not corners or len(corners) != 4:
        return None
    
    # Use the projected camera frame bounds instead of assuming a fixed corner order.
    x_values = [corner.x for corner in corners]
    y_values = [corner.y for corner in corners]
    min_x = min(x_values)
    max_x = max(x_values)
    min_y = min(y_values)
    max_y = max(y_values)
    center_x = (min_x + max_x) / 2
    center_y = (min_y + max_y) / 2
    width = max_x - min_x
    height = max_y - min_y
    aspect_ratio = width / height if height > 0 else 1.0
    
    leveler_state = get_camera_leveler_state(context)
    if not leveler_state:
        return None
    
    return {
        'corners': corners,
        'center_x': center_x,
        'center_y': center_y,
        'width': width,
        'height': height,
        'aspect_ratio': aspect_ratio,
        'in_camera_view': in_camera_view,
        'horizon_angle': leveler_state['horizon_angle'],
        'leveler_available': leveler_state['available'],
        'leveler_warning': leveler_state['warning'],
        'leveler_pitch_degrees': leveler_state['pitch_degrees'],
    }

