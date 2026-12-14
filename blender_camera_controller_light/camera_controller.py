###############################################################################
# Camera Controller - Camera Controller Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import bpy
import mathutils
import math
import threading
import time
from .utils import debug_print, smooth_exponential_curve, push_undo, send_udp_json
from .smooth_filter import SmoothQuaternionFilter, SmoothWalkFilter, SmoothVerticalFilter, SmoothWorldTrackingFilter
from .camera_utils import get_camera_leveler_state_from_basis
from . import playback_audio
from .recording_telemetry import (
    sample_custom_playback_telemetry,
    start_recording_telemetry,
    stop_recording_telemetry,
)

# Constants
MIN_DELTA = 1e-4
SMOOTH_FACTOR = 0.5
MOVEMENT_SMOOTH_FACTOR = 0.05
PREVIEW_MOTION_REFERENCE_FPS = 60.0
ZOOM_GAUSSIAN_FACTOR = 0.5
ZOOM_INERTIA_FRAME_INTERVAL_SECONDS = 1.0 / PREVIEW_MOTION_REFERENCE_FPS
# Time constant of the live zoom glide. Measured against the live rotation
# channel, which trails the phone by ~33 ms at 60 Hz: 0.07 put zoom at ~69 ms and
# left it creeping for ~317 ms after the finger lifted, while 0.035 lands at
# ~35 ms with a ~134 ms tail and still absorbs lost packets (a 0.015 response
# turns one dropped packet into a visible step).
ZOOM_INERTIA_RESPONSE_SECONDS = 0.035
ZOOM_INERTIA_SNAP_THRESHOLD = 0.01
CUSTOM_PLAYBACK_MIN_TIMER_INTERVAL_SECONDS = 0.001
CUSTOM_PLAYBACK_FALLBACK_TIMER_INTERVAL_SECONDS = 0.01

# Zoom system constants - New range from -100 to 100 with 0 as default
ZOOM_MIN = -100.0  # -100 zoom (widest angle)
ZOOM_MAX = 100.0   # 100 zoom (closest)
ZOOM_DEFAULT = 0.0 # 0 zoom (default)

# Physical focal-length endpoints. Their FOV is derived from the active sensor.
ZOOM_WIDE_FOCAL_LENGTH_MM = 3.0
ZOOM_TELE_FOCAL_LENGTH_MM = 900.0
DEFAULT_SENSOR_WIDTH_MM = 36.0
DEFAULT_BASELINE_FOCAL_LENGTH_MM = 50.0

def focal_length_to_fov_degrees(focal_length_mm, sensor_width_mm):
    focal_length = max(0.001, float(focal_length_mm))
    sensor_width = max(0.001, float(sensor_width_mm))
    return math.degrees(2 * math.atan(sensor_width / (2 * focal_length)))

def fov_degrees_to_focal_length(fov_degrees, sensor_width_mm):
    sensor_width = max(0.001, float(sensor_width_mm))
    fov_radians = math.radians(float(fov_degrees))
    return sensor_width / (2 * math.tan(fov_radians / 2))

def get_session_baseline_fov():
    global session_baseline_fov_degrees, is_session_zoom_captured
    if is_session_zoom_captured:
        return session_baseline_fov_degrees
    return focal_length_to_fov_degrees(
        DEFAULT_BASELINE_FOCAL_LENGTH_MM,
        DEFAULT_SENSOR_WIDTH_MM,
    )

def get_session_sensor_width_mm():
    global session_sensor_width_mm, is_session_zoom_captured
    return session_sensor_width_mm if is_session_zoom_captured else DEFAULT_SENSOR_WIDTH_MM

def get_zoom_endpoint_fovs():
    sensor_width = get_session_sensor_width_mm()
    return (
        focal_length_to_fov_degrees(ZOOM_WIDE_FOCAL_LENGTH_MM, sensor_width),
        focal_length_to_fov_degrees(ZOOM_TELE_FOCAL_LENGTH_MM, sensor_width),
    )

def calculate_fov_for_zoom_factor(zoom_factor, use_baseline=True):
    """Calculate FOV for a given zoom factor using dynamic session baseline mapping"""
    center_fov = get_session_baseline_fov() if use_baseline else focal_length_to_fov_degrees(
        DEFAULT_BASELINE_FOCAL_LENGTH_MM,
        DEFAULT_SENSOR_WIDTH_MM,
    )
    wide_fov, tele_fov = get_zoom_endpoint_fovs()
    
    # Clamp zoom factor to valid range
    zoom_factor = max(ZOOM_MIN, min(ZOOM_MAX, zoom_factor))
    
    if zoom_factor <= ZOOM_MIN:
        return wide_fov
    elif zoom_factor >= ZOOM_MAX:
        return tele_fov
    elif abs(zoom_factor - ZOOM_DEFAULT) < 0.001:
        return center_fov
    
    # Interpolation around the dynamic baseline FOV
    if zoom_factor < ZOOM_DEFAULT:
        # Between -100 and 0
        t = (zoom_factor - ZOOM_MIN) / (ZOOM_DEFAULT - ZOOM_MIN)
        return wide_fov - (wide_fov - center_fov) * t
    else:
        # Between 0 and 100
        t = (zoom_factor - ZOOM_DEFAULT) / (ZOOM_MAX - ZOOM_DEFAULT)
        return center_fov - (center_fov - tele_fov) * t

def calculate_zoom_factor_for_fov(fov, use_baseline=True):
    """Calculate zoom factor for a given FOV using dynamic session baseline mapping"""
    center_fov = get_session_baseline_fov() if use_baseline else focal_length_to_fov_degrees(
        DEFAULT_BASELINE_FOCAL_LENGTH_MM,
        DEFAULT_SENSOR_WIDTH_MM,
    )
    wide_fov, tele_fov = get_zoom_endpoint_fovs()
    
    # Clamp FOV to valid range
    fov = max(tele_fov, min(wide_fov, fov))
    
    if fov >= wide_fov:
        return ZOOM_MIN
    elif fov <= tele_fov:
        return ZOOM_MAX
    elif abs(fov - center_fov) < 0.001:
        return ZOOM_DEFAULT
    
    if fov > center_fov:
        # Between the wide endpoint and the center FOV
        t = (wide_fov - fov) / (wide_fov - center_fov)
        return ZOOM_MIN + t * (ZOOM_DEFAULT - ZOOM_MIN)
    else:
        # Between the center FOV and the tele endpoint
        t = (center_fov - fov) / (center_fov - tele_fov)
        return ZOOM_DEFAULT + t * (ZOOM_MAX - ZOOM_DEFAULT)


# Camera state variables
initial_euler_rotation = None
initial_position = None
recording = False
rotation_active = False
walk_enabled = False
world_tracking_enabled = False

# Zoom system variables
initial_zoom_value = None  # Stores the initial zoom value when movement starts
session_baseline_fov_degrees = focal_length_to_fov_degrees(
    DEFAULT_BASELINE_FOCAL_LENGTH_MM,
    DEFAULT_SENSOR_WIDTH_MM,
)
session_baseline_focal_length_mm = DEFAULT_BASELINE_FOCAL_LENGTH_MM
session_sensor_width_mm = DEFAULT_SENSOR_WIDTH_MM
is_session_zoom_captured = False    # Whether the baseline was captured
pending_zoom_factor = None
smoothed_zoom_factor = None
last_zoom_inertia_update_time = None

# Live input buffers.
# gesture_rotation_delta_buffer stores local gesture deltas using the validated
# mapping: 1-finger vertical drag -> pitch, 1-finger horizontal drag -> yaw,
# 2-finger twist -> roll. Do not change this semantic order unless both the app
# and the addon are updated together.
gesture_rotation_delta_buffer = []  # Stores local gesture deltas (pitch, roll, yaw)
gesture_pitch_accum = 0.0
gesture_roll_accum = 0.0
gesture_yaw_accum = 0.0
gesture_initial_quaternion_rotation = None
gesture_walk_buffer = []      # Stores gesture-only horizontal/forward translation
gesture_vertical_buffer = []  # Stores gesture-only vertical translation

# Smooth Filter instances for smooth input processing
rotation_quaternion_filter = None
walk_filter = None
vertical_filter = None
world_tracking_filter = None
gesture_walk_filter = None
gesture_vertical_filter = None
smooth_filter_parameters = None

# Latest outputs applied
current_received_rotation = None
current_received_position = None
last_world_tracking_position = None
last_world_tracking_rotation = None
camera_initial_rotation_matrix = None
world_tracking_frame_mode = "legacy_relative_v0"
ground_locked_position_baseline = None
ground_locked_rotation_baseline = None
ground_locked_basis_right = None
ground_locked_basis_up = None
ground_locked_basis_back = None
ground_locked_orientation_basis = None
ground_locked_scale_anchor_position = None
ground_locked_scale_anchor_delta = None
ground_locked_last_scale_factor = 1.0
pending_world_tracking_update = None
pending_world_tracking_sequence = 0
last_applied_world_tracking_sequence = 0
active_world_tracking_update = None
world_tracking_manual_translation_offset = mathutils.Vector((0.0, 0.0, 0.0))
rotation_sensor_axis_profile = {
    'mapping': ('X', 'Y', 'Z'),
    'invert': (False, False, False),
}
rotation_sensor_landscape_orientation = 90

# Rotation baselines are captured from the active camera so incoming device data
# can be applied relative to the camera state at session start, not as absolute
# world-space rotations.
initial_rotation_mode = None
initial_euler_rotation = None
initial_quaternion_rotation = None

# Last known camera state for consistent keyframes
last_keyframe_rotation = None
last_keyframe_location = None
last_keyframe_frame = None

# Buffer to store bake data (frame, rotation, location, zoom)
bake_data = []
bake_index = 0  # Current index for baking process

# Note: baking_in_progress and baking_progress are defined in the main module

# Custom Playback variables
custom_playback_active = False
custom_playback_last_time = 0
custom_playback_frame = None

# Add new state management variables after the existing globals
recording_mode_buffers = {
    'camera_motion': [],
    'world_tracking': []
}

# Add recording-specific state
recording_last_update_time = 0
recording_data_lock = False
pending_camera_motion_frame = None
pending_camera_motion_sequence = 0
last_applied_camera_motion_sequence = 0
last_applied_recording_camera_motion_sequence = 0
last_consumed_world_tracking_camera_motion_sequence = 0
last_consumed_recording_world_tracking_camera_motion_sequence = 0

# Zoom tracking during recording
zoom_changed_during_recording = False

# Transform-channel snapshot and temporary FCurve state for the active take.
recording_start_frame = None
recording_end_frame = None
recording_capture_location = True
recording_capture_rotation = True
recording_fcurve_mute_states = []
recording_preparation_state = None
recording_boundary_location = None
recording_boundary_rotation = None
recording_boundary_lens = None
recording_continuity_source_location = None
recording_continuity_source_rotation = None
recording_continuity_rotation_offset = None
recording_continuity_location_rotation_offset = None
recording_continuity_last_rotation = None
recording_continuity_source_lens = None

RECORDING_PREP_MAX_REMOVALS_PER_TICK = 256
RECORDING_PREP_TIME_BUDGET_SECONDS = 0.004
RECORDING_PREP_TIMER_INTERVAL_SECONDS = 0.001

# Flags for zoom synchronization
updating_from_camera = False

# Msgbus owner for camera property subscriptions
msgbus_owner = None

def camera_property_changed(*args):
    """Callback for when camera properties change via msgbus"""
    global updating_from_camera
    
    debug_print("Camera property changed via msgbus")
    try:
        # Ignore property changes when server is offline
        from .module_access import get_main_module
        main = get_main_module()
        if not getattr(main, "server_running", False):
            return
        
        scene = bpy.context.scene
        current_camera = scene.camera
        
        if current_camera and not updating_from_camera:
            debug_print("Updating zoom_factor from camera property change")
            updating_from_camera = True
            new_zoom = convert_camera_value_to_zoom_factor(current_camera)
            scene.zoom_factor_light = new_zoom
            updating_from_camera = False
            debug_print(f"Synced zoom_factor from camera: {new_zoom}")
    except Exception as e:
        debug_print(f"Error in camera property change callback: {e}")

def _reset_live_control_state_for_active_camera(scene, camera):
    """Re-anchor all live-control baselines to the newly active camera."""
    global current_received_position, current_received_rotation

    clear_motion_baselines()
    reset_world_tracking_baseline()
    reset_gesture_rotation_state()
    reset_smooth_filters()

    save_rotation_baseline()
    save_position_baseline()
    capture_session_baseline()

    if getattr(scene, "lock_height_light", False):
        scene.locked_height_light = float(camera.location.z)

    current_received_position = camera.location.copy()
    if camera.rotation_mode == 'QUATERNION':
        current_received_rotation = list(camera.rotation_quaternion.copy())
    else:
        current_received_rotation = list(camera.rotation_euler.copy())

def active_camera_changed(*args):
    """Callback for when the active camera changes"""
    global updating_from_camera
    
    debug_print("Active camera changed via msgbus")
    try:
        # Ignore active camera change when server is offline
        from .module_access import get_main_module
        main = get_main_module()
        if not getattr(main, "server_running", False):
            return
        
        scene = bpy.context.scene
        current_camera = scene.camera
        
        if current_camera and not updating_from_camera:
            debug_print("Resetting live control state for active camera change")
            updating_from_camera = True
            try:
                _reset_live_control_state_for_active_camera(scene, current_camera)
            finally:
                updating_from_camera = False
            
            # Re-subscribe to the new camera's properties
            unregister_zoom_handler()
            register_zoom_handler()

            try:
                from .server import send_camera_inventory, send_zoom_sync_state
                send_camera_inventory()
                send_zoom_sync_state()
            except Exception as sync_error:
                debug_print(f"Error syncing active camera state after camera change: {sync_error}")
    except Exception as e:
        debug_print(f"Error in active camera change callback: {e}")

def register_zoom_handler():
    """Register msgbus subscriptions for camera property monitoring"""
    global msgbus_owner
    
    try:
        # Clear any existing subscriptions
        if msgbus_owner:
            bpy.msgbus.clear_by_owner(msgbus_owner)
        
        # Create a new owner object
        msgbus_owner = object()
        
        # Subscribe to active camera changes
        bpy.msgbus.subscribe_rna(
            key=(bpy.types.Scene, "camera"),
            owner=msgbus_owner,
            args=(),
            notify=active_camera_changed,
        )
        debug_print("Subscribed to active camera changes")
        
        # Subscribe to camera lens property changes for all cameras
        bpy.msgbus.subscribe_rna(
            key=(bpy.types.Camera, "lens"),
            owner=msgbus_owner,
            args=(),
            notify=camera_property_changed,
        )
        debug_print("Subscribed to camera lens changes")
        
        # Subscribe to camera angle property changes for all cameras
        bpy.msgbus.subscribe_rna(
            key=(bpy.types.Camera, "angle"),
            owner=msgbus_owner,
            args=(),
            notify=camera_property_changed,
        )
        debug_print("Subscribed to camera angle changes")
        
        # Subscribe to camera lens_unit property changes for all cameras
        bpy.msgbus.subscribe_rna(
            key=(bpy.types.Camera, "lens_unit"),
            owner=msgbus_owner,
            args=(),
            notify=camera_property_changed,
        )
        debug_print("Subscribed to camera lens_unit changes")
        
    except Exception as e:
        debug_print(f"Error registering zoom handler: {e}")

def unregister_zoom_handler():
    """Unregister msgbus subscriptions for camera property monitoring"""
    global msgbus_owner
    
    try:
        if msgbus_owner:
            bpy.msgbus.clear_by_owner(msgbus_owner)
            debug_print("Cleared camera property subscriptions")
            msgbus_owner = None
    except Exception as e:
        debug_print(f"Error unregistering zoom handler: {e}")

# Import centralized module access
from .module_access import get_main_module

def convert_zoom_factor_to_camera_value(zoom_factor, camera):
    """
    Convert zoom factor (-100 to 100) to the appropriate camera value based on lens_unit.
    
    Args:
        zoom_factor (float): Zoom factor from -100 to 100
        camera: Blender camera object
        
    Returns:
        float: The appropriate camera value (focal_length or field_of_view)
    """
    if not camera or not camera.data:
        return None
    
    camera_data = camera.data
    
    # Get the current lens unit
    lens_unit = camera_data.lens_unit
    
    if lens_unit == 'MILLIMETERS':
        # For millimeters mode, we use the accurate FOV calculation and then convert to focal length
        # This ensures we get the same accuracy as FOV mode while maintaining millimeters display
        
        # Step 1: Calculate the accurate FOV for this zoom factor
        target_fov_degrees = calculate_fov_for_zoom_factor(zoom_factor)
        
        # Step 2: Convert FOV to focal length using Blender's sensor size
        # Blender's formula: focal_length = sensor_width / (2 * tan(fov_radians / 2))
        # Default sensor width is 36mm (full frame)
        sensor_width = getattr(camera_data, 'sensor_width', DEFAULT_SENSOR_WIDTH_MM)
        target_fov_radians = math.radians(target_fov_degrees)
        
        # Calculate focal length from FOV
        focal_length = sensor_width / (2 * math.tan(target_fov_radians / 2))
        
        # Ensure focal length is within Blender's valid range
        focal_length = max(1.0, min(5000.0, focal_length))
        
        debug_print(f"Zoom {zoom_factor:.1f} -> FOV {target_fov_degrees:.3f}° -> Focal Length {focal_length:.2f}mm")
        
        return focal_length
        
    elif lens_unit == 'FOV':
        # Convert zoom factor directly to FOV using the accurate calculation
        field_of_view = calculate_fov_for_zoom_factor(zoom_factor)
        
        return field_of_view
    
    else:
        debug_print(f"Unknown lens unit: {lens_unit}")
        return None

def convert_camera_value_to_zoom_factor(camera):
    """
    Convert current camera value to zoom factor (-100 to 100).
    
    Args:
        camera: Blender camera object
        
    Returns:
        float: Zoom factor from -100 to 100
    """
    if not camera or not camera.data:
        return ZOOM_DEFAULT
    
    camera_data = camera.data
    lens_unit = camera_data.lens_unit
    
    if lens_unit == 'MILLIMETERS':
        # For millimeters mode, convert focal length to FOV first, then to zoom factor
        # This ensures we get the same accuracy as FOV mode
        
        focal_length = camera_data.lens
        
        # Step 1: Convert focal length to FOV using Blender's sensor size
        # Blender's formula: fov_radians = 2 * atan(sensor_width / (2 * focal_length))
        sensor_width = getattr(camera_data, 'sensor_width', DEFAULT_SENSOR_WIDTH_MM)
        fov_radians = 2 * math.atan(sensor_width / (2 * focal_length))
        fov_degrees = math.degrees(fov_radians)
        
        # Step 2: Convert FOV to zoom factor using the accurate calculation
        zoom_factor = calculate_zoom_factor_for_fov(fov_degrees)
        
        debug_print(f"Focal Length {focal_length:.2f}mm -> FOV {fov_degrees:.3f}° -> Zoom {zoom_factor:.1f}")
        
    elif lens_unit == 'FOV':
        # Convert field of view from radians to degrees, then to zoom factor
        field_of_view_radians = camera_data.angle
        field_of_view_degrees = math.degrees(field_of_view_radians)
        zoom_factor = calculate_zoom_factor_for_fov(field_of_view_degrees)
        
    else:
        debug_print(f"Unknown lens unit: {lens_unit}")
        return ZOOM_DEFAULT
    
    # Clamp to valid range
    zoom_factor = max(ZOOM_MIN, min(ZOOM_MAX, zoom_factor))
    
    return zoom_factor

def apply_zoom_to_camera(camera, zoom_factor):
    """
    Apply zoom factor to camera, respecting the current lens_unit.
    
    Args:
        camera: Blender camera object
        zoom_factor (float): Zoom factor from -100 to 100
        
    Returns:
        bool: True if successful, False otherwise
    """
    if not camera or not camera.data:
        return False
    
    # Convert zoom factor to appropriate camera value
    camera_value = convert_zoom_factor_to_camera_value(zoom_factor, camera)
    if camera_value is None:
        return False
    
    camera_data = camera.data
    lens_unit = camera_data.lens_unit
    
    try:
        if lens_unit == 'MILLIMETERS':
            camera_data.lens = camera_value
        elif lens_unit == 'FOV':
            # Convert FOV from degrees to radians for Blender
            camera_data.angle = math.radians(camera_value)
        
        debug_print(f"Applied zoom {zoom_factor:.2f}x to camera ({lens_unit}: {camera_value:.2f})")
        return True
        
    except Exception as e:
        debug_print(f"Error applying zoom to camera: {e}")
        return False

def calculate_zoom_inertia_step(current, target, delta_seconds, response_seconds=ZOOM_INERTIA_RESPONSE_SECONDS):
    """Move a zoom factor toward its latest target with frame-rate-independent inertia."""
    safe_delta = max(0.0, float(delta_seconds))
    safe_response = max(1e-4, float(response_seconds))
    blend = 1.0 - math.exp(-safe_delta / safe_response)
    return float(current) + (float(target) - float(current)) * blend

def reset_zoom_inertia_state():
    """Clear pending live zoom state when the server or camera timers stop."""
    global pending_zoom_factor, smoothed_zoom_factor, last_zoom_inertia_update_time
    pending_zoom_factor = None
    smoothed_zoom_factor = None
    last_zoom_inertia_update_time = None

def apply_pending_zoom_step():
    """Advance the live zoom one step, in the same phase as location/rotation.

    Zoom used to ride its own ad-hoc timer that unregistered itself on every
    convergence and was re-registered by the next packet, costing a
    register + first_interval double hop (~33 ms) dozens of times per drag while
    location and rotation kept a steady tick. All three live channels now advance
    from the shared camera update, so they share one cadence and one phase in
    every mode: 60 Hz live, and the animation frame boundary while recording or
    playing back.

    Returns True when a step was applied.
    """
    global pending_zoom_factor, smoothed_zoom_factor, last_zoom_inertia_update_time

    if pending_zoom_factor is None:
        return False

    try:
        main = get_main_module()
        if not getattr(main, "server_running", False):
            reset_zoom_inertia_state()
            return False

        scene = getattr(bpy.context, "scene", None)
        target = pending_zoom_factor
        if scene is None or target is None:
            return False

        now = time.monotonic()
        current = float(scene.zoom_factor_light) if smoothed_zoom_factor is None else smoothed_zoom_factor
        delta_seconds = (
            ZOOM_INERTIA_FRAME_INTERVAL_SECONDS
            if last_zoom_inertia_update_time is None
            else max(0.0, now - last_zoom_inertia_update_time)
        )
        last_zoom_inertia_update_time = now

        next_factor = calculate_zoom_inertia_step(current, target, delta_seconds)
        if abs(target - next_factor) <= ZOOM_INERTIA_SNAP_THRESHOLD:
            next_factor = target
            pending_zoom_factor = None
            last_zoom_inertia_update_time = None

        smoothed_zoom_factor = next_factor
        main.updating_from_udp = True
        try:
            scene.zoom_factor_light = next_factor
        finally:
            main.updating_from_udp = False
        return True
    except Exception as e:
        try:
            get_main_module().updating_from_udp = False
        except Exception:
            pass
        reset_zoom_inertia_state()
        debug_print(f"Error applying buffered zoom factor: {e}")
        return False

def queue_zoom_factor(zoom_factor):
    """Replace the live zoom target without queueing stale UDP samples.

    Only the target is stored here; ``apply_pending_zoom_step`` consumes it from
    the shared camera update tick.
    """
    global pending_zoom_factor, smoothed_zoom_factor, last_zoom_inertia_update_time

    target = max(ZOOM_MIN, min(ZOOM_MAX, float(zoom_factor)))
    if pending_zoom_factor is None:
        # Starting a fresh glide: anchor it to whatever the scene shows now.
        scene = getattr(bpy.context, "scene", None)
        smoothed_zoom_factor = float(scene.zoom_factor_light) if scene is not None else target
        last_zoom_inertia_update_time = None
    pending_zoom_factor = target

def save_zoom_baseline():
    """
    Save the current camera zoom as baseline when movement starts.
    This is called when ROTATION_ENABLE, WORLD_TRACKING_ENABLE, or WALK_ENABLE is received.
    """
    global initial_zoom_value
    
    try:
        scene = bpy.context.scene
        camera = scene.camera
        
        if not camera:
            debug_print("No active camera found for zoom baseline")
            return
        
        # Convert current camera value to zoom factor
        initial_zoom_value = convert_camera_value_to_zoom_factor(camera)
        
        debug_print(f"Zoom baseline saved: {initial_zoom_value:.2f}x")
        
    except Exception as e:
        debug_print(f"Error saving zoom baseline: {e}")

