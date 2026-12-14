###############################################################################
# Camera Controller - Object Control Mode
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import math
import time

import bpy
import mathutils
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, FloatProperty, PointerProperty

from . import playback_audio
from .module_access import get_main_module
from .recording_telemetry import (
    sample_custom_playback_telemetry,
    start_recording_telemetry,
    stop_recording_telemetry,
)
from .smooth_filter import (
    SmoothQuaternionFilter,
    SmoothVerticalFilter,
    SmoothWalkFilter,
    SmoothWorldTrackingFilter,
)
from .utils import (
    debug_print,
    invoke_with_ui_context,
    push_undo,
    schedule_frame_update,
    send_udp_json,
    send_udp_json_to_client,
    smooth_exponential_curve,
)

MIN_DELTA = 1e-4
SMOOTH_FACTOR = 0.5
MOVEMENT_SMOOTH_FACTOR = 0.05

cached_view_right = None
cached_view_up = None
cached_view_forward = None

initial_euler_rotation = None
initial_position = None
rotation_sensor_landscape_orientation = 90

gesture_rotation_delta_buffer = []
gesture_walk_buffer = []
gesture_vertical_buffer = []

gesture_pitch_accum = 0.0
gesture_roll_accum = 0.0
gesture_yaw_accum = 0.0
gesture_initial_euler_rotation = None

current_received_rotation = None
current_received_position = None

last_world_tracking_position = None
last_world_tracking_rotation = None
camera_initial_rotation_matrix = None
last_rotation_input_quaternion = None
last_drive_rotation_euler = None
world_tracking_frame_mode = "legacy_relative_v0"
active_world_tracking_session_id = None
prepared_world_tracking_session_id = None

pending_camera_motion_frame = None
pending_camera_motion_sequence = 0
last_applied_camera_motion_sequence = 0

pending_world_tracking_update = None
pending_world_tracking_sequence = 0
last_applied_world_tracking_sequence = 0
active_world_tracking_update = None
last_consumed_world_tracking_camera_motion_sequence = 0

object_rotation_quaternion_filter = None
object_walk_filter = None
object_vertical_filter = None
object_world_tracking_filter = None

ground_locked_position_baseline = None
ground_locked_rotation_baseline = None
ground_locked_initial_object_quaternion = None
ground_locked_basis_right = None
ground_locked_basis_up = None
ground_locked_basis_back = None
ground_locked_translation_basis_right = None
ground_locked_translation_basis_up = None
ground_locked_translation_basis_back = None
ground_locked_scale_anchor_position = None
ground_locked_scale_anchor_delta = None
ground_locked_last_scale_factor = 1.0
world_tracking_manual_translation_offset = mathutils.Vector((0.0, 0.0, 0.0))

bake_data = []
bake_index = 0
recording_start_frame = None
recording_end_frame = None
recording_capture_location = True
recording_capture_rotation = True
recording_fcurve_mute_states = []
recording_preparation_state = None


def get_control_mode(scene=None):
    scene = scene or getattr(bpy.context, "scene", None)
    if not scene:
        return "CAMERA"
    return str(getattr(scene, "bcc_control_mode_light", "CAMERA") or "CAMERA").upper()


def is_object_mode(scene=None):
    return get_control_mode(scene) == "OBJECT"


def get_controlled_object(scene=None):
    scene = scene or getattr(bpy.context, "scene", None)
    if scene and getattr(scene, "bcc_object_controlled_object_light", None):
        return scene.bcc_object_controlled_object_light
    return None


def get_selected_control_candidate(context=None, scene=None):
    context = context or getattr(bpy, "context", None)
    scene = scene or getattr(context, "scene", None) or getattr(bpy.context, "scene", None)
    if scene is None or context is None:
        return None

    candidate = getattr(context, "object", None)
    if candidate is None:
        view_layer = getattr(context, "view_layer", None)
        if view_layer is not None:
            candidate = getattr(view_layer.objects, "active", None)

    if candidate is None:
        return None
    if candidate.name not in bpy.data.objects:
        return None
    return candidate


def ensure_controlled_object(scene=None, context=None):
    scene = scene or getattr(bpy.context, "scene", None)
    controlled_obj = get_controlled_object(scene)
    if controlled_obj is not None:
        return controlled_obj

    candidate = get_selected_control_candidate(context=context, scene=scene)
    if scene is not None and candidate is not None:
        try:
            scene.bcc_object_controlled_object_light = candidate
        except Exception:
            return candidate
        return scene.bcc_object_controlled_object_light
    return None


def get_reference_camera(scene=None):
    scene = scene or getattr(bpy.context, "scene", None)
    if not scene:
        return None

    if getattr(scene, "bcc_object_reference_camera_light", None):
        camera = scene.bcc_object_reference_camera_light
        if camera.name in bpy.data.objects:
            return camera
        scene.bcc_object_reference_camera_light = None

    return scene.camera


def can_start_object_mode(scene=None, context=None):
    return get_controlled_object(scene) is not None or get_selected_control_candidate(context=context, scene=scene) is not None


def _set_shared_runtime_flags(rotation=None, walk=None, world_tracking=None, gesture=None):
    main = get_main_module()
    if main is None:
        return
    if rotation is not None:
        main.rotation_active = bool(rotation)
    if walk is not None:
        main.walk_enabled = bool(walk)
    if world_tracking is not None:
        main.world_tracking_enabled = bool(world_tracking)
    if gesture is not None:
        main.gesture_active = bool(gesture)


def clear_cached_view_axes():
    global cached_view_right, cached_view_up, cached_view_forward
    cached_view_right = None
    cached_view_up = None
    cached_view_forward = None


def get_dynamic_view_axes(controlled_obj, camera):
    global cached_view_right, cached_view_up, cached_view_forward

    if cached_view_right is not None and cached_view_up is not None and cached_view_forward is not None:
        return cached_view_right, cached_view_up, cached_view_forward

    camera_loc = camera.matrix_world.translation
    obj_loc = controlled_obj.matrix_world.translation
    view_vec = obj_loc - camera_loc
    if view_vec.length_squared > 0.0001:
        forward_axis = view_vec.normalized()
    else:
        forward_axis = camera.matrix_world.to_quaternion() @ mathutils.Vector((0.0, 0.0, -1.0))

    world_up = mathutils.Vector((0.0, 0.0, 1.0))
    right_axis = forward_axis.cross(world_up)
    if right_axis.length_squared > 0.0001:
        right_axis.normalize()
    else:
        right_axis = camera.matrix_world.to_quaternion() @ mathutils.Vector((1.0, 0.0, 0.0))

    up_axis = right_axis.cross(forward_axis)
    if up_axis.length_squared > 0.0001:
        up_axis.normalize()
    else:
        up_axis = camera.matrix_world.to_quaternion() @ mathutils.Vector((0.0, 1.0, 0.0))

    return right_axis, up_axis, forward_axis


def capture_dynamic_view_axes():
    global cached_view_right, cached_view_up, cached_view_forward
    controlled_obj = get_controlled_object()
    camera = get_reference_camera()
    if controlled_obj and camera:
        clear_cached_view_axes()
        cached_view_right, cached_view_up, cached_view_forward = get_dynamic_view_axes(controlled_obj, camera)


def update_reference_camera(self, context):
    global camera_initial_rotation_matrix
    camera_initial_rotation_matrix = None
    _refresh_runtime_setup_targets(context.scene if context else None)


def update_controlled_object(self, context):
    _refresh_runtime_setup_targets(context.scene if context else None)


def _refresh_runtime_setup_targets(scene=None):
    global camera_initial_rotation_matrix

    scene = scene or _safe_scene()
    clear_cached_view_axes()
    capture_dynamic_view_axes()

    camera = get_reference_camera(scene)
    if camera:
        camera_initial_rotation_matrix = camera.rotation_euler.to_matrix()
    else:
        camera_initial_rotation_matrix = None

    controlled_obj = get_controlled_object(scene)
    if controlled_obj is None:
        return

    save_rotation_baseline()
    save_position_baseline()
    if scene and scene.bcc_object_lock_height_light:
        scene.bcc_object_locked_height_light = float(controlled_obj.location.z)

    main = get_main_module()
    if main and getattr(main, "gesture_active", False):
        save_gesture_rotation_baseline()
    if main and getattr(main, "world_tracking_enabled", False):
        reset_world_tracking_baseline()


def update_object_acceleration(self, context):
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if scene is None:
        return
    if not is_object_mode(scene):
        return
    send_udp_json_to_client("acceleration_factor", {"factor": float(scene.bcc_object_acceleration_factor_light)})


def update_object_world_tracking_scale(self, context):
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if scene is None:
        return
    if not is_object_mode(scene):
        return
    send_udp_json_to_client("world_tracking_scale", {"scale": float(scene.bcc_object_world_tracking_scale_light)})


def update_object_lock_height(self, context):
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if scene is None:
        return
    if scene.bcc_object_lock_height_light:
        controlled_obj = get_controlled_object(scene)
        if controlled_obj:
            scene.bcc_object_locked_height_light = float(controlled_obj.location.z)
    if is_object_mode(scene):
        send_udp_json_to_client("lock_height", {"enabled": bool(scene.bcc_object_lock_height_light)})
        if scene.bcc_object_lock_height_light:
            send_udp_json_to_client("locked_height", {"height": float(scene.bcc_object_locked_height_light)})


def update_object_locked_height(self, context):
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if scene is None:
        return
    if is_object_mode(scene) and scene.bcc_object_lock_height_light:
        send_udp_json_to_client("locked_height", {"height": float(scene.bcc_object_locked_height_light)})


def update_steering_angle(self, context):
    try:
        context.view_layer.update()
        for area in context.screen.areas:
            if area.type in {"VIEW_3D", "GRAPH_EDITOR", "DOPESHEET_EDITOR"}:
                area.tag_redraw()
    except Exception:
        pass


def register_properties():
    bpy.types.Scene.bcc_control_mode_light = EnumProperty(
        name="Control Mode",
        description="Choose what the mobile client controls before starting the server",
        items=[
            ("CAMERA", "Camera", "Control the active scene camera"),
            ("OBJECT", "Object", "Control a selected object using the same mobile client"),
        ],
        default="CAMERA",
    )
    bpy.types.Scene.bcc_object_controlled_object_light = PointerProperty(
        name="Controlled Object",
        description="Object controlled by the mobile device in Object mode",
        type=bpy.types.Object,
        update=update_controlled_object,
    )
    bpy.types.Scene.bcc_object_reference_camera_light = PointerProperty(
        name="Reference Camera",
        description="Camera used as the movement reference in Object mode",
        type=bpy.types.Object,
        poll=lambda _self, obj: obj.type == "CAMERA",
        update=update_reference_camera,
    )
    bpy.types.Scene.bcc_object_acceleration_factor_light = FloatProperty(
        name="Walk Acceleration",
        description="Acceleration factor for Object mode walk motion",
        default=2.0,
        min=0.01,
        max=10.0,
        subtype="FACTOR",
        update=update_object_acceleration,
    )
    bpy.types.Scene.bcc_object_world_tracking_scale_light = FloatProperty(
        name="World Tracking Acceleration",
        description="Scale factor for Object mode world tracking translation",
        default=1.0,
        min=0.01,
        max=20.0,
        subtype="FACTOR",
        update=update_object_world_tracking_scale,
    )
    bpy.types.Scene.bcc_object_lock_height_light = BoolProperty(
        name="Lock Height",
        description="Lock the controlled object on the current Z height",
        default=False,
        update=update_object_lock_height,
    )
    bpy.types.Scene.bcc_object_locked_height_light = FloatProperty(
        name="Locked Height",
        description="Locked Z height used by Object mode",
        default=0.0,
        update=update_object_locked_height,
    )
    bpy.types.Scene.bcc_object_keyframe_threshold_light = FloatProperty(
        name="Keyframe Threshold",
        description="Minimum change required to record an Object mode keyframe",
        default=0.001,
        min=0.0001,
        max=0.1,
        precision=4,
        subtype="FACTOR",
    )
    bpy.types.Scene.bcc_object_smooth_min_cutoff_light = FloatProperty(
        name="Min Cutoff",
        description="Minimum cutoff frequency for Object mode smoothing (lower = more smoothing)",
        default=10.0,
        min=0.1,
        max=10.0,
        precision=1,
    )
    bpy.types.Scene.bcc_object_smooth_beta_light = FloatProperty(
        name="Beta",
        description="Speed coefficient for Object mode smoothing (higher = more responsive to speed changes)",
        default=0.01,
        min=0.001,
        max=0.1,
        precision=3,
    )
    bpy.types.Scene.bcc_object_smooth_enabled_light = BoolProperty(
        name="Enable Smooth Filter",
        description="Enable smooth filtering for Object mode live motion",
        default=True,
    )
    bpy.types.Scene.bcc_object_auto_butter_smooth_light = BoolProperty(
        name="Auto Smooth Keyframes",
        description="Automatically apply Butterworth smoothing after Object mode baking",
        default=False,
    )
    bpy.types.Scene.bcc_object_butterworth_factor_light = FloatProperty(
        name="Butterworth Factor",
        description="Cutoff frequency for Object mode Butterworth smoothing",
        default=5.0,
        min=0.1,
        max=12.0,
    )
    bpy.types.Scene.bcc_object_drive_mode_light = BoolProperty(
        name="Drive Mode",
        description="Enable car-like controls for Object mode",
        default=False,
    )
    bpy.types.Scene.bcc_object_steering_angle_light = FloatProperty(
        name="Steering Angle",
        description="Current steering value used by drivers in Object mode",
        default=0.0,
        min=-1.0,
        max=1.0,
        subtype="FACTOR",
        update=update_steering_angle,
    )
    bpy.types.Scene.bcc_object_realistic_steering_light = BoolProperty(
        name="Realistic Steering",
        description="Keep the Object mode steering model aligned with the original add-on UI",
        default=True,
    )
    bpy.types.Scene.bcc_object_steering_sensitivity_light = FloatProperty(
        name="Steering Sensitivity",
        description="Drive Mode steering sensitivity",
        default=1.0,
        min=0.1,
        max=3.0,
        subtype="FACTOR",
    )
    bpy.types.Scene.bcc_object_car_wheelbase_light = FloatProperty(
        name="Car Wheelbase",
        description="Drive Mode wheelbase for turning calculations",
        default=2.5,
        min=0.5,
        max=10.0,
        unit="LENGTH",
    )
    bpy.types.Scene.bcc_object_max_steering_angle_light = FloatProperty(
        name="Max Steering Angle",
        description="Maximum steering angle in degrees for Drive Mode",
        default=30.0,
        min=5.0,
        max=45.0,
        precision=1,
    )