def capture_session_baseline():
    """
    Capture the current actual physical camera FOV to establish a mathematical '0.0' center baseline for the slider.
    """
    global session_baseline_fov_degrees, session_baseline_focal_length_mm
    global session_sensor_width_mm, is_session_zoom_captured
    try:
        scene = bpy.context.scene
        camera = scene.camera
        if not camera or not camera.data: return
        
        camera_data = camera.data
        if camera_data.lens_unit == 'MILLIMETERS':
            focal_length = camera_data.lens
            sensor_width = getattr(camera_data, 'sensor_width', DEFAULT_SENSOR_WIDTH_MM)
            fov_radians = 2 * math.atan(sensor_width / (2 * focal_length))
            fov_degrees = math.degrees(fov_radians)
        elif camera_data.lens_unit == 'FOV':
            fov_degrees = math.degrees(camera_data.angle)
            sensor_width = getattr(camera_data, 'sensor_width', DEFAULT_SENSOR_WIDTH_MM)
            focal_length = fov_degrees_to_focal_length(fov_degrees, sensor_width)
        else:
            return
            
        session_baseline_fov_degrees = fov_degrees
        session_baseline_focal_length_mm = float(focal_length)
        session_sensor_width_mm = float(sensor_width)
        is_session_zoom_captured = True
        
        # Soft reset the UI factor slider to 0.0 so we sit flawlessly center on the baseline
        # without broadcasting UDP or bouncing camera math
        from . import utils
        main_mod = utils.get_main_module()
        main_mod.updating_from_udp = True
        try:
            scene.zoom_factor_light = 0.0
        finally:
            main_mod.updating_from_udp = False
            
        debug_print(
            "Session zoom baseline captured: "
            f"{session_baseline_focal_length_mm:.2f}mm, "
            f"{session_baseline_fov_degrees:.3f} degrees, "
            f"sensor {session_sensor_width_mm:.2f}mm"
        )
    except Exception as e:
        debug_print(f"Error capturing session FOV baseline: {e}")

def get_zoom_sync_payload(camera=None, zoom_factor=None):
    """Return the authoritative zoom mapping used by the active client session."""
    scene = bpy.context.scene
    resolved_camera = camera or getattr(scene, "camera", None)
    factor = float(
        getattr(scene, "zoom_factor_light", ZOOM_DEFAULT)
        if zoom_factor is None
        else zoom_factor
    )
    payload = {"factor": max(ZOOM_MIN, min(ZOOM_MAX, factor))}
    if not resolved_camera or not resolved_camera.data:
        return payload

    camera_data = resolved_camera.data
    sensor_width = float(getattr(camera_data, "sensor_width", get_session_sensor_width_mm()))
    actual_focal_length = float(camera_data.lens)
    baseline_focal_length = (
        float(session_baseline_focal_length_mm)
        if is_session_zoom_captured
        else actual_focal_length
    )
    payload.update({
        "focal_length_mm": actual_focal_length,
        "baseline_focal_length_mm": baseline_focal_length,
        "sensor_width_mm": sensor_width,
        "min_focal_length_mm": ZOOM_WIDE_FOCAL_LENGTH_MM,
        "max_focal_length_mm": ZOOM_TELE_FOCAL_LENGTH_MM,
    })
    return payload

def is_zoom_dirty():
    """
    Check if the current slider differs from 0.0.
    Since 0.0 is cleanly mapped to the baseline FOV, we can simply check the slider.
    """
    global is_session_zoom_captured
    if not is_session_zoom_captured:
        return False
        
    try:
        scene = bpy.context.scene
        return abs(scene.zoom_factor_light) > 0.01
    except Exception:
        return False

def reset_zoom_to_session_baseline():
    """
    Reset camera zoom to the saved session baseline simply by sliding to 0.0.
    """
    try:
        scene = bpy.context.scene
        scene.zoom_factor_light = 0.0
        debug_print(f"Zoom reset cleanly to 0.0 which maps to baseline")
    except Exception as e:
        debug_print(f"Error resetting to baseline: {e}")


def safe_deselect_all_objects():
    """Safely deselect all objects with proper context validation - uses direct API instead of operators"""
    try:
        if not bpy.context or not bpy.context.view_layer or not bpy.context.view_layer.objects:
            debug_print("Invalid context in safe_deselect_all_objects")
            return False

        # Use direct API calls instead of operators to avoid undo system issues
        objects_deselected = 0
        for obj in bpy.context.view_layer.objects:
            if obj.select_get():
                obj.select_set(False)
                objects_deselected += 1

        debug_print(f"Deselected {objects_deselected} objects using direct API")
        return True
        
    except Exception as e:
        debug_print(f"Error in safe_deselect_all_objects: {e}")
        return False

def safe_select_and_activate_camera(camera):
    """Safely select and activate a camera object"""
    try:
        if not camera or not camera.name:
            return False
            
        # Verify camera still exists
        if camera.name not in bpy.data.objects:
            return False
            
        camera.select_set(True)
        if bpy.context.view_layer:
            bpy.context.view_layer.objects.active = camera
        return True
    except Exception as e:
        debug_print(f"Error in safe_select_and_activate_camera: {e}")
        return False

def initialize_smooth_filters():
    """Initialize Smooth filters with current scene parameters."""
    global rotation_quaternion_filter, walk_filter, vertical_filter, world_tracking_filter
    global gesture_walk_filter, gesture_vertical_filter
    global smooth_filter_parameters
    
    scene = bpy.context.scene
    
    # Get filter parameters from scene properties
    min_cutoff = getattr(scene, 'smooth_min_cutoff_light', 1.0)
    beta = getattr(scene, 'smooth_beta_light', 0.007)
    
    # Initialize all filters
    rotation_quaternion_filter = SmoothQuaternionFilter(min_cutoff, beta)
    walk_filter = SmoothWalkFilter(min_cutoff, beta)
    vertical_filter = SmoothVerticalFilter(min_cutoff, beta)
    world_tracking_filter = SmoothWorldTrackingFilter(min_cutoff, beta)
    gesture_walk_filter = SmoothWalkFilter(min_cutoff, beta)
    gesture_vertical_filter = SmoothVerticalFilter(min_cutoff, beta)
    smooth_filter_parameters = (float(min_cutoff), float(beta))
    
    debug_print(f"Smooth filters initialized with min_cutoff={min_cutoff}, beta={beta}")

def update_smooth_filters():
    """Update Smooth filter parameters from scene properties."""
    global rotation_quaternion_filter, walk_filter, vertical_filter, world_tracking_filter
    global gesture_walk_filter, gesture_vertical_filter
    global smooth_filter_parameters
    
    scene = bpy.context.scene
    
    # Get updated filter parameters from scene properties
    min_cutoff = getattr(scene, 'smooth_min_cutoff_light', 1.0)
    beta = getattr(scene, 'smooth_beta_light', 0.007)
    
    filters = (
        rotation_quaternion_filter,
        walk_filter,
        vertical_filter,
        world_tracking_filter,
        gesture_walk_filter,
        gesture_vertical_filter,
    )
    parameters = (float(min_cutoff), float(beta))

    # Recreate an incomplete filter set and avoid rewriting unchanged parameters
    # on every live motion sample.
    if any(filter_instance is None for filter_instance in filters):
        initialize_smooth_filters()
        return
    if smooth_filter_parameters == parameters:
        return

    for filter_instance in filters:
        filter_instance.update_parameters(min_cutoff, beta)
    smooth_filter_parameters = parameters
    debug_print(f"Smooth filters updated with min_cutoff={min_cutoff}, beta={beta}")

def reset_smooth_filters():
    """Reset Smooth filters state."""
    global rotation_quaternion_filter, walk_filter, vertical_filter, world_tracking_filter
    
    if rotation_quaternion_filter:
        rotation_quaternion_filter.reset()
    if walk_filter:
        walk_filter.reset()
    if vertical_filter:
        vertical_filter.reset()
    if world_tracking_filter:
        world_tracking_filter.reset()
    
    debug_print("Smooth filters reset")

def get_filtered_rotation_sensor_quaternion(quat_data, smooth_enabled):
    """Return the latest sensor-mode quaternion, optionally filtered."""
    global rotation_quaternion_filter

    received_quat = mathutils.Quaternion(quat_data)
    if received_quat.magnitude < 0.9 or received_quat.magnitude > 1.1:
        received_quat.normalize()

    if not smooth_enabled:
        return received_quat

    if rotation_quaternion_filter is None:
        initialize_smooth_filters()
    else:
        update_smooth_filters()

    if rotation_quaternion_filter:
        filtered_quat = rotation_quaternion_filter.filter(
            (received_quat.w, received_quat.x, received_quat.y, received_quat.z)
        )
        if filtered_quat.magnitude < 0.9 or filtered_quat.magnitude > 1.1:
            filtered_quat.normalize()
        return filtered_quat

    return received_quat

def set_rotation_sensor_axis_profile(raw_profile):
    """Store the latest rotation axis profile coming from the Android app."""
    global rotation_sensor_axis_profile

    default_profile = {
        'mapping': ('X', 'Y', 'Z'),
        'invert': (False, False, False),
    }

    if not raw_profile or not isinstance(raw_profile, str):
        rotation_sensor_axis_profile = default_profile
        return

    try:
        mapping_raw, invert_raw = raw_profile.split("|", 1)
        mapping = tuple(axis.strip().upper() for axis in mapping_raw.split(","))
        invert = tuple(flag.strip() == "1" for flag in invert_raw.split(","))
        if len(mapping) != 3 or len(invert) != 3:
            rotation_sensor_axis_profile = default_profile
            return
        if any(axis not in ("X", "Y", "Z") for axis in mapping):
            rotation_sensor_axis_profile = default_profile
            return
        rotation_sensor_axis_profile = {
            'mapping': mapping,
            'invert': invert,
        }
    except Exception:
        rotation_sensor_axis_profile = default_profile

def set_rotation_sensor_landscape_orientation(raw_orientation):
    """Store the current landscape side reported by the Android app."""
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
    """Return the fixed basis that maps Android sensor axes into camera-local axes."""
    if rotation_sensor_landscape_orientation == 270:
        return mathutils.Quaternion((0.0, 0.0, 1.0), math.radians(90.0))
    return mathutils.Quaternion((0.0, 0.0, 1.0), math.radians(-90.0))

def get_rotation_sensor_axis_profile_matrix():
    """Build the orthogonal basis transform for the current AxisManager profile."""
    axis_vectors = {
        'X': mathutils.Vector((1.0, 0.0, 0.0)),
        'Y': mathutils.Vector((0.0, 1.0, 0.0)),
        'Z': mathutils.Vector((0.0, 0.0, 1.0)),
    }

    rows = []
    for mapping, inverted in zip(
        rotation_sensor_axis_profile['mapping'],
        rotation_sensor_axis_profile['invert']
    ):
        axis_vector = axis_vectors.get(mapping, axis_vectors['X']).copy()
        if inverted:
            axis_vector.negate()
        rows.append((axis_vector.x, axis_vector.y, axis_vector.z))

    return mathutils.Matrix(rows)

def remap_rotation_sensor_quaternion(received_quat):
    """Convert raw SensorManager quaternion into Blender-local camera rotation.

    The app sends a quaternion relative to the first phone pose in raw Android
    sensor axes. We first rotate that local frame into the active landscape
    camera frame, then apply the user AxisManager profile as an orthogonal basis
    transform so the quaternion remains continuous even beyond 180 degrees.
    """
    basis_quat = get_rotation_sensor_basis_quaternion()
    camera_local_quat = basis_quat @ received_quat @ basis_quat.inverted()
    profile_matrix = get_rotation_sensor_axis_profile_matrix()
    remapped_matrix = profile_matrix @ camera_local_quat.to_matrix() @ profile_matrix.inverted()
    remapped_quat = remapped_matrix.to_quaternion()
    remapped_quat.normalize()
    return remapped_quat

def build_sensor_rotation_target_quaternion(received_quat):
    """Compose the sensor-relative quaternion on top of the session baseline."""
    global initial_quaternion_rotation

    if initial_quaternion_rotation is None:
        save_rotation_baseline()


    if initial_quaternion_rotation is None:
        return None

    remapped_quat = remap_rotation_sensor_quaternion(received_quat)
    target_quat = initial_quaternion_rotation.copy() @ remapped_quat
    main = get_main_module()
    if getattr(main, "gesture_active", False) and has_gesture_rotation_offset():
        target_quat = compose_gesture_rotation(target_quat)
    target_quat.normalize()
    return target_quat

def apply_target_rotation_quaternion(camera, target_quat):
    """Apply a target quaternion while preserving the camera's chosen rotation mode."""
    global current_received_rotation

    target_quat = lock_quaternion_to_horizon(camera, target_quat)
    original_rotation_mode = camera.rotation_mode

    if original_rotation_mode == 'QUATERNION':
        current_quat = camera.rotation_quaternion.copy()
    else:
        current_quat = camera.rotation_euler.to_quaternion()
    if current_quat.dot(target_quat) < 0:
        target_quat = target_quat.copy()
        target_quat.negate()

    final_quat = current_quat.slerp(target_quat, SMOOTH_FACTOR)
    if original_rotation_mode == 'QUATERNION':
        camera.rotation_quaternion = final_quat
        current_received_rotation = list(final_quat)
    else:
        euler_compat = camera.rotation_euler.copy()
        final_euler = final_quat.to_euler(original_rotation_mode, euler_compat)
        camera.rotation_euler = final_euler
        current_received_rotation = [final_euler[0], final_euler[1], final_euler[2]]
    return final_quat

def apply_world_tracking_rotation_quaternion(camera, target_quat):
    """Apply an ARCore rotation without adding record-only phase delay."""
    global current_received_rotation

    original_rotation_mode = camera.rotation_mode
    if original_rotation_mode == 'QUATERNION':
        current_quat = camera.rotation_quaternion.copy()
        if current_quat.dot(target_quat) < 0.0:
            target_quat = target_quat.copy()
            target_quat.negate()
        camera.rotation_quaternion = target_quat
        current_received_rotation = list(target_quat)
    else:
        euler_compat = camera.rotation_euler.copy()
        final_euler = target_quat.to_euler(original_rotation_mode, euler_compat)
        camera.rotation_euler = final_euler
        current_received_rotation = [final_euler[0], final_euler[1], final_euler[2]]
    return target_quat

def save_rotation_baseline(factor_out_gesture=True):
    """Save the current camera rotation as the baseline, respecting the camera's rotation mode."""
    global initial_euler_rotation, initial_quaternion_rotation, initial_rotation_mode
    
    # Safely get scene and camera by name instead of direct reference
    try:
        scene = bpy.context.scene
        if not scene:
            debug_print("No active scene found.")
            return None
            
        camera = scene.camera
        if not camera or not camera.name:
            debug_print("No active camera found to save baseline.")
            return None
            
        # Verify camera still exists in the scene
        camera_name = camera.name
        if camera_name not in bpy.data.objects:
            debug_print(f"Camera '{camera_name}' no longer exists in scene.")
            return None
            
        # Get fresh camera reference by name to avoid stale references
        camera = bpy.data.objects[camera_name]
        
        # Save the current rotation mode
        initial_rotation_mode = camera.rotation_mode
        
        if camera.rotation_mode == 'QUATERNION':
            C = camera.rotation_quaternion.copy()
        else:
            C = camera.rotation_euler.to_quaternion()

        # Factor out the active gesture rotation from the baseline to prevent double-applying/jumps
        main = get_main_module()
        if factor_out_gesture and main and getattr(main, "gesture_active", False) and has_gesture_rotation_offset():
            world_up = mathutils.Vector((0.0, 0.0, 1.0))
            yaw_global_quat = mathutils.Quaternion(world_up, gesture_yaw_accum)
            pitch_local_quat = mathutils.Quaternion(mathutils.Vector((1.0, 0.0, 0.0)), gesture_pitch_accum)
            roll_local_quat = mathutils.Quaternion(mathutils.Vector((0.0, 0.0, 1.0)), gesture_roll_accum)
            
            yaw_inv = yaw_global_quat.inverted()
            pitch_inv = pitch_local_quat.inverted()
            roll_inv = roll_local_quat.inverted()
            
            # C = yaw_global @ B @ pitch_local @ roll_local
            # => B = yaw_global.inverted() @ C @ roll_local.inverted() @ pitch_local.inverted()
            B = yaw_inv @ C @ roll_inv @ pitch_inv
            B.normalize()
            initial_quaternion_rotation = B
            debug_print(f"Rotation baseline captured with gesture factored out: {initial_quaternion_rotation}")
        else:
            initial_quaternion_rotation = C.copy()
            debug_print(f"Rotation baseline captured: {initial_quaternion_rotation}")

        initial_euler_rotation = initial_quaternion_rotation.to_euler('XYZ')
    except Exception as e:
        debug_print(f"Error saving rotation baseline: {e}")
        return None
    return None

def save_position_baseline():
    """Save the current camera location as the session baseline."""
    global initial_position
    
    # Safely get scene and camera by name instead of direct reference
    try:
        scene = bpy.context.scene
        if not scene:
            debug_print("No active scene found.")
            return None
            
        camera = scene.camera
        if not camera or not camera.name:
            debug_print("No active camera found to save position baseline.")
            return None
            
        # Verify camera still exists in the scene
        camera_name = camera.name
        if camera_name not in bpy.data.objects:
            debug_print(f"Camera '{camera_name}' no longer exists in scene.")
            return None
            
        # Get fresh camera reference by name to avoid stale references
        camera = bpy.data.objects[camera_name]
        
        initial_position = camera.location.copy()
        debug_print("Position baseline captured:", initial_position)
    except Exception as e:
        debug_print(f"Error saving position baseline: {e}")
        return None
    return None

def save_gesture_rotation_baseline():
    """Capture the current camera orientation for local gesture rotation only.

    Gesture rotation is intentionally independent from the sensor/world-tracking
    baseline. One-finger drag controls pitch/yaw in screen space while two-finger
    twist controls roll, and all of that is accumulated relative to the camera
    orientation that was active when gesture mode started.
    """
    global gesture_initial_quaternion_rotation

    try:
        scene = bpy.context.scene
        if not scene:
            debug_print("No active scene found for gesture baseline.")
            return None

        camera = scene.camera
        if not camera or not camera.name:
            debug_print("No active camera found to save gesture baseline.")
            return None

        camera_name = camera.name
        if camera_name not in bpy.data.objects:
            debug_print(f"Camera '{camera_name}' no longer exists in scene.")
            return None

        camera = bpy.data.objects[camera_name]
        if camera.rotation_mode == 'QUATERNION':
            gesture_initial_quaternion_rotation = camera.rotation_quaternion.copy()
        else:
            gesture_initial_quaternion_rotation = camera.rotation_euler.to_quaternion()
        debug_print(f"Gesture quaternion baseline captured: {gesture_initial_quaternion_rotation}")
    except Exception as e:
        debug_print(f"Error saving gesture rotation baseline: {e}")
        return None
    return None

def consume_gesture_rotation_deltas():
    """Fold pending gesture deltas into the persistent gesture accumulators."""
    global gesture_rotation_delta_buffer, gesture_pitch_accum, gesture_roll_accum, gesture_yaw_accum

    if not gesture_rotation_delta_buffer:
        return None

    total_pitch = sum(x[0] for x in gesture_rotation_delta_buffer)
    total_roll = sum(x[1] for x in gesture_rotation_delta_buffer)
    total_yaw = sum(x[2] for x in gesture_rotation_delta_buffer)

    gesture_pitch_accum += total_pitch
    gesture_roll_accum += total_roll
    gesture_yaw_accum += total_yaw
    gesture_rotation_delta_buffer.clear()
    return (total_pitch, total_roll, total_yaw)

def has_gesture_rotation_offset():
    """Tell whether gesture rotation currently has any persistent offset."""
    return (
        abs(gesture_pitch_accum) > 0.0001 or
        abs(gesture_roll_accum) > 0.0001 or
        abs(gesture_yaw_accum) > 0.0001
    )

def compose_gesture_rotation(base_quat):
    """Compose the gesture offset on top of a base camera orientation."""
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

def _get_active_scene_camera():
    """Return the active scene camera using a fresh datablock lookup."""
    scene = bpy.context.scene
    camera = scene.camera if scene else None
    if camera is None or not camera.name:
        return None
    return bpy.data.objects.get(camera.name)

def _get_live_rotation_input_quaternion():
    """Return the latest live sensor quaternion staged by the Android app."""
    frame_data = pending_camera_motion_frame
    if not frame_data or not frame_data.get('rotation_enabled', False):
        return None

    quat_data = frame_data.get('rotation_quaternion')
    if not isinstance(quat_data, (list, tuple)) or len(quat_data) != 4:
        return None

    try:
        received_quat = mathutils.Quaternion(quat_data)
    except Exception:
        return None

    if received_quat.magnitude > 0.0:
        received_quat.normalize()
    return received_quat

def _set_rotation_baseline_quaternion(camera, baseline_quat):
    """Persist a local camera-space quaternion as the active rotation baseline."""
    global initial_quaternion_rotation, initial_euler_rotation, initial_rotation_mode

    baseline_quat = baseline_quat.copy()
    if baseline_quat.magnitude > 0.0:
        baseline_quat.normalize()

    initial_rotation_mode = camera.rotation_mode
    initial_quaternion_rotation = baseline_quat
    initial_euler_rotation = baseline_quat.to_euler('XYZ')

def _update_staged_world_tracking_rotation_baseline(
    frame_mode,
    committed_local_quat,
    orientation_basis_quat=None,
    initial_quat=None
):
    """Rewrite staged world-tracking payloads so the next frame keeps the committed pose."""
    global active_world_tracking_update, pending_world_tracking_update

    for name in ('active_world_tracking_update', 'pending_world_tracking_update'):
        update_data = globals().get(name)
        if not update_data or update_data.get('frame_mode') != frame_mode:
            continue

        updated = dict(update_data)
        if frame_mode == 'ground_locked_v1' and orientation_basis_quat is not None:
            updated['orientation_basis_quat'] = (
                orientation_basis_quat.w,
                orientation_basis_quat.x,
                orientation_basis_quat.y,
                orientation_basis_quat.z
            )
        elif frame_mode != 'ground_locked_v1' and initial_quat is not None:
            updated['initial_quat'] = (
                initial_quat.w,
                initial_quat.x,
                initial_quat.y,
                initial_quat.z
            )
        globals()[name] = updated

def _commit_gesture_rotation_to_rotation_baseline(camera):
    """Fold the current gesture offset into the live sensor-rotation baseline."""
    live_sensor_quat = _get_live_rotation_input_quaternion()
    if live_sensor_quat is None:
        save_rotation_baseline(factor_out_gesture=False)
        return True

    remapped_quat = remap_rotation_sensor_quaternion(live_sensor_quat)
    committed_local_quat = _safe_camera_quaternion(camera)
    if remapped_quat.magnitude <= 0.0:
        _set_rotation_baseline_quaternion(camera, committed_local_quat)
        return True

    new_baseline = committed_local_quat @ remapped_quat.inverted()
    _set_rotation_baseline_quaternion(camera, new_baseline)
    debug_print("Committed gesture offset into rotation baseline")
    return True

def _commit_gesture_rotation_to_world_tracking(camera):
    """Fold the current gesture offset into the active world-tracking baseline."""
    global ground_locked_orientation_basis

    update_data = active_world_tracking_update
    if not update_data:
        update_data = pending_world_tracking_update
    if not update_data:
        return False

    committed_local_quat = _safe_camera_quaternion(camera)
    frame_mode = update_data.get('frame_mode')

    if frame_mode == 'ground_locked_v1':
        received_quat = mathutils.Quaternion(update_data['received_quat'])
        if received_quat.magnitude > 0.0:
            received_quat.normalize()
        parent_basis = _get_parent_basis_quaternion(camera)
        orientation_basis = parent_basis @ committed_local_quat @ received_quat.inverted()
        if orientation_basis.magnitude > 0.0:
            orientation_basis.normalize()
        ground_locked_orientation_basis = orientation_basis.copy()
        _update_staged_world_tracking_rotation_baseline(
            frame_mode='ground_locked_v1',
            committed_local_quat=committed_local_quat,
            orientation_basis_quat=orientation_basis
        )
        debug_print("Committed gesture offset into ground-locked world-tracking baseline")
        return True

    quat_data = update_data.get('quat_data')
    if not isinstance(quat_data, (list, tuple)) or len(quat_data) != 4:
        return False

    received_quat = mathutils.Quaternion(quat_data)
    if received_quat.magnitude > 0.0:
        received_quat.normalize()
    initial_quat = committed_local_quat @ received_quat.inverted()
    _set_rotation_baseline_quaternion(camera, initial_quat)
    _update_staged_world_tracking_rotation_baseline(
        frame_mode=frame_mode,
        committed_local_quat=committed_local_quat,
        initial_quat=initial_quat
    )
    debug_print("Committed gesture offset into legacy world-tracking baseline")
    return True

def commit_gesture_rotation_to_active_mode():
    """Persist the current gesture rotation into the active control mode baseline."""
    main = get_main_module()
    if main is None:
        return False

    # Consume any pending gesture deltas first so they are baked into the camera's orientation
    consumed = consume_gesture_rotation_deltas()
    if consumed:
        camera = _get_active_scene_camera()
        if camera:
            apply_incremental_gesture_rotation(camera, consumed[0], consumed[1], consumed[2])

    if not has_gesture_rotation_offset():
        return False

    camera = _get_active_scene_camera()
    if camera is None:
        return False

    if getattr(main, 'world_tracking_enabled', False):
        return _commit_gesture_rotation_to_world_tracking(camera)

    if getattr(main, 'rotation_active', False):
        return _commit_gesture_rotation_to_rotation_baseline(camera)

    return False

def commit_active_mode_rotation_to_gesture_baseline():
    """Fold the current camera rotation (including tracking/sensor rotation)
    into the gesture baseline, so when tracking/sensor rotation is disabled,
    the camera does not jump when only gestures are active.
    """
    global gesture_initial_quaternion_rotation, gesture_yaw_accum, gesture_pitch_accum, gesture_roll_accum
    
    try:
        main = get_main_module()
        if main is None or not getattr(main, "gesture_active", False):
            return False

        camera = _get_active_scene_camera()
        if camera is None:
            return False

        # Get current camera orientation
        if camera.rotation_mode == 'QUATERNION':
            C = camera.rotation_quaternion.copy()
        else:
            C = camera.rotation_euler.to_quaternion()

        # Build the global/local gesture offset quaternions
        world_up = mathutils.Vector((0.0, 0.0, 1.0))
        yaw_global_quat = mathutils.Quaternion(world_up, gesture_yaw_accum)
        
        pitch_local_quat = mathutils.Quaternion(mathutils.Vector((1.0, 0.0, 0.0)), gesture_pitch_accum)
        roll_local_quat = mathutils.Quaternion(mathutils.Vector((0.0, 0.0, 1.0)), gesture_roll_accum)
        
        # Mathematically invert: 
        # base_quat = yaw_global_quat.inverted() @ C @ (pitch_local_quat @ roll_local_quat).inverted()
        # Which is:
        # base_quat = yaw_global_quat.inverted() @ C @ roll_local_quat.inverted() @ pitch_local_quat.inverted()
        
        yaw_inv = yaw_global_quat.inverted()
        pitch_inv = pitch_local_quat.inverted()
        roll_inv = roll_local_quat.inverted()
        
        base_quat = yaw_inv @ C @ roll_inv @ pitch_inv
        base_quat.normalize()
        
        gesture_initial_quaternion_rotation = base_quat
        debug_print("Committed active mode rotation to gesture baseline to prevent jump")
        return True
    except Exception as e:
        debug_print(f"Error in commit_active_mode_rotation_to_gesture_baseline: {e}")
        return False

def apply_incremental_gesture_rotation(camera, delta_pitch, delta_roll, delta_yaw):
    """Apply only the latest gesture delta on top of the current camera rotation."""
    if (
        abs(delta_pitch) <= 0.0001 and
        abs(delta_roll) <= 0.0001 and
        abs(delta_yaw) <= 0.0001
    ):
        return False

    if camera.rotation_mode == 'QUATERNION':
        base_quat = camera.rotation_quaternion.copy()
    else:
        base_quat = camera.rotation_euler.to_quaternion()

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
    final_quat = roll_quat @ no_roll_quat
    final_quat = lock_quaternion_to_horizon(camera, final_quat)

    if camera.rotation_mode == 'QUATERNION':
        camera.rotation_quaternion = final_quat
    else:
        camera.rotation_euler = final_quat.to_euler(camera.rotation_mode)

    return True

def apply_local_walk_buffer(camera, scene, buffer_data):
    """Apply camera-local strafe/forward intent from a specific buffer."""
    if not buffer_data:
        return False

    smooth_enabled = getattr(scene, 'smooth_enabled_light', True)

    if smooth_enabled:
        global gesture_walk_filter
        if gesture_walk_filter is None:
            initialize_smooth_filters()
        else:
            update_smooth_filters()

        latest_walk = buffer_data[-1]
        dx, dy, acc = latest_walk[0], latest_walk[1], latest_walk[2]
        if gesture_walk_filter:
            filtered_dx, filtered_dy, filtered_acc = gesture_walk_filter.filter(dx, dy, acc)
            avg_dx, avg_dy, avg_acc = filtered_dx, filtered_dy, filtered_acc
        else:
            avg_dx, avg_dy, avg_acc = dx, dy, acc
    else:
        latest_walk = buffer_data[-1]
        avg_dx, avg_dy, avg_acc = latest_walk[0], latest_walk[1], latest_walk[2]

    if camera.rotation_mode == 'QUATERNION':
        quat = camera.rotation_quaternion.copy()
    else:
        quat = camera.rotation_euler.to_quaternion()

    forward = quat @ mathutils.Vector((0, 0, -1))
    right = quat @ mathutils.Vector((1, 0, 0))
    move = forward * (-avg_dy) + right * avg_dx

    raw_accel = scene.acceleration_factor_light
    curve_value = smooth_exponential_curve(raw_accel)
    adjusted_accel = 0.05 + curve_value * 4.0
    step = adjusted_accel * avg_acc

    target_delta = move * step
    current_location = camera.location.copy()
    new_location = current_location + MOVEMENT_SMOOTH_FACTOR * _get_recording_motion_step_scale(scene) * target_delta
    camera.location = new_location
    return True

def apply_vertical_buffer(camera, scene, buffer_data):
    """Apply world-Z vertical intent from a specific buffer."""
    if not buffer_data:
        return False

    smooth_enabled = getattr(scene, 'smooth_enabled_light', True)

    if smooth_enabled:
        global gesture_vertical_filter
        if gesture_vertical_filter is None:
            initialize_smooth_filters()
        else:
            update_smooth_filters()

        latest_vertical = buffer_data[-1]
        norm_y, acc_h = latest_vertical[0], latest_vertical[1]
        if gesture_vertical_filter:
            filtered_norm_y, filtered_acc_h = gesture_vertical_filter.filter(norm_y, acc_h)
            avg_norm_y, avg_acc_h = filtered_norm_y, filtered_acc_h
        else:
            avg_norm_y, avg_acc_h = norm_y, acc_h
    else:
        latest_vertical = buffer_data[-1]
        avg_norm_y, avg_acc_h = latest_vertical[0], latest_vertical[1]

    raw_accel = scene.acceleration_factor_light
    curve_value = smooth_exponential_curve(raw_accel)
    adjusted_accel = 0.05 + curve_value * 4.0
    vertical_step = (adjusted_accel / 22) * avg_acc_h

    if scene.lock_height_light:
        scene.locked_height_light += _get_recording_motion_step_scale(scene) * vertical_step * (-avg_norm_y)
        current_loc = camera.location.copy()
        current_loc.z = scene.locked_height_light
        camera.location = current_loc
    else:
        current_loc = camera.location.copy()
        new_loc_z = current_loc.z + _get_recording_motion_step_scale(scene) * vertical_step * (-avg_norm_y)
        current_loc.z = new_loc_z
        camera.location = current_loc

    return True

def reset_camera_rotation():
    """Reset the camera rotation to the saved baseline, respecting the original rotation mode."""
    global initial_euler_rotation, initial_quaternion_rotation, initial_rotation_mode
    
    # Safely get scene and camera by name instead of direct reference
    try:
        scene = bpy.context.scene
        if not scene:
            debug_print("No active scene found.")
            return None
            
        camera = scene.camera
        if not camera or not camera.name:
            debug_print("No active camera found to reset rotation.")
            return None
            
        # Verify camera still exists in the scene
        camera_name = camera.name
        if camera_name not in bpy.data.objects:
            debug_print(f"Camera '{camera_name}' no longer exists in scene.")
            return None
            
        # Get fresh camera reference by name to avoid stale references
        camera = bpy.data.objects[camera_name]
        
        if initial_rotation_mode is not None:
            if initial_rotation_mode == 'QUATERNION' and initial_quaternion_rotation is not None:
                # Restore quaternion rotation
                camera.rotation_mode = 'QUATERNION'
                camera.rotation_quaternion = initial_quaternion_rotation.copy()
                debug_print(f"Camera rotation reset to quaternion baseline: {initial_quaternion_rotation}")
            elif initial_euler_rotation is not None:
                # Restore Euler rotation (handles all Euler modes)
                camera.rotation_mode = initial_rotation_mode
                camera.rotation_euler = initial_euler_rotation.copy()
                debug_print(f"Camera rotation reset to Euler baseline: {initial_euler_rotation} (mode: {initial_rotation_mode})")
            else:
                debug_print("Could not reset rotation: baseline data not available.")
        else:
            debug_print("Could not reset rotation: baseline not defined.")
    except Exception as e:
        debug_print(f"Error resetting camera rotation: {e}")
        return None
    return None

def reset_world_tracking_baseline():
    """Reset the world-tracking baseline.

    World tracking uses ARCore deltas relative to the first tracked phone pose,
    then maps those local deltas through the Blender camera orientation captured
    at session start. Clearing this state forces the next packet to define a new
    local reference frame.
    """
    global last_world_tracking_position, last_world_tracking_rotation, camera_initial_rotation_matrix
    global world_tracking_frame_mode, ground_locked_position_baseline, ground_locked_rotation_baseline
    global ground_locked_basis_right, ground_locked_basis_up, ground_locked_basis_back
    global ground_locked_orientation_basis
    last_world_tracking_position = None
    last_world_tracking_rotation = None
    camera_initial_rotation_matrix = None
    world_tracking_frame_mode = "legacy_relative_v0"
    ground_locked_position_baseline = None
    ground_locked_rotation_baseline = None
    ground_locked_basis_right = None
    ground_locked_basis_up = None
    ground_locked_basis_back = None
    ground_locked_orientation_basis = None
    _reset_ground_locked_scale_continuity()
    _reset_world_tracking_manual_translation_offset()
    _reset_pending_camera_motion_frame(reset_recording=False)
    _reset_pending_world_tracking_update(reset_sequence=True)
    debug_print("World tracking baseline reset")

def clear_motion_baselines():
    """Clear saved camera baselines so the next attempt must capture fresh data."""
    global initial_euler_rotation, initial_quaternion_rotation, initial_rotation_mode
    global initial_position, current_received_rotation, current_received_position
    initial_euler_rotation = None
    initial_quaternion_rotation = None
    initial_rotation_mode = None
    initial_position = None
    current_received_rotation = None
    current_received_position = None
    _reset_ground_locked_scale_continuity()
    _reset_world_tracking_manual_translation_offset()
    _reset_pending_camera_motion_frame(reset_recording=False)
    _reset_pending_world_tracking_update(reset_sequence=True)
    debug_print("Motion baselines cleared")

def reset_camera_position():
    """Reset the camera position to the saved baseline."""
    global initial_position
    
    # Safely get scene and camera by name instead of direct reference
    try:
        scene = bpy.context.scene
        if not scene:
            debug_print("No active scene found.")
            return None
            
        camera = scene.camera
        if not camera or not camera.name:
            debug_print("No active camera found to reset position.")
            return None
            
        # Verify camera still exists in the scene
        camera_name = camera.name
        if camera_name not in bpy.data.objects:
            debug_print(f"Camera '{camera_name}' no longer exists in scene.")
            return None
            
        # Get fresh camera reference by name to avoid stale references
        camera = bpy.data.objects[camera_name]
        
        if initial_position is not None:
            camera.location = initial_position.copy()
            debug_print("Camera position reset to baseline:", initial_position)
        else:
            debug_print("Could not reset position: baseline not defined.")
    except Exception as e:
        debug_print(f"Error resetting camera position: {e}")
        return None
    return None

def _safe_camera_quaternion(camera):
    if camera.rotation_mode == 'QUATERNION':
        quat = camera.rotation_quaternion.copy()
    else:
        quat = camera.rotation_euler.to_quaternion()
    if quat.magnitude > 0.0:
        quat.normalize()
    return quat

def _get_recording_motion_step_scale(scene):
    """Match frame-synced recording movement to the 60 FPS live preview feel."""
    try:
        main = get_main_module()
        if not getattr(main, "recording", False):
            return 1.0
        fps = float(getattr(scene.render, "fps", PREVIEW_MOTION_REFERENCE_FPS))
        fps_base = float(getattr(scene.render, "fps_base", 1.0)) or 1.0
        scene_fps = fps / fps_base
        if scene_fps <= 0.0:
            return 1.0
        return PREVIEW_MOTION_REFERENCE_FPS / scene_fps
    except Exception:
        return 1.0

def _safe_camera_world_quaternion(camera):
    world_quat = camera.matrix_world.to_quaternion()
    if world_quat.magnitude > 0.0:
        world_quat.normalize()
    return world_quat

def _get_parent_basis_quaternion(camera):
    local_quat = _safe_camera_quaternion(camera)
    world_quat = camera.matrix_world.to_quaternion()
    if world_quat.magnitude > 0.0:
        world_quat.normalize()
    parent_basis = world_quat @ local_quat.inverted()
    if parent_basis.magnitude > 0.0:
        parent_basis.normalize()
    return parent_basis

def lock_quaternion_to_horizon(camera, target_quat, scene=None):
    """Remove roll relative to the world horizon while preserving forward aim."""
    if camera is None:
        return target_quat

    if scene is None:
        scene = bpy.context.scene if bpy.context else None
    if scene is None or not getattr(scene, "lock_horizon_light", False):
        return target_quat

    parent_basis = _get_parent_basis_quaternion(camera)
    world_target_quat = parent_basis @ target_quat
    if world_target_quat.magnitude > 0.0:
        world_target_quat.normalize()

    leveler_state = get_camera_leveler_state_from_basis(world_target_quat.to_matrix())
    if not leveler_state or not leveler_state.get("available", False):
        return target_quat

    world_up = mathutils.Vector((0.0, 0.0, 1.0))
    forward = world_target_quat @ mathutils.Vector((0.0, 0.0, -1.0))
    if forward.length_squared <= 1e-10:
        return target_quat
    forward.normalize()

    desired_up = world_up - forward * world_up.dot(forward)
    if desired_up.length_squared <= 1e-10:
        return target_quat
    desired_up.normalize()

    desired_back = -forward
    desired_right = desired_up.cross(desired_back)
    if desired_right.length_squared <= 1e-10:
        return target_quat
    desired_right.normalize()

    desired_back = desired_right.cross(desired_up)
    if desired_back.length_squared <= 1e-10:
        return target_quat
    desired_back.normalize()

    corrected_world_matrix = mathutils.Matrix((
        (desired_right.x, desired_up.x, desired_back.x),
        (desired_right.y, desired_up.y, desired_back.y),
        (desired_right.z, desired_up.z, desired_back.z),
    ))
    corrected_world_quat = corrected_world_matrix.to_quaternion()
    if corrected_world_quat.magnitude > 0.0:
        corrected_world_quat.normalize()

    corrected_local_quat = parent_basis.inverted() @ corrected_world_quat
    if corrected_local_quat.magnitude > 0.0:
        corrected_local_quat.normalize()
    return corrected_local_quat

def apply_horizon_lock_to_camera(camera, scene=None):
    """Snap the current camera orientation to the scene horizon if enabled."""
    global current_received_rotation

    if camera is None:
        return False

    target_quat = lock_quaternion_to_horizon(camera, _safe_camera_quaternion(camera), scene)
    if target_quat.dot(_safe_camera_quaternion(camera)) > 0.999999:
        return False

    if camera.rotation_mode == 'QUATERNION':
        camera.rotation_quaternion = target_quat
        current_received_rotation = list(target_quat)
    else:
        euler_compat = camera.rotation_euler.copy()
        target_euler = target_quat.to_euler(camera.rotation_mode, euler_compat)
        camera.rotation_euler = target_euler
        current_received_rotation = [target_euler[0], target_euler[1], target_euler[2]]
    return True

def _project_onto_plane(vector, plane_normal):
    return vector - plane_normal * vector.dot(plane_normal)

def _choose_ground_locked_heading(forward, camera_up, camera_right, world_up):
    for candidate in (forward, camera_up, camera_right):
        projected = _project_onto_plane(candidate, world_up)
        if projected.length > 1e-5:
            projected.normalize()
            return projected
    return mathutils.Vector((0.0, -1.0, 0.0))

def _initialize_ground_locked_baseline(camera, received_quat, baseline_position):
    global ground_locked_position_baseline, ground_locked_rotation_baseline
    global ground_locked_basis_right, ground_locked_basis_up, ground_locked_basis_back
    global ground_locked_orientation_basis

    # Ground-locked tracking must anchor against the camera's real world-space
    # orientation. Using only the local camera rotation breaks calibration when
    # the camera inherits transforms or when the app compares against world-space
    # guidance captured from Blender.
    initial_camera_world_quat = _safe_camera_world_quaternion(camera)
    main = get_main_module()
    if main and getattr(main, "gesture_active", False) and has_gesture_rotation_offset():
        world_up = mathutils.Vector((0.0, 0.0, 1.0))
        yaw_global_quat = mathutils.Quaternion(world_up, gesture_yaw_accum)
        pitch_local_quat = mathutils.Quaternion(mathutils.Vector((1.0, 0.0, 0.0)), gesture_pitch_accum)
        roll_local_quat = mathutils.Quaternion(mathutils.Vector((0.0, 0.0, 1.0)), gesture_roll_accum)
        
        yaw_inv = yaw_global_quat.inverted()
        pitch_inv = pitch_local_quat.inverted()
        roll_inv = roll_local_quat.inverted()
        
        B = yaw_inv @ initial_camera_world_quat @ roll_inv @ pitch_inv
        B.normalize()
        initial_camera_world_quat = B
        debug_print(f"Ground-locked camera world rotation baseline with gesture factored out: {initial_camera_world_quat}")
    world_up = mathutils.Vector((0.0, 0.0, 1.0))
    camera_forward = initial_camera_world_quat @ mathutils.Vector((0.0, 0.0, -1.0))
    camera_up = initial_camera_world_quat @ mathutils.Vector((0.0, 1.0, 0.0))
    camera_right = initial_camera_world_quat @ mathutils.Vector((1.0, 0.0, 0.0))
    heading_forward = _choose_ground_locked_heading(camera_forward, camera_up, camera_right, world_up)

    # Keep +Z as "back" so the new frame preserves the same forward/back sign the
    # rest of the project already expects from ARCore-driven camera motion.
    basis_back = -heading_forward
    basis_right = world_up.cross(basis_back)
    if basis_right.length <= 1e-5:
        basis_right = mathutils.Vector((1.0, 0.0, 0.0))
    else:
        basis_right.normalize()
    basis_back = basis_right.cross(world_up)
    if basis_back.length <= 1e-5:
        basis_back = mathutils.Vector((0.0, 1.0, 0.0))
    else:
        basis_back.normalize()

    ground_locked_position_baseline = mathutils.Vector(baseline_position)
    ground_locked_rotation_baseline = received_quat.copy()
    ground_locked_basis_right = basis_right
    ground_locked_basis_up = world_up
    ground_locked_basis_back = basis_back
    ground_locked_orientation_basis = initial_camera_world_quat @ received_quat.inverted()

def _reset_ground_locked_scale_continuity():
    """Clear the continuity anchors used for runtime scale changes."""
    global ground_locked_scale_anchor_position, ground_locked_scale_anchor_delta
    global ground_locked_last_scale_factor

    ground_locked_scale_anchor_position = None
    ground_locked_scale_anchor_delta = None
    ground_locked_last_scale_factor = 1.0

def _reset_world_tracking_manual_translation_offset():
    """Clear the additive manual locomotion offset layered over world tracking."""
    global world_tracking_manual_translation_offset

    world_tracking_manual_translation_offset = mathutils.Vector((0.0, 0.0, 0.0))

def _ensure_world_tracking_manual_translation_offset():
    """Return a valid manual locomotion offset vector for world tracking."""
    global world_tracking_manual_translation_offset

    if world_tracking_manual_translation_offset is None:
        _reset_world_tracking_manual_translation_offset()
    return world_tracking_manual_translation_offset

def _get_walk_delta_from_buffer(scene, motion_quat, buffer_data, filter_type='walk'):
    """Convert buffered local walk intent into a persistent world-space delta."""
    if not buffer_data:
        return None

    smooth_enabled = getattr(scene, 'smooth_enabled_light', True)

    if smooth_enabled:
        global walk_filter, gesture_walk_filter
        if walk_filter is None or gesture_walk_filter is None:
            initialize_smooth_filters()
        else:
            update_smooth_filters()

        target_filter = gesture_walk_filter if filter_type == 'gesture' else walk_filter

        latest_walk = buffer_data[-1]
        dx, dy, acc = latest_walk[0], latest_walk[1], latest_walk[2]
        if target_filter:
            filtered_dx, filtered_dy, filtered_acc = target_filter.filter(dx, dy, acc)
            avg_dx, avg_dy, avg_acc = filtered_dx, filtered_dy, filtered_acc
        else:
            avg_dx, avg_dy, avg_acc = dx, dy, acc
    else:
        latest_walk = buffer_data[-1]
        avg_dx, avg_dy, avg_acc = latest_walk[0], latest_walk[1], latest_walk[2]

    quat = motion_quat.copy() if motion_quat is not None else mathutils.Quaternion((1.0, 0.0, 0.0, 0.0))
    if quat.magnitude > 0.0:
        quat.normalize()

    forward = quat @ mathutils.Vector((0, 0, -1))
    right = quat @ mathutils.Vector((1, 0, 0))
    move = forward * (-avg_dy) + right * avg_dx

    raw_accel = scene.acceleration_factor_light
    curve_value = smooth_exponential_curve(raw_accel)
    adjusted_accel = 0.05 + curve_value * 4.0
    step = adjusted_accel * avg_acc

    target_delta = move * step
    return MOVEMENT_SMOOTH_FACTOR * _get_recording_motion_step_scale(scene) * target_delta

def _get_vertical_delta_from_buffer(scene, buffer_data, filter_type='vertical'):
    """Convert buffered vertical intent into a persistent Z or lock-height delta."""
    if not buffer_data:
        return None

    smooth_enabled = getattr(scene, 'smooth_enabled_light', True)

    if smooth_enabled:
        global vertical_filter, gesture_vertical_filter
        if vertical_filter is None or gesture_vertical_filter is None:
            initialize_smooth_filters()
        else:
            update_smooth_filters()

        target_filter = gesture_vertical_filter if filter_type == 'gesture' else vertical_filter

        latest_vertical = buffer_data[-1]
        norm_y, acc_h = latest_vertical[0], latest_vertical[1]
        if target_filter:
            filtered_norm_y, filtered_acc_h = target_filter.filter(norm_y, acc_h)
            avg_norm_y, avg_acc_h = filtered_norm_y, filtered_acc_h
        else:
            avg_norm_y, avg_acc_h = norm_y, acc_h
    else:
        latest_vertical = buffer_data[-1]
        avg_norm_y, avg_acc_h = latest_vertical[0], latest_vertical[1]

    raw_accel = scene.acceleration_factor_light
    curve_value = smooth_exponential_curve(raw_accel)
    adjusted_accel = 0.05 + curve_value * 4.0
    vertical_step = (adjusted_accel / 22) * avg_acc_h
    return _get_recording_motion_step_scale(scene) * vertical_step * (-avg_norm_y)

def _consume_world_tracking_translation_inputs(main, scene, motion_quat):
    """Accumulate walk and gesture translation as a persistent world-tracking offset."""
    global last_consumed_world_tracking_camera_motion_sequence
    global last_consumed_recording_world_tracking_camera_motion_sequence

    manual_offset = _ensure_world_tracking_manual_translation_offset()

    if getattr(main, "walk_enabled", False):
        motion_frame = _get_unconsumed_world_tracking_camera_motion_frame(
            recording=getattr(main, "recording", False)
        )
        if motion_frame is not None:
            walk_delta = _get_walk_delta_from_buffer(scene, motion_quat, [motion_frame['walk']])
            if walk_delta is not None:
                manual_offset += walk_delta

            vertical_delta = _get_vertical_delta_from_buffer(scene, [motion_frame['height']])
            if vertical_delta is not None:
                if scene.lock_height_light:
                    scene.locked_height_light += vertical_delta
                else:
                    manual_offset.z += vertical_delta

            sequence = int(motion_frame.get('sequence', 0))
            if getattr(main, "recording", False):
                last_consumed_recording_world_tracking_camera_motion_sequence = sequence
            else:
                last_consumed_world_tracking_camera_motion_sequence = sequence

    if getattr(main, "gesture_active", False):
        gesture_walk_delta = _get_walk_delta_from_buffer(scene, motion_quat, gesture_walk_buffer, filter_type='gesture')
        if gesture_walk_delta is not None:
            manual_offset += gesture_walk_delta

        gesture_vertical_delta = _get_vertical_delta_from_buffer(scene, gesture_vertical_buffer, filter_type='gesture')
        if gesture_vertical_delta is not None:
            if scene.lock_height_light:
                scene.locked_height_light += gesture_vertical_delta
            else:
                manual_offset.z += gesture_vertical_delta

        gesture_walk_buffer.clear()
        gesture_vertical_buffer.clear()

    return manual_offset.copy()