def unregister_properties():
    for name in (
        "bcc_control_mode_light",
        "bcc_object_controlled_object_light",
        "bcc_object_reference_camera_light",
        "bcc_object_acceleration_factor_light",
        "bcc_object_world_tracking_scale_light",
        "bcc_object_lock_height_light",
        "bcc_object_locked_height_light",
        "bcc_object_keyframe_threshold_light",
        "bcc_object_smooth_min_cutoff_light",
        "bcc_object_smooth_beta_light",
        "bcc_object_smooth_enabled_light",
        "bcc_object_auto_butter_smooth_light",
        "bcc_object_butterworth_factor_light",
        "bcc_object_drive_mode_light",
        "bcc_object_steering_angle_light",
        "bcc_object_realistic_steering_light",
        "bcc_object_steering_sensitivity_light",
        "bcc_object_car_wheelbase_light",
        "bcc_object_max_steering_angle_light",
    ):
        try:
            delattr(bpy.types.Scene, name)
        except Exception:
            pass


def _safe_scene():
    return getattr(bpy.context, "scene", None)


def _safe_controlled_object():
    controlled_obj = get_controlled_object()
    if controlled_obj and controlled_obj.name in bpy.data.objects:
        return bpy.data.objects[controlled_obj.name]
    return None


def _is_object_smoothing_enabled(scene=None):
    scene = scene or _safe_scene()
    if scene is None:
        return False
    return bool(getattr(scene, "bcc_object_smooth_enabled_light", True))


def initialize_object_smooth_filters(scene=None):
    global object_rotation_quaternion_filter, object_walk_filter
    global object_vertical_filter, object_world_tracking_filter

    scene = scene or _safe_scene()
    if scene is None:
        return

    min_cutoff = getattr(scene, "bcc_object_smooth_min_cutoff_light", 10.0)
    beta = getattr(scene, "bcc_object_smooth_beta_light", 0.01)

    object_rotation_quaternion_filter = SmoothQuaternionFilter(min_cutoff, beta)
    object_walk_filter = SmoothWalkFilter(min_cutoff, beta)
    object_vertical_filter = SmoothVerticalFilter(min_cutoff, beta)
    object_world_tracking_filter = SmoothWorldTrackingFilter(min_cutoff, beta)


def update_object_smooth_filters(scene=None):
    global object_rotation_quaternion_filter, object_walk_filter
    global object_vertical_filter, object_world_tracking_filter

    scene = scene or _safe_scene()
    if scene is None:
        return

    min_cutoff = getattr(scene, "bcc_object_smooth_min_cutoff_light", 10.0)
    beta = getattr(scene, "bcc_object_smooth_beta_light", 0.01)

    if object_rotation_quaternion_filter is None:
        initialize_object_smooth_filters(scene)
        return

    object_rotation_quaternion_filter.update_parameters(min_cutoff, beta)
    object_walk_filter.update_parameters(min_cutoff, beta)
    object_vertical_filter.update_parameters(min_cutoff, beta)
    object_world_tracking_filter.update_parameters(min_cutoff, beta)


def reset_object_smooth_filters():
    global object_rotation_quaternion_filter, object_walk_filter
    global object_vertical_filter, object_world_tracking_filter

    if object_rotation_quaternion_filter:
        object_rotation_quaternion_filter.reset()
    if object_walk_filter:
        object_walk_filter.reset()
    if object_vertical_filter:
        object_vertical_filter.reset()
    if object_world_tracking_filter:
        object_world_tracking_filter.reset()


def get_filtered_object_rotation_sensor_quaternion(quat_data, scene=None):
    scene = scene or _safe_scene()
    received_quat = mathutils.Quaternion(quat_data)
    if received_quat.magnitude < 0.9 or received_quat.magnitude > 1.1:
        received_quat.normalize()

    if not _is_object_smoothing_enabled(scene):
        return received_quat

    if object_rotation_quaternion_filter is None:
        initialize_object_smooth_filters(scene)
    else:
        update_object_smooth_filters(scene)

    if object_rotation_quaternion_filter:
        filtered_quat = object_rotation_quaternion_filter.filter(
            (received_quat.w, received_quat.x, received_quat.y, received_quat.z)
        )
        if filtered_quat.magnitude < 0.9 or filtered_quat.magnitude > 1.1:
            filtered_quat.normalize()
        return filtered_quat

    return received_quat


def _get_filtered_object_walk_values(scene, dx, dy, acc):
    if not _is_object_smoothing_enabled(scene):
        return float(dx), float(dy), float(acc)

    if object_walk_filter is None:
        initialize_object_smooth_filters(scene)
    else:
        update_object_smooth_filters(scene)

    if object_walk_filter:
        return object_walk_filter.filter(float(dx), float(dy), float(acc))
    return float(dx), float(dy), float(acc)


def _get_filtered_object_vertical_values(scene, norm_y, acc_h):
    if not _is_object_smoothing_enabled(scene):
        return float(norm_y), float(acc_h)

    if object_vertical_filter is None:
        initialize_object_smooth_filters(scene)
    else:
        update_object_smooth_filters(scene)

    if object_vertical_filter:
        return object_vertical_filter.filter(float(norm_y), float(acc_h))
    return float(norm_y), float(acc_h)


def _get_filtered_object_world_tracking_pose(scene, pos_x, pos_y, pos_z, quat_x, quat_y, quat_z, quat_w):
    if not _is_object_smoothing_enabled(scene):
        return (
            mathutils.Vector((float(pos_x), float(pos_y), float(pos_z))),
            mathutils.Quaternion((float(quat_w), float(quat_x), float(quat_y), float(quat_z))),
        )

    if object_world_tracking_filter is None:
        initialize_object_smooth_filters(scene)
    else:
        update_object_smooth_filters(scene)

    if object_world_tracking_filter:
        filtered_position, filtered_quaternion = object_world_tracking_filter.filter(
            float(pos_x),
            float(pos_y),
            float(pos_z),
            float(quat_x),
            float(quat_y),
            float(quat_z),
            float(quat_w),
        )
        return (
            mathutils.Vector((filtered_position.x, filtered_position.y, filtered_position.z)),
            mathutils.Quaternion((
                filtered_quaternion.w,
                filtered_quaternion.x,
                filtered_quaternion.y,
                filtered_quaternion.z,
            )),
        )

    return (
        mathutils.Vector((float(pos_x), float(pos_y), float(pos_z))),
        mathutils.Quaternion((float(quat_w), float(quat_x), float(quat_y), float(quat_z))),
    )


def build_reference_camera_rotation_payload():
    try:
        camera = get_reference_camera()
        if camera is None or camera.type != "CAMERA":
            return {"camera_available": False}
        world_quat = camera.matrix_world.to_quaternion()
        if world_quat.magnitude > 0.0:
            world_quat.normalize()
        return {
            "camera_available": True,
            "camera_name": camera.name,
            "camera_global_quaternion": [
                float(world_quat.x),
                float(world_quat.y),
                float(world_quat.z),
                float(world_quat.w),
            ],
        }
    except Exception as exc:
        debug_print(f"Error capturing Object mode reference camera rotation: {exc}")
        return {"camera_available": False}


def extend_pong_payload(payload, request_data):
    request_id = request_data.get("request_id")
    if request_id:
        payload["request_id"] = request_id
    session_id = _normalize_world_tracking_session_id(request_data.get("session_id"))
    if session_id is not None:
        payload["session_id"] = session_id
    if request_data.get("request_camera_rotation") is True:
        payload.update(build_reference_camera_rotation_payload())
    return payload


def _normalize_world_tracking_session_id(value):
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def save_rotation_baseline():
    global initial_euler_rotation
    capture_dynamic_view_axes()
    controlled_obj = _safe_controlled_object()
    if controlled_obj:
        initial_euler_rotation = controlled_obj.rotation_euler.copy()
    return None


def save_position_baseline():
    global initial_position
    capture_dynamic_view_axes()
    controlled_obj = _safe_controlled_object()
    if controlled_obj:
        initial_position = controlled_obj.location.copy()
    return None


def reset_object_rotation():
    controlled_obj = _safe_controlled_object()
    scene = _safe_scene()
    if controlled_obj and initial_euler_rotation is not None:
        controlled_obj.rotation_euler = initial_euler_rotation.copy()
    if scene:
        scene.bcc_object_steering_angle_light = 0.0
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass
    return None


def reset_object_position():
    controlled_obj = _safe_controlled_object()
    if controlled_obj and initial_position is not None:
        controlled_obj.location = initial_position.copy()
    return None


def reset_object_steering():
    scene = _safe_scene()
    if scene is not None:
        scene.bcc_object_steering_angle_light = 0.0
    return None


def set_rotation_sensor_landscape_orientation(raw_orientation):
    global rotation_sensor_landscape_orientation
    try:
        orientation = int(raw_orientation)
    except Exception:
        orientation = 90
    if 45 <= orientation <= 135:
        rotation_sensor_landscape_orientation = 90
    elif 225 <= orientation <= 315:
        rotation_sensor_landscape_orientation = 270
    else:
        rotation_sensor_landscape_orientation = 90


def get_rotation_sensor_basis_quaternion():
    if rotation_sensor_landscape_orientation == 270:
        return mathutils.Quaternion((0.0, 0.0, 1.0), math.radians(90.0))
    return mathutils.Quaternion((0.0, 0.0, 1.0), math.radians(-90.0))


def remap_rotation_sensor_quaternion(received_quat):
    basis_quat = get_rotation_sensor_basis_quaternion()
    remapped_quat = basis_quat @ received_quat @ basis_quat.inverted()
    remapped_quat.normalize()
    return remapped_quat


def reset_gesture_rotation_state():
    global gesture_pitch_accum, gesture_roll_accum, gesture_yaw_accum, gesture_initial_euler_rotation
    gesture_rotation_delta_buffer.clear()
    gesture_walk_buffer.clear()
    gesture_vertical_buffer.clear()
    gesture_pitch_accum = 0.0
    gesture_roll_accum = 0.0
    gesture_yaw_accum = 0.0
    gesture_initial_euler_rotation = None


def save_gesture_rotation_baseline():
    global gesture_initial_euler_rotation
    capture_dynamic_view_axes()
    controlled_obj = _safe_controlled_object()
    if controlled_obj:
        gesture_initial_euler_rotation = controlled_obj.rotation_euler.copy()


def consume_gesture_rotation_deltas():
    global gesture_pitch_accum, gesture_roll_accum, gesture_yaw_accum

    if not gesture_rotation_delta_buffer:
        return None

    # Object mode keeps the same gesture contract, but the controlled axes are inverted.
    total_pitch = -sum(item[0] for item in gesture_rotation_delta_buffer)
    total_roll = -sum(item[1] for item in gesture_rotation_delta_buffer)
    total_yaw = -sum(item[2] for item in gesture_rotation_delta_buffer)

    gesture_pitch_accum += total_pitch
    gesture_roll_accum += total_roll
    gesture_yaw_accum += total_yaw
    gesture_rotation_delta_buffer.clear()
    return (total_pitch, total_roll, total_yaw)


def has_gesture_rotation_offset():
    return (
        abs(gesture_pitch_accum) > 0.0001
        or abs(gesture_roll_accum) > 0.0001
        or abs(gesture_yaw_accum) > 0.0001
    )