def _initialize_ground_locked_scale_continuity(filtered_pos, scale_factor):
    """Anchor the current tracking output so later scale changes do not jump."""
    global ground_locked_scale_anchor_position, ground_locked_scale_anchor_delta
    global ground_locked_last_scale_factor

    ground_locked_scale_anchor_position = filtered_pos.copy()
    ground_locked_scale_anchor_delta = mathutils.Vector((0.0, 0.0, 0.0))
    ground_locked_last_scale_factor = scale_factor

def _get_continuous_ground_locked_delta(filtered_pos, scale_factor):
    """Preserve the visible camera position when scale changes mid-session."""
    global ground_locked_scale_anchor_position, ground_locked_scale_anchor_delta
    global ground_locked_last_scale_factor

    if ground_locked_scale_anchor_position is None or ground_locked_scale_anchor_delta is None:
        _initialize_ground_locked_scale_continuity(filtered_pos, scale_factor)
        return ground_locked_scale_anchor_delta.copy()

    if abs(scale_factor - ground_locked_last_scale_factor) > 1e-6:
        current_scaled_delta = (
            ground_locked_scale_anchor_delta +
            (filtered_pos - ground_locked_scale_anchor_position) * ground_locked_last_scale_factor
        )
        ground_locked_scale_anchor_position = filtered_pos.copy()
        ground_locked_scale_anchor_delta = current_scaled_delta.copy()
        ground_locked_last_scale_factor = scale_factor
        debug_print(f"Ground-locked scale continuity updated: {scale_factor:.3f}")

    return (
        ground_locked_scale_anchor_delta +
        (filtered_pos - ground_locked_scale_anchor_position) * scale_factor
    )

def _reset_pending_world_tracking_update(reset_sequence=False):
    """Clear the staged world-tracking pose waiting for the main-thread consumer."""
    global pending_world_tracking_update, pending_world_tracking_sequence
    global last_applied_world_tracking_sequence, active_world_tracking_update

    pending_world_tracking_update = None
    active_world_tracking_update = None
    if reset_sequence:
        pending_world_tracking_sequence = 0
        last_applied_world_tracking_sequence = 0

def _reset_pending_camera_motion_frame(reset_recording=False):
    """Clear the staged fused walk/rotation frame."""
    global pending_camera_motion_frame, pending_camera_motion_sequence
    global last_applied_camera_motion_sequence, last_applied_recording_camera_motion_sequence
    global last_consumed_world_tracking_camera_motion_sequence
    global last_consumed_recording_world_tracking_camera_motion_sequence
    global recording_mode_buffers

    pending_camera_motion_frame = None
    pending_camera_motion_sequence = 0
    last_applied_camera_motion_sequence = 0
    last_applied_recording_camera_motion_sequence = 0
    last_consumed_world_tracking_camera_motion_sequence = 0
    last_consumed_recording_world_tracking_camera_motion_sequence = 0
    if reset_recording:
        recording_mode_buffers['camera_motion'] = []

def _stage_pending_camera_motion_frame(frame_data):
    """Store only the latest live walk/rotation frame."""
    global pending_camera_motion_frame, pending_camera_motion_sequence

    pending_camera_motion_sequence += 1
    staged_frame = dict(frame_data)
    staged_frame['sequence'] = pending_camera_motion_sequence
    pending_camera_motion_frame = staged_frame
    return staged_frame

def _get_latest_recording_camera_motion_frame():
    if not recording_mode_buffers['camera_motion']:
        return None
    return recording_mode_buffers['camera_motion'][-1]


def _get_recording_camera_motion_channel_activity():
    """Return the sensor channels declared by the latest recording frame."""
    frame_data = _get_latest_recording_camera_motion_frame()
    if not frame_data:
        return False, False
    return (
        bool(frame_data.get('rotation_enabled', False)),
        bool(frame_data.get('walk_enabled', False)),
    )


def _get_unconsumed_world_tracking_camera_motion_frame(recording=False):
    global last_consumed_world_tracking_camera_motion_sequence
    global last_consumed_recording_world_tracking_camera_motion_sequence

    frame_data = _get_latest_recording_camera_motion_frame() if recording else pending_camera_motion_frame
    if not frame_data or not frame_data.get('walk_enabled', False):
        return None

    sequence = int(frame_data.get('sequence', 0))
    if recording:
        if sequence <= last_consumed_recording_world_tracking_camera_motion_sequence:
            return None
    else:
        if sequence <= last_consumed_world_tracking_camera_motion_sequence:
            return None
    return frame_data

def process_camera_motion_frame(frame_data):
    """Stage a fused live camera-motion frame received from Android."""
    global recording_mode_buffers

    try:
        if not isinstance(frame_data, dict):
            debug_print(f"Invalid camera motion frame payload: {frame_data}")
            return

        walk_raw = frame_data.get('walk') or {}
        height_raw = frame_data.get('height') or {}
        quaternion_raw = frame_data.get('quaternion')
        normalized_quaternion = None

        if isinstance(quaternion_raw, (list, tuple)) and len(quaternion_raw) == 4:
            normalized_quaternion = (
                float(quaternion_raw[0]),
                float(quaternion_raw[1]),
                float(quaternion_raw[2]),
                float(quaternion_raw[3]),
            )

        normalized_frame = {
            'frame_mode': str(frame_data.get('frame') or "sensor_fused_v1"),
            'seq': int(frame_data.get('seq', 0) or 0),
            'timestamp_ms': int(frame_data.get('timestamp_ms', 0) or 0),
            'rotation_enabled': bool(frame_data.get('rotation_enabled', False)),
            'walk_enabled': bool(frame_data.get('walk_enabled', False)),
            'rotation_quaternion': normalized_quaternion,
            'axis_profile': frame_data.get('axis_profile'),
            'landscape_orientation': frame_data.get('landscape_orientation'),
            'walk': (
                float(walk_raw.get('x', 0.0)),
                float(walk_raw.get('y', 0.0)),
                float(walk_raw.get('acc', 0.0)),
            ),
            'height': (
                float(height_raw.get('y', 0.0)),
                float(height_raw.get('acc', 0.0)),
            ),
        }

        staged_frame = _stage_pending_camera_motion_frame(normalized_frame)

        main = get_main_module()
        if main.recording and not recording_data_lock:
            # Preserve the staged sequence so recording consumes new fused frames.
            recording_mode_buffers['camera_motion'].append(dict(staged_frame))
            if len(recording_mode_buffers['camera_motion']) > 200:
                recording_mode_buffers['camera_motion'] = recording_mode_buffers['camera_motion'][-100:]
    except Exception as e:
        debug_print(f"Error processing camera motion frame: {e}")

def _apply_camera_motion_frame_data(camera, scene, frame_data):
    """Apply one fused walk/rotation frame atomically."""
    global current_received_position

    if not frame_data:
        return False, False


    smooth_enabled = getattr(scene, 'smooth_enabled_light', True)
    rotation_applied = False
    translation_applied = False
    motion_quat = _safe_camera_quaternion(camera)

    if frame_data.get('rotation_enabled', False) and frame_data.get('rotation_quaternion') is not None:
        set_rotation_sensor_axis_profile(frame_data.get('axis_profile'))
        set_rotation_sensor_landscape_orientation(frame_data.get('landscape_orientation'))
        target_quat = build_sensor_rotation_target_quaternion(
            get_filtered_rotation_sensor_quaternion(frame_data['rotation_quaternion'], smooth_enabled)
        )
        if target_quat is not None:
            applied_quat = apply_target_rotation_quaternion(camera, target_quat)
            if applied_quat is not None:
                motion_quat = applied_quat.copy()
                if motion_quat.magnitude > 0.0:
                    motion_quat.normalize()
                rotation_applied = True

    if frame_data.get('walk_enabled', False):
        walk_delta = _get_walk_delta_from_buffer(scene, motion_quat, [frame_data['walk']])
        if walk_delta is not None:
            camera.location = camera.location.copy() + walk_delta
            translation_applied = True

        vertical_delta = _get_vertical_delta_from_buffer(scene, [frame_data['height']])
        if vertical_delta is not None:
            if scene.lock_height_light:
                scene.locked_height_light += vertical_delta
                current_loc = camera.location.copy()
                current_loc.z = scene.locked_height_light
                camera.location = current_loc
            else:
                current_loc = camera.location.copy()
                current_loc.z += vertical_delta
                camera.location = current_loc
            translation_applied = True

    if scene.lock_height_light and (rotation_applied or translation_applied):
        current_loc = camera.location.copy()
        current_loc.z = scene.locked_height_light
        camera.location = current_loc

    if rotation_applied or translation_applied:
        current_received_position = camera.location.copy()

    return rotation_applied or translation_applied, rotation_applied

def _apply_pending_camera_motion_frame(camera, scene):
    """Apply the latest staged live walk/rotation frame once per main-thread tick."""
    global last_applied_camera_motion_sequence

    frame_data = pending_camera_motion_frame
    if not frame_data:
        return False, False
    sequence = int(frame_data.get('sequence', 0))
    if sequence <= last_applied_camera_motion_sequence:
        return False, False
    applied = _apply_camera_motion_frame_data(camera, scene, frame_data)
    if applied[0]:
        last_applied_camera_motion_sequence = sequence
    return applied

def apply_camera_motion_from_recording_buffer(camera):
    """Apply the latest fused walk/rotation frame during recording."""
    global recording_mode_buffers, last_applied_recording_camera_motion_sequence

    if not recording_mode_buffers['camera_motion']:
        return False, False

    scene = bpy.context.scene
    latest_frame = recording_mode_buffers['camera_motion'][-1]
    sequence = int(latest_frame.get('sequence', 0))
    if sequence <= last_applied_recording_camera_motion_sequence:
        return False, False
    applied = _apply_camera_motion_frame_data(camera, scene, latest_frame)
    if applied[0]:
        last_applied_recording_camera_motion_sequence = sequence

    if len(recording_mode_buffers['camera_motion']) > 100:
        recording_mode_buffers['camera_motion'] = recording_mode_buffers['camera_motion'][-50:]

    return applied

def _stage_pending_world_tracking_update(update_data):
    """Store only the latest world-tracking pose for the single consumer loop."""
    global pending_world_tracking_update, pending_world_tracking_sequence

    pending_world_tracking_sequence += 1
    staged_update = dict(update_data)
    staged_update['sequence'] = pending_world_tracking_sequence
    pending_world_tracking_update = staged_update

def _has_pending_world_tracking_live_input(main):
    """Tell whether manual input is waiting and should reuse the last AR pose."""
    if getattr(main, "gesture_active", False) and gesture_rotation_delta_buffer:
        return True

    if getattr(main, "gesture_active", False) and (gesture_walk_buffer or gesture_vertical_buffer):
        return True

    if getattr(main, "walk_enabled", False) and _get_unconsumed_world_tracking_camera_motion_frame(
        recording=getattr(main, "recording", False)
    ):
        return True

    return False

def _apply_ground_locked_world_tracking_update_data(world_tracking_update_data, main):
    global current_received_rotation, current_received_position

    scene_ref = bpy.data.scenes.get(world_tracking_update_data['scene_name'])
    if not scene_ref:
        debug_print("Scene no longer exists")
        return False

    camera_ref = bpy.data.objects.get(world_tracking_update_data['camera_name'])
    if not camera_ref:
        debug_print("Camera no longer exists")
        return False

    basis_right = mathutils.Vector(world_tracking_update_data['basis_right'])
    basis_up = mathutils.Vector(world_tracking_update_data['basis_up'])
    basis_back = mathutils.Vector(world_tracking_update_data['basis_back'])
    received_quat_local = mathutils.Quaternion(world_tracking_update_data['received_quat'])
    if received_quat_local.magnitude > 0.0:
        received_quat_local.normalize()

    orientation_basis = mathutils.Quaternion(world_tracking_update_data['orientation_basis_quat'])
    if orientation_basis.magnitude > 0.0:
        orientation_basis.normalize()

    final_world_quat = orientation_basis @ received_quat_local
    if final_world_quat.magnitude > 0.0:
        final_world_quat.normalize()

    parent_basis = _get_parent_basis_quaternion(camera_ref)
    final_quat = parent_basis.inverted() @ final_world_quat
    if final_quat.magnitude > 0.0:
        final_quat.normalize()

    if getattr(main, "gesture_active", False):
        consume_gesture_rotation_deltas()
        if has_gesture_rotation_offset():
            final_quat = compose_gesture_rotation(final_quat)
    final_quat = lock_quaternion_to_horizon(camera_ref, final_quat, scene_ref)

    # Position and rotation originate from one ARCore frame and must stay in the
    # same phase. The former recording path applied an extra 50% quaternion
    # slerp here while position was applied immediately, producing visible lag
    # during abrupt combined moves.
    apply_world_tracking_rotation_quaternion(camera_ref, final_quat)

    delta = world_tracking_update_data['delta_position']
    world_delta = (
        basis_right * delta[0] +
        basis_up * delta[1] +
        basis_back * delta[2]
    )

    initial_position_tuple = world_tracking_update_data['initial_position']
    if initial_position_tuple is None:
        debug_print("Initial position missing for ground-locked world tracking")
        return False

    manual_offset = _consume_world_tracking_translation_inputs(main, scene_ref, final_quat)
    camera_ref.location = mathutils.Vector(initial_position_tuple) + world_delta + manual_offset

    if scene_ref.lock_height_light:
        camera_ref.location.z = scene_ref.locked_height_light
    current_received_position = list(camera_ref.location)

    return True

def _apply_legacy_world_tracking_update_data(world_tracking_update_data, main):
    global current_received_rotation, current_received_position

    scene_ref = bpy.data.scenes.get(world_tracking_update_data['scene_name'])
    if not scene_ref:
        debug_print("Scene no longer exists")
        return False

    camera_ref = bpy.data.objects.get(world_tracking_update_data['camera_name'])
    if not camera_ref:
        debug_print("Camera no longer exists")
        return False

    if world_tracking_update_data['camera_matrix'] is None:
        debug_print("Error: Camera transformation matrix is None")
        return False

    received_quat = mathutils.Quaternion(world_tracking_update_data['quat_data'])
    if received_quat.magnitude < 0.9 or received_quat.magnitude > 1.1:
        received_quat.normalize()

    initial_quat_tuple = world_tracking_update_data['initial_quat']
    if initial_quat_tuple is None:
        debug_print("Error: Initial rotation not set for world tracking")
        return False

    initial_quat = mathutils.Quaternion(initial_quat_tuple)
    if initial_quat.magnitude > 0.0:
        initial_quat.normalize()

    final_quat = initial_quat @ received_quat
    if getattr(main, "gesture_active", False):
        consume_gesture_rotation_deltas()
        if has_gesture_rotation_offset():
            final_quat = compose_gesture_rotation(final_quat)
    final_quat = lock_quaternion_to_horizon(camera_ref, final_quat, scene_ref)

    apply_world_tracking_rotation_quaternion(camera_ref, final_quat)

    deltas = world_tracking_update_data['deltas']
    filtered_delta_x = 0 if abs(deltas[0]) < 0.0001 else deltas[0]
    filtered_delta_y = 0 if abs(deltas[1]) < 0.0001 else deltas[1]
    filtered_delta_z = 0 if abs(deltas[2]) < 0.0001 else deltas[2]

    max_delta = 0.5
    filtered_delta_x = max(-max_delta, min(filtered_delta_x, max_delta))
    filtered_delta_y = max(-max_delta, min(filtered_delta_y, max_delta))
    filtered_delta_z = max(-max_delta, min(filtered_delta_z, max_delta))

    arcore_movement = mathutils.Vector((filtered_delta_x, filtered_delta_y, filtered_delta_z))
    local_movement = mathutils.Vector((
        arcore_movement.x,
        arcore_movement.y,
        arcore_movement.z
    ))

    world_movement = world_tracking_update_data['camera_matrix'] @ local_movement
    if world_tracking_update_data['recording']:
        world_movement *= world_tracking_update_data['scale_factor'] * 0.9
    else:
        world_movement *= world_tracking_update_data['scale_factor']

    previous_manual_offset = _ensure_world_tracking_manual_translation_offset().copy()
    manual_offset = _consume_world_tracking_translation_inputs(main, scene_ref, final_quat)
    camera_ref.location += world_movement + (manual_offset - previous_manual_offset)

    if scene_ref.lock_height_light:
        camera_ref.location.z = scene_ref.locked_height_light
    current_received_position = list(camera_ref.location)

    return True

def _apply_pending_world_tracking_update(main):
    """Apply the latest staged world-tracking pose once in the main consumer loop."""
    global last_applied_world_tracking_sequence, active_world_tracking_update

    if not getattr(main, "world_tracking_enabled", False):
        return False

    update_data = pending_world_tracking_update
    if update_data:
        sequence = int(update_data.get('sequence', 0))
        if sequence > last_applied_world_tracking_sequence:
            if update_data.get('frame_mode') == "ground_locked_v1":
                applied = _apply_ground_locked_world_tracking_update_data(update_data, main)
            else:
                applied = _apply_legacy_world_tracking_update_data(update_data, main)

            if applied:
                last_applied_world_tracking_sequence = sequence
                active_world_tracking_update = dict(update_data)
            return applied

    if active_world_tracking_update is None or not _has_pending_world_tracking_live_input(main):
        return False

    if active_world_tracking_update.get('frame_mode') == "ground_locked_v1":
        return _apply_ground_locked_world_tracking_update_data(active_world_tracking_update, main)
    return _apply_legacy_world_tracking_update_data(active_world_tracking_update, main)

def _apply_world_tracking_and_zoom_phase(main):
    """Apply the live AR pose and zoom within one Blender main-thread phase.

    Android resamples variable-rate ARCore poses onto the 60 Hz transport cadence.
    Keeping both consumers adjacent here ensures Blender exposes the matching
    object transform and lens update in the same timer callback/depsgraph cycle.

    Returns ``(world_tracking_applied, zoom_applied)`` for focused regression tests.
    """
    world_tracking_applied = False
    if getattr(main, "world_tracking_enabled", False):
        world_tracking_applied = _apply_pending_world_tracking_update(main)
    zoom_applied = apply_pending_zoom_step()
    return world_tracking_applied, zoom_applied

def _process_ground_locked_world_tracking(
    main,
    camera,
    scene,
    pos_x,
    pos_y,
    pos_z,
    quat_x,
    quat_y,
    quat_z,
    quat_w,
    smooth_enabled
):
    global current_received_rotation, current_received_position, recording_mode_buffers
    global ground_locked_position_baseline, ground_locked_rotation_baseline
    global ground_locked_basis_right, ground_locked_basis_up, ground_locked_basis_back
    global ground_locked_orientation_basis

    if world_tracking_filter is None:
        initialize_smooth_filters()
    else:
        update_smooth_filters()

    if smooth_enabled and world_tracking_filter:
        filtered_position, filtered_quaternion = world_tracking_filter.filter(
            pos_x, pos_y, pos_z, quat_x, quat_y, quat_z, quat_w
        )
        filtered_pos = mathutils.Vector((
            filtered_position.x,
            filtered_position.y,
            filtered_position.z
        ))
        received_quat = mathutils.Quaternion((
            filtered_quaternion.w,
            filtered_quaternion.x,
            filtered_quaternion.y,
            filtered_quaternion.z
        ))
    else:
        filtered_pos = mathutils.Vector((pos_x, pos_y, pos_z))
        received_quat = mathutils.Quaternion((quat_w, quat_x, quat_y, quat_z))

    if received_quat.magnitude > 0.0:
        received_quat.normalize()

    scale_factor = max(0.01, min(float(getattr(scene, "world_tracking_scale_light", 1.0)), 20.0))

    if ground_locked_position_baseline is None or ground_locked_orientation_basis is None:
        _initialize_ground_locked_baseline(camera, received_quat, filtered_pos)
        _initialize_ground_locked_scale_continuity(filtered_pos, scale_factor)
        debug_print("Ground-locked world tracking baseline initialized")
        return

    position_delta = _get_continuous_ground_locked_delta(filtered_pos, scale_factor)
    orientation_basis = ground_locked_orientation_basis
    if orientation_basis is None:
        debug_print("Ground-locked orientation basis missing")
        return

    world_tracking_update_data = {
        'frame_mode': 'ground_locked_v1',
        'camera_name': camera.name,
        'scene_name': scene.name,
        'delta_position': (
            position_delta.x,
            position_delta.y,
            position_delta.z
        ),
        'received_quat': (
            received_quat.w,
            received_quat.x,
            received_quat.y,
            received_quat.z
        ),
        'orientation_basis_quat': (
            orientation_basis.w,
            orientation_basis.x,
            orientation_basis.y,
            orientation_basis.z
        ),
        'basis_right': tuple(ground_locked_basis_right),
        'basis_up': tuple(ground_locked_basis_up),
        'basis_back': tuple(ground_locked_basis_back),
        'initial_position': tuple(initial_position) if initial_position is not None else None,
        'recording': main.recording
    }
    _stage_pending_world_tracking_update(world_tracking_update_data)