def compose_gesture_rotation(base_quat):
    world_up = mathutils.Vector((0.0, 0.0, 1.0))

    yaw_quat = mathutils.Quaternion(world_up, gesture_yaw_accum)
    yawed_quat = yaw_quat @ base_quat

    right_axis = yawed_quat @ mathutils.Vector((1.0, 0.0, 0.0))
    if right_axis.length_squared > 0.0:
        right_axis.normalize()
    pitch_quat = mathutils.Quaternion(right_axis, gesture_pitch_accum)
    no_roll_quat = pitch_quat @ yawed_quat

    roll_axis = no_roll_quat @ mathutils.Vector((0.0, 0.0, 1.0))
    if roll_axis.length_squared > 0.0:
        roll_axis.normalize()
    roll_quat = mathutils.Quaternion(roll_axis, gesture_roll_accum)
    return roll_quat @ no_roll_quat


def apply_incremental_gesture_rotation(controlled_obj, delta_pitch, delta_roll, delta_yaw):
    if (
        abs(delta_pitch) <= 0.0001
        and abs(delta_roll) <= 0.0001
        and abs(delta_yaw) <= 0.0001
    ):
        return False

    base_quat = _safe_object_quaternion(controlled_obj)

    world_up = mathutils.Vector((0.0, 0.0, 1.0))
    yaw_quat = mathutils.Quaternion(world_up, delta_yaw)
    yawed_quat = yaw_quat @ base_quat

    right_axis = yawed_quat @ mathutils.Vector((1.0, 0.0, 0.0))
    if right_axis.length_squared > 0.0:
        right_axis.normalize()
    pitch_quat = mathutils.Quaternion(right_axis, delta_pitch)
    no_roll_quat = pitch_quat @ yawed_quat

    roll_axis = no_roll_quat @ mathutils.Vector((0.0, 0.0, 1.0))
    if roll_axis.length_squared > 0.0:
        roll_axis.normalize()
    roll_quat = mathutils.Quaternion(roll_axis, delta_roll)
    _apply_object_quaternion(controlled_obj, roll_quat @ no_roll_quat)
    return True


def _safe_object_quaternion(controlled_obj):
    if controlled_obj.rotation_mode == "QUATERNION":
        quat = controlled_obj.rotation_quaternion.copy()
    else:
        quat = controlled_obj.rotation_euler.to_quaternion()
    if quat.magnitude > 0.0:
        quat.normalize()
    return quat


def _apply_object_quaternion(controlled_obj, target_quat, smooth_factor=None):
    target_quat = target_quat.copy()
    if target_quat.magnitude > 0.0:
        target_quat.normalize()

    current_quat = _safe_object_quaternion(controlled_obj)
    if current_quat.dot(target_quat) < 0:
        target_quat.negate()

    final_quat = target_quat if smooth_factor is None else current_quat.slerp(target_quat, smooth_factor)
    prev_mode = controlled_obj.rotation_mode
    controlled_obj.rotation_mode = "QUATERNION"
    controlled_obj.rotation_quaternion = final_quat
    if prev_mode != "QUATERNION":
        controlled_obj.rotation_mode = prev_mode
    return final_quat


def _project_vector_onto_plane(vector, plane_normal):
    return vector - plane_normal * vector.dot(plane_normal)


def _build_world_tracking_translation_basis(basis_back, fallback_right):
    world_up = mathutils.Vector((0.0, 0.0, 1.0))
    projected_back = _project_vector_onto_plane(basis_back, world_up)
    if projected_back.length <= 1e-5:
        projected_back = mathutils.Vector((0.0, 1.0, 0.0))
    else:
        projected_back.normalize()

    projected_right = world_up.cross(projected_back)
    if projected_right.length <= 1e-5:
        projected_right = _project_vector_onto_plane(fallback_right, world_up)
        if projected_right.length <= 1e-5:
            projected_right = mathutils.Vector((1.0, 0.0, 0.0))
        else:
            projected_right.normalize()
    else:
        projected_right.normalize()

    projected_back = projected_right.cross(world_up)
    if projected_back.length <= 1e-5:
        projected_back = mathutils.Vector((0.0, 1.0, 0.0))
    else:
        projected_back.normalize()

    return projected_right, world_up, projected_back


def _build_world_tracking_custom_matrix(basis_right, basis_up, basis_back):
    return mathutils.Matrix((
        (basis_right.x, basis_up.x, basis_back.x),
        (basis_right.y, basis_up.y, basis_back.y),
        (basis_right.z, basis_up.z, basis_back.z),
    ))


def _transform_ground_locked_relative_quaternion(relative_quat, basis_right, basis_up, basis_back):
    custom_matrix = _build_world_tracking_custom_matrix(basis_right, basis_up, basis_back)
    transformed_matrix = custom_matrix @ relative_quat.to_matrix() @ custom_matrix.inverted()
    transformed_quat = transformed_matrix.to_quaternion()
    if transformed_quat.magnitude > 0.0:
        transformed_quat.normalize()
    return transformed_quat


def _initialize_ground_locked_scale_continuity(filtered_pos, scale_factor):
    global ground_locked_scale_anchor_position, ground_locked_scale_anchor_delta, ground_locked_last_scale_factor
    ground_locked_scale_anchor_position = filtered_pos.copy()
    ground_locked_scale_anchor_delta = mathutils.Vector((0.0, 0.0, 0.0))
    ground_locked_last_scale_factor = scale_factor


def _get_continuous_ground_locked_delta(filtered_pos, scale_factor):
    global ground_locked_scale_anchor_position, ground_locked_scale_anchor_delta, ground_locked_last_scale_factor
    if ground_locked_scale_anchor_position is None or ground_locked_scale_anchor_delta is None:
        _initialize_ground_locked_scale_continuity(filtered_pos, scale_factor)
        return ground_locked_scale_anchor_delta.copy()

    if abs(scale_factor - ground_locked_last_scale_factor) > 1e-6:
        current_scaled_delta = (
            ground_locked_scale_anchor_delta
            + (filtered_pos - ground_locked_scale_anchor_position) * ground_locked_last_scale_factor
        )
        ground_locked_scale_anchor_position = filtered_pos.copy()
        ground_locked_scale_anchor_delta = current_scaled_delta.copy()
        ground_locked_last_scale_factor = scale_factor

    return ground_locked_scale_anchor_delta + (filtered_pos - ground_locked_scale_anchor_position) * scale_factor


def reset_world_tracking_baseline():
    global last_world_tracking_position, last_world_tracking_rotation, camera_initial_rotation_matrix
    global world_tracking_frame_mode, pending_camera_motion_frame, pending_camera_motion_sequence
    global last_applied_camera_motion_sequence, pending_world_tracking_update
    global pending_world_tracking_sequence, last_applied_world_tracking_sequence
    global active_world_tracking_update, last_consumed_world_tracking_camera_motion_sequence
    global ground_locked_position_baseline, ground_locked_rotation_baseline
    global ground_locked_initial_object_quaternion, ground_locked_basis_right
    global ground_locked_basis_up, ground_locked_basis_back
    global ground_locked_translation_basis_right, ground_locked_translation_basis_up
    global ground_locked_translation_basis_back, ground_locked_scale_anchor_position
    global ground_locked_scale_anchor_delta, ground_locked_last_scale_factor
    global world_tracking_manual_translation_offset

    capture_dynamic_view_axes()
    last_world_tracking_position = None
    last_world_tracking_rotation = None
    camera_initial_rotation_matrix = None
    world_tracking_frame_mode = "legacy_relative_v0"
    pending_camera_motion_frame = None
    pending_camera_motion_sequence = 0
    last_applied_camera_motion_sequence = 0
    pending_world_tracking_update = None
    pending_world_tracking_sequence = 0
    last_applied_world_tracking_sequence = 0
    active_world_tracking_update = None
    last_consumed_world_tracking_camera_motion_sequence = 0
    ground_locked_position_baseline = None
    ground_locked_rotation_baseline = None
    ground_locked_initial_object_quaternion = None
    ground_locked_basis_right = None
    ground_locked_basis_up = None
    ground_locked_basis_back = None
    ground_locked_translation_basis_right = None
    ground_locked_translation_basis_up = None
    ground_locked_translation_basis_back = None
    ground_locked_scale_anchor_position = None
    ground_locked_scale_anchor_delta = None
    ground_locked_last_scale_factor = 1.0
    world_tracking_manual_translation_offset = mathutils.Vector((0.0, 0.0, 0.0))


def _prepare_world_tracking_attempt(clear_only=False):
    global prepared_world_tracking_session_id, active_world_tracking_session_id
    reset_world_tracking_baseline()
    reset_object_smooth_filters()
    _set_shared_runtime_flags(world_tracking=False)
    if clear_only:
        prepared_world_tracking_session_id = None
        return
    save_rotation_baseline()
    save_position_baseline()
    prepared_world_tracking_session_id = active_world_tracking_session_id


def _initialize_ground_locked_baseline(controlled_obj, camera, received_quat, baseline_position):
    global ground_locked_position_baseline, ground_locked_rotation_baseline, ground_locked_initial_object_quaternion
    global ground_locked_basis_right, ground_locked_basis_up, ground_locked_basis_back
    global ground_locked_translation_basis_right, ground_locked_translation_basis_up, ground_locked_translation_basis_back

    right_axis, up_axis, forward_axis = get_dynamic_view_axes(controlled_obj, camera)
    basis_right = right_axis.normalized() if right_axis.length > 1e-5 else mathutils.Vector((1.0, 0.0, 0.0))
    basis_up = up_axis.normalized() if up_axis.length > 1e-5 else mathutils.Vector((0.0, 0.0, 1.0))
    basis_back = (-forward_axis).normalized() if forward_axis.length > 1e-5 else mathutils.Vector((0.0, 1.0, 0.0))

    ground_locked_position_baseline = mathutils.Vector(baseline_position)
    ground_locked_rotation_baseline = received_quat.copy()
    ground_locked_initial_object_quaternion = _safe_object_quaternion(controlled_obj)
    ground_locked_basis_right = basis_right
    ground_locked_basis_up = basis_up
    ground_locked_basis_back = basis_back
    (
        ground_locked_translation_basis_right,
        ground_locked_translation_basis_up,
        ground_locked_translation_basis_back,
    ) = _build_world_tracking_translation_basis(basis_back, basis_right)


def _stage_pending_camera_motion_frame(frame_data):
    global pending_camera_motion_frame, pending_camera_motion_sequence
    pending_camera_motion_sequence += 1
    staged_frame = dict(frame_data)
    staged_frame["sequence"] = pending_camera_motion_sequence
    pending_camera_motion_frame = staged_frame


def _consume_world_tracking_camera_motion_frame():
    global last_consumed_world_tracking_camera_motion_sequence
    frame_data = pending_camera_motion_frame
    if not frame_data or not frame_data.get("walk_enabled", False):
        return None
    sequence = int(frame_data.get("sequence", 0))
    if sequence <= last_consumed_world_tracking_camera_motion_sequence:
        return None
    last_consumed_world_tracking_camera_motion_sequence = sequence
    return frame_data


def _has_pending_world_tracking_live_input():
    main = get_main_module()
    if main is None:
        return False

    if getattr(main, "gesture_active", False) and gesture_rotation_delta_buffer:
        return True

    if getattr(main, "gesture_active", False) and (gesture_walk_buffer or gesture_vertical_buffer):
        return True

    frame_data = pending_camera_motion_frame
    if not frame_data or not frame_data.get("walk_enabled", False):
        return False
    return int(frame_data.get("sequence", 0)) > last_consumed_world_tracking_camera_motion_sequence


def process_camera_motion_frame(frame_data):
    try:
        if not isinstance(frame_data, dict):
            return
        walk_raw = frame_data.get("walk") or {}
        height_raw = frame_data.get("height") or {}
        quaternion_raw = frame_data.get("quaternion")
        normalized_quaternion = None
        if isinstance(quaternion_raw, (list, tuple)) and len(quaternion_raw) == 4:
            normalized_quaternion = (
                float(quaternion_raw[0]),
                float(quaternion_raw[1]),
                float(quaternion_raw[2]),
                float(quaternion_raw[3]),
            )
        _stage_pending_camera_motion_frame({
            "frame_mode": str(frame_data.get("frame") or "sensor_fused_v1"),
            "rotation_enabled": bool(frame_data.get("rotation_enabled", False)),
            "walk_enabled": bool(frame_data.get("walk_enabled", False)),
            "rotation_quaternion": normalized_quaternion,
            "landscape_orientation": frame_data.get("landscape_orientation"),
            "walk": (
                float(walk_raw.get("x", 0.0)),
                float(walk_raw.get("y", 0.0)),
                float(walk_raw.get("acc", 0.0)),
            ),
            "height": (
                float(height_raw.get("y", 0.0)),
                float(height_raw.get("acc", 0.0)),
            ),
        })
    except Exception as exc:
        debug_print(f"Error processing Object mode camera motion frame: {exc}")


def _stage_pending_world_tracking_update(update_data):
    global pending_world_tracking_update, pending_world_tracking_sequence
    pending_world_tracking_sequence += 1
    staged_update = dict(update_data)
    staged_update["sequence"] = pending_world_tracking_sequence
    pending_world_tracking_update = staged_update