def process_world_tracking_data(data_string):
    """Process ARCore world-tracking data received from Android.

    Supported payload modes:
    - `legacy_relative_v0`: session-relative ARCore translation and quaternion
    - `ground_locked_v1`: absolute pose in a ground-locked tracking frame
    """
    global last_world_tracking_position, last_world_tracking_rotation, initial_euler_rotation, initial_position
    global current_received_rotation
    global camera_initial_rotation_matrix, recording_mode_buffers, world_tracking_frame_mode

    try:
        main = get_main_module()

        pos_x = None
        pos_y = None
        pos_z = None
        quat_x = None
        quat_y = None
        quat_z = None
        quat_w = None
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
                debug_print(f"Invalid world tracking payload: {data_string}")
                return
        else:
            parts = str(data_string).replace("WORLD_TRACKING:", "").split(",")
            if len(parts) != 7:
                debug_print(f"Invalid world tracking data format: {data_string}")
                return
            pos_x = float(parts[0])
            pos_y = float(parts[1])
            pos_z = float(parts[2])
            quat_x = float(parts[3])
            quat_y = float(parts[4])
            quat_z = float(parts[5])
            quat_w = float(parts[6])

        scene = bpy.context.scene
        camera = scene.camera
        if not camera:
            debug_print("No active camera found for world tracking")
            return

        world_tracking_frame_mode = frame_mode

        # Keep the raw session-relative ARCore payload so recording can replay
        # the same motion semantics later.
        if main.recording:
            world_tracking_data = {
                'position': (pos_x, pos_y, pos_z),
                'quaternion': (quat_x, quat_y, quat_z, quat_w),
                'frame': frame_mode,
                'timestamp': time.time()
            }
            recording_mode_buffers['world_tracking'].append(world_tracking_data)
            
            # Keep only recent data to prevent memory buildup
            if len(recording_mode_buffers['world_tracking']) > 200:
                recording_mode_buffers['world_tracking'] = recording_mode_buffers['world_tracking'][-100:]

        # Capture Blender-side baselines the first time world tracking is used.
        if initial_position is None:
            initial_position = camera.location.copy()
            debug_print("Initial position set for world tracking")

        if initial_euler_rotation is None:
            save_rotation_baseline()
            debug_print("Initial rotation set for world tracking using proper baseline saving")

        smooth_enabled = getattr(scene, 'smooth_enabled_light', True)

        if frame_mode == "ground_locked_v1":
            _process_ground_locked_world_tracking(
                main=main,
                camera=camera,
                scene=scene,
                pos_x=pos_x,
                pos_y=pos_y,
                pos_z=pos_z,
                quat_x=quat_x,
                quat_y=quat_y,
                quat_z=quat_z,
                quat_w=quat_w,
                smooth_enabled=smooth_enabled
            )
            return

        # camera_initial_rotation_matrix defines how ARCore local motion is mapped
        # into Blender world space for the whole tracking session.
        if camera_initial_rotation_matrix is None and initial_euler_rotation is not None:
            camera_initial_rotation_matrix = initial_euler_rotation.to_matrix()
            debug_print("Initial transformation matrix set for world tracking")


        # The first valid ARCore packet only defines the running reference used to
        # compute per-frame deltas. It does not move the camera yet.
        if last_world_tracking_position is None:
            last_world_tracking_position = [pos_x, pos_y, pos_z]
            last_world_tracking_rotation = [quat_x, quat_y, quat_z, quat_w]
            debug_print("Initial world tracking reference set")
            return

        # Optional filtering runs before the Blender-space conversion so both
        # position and orientation remain coherent.
        if smooth_enabled:
            # Initialize filters if needed
            if world_tracking_filter is None:
                initialize_smooth_filters()
            else:
                update_smooth_filters()
            
            # Apply Smooth filter to world tracking data
            if world_tracking_filter:
                filtered_position, filtered_quaternion = world_tracking_filter.filter(
                    pos_x, pos_y, pos_z, quat_x, quat_y, quat_z, quat_w
                )
                filtered_pos_x, filtered_pos_y, filtered_pos_z = filtered_position.x, filtered_position.y, filtered_position.z
                filtered_quat_x, filtered_quat_y, filtered_quat_z, filtered_quat_w = filtered_quaternion.x, filtered_quaternion.y, filtered_quaternion.z, filtered_quaternion.w
            else:
                # Fallback to the raw ARCore-relative data if no filter exists.
                filtered_pos_x, filtered_pos_y, filtered_pos_z = pos_x, pos_y, pos_z
                filtered_quat_x, filtered_quat_y, filtered_quat_z, filtered_quat_w = quat_x, quat_y, quat_z, quat_w
        else:
            # Filtering disabled: use the raw ARCore-relative pose directly.
            filtered_pos_x, filtered_pos_y, filtered_pos_z = pos_x, pos_y, pos_z
            filtered_quat_x, filtered_quat_y, filtered_quat_z, filtered_quat_w = quat_x, quat_y, quat_z, quat_w
        
        # Measure per-frame deltas inside the ARCore session-local frame.
        delta_x = filtered_pos_x - last_world_tracking_position[0]
        delta_y = filtered_pos_y - last_world_tracking_position[1]
        delta_z = filtered_pos_z - last_world_tracking_position[2]

        # Cache everything needed by the main-thread update callback.
        if camera_initial_rotation_matrix is None:
            debug_print("Camera transformation matrix not initialized for world tracking")
            return
            
        current_camera_matrix = camera_initial_rotation_matrix.copy()
        current_deltas = (delta_x, delta_y, delta_z)
        current_quat_data = (filtered_quat_w, filtered_quat_x, filtered_quat_y, filtered_quat_z)

        # Store data for main-thread processing instead of mutating Blender data
        # from the network thread.
        initial_quat = initial_euler_rotation.to_quaternion() if initial_euler_rotation is not None else None
        world_tracking_update_data = {
            'frame_mode': frame_mode,
            'camera_name': camera.name,
            'camera_matrix': current_camera_matrix,
            'deltas': current_deltas,
            'quat_data': current_quat_data,
            'scene_name': scene.name,
            'scale_factor': max(0.01, min(float(getattr(scene, "world_tracking_scale_light", 1.0)), 20.0)),
            'initial_quat': tuple(initial_quat) if initial_quat is not None else None,
            'recording': main.recording
        }

        last_world_tracking_position = [filtered_pos_x, filtered_pos_y, filtered_pos_z]
        last_world_tracking_rotation = [filtered_quat_x, filtered_quat_y, filtered_quat_z, filtered_quat_w]
        _stage_pending_world_tracking_update(world_tracking_update_data)

        # Reduce debug output frequency during recording
        if not hasattr(process_world_tracking_data, "debug_counter"):
            process_world_tracking_data.debug_counter = 0

        process_world_tracking_data.debug_counter += 1
        debug_frequency = 30 if main.recording else 10  # Less frequent during recording
        if process_world_tracking_data.debug_counter % debug_frequency == 0:
            debug_print(f"World tracking: Pos({filtered_pos_x:.3f}, {filtered_pos_y:.3f}, {filtered_pos_z:.3f})")

    except Exception as e:
        debug_print(f"Error processing world tracking data: {e}")

def _should_sync_live_updates_to_animation_frames(main, scene):
    """Return True when live camera motion should only flush on frame changes."""
    if not scene or not getattr(scene, "sync_live_motion_to_animation_light", True):
        return False

    if (
        getattr(main, "custom_playback_active", False)
        and not bpy.app.timers.is_registered(custom_playback_handler)
    ):
        main.custom_playback_active = False
        main.custom_playback_frame = None
        main.custom_playback_last_time = None
        debug_print("Recovered orphaned custom playback state")

    # Keep every live source, including ARCore world tracking, on the animation
    # frame boundary while recording so camera and scene evaluate in one phase.
    if getattr(main, "recording", False) or getattr(main, "custom_playback_active", False):
        return True

    screen = getattr(bpy.context, "screen", None)
    return bool(screen and getattr(screen, "is_animation_playing", False))


def update_camera_from_buffers(force=False):
    """Apply live rotation, walk, vertical, and gesture data to the camera.

    Important motion semantics preserved by this function:
    - sensor rotation is interpreted on Android and arrives here as relative
      (pitch, roll, yaw) deltas against the session baseline
    - world tracking stages only the latest pose and is consumed here once per
      main-thread update to avoid timer-per-packet backlog
    - walk and gesture translation move in the current camera frame
    - gesture rotation keeps one-finger pitch/yaw horizon-locked and uses
      two-finger twist for explicit roll
    """
    global gesture_rotation_delta_buffer, gesture_pitch_accum, gesture_roll_accum, gesture_yaw_accum
    global gesture_walk_buffer, gesture_vertical_buffer
    global initial_euler_rotation, current_received_rotation, current_received_position, gesture_initial_quaternion_rotation
    global recording_data_lock, recording_mode_buffers
    
    try:
        main = get_main_module()

        try:
            from .object_control_mode import is_object_mode
            if is_object_mode():
                # Object mode does not drive the camera transform, but the zoom
                # control still targets the scene camera.
                apply_pending_zoom_step()
                return 0.01667
        except Exception:
            pass
        
        # If server is offline, stop the timer immediately to avoid updates
        if not getattr(main, "server_running", False):
            return None
        
        # During baking, don't process live updates
        if main.baking_in_progress:
            return 0.01667  # Consistent 60 FPS interval
        
        scene_hint = getattr(bpy.context, "scene", None)
        if not force and _should_sync_live_updates_to_animation_frames(main, scene_hint):
            return 0.01667

        # During recording, use different update strategy
        if main.recording:
            return handle_recording_mode_updates(force=force)
        
        # CRITICAL: Enhanced context validation to prevent crashes
        try:
            if not bpy.context or not bpy.context.scene:
                debug_print("Invalid context in update_camera_from_buffers - likely project switch")
                return 0.01667
            
            scene = bpy.context.scene
            camera = scene.camera
            
            if not camera:
                return 0.01667
                
            # Additional validation: ensure camera still exists in the scene
            if camera.name not in bpy.data.objects:
                debug_print(f"Camera '{camera.name}' no longer exists in scene")
                return 0.01667
                
        except Exception as e:
            debug_print(f"Error in context validation: {e}")
            return 0.01667
    except Exception as e:
        debug_print(f"Error in update_camera_from_buffers initialization: {e}")
        return None

    # Pose and lens resolve in one callback/depsgraph phase. In non-AR modes
    # the helper simply advances zoom.
    _apply_world_tracking_and_zoom_phase(main)

    consumed_gesture_rotation = None
    if getattr(main, "gesture_active", False) and not getattr(main, "world_tracking_enabled", False):
        consumed_gesture_rotation = consume_gesture_rotation_deltas()

    camera_motion_applied = False
    rotation_source_applied = False

    if not getattr(main, "world_tracking_enabled", False):
        camera_motion_applied, rotation_source_applied = _apply_pending_camera_motion_frame(camera, scene)

    if getattr(main, "gesture_active", False) and not main.rotation_active and not main.world_tracking_enabled:
        try:
            if gesture_initial_quaternion_rotation is None:
                save_gesture_rotation_baseline()

            if gesture_initial_quaternion_rotation is not None and has_gesture_rotation_offset():
                target_quat = compose_gesture_rotation(gesture_initial_quaternion_rotation.copy())
                target_quat = lock_quaternion_to_horizon(camera, target_quat, scene)
                if camera.rotation_mode == 'QUATERNION':
                    camera.rotation_quaternion = target_quat
                    current_received_rotation = list(target_quat)
                else:
                    new_euler = target_quat.to_euler(camera.rotation_mode)
                    camera.rotation_euler = new_euler
                    current_received_rotation = [new_euler[0], new_euler[1], new_euler[2]]
                rotation_source_applied = True
        except Exception as e:
            debug_print("Error processing gesture-only rotation:", e)

    if getattr(main, "gesture_active", False) and consumed_gesture_rotation and not rotation_source_applied:
        try:
            if apply_incremental_gesture_rotation(
                camera,
                consumed_gesture_rotation[0],
                consumed_gesture_rotation[1],
                consumed_gesture_rotation[2]
            ):
                if camera.rotation_mode == 'QUATERNION':
                    current_received_rotation = list(camera.rotation_quaternion.copy())
                else:
                    current_received_rotation = list(camera.rotation_euler.copy())
        except Exception as e:
            debug_print("Error applying incremental gesture rotation:", e)

    if getattr(main, "gesture_active", False) and gesture_walk_buffer and camera and not getattr(main, "world_tracking_enabled", False):
        if apply_local_walk_buffer(camera, scene, gesture_walk_buffer):
            current_received_position = camera.location.copy()
        gesture_walk_buffer.clear()

    if getattr(main, "gesture_active", False) and gesture_vertical_buffer and camera and not getattr(main, "world_tracking_enabled", False):
        if apply_vertical_buffer(camera, scene, gesture_vertical_buffer):
            current_received_position = camera.location.copy()
        gesture_vertical_buffer.clear()

    camera_control_runtime_active = (
        bool(getattr(main, "rotation_active", False))
        or bool(getattr(main, "walk_enabled", False))
        or bool(getattr(main, "world_tracking_enabled", False))
        or bool(getattr(main, "gesture_active", False))
    )

    # Only enforce the camera lock while a real camera-control runtime is active.
    # Applying this every timer tick while idle interferes with manual viewport interaction.
    if scene.lock_height_light and camera and camera_control_runtime_active:
        current_loc = camera.location.copy()
        current_loc.z = scene.locked_height_light
        camera.location = current_loc
    
    return 0.01667  # Use consistent 60 FPS interval like recording mode

def handle_recording_mode_updates(force=False):
    """Handle camera updates during recording mode with proper data preservation"""
    global recording_mode_buffers, recording_last_update_time, recording_data_lock
    global gesture_walk_buffer, gesture_vertical_buffer
    
    try:
        main = get_main_module()
        
        # Use consistent 60 FPS interval during recording for smooth movement
        current_time = time.time()
        if not force and current_time - recording_last_update_time < 0.01667:  # 60 FPS during recording
            return 0.01667
        
        recording_last_update_time = current_time
        
        # CRITICAL: Validate context before accessing it
        if not bpy.context or not bpy.context.scene:
            debug_print("Invalid context in handle_recording_mode_updates, skipping")
            return 0.01667
        
        # Process accumulated data for recording
        scene = bpy.context.scene
        camera = scene.camera
        
        if not camera:
            return 0.01667

        # Same phase as the transform below, so record_frame_handler samples
        # location, rotation and lens from one coherent camera state.
        _apply_world_tracking_and_zoom_phase(main)

        consumed_gesture_rotation = None
        if getattr(main, "gesture_active", False) and not getattr(main, "world_tracking_enabled", False):
            consumed_gesture_rotation = consume_gesture_rotation_deltas()

        camera_motion_applied = False
        rotation_source_applied = False

        if not getattr(main, "world_tracking_enabled", False):
            camera_motion_applied, rotation_source_applied = apply_camera_motion_from_recording_buffer(camera)

        if getattr(main, "gesture_active", False) and not main.rotation_active and not main.world_tracking_enabled:
            if gesture_initial_quaternion_rotation is None:
                save_gesture_rotation_baseline()
            if gesture_initial_quaternion_rotation is not None and has_gesture_rotation_offset():
                target_quat = compose_gesture_rotation(gesture_initial_quaternion_rotation.copy())
                target_quat = lock_quaternion_to_horizon(camera, target_quat, scene)
                if camera.rotation_mode == 'QUATERNION':
                    camera.rotation_quaternion = target_quat
                else:
                    camera.rotation_euler = target_quat.to_euler(camera.rotation_mode)
                rotation_source_applied = True

        if getattr(main, "gesture_active", False) and consumed_gesture_rotation and not rotation_source_applied:
            apply_incremental_gesture_rotation(
                camera,
                consumed_gesture_rotation[0],
                consumed_gesture_rotation[1],
                consumed_gesture_rotation[2]
            )

        if getattr(main, "gesture_active", False) and gesture_walk_buffer and not getattr(main, "world_tracking_enabled", False):
            apply_local_walk_buffer(camera, scene, gesture_walk_buffer)
            gesture_walk_buffer.clear()

        if getattr(main, "gesture_active", False) and gesture_vertical_buffer and not getattr(main, "world_tracking_enabled", False):
            apply_vertical_buffer(camera, scene, gesture_vertical_buffer)
            gesture_vertical_buffer.clear()

        # CRITICAL: Apply lock_height constraint after all recording updates
        if scene.lock_height_light and camera:
            current_loc = camera.location.copy()
            current_loc.z = scene.locked_height_light
            camera.location = current_loc

        return 0.01667  # Consistent 60 FPS interval during recording

    except Exception as e:
        debug_print(f"Error in recording mode updates: {e}")
        recording_data_lock = False
        return 0.01667

def add_gesture_rotation_delta(pitch, roll, yaw):
    """Queue local gesture rotation deltas.

    Gesture deltas always follow the validated mapping:
    - pitch: 1-finger vertical drag
    - yaw: 1-finger horizontal drag
    - roll: 2-finger twist
    """
    global gesture_rotation_delta_buffer

    gesture_rotation_delta_buffer.append((pitch, roll, yaw))

def reset_gesture_rotation_state():
    """Reset gesture rotation accumulators and pending deltas."""
    global gesture_rotation_delta_buffer, gesture_pitch_accum, gesture_roll_accum, gesture_yaw_accum
    global gesture_initial_quaternion_rotation, gesture_walk_buffer, gesture_vertical_buffer

    gesture_rotation_delta_buffer.clear()
    gesture_pitch_accum = 0.0
    gesture_roll_accum = 0.0
    gesture_yaw_accum = 0.0
    gesture_initial_quaternion_rotation = None
    gesture_walk_buffer.clear()
    gesture_vertical_buffer.clear()

def add_gesture_walk_data(dx, dy, acc):
    """Queue gesture translation without sharing the joystick walk buffer."""
    global gesture_walk_buffer

    gesture_walk_buffer.append((dx, dy, acc))

def add_gesture_vertical_data(norm_y, acc_h):
    """Queue gesture vertical translation without sharing the joystick buffer."""
    global gesture_vertical_buffer

    gesture_vertical_buffer.append((norm_y, acc_h))

def _activate_recording_after_preparation(scene, camera):
    """Start capture/playback only after all future keys were removed."""
    global bake_data, bake_index, zoom_changed_during_recording
    main = get_main_module()
    if main is None or not getattr(main, "recording_preparing", False):
        return False

    main.recording_preparing = False
    # Deselect the camera object if selected
    if camera and camera.select_get():
        camera.select_set(False)
        debug_print("Camera deselected at start of recording to avoid viewport lag.")

    # NOTE: Undo push disabled to prevent crashes - handled at higher level
    # push_undo("Start recording for baking")
    
    # Initialize zoom tracking variable
    zoom_changed_during_recording = False
    debug_print("Zoom tracking initialized for recording")
        
    # Debug: Show initial camera state
    if camera and camera.data:
        lens_unit = camera.data.lens_unit
        if lens_unit == 'MILLIMETERS':
            debug_print(f"Initial camera state: {lens_unit}, lens={camera.data.lens:.2f}mm")
        elif lens_unit == 'FOV':
            debug_print(f"Initial camera state: {lens_unit}, angle={math.degrees(camera.data.angle):.4f}°")
        
    # Safely deselect all objects in the scene
    try:
        if not safe_deselect_all_objects():
            debug_print("Failed to deselect objects for recording start")
        else:
            debug_print("Objects deselected for recording start")
    except Exception as e:
        debug_print(f"Error deselecting objects for recording: {e}")
        
    main.recording = True
    bake_data = []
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
    debug_print("Recording started after cooperative keyframe preparation.")
    return True


def recording_preparation_timer():
    global recording_preparation_state
    state = recording_preparation_state
    main = get_main_module()
    if state is None or main is None or not getattr(main, "recording_preparing", False):
        return None
    try:
        scene = state["scene"]
        camera = state["target"]
        if scene != getattr(bpy.context, "scene", None) or camera.name not in bpy.data.objects:
            raise RuntimeError("Recording target changed while keyframes were being prepared")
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
        _activate_recording_after_preparation(scene, camera)
    except Exception as exc:
        debug_print(f"Error during cooperative recording preparation: {exc}")
        clear_recording_session_state()
    return None


def request_recording_preparation_cancel():
    """Finish the safe cut, then skip capture and restore curve mute states."""
    if recording_preparation_state is None:
        return False
    recording_preparation_state["cancel_requested"] = True
    return True


# --- start_recording ---
def start_recording():
    """Schedule bounded main-thread preparation before recording starts."""
    global recording_preparation_state
    main = get_main_module()
    scene = getattr(bpy.context, "scene", None)
    camera = scene.camera if scene else None
    if main is None or scene is None or camera is None:
        return False
    if main.recording or getattr(main, "recording_preparing", False):
        return False

    state = _create_recording_preparation_state(scene, camera)
    if state is None:
        debug_print("Recording start cancelled because animation curves could not be prepared safely.")
        return False
    recording_preparation_state = state
    main.recording_preparing = True
    if not bpy.app.timers.is_registered(recording_preparation_timer):
        bpy.app.timers.register(recording_preparation_timer, first_interval=0.0)
    debug_print("Recording keyframe preparation scheduled.")
    return True

# --- stop_recording ---
def stop_recording(auto_stopped=False):
    """Stop recording and initiate the baking process."""
    global zoom_changed_during_recording, recording_mode_buffers, recording_end_frame
    main = get_main_module()
    if main.recording:
        recording_end_frame = int(getattr(bpy.context.scene, "frame_current", 0))
        main.recording = False
        # --- Stop custom playback if running ---
        main.custom_playback_active = False
        playback_audio.stop()
        stop_recording_telemetry()
        if bpy.app.timers.is_registered(custom_playback_handler):
            bpy.app.timers.unregister(custom_playback_handler)
        unregister_record_handler()

        recording_mode_buffers = {
            'camera_motion': [],
            'world_tracking': []
        }
        _reset_pending_camera_motion_frame(reset_recording=False)
        reset_smooth_filters()
        debug_print("Unified camera motion buffers cleared on recording stop.")

        # NOTE: Undo push disabled to prevent crashes - handled at higher level
        # push_undo("Bake Camera Keyframes")
        
        debug_print("Using ultra-only baking method")
        bpy.app.timers.register(bake_keyframes, first_interval=0.1)
    return None

def _recording_rotation_as_quaternion(rotation, rotation_mode):
    if rotation is None:
        return None
    quaternion = (
        rotation.copy()
        if rotation_mode == 'QUATERNION'
        else rotation.to_quaternion()
    )
    if quaternion.magnitude > 0.0:
        quaternion.normalize()
    return quaternion


def _map_recording_transform_to_boundary(current_location, current_rotation, rotation_mode):
    """Rigidly align a continued take with the animation pose at its cursor."""
    global recording_continuity_source_location
    global recording_continuity_source_rotation
    global recording_continuity_rotation_offset
    global recording_continuity_location_rotation_offset
    global recording_continuity_last_rotation

    mapped_rotation = current_rotation
    raw_quaternion = _recording_rotation_as_quaternion(current_rotation, rotation_mode)
    if recording_boundary_rotation is not None and raw_quaternion is not None:
        boundary_quaternion = _recording_rotation_as_quaternion(
            recording_boundary_rotation,
            rotation_mode,
        )
        if recording_continuity_source_rotation is None:
            recording_continuity_source_rotation = raw_quaternion.copy()
            recording_continuity_rotation_offset = (
                boundary_quaternion @ raw_quaternion.inverted()
            )
            recording_continuity_rotation_offset.normalize()
            mapped_rotation = recording_boundary_rotation.copy()
        else:
            mapped_quaternion = recording_continuity_rotation_offset @ raw_quaternion
            mapped_quaternion.normalize()
            if rotation_mode == 'QUATERNION':
                compatibility_quaternion = _recording_rotation_as_quaternion(
                    recording_continuity_last_rotation,
                    rotation_mode,
                )
                if (
                    compatibility_quaternion is not None
                    and compatibility_quaternion.dot(mapped_quaternion) < 0.0
                ):
                    mapped_quaternion.negate()
                mapped_rotation = mapped_quaternion
            else:
                compatibility_euler = (
                    recording_continuity_last_rotation
                    if recording_continuity_last_rotation is not None
                    else recording_boundary_rotation
                )
                mapped_rotation = mapped_quaternion.to_euler(
                    rotation_mode,
                    compatibility_euler,
                )
        recording_continuity_last_rotation = mapped_rotation.copy()

    mapped_location = current_location
    if recording_boundary_location is not None and current_location is not None:
        if recording_continuity_source_location is None:
            recording_continuity_source_location = current_location.copy()
            recording_continuity_location_rotation_offset = (
                recording_continuity_rotation_offset.copy()
                if recording_continuity_rotation_offset is not None
                else None
            )
            mapped_location = recording_boundary_location.copy()
        else:
            location_delta = current_location - recording_continuity_source_location
            if recording_continuity_location_rotation_offset is not None:
                location_delta = recording_continuity_location_rotation_offset @ location_delta
            mapped_location = recording_boundary_location + location_delta

    return mapped_location, mapped_rotation


def _map_recording_lens_to_boundary(current_lens_value_mm):
    global recording_continuity_source_lens

    if recording_boundary_lens is None or current_lens_value_mm is None:
        return current_lens_value_mm
    if recording_continuity_source_lens is None:
        recording_continuity_source_lens = float(current_lens_value_mm)
        return float(recording_boundary_lens)
    return float(recording_boundary_lens) + (
        float(current_lens_value_mm) - recording_continuity_source_lens
    )