def _process_ground_locked_world_tracking(controlled_obj, camera, scene, pos_x, pos_y, pos_z, quat_x, quat_y, quat_z, quat_w):
    filtered_pos, received_quat = _get_filtered_object_world_tracking_pose(
        scene,
        pos_x,
        pos_y,
        pos_z,
        quat_x,
        quat_y,
        quat_z,
        quat_w,
    )
    if received_quat.magnitude > 0.0:
        received_quat.normalize()

    scale_factor = max(0.01, min(float(getattr(scene, "bcc_object_world_tracking_scale_light", 1.0)), 20.0))
    if ground_locked_position_baseline is None or ground_locked_rotation_baseline is None or ground_locked_initial_object_quaternion is None:
        _initialize_ground_locked_baseline(controlled_obj, camera, received_quat, filtered_pos)
        _initialize_ground_locked_scale_continuity(filtered_pos, scale_factor)

    delta_position = _get_continuous_ground_locked_delta(filtered_pos, scale_factor)
    _stage_pending_world_tracking_update({
        "frame_mode": "ground_locked_v1",
        "delta_position": tuple(delta_position),
        "received_quat": (received_quat.w, received_quat.x, received_quat.y, received_quat.z),
        "rotation_baseline_quat": tuple(ground_locked_rotation_baseline),
        "initial_object_quat": tuple(ground_locked_initial_object_quaternion),
        "basis_right": tuple(ground_locked_basis_right),
        "basis_up": tuple(ground_locked_basis_up),
        "basis_back": tuple(ground_locked_basis_back),
        "translation_basis_right": tuple(ground_locked_translation_basis_right),
        "translation_basis_up": tuple(ground_locked_translation_basis_up),
        "translation_basis_back": tuple(ground_locked_translation_basis_back),
        "initial_position": tuple(initial_position) if initial_position is not None else None,
    })


def process_world_tracking_data(data_string):
    global last_world_tracking_position, last_world_tracking_rotation, initial_euler_rotation, initial_position
    global camera_initial_rotation_matrix, world_tracking_frame_mode

    try:
        pos_x = pos_y = pos_z = None
        quat_x = quat_y = quat_z = quat_w = None
        frame_mode = "legacy_relative_v0"

        if isinstance(data_string, dict):
            position = data_string.get("position")
            quaternion = data_string.get("quaternion")
            frame_mode = str(data_string.get("frame") or frame_mode)
            if isinstance(position, (list, tuple)) and isinstance(quaternion, (list, tuple)) and len(position) == 3 and len(quaternion) == 4:
                pos_x = float(position[0])
                pos_y = float(position[1])
                pos_z = float(position[2])
                quat_x = float(quaternion[0])
                quat_y = float(quaternion[1])
                quat_z = float(quaternion[2])
                quat_w = float(quaternion[3])
            else:
                return
        else:
            parts = str(data_string).replace("WORLD_TRACKING:", "").split(",")
            if len(parts) != 7:
                return
            pos_x = float(parts[0])
            pos_y = float(parts[1])
            pos_z = float(parts[2])
            quat_x = float(parts[3])
            quat_y = float(parts[4])
            quat_z = float(parts[5])
            quat_w = float(parts[6])

        scene = _safe_scene()
        controlled_obj = _safe_controlled_object()
        camera = get_reference_camera(scene)
        if scene is None or controlled_obj is None or camera is None:
            return

        world_tracking_frame_mode = frame_mode
        if initial_position is None:
            initial_position = controlled_obj.location.copy()
        if initial_euler_rotation is None:
            initial_euler_rotation = controlled_obj.rotation_euler.copy()

        filtered_pos, filtered_quat = _get_filtered_object_world_tracking_pose(
            scene,
            pos_x,
            pos_y,
            pos_z,
            quat_x,
            quat_y,
            quat_z,
            quat_w,
        )
        filtered_pos_x, filtered_pos_y, filtered_pos_z = filtered_pos.x, filtered_pos.y, filtered_pos.z
        filtered_quat_x = filtered_quat.x
        filtered_quat_y = filtered_quat.y
        filtered_quat_z = filtered_quat.z
        filtered_quat_w = filtered_quat.w

        if frame_mode == "ground_locked_v1":
            _process_ground_locked_world_tracking(controlled_obj, camera, scene, pos_x, pos_y, pos_z, quat_x, quat_y, quat_z, quat_w)
            return

        if camera_initial_rotation_matrix is None:
            camera_initial_rotation_matrix = camera.rotation_euler.to_matrix()
        if last_world_tracking_position is None:
            last_world_tracking_position = [filtered_pos_x, filtered_pos_y, filtered_pos_z]
            last_world_tracking_rotation = [filtered_quat_x, filtered_quat_y, filtered_quat_z, filtered_quat_w]
            return

        delta_x = filtered_pos_x - last_world_tracking_position[0]
        delta_y = filtered_pos_y - last_world_tracking_position[1]
        delta_z = filtered_pos_z - last_world_tracking_position[2]
        current_quat = mathutils.Quaternion((filtered_quat_w, filtered_quat_x, filtered_quat_y, filtered_quat_z))
        last_quat = mathutils.Quaternion((
            last_world_tracking_rotation[3],
            last_world_tracking_rotation[0],
            last_world_tracking_rotation[1],
            last_world_tracking_rotation[2],
        ))
        current_quat.normalize()
        last_quat.normalize()
        if current_quat.dot(last_quat) < 0:
            current_quat.negate()

        _stage_pending_world_tracking_update({
            "frame_mode": frame_mode,
            "deltas": (delta_x, delta_y, delta_z),
            "quat_data": (current_quat.w, current_quat.x, current_quat.y, current_quat.z),
            "initial_quat": tuple(initial_euler_rotation.to_quaternion()) if initial_euler_rotation is not None else None,
            "camera_matrix": camera_initial_rotation_matrix.copy() if camera_initial_rotation_matrix is not None else None,
            "initial_position": tuple(initial_position) if initial_position is not None else None,
        })
        last_world_tracking_position = [filtered_pos_x, filtered_pos_y, filtered_pos_z]
        last_world_tracking_rotation = [filtered_quat_x, filtered_quat_y, filtered_quat_z, filtered_quat_w]
    except Exception as exc:
        debug_print(f"Error processing Object mode world tracking data: {exc}")


def _apply_rotation_sensor_to_object(controlled_obj, received_quat):
    global current_received_rotation
    main = get_main_module()
    scene = _safe_scene()
    received_quat = get_filtered_object_rotation_sensor_quaternion(tuple(received_quat), scene=scene)
    remapped_quat = remap_rotation_sensor_quaternion(received_quat)
    initial_quat = initial_euler_rotation.to_quaternion()
    camera = get_reference_camera()

    if camera and camera_initial_rotation_matrix is not None:
        camera_right, camera_up, camera_forward = get_dynamic_view_axes(controlled_obj, camera)
        axis = remapped_quat.axis
        angle = remapped_quat.angle
        transformed_axis = axis.x * camera_right + axis.y * camera_up + axis.z * (-camera_forward)
        if transformed_axis.length_squared > 0.0001:
            transformed_axis.normalize()
        else:
            transformed_axis = camera_up.copy()
        transformed_quat = mathutils.Quaternion(transformed_axis, angle)
        target_quat = transformed_quat @ initial_quat
    else:
        target_quat = initial_quat.copy() @ remapped_quat

    if getattr(main, "gesture_active", False) and has_gesture_rotation_offset():
        target_quat = compose_gesture_rotation(target_quat)

    target_quat.normalize()
    _apply_object_quaternion(controlled_obj, target_quat, SMOOTH_FACTOR)
    current_received_rotation = controlled_obj.rotation_euler.copy()


def _resolve_object_walk_axes(controlled_obj):
    camera = get_reference_camera()
    if camera and camera_initial_rotation_matrix is not None:
        return get_dynamic_view_axes(controlled_obj, camera)
    quat = controlled_obj.rotation_euler.to_quaternion()
    forward = quat @ mathutils.Vector((0.0, 0.0, -1.0))
    right = quat @ mathutils.Vector((1.0, 0.0, 0.0))
    up = quat @ mathutils.Vector((0.0, 0.0, 1.0))
    return right, up, forward


def _compute_walk_step_vector(controlled_obj, scene, adjusted_accel, dx, dy, acc):
    dx, dy, acc = _get_filtered_object_walk_values(scene, dx, dy, acc)
    right, _up, forward = _resolve_object_walk_axes(controlled_obj)
    move = forward * (-dy) + right * dx
    step = adjusted_accel * (acc ** 1.5)
    return MOVEMENT_SMOOTH_FACTOR * move * step


def _compute_height_step(scene, adjusted_accel, norm_y, acc_h):
    norm_y, acc_h = _get_filtered_object_vertical_values(scene, norm_y, acc_h)
    return (adjusted_accel / 22.0) * (acc_h ** 1.5) * (-norm_y)


def _apply_walk_step_to_object(controlled_obj, adjusted_accel, dx, dy, acc):
    global current_received_position
    scene = _safe_scene()
    new_location = controlled_obj.location.copy() + _compute_walk_step_vector(controlled_obj, scene, adjusted_accel, dx, dy, acc)
    controlled_obj.location = new_location
    current_received_position = new_location.copy()


def _apply_height_step_to_object(controlled_obj, scene, adjusted_accel, norm_y, acc_h):
    global current_received_position
    vertical_delta = _compute_height_step(scene, adjusted_accel, norm_y, acc_h)
    current_loc = controlled_obj.location.copy()
    if scene.bcc_object_lock_height_light:
        scene.bcc_object_locked_height_light += vertical_delta
        current_loc.z = scene.bcc_object_locked_height_light
    else:
        current_loc.z += vertical_delta
    controlled_obj.location = current_loc
    current_received_position = current_loc.copy()


def _apply_camera_motion_frame_data(controlled_obj, scene, frame_data, adjusted_accel):
    applied = False
    rotation_applied = False
    if frame_data.get("rotation_enabled", False) and frame_data.get("rotation_quaternion") is not None and initial_euler_rotation is not None:
        set_rotation_sensor_landscape_orientation(frame_data.get("landscape_orientation"))
        _apply_rotation_sensor_to_object(controlled_obj, mathutils.Quaternion(frame_data["rotation_quaternion"]))
        applied = True
        rotation_applied = True
    if frame_data.get("walk_enabled", False):
        walk_x, walk_y, walk_acc = frame_data["walk"]
        height_y, height_acc = frame_data["height"]
        _apply_walk_step_to_object(controlled_obj, adjusted_accel, walk_x, walk_y, walk_acc)
        _apply_height_step_to_object(controlled_obj, scene, adjusted_accel, height_y, height_acc)
        applied = True
    if scene.bcc_object_lock_height_light and applied:
        current_loc = controlled_obj.location.copy()
        current_loc.z = scene.bcc_object_locked_height_light
        controlled_obj.location = current_loc
    return applied, rotation_applied


def _compute_world_tracking_custom_walk_step(scene, update_data, adjusted_accel, dx, dy, acc):
    dx, dy, acc = _get_filtered_object_walk_values(scene, dx, dy, acc)
    basis_right = mathutils.Vector(update_data["translation_basis_right"])
    basis_back = mathutils.Vector(update_data["translation_basis_back"])
    forward_axis = -basis_back
    move = forward_axis * (-dy) + basis_right * dx
    step = adjusted_accel * (acc ** 1.5)
    return MOVEMENT_SMOOTH_FACTOR * move * step


def _consume_world_tracking_translation_inputs(controlled_obj, scene, adjusted_accel, update_data=None):
    global world_tracking_manual_translation_offset

    frame_data = _consume_world_tracking_camera_motion_frame()
    if frame_data is not None:
        walk_x, walk_y, walk_acc = frame_data["walk"]
        height_y, height_acc = frame_data["height"]

        if update_data is not None and update_data.get("frame_mode") == "ground_locked_v1":
            world_tracking_manual_translation_offset += _compute_world_tracking_custom_walk_step(
                scene,
                update_data, adjusted_accel, walk_x, walk_y, walk_acc
            )
        else:
            world_tracking_manual_translation_offset += _compute_walk_step_vector(
                controlled_obj, scene, adjusted_accel, walk_x, walk_y, walk_acc
            )

        height_delta = _compute_height_step(scene, adjusted_accel, height_y, height_acc)
        if scene.bcc_object_lock_height_light:
            scene.bcc_object_locked_height_light += height_delta
        else:
            world_tracking_manual_translation_offset.z += height_delta

    if gesture_walk_buffer:
        walk_x, walk_y, walk_acc = gesture_walk_buffer[-1]
        if update_data is not None and update_data.get("frame_mode") == "ground_locked_v1":
            world_tracking_manual_translation_offset += _compute_world_tracking_custom_walk_step(
                scene,
                update_data, adjusted_accel, walk_x, walk_y, walk_acc
            )
        else:
            world_tracking_manual_translation_offset += _compute_walk_step_vector(
                controlled_obj, scene, adjusted_accel, walk_x, walk_y, walk_acc
            )
        gesture_walk_buffer.clear()

    if gesture_vertical_buffer:
        height_y, height_acc = gesture_vertical_buffer[-1]
        height_delta = _compute_height_step(scene, adjusted_accel, height_y, height_acc)
        if scene.bcc_object_lock_height_light:
            scene.bcc_object_locked_height_light += height_delta
        else:
            world_tracking_manual_translation_offset.z += height_delta
        gesture_vertical_buffer.clear()

    return world_tracking_manual_translation_offset.copy()


def _apply_ground_locked_world_tracking_update(controlled_obj, scene, update_data, adjusted_accel):
    global current_received_rotation, current_received_position, world_tracking_manual_translation_offset
    main = get_main_module()
    received_quat = mathutils.Quaternion(update_data["received_quat"])
    rotation_baseline = mathutils.Quaternion(update_data["rotation_baseline_quat"])
    initial_object_quat = mathutils.Quaternion(update_data["initial_object_quat"])
    basis_right = mathutils.Vector(update_data["basis_right"])
    basis_up = mathutils.Vector(update_data["basis_up"])
    basis_back = mathutils.Vector(update_data["basis_back"])
    translation_basis_right = mathutils.Vector(update_data["translation_basis_right"])
    translation_basis_up = mathutils.Vector(update_data["translation_basis_up"])
    translation_basis_back = mathutils.Vector(update_data["translation_basis_back"])

    if received_quat.magnitude > 0.0:
        received_quat.normalize()
    if rotation_baseline.magnitude > 0.0:
        rotation_baseline.normalize()
    if initial_object_quat.magnitude > 0.0:
        initial_object_quat.normalize()

    relative_quat = rotation_baseline.inverted() @ received_quat
    final_quat = _transform_ground_locked_relative_quaternion(relative_quat, basis_right, basis_up, basis_back) @ initial_object_quat
    if final_quat.magnitude > 0.0:
        final_quat.normalize()

    if getattr(main, "gesture_active", False):
        consume_gesture_rotation_deltas()
        if has_gesture_rotation_offset():
            final_quat = compose_gesture_rotation(final_quat)

    _apply_object_quaternion(controlled_obj, final_quat)
    current_received_rotation = controlled_obj.rotation_euler.copy()

    delta = update_data["delta_position"]
    world_delta = (
        translation_basis_right * delta[0]
        + translation_basis_up * delta[1]
        + translation_basis_back * delta[2]
    )
    base_position = update_data.get("initial_position")
    if base_position is None:
        return False
    manual_offset = _consume_world_tracking_translation_inputs(controlled_obj, scene, adjusted_accel, update_data)
    controlled_obj.location = mathutils.Vector(base_position) + world_delta + manual_offset
    if scene.bcc_object_lock_height_light:
        controlled_obj.location.z = scene.bcc_object_locked_height_light
    current_received_position = controlled_obj.location.copy()
    return True


def _apply_legacy_world_tracking_update(controlled_obj, scene, update_data, adjusted_accel):
    global current_received_rotation, current_received_position, world_tracking_manual_translation_offset
    main = get_main_module()
    camera_matrix = update_data.get("camera_matrix")
    initial_quat_tuple = update_data.get("initial_quat")
    if camera_matrix is None or initial_quat_tuple is None:
        return False
    received_quat = mathutils.Quaternion(update_data["quat_data"])
    if received_quat.magnitude < 0.9 or received_quat.magnitude > 1.1:
        received_quat.normalize()
    initial_quat = mathutils.Quaternion(initial_quat_tuple)
    if initial_quat.magnitude > 0.0:
        initial_quat.normalize()
    final_quat = initial_quat @ received_quat

    if getattr(main, "gesture_active", False):
        consume_gesture_rotation_deltas()
        if has_gesture_rotation_offset():
            final_quat = compose_gesture_rotation(final_quat)

    _apply_object_quaternion(controlled_obj, final_quat, SMOOTH_FACTOR)
    current_received_rotation = controlled_obj.rotation_euler.copy()

    deltas = update_data["deltas"]
    world_movement = camera_matrix @ mathutils.Vector((deltas[0], deltas[1], deltas[2]))
    scale_factor = max(0.01, min(float(getattr(scene, "bcc_object_world_tracking_scale_light", 1.0)), 20.0))
    previous_manual_offset = world_tracking_manual_translation_offset.copy()
    manual_offset = _consume_world_tracking_translation_inputs(controlled_obj, scene, adjusted_accel, update_data)
    controlled_obj.location += (world_movement * scale_factor) + (manual_offset - previous_manual_offset)
    if scene.bcc_object_lock_height_light:
        controlled_obj.location.z = scene.bcc_object_locked_height_light
    current_received_position = controlled_obj.location.copy()
    return True


def _apply_pending_world_tracking_update(controlled_obj, scene, adjusted_accel):
    global active_world_tracking_update, last_applied_world_tracking_sequence
    main = get_main_module()
    if main is None or not main.world_tracking_enabled:
        return False

    update_data = pending_world_tracking_update
    if update_data is not None:
        sequence = int(update_data.get("sequence", 0))
        if sequence > last_applied_world_tracking_sequence:
            if update_data.get("frame_mode") == "ground_locked_v1":
                applied = _apply_ground_locked_world_tracking_update(controlled_obj, scene, update_data, adjusted_accel)
            else:
                applied = _apply_legacy_world_tracking_update(controlled_obj, scene, update_data, adjusted_accel)
            if applied:
                last_applied_world_tracking_sequence = sequence
                active_world_tracking_update = dict(update_data)
                return True

    if active_world_tracking_update is None or not _has_pending_world_tracking_live_input():
        return False
    if active_world_tracking_update.get("frame_mode") == "ground_locked_v1":
        return _apply_ground_locked_world_tracking_update(controlled_obj, scene, active_world_tracking_update, adjusted_accel)
    return _apply_legacy_world_tracking_update(controlled_obj, scene, active_world_tracking_update, adjusted_accel)


def _update_drive_mode_from_fused_frame(scene, frame_data):
    global last_rotation_input_quaternion, last_drive_rotation_euler

    forward_input = 0.0
    movement_speed = 0.0
    steering_input = scene.bcc_object_steering_angle_light
    consumed = False

    if frame_data.get("walk_enabled", False):
        walk_x, walk_y, walk_acc = frame_data["walk"]
        adjusted_accel = 0.05 + smooth_exponential_curve(scene.bcc_object_acceleration_factor_light) * 4.0
        forward_input = -float(walk_y)
        movement_speed = adjusted_accel * (float(walk_acc) ** 1.5)
        consumed = True

    if frame_data.get("rotation_enabled", False) and frame_data.get("rotation_quaternion") is not None:
        set_rotation_sensor_landscape_orientation(frame_data.get("landscape_orientation"))
        received_quat = mathutils.Quaternion(frame_data["rotation_quaternion"])
        if received_quat.magnitude < 0.9 or received_quat.magnitude > 1.1:
            received_quat.normalize()

        if last_rotation_input_quaternion is not None and received_quat.dot(last_rotation_input_quaternion) < 0:
            received_quat.negate()
        last_rotation_input_quaternion = received_quat.copy()

        remapped_quat = remap_rotation_sensor_quaternion(received_quat)
        if last_drive_rotation_euler is not None:
            drive_euler = remapped_quat.to_euler("XYZ", last_drive_rotation_euler)
        else:
            drive_euler = remapped_quat.to_euler("XYZ")
        last_drive_rotation_euler = drive_euler.copy()

        raw_steering_input = -drive_euler.z * scene.bcc_object_steering_sensitivity_light
        current_steering = scene.bcc_object_steering_angle_light
        target_steering = max(-1.0, min(1.0, raw_steering_input))
        scene.bcc_object_steering_angle_light = max(-1.0, min(1.0, current_steering + (target_steering - current_steering) * 0.3))
        steering_input = scene.bcc_object_steering_angle_light
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass
        consumed = True

    return forward_input, movement_speed, steering_input, consumed


def process_drive_mode(controlled_obj, scene, frame_data=None):
    forward_input = 0.0
    steering_input = 0.0
    movement_speed = 0.0
    consumed_input = False

    if frame_data is not None:
        forward_input, movement_speed, steering_input, consumed_input = _update_drive_mode_from_fused_frame(scene, frame_data)

    main = get_main_module()
    if not consumed_input:
        steering_input = scene.bcc_object_steering_angle_light

    if abs(forward_input) > 0.001 and abs(movement_speed) > 0.001:
        try:
            wheelbase = float(scene.bcc_object_car_wheelbase_light)
            max_steering_angle = math.radians(float(scene.bcc_object_max_steering_angle_light))
            actual_steering_angle = steering_input * max_steering_angle
            linear_velocity = forward_input * movement_speed

            if abs(actual_steering_angle) > 0.001:
                turning_radius = abs(wheelbase / math.tan(actual_steering_angle))
                angular_velocity = linear_velocity / turning_radius
                if steering_input > 0:
                    angular_velocity = -angular_velocity
                controlled_obj.rotation_euler[2] = controlled_obj.rotation_euler[2] + angular_velocity

            car_forward = mathutils.Vector((0.0, -1.0, 0.0))
            world_forward = controlled_obj.rotation_euler.to_quaternion() @ car_forward
            controlled_obj.location = controlled_obj.location.copy() + world_forward * linear_velocity
        except Exception as exc:
            debug_print(f"Error in Object mode drive physics: {exc}")

    if scene.bcc_object_lock_height_light:
        current_loc = controlled_obj.location.copy()
        current_loc.z = scene.bcc_object_locked_height_light
        controlled_obj.location = current_loc

    return consumed_input or abs(forward_input) > 0.001 or abs(steering_input - scene.bcc_object_steering_angle_light) > 0.0


def update_object_from_buffers():
    global gesture_pitch_accum, gesture_roll_accum, gesture_yaw_accum
    main = get_main_module()
    if main is None or not getattr(main, "server_running", False):
        return None
    if not is_object_mode():
        return 0.01667
    if getattr(main, "baking_in_progress", False):
        return 0.01667

    scene = _safe_scene()
    controlled_obj = _safe_controlled_object()
    if scene is None or controlled_obj is None:
        return 0.01667

    frame_data = None
    consumed_gesture_rotation = None
    if main.gesture_active and not main.world_tracking_enabled:
        consumed_gesture_rotation = consume_gesture_rotation_deltas()

    if not main.world_tracking_enabled:
        staged_frame = pending_camera_motion_frame
        if staged_frame:
            sequence = int(staged_frame.get("sequence", 0))
            if sequence > last_applied_camera_motion_sequence:
                frame_data = staged_frame

    if scene.bcc_object_drive_mode_light:
        try:
            if process_drive_mode(controlled_obj, scene, frame_data=frame_data) and frame_data is not None:
                globals()["last_applied_camera_motion_sequence"] = int(frame_data.get("sequence", 0))
        except Exception as exc:
            debug_print(f"Error applying Object mode drive input: {exc}")
        return 0.01667

    adjusted_accel = 0.05 + smooth_exponential_curve(scene.bcc_object_acceleration_factor_light) * 4.0
    _apply_pending_world_tracking_update(controlled_obj, scene, adjusted_accel)
    rotation_source_applied = False

    if frame_data:
        sequence = int(frame_data.get("sequence", 0))
        if sequence > last_applied_camera_motion_sequence:
            try:
                camera_motion_applied, rotation_source_applied = _apply_camera_motion_frame_data(
                    controlled_obj, scene, frame_data, adjusted_accel
                )
                if camera_motion_applied:
                    globals()["last_applied_camera_motion_sequence"] = sequence
            except Exception as exc:
                debug_print(f"Error applying Object mode camera motion frame: {exc}")

    if main.gesture_active and not main.world_tracking_enabled:
        if gesture_initial_euler_rotation is None:
            save_gesture_rotation_baseline()
        if gesture_initial_euler_rotation is not None and not main.rotation_active and not main.world_tracking_enabled:
            _apply_object_quaternion(controlled_obj, compose_gesture_rotation(gesture_initial_euler_rotation.to_quaternion()))
        elif consumed_gesture_rotation and not rotation_source_applied:
            apply_incremental_gesture_rotation(
                controlled_obj,
                consumed_gesture_rotation[0],
                consumed_gesture_rotation[1],
                consumed_gesture_rotation[2],
            )
        if gesture_walk_buffer:
            dx, dy, acc = gesture_walk_buffer[-1]
            _apply_walk_step_to_object(controlled_obj, adjusted_accel, dx, dy, acc)
            gesture_walk_buffer.clear()
        if gesture_vertical_buffer:
            norm_y, acc_h = gesture_vertical_buffer[-1]
            _apply_height_step_to_object(controlled_obj, scene, adjusted_accel, norm_y, acc_h)
            gesture_vertical_buffer.clear()

    if scene.bcc_object_lock_height_light:
        current_loc = controlled_obj.location.copy()
        current_loc.z = scene.bcc_object_locked_height_light
        controlled_obj.location = current_loc

    return 0.01667