# --- record_frame_handler ---
def record_frame_handler(scene):
    """Record the current frame data for baking with improved data capture."""
    global bake_data, recording_mode_buffers, zoom_changed_during_recording
    main = get_main_module()
    
    if not main.recording:
        return
        
    camera = scene.camera
    if not camera:
        return
        
    try:
        # Get previous rotation/location/zoom if available
        prev_rotation = None
        prev_location = None
        prev_lens_value = None
        if bake_data:
            prev_entry = bake_data[-1]
            prev_rotation = prev_entry["rotation"]
            prev_location = prev_entry["location"]
            prev_lens_value = prev_entry.get("lens_value")  # Always in millimeters

        # Current values from camera
        current_rotation = None
        current_location = None
        sensor_rotation_active, sensor_walk_active = _get_recording_camera_motion_channel_activity()
        
        if recording_capture_rotation and (
            main.rotation_active
            or sensor_rotation_active
            or main.world_tracking_enabled
            or getattr(main, "gesture_active", False)
        ):
            if camera.rotation_mode == 'QUATERNION':
                current_rotation = camera.rotation_quaternion.copy()
            else:
                current_rotation = camera.rotation_euler.copy()
                
        if recording_capture_location and (
            main.walk_enabled
            or sensor_walk_active
            or main.world_tracking_enabled
            or getattr(main, "gesture_active", False)
        ):
            current_location = camera.location.copy()

        current_location, current_rotation = _map_recording_transform_to_boundary(
            current_location,
            current_rotation,
            camera.rotation_mode,
        )
        
        # Check if change exceeds threshold
        should_record = False
        threshold = getattr(scene, "keyframe_threshold_light", 0.001)
        
        # Check rotation changes
        if current_rotation and prev_rotation:
            if camera.rotation_mode == 'QUATERNION':
                try:
                    rot_diff = prev_rotation.rotation_difference(current_rotation).angle
                except Exception:
                    rot_diff = 0.0
            else:
                rot_diff = sum(abs(current_rotation[i] - prev_rotation[i]) for i in range(3))
            
            if rot_diff > threshold:
                should_record = True
                debug_print(f"Rotation change: {rot_diff:.5f} > {threshold:.5f}")
        elif current_rotation:
            should_record = True
            debug_print("First rotation frame - recording")
        
        # Check location changes
        if current_location and prev_location:
            loc_diff = sum(abs(current_location[i] - prev_location[i]) for i in range(3))
            if loc_diff > threshold:
                should_record = True
                debug_print(f"Location change: {loc_diff:.5f} > {threshold:.5f}")
        elif current_location:
            should_record = True
            debug_print("First location frame - recording")
        
        # Check zoom changes - always capture in millimeters for baking
        camera_data = camera.data
        lens_unit = camera_data.lens_unit
        current_lens_value_mm = None
        
        if lens_unit == 'MILLIMETERS':
            # Direct capture of lens value
            current_lens_value_mm = camera_data.lens
        elif lens_unit == 'FOV':
            # Convert FOV to millimeters for storage
            angle_rad = camera_data.angle
            sensor_width = getattr(camera_data, 'sensor_width', 36.0)
            current_lens_value_mm = sensor_width / (2 * math.tan(angle_rad / 2))
            debug_print(f"FOV {math.degrees(angle_rad):.4f}° converted to {current_lens_value_mm:.2f}mm")

        current_lens_value_mm = _map_recording_lens_to_boundary(current_lens_value_mm)
        
        # Check for changes using the millimeter value
        if current_lens_value_mm is not None:
            if prev_lens_value is not None:
                lens_diff = abs(current_lens_value_mm - prev_lens_value)
                if lens_diff > 0.001:  # Small threshold for lens changes
                    should_record = True
                    zoom_changed_during_recording = True
                    debug_print(f"Zoom change detected: {lens_diff:.5f}mm - zoom_changed_during_recording set to True")
            else:
                # First frame with zoom data
                should_record = True
                debug_print("First zoom frame - recording")
        
        # Always record start and end frames
        if scene.frame_current == scene.frame_start or scene.frame_current == scene.frame_end:
            should_record = True
            debug_print(f"Recording start/end frame {scene.frame_current}")
        
        # Record significant motion even without large positional changes
        # This helps capture smooth motion during fast movements
        if len(recording_mode_buffers['camera_motion']) > 5:
            # Force recording every few frames if we have active data
            frame_interval = 3  # Record every 3 frames during active motion
            if scene.frame_current % frame_interval == 0:
                should_record = True
                debug_print(f"Interval recording at frame {scene.frame_current}")
        
        # Record the frame
        if should_record:
            # Always store lens value in millimeters for baking
            entry = {
                "frame": scene.frame_current,
                "rotation": current_rotation,
                "rotation_mode": camera.rotation_mode,
                "location": current_location,
                "lens_unit": lens_unit,  # Keep for reference
                "lens_value": current_lens_value_mm,  # Always in millimeters
                "angle_value": None  # Not used anymore
            }
            
            # Avoid duplicate frame entries
            if not bake_data or bake_data[-1]["frame"] != scene.frame_current:
                bake_data.append(entry)
                debug_print(f"Frame {scene.frame_current} recorded for bake (total: {len(bake_data)})")
                
                # Debug output for zoom data
                if current_lens_value_mm is not None:
                    if lens_unit == 'MILLIMETERS':
                        debug_print(f"  - Lens value recorded: {current_lens_value_mm:.2f}mm")
                    elif lens_unit == 'FOV':
                        debug_print(f"  - FOV converted and recorded: {current_lens_value_mm:.2f}mm")

        # Auto-stop at end frame
        if scene.frame_current == scene.frame_end:
            debug_print("Reached end frame, auto-stopping recording")
            debug_print(f"Final recording state: zoom_changed_during_recording={zoom_changed_during_recording}, total frames recorded={len(bake_data)}")
            stop_recording(auto_stopped=True)
            
    except Exception as e:
        debug_print(f"Error in record_frame_handler: {e}")

# --- register_record_handler ---
def register_record_handler():
    """Register the recording frame handler."""
    if record_frame_handler not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(record_frame_handler)

# --- unregister_record_handler ---
def unregister_record_handler():
    """Unregister the recording frame handler."""
    if record_frame_handler in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(record_frame_handler)

def _get_custom_playback_timer_interval(scene, playback_frame, callback_started_at):
    """Schedule the next callback at the next animation-frame boundary."""
    try:
        fps = float(scene.render.fps)
        fps_base = float(scene.render.fps_base) or 1.0
        scene_fps = fps / fps_base
        if scene_fps <= 0.0:
            return CUSTOM_PLAYBACK_FALLBACK_TIMER_INTERVAL_SECONDS

        fractional_frame = float(playback_frame) - math.floor(float(playback_frame))
        frames_until_next = 1.0 - fractional_frame
        seconds_until_next = frames_until_next / scene_fps
        callback_elapsed = max(0.0, time.perf_counter() - callback_started_at)
        return max(
            CUSTOM_PLAYBACK_MIN_TIMER_INTERVAL_SECONDS,
            seconds_until_next - callback_elapsed,
        )
    except Exception:
        return CUSTOM_PLAYBACK_FALLBACK_TIMER_INTERVAL_SECONDS

def custom_playback_handler():
    """Handle custom playback, updating frames based on actual time"""
    # Import here to avoid circular imports
    main = get_main_module()

    # Use main module variables instead of local ones
    if not main.custom_playback_active:
        return None

    # CRITICAL: Validate context before accessing it
    try:
        if not bpy.context or not bpy.context.scene:
            debug_print("Invalid context in custom_playback_handler, stopping playback")
            main.custom_playback_active = False
            return None
            
        scene = bpy.context.scene
        current_time = time.perf_counter()
    except Exception as e:
        debug_print(f"Error accessing context in custom_playback_handler: {e}")
        main.custom_playback_active = False
        return None

    # Initialize the frame on first run: START FROM CURRENT FRAME, not frame_start
    if main.custom_playback_frame is None or main.custom_playback_last_time is None:
        main.custom_playback_frame = float(scene.frame_current)
        main.custom_playback_last_time = current_time
        playback_audio.start(scene, main.custom_playback_frame, custom_playback_handler)
        return _get_custom_playback_timer_interval(
            scene,
            main.custom_playback_frame,
            current_time,
        )

    # Calculate time delta and convert to frames
    time_delta = current_time - main.custom_playback_last_time
    frame_delta = time_delta * scene.render.fps / scene.render.fps_base

    # Compute the next frame, but do not advance past scene.frame_end
    next_frame = main.custom_playback_frame + frame_delta
    if next_frame >= scene.frame_end:
        playback_audio.stop()
        # Clamp to end frame
        scene.frame_set(scene.frame_end)
        main.custom_playback_frame = float(scene.frame_end)
        # Send RECORD_AUTO_STOPPED to client
        if main.udp_socket and main.last_client_addr:
            send_udp_json(main.udp_socket, main.last_client_addr, "record_auto_stopped")
            debug_print("RECORD_AUTO_STOPPED sent to client (from custom_playback_handler).")
        main.custom_playback_active = False
        main.custom_playback_last_time = None
        stop_recording()
        return None  # Stop the timer

    # Avoid redundant depsgraph evaluation when the integer frame did not change.
    frame_to_set = int(next_frame)
    current_frame_int = int(scene.frame_current)
    sample_custom_playback_telemetry(scene, time_delta, frame_delta, frame_to_set, current_frame_int)
    frame_changed = frame_to_set != current_frame_int
    if frame_changed:
        scene.frame_set(frame_to_set)
    main.custom_playback_frame = next_frame  # Update the playback frame
    playback_audio.sync(next_frame)

    # Update last time
    main.custom_playback_last_time = current_time

    # timeline_frame_change_handler is the single source of frame notifications
    # after scene.frame_set(), avoiding a duplicate UDP packet for the same frame.
    return _get_custom_playback_timer_interval(scene, next_frame, current_time)

def apply_butterworth_smoothing():
    """Apply Butterworth smoothing to both rotation and location keyframes, handling both Euler and Quaternion modes."""
    scene = bpy.context.scene
    camera = scene.camera
    if not camera:
        debug_print("No active camera found.")
        return
    if not (camera.animation_data and camera.animation_data.action):
        debug_print("No animation data found on the active camera.")
        return
    
    # Set up camera selection and mode with safe context handling
    try:
        # Safely deselect all objects
        if not safe_deselect_all_objects():
            debug_print("Failed to deselect objects for butterworth smoothing")
        
        # Select and activate camera
        camera.select_set(True)
        if bpy.context.view_layer:
            bpy.context.view_layer.objects.active = camera
        
        # Set to object mode safely
        if bpy.context.object and bpy.context.object.mode != 'OBJECT':
            for area in bpy.context.screen.areas:
                if area.type == 'VIEW_3D':
                    with bpy.context.temp_override(area=area):
                        if bpy.ops.object.mode_set.poll():
                            bpy.ops.object.mode_set(mode='OBJECT')
                    break
        
        debug_print("Camera setup for butterworth smoothing completed")
    except Exception as e:
        debug_print(f"Error setting up camera for butterworth smoothing: {e}")
        return
    
    # Find or create Graph Editor area
    graph_area = None
    was_newly_created = False  # Track if we created a new area
    
    # First, check if Graph Editor already exists
    for area in bpy.context.screen.areas:
        if area.type == 'GRAPH_EDITOR':
            graph_area = area
            debug_print("Found existing Graph Editor area")
            break
    
    # If no Graph Editor exists, check for compatible areas to convert
    if not graph_area:
        compatible_areas = []
        for area in bpy.context.screen.areas:
            if area.type in ['DOPESHEET_EDITOR', 'TIMELINE', 'DRIVERS', 'NLA_EDITOR']:
                compatible_areas.append(area)
        
        if compatible_areas:
            # Convert the first compatible area to Graph Editor
            area_to_convert = compatible_areas[0]
            debug_print(f"Converting {area_to_convert.type} to Graph Editor")
            
            # Use area override to change the editor type
            with bpy.context.temp_override(area=area_to_convert):
                # Change the editor type to Graph Editor
                area_to_convert.type = 'GRAPH_EDITOR'
                graph_area = area_to_convert
                debug_print(f"Successfully converted {area_to_convert.type} to Graph Editor")
        else:
            # No compatible areas found, create a new Graph Editor with minimal size
            debug_print("No compatible areas found, creating new Graph Editor with minimal size")
            
            # Split the 3D View area to create a new area with minimal size
            for area in bpy.context.screen.areas:
                if area.type == 'VIEW_3D':
                    # Split the area vertically with minimal size for Graph Editor (95% for 3D View, 5% for Graph Editor)
                    with bpy.context.temp_override(area=area):
                        bpy.ops.screen.area_split(direction='VERTICAL', factor=0.95)
                    
                    # Find the newly created area (should be the bottom one)
                    areas_after_split = [a for a in bpy.context.screen.areas if a.type == 'VIEW_3D']
                    if len(areas_after_split) > 1:
                        # The last area should be the bottom one
                        new_area = areas_after_split[-1]
                        new_area.type = 'GRAPH_EDITOR'
                        graph_area = new_area
                        was_newly_created = True  # Mark as newly created
                        debug_print("Created new Graph Editor area with minimal size")
                    break
    
    if not graph_area:
        debug_print("Failed to find or create Graph Editor area. Cannot apply smoothing.")
        return
    
    # Apply Butterworth smoothing using the Graph Editor area
    with bpy.context.temp_override(area=graph_area):
        has_fcurves = False
        rotation_keyframes_found = False
        location_keyframes_found = False
        
        action = camera.animation_data.action
        slot = camera.animation_data.action_slot if hasattr(camera.animation_data, 'action_slot') else None
        fcurves = get_action_fcurves(action, slot)
        camera_data_action = (
            camera.data.animation_data.action
            if camera.data and camera.data.animation_data and camera.data.animation_data.action
            else None
        )
        camera_data_slot = (
            camera.data.animation_data.action_slot
            if camera.data and camera.data.animation_data and hasattr(camera.data.animation_data, 'action_slot')
            else None
        )
        camera_data_fcurves = get_action_fcurves(camera_data_action, camera_data_slot) if camera_data_action else []
        
        # Clear selection on camera-data curves so focal length is never included
        # by the global post-bake smoothing operators.
        for fcurve in camera_data_fcurves:
            fcurve.select = False
            for keyframe in fcurve.keyframe_points:
                keyframe.select_control_point = False
                keyframe.select_left_handle = False
                keyframe.select_right_handle = False

        # Determine what rotation mode keyframes exist and select appropriate curves
        for fcurve in fcurves:
            fcurve.select = False  # Start with all deselected
            for keyframe in fcurve.keyframe_points:
                keyframe.select_control_point = False
                keyframe.select_left_handle = False
                keyframe.select_right_handle = False
            
            # Check for location keyframes
            if _is_location_fcurve(fcurve) and recording_capture_location:
                selected_keyframes = [
                    keyframe for keyframe in fcurve.keyframe_points
                    if _is_keyframe_in_recording_range(keyframe)
                ]
                if selected_keyframes:
                    fcurve.select = True
                    has_fcurves = True
                    location_keyframes_found = True
                    for keyframe in selected_keyframes:
                        keyframe.select_control_point = True
                    debug_print(f"Selected location fcurve: {fcurve.data_path}[{fcurve.array_index}]")
            
            # Check for rotation keyframes - handle both Euler and Quaternion
            elif _is_rotation_fcurve(fcurve) and recording_capture_rotation:
                selected_keyframes = [
                    keyframe for keyframe in fcurve.keyframe_points
                    if _is_keyframe_in_recording_range(keyframe)
                ]
                if selected_keyframes:
                    fcurve.select = True
                    has_fcurves = True
                    rotation_keyframes_found = True
                    for keyframe in selected_keyframes:
                        keyframe.select_control_point = True
                    debug_print(f"Selected rotation fcurve: {fcurve.data_path}[{fcurve.array_index}]")
            
        if not has_fcurves:
            debug_print("No rotation or location keyframes found on the active camera.")
            return
        
        # Log what we found
        if rotation_keyframes_found and location_keyframes_found:
            debug_print("Found both rotation and location keyframes for smoothing")
        elif rotation_keyframes_found:
            debug_print("Found rotation keyframes for smoothing")
        elif location_keyframes_found:
            debug_print("Found location keyframes for smoothing")
        
        # Apply Butterworth smoothing to selected curves
        try:
            if bpy.ops.graph.butterworth_smooth.poll():
                bpy.ops.graph.butterworth_smooth(
                    cutoff_frequency=bpy.context.scene.butterworth_factor_light,
                    filter_order=4,
                    samples_per_frame=1,
                    blend=1.0,
                    blend_in_out=1
                )
                debug_print("Butterworth smoothing applied successfully")
            else:
                debug_print("Butterworth smoothing operator not available")
                return
            
            # Provide detailed feedback about what was smoothed
            smoothed_types = []
            if rotation_keyframes_found:
                # Check which rotation mode was actually smoothed
                has_euler = any("rotation_euler" in fc.data_path for fc in fcurves if fc.select)
                has_quaternion = any("rotation_quaternion" in fc.data_path for fc in fcurves if fc.select)
                
                if has_euler and has_quaternion:
                    smoothed_types.append("rotation (Euler & Quaternion)")
                elif has_euler:
                    smoothed_types.append("rotation (Euler XYZ)")
                elif has_quaternion:
                    smoothed_types.append("rotation (Quaternion WXYZ)")
            
            if location_keyframes_found:
                smoothed_types.append("location (XYZ)")
            
            smoothed_description = " and ".join(smoothed_types)
            debug_print(f"Butterworth smoothing applied to camera keyframes: {smoothed_description}")
            
        except Exception as e:
            debug_print(f"Error applying Butterworth smoothing: {e}")
            return
    
    # Remove the Graph Editor area if it was newly created
    if was_newly_created and graph_area:
        try:
            # Find the area again to make sure it still exists
            current_graph_area = None
            for area in bpy.context.screen.areas:
                if area == graph_area and area.type == 'GRAPH_EDITOR':
                    current_graph_area = area
                    break
            
            if current_graph_area:
                # Remove the area
                with bpy.context.temp_override(area=current_graph_area):
                    bpy.ops.screen.area_close()
                debug_print("Removed newly created Graph Editor area after applying Butterworth smoothing")
            else:
                debug_print("Graph Editor area no longer exists, cannot remove")
        except Exception as e:
            debug_print(f"Error removing Graph Editor area: {e}")

def apply_gaussian_smoothing():
    if bpy.app.version < (5, 0, 0):
        debug_print("Gaussian smoothing not available in this Blender version")
        return False
    scene = bpy.context.scene
    camera = scene.camera
    if not camera:
        debug_print("No active camera found.")
        return False
    if not (camera.animation_data and camera.animation_data.action):
        debug_print("No animation data found on the active camera.")
        return False
    try:
        if not safe_deselect_all_objects():
            debug_print("Failed to deselect objects for gaussian smoothing")
        camera.select_set(True)
        if bpy.context.view_layer:
            bpy.context.view_layer.objects.active = camera
        if bpy.context.object and bpy.context.object.mode != 'OBJECT':
            for area in bpy.context.screen.areas:
                if area.type == 'VIEW_3D':
                    with bpy.context.temp_override(area=area):
                        if bpy.ops.object.mode_set.poll():
                            bpy.ops.object.mode_set(mode='OBJECT')
                    break
        debug_print("Camera setup for gaussian smoothing completed")
    except Exception as e:
        debug_print(f"Error setting up camera for gaussian smoothing: {e}")
        return False
    graph_area = None
    was_newly_created = False
    for area in bpy.context.screen.areas:
        if area.type == 'GRAPH_EDITOR':
            graph_area = area
            debug_print("Found existing Graph Editor area")
            break
    if not graph_area:
        compatible_areas = []
        for area in bpy.context.screen.areas:
            if area.type in ['DOPESHEET_EDITOR', 'TIMELINE', 'DRIVERS', 'NLA_EDITOR']:
                compatible_areas.append(area)
        if compatible_areas:
            area_to_convert = compatible_areas[0]
            debug_print(f"Converting {area_to_convert.type} to Graph Editor")
            with bpy.context.temp_override(area=area_to_convert):
                area_to_convert.type = 'GRAPH_EDITOR'
                graph_area = area_to_convert
                debug_print(f"Successfully converted {area_to_convert.type} to Graph Editor")
        else:
            debug_print("No compatible areas found, creating new Graph Editor with minimal size")
            for area in bpy.context.screen.areas:
                if area.type == 'VIEW_3D':
                    with bpy.context.temp_override(area=area):
                        bpy.ops.screen.area_split(direction='VERTICAL', factor=0.95)
                    areas_after_split = [a for a in bpy.context.screen.areas if a.type == 'VIEW_3D']
                    if len(areas_after_split) > 1:
                        new_area = areas_after_split[-1]
                        new_area.type = 'GRAPH_EDITOR'
                        graph_area = new_area
                        was_newly_created = True
                        debug_print("Created new Graph Editor area with minimal size")
                    break
    if not graph_area:
        debug_print("Failed to find or create Graph Editor area. Cannot apply smoothing.")
        return False
    with bpy.context.temp_override(area=graph_area):
        has_fcurves = False
        rotation_keyframes_found = False
        location_keyframes_found = False
        action = camera.animation_data.action
        slot = camera.animation_data.action_slot if hasattr(camera.animation_data, 'action_slot') else None
        fcurves = get_action_fcurves(action, slot)
        camera_data_action = (
            camera.data.animation_data.action
            if camera.data and camera.data.animation_data and camera.data.animation_data.action
            else None
        )
        camera_data_slot = (
            camera.data.animation_data.action_slot
            if camera.data and camera.data.animation_data and hasattr(camera.data.animation_data, 'action_slot')
            else None
        )
        camera_data_fcurves = get_action_fcurves(camera_data_action, camera_data_slot) if camera_data_action else []

        for fcurve in camera_data_fcurves:
            fcurve.select = False
            for keyframe in fcurve.keyframe_points:
                keyframe.select_control_point = False
                keyframe.select_left_handle = False
                keyframe.select_right_handle = False

        for fcurve in fcurves:
            fcurve.select = False
            for keyframe in fcurve.keyframe_points:
                keyframe.select_control_point = False
                keyframe.select_left_handle = False
                keyframe.select_right_handle = False
            if _is_location_fcurve(fcurve) and recording_capture_location:
                selected_keyframes = [
                    keyframe for keyframe in fcurve.keyframe_points
                    if _is_keyframe_in_recording_range(keyframe)
                ]
                if selected_keyframes:
                    fcurve.select = True
                    has_fcurves = True
                    location_keyframes_found = True
                    for keyframe in selected_keyframes:
                        keyframe.select_control_point = True
                    debug_print(f"Selected location fcurve: {fcurve.data_path}[{fcurve.array_index}]")
            elif _is_rotation_fcurve(fcurve) and recording_capture_rotation:
                selected_keyframes = [
                    keyframe for keyframe in fcurve.keyframe_points
                    if _is_keyframe_in_recording_range(keyframe)
                ]
                if selected_keyframes:
                    fcurve.select = True
                    has_fcurves = True
                    rotation_keyframes_found = True
                    for keyframe in selected_keyframes:
                        keyframe.select_control_point = True
                    debug_print(f"Selected rotation fcurve: {fcurve.data_path}[{fcurve.array_index}]")
        if not has_fcurves:
            debug_print("No rotation or location keyframes found on the active camera.")
            return False
        if rotation_keyframes_found and location_keyframes_found:
            debug_print("Found both rotation and location keyframes for smoothing")
        elif rotation_keyframes_found:
            debug_print("Found rotation keyframes for smoothing")
        elif location_keyframes_found:
            debug_print("Found location keyframes for smoothing")
        try:
            if bpy.ops.graph.gaussian_smooth.poll():
                gaussian_percent = bpy.context.scene.gaussian_factor_light
                gaussian_factor = gaussian_percent / 100.0 if gaussian_percent > 1.0 else gaussian_percent
                bpy.ops.graph.gaussian_smooth(
                    factor=gaussian_factor
                )
                debug_print("Gaussian smoothing applied successfully")
            else:
                debug_print("Gaussian smoothing operator not available")
                return False
            smoothed_types = []
            if rotation_keyframes_found:
                has_euler = any("rotation_euler" in fc.data_path for fc in fcurves if fc.select)
                has_quaternion = any("rotation_quaternion" in fc.data_path for fc in fcurves if fc.select)
                if has_euler and has_quaternion:
                    smoothed_types.append("rotation (Euler & Quaternion)")
                elif has_euler:
                    smoothed_types.append("rotation (Euler XYZ)")
                elif has_quaternion:
                    smoothed_types.append("rotation (Quaternion WXYZ)")
            if location_keyframes_found:
                smoothed_types.append("location (XYZ)")
            smoothed_description = " and ".join(smoothed_types)
            debug_print(f"Gaussian smoothing applied to camera keyframes: {smoothed_description}")
        except Exception as e:
            debug_print(f"Error applying Gaussian smoothing: {e}")
            return False
    if was_newly_created and graph_area:
        try:
            current_graph_area = None
            for area in bpy.context.screen.areas:
                if area == graph_area and area.type == 'GRAPH_EDITOR':
                    current_graph_area = area
                    break
            if current_graph_area:
                with bpy.context.temp_override(area=current_graph_area):
                    bpy.ops.screen.area_close()
                debug_print("Removed newly created Graph Editor area after applying Gaussian smoothing")
            else:
                debug_print("Graph Editor area no longer exists, cannot remove")
        except Exception as e:
            debug_print(f"Error removing Graph Editor area: {e}")
    return True

def _is_blender_main_thread():
    """Return whether Blender RNA and operators are safe to access."""
    return threading.current_thread() is threading.main_thread()

def _get_all_action_fcurves():
    """Collect every F-Curve so operator selection can be isolated and restored."""
    result = []
    seen = set()
    for action in bpy.data.actions:
        slots = list(action.slots) if hasattr(action, 'slots') and action.slots else [None]
        for slot in slots:
            for fcurve in get_action_fcurves(action, slot):
                pointer = fcurve.as_pointer()
                if pointer not in seen:
                    seen.add(pointer)
                    result.append(fcurve)
    return result

def _capture_and_clear_fcurve_selection(fcurves):
    """Clear all curve selections and retain only states that must be restored."""
    selected_states = []
    for fcurve in fcurves:
        keyframe_states = [
            (
                keyframe,
                keyframe.select_control_point,
                keyframe.select_left_handle,
                keyframe.select_right_handle,
            )
            for keyframe in fcurve.keyframe_points
        ]
        if fcurve.select or any(
            control or left or right
            for _, control, left, right in keyframe_states
        ):
            selected_states.append((fcurve, fcurve.select, keyframe_states))

        fcurve.select = False
        for keyframe in fcurve.keyframe_points:
            keyframe.select_control_point = False
            keyframe.select_left_handle = False
            keyframe.select_right_handle = False
    return selected_states

def _restore_fcurve_selection(fcurves, selected_states):
    """Remove temporary selections and restore the user's previous state."""
    for fcurve in fcurves:
        fcurve.select = False
        for keyframe in fcurve.keyframe_points:
            keyframe.select_control_point = False
            keyframe.select_left_handle = False
            keyframe.select_right_handle = False

    for fcurve, curve_selected, keyframe_states in selected_states:
        try:
            fcurve.select = curve_selected
            for keyframe, control, left, right in keyframe_states:
                keyframe.select_control_point = control
                keyframe.select_left_handle = left
                keyframe.select_right_handle = right
        except ReferenceError:
            continue

def apply_gaussian_smoothing_to_zoom(camera, factor=ZOOM_GAUSSIAN_FACTOR):
    """Apply Gaussian smoothing exclusively to the camera-data lens F-Curve."""
    if not _is_blender_main_thread():
        debug_print("Skipped zoom Gaussian smoothing outside Blender's main thread")
        return False
    if bpy.app.version < (5, 0, 0):
        debug_print("Zoom Gaussian smoothing is disabled before Blender 5.0")
        return False

    graph_area = None
    converted_area = None
    converted_area_type = None
    all_fcurves = []
    selected_states = []
    selected_objects = []
    active_object = None
    graph_settings = {}

    try:
        if not camera or not camera.data:
            debug_print("No active camera found for zoom smoothing")
            return False
        if not camera.data.animation_data or not camera.data.animation_data.action:
            debug_print("No focal-length animation data found for zoom smoothing")
            return False
        if not bpy.context.window or not bpy.context.screen or not bpy.context.view_layer:
            debug_print("No window context available for zoom Gaussian smoothing")
            return False

        action = camera.data.animation_data.action
        slot = camera.data.animation_data.action_slot if hasattr(camera.data.animation_data, 'action_slot') else None
        lens_fcurves = [
            fcurve
            for fcurve in get_action_fcurves(action, slot)
            if fcurve.data_path == "lens"
        ]
        if not lens_fcurves:
            debug_print("No lens F-Curve found for zoom Gaussian smoothing")
            return False

        for area in bpy.context.screen.areas:
            if area.type == 'GRAPH_EDITOR':
                graph_area = area
                break

        if not graph_area:
            compatible_types = {
                'TIMELINE',
                'DOPESHEET_EDITOR',
                'NLA_EDITOR',
                'VIEW_3D',
            }
            converted_area = next(
                (area for area in bpy.context.screen.areas if area.type in compatible_types),
                None,
            )
            if not converted_area:
                debug_print("No compatible editor available for zoom Gaussian smoothing")
                return False
            converted_area_type = converted_area.type
            converted_area.type = 'GRAPH_EDITOR'
            graph_area = converted_area

        window_region = next(
            (region for region in graph_area.regions if region.type == 'WINDOW'),
            None,
        )
        if not window_region:
            debug_print("Graph Editor has no window region for zoom Gaussian smoothing")
            return False

        graph_space = graph_area.spaces.active
        graph_settings["mode"] = graph_space.mode
        graph_space.mode = 'FCURVES'
        dopesheet = graph_space.dopesheet
        for setting, temporary_value in (
            ("show_only_selected", False),
            ("show_only_slot_of_active_object", False),
            ("show_only_errors", False),
            ("filter_text", ""),
            ("use_filter_invert", False),
        ):
            if hasattr(dopesheet, setting):
                graph_settings[setting] = getattr(dopesheet, setting)
                setattr(dopesheet, setting, temporary_value)

        selected_objects = list(bpy.context.selected_objects)
        active_object = bpy.context.view_layer.objects.active
        safe_deselect_all_objects()
        if not safe_select_and_activate_camera(camera):
            debug_print("Failed to activate the camera for zoom Gaussian smoothing")
            return False

        all_fcurves = _get_all_action_fcurves()
        selected_states = _capture_and_clear_fcurve_selection(all_fcurves)
        for fcurve in lens_fcurves:
            selected_keyframes = [
                keyframe for keyframe in fcurve.keyframe_points
                if _is_keyframe_in_recording_range(keyframe)
            ]
            fcurve.select = bool(selected_keyframes)
            for keyframe in selected_keyframes:
                keyframe.select_control_point = True

        override = {
            "window": bpy.context.window,
            "screen": bpy.context.screen,
            "area": graph_area,
            "region": window_region,
            "active_object": camera,
            "object": camera,
            "selected_objects": [camera],
            "selected_editable_objects": [camera],
        }
        with bpy.context.temp_override(**override):
            if not bpy.ops.graph.gaussian_smooth.poll():
                debug_print("Gaussian smoothing operator is unavailable for the lens F-Curve")
                return False
            bpy.ops.graph.gaussian_smooth(factor=float(factor))

        for fcurve in lens_fcurves:
            fcurve.update()
        debug_print(
            f"Applied Gaussian smoothing at {float(factor) * 100.0:.0f}% "
            "exclusively to focal-length keyframes"
        )
        return True
    except Exception as e:
        debug_print(f"Error applying Gaussian smoothing to zoom keyframes: {e}")
        return False
    finally:
        if all_fcurves:
            _restore_fcurve_selection(all_fcurves, selected_states)

        if bpy.context.view_layer:
            safe_deselect_all_objects()
            for selected_object in selected_objects:
                try:
                    if selected_object.name in bpy.context.view_layer.objects:
                        selected_object.select_set(True)
                except ReferenceError:
                    continue
            try:
                if active_object and active_object.name in bpy.context.view_layer.objects:
                    bpy.context.view_layer.objects.active = active_object
            except ReferenceError:
                pass

        if graph_area and graph_area.type == 'GRAPH_EDITOR':
            graph_space = graph_area.spaces.active
            if "mode" in graph_settings:
                graph_space.mode = graph_settings["mode"]
            dopesheet = graph_space.dopesheet
            for setting, original_value in graph_settings.items():
                if setting != "mode" and hasattr(dopesheet, setting):
                    setattr(dopesheet, setting, original_value)

        if converted_area and converted_area_type and converted_area.type == 'GRAPH_EDITOR':
            converted_area.type = converted_area_type

def stabilize_zoom_keyframe_interpolation(camera):
    """Force lens keyframes to use non-overshooting interpolation after baking."""
    try:
        if not camera or not camera.data:
            return
        if not camera.data.animation_data or not camera.data.animation_data.action:
            return

        action = camera.data.animation_data.action
        slot = camera.data.animation_data.action_slot if hasattr(camera.data.animation_data, 'action_slot') else None
        fcurves = get_action_fcurves(action, slot)

        stabilized_points = 0
        for fcurve in fcurves:
            if fcurve.data_path != "lens":
                continue

            for keyframe in fcurve.keyframe_points:
                if not _is_keyframe_in_recording_range(keyframe):
                    continue
                keyframe.interpolation = 'LINEAR'
                stabilized_points += 1

        if stabilized_points:
            debug_print(f"Stabilized {stabilized_points} lens keyframes with LINEAR interpolation")
    except Exception as e:
        debug_print(f"Error stabilizing zoom keyframe interpolation: {e}")

def apply_post_bake_smoothing(camera):
    if not _is_blender_main_thread():
        debug_print("Skipped primary post-bake smoothing outside Blender's main thread")
        return
    scene = bpy.context.scene
    if not hasattr(scene, 'auto_butter_smooth_light') or not scene.auto_butter_smooth_light:
        return
    # The primary filter intentionally excludes lens curves. Zoom is processed
    # independently after this step when its dedicated option is enabled.
    use_gaussian = bpy.app.version >= (5, 0, 0) and getattr(scene, 'auto_gaussian_smooth_light', False)
    if use_gaussian:
        debug_print("Applying Gaussian smoothing...")
        gaussian_ok = apply_gaussian_smoothing()
        if not gaussian_ok:
            debug_print("Gaussian smoothing unavailable, falling back to Butterworth smoothing...")
            apply_butterworth_smoothing()
    else:
        debug_print("Applying Butterworth smoothing...")
        apply_butterworth_smoothing()

def apply_post_bake_zoom_smoothing(camera):
    """Run the optional lens-only Gaussian pass after the primary filter."""
    if not _is_blender_main_thread():
        debug_print("Skipped zoom post-bake smoothing outside Blender's main thread")
        return False
    if bpy.app.version < (5, 0, 0):
        return False

    scene = bpy.context.scene
    if not getattr(scene, 'auto_butter_smooth_light', False):
        return False
    if not getattr(scene, 'auto_gaussian_smooth_zoom_light', True):
        debug_print("Zoom Gaussian post-bake smoothing is disabled")
        return False

    return apply_gaussian_smoothing_to_zoom(
        camera,
        factor=ZOOM_GAUSSIAN_FACTOR,
    )

def delete_camera_keyframes(mode="all"):
    """Delete all keyframes for the active camera's rotation, location, and zoom."""
    try:
        scene = bpy.context.scene
        camera = scene.camera
        if not camera:
            debug_print("No active camera found")
            return None
        animation_data = camera.animation_data
        action = animation_data.action if animation_data else None
        camera_data_animation = camera.data.animation_data
        camera_data_action = camera_data_animation.action if camera_data_animation else None
        if not action and not camera_data_action:
            debug_print("No animation data found on camera or camera data")
            return None
        
        # NOTE: Undo push disabled to prevent crashes - handled at higher level
        # push_undo(message=f"Delete Camera Keyframes ({mode})")
        
        # Safely deselect all objects and select camera
        try:
            if not safe_deselect_all_objects():
                debug_print("Failed to deselect objects for keyframe deletion")
            
            # Select and activate camera
            if not safe_select_and_activate_camera(camera):
                debug_print("Failed to select and activate camera for keyframe deletion")
            debug_print("Camera selected for keyframe deletion")
        except Exception as e:
            debug_print(f"Error setting up camera for keyframe deletion: {e}")
            return
        slot = animation_data.action_slot if animation_data and hasattr(animation_data, 'action_slot') else None
        fcurves = get_action_fcurves(action, slot) if action else []
        
        fcurves_to_remove = []
        for i, fc in enumerate(fcurves):
            if mode == "all" and ("location" in fc.data_path or "rotation" in fc.data_path):
                fcurves_to_remove.append(i)
            elif mode == "rotation" and "rotation" in fc.data_path:
                fcurves_to_remove.append(i)
            elif mode == "location" and "location" in fc.data_path:
                fcurves_to_remove.append(i)
        for idx in sorted(fcurves_to_remove, reverse=True):
            fcurves.remove(fcurves[idx])
        
        # Handle zoom keyframes from camera.data (Focal Length)
        if mode in ["all", "zoom"] and camera_data_action:
            camera_data_slot = camera_data_animation.action_slot if hasattr(camera_data_animation, 'action_slot') else None
            camera_data_fcurves = get_action_fcurves(camera_data_action, camera_data_slot)
            
            camera_data_fcurves_to_remove = []
            for i, fc in enumerate(camera_data_fcurves):
                if "lens" in fc.data_path:
                    camera_data_fcurves_to_remove.append(i)
            for idx in sorted(camera_data_fcurves_to_remove, reverse=True):
                camera_data_fcurves.remove(camera_data_fcurves[idx])
            debug_print(f"Deleted {len(camera_data_fcurves_to_remove)} zoom keyframes from camera.data")
        debug_print(f"Camera keyframes deleted (mode={mode})")
    except Exception as e:
        debug_print(f"Error deleting camera keyframes: {e}")
    return None

def insert_location_keyframe_at(frame):
    """Insert a location keyframe at the current frame."""
    scene = bpy.context.scene
    camera = scene.camera
    if not camera:
        debug_print("No active camera found for inserting keyframe.")
        return
        
    push_undo(message="Insert Location Keyframe")
    camera.keyframe_insert(data_path="location", frame=frame)
    debug_print(f"Inserted location keyframe at frame {frame}")

    # Force UI redraw for editors
    for area in bpy.context.window.screen.areas:
        if area.type in {'GRAPH_EDITOR', 'DOPESHEET_EDITOR', 'TIMELINE'}:
            area.tag_redraw()

def delete_location_keyframe_at(frame):
    """Delete a location keyframe at the current frame."""
    scene = bpy.context.scene
    camera = scene.camera
    if not camera or not camera.animation_data or not camera.animation_data.action:
        debug_print("No active camera or animation data found for deleting keyframe.")
        return
    push_undo(message="Delete Location Keyframe")
    action = camera.animation_data.action
    slot = camera.animation_data.action_slot if hasattr(camera.animation_data, 'action_slot') else None
    fcurves = get_action_fcurves(action, slot)
    
    for fcurve in fcurves:
        if fcurve.data_path == "location":
            # Remove keyframe at the specified frame
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if int(kp.co.x) == int(frame)]
            for idx in sorted(indices, reverse=True):
                fcurve.keyframe_points.remove(fcurve.keyframe_points[idx])
    debug_print(f"Deleted location keyframe at frame {frame}")

    def redraw_areas():
        for area in bpy.context.window.screen.areas:
            if area.type in {'GRAPH_EDITOR', 'DOPESHEET_EDITOR', 'TIMELINE'}:
                area.tag_redraw()
        return None

    bpy.app.timers.register(redraw_areas, first_interval=0.01)

def insert_zoom_keyframe_at(frame):
    """Insert a zoom keyframe at the current frame."""
    scene = bpy.context.scene
    camera = scene.camera
    if not camera:
        debug_print("No active camera found for inserting zoom keyframe.")
        return
        
    push_undo(message="Insert Zoom Keyframe")
    
    # Always insert lens keyframe (always in millimeters)
    original_lens_unit = camera.data.lens_unit
    if camera.data.lens_unit != 'MILLIMETERS':
        camera.data.lens_unit = 'MILLIMETERS'
        debug_print(f"Switched camera from {original_lens_unit} to MILLIMETERS for keyframe insertion")
    
    camera.data.keyframe_insert(data_path="lens", frame=frame)
    debug_print(f"Inserted lens keyframe at frame {frame}")
    
    # Restore original lens unit if it was changed
    if original_lens_unit != 'MILLIMETERS':
        camera.data.lens_unit = original_lens_unit
        debug_print(f"Restored camera lens unit to {original_lens_unit}")

    # Force UI redraw for editors
    for area in bpy.context.window.screen.areas:
        if area.type in {'GRAPH_EDITOR', 'DOPESHEET_EDITOR', 'TIMELINE'}:
            area.tag_redraw()

def get_action_fcurves(action, slot=None):
    """Get fcurves from action, handling both Blender 4.3 and 4.4+ compatibility."""
    try:
        # Try Blender 4.4+ modern API first
        if hasattr(action, 'layers') and action.layers:
            layer = action.layers[0]
            if layer.strips:
                strip = layer.strips[0]
                if slot is None and action.slots:
                    slot = action.slots[0]
                if slot:
                    channelbag = strip.channelbag(slot, ensure=False)
                    if channelbag:
                        return channelbag.fcurves
        # Fallback to legacy API (Blender 4.3 and earlier)
        return getattr(action, "fcurves", [])
    except Exception as e:
        debug_print(f"Error getting fcurves: {e}")
        return getattr(action, "fcurves", [])


def remove_fcurve_keyframes_after_batch(fcurve, frame, *, max_removals, deadline):
    """Remove a bounded tail batch from an already sorted FCurve."""
    keyframe_points = fcurve.keyframe_points
    removed = 0
    while keyframe_points and float(keyframe_points[-1].co.x) > float(frame):
        if removed >= max_removals or time.perf_counter() >= deadline:
            return False, removed
        keyframe = keyframe_points[-1]
        try:
            keyframe_points.remove(keyframe, fast=True)
        except TypeError:
            keyframe_points.remove(keyframe)
        removed += 1
    return True, removed


def _is_location_fcurve(fcurve):
    return getattr(fcurve, "data_path", "") == "location"


def _is_rotation_fcurve(fcurve):
    return getattr(fcurve, "data_path", "") in {
        "rotation_euler",
        "rotation_quaternion",
        "rotation_axis_angle",
    }


def _is_lens_fcurve(fcurve):
    return getattr(fcurve, "data_path", "") == "lens"


def _evaluate_recording_boundary_components(fcurves, data_path, frame, fallback):
    """Evaluate animated components that genuinely exist at/before the cursor."""
    values = list(fallback)
    found = False
    for fcurve in fcurves:
        if getattr(fcurve, "data_path", "") != data_path or bool(fcurve.mute):
            continue
        if not any(float(point.co.x) <= float(frame) for point in fcurve.keyframe_points):
            continue
        array_index = int(getattr(fcurve, "array_index", -1))
        if array_index < 0 or array_index >= len(values):
            continue
        values[array_index] = float(fcurve.evaluate(float(frame)))
        found = True
    return values if found else None


def _evaluate_recording_location_boundary(camera, fcurves, frame):
    values = _evaluate_recording_boundary_components(
        fcurves,
        "location",
        frame,
        camera.location,
    )
    return mathutils.Vector(values) if values is not None else None


def _evaluate_recording_rotation_boundary(camera, fcurves, frame):
    if camera.rotation_mode == 'QUATERNION':
        values = _evaluate_recording_boundary_components(
            fcurves,
            "rotation_quaternion",
            frame,
            camera.rotation_quaternion,
        )
        if values is None:
            return None
        quaternion = mathutils.Quaternion(values)
        if quaternion.magnitude > 0.0:
            quaternion.normalize()
        return quaternion

    values = _evaluate_recording_boundary_components(
        fcurves,
        "rotation_euler",
        frame,
        camera.rotation_euler,
    )
    if values is None:
        return None
    return mathutils.Euler(values, camera.rotation_mode)


def _evaluate_recording_lens_boundary(fcurves, frame, fallback):
    values = _evaluate_recording_boundary_components(
        fcurves,
        "lens",
        frame,
        (fallback,),
    )
    return float(values[0]) if values is not None else None


def _is_enabled_recording_fcurve(fcurve):
    if _is_location_fcurve(fcurve):
        return recording_capture_location
    if _is_rotation_fcurve(fcurve):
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
    """Restore exactly the FCurve mute states captured at recording start."""
    global recording_fcurve_mute_states
    for fcurve, was_muted in recording_fcurve_mute_states:
        try:
            fcurve.mute = was_muted
        except (ReferenceError, RuntimeError):
            pass
        except Exception as exc:
            debug_print(f"Error restoring recording FCurve state: {exc}")
    recording_fcurve_mute_states = []


def clear_recording_session_state():
    global recording_preparation_state
    global recording_start_frame, recording_end_frame
    global recording_capture_location, recording_capture_rotation
    global recording_boundary_location, recording_boundary_rotation, recording_boundary_lens
    global recording_continuity_source_location, recording_continuity_source_rotation
    global recording_continuity_rotation_offset, recording_continuity_location_rotation_offset
    global recording_continuity_last_rotation, recording_continuity_source_lens
    recording_preparation_state = None
    main = get_main_module()
    if main is not None:
        main.recording_preparing = False
    restore_recording_fcurve_mutes()
    recording_start_frame = None
    recording_end_frame = None
    recording_capture_location = True
    recording_capture_rotation = True
    recording_boundary_location = None
    recording_boundary_rotation = None
    recording_boundary_lens = None
    recording_continuity_source_location = None
    recording_continuity_source_rotation = None
    recording_continuity_rotation_offset = None
    recording_continuity_location_rotation_offset = None
    recording_continuity_last_rotation = None
    recording_continuity_source_lens = None


def _create_recording_preparation_state(scene, camera):
    global recording_start_frame, recording_end_frame
    global recording_capture_location, recording_capture_rotation
    global recording_fcurve_mute_states
    global recording_boundary_location, recording_boundary_rotation, recording_boundary_lens

    if scene is None or camera is None:
        return False

    clear_recording_session_state()
    recording_start_frame = int(scene.frame_current)
    recording_end_frame = None
    recording_capture_location = bool(getattr(scene, "record_location_enabled_light", True))
    recording_capture_rotation = bool(getattr(scene, "record_rotation_enabled_light", True))
    zoom_only_recording = not recording_capture_location and not recording_capture_rotation

    preserved_location = camera.location.copy()
    preserved_rotation_mode = camera.rotation_mode
    preserved_rotation = (
        camera.rotation_quaternion.copy()
        if preserved_rotation_mode == "QUATERNION"
        else camera.rotation_euler.copy()
    )

    try:
        animation_data = camera.animation_data
        action = animation_data.action if animation_data else None
        slot = (
            animation_data.action_slot
            if animation_data and hasattr(animation_data, "action_slot")
            else None
        )
        fcurves = get_action_fcurves(action, slot) if action else []

        recording_boundary_location = (
            _evaluate_recording_location_boundary(camera, fcurves, recording_start_frame)
            if recording_capture_location
            else None
        )
        recording_boundary_rotation = (
            _evaluate_recording_rotation_boundary(camera, fcurves, recording_start_frame)
            if recording_capture_rotation
            else None
        )

        enabled_fcurves = []
        for fcurve in fcurves:
            if not _is_enabled_recording_fcurve(fcurve):
                continue
            fcurve.update()
            recording_fcurve_mute_states.append((fcurve, bool(fcurve.mute)))
            fcurve.mute = True
            enabled_fcurves.append(fcurve)

        # Zoom is always live-owned during a take: the app drives camera.data.lens
        # between frames while the timeline runs. An unmuted Lens FCurve is
        # re-evaluated on every frame advance and overwrites that live value, so
        # the take must mute it for every channel selection, not only zoom-only
        # recording. Future Lens keys are still only cut for zoom-only takes, so a
        # Location/Rotation take never destroys existing zoom animation.
        preserved_lens = float(camera.data.lens)
        camera_animation_data = camera.data.animation_data
        camera_action = camera_animation_data.action if camera_animation_data else None
        camera_slot = (
            camera_animation_data.action_slot
            if camera_animation_data and hasattr(camera_animation_data, "action_slot")
            else None
        )
        camera_fcurves = get_action_fcurves(camera_action, camera_slot) if camera_action else []
        recording_boundary_lens = _evaluate_recording_lens_boundary(
            camera_fcurves,
            recording_start_frame,
            preserved_lens,
        )
        for fcurve in camera_fcurves:
            if not _is_lens_fcurve(fcurve):
                continue
            fcurve.update()
            recording_fcurve_mute_states.append((fcurve, bool(fcurve.mute)))
            fcurve.mute = True
            if zoom_only_recording:
                enabled_fcurves.append(fcurve)

        if recording_capture_location:
            camera.location = preserved_location
        if recording_capture_rotation:
            camera.rotation_mode = preserved_rotation_mode
            if preserved_rotation_mode == "QUATERNION":
                camera.rotation_quaternion = preserved_rotation
            else:
                camera.rotation_euler = preserved_rotation
        if preserved_lens is not None:
            camera.data.lens = preserved_lens
        bpy.context.view_layer.update()
        return {
            "scene": scene,
            "target": camera,
            "fcurves": enabled_fcurves,
            "curve_index": 0,
            "frame": recording_start_frame,
            "cancel_requested": False,
        }
    except Exception as exc:
        debug_print(f"Error preparing recording continuation: {exc}")
        clear_recording_session_state()
        return None


def _process_recording_preparation_batch(state, *, max_removals, time_budget):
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


def prepare_recording_session(scene, camera):
    """Synchronous compatibility helper used by focused tests."""
    state = _create_recording_preparation_state(scene, camera)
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
        debug_print(f"Error removing future recording keyframes: {exc}")
        clear_recording_session_state()
        return False
def delete_zoom_keyframe_at(frame):
    """Delete a zoom keyframe at the current frame."""
    scene = bpy.context.scene
    camera = scene.camera
    if not camera or not camera.data.animation_data or not camera.data.animation_data.action:
        debug_print("No active camera or animation data found for deleting zoom keyframe.")
        return
    push_undo(message="Delete Zoom Keyframe")
    action = camera.data.animation_data.action
    slot = camera.data.animation_data.action_slot if hasattr(camera.data.animation_data, 'action_slot') else None
    fcurves = get_action_fcurves(action, slot)
    
    for fcurve in fcurves:
        if fcurve.data_path == "lens":  # Only lens keyframes now
            # Remove keyframe at the specified frame
            indices = [i for i, kp in enumerate(fcurve.keyframe_points) if int(kp.co.x) == int(frame)]
            for idx in sorted(indices, reverse=True):
                fcurve.keyframe_points.remove(fcurve.keyframe_points[idx])
    debug_print(f"Deleted zoom keyframe at frame {frame}")

    def redraw_areas():
        for area in bpy.context.window.screen.areas:
            if area.type in {'GRAPH_EDITOR', 'DOPESHEET_EDITOR', 'TIMELINE'}:
                area.tag_redraw()
        return None

    bpy.app.timers.register(redraw_areas, first_interval=0.01)