def register_global_timer():
    if bpy.app.timers.is_registered(update_object_from_buffers):
        bpy.app.timers.unregister(update_object_from_buffers)
    bpy.app.timers.register(update_object_from_buffers, first_interval=0.01667)


def unregister_global_timer():
    if bpy.app.timers.is_registered(update_object_from_buffers):
        bpy.app.timers.unregister(update_object_from_buffers)


def get_action_fcurves(action, slot=None):
    from .camera_controller import get_action_fcurves as camera_get_action_fcurves
    return camera_get_action_fcurves(action, slot)


def _is_enabled_recording_fcurve(fcurve):
    data_path = getattr(fcurve, "data_path", "")
    if data_path == "location":
        return recording_capture_location
    if data_path in {"rotation_euler", "rotation_quaternion", "rotation_axis_angle"}:
        return recording_capture_rotation
    return False


def _is_keyframe_in_recording_range(keyframe):
    frame = float(keyframe.co.x)
    if recording_start_frame is not None and frame < float(recording_start_frame):
        return False
    if recording_end_frame is not None and frame > float(recording_end_frame):
        return False
    return True


def restore_recording_fcurve_mutes():
    global recording_fcurve_mute_states
    for fcurve, was_muted in recording_fcurve_mute_states:
        try:
            fcurve.mute = was_muted
        except (ReferenceError, RuntimeError):
            pass
        except Exception as exc:
            debug_print(f"Error restoring Object mode recording FCurve state: {exc}")
    recording_fcurve_mute_states = []


def clear_recording_session_state():
    global recording_preparation_state
    global recording_start_frame, recording_end_frame
    global recording_capture_location, recording_capture_rotation
    recording_preparation_state = None
    main = get_main_module()
    if main is not None:
        main.recording_preparing = False
    restore_recording_fcurve_mutes()
    recording_start_frame = None
    recording_end_frame = None
    recording_capture_location = True
    recording_capture_rotation = True


def _create_recording_preparation_state(scene, controlled_obj):
    global recording_start_frame, recording_end_frame
    global recording_capture_location, recording_capture_rotation
    global recording_fcurve_mute_states

    if scene is None or controlled_obj is None:
        return False

    clear_recording_session_state()
    recording_start_frame = int(scene.frame_current)
    recording_end_frame = None
    recording_capture_location = bool(getattr(scene, "record_location_enabled_light", True))
    recording_capture_rotation = bool(getattr(scene, "record_rotation_enabled_light", True))

    preserved_location = controlled_obj.location.copy()
    preserved_rotation_mode = controlled_obj.rotation_mode
    preserved_rotation = (
        controlled_obj.rotation_quaternion.copy()
        if preserved_rotation_mode == "QUATERNION"
        else controlled_obj.rotation_euler.copy()
    )

    try:
        animation_data = controlled_obj.animation_data
        action = animation_data.action if animation_data else None
        slot = (
            animation_data.action_slot
            if animation_data and hasattr(animation_data, "action_slot")
            else None
        )
        fcurves = get_action_fcurves(action, slot) if action else []
        enabled_fcurves = []
        for fcurve in fcurves:
            if not _is_enabled_recording_fcurve(fcurve):
                continue
            fcurve.update()
            recording_fcurve_mute_states.append((fcurve, bool(fcurve.mute)))
            fcurve.mute = True
            enabled_fcurves.append(fcurve)

        if recording_capture_location:
            controlled_obj.location = preserved_location
        if recording_capture_rotation:
            controlled_obj.rotation_mode = preserved_rotation_mode
            if preserved_rotation_mode == "QUATERNION":
                controlled_obj.rotation_quaternion = preserved_rotation
            else:
                controlled_obj.rotation_euler = preserved_rotation
        bpy.context.view_layer.update()
        return {
            "scene": scene,
            "target": controlled_obj,
            "fcurves": enabled_fcurves,
            "curve_index": 0,
            "frame": recording_start_frame,
            "cancel_requested": False,
        }
    except Exception as exc:
        debug_print(f"Error preparing Object mode recording continuation: {exc}")
        clear_recording_session_state()
        return None


def _process_recording_preparation_batch(state, *, max_removals, time_budget):
    from .camera_controller import remove_fcurve_keyframes_after_batch
    deadline = time.perf_counter() + time_budget
    fcurves = state["fcurves"]
    while state["curve_index"] < len(fcurves):
        fcurve = fcurves[state["curve_index"]]
        curve_done, _removed = remove_fcurve_keyframes_after_batch(
            fcurve,
            state["frame"],
            max_removals=max_removals,
            deadline=deadline,
        )
        if not curve_done:
            return False
        fcurve.update()
        state["curve_index"] += 1
        if time.perf_counter() >= deadline:
            return state["curve_index"] >= len(fcurves)
    return True


def prepare_recording_session(scene, controlled_obj):
    """Synchronous compatibility helper used by focused tests."""
    from .camera_controller import RECORDING_PREP_MAX_REMOVALS_PER_TICK
    state = _create_recording_preparation_state(scene, controlled_obj)
    if state is None:
        return False
    try:
        while not _process_recording_preparation_batch(
            state,
            max_removals=RECORDING_PREP_MAX_REMOVALS_PER_TICK,
            time_budget=float("inf"),
        ):
            pass
        return True
    except Exception as exc:
        debug_print(f"Error removing future Object mode keyframes: {exc}")
        clear_recording_session_state()
        return False


def delete_object_keyframes(mode="all"):
    try:
        scene = _safe_scene()
        controlled_obj = _safe_controlled_object()
        if scene is None or controlled_obj is None:
            return None
        object_anim_data = controlled_obj.animation_data
        object_action = object_anim_data.action if object_anim_data else None
        object_slot = object_anim_data.action_slot if object_anim_data and hasattr(object_anim_data, "action_slot") else None
        object_fcurves = get_action_fcurves(object_action, object_slot)

        scene_anim_data = scene.animation_data
        scene_action = scene_anim_data.action if scene_anim_data else None
        scene_slot = scene_anim_data.action_slot if scene_anim_data and hasattr(scene_anim_data, "action_slot") else None
        scene_fcurves = get_action_fcurves(scene_action, scene_slot)

        for fc in list(object_fcurves):
            if mode == "all" and fc.data_path in {"rotation_euler", "rotation_quaternion", "rotation_axis_angle", "location"}:
                object_fcurves.remove(fc)
            elif mode == "rotation" and fc.data_path in {"rotation_euler", "rotation_quaternion", "rotation_axis_angle"}:
                object_fcurves.remove(fc)
            elif mode == "location" and fc.data_path == "location":
                object_fcurves.remove(fc)
        if scene_action and mode in {"all", "steering"}:
            for fc in list(scene_fcurves):
                if "bcc_object_steering_angle_light" in fc.data_path:
                    scene_fcurves.remove(fc)
        bpy.context.view_layer.update()
    except Exception as exc:
        debug_print(f"Error deleting Object mode keyframes: {exc}")
    return None


def delete_object_keyframes_left(mode="all"):
    scene = _safe_scene()
    controlled_obj = _safe_controlled_object()
    if scene is None or controlled_obj is None or not controlled_obj.animation_data:
        return {"CANCELLED"}
    push_undo(f"Delete Object Keyframes Left ({mode})")
    action = controlled_obj.animation_data.action
    slot = controlled_obj.animation_data.action_slot if hasattr(controlled_obj.animation_data, "action_slot") else None
    fcurves = get_action_fcurves(action, slot)
    frame_current = scene.frame_current
    for fcurve in fcurves:
        if mode == "all" and ("location" in fcurve.data_path or "rotation" in fcurve.data_path):
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x < frame_current]
        elif mode == "rotation" and "rotation" in fcurve.data_path:
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x < frame_current]
        elif mode == "location" and "location" in fcurve.data_path:
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x < frame_current]
        else:
            indices = []
        for index in sorted(indices, reverse=True):
            fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
    if scene.animation_data and scene.animation_data.action and mode in {"all", "steering"}:
        scene_slot = scene.animation_data.action_slot if hasattr(scene.animation_data, "action_slot") else None
        scene_fcurves = get_action_fcurves(scene.animation_data.action, scene_slot)
        for fcurve in scene_fcurves:
            if "bcc_object_steering_angle_light" in fcurve.data_path:
                indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x < frame_current]
                for index in sorted(indices, reverse=True):
                    fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
    scene.frame_set(frame_current)
    return {"FINISHED"}


def delete_object_keyframes_right(mode="all"):
    scene = _safe_scene()
    controlled_obj = _safe_controlled_object()
    if scene is None or controlled_obj is None or not controlled_obj.animation_data:
        return {"CANCELLED"}
    push_undo(f"Delete Object Keyframes Right ({mode})")
    action = controlled_obj.animation_data.action
    slot = controlled_obj.animation_data.action_slot if hasattr(controlled_obj.animation_data, "action_slot") else None
    fcurves = get_action_fcurves(action, slot)
    frame_current = scene.frame_current
    for fcurve in fcurves:
        if mode == "all" and ("location" in fcurve.data_path or "rotation" in fcurve.data_path):
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x > frame_current]
        elif mode == "rotation" and "rotation" in fcurve.data_path:
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x > frame_current]
        elif mode == "location" and "location" in fcurve.data_path:
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x > frame_current]
        else:
            indices = []
        for index in sorted(indices, reverse=True):
            fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
    if scene.animation_data and scene.animation_data.action and mode in {"all", "steering"}:
        scene_slot = scene.animation_data.action_slot if hasattr(scene.animation_data, "action_slot") else None
        scene_fcurves = get_action_fcurves(scene.animation_data.action, scene_slot)
        for fcurve in scene_fcurves:
            if "bcc_object_steering_angle_light" in fcurve.data_path:
                indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x > frame_current]
                for index in sorted(indices, reverse=True):
                    fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
    scene.frame_set(frame_current)
    return {"FINISHED"}


def insert_location_keyframe_at(frame):
    controlled_obj = _safe_controlled_object()
    if controlled_obj is None:
        return
    push_undo("Insert Object Location Keyframe")
    controlled_obj.keyframe_insert(data_path="location", frame=frame)


def delete_location_keyframe_at(frame):
    controlled_obj = _safe_controlled_object()
    if controlled_obj is None or not controlled_obj.animation_data or not controlled_obj.animation_data.action:
        return
    push_undo("Delete Object Location Keyframe")
    action = controlled_obj.animation_data.action
    slot = controlled_obj.animation_data.action_slot if hasattr(controlled_obj.animation_data, "action_slot") else None
    fcurves = get_action_fcurves(action, slot)
    for fcurve in fcurves:
        if fcurve.data_path == "location":
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if int(kp.co.x) == int(frame)]
            for index in sorted(indices, reverse=True):
                fcurve.keyframe_points.remove(fcurve.keyframe_points[index])


def apply_butterworth_smoothing():
    scene = _safe_scene()
    controlled_obj = _safe_controlled_object()
    if scene is None or controlled_obj is None:
        return False
    if not (controlled_obj.animation_data and controlled_obj.animation_data.action):
        debug_print("No animation data found on the controlled object for Butterworth smoothing.")
        return False

    try:
        for obj in bpy.context.view_layer.objects:
            if obj.select_get():
                obj.select_set(False)
        controlled_obj.select_set(True)
        bpy.context.view_layer.objects.active = controlled_obj

        if bpy.context.object and bpy.context.object.mode != "OBJECT":
            for area in bpy.context.screen.areas:
                if area.type == "VIEW_3D":
                    with bpy.context.temp_override(area=area):
                        if bpy.ops.object.mode_set.poll():
                            bpy.ops.object.mode_set(mode="OBJECT")
                    break
    except Exception as exc:
        debug_print(f"Error preparing controlled object for Butterworth smoothing: {exc}")
        return False

    graph_area = None
    was_newly_created = False
    for area in bpy.context.screen.areas:
        if area.type == "GRAPH_EDITOR":
            graph_area = area
            break

    if not graph_area:
        compatible_areas = [
            area for area in bpy.context.screen.areas
            if area.type in {"DOPESHEET_EDITOR", "TIMELINE", "DRIVERS", "NLA_EDITOR"}
        ]
        if compatible_areas:
            graph_area = compatible_areas[0]
            with bpy.context.temp_override(area=graph_area):
                graph_area.type = "GRAPH_EDITOR"
        else:
            for area in bpy.context.screen.areas:
                if area.type == "VIEW_3D":
                    with bpy.context.temp_override(area=area):
                        bpy.ops.screen.area_split(direction="VERTICAL", factor=0.95)
                    graph_candidates = [a for a in bpy.context.screen.areas if a.type == "VIEW_3D"]
                    if len(graph_candidates) > 1:
                        graph_area = graph_candidates[-1]
                        graph_area.type = "GRAPH_EDITOR"
                        was_newly_created = True
                    break

    if not graph_area:
        debug_print("No Graph Editor available for Object mode Butterworth smoothing.")
        return False

    try:
        with bpy.context.temp_override(area=graph_area):
            action = controlled_obj.animation_data.action
            slot = controlled_obj.animation_data.action_slot if hasattr(controlled_obj.animation_data, "action_slot") else None
            fcurves = get_action_fcurves(action, slot)
            has_fcurves = False

            for fcurve in fcurves:
                fcurve.select = False
                for keyframe in fcurve.keyframe_points:
                    keyframe.select_control_point = False
                    keyframe.select_left_handle = False
                    keyframe.select_right_handle = False

                if _is_enabled_recording_fcurve(fcurve):
                    selected_keyframes = [
                        keyframe for keyframe in fcurve.keyframe_points
                        if _is_keyframe_in_recording_range(keyframe)
                    ]
                    fcurve.select = bool(selected_keyframes)
                    has_fcurves = has_fcurves or bool(selected_keyframes)
                    for keyframe in selected_keyframes:
                        keyframe.select_control_point = True
                        keyframe.select_left_handle = True
                        keyframe.select_right_handle = True

            if not has_fcurves:
                debug_print("No Object mode fcurves selected for Butterworth smoothing.")
                return False

            if not bpy.ops.graph.butterworth_smooth.poll():
                debug_print("Object mode Butterworth operator is not available in the current context.")
                return False

            bpy.ops.graph.butterworth_smooth(
                cutoff_frequency=scene.bcc_object_butterworth_factor_light,
                filter_order=4,
                samples_per_frame=1,
                blend=1.0,
                blend_in_out=1,
            )
            return True
    except Exception as exc:
        debug_print(f"Error applying Object mode Butterworth smoothing: {exc}")
        return False
    finally:
        if was_newly_created and graph_area:
            try:
                current_graph_area = None
                for area in bpy.context.screen.areas:
                    if area == graph_area and area.type == "GRAPH_EDITOR":
                        current_graph_area = area
                        break
                if current_graph_area:
                    with bpy.context.temp_override(area=current_graph_area):
                        bpy.ops.screen.area_close()
            except Exception as exc:
                debug_print(f"Error closing temporary Graph Editor after Object mode smoothing: {exc}")


def pause_object_timers():
    """Pause Object mode live updates during baking."""
    try:
        if bpy.app.timers.is_registered(update_object_from_buffers):
            bpy.app.timers.unregister(update_object_from_buffers)
            return True
        return False
    except Exception as exc:
        debug_print(f"Error pausing Object mode timers: {exc}")
        return False


def resume_object_timers():
    """Resume Object mode live updates after baking."""
    try:
        if not bpy.app.timers.is_registered(update_object_from_buffers):
            register_global_timer()
    except Exception as exc:
        debug_print(f"Error resuming Object mode timers: {exc}")


def optimized_object_batch_keyframe_insertion(controlled_obj, scene, keyframe_data_batch):
    """Insert Object mode keyframes without changing the timeline."""
    if not controlled_obj.animation_data:
        controlled_obj.animation_data_create()
    if not controlled_obj.animation_data.action:
        controlled_obj.animation_data.action = bpy.data.actions.new(name=f"ObjectAction_{controlled_obj.name}")

    rotation_keyframes = []
    location_keyframes = []
    steering_keyframes = []
    original_rotation_mode = controlled_obj.rotation_mode

    for data in keyframe_data_batch:
        frame_num = data["frame"]
        if data.get("rotation") is not None:
            rotation_keyframes.append({
                "frame": frame_num,
                "value": data["rotation"],
                "mode": data.get("rotation_mode", controlled_obj.rotation_mode),
            })
        if data.get("location") is not None:
            location_keyframes.append({
                "frame": frame_num,
                "value": data["location"],
            })
        if data.get("steering_angle") is not None:
            steering_keyframes.append({
                "frame": frame_num,
                "value": data["steering_angle"],
            })

    quaternion_keyframes = [kf for kf in rotation_keyframes if kf["mode"] == "QUATERNION"]
    euler_keyframes = [kf for kf in rotation_keyframes if kf["mode"] != "QUATERNION"]

    if quaternion_keyframes:
        if controlled_obj.rotation_mode != "QUATERNION":
            controlled_obj.rotation_mode = "QUATERNION"
        for keyframe in quaternion_keyframes:
            controlled_obj.rotation_quaternion = keyframe["value"]
            controlled_obj.keyframe_insert(data_path="rotation_quaternion", frame=keyframe["frame"])

    if euler_keyframes:
        euler_modes = {}
        for keyframe in euler_keyframes:
            euler_modes.setdefault(keyframe["mode"], []).append(keyframe)
        for mode, keyframes in euler_modes.items():
            if controlled_obj.rotation_mode != mode:
                controlled_obj.rotation_mode = mode
            for keyframe in keyframes:
                controlled_obj.rotation_euler = keyframe["value"]
                controlled_obj.keyframe_insert(data_path="rotation_euler", frame=keyframe["frame"])

    for keyframe in location_keyframes:
        controlled_obj.location = keyframe["value"]
        controlled_obj.keyframe_insert(data_path="location", frame=keyframe["frame"])

    if steering_keyframes:
        if not scene.animation_data:
            scene.animation_data_create()
        if not scene.animation_data.action:
            scene.animation_data.action = bpy.data.actions.new(name=f"ObjectSceneAction_{scene.name}")
        for keyframe in steering_keyframes:
            scene.bcc_object_steering_angle_light = keyframe["value"]
            scene.keyframe_insert(data_path="bcc_object_steering_angle_light", frame=keyframe["frame"])

    if controlled_obj.rotation_mode != original_rotation_mode:
        controlled_obj.rotation_mode = original_rotation_mode


def custom_playback_handler():
    main = get_main_module()
    if main is None or not getattr(main, "custom_playback_active", False):
        return None
    if not is_object_mode():
        main.custom_playback_active = False
        return None
    try:
        scene = bpy.context.scene
        current_time = time.time()
    except Exception:
        main.custom_playback_active = False
        return None

    if main.custom_playback_frame is None or main.custom_playback_last_time is None:
        main.custom_playback_frame = float(scene.frame_current)
        main.custom_playback_last_time = current_time
        playback_audio.start(scene, main.custom_playback_frame, custom_playback_handler)
        return 0.01

    time_delta = current_time - main.custom_playback_last_time
    frame_delta = time_delta * scene.render.fps / scene.render.fps_base
    next_frame = main.custom_playback_frame + frame_delta
    if next_frame >= scene.frame_end:
        playback_audio.stop()
        scene.frame_set(scene.frame_end)
        main.custom_playback_frame = float(scene.frame_end)
        if main.udp_socket and main.last_client_addr:
            send_udp_json(main.udp_socket, main.last_client_addr, "record_auto_stopped")
        stop_recording()
        return None

    frame_to_set = int(next_frame)
    current_frame_int = int(scene.frame_current)
    sample_custom_playback_telemetry(scene, time_delta, frame_delta, frame_to_set, current_frame_int)
    if frame_to_set != current_frame_int:
        scene.frame_set(frame_to_set)
        if main.udp_socket and main.last_client_addr:
            send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"frame": frame_to_set})

    main.custom_playback_frame = next_frame
    playback_audio.sync(next_frame)
    main.custom_playback_last_time = current_time
    return 0.01


@persistent
def record_frame_handler(scene):
    main = get_main_module()
    if main is None or not getattr(main, "recording", False) or not is_object_mode(scene):
        return
    controlled_obj = _safe_controlled_object()
    if controlled_obj is None:
        return

    prev_rotation = None
    prev_location = None
    prev_steering_angle = None
    prev_rotation_mode = None
    if bake_data:
        prev_entry = bake_data[-1]
        prev_rotation = prev_entry["rotation"]
        prev_location = prev_entry["location"]
        prev_steering_angle = prev_entry.get("steering_angle")
        prev_rotation_mode = prev_entry.get("rotation_mode")

    current_rotation_mode = controlled_obj.rotation_mode if recording_capture_rotation and (
        main.rotation_active or main.world_tracking_enabled or main.gesture_active
    ) else None
    current_rotation = None
    if current_rotation_mode is not None:
        if current_rotation_mode == "QUATERNION":
            current_rotation = controlled_obj.rotation_quaternion.copy()
        else:
            current_rotation = controlled_obj.rotation_euler.copy()
    current_location = controlled_obj.location.copy() if recording_capture_location and (
        main.walk_enabled or main.world_tracking_enabled or main.gesture_active
    ) else None
    current_steering_angle = scene.bcc_object_steering_angle_light if scene.bcc_object_drive_mode_light else None

    should_record = False
    threshold = getattr(scene, "bcc_object_keyframe_threshold_light", 0.001)
    if current_rotation and prev_rotation:
        if current_rotation_mode != prev_rotation_mode:
            rot_diff = threshold + 1.0
        elif current_rotation_mode == "QUATERNION":
            try:
                rot_diff = prev_rotation.rotation_difference(current_rotation).angle
            except Exception:
                rot_diff = 0.0
        else:
            rot_diff = sum(abs(current_rotation[i] - prev_rotation[i]) for i in range(3))
        should_record = should_record or rot_diff > threshold
    elif current_rotation:
        should_record = True

    if current_location and prev_location:
        loc_diff = sum(abs(current_location[i] - prev_location[i]) for i in range(3))
        should_record = should_record or loc_diff > threshold
    elif current_location:
        should_record = True

    if current_steering_angle is not None and prev_steering_angle is not None:
        should_record = should_record or abs(current_steering_angle - prev_steering_angle) > threshold
    elif current_steering_angle is not None:
        should_record = True

    if scene.frame_current in {scene.frame_start, scene.frame_end}:
        should_record = True

    if should_record and (not bake_data or bake_data[-1]["frame"] != scene.frame_current):
        bake_data.append({
            "frame": scene.frame_current,
            "rotation": current_rotation,
            "rotation_mode": current_rotation_mode,
            "location": current_location,
            "steering_angle": current_steering_angle,
        })

    if scene.frame_current == scene.frame_end:
        stop_recording(auto_stopped=True)


def register_record_handler():
    if record_frame_handler not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(record_frame_handler)


def unregister_record_handler():
    if record_frame_handler in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(record_frame_handler)


def _activate_recording_after_preparation(scene, controlled_obj):
    global bake_index
    main = get_main_module()
    if main is None or not getattr(main, "recording_preparing", False):
        return False
    main.recording_preparing = False

    if controlled_obj.select_get():
        controlled_obj.select_set(False)

    main.recording = True
    bake_data.clear()
    bake_index = 0
    record_frame_handler(scene)
    register_record_handler()
    screen = getattr(bpy.context, "screen", None)
    if screen is not None and screen.is_animation_playing:
        bpy.ops.screen.animation_cancel(restore_frame=False)
    main.custom_playback_active = True
    main.custom_playback_frame = None
    main.custom_playback_last_time = None
    start_recording_telemetry(scene)
    if not bpy.app.timers.is_registered(custom_playback_handler):
        bpy.app.timers.register(custom_playback_handler)
    debug_print("Object mode recording started after cooperative keyframe preparation.")
    return True


def recording_preparation_timer():
    global recording_preparation_state
    from .camera_controller import (
        RECORDING_PREP_MAX_REMOVALS_PER_TICK,
        RECORDING_PREP_TIME_BUDGET_SECONDS,
        RECORDING_PREP_TIMER_INTERVAL_SECONDS,
    )
    state = recording_preparation_state
    main = get_main_module()
    if state is None or main is None or not getattr(main, "recording_preparing", False):
        return None
    try:
        scene = state["scene"]
        controlled_obj = state["target"]
        if scene != _safe_scene() or controlled_obj.name not in bpy.data.objects or not is_object_mode(scene):
            raise RuntimeError("Object recording target changed while keyframes were being prepared")
        if not _process_recording_preparation_batch(
            state,
            max_removals=RECORDING_PREP_MAX_REMOVALS_PER_TICK,
            time_budget=RECORDING_PREP_TIME_BUDGET_SECONDS,
        ):
            return RECORDING_PREP_TIMER_INTERVAL_SECONDS
        if state.get("cancel_requested", False):
            clear_recording_session_state()
            if main.udp_socket and main.last_client_addr:
                send_udp_json(main.udp_socket, main.last_client_addr, "baking_stopped")
            return None
        recording_preparation_state = None
        _activate_recording_after_preparation(scene, controlled_obj)
    except Exception as exc:
        debug_print(f"Error during cooperative Object mode recording preparation: {exc}")
        clear_recording_session_state()
    return None


def request_recording_preparation_cancel():
    if recording_preparation_state is None:
        return False
    recording_preparation_state["cancel_requested"] = True
    return True


def start_recording():
    global recording_preparation_state
    main = get_main_module()
    scene = _safe_scene()
    controlled_obj = _safe_controlled_object()
    if main is None or scene is None or controlled_obj is None:
        return False
    if main.recording or getattr(main, "recording_preparing", False):
        return False

    state = _create_recording_preparation_state(scene, controlled_obj)
    if state is None:
        debug_print("Object mode recording start cancelled because animation curves could not be prepared safely.")
        return False
    recording_preparation_state = state
    main.recording_preparing = True
    if not bpy.app.timers.is_registered(recording_preparation_timer):
        bpy.app.timers.register(recording_preparation_timer, first_interval=0.0)
    debug_print("Object recording keyframe preparation scheduled.")
    return True