# Cleanup functions
def unregister_camera_timers():
    """Unregister all camera-related timers"""
    try:
        stop_recording_telemetry()
        if bpy.app.timers.is_registered(update_camera_from_buffers):
            bpy.app.timers.unregister(update_camera_from_buffers)

        reset_zoom_inertia_state()
        
        if bpy.app.timers.is_registered(custom_playback_handler):
            bpy.app.timers.unregister(custom_playback_handler)
        playback_audio.stop()

        if bpy.app.timers.is_registered(bake_keyframes):
            bpy.app.timers.unregister(bake_keyframes)
        debug_print("Camera timers unregistered successfully")
    except Exception as e:
        debug_print(f"Error unregistering camera timers: {e}")

def unregister_camera_handlers():
    """Unregister all camera-related handlers"""
    try:
        if record_frame_handler in bpy.app.handlers.frame_change_post:
            bpy.app.handlers.frame_change_post.remove(record_frame_handler)
        debug_print("Camera handlers unregistered successfully")
    except Exception as e:
        debug_print(f"Error unregistering camera handlers: {e}")

def reset_runtime_state():
    """Release camera-control state when a server session ends."""
    global bake_data, bake_index, recording_mode_buffers
    global recording_last_update_time, recording_data_lock
    global zoom_changed_during_recording
    global last_keyframe_rotation, last_keyframe_location, last_keyframe_frame
    global custom_playback_active, custom_playback_last_time, custom_playback_frame

    main = get_main_module()

    unregister_camera_timers()
    unregister_camera_handlers()
    try:
        unregister_frame_synced_update()
    except Exception as e:
        debug_print(f"Error unregistering frame-synced update during camera reset: {e}")

    clear_motion_baselines()
    reset_world_tracking_baseline()
    _reset_pending_camera_motion_frame(reset_recording=True)
    reset_smooth_filters()
    reset_gesture_rotation_state()
    reset_zoom_inertia_state()
    clear_recording_session_state()

    bake_data = []
    bake_index = 0
    recording_mode_buffers = {
        'camera_motion': [],
        'world_tracking': []
    }
    recording_last_update_time = 0
    recording_data_lock = False
    zoom_changed_during_recording = False
    last_keyframe_rotation = None
    last_keyframe_location = None
    last_keyframe_frame = None
    custom_playback_active = False
    custom_playback_last_time = 0
    custom_playback_frame = None

    if main is not None:
        main.rotation_active = False
        main.walk_enabled = False
        main.world_tracking_enabled = False
        main.gesture_active = False
        main.recording = False
        main.recording_preparing = False
        main.custom_playback_active = False
        main.custom_playback_frame = None
        main.custom_playback_last_time = None
        main.baking_in_progress = False
        main.baking_progress = 0.0

    try:
        scene = getattr(bpy.context, "scene", None)
        if scene is not None:
            scene.render.use_lock_interface = False
    except Exception as e:
        debug_print(f"Error releasing the render interface lock during camera reset: {e}")

    debug_print("Camera runtime state reset")

def bake_keyframes():
    """Bake the recorded keyframes using the single ultra-optimized path."""
    global bake_data, bake_index, zoom_changed_during_recording

    try:
        main = get_main_module()
        if not bpy.context or not bpy.context.scene:
            debug_print("Invalid context - stopping baking (likely project switch)")
            main.baking_in_progress = False
            clear_recording_session_state()
            return None

        scene = bpy.context.scene
        camera = scene.camera
        if not camera:
            debug_print("No active camera found for baking.")
            main.baking_in_progress = False
            clear_recording_session_state()
            return None
    except Exception as e:
        debug_print(f"Error initializing baking context: {e}")
        try:
            main = get_main_module()
            main.baking_in_progress = False
        except Exception:
            pass
        return None

    try:
        was_animation_playing = pause_3d_view_animation()
        original_viewport_settings = disable_viewport_updates()
        camera_state = pause_camera_animation()
        was_camera_timer_active = pause_camera_timers()
        scene.render.use_lock_interface = True

        debug_print(f"Ultra-only baking status check: baking_in_progress = {main.baking_in_progress}")
        if not main.baking_in_progress:
            main.baking_in_progress = True
            debug_print("Setting baking_in_progress to True and sending BAKING_STARTED")
            if main.udp_socket and main.last_client_addr:
                try:
                    send_udp_json(main.udp_socket, main.last_client_addr, "baking_started")
                    debug_print("BAKING_STARTED sent to client")
                except Exception as e:
                    debug_print(f"Error sending BAKING_STARTED: {e}")
            else:
                debug_print("No UDP socket or client address for BAKING_STARTED")
        else:
            debug_print("Baking already in progress - skipping BAKING_STARTED")

        total = len(bake_data)
        if total == 0:
            debug_print("No bake data recorded.")
            scene.render.use_lock_interface = False
            main.baking_in_progress = False
            resume_3d_view_animation(was_animation_playing)
            restore_viewport_updates(original_viewport_settings)
            resume_camera_animation(camera_state)
            if was_camera_timer_active:
                resume_camera_timers()
                register_frame_synced_update()
            if main.udp_socket and main.last_client_addr:
                try:
                    send_udp_json(main.udp_socket, main.last_client_addr, "baking_stopped")
                    debug_print("BAKING_STOPPED sent to client")
                except Exception as e:
                    debug_print(f"Error sending BAKING_STOPPED: {e}")
            clear_recording_session_state()
            return None

        batch_size = 25
        start = bake_index
        end = min(bake_index + batch_size, total)
        original_frame = scene.frame_current
        batch_data = bake_data[start:end]
        optimized_batch_keyframe_insertion(camera, batch_data)
        scene.frame_set(original_frame)

        bake_index = end
        main.baking_progress = (bake_index / total) * 100
        debug_print(f"Ultra-only baking: {main.baking_progress:.2f}% complete ({bake_index}/{total})")

        if bake_index < total:
            return 0.01

        debug_print("Ultra-only baking complete.")
        restore_recording_fcurve_mutes()
        apply_post_bake_smoothing(camera)
        apply_post_bake_zoom_smoothing(camera)
        stabilize_zoom_keyframe_interpolation(camera)
        clear_recording_session_state()

        bake_data = []
        bake_index = 0
        zoom_changed_during_recording = False

        try:
            if bpy.context.object and bpy.context.object.mode != 'OBJECT':
                for area in bpy.context.screen.areas:
                    if area.type == 'VIEW_3D':
                        with bpy.context.temp_override(area=area):
                            if bpy.ops.object.mode_set.poll():
                                bpy.ops.object.mode_set(mode='OBJECT')
                        break

            if not safe_deselect_all_objects():
                debug_print("Failed to deselect objects for baking complete")

            if not safe_select_and_activate_camera(camera):
                debug_print("Failed to select and activate camera for baking complete")

            if not camera.animation_data:
                camera.animation_data_create()
            elif not camera.animation_data.action:
                camera.animation_data.action = bpy.data.actions.new(name=f"CameraAction_{camera.name}")

            debug_print("Camera setup for manual keyframing completed successfully.")
        except Exception as e:
            debug_print(f"Warning: Could not fully prepare camera for manual keyframing: {e}")

        scene.render.use_lock_interface = False
        main.baking_in_progress = False
        main.baking_progress = 0.0

        resume_3d_view_animation(was_animation_playing)
        restore_viewport_updates(original_viewport_settings)
        resume_camera_animation(camera_state)
        resume_camera_timers()
        register_frame_synced_update()

        debug_print("Ultra-only baking complete - preparing to send BAKING_FINISHED")
        if main.udp_socket and main.last_client_addr:
            try:
                send_udp_json(main.udp_socket, main.last_client_addr, "baking_finished")
                debug_print("BAKING_FINISHED sent to client")
            except Exception as e:
                debug_print(f"Error sending BAKING_FINISHED: {e}")
        else:
            debug_print("No UDP socket or client address for BAKING_FINISHED")

        try:
            for area in bpy.context.window.screen.areas:
                if area.type in {'DOPESHEET_EDITOR', 'GRAPH_EDITOR', 'TIMELINE'}:
                    area.tag_redraw()
        except Exception as e:
            debug_print(f"Error redrawing timeline areas: {e}")

        return None

    except Exception as e:
        debug_print(f"Error during ultra-only baking process: {e}")
        try:
            if 'scene' in locals():
                scene.render.use_lock_interface = False
            main.baking_in_progress = False
            main.baking_progress = 0.0

            if 'was_animation_playing' in locals():
                resume_3d_view_animation(was_animation_playing)
            if 'original_viewport_settings' in locals():
                restore_viewport_updates(original_viewport_settings)

            if 'camera_state' in locals():
                resume_camera_animation(camera_state)
            if 'was_camera_timer_active' in locals() and was_camera_timer_active:
                resume_camera_timers()
                register_frame_synced_update()

            zoom_changed_during_recording = False
            clear_recording_session_state()
            if main.udp_socket and main.last_client_addr:
                send_udp_json(main.udp_socket, main.last_client_addr, "baking_stopped")
                debug_print("BAKING_STOPPED sent due to error")
        except Exception as cleanup_error:
            debug_print(f"Error during baking cleanup: {cleanup_error}")
        return None

def register_global_timer():
    """Register a global timer to update the camera from input buffers."""
    # Use a consistent 60 FPS interval (16.67ms) for smooth, predictable updates
    # This matches the Android client's 60 FPS target and prevents uneven movement
    consistent_interval = 0.01667  # 60 FPS = 16.67ms
    
    # Re-register the timer with the consistent interval
    if bpy.app.timers.is_registered(update_camera_from_buffers):
        bpy.app.timers.unregister(update_camera_from_buffers)
        debug_print("Existing camera update timer unregistered")

    bpy.app.timers.register(update_camera_from_buffers, first_interval=consistent_interval)
    debug_print(f"Camera update timer registered with consistent 60 FPS interval ({consistent_interval:.3f}s)")

# ---------------------------------------------------------------------------
# Frame-synchronised update helpers
# ---------------------------------------------------------------------------

def flush_buffers_for_frame(scene):
    """frame_change_pre handler – apply the latest UDP samples once per frame."""
    # CRITICAL: Validate context before processing
    try:
        if not scene or not bpy.context:
            return
            
        # Additional validation to ensure we're in a safe state
        main = get_main_module()
        # Do nothing when server is offline to prevent scene lock
        if not getattr(main, "server_running", False):
            return
        if main.baking_in_progress:
            return  # Skip during baking to avoid conflicts
            
        update_camera_from_buffers(force=True)
    except Exception as e:
        debug_print(f"flush_buffers_for_frame error: {e}")
        # Don't re-raise the exception to prevent crashes


def register_frame_synced_update():
    """Register the frame_change_pre handler that flushes buffers per frame."""
    if flush_buffers_for_frame not in bpy.app.handlers.frame_change_pre:
        bpy.app.handlers.frame_change_pre.append(flush_buffers_for_frame)
        debug_print("frame-synced buffer flush registered")


def unregister_frame_synced_update():
    """Remove the frame_change_pre handler if present."""
    if flush_buffers_for_frame in bpy.app.handlers.frame_change_pre:
        bpy.app.handlers.frame_change_pre.remove(flush_buffers_for_frame)
        debug_print("frame-synced buffer flush unregistered")

# Add this function before the bake_keyframes function

def optimized_batch_keyframe_insertion(camera, keyframe_data_batch):
    """
    Optimized batch keyframe insertion that minimizes dependency graph evaluations.
    
    Args:
        camera: The camera object to insert keyframes on
        keyframe_data_batch: List of dicts with frame, rotation, location, rotation_mode
    """
    global zoom_changed_during_recording
    
    debug_print(f"Starting optimized batch insertion with {len(keyframe_data_batch)} frames")
    debug_print(f"zoom_changed_during_recording flag: {zoom_changed_during_recording}")
    
    try:
        if not camera.animation_data:
            camera.animation_data_create()
        
        if not camera.animation_data.action:
            camera.animation_data.action = bpy.data.actions.new(name=f"CameraAction_{camera.name}")
        
        action = camera.animation_data.action
        original_rotation_mode = camera.rotation_mode
        
        # Group keyframes by data path for more efficient insertion
        rotation_keyframes = []
        location_keyframes = []
        zoom_keyframes = []
        
        # Debug: Check what lens unit data is in the batch
        lens_units_found = set()
        for data in keyframe_data_batch:
            if "lens_unit" in data:
                lens_units_found.add(data["lens_unit"])
        debug_print(f"Lens units found in batch: {lens_units_found}")
        
        for data in keyframe_data_batch:
            frame_num = data["frame"]
            
            # Collect rotation keyframes
            if data["rotation"] is not None:
                if data["rotation_mode"] == 'QUATERNION':
                    rotation_keyframes.append({
                        'frame': frame_num,
                        'value': data["rotation"],
                        'data_path': "rotation_quaternion",
                        'mode': 'QUATERNION'
                    })
                else:
                    rotation_keyframes.append({
                        'frame': frame_num,
                        'value': data["rotation"],
                        'data_path': "rotation_euler",
                        'mode': data["rotation_mode"]
                    })
            
            # Collect location keyframes
            if data["location"] is not None:
                location_keyframes.append({
                    'frame': frame_num,
                    'value': data["location"],
                    'data_path': "location"
                })
            
            # Collect zoom keyframes - only if zoom was changed during recording
            if zoom_changed_during_recording and data.get("lens_value") is not None:
                recorded_lens_unit = data.get("lens_unit")
                lens_value_mm = data["lens_value"]  # Always in millimeters
                debug_print(f"Processing zoom data: lens_unit={recorded_lens_unit}, lens_value_mm={lens_value_mm:.2f}mm")
                
                zoom_keyframes.append({
                    'frame': frame_num,
                    'lens_value': lens_value_mm,
                    'type': 'MILLIMETERS'  # Always use millimeters for baking
                })
                debug_print(f"Added zoom keyframe: frame={frame_num}, lens={lens_value_mm:.2f}mm (from {recorded_lens_unit})")
        
        debug_print(f"Collected {len(zoom_keyframes)} zoom keyframes for insertion")
        
        # Insert rotation keyframes in batches
        if rotation_keyframes:
            # Group by rotation mode to minimize mode changes
            quaternion_keyframes = [kf for kf in rotation_keyframes if kf['mode'] == 'QUATERNION']
            euler_keyframes = [kf for kf in rotation_keyframes if kf['mode'] != 'QUATERNION']
            
            # Insert quaternion keyframes
            if quaternion_keyframes:
                if camera.rotation_mode != 'QUATERNION':
                    camera.rotation_mode = 'QUATERNION'
                
                for kf in quaternion_keyframes:
                    camera.rotation_quaternion = kf['value']
                    camera.keyframe_insert(data_path=kf['data_path'], frame=kf['frame'])
            
            # Insert Euler keyframes
            if euler_keyframes:
                # Group by Euler mode to minimize mode changes
                euler_modes = {}
                for kf in euler_keyframes:
                    mode = kf['mode']
                    if mode not in euler_modes:
                        euler_modes[mode] = []
                    euler_modes[mode].append(kf)
                
                for mode, keyframes in euler_modes.items():
                    if camera.rotation_mode != mode:
                        camera.rotation_mode = mode
                    
                    for kf in keyframes:
                        camera.rotation_euler = kf['value']
                        camera.keyframe_insert(data_path=kf['data_path'], frame=kf['frame'])
        
        # Insert location keyframes
        if location_keyframes:
            for kf in location_keyframes:
                camera.location = kf['value']
                camera.keyframe_insert(data_path=kf['data_path'], frame=kf['frame'])
        
        # Insert zoom keyframes - always use millimeters
        if zoom_keyframes:
            debug_print(f"Inserting {len(zoom_keyframes)} zoom keyframes")
            
            # Ensure camera is in millimeters mode for keyframe insertion
            original_lens_unit = camera.data.lens_unit
            if camera.data.lens_unit != 'MILLIMETERS':
                camera.data.lens_unit = 'MILLIMETERS'
                debug_print(f"Switched camera from {original_lens_unit} to MILLIMETERS for keyframe insertion")
            
            for kf in zoom_keyframes:
                # Apply lens value directly (always in millimeters)
                camera.data.lens = kf['lens_value']
                camera.data.keyframe_insert(data_path="lens", frame=kf['frame'])
                debug_print(f"Inserted zoom keyframe: frame={kf['frame']}, lens={kf['lens_value']:.2f}mm")
            
            # Restore original lens unit if it was changed
            if original_lens_unit != 'MILLIMETERS':
                camera.data.lens_unit = original_lens_unit
                debug_print(f"Restored camera lens unit to {original_lens_unit}")
        else:
            debug_print("No zoom keyframes to insert")

        if camera.rotation_mode != original_rotation_mode:
            camera.rotation_mode = original_rotation_mode
        
        debug_print(f"Optimized batch insertion: {len(keyframe_data_batch)} keyframes processed")
        debug_print(f"zoom_changed_during_recording flag: {zoom_changed_during_recording}")
        
    except Exception as e:
        debug_print(f"Error in optimized batch keyframe insertion: {e}")
        # Fallback to individual insertion
        original_rotation_mode = camera.rotation_mode
        for data in keyframe_data_batch:
            try:
                frame_num = data["frame"]
                
                if data["rotation"] is not None:
                    if data["rotation_mode"] == 'QUATERNION':
                        if camera.rotation_mode != 'QUATERNION':
                            camera.rotation_mode = 'QUATERNION'
                        camera.rotation_quaternion = data["rotation"]
                        camera.keyframe_insert(data_path="rotation_quaternion", frame=frame_num)
                    else:
                        if camera.rotation_mode != data["rotation_mode"]:
                            camera.rotation_mode = data["rotation_mode"]
                        camera.rotation_euler = data["rotation"]
                        camera.keyframe_insert(data_path="rotation_euler", frame=frame_num)
                
                if data["location"] is not None:
                    camera.location = data["location"]
                    camera.keyframe_insert(data_path="location", frame=frame_num)
                
                # Handle zoom keyframes - only if zoom was changed during recording
                if zoom_changed_during_recording and data.get("lens_value") is not None:
                    # Apply lens value directly (always in millimeters)
                    recorded_lens_unit = data.get("lens_unit")
                    lens_value_mm = data["lens_value"]
                    debug_print(f"Fallback: Processing zoom data: lens_unit={recorded_lens_unit}, lens_value_mm={lens_value_mm:.2f}mm")
                    
                    # Ensure camera is in millimeters mode for keyframe insertion
                    original_lens_unit = camera.data.lens_unit
                    if camera.data.lens_unit != 'MILLIMETERS':
                        camera.data.lens_unit = 'MILLIMETERS'
                        debug_print(f"Fallback: Switched camera from {original_lens_unit} to MILLIMETERS for keyframe insertion")
                    
                    # Apply lens value directly
                    camera.data.lens = lens_value_mm
                    camera.data.keyframe_insert(data_path="lens", frame=frame_num)
                    debug_print(f"Fallback: Inserted zoom keyframe: frame={frame_num}, lens={lens_value_mm:.2f}mm")
                    
                    # Restore original lens unit if it was changed
                    if original_lens_unit != 'MILLIMETERS':
                        camera.data.lens_unit = original_lens_unit
                        debug_print(f"Fallback: Restored camera lens unit to {original_lens_unit}")
            except Exception as fallback_error:
                debug_print(f"Fallback keyframe insertion failed: {fallback_error}")

        if camera.rotation_mode != original_rotation_mode:
            camera.rotation_mode = original_rotation_mode


def pause_3d_view_animation():
    """Pause 3D view animation to prevent performance issues during baking."""
    try:
        # Check if user wants to pause animation during baking
        scene = bpy.context.scene
        should_pause = getattr(scene, 'pause_3d_animation_during_bake_light', True)
        
        if not should_pause:
            debug_print("3D view animation pause disabled by user setting")
            return False
        
        # Store current animation state
        if hasattr(bpy.context, 'screen') and bpy.context.screen:
            was_animation_playing = bpy.context.screen.is_animation_playing
        else:
            was_animation_playing = False
        
        # Stop any animation playback
        if was_animation_playing:
            bpy.ops.screen.animation_cancel(restore_frame=False)
            debug_print("3D view animation paused for baking")
        
        return was_animation_playing
    except Exception as e:
        debug_print(f"Error pausing 3D view animation: {e}")
        return False

def resume_3d_view_animation(was_playing):
    """Resume 3D view animation if it was playing before baking."""
    try:
        if was_playing:
            # Resume animation playback
            bpy.ops.screen.animation_play()
            debug_print("3D view animation resumed after baking")
    except Exception as e:
        debug_print(f"Error resuming 3D view animation: {e}")

def disable_viewport_updates():
    """Disable viewport updates to improve baking performance."""
    try:
        # Disable viewport updates in all 3D view areas
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                for space in area.spaces:
                    if space.type == 'VIEW_3D':
                        # Store original settings
                        original_use_occlude_geometry = getattr(space, 'use_occlude_geometry', True)
                        original_use_render_border = getattr(space, 'use_render_border', False)
                        
                        # Disable expensive viewport features
                        if hasattr(space, 'use_occlude_geometry'):
                            space.use_occlude_geometry = False
                        if hasattr(space, 'use_render_border'):
                            space.use_render_border = False
                        
                        debug_print("Viewport updates optimized for baking")
                        return (original_use_occlude_geometry, original_use_render_border)
        return (True, False)  # Default values if no 3D view found
    except Exception as e:
        debug_print(f"Error disabling viewport updates: {e}")
        return (True, False)

def restore_viewport_updates(original_settings):
    """Restore viewport update settings after baking."""
    try:
        if not original_settings:
            return
            
        original_occlude, original_border = original_settings
        
        # Restore original settings in all 3D view areas
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                for space in area.spaces:
                    if space.type == 'VIEW_3D':
                        if hasattr(space, 'use_occlude_geometry'):
                            space.use_occlude_geometry = original_occlude
                        if hasattr(space, 'use_render_border'):
                            space.use_render_border = original_border
                        
                        debug_print("Viewport updates restored after baking")
                        break
    except Exception as e:
        debug_print(f"Error restoring viewport updates: {e}")

# Add these functions before the pause_3d_view_animation function

def pause_camera_animation():
    """Pause camera animation updates during baking to prevent camera movement."""
    try:
        main = get_main_module()
        
        # Store current camera animation state individually
        camera_state = {
            'rotation_active': main.rotation_active,
            'walk_enabled': main.walk_enabled,
            'world_tracking_enabled': main.world_tracking_enabled,
            'gesture_active': getattr(main, "gesture_active", False)
        }
        
        # Temporarily disable camera animation
        if any(camera_state.values()):
            main.rotation_active = False
            main.world_tracking_enabled = False
            main.gesture_active = False
            debug_print("Camera animation paused for baking")
        
        return camera_state
    except Exception as e:
        debug_print(f"Error pausing camera animation: {e}")
        return {'rotation_active': False, 'walk_enabled': False, 'world_tracking_enabled': False, 'gesture_active': False}

def resume_camera_animation(camera_state):
    """Resume camera animation updates after baking."""
    try:
        main = get_main_module()
        
        if camera_state and isinstance(camera_state, dict):
            # Restore only the states that were actually active before baking
            main.rotation_active = camera_state.get('rotation_active', False)
            main.walk_enabled = camera_state.get('walk_enabled', False)
            main.world_tracking_enabled = camera_state.get('world_tracking_enabled', False)
            main.gesture_active = camera_state.get('gesture_active', False)
            debug_print(f"Camera animation resumed after baking: rotation={main.rotation_active}, walk={main.walk_enabled}, world_tracking={main.world_tracking_enabled}, gesture={main.gesture_active}")
        else:
            # Fallback for old boolean parameter - don't auto-enable anything
            debug_print("Camera animation state not restored - no valid state provided")
    except Exception as e:
        debug_print(f"Error resuming camera animation: {e}")

def pause_camera_timers():
    """Pause all camera-related timers during baking."""
    try:
        # Unregister camera update timer
        if bpy.app.timers.is_registered(update_camera_from_buffers):
            bpy.app.timers.unregister(update_camera_from_buffers)
            debug_print("Camera update timer paused for baking")
            return True
        return False
    except Exception as e:
        debug_print(f"Error pausing camera timers: {e}")
        return False

def resume_camera_timers():
    """Resume all camera-related timers after baking."""
    try:
        # Re-register camera update timer
        if not bpy.app.timers.is_registered(update_camera_from_buffers):
            register_global_timer()
            register_frame_synced_update()
            debug_print("Camera update timer resumed after baking")
    except Exception as e:
        debug_print(f"Error resuming camera timers: {e}")