def stop_recording(auto_stopped=False):
    global recording_end_frame
    main = get_main_module()
    if main is None or not main.recording:
        return None
    recording_end_frame = int(getattr(_safe_scene(), "frame_current", 0))
    main.recording = False
    main.custom_playback_active = False
    playback_audio.stop()
    stop_recording_telemetry()
    if bpy.app.timers.is_registered(custom_playback_handler):
        bpy.app.timers.unregister(custom_playback_handler)
    unregister_record_handler()
    bpy.app.timers.register(bake_keyframes, first_interval=0.1)
    return None


def bake_keyframes():
    global bake_index
    main = get_main_module()
    scene = _safe_scene()
    controlled_obj = _safe_controlled_object()
    if main is None or scene is None or controlled_obj is None:
        return None
    from .camera_controller import (
        disable_viewport_updates,
        pause_3d_view_animation,
        restore_viewport_updates,
        resume_3d_view_animation,
    )

    try:
        was_animation_playing = pause_3d_view_animation()
        original_viewport_settings = disable_viewport_updates()
        was_object_timer_active = pause_object_timers()
        scene.render.use_lock_interface = True

        if not main.baking_in_progress:
            main.baking_in_progress = True
            if main.udp_socket and main.last_client_addr:
                send_udp_json(main.udp_socket, main.last_client_addr, "baking_started")

        total = len(bake_data)
        if total == 0:
            scene.render.use_lock_interface = False
            main.baking_in_progress = False
            main.baking_progress = 0.0
            resume_3d_view_animation(was_animation_playing)
            restore_viewport_updates(original_viewport_settings)
            if was_object_timer_active:
                resume_object_timers()
            if main.udp_socket and main.last_client_addr:
                send_udp_json(main.udp_socket, main.last_client_addr, "baking_stopped")
            clear_recording_session_state()
            return None

        start = bake_index
        end = min(bake_index + 25, total)
        batch_data = bake_data[start:end]
        optimized_object_batch_keyframe_insertion(controlled_obj, scene, batch_data)

        bake_index = end
        main.baking_progress = (bake_index / total) * 100.0
        if bake_index < total:
            return 0.01

        restore_recording_fcurve_mutes()
        if scene.bcc_object_auto_butter_smooth_light:
            try:
                apply_butterworth_smoothing()
            except Exception as exc:
                debug_print(f"Error smoothing Object mode bake: {exc}")
        clear_recording_session_state()

        bake_data.clear()
        bake_index = 0
        scene.render.use_lock_interface = False
        main.baking_in_progress = False
        main.baking_progress = 0.0

        resume_3d_view_animation(was_animation_playing)
        restore_viewport_updates(original_viewport_settings)
        if was_object_timer_active:
            resume_object_timers()

        if main.udp_socket and main.last_client_addr:
            send_udp_json(main.udp_socket, main.last_client_addr, "baking_finished")

        try:
            for area in bpy.context.window.screen.areas:
                if area.type in {"DOPESHEET_EDITOR", "GRAPH_EDITOR", "TIMELINE"}:
                    area.tag_redraw()
        except Exception as exc:
            debug_print(f"Error redrawing timeline areas after Object mode bake: {exc}")
        return None
    except Exception as exc:
        debug_print(f"Error during Object mode ultra bake: {exc}")
        try:
            scene.render.use_lock_interface = False
            main.baking_in_progress = False
            main.baking_progress = 0.0
            if 'was_animation_playing' in locals():
                resume_3d_view_animation(was_animation_playing)
            if 'original_viewport_settings' in locals():
                restore_viewport_updates(original_viewport_settings)
            if 'was_object_timer_active' in locals() and was_object_timer_active:
                resume_object_timers()
            if main.udp_socket and main.last_client_addr:
                send_udp_json(main.udp_socket, main.last_client_addr, "baking_stopped")
            clear_recording_session_state()
        except Exception as cleanup_exc:
            debug_print(f"Error cleaning up Object mode bake: {cleanup_exc}")
        return None


def reset_runtime_state():
    global initial_euler_rotation, initial_position, camera_initial_rotation_matrix
    global last_rotation_input_quaternion, last_drive_rotation_euler
    global active_world_tracking_session_id, prepared_world_tracking_session_id
    clear_cached_view_axes()
    reset_world_tracking_baseline()
    reset_object_smooth_filters()
    reset_gesture_rotation_state()
    initial_euler_rotation = None
    initial_position = None
    camera_initial_rotation_matrix = None
    last_rotation_input_quaternion = None
    last_drive_rotation_euler = None
    active_world_tracking_session_id = None
    prepared_world_tracking_session_id = None
    stop_recording_telemetry()
    clear_recording_session_state()
    unregister_global_timer()
    unregister_record_handler()
    if bpy.app.timers.is_registered(custom_playback_handler):
        bpy.app.timers.unregister(custom_playback_handler)
    _set_shared_runtime_flags(rotation=False, walk=False, world_tracking=False, gesture=False)


def handle_json_command(msg_type, data, addr):
    global active_world_tracking_session_id, prepared_world_tracking_session_id
    global last_rotation_input_quaternion, last_drive_rotation_euler, camera_initial_rotation_matrix
    scene = _safe_scene()
    main = get_main_module()
    if scene is None or main is None:
        return False

    if msg_type == "lock_height":
        enabled = data.get("enabled")
        if enabled is True:
            controlled_obj = _safe_controlled_object()
            scene.bcc_object_lock_height_light = True
            if controlled_obj:
                scene.bcc_object_locked_height_light = controlled_obj.location.z
            if main.udp_socket and main.last_client_addr:
                send_udp_json(main.udp_socket, main.last_client_addr, "locked_height", {"height": scene.bcc_object_locked_height_light})
        elif enabled is False:
            scene.bcc_object_lock_height_light = False
            if main.udp_socket and main.last_client_addr:
                send_udp_json(main.udp_socket, main.last_client_addr, "lock_height", {"enabled": False})
        return True

    if msg_type == "lock_horizon":
        if main.udp_socket and main.last_client_addr:
            send_udp_json(main.udp_socket, main.last_client_addr, "lock_horizon", {"enabled": False})
        return True

    if msg_type == "locked_height":
        try:
            scene.bcc_object_locked_height_light = float(data.get("height"))
            if main.udp_socket and main.last_client_addr:
                send_udp_json(main.udp_socket, main.last_client_addr, "locked_height", {"height": scene.bcc_object_locked_height_light})
        except Exception:
            pass
        return True

    if msg_type == "acceleration_factor":
        try:
            scene.bcc_object_acceleration_factor_light = max(0.01, min(10.0, float(data.get("factor"))))
        except Exception:
            pass
        return True

    if msg_type == "world_tracking_scale":
        try:
            scene.bcc_object_world_tracking_scale_light = max(0.01, min(20.0, float(data.get("scale", data.get("factor")))))
        except Exception:
            pass
        return True

    if msg_type == "smooth_filter":
        enabled = data.get("enabled")
        if enabled is True:
            scene.bcc_object_smooth_enabled_light = True
            reset_object_smooth_filters()
        elif enabled is False:
            scene.bcc_object_smooth_enabled_light = False
            reset_object_smooth_filters()
        return True

    if msg_type == "zoom_factor":
        if main.udp_socket and addr:
            send_udp_json(main.udp_socket, addr, "zoom_factor", {"factor": 0.0})
        return True

    if msg_type == "fps":
        return False

    if msg_type == "reset_rotation":
        bpy.app.timers.register(reset_object_rotation, first_interval=0)
        return True

    if msg_type == "reset_position":
        bpy.app.timers.register(reset_object_position, first_interval=0)
        return True

    if msg_type == "rotation_enable":
        last_rotation_input_quaternion = None
        last_drive_rotation_euler = None
        active_world_tracking_session_id = None
        prepared_world_tracking_session_id = None
        save_rotation_baseline()
        save_position_baseline()
        reset_world_tracking_baseline()
        reset_object_smooth_filters()
        camera = get_reference_camera(scene)
        if camera:
            camera_initial_rotation_matrix = camera.rotation_euler.to_matrix()
        _set_shared_runtime_flags(rotation=True, world_tracking=False)
        register_global_timer()
        return True

    if msg_type == "rotation_disable":
        _set_shared_runtime_flags(rotation=False)
        last_rotation_input_quaternion = None
        last_drive_rotation_euler = None
        return True

    if msg_type == "stop":
        _set_shared_runtime_flags(rotation=False, world_tracking=False, gesture=False)
        last_rotation_input_quaternion = None
        last_drive_rotation_euler = None
        active_world_tracking_session_id = None
        prepared_world_tracking_session_id = None
        reset_world_tracking_baseline()
        reset_object_smooth_filters()
        reset_gesture_rotation_state()
        return True

    if msg_type == "gesture_session":
        enabled = data.get("enabled")
        if enabled is True:
            reset_gesture_rotation_state()
            save_gesture_rotation_baseline()
            _set_shared_runtime_flags(gesture=True)
            register_global_timer()
        elif enabled is False:
            reset_gesture_rotation_state()
            _set_shared_runtime_flags(gesture=False)
        return True

    if msg_type == "gesture_rotate":
        try:
            pitch = float(data.get("pitch", 0.0))
            roll = float(data.get("roll", 0.0))
            yaw = float(data.get("yaw", 0.0))
            if abs(pitch) >= MIN_DELTA or abs(roll) >= MIN_DELTA or abs(yaw) >= MIN_DELTA:
                gesture_rotation_delta_buffer.append((pitch, roll, yaw))
        except Exception:
            pass
        return True

    if msg_type == "gesture_walk":
        try:
            gesture_walk_buffer.append((float(data.get("x")), float(data.get("y")), float(data.get("acc", 0.0))))
            if len(gesture_walk_buffer) > 20:
                del gesture_walk_buffer[:-20]
        except Exception:
            pass
        return True

    if msg_type == "gesture_height":
        try:
            gesture_vertical_buffer.append((float(data.get("y")), float(data.get("acc", 0.0))))
            if len(gesture_vertical_buffer) > 20:
                del gesture_vertical_buffer[:-20]
        except Exception:
            pass
        return True

    if msg_type == "walk_mode":
        enabled = data.get("enabled")
        if enabled is True:
            _set_shared_runtime_flags(walk=True)
            save_position_baseline()
            camera = get_reference_camera(scene)
            if camera:
                camera_initial_rotation_matrix = camera.rotation_euler.to_matrix()
            register_global_timer()
        elif enabled is False:
            _set_shared_runtime_flags(walk=False)
        return True

    if msg_type == "camera_motion_frame":
        process_camera_motion_frame(data)
        return True

    if msg_type == "world_tracking_prepare":
        active_world_tracking_session_id = _normalize_world_tracking_session_id(data.get("session_id"))
        _prepare_world_tracking_attempt(clear_only=bool(data.get("clear_only", False)))
        _set_shared_runtime_flags(rotation=False)
        return True

    if msg_type == "world_tracking":
        enabled = data.get("enabled")
        session_id = _normalize_world_tracking_session_id(data.get("session_id"))
        if enabled is True:
            active_world_tracking_session_id = session_id
            if prepared_world_tracking_session_id != session_id:
                _prepare_world_tracking_attempt(clear_only=False)
            _set_shared_runtime_flags(rotation=False, world_tracking=True)
            register_global_timer()
            return True
        if enabled is False:
            if active_world_tracking_session_id not in (None, session_id):
                return True
            _prepare_world_tracking_attempt(clear_only=True)
            active_world_tracking_session_id = None
            prepared_world_tracking_session_id = None
            _set_shared_runtime_flags(world_tracking=False)
            return True
        if active_world_tracking_session_id is not None and session_id != active_world_tracking_session_id:
            return True
        process_world_tracking_data(data)
        return True

    if msg_type == "record_stop":
        def safe_record_stop():
            if getattr(main, "recording_preparing", False):
                request_recording_preparation_cancel()
            elif main.recording:
                stop_recording()
            elif not main.baking_in_progress and main.udp_socket:
                send_udp_json(main.udp_socket, addr, "baking_stopped")
            return None

        bpy.app.timers.register(safe_record_stop, first_interval=0)
        return True

    if msg_type == "delete_frames_left":
        mode = str(data.get("mode", "all")).strip().lower() or "all"
        delete_object_keyframes_left(mode)
        return True

    if msg_type == "delete_frames_right":
        mode = str(data.get("mode", "all")).strip().lower() or "all"
        delete_object_keyframes_right(mode)
        return True

    if msg_type == "delete_keyframes":
        mode = str(data.get("mode", "all")).strip().lower() or "all"
        bpy.app.timers.register(lambda: delete_object_keyframes(mode=mode), first_interval=0)
        return True

    if msg_type == "insert_location_keyframe":
        try:
            frame = int(data.get("frame"))
            insert_location_keyframe_at(frame)
        except Exception:
            pass
        return True

    if msg_type == "delete_location_keyframe":
        try:
            frame = int(data.get("frame"))
            delete_location_keyframe_at(frame)
        except Exception:
            pass
        return True

    return False
