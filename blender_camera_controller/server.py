###############################################################################
# Camera Controller - Server Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import socket
import threading
import time
import re
import sys  # Added for platform detection in UDP fix
from queue import Empty, Queue
import bpy
from bpy.app.handlers import persistent
from .module_access import get_main_module
from . import update_manager
from .utils import debug_print, parse_walk_command, schedule_frame_update, invoke_with_ui_context, try_parse_udp_json, send_udp_json, apply_scene_fps, get_scene_fps_value
from . import object_control_mode
from .camera_controller import (
    save_rotation_baseline, save_position_baseline, reset_world_tracking_baseline,
    reset_camera_rotation, reset_camera_position, start_recording, stop_recording,
    delete_camera_keyframes,
    process_world_tracking_data, register_global_timer,
    register_frame_synced_update, unregister_frame_synced_update,
    unregister_camera_timers, reset_runtime_state as reset_camera_runtime_state,
    process_camera_motion_frame, _reset_pending_camera_motion_frame,
    add_gesture_rotation_delta,
    add_gesture_walk_data, add_gesture_vertical_data,
    reset_gesture_rotation_state, reset_smooth_filters,
    queue_zoom_factor,
    commit_gesture_rotation_to_active_mode, commit_active_mode_rotation_to_gesture_baseline
)

# Server state variables
server_thread = None
server_port = 5005  # Default port
last_received_time = 0  # Timestamp of the last received packet

# FPS measurement variables
packet_counter = 0
current_fps = 0
last_fps_update_time = time.time()

# Timeline control variables
last_animation_state = None
prev_frame_start = None
prev_frame_end = None
prev_scene_fps = None
prev_scene_fps_base = None
timeline_update_locked = False
last_camera_inventory_signature = None

# Frame update variables
pending_frame = None
updating_frame = False

# Configuration server status variables
config_server_running = False
config_server_url = None

_streaming_state_hook_installed = False

# CRITICAL: Global lock to prevent race conditions in dependency graph handlers
# Using a real threading.Lock() instead of a plain bool so that concurrent
# access from the UDP thread and the main thread is properly serialized.
_handler_lock = threading.Lock()

# The UDP listener must never call bpy APIs. Blender owns its Python API on the
# main thread, so the listener only parses packets and hands them to this
# mailbox. Continuous motion keeps latest-value semantics instead of growing a
# queue while Blender is busy.
_command_mailbox = Queue()
_live_input_lock = threading.Lock()
_latest_camera_motion_command = None
_latest_world_tracking_command = None
_MAX_COMMANDS_PER_DISPATCH = 64
_COMMAND_DISPATCH_INTERVAL = 1.0 / 60.0
_udp_debug_enabled = False
_rate_counters = {}
_rate_window_started_at = 0.0


def _udp_debug_print(*args, **kwargs):
    """Debug logging safe for the UDP listener (does not inspect bpy.context)."""
    if _udp_debug_enabled:
        print(*args, **kwargs)


def _clear_command_mailbox():
    """Discard commands that belong to a server session that has ended."""
    global _latest_camera_motion_command, _latest_world_tracking_command

    _rate_counters.clear()

    while True:
        try:
            _command_mailbox.get_nowait()
        except Empty:
            break

    with _live_input_lock:
        _latest_camera_motion_command = None
        _latest_world_tracking_command = None


def _log_incoming_rate(msg_type):
    """Report per-type arrival rates once a second while Debug Mode is on.

    The live channels are produced by different subsystems on the phone, so the
    only way to tell a starved channel from a slow one is to count what actually
    lands here. Silent unless debug_mode is enabled.
    """
    global _rate_window_started_at

    if not _udp_debug_enabled:
        return

    now = time.time()
    _rate_counters[msg_type] = _rate_counters.get(msg_type, 0) + 1
    if now - _rate_window_started_at < 1.0:
        return

    elapsed = now - _rate_window_started_at
    rates = " ".join(
        f"{name}={count / elapsed:.0f}Hz"
        for name, count in sorted(_rate_counters.items(), key=lambda item: -item[1])
    )
    _udp_debug_print(f"[BCC rates] {rates}")
    _rate_counters.clear()
    _rate_window_started_at = now


def _enqueue_json_command(obj, addr):
    """Receive-side handoff that performs no Blender API access."""
    global _latest_camera_motion_command, _latest_world_tracking_command

    msg_type = str(obj.get("type", "")).strip().lower()
    _log_incoming_rate(msg_type)
    data = obj.get("data")
    if not isinstance(data, dict):
        data = {}

    if msg_type in ("video_subscribe", "video_unsubscribe"):
        # Thread-safe and bpy-free: keep phone keep-alives off Blender's main thread.
        try:
            from .streaming_manager import handle_video_message
            handle_video_message(msg_type, addr[0], data)
        except Exception as e:
            _udp_debug_print(f"Error handling {msg_type}: {e}")
        return

    if msg_type == "camera_motion_frame":
        with _live_input_lock:
            _latest_camera_motion_command = (obj, addr)
        return

    if msg_type == "world_tracking" and "enabled" not in data:
        with _live_input_lock:
            _latest_world_tracking_command = (obj, addr)
        return

    _command_mailbox.put((obj, addr))


def _take_latest_live_commands():
    """Atomically consume the most recent continuous-input packets."""
    global _latest_camera_motion_command, _latest_world_tracking_command

    with _live_input_lock:
        camera_motion = _latest_camera_motion_command
        world_tracking = _latest_world_tracking_command
        _latest_camera_motion_command = None
        _latest_world_tracking_command = None
    return camera_motion, world_tracking


def _handle_addon_update_packet(data, addr):
    """Drop the add-on update packets that apps up to 2.7 sent over the network (UDP thread).

    Since 2.8.0 updates come only from GitHub (``github_updates``): the network receiver was
    removed, so nobody on the network can offer a package. True when the packet was one of
    them, so it never reaches the control path. ``addon_update_request`` (the app asking Blender
    to update itself from GitHub, 2.8.0+) is not one of them and goes through.
    """
    if b"addon_update_" not in data:
        return False
    obj = try_parse_udp_json(data.decode("utf-8", "replace").strip()) or {}
    message_type = str(obj.get("type", "")).strip().lower()
    return message_type.startswith("addon_update_") and message_type != "addon_update_request"


def _announce_streaming_video_change():
    """Re-send ``streaming`` when the H.264 offer becomes ready, fails or is turned off."""
    try:
        from .streaming_manager import consume_video_announce, _trigger_streaming_ui_refresh
    except Exception:
        return
    if consume_video_announce():
        send_streaming_status()
        _trigger_streaming_ui_refresh()


def _dispatch_udp_commands_on_main_thread():
    """Run queued commands from Blender's main-thread timer."""
    main = get_main_module()
    if main is None:
        return None


    if not getattr(main, "server_running", False):
        if server_thread is not None and server_thread.is_alive():
            return 0.05
        if getattr(main, "udp_server_cleanup_pending", False):
            main.udp_server_cleanup_pending = False
            try:
                from .streaming_manager import cleanup_streaming
                cleanup_streaming()
            except Exception as e:
                debug_print(f"Error stopping streaming after UDP server exit: {e}")
        _clear_command_mailbox()
        return None

    processed = 0
    while processed < _MAX_COMMANDS_PER_DISPATCH:
        try:
            obj, addr = _command_mailbox.get_nowait()
        except Empty:
            break

        try:
            _process_json_command(obj, addr)
        except Exception as e:
            debug_print(f"Error dispatching queued UDP command: {e}")
        processed += 1

    _announce_streaming_video_change()

    camera_motion, world_tracking = _take_latest_live_commands()
    for command in (camera_motion, world_tracking):
        if command is None:
            continue
        obj, addr = command
        try:
            if (
                str(obj.get("type", "")).strip().lower() == "world_tracking"
                and not getattr(main, "world_tracking_enabled", False)
            ):
                continue
            _process_json_command(obj, addr)
        except Exception as e:
            debug_print(f"Error dispatching live UDP command: {e}")

    return _COMMAND_DISPATCH_INTERVAL


def _start_server_runtime_on_main_thread():
    """Start Blender-owned update timers only after the UDP bind succeeds."""
    main = get_main_module()
    if main is None:
        return None
    if not getattr(main, "server_running", False):
        return 0.05 if server_thread is not None and server_thread.is_alive() else None

    if not _is_object_mode():
        try:
            register_global_timer()
        except Exception as e:
            debug_print(f"Error registering camera update timer after server start: {e}")
        try:
            register_frame_synced_update()
        except Exception as e:
            debug_print(f"Error registering frame-synced update after server start: {e}")
    return None

def _get_active_camera_global_rotation_payload():
    """Return the active scene camera world rotation in quaternion form."""
    try:
        scene = bpy.context.scene
        camera = scene.camera if scene else None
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
    except Exception as e:
        debug_print(f"Error capturing active camera world rotation: {e}")
        return {"camera_available": False}

def _prepare_world_tracking_attempt(clear_only=False):
    """Clear stale tracking state and optionally capture a fresh camera baseline."""
    from . import camera_controller

    main = get_main_module()
    reset_world_tracking_baseline()
    reset_smooth_filters()
    main.world_tracking_enabled = False

    if clear_only:
        main.prepared_world_tracking_session_id = None
        debug_print("World tracking attempt state cleared without overwriting reset baselines")
        return

    save_rotation_baseline()
    save_position_baseline()
    main.prepared_world_tracking_session_id = getattr(main, "active_world_tracking_session_id", None)
    debug_print("World tracking attempt baseline prepared")

def _normalize_world_tracking_session_id(value):
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _is_object_mode(scene=None):
    try:
        return object_control_mode.is_object_mode(scene or getattr(bpy.context, "scene", None))
    except Exception:
        return False


def _get_control_state_values(scene):
    if _is_object_mode(scene):
        return {
            "acceleration_factor": float(getattr(scene, "bcc_object_acceleration_factor", 2.0)),
            "zoom_factor": 0.0,
            "world_tracking_scale": float(getattr(scene, "bcc_object_world_tracking_scale", 1.0)),
            "lock_height": bool(getattr(scene, "bcc_object_lock_height", False)),
            "lock_horizon": False,
            "locked_height": float(getattr(scene, "bcc_object_locked_height", 0.0)),
        }

    return {
        "acceleration_factor": float(getattr(scene, "acceleration_factor", 4.0)),
        "zoom_factor": float(getattr(scene, "zoom_factor", 0.0)),
        "world_tracking_scale": float(getattr(scene, "world_tracking_scale", 1.0)),
        "lock_height": bool(getattr(scene, "lock_height", False)),
        "lock_horizon": bool(getattr(scene, "lock_horizon", False)),
        "locked_height": float(getattr(scene, "locked_height", 0.0)),
    }


def _get_camera_inventory_payload(scene):
    if scene is None:
        return {"active_camera": "", "cameras": []}

    cameras = sorted(
        obj.name
        for obj in getattr(scene, "objects", [])
        if getattr(obj, "type", None) == "CAMERA"
    )
    active_camera = getattr(getattr(scene, "camera", None), "name", "") or ""
    return {
        "active_camera": active_camera,
        "cameras": [{"name": name, "active": name == active_camera} for name in cameras],
    }

def send_zoom_sync_state(addr=None, scene=None):
    main = get_main_module()
    if not main.udp_socket:
        return

    resolved_scene = scene or getattr(bpy.context, "scene", None)
    target_addr = addr or main.last_client_addr
    if resolved_scene is None or not target_addr:
        return

    if _is_object_mode(resolved_scene):
        payload = {"factor": 0.0}
    else:
        from .camera_controller import get_zoom_sync_payload
        payload = get_zoom_sync_payload(
            camera=getattr(resolved_scene, "camera", None),
            zoom_factor=getattr(resolved_scene, "zoom_factor", 0.0),
        )
    send_udp_json(main.udp_socket, target_addr, "zoom_factor", payload)


def send_camera_inventory(addr=None, scene=None):
    main = get_main_module()
    if not main.udp_socket:
        return

    resolved_scene = scene or getattr(bpy.context, "scene", None)
    target_addr = addr or main.last_client_addr
    if resolved_scene is None or not target_addr:
        return

    send_udp_json(
        main.udp_socket,
        target_addr,
        "camera_inventory",
        _get_camera_inventory_payload(resolved_scene),
    )


def _send_camera_inventory_if_changed(scene=None, addr=None, force=False):
    global last_camera_inventory_signature

    resolved_scene = scene or getattr(bpy.context, "scene", None)
    if resolved_scene is None:
        return

    payload = _get_camera_inventory_payload(resolved_scene)
    signature = (
        payload["active_camera"],
        tuple(camera["name"] for camera in payload["cameras"]),
    )
    if force or signature != last_camera_inventory_signature:
        last_camera_inventory_signature = signature
        send_camera_inventory(addr=addr, scene=resolved_scene)


def _send_mode_sync_state(
    addr,
    scene,
    *,
    include_current_frame=True,
    include_streaming=False,
    include_config_server=False,
    include_camera_inventory=False,
    include_zoom_state=True,
):
    main = get_main_module()
    if not main.udp_socket or scene is None:
        return

    state = _get_control_state_values(scene)
    if include_current_frame:
        send_udp_json(main.udp_socket, addr, "timeline", {"frame": scene.frame_current})
    send_udp_json(main.udp_socket, addr, "timeline", {"frame_start": scene.frame_start})
    send_udp_json(main.udp_socket, addr, "timeline", {"frame_end": scene.frame_end})
    send_udp_json(main.udp_socket, addr, "acceleration_factor", {"factor": state["acceleration_factor"]})
    if include_zoom_state:
        send_zoom_sync_state(addr=addr, scene=scene)
    send_udp_json(main.udp_socket, addr, "world_tracking_scale", {"scale": state["world_tracking_scale"]})

    fps_value = get_scene_fps_value(scene)
    if fps_value is not None:
        send_udp_json(
            main.udp_socket,
            addr,
            "fps",
            {"value": fps_value, "fps": int(scene.render.fps), "fps_base": float(scene.render.fps_base)},
        )

    send_udp_json(main.udp_socket, addr, "lock_height", {"enabled": state["lock_height"]})
    send_udp_json(main.udp_socket, addr, "lock_horizon", {"enabled": state["lock_horizon"]})
    send_udp_json(main.udp_socket, addr, "locked_height", {"height": state["locked_height"]})
    send_udp_json(main.udp_socket, addr, "huds_enabled", {"enabled": bool(getattr(scene, "huds_enabled", True))})
    send_udp_json(main.udp_socket, addr, "camera_leveler_visible", {"visible": bool(getattr(scene, "camera_leveler_visible", True))})
    send_udp_json(main.udp_socket, addr, "grid_lines_visible", {"visible": bool(getattr(scene, "grid_lines_visible", False))})
    send_udp_json(
        main.udp_socket,
        addr,
        "record_channels",
        {
            "location": bool(getattr(scene, "record_location_enabled", True)),
            "rotation": bool(getattr(scene, "record_rotation_enabled", True)),
        },
    )

    if include_streaming:
        send_streaming_status(addr)

    if include_config_server:
        try:
            if config_server_running and config_server_url:
                send_udp_json(main.udp_socket, addr, "configuration_server", {"enabled": True, "url": config_server_url})
            else:
                send_udp_json(main.udp_socket, addr, "configuration_server", {"enabled": False})
        except Exception as e:
            debug_print(f"Error sending configuration server status: {e}")
            send_udp_json(main.udp_socket, addr, "configuration_server", {"enabled": False})

    if include_camera_inventory:
        _send_camera_inventory_if_changed(scene=scene, addr=addr, force=True)


def _with_update_fields(main, payload):
    """Add whether a newer add-on is known (2.8.1+): the app offers to update Blender."""
    try:
        from . import remote_update
        payload.update(remote_update.pong_fields(main.ADDON_VERSION))
    except Exception as e:
        debug_print(f"Could not add the update fields: {e}")
    return payload


def _build_pong_payload(request_data):
    main = get_main_module()
    version_suffix = f"{main.VERSION}:{main.SUFFIX.lower()}" if main.SUFFIX else main.VERSION
    payload = {
        "version": version_suffix,
        "isLightVersion": False,
        "recording": bool(main.recording or getattr(main, "recording_preparing", False)),
        "baking": bool(main.baking_in_progress),
        # The app lists the Blender versions this phone is paired with.
        "blender": ".".join(map(str, bpy.app.version)),
    }
    _with_update_fields(main, payload)

    if _is_object_mode():
        return object_control_mode.extend_pong_payload(payload, request_data)

    request_id = request_data.get("request_id")
    if request_id:
        payload["request_id"] = request_id
    session_id = _normalize_world_tracking_session_id(request_data.get("session_id"))
    if session_id is not None:
        payload["session_id"] = session_id
    if request_data.get("request_camera_rotation") is True:
        payload.update(_get_active_camera_global_rotation_payload())
    else:
        from .camera_controller import get_zoom_sync_payload
        payload.update(get_zoom_sync_payload())
    return payload

def is_server_running():
    """Check if the UDP server is already running."""
    main = get_main_module()
    
    # Check if our internal server flag is True and socket exists
    if main.server_running and main.udp_socket:
        try:
            # Try to check socket state
            return not main.udp_socket._closed
        except Exception:
            return False
    return False

def set_config_server_status(running, url=None):
    """Update the configuration server status."""
    global config_server_running, config_server_url
    config_server_running = running
    config_server_url = url if running else None
    debug_print(f"Configuration server status updated: running={running}, url={url}")

def get_config_server_status():
    """Get the current configuration server status."""
    return config_server_running, config_server_url

def send_streaming_status(addr=None):
    main = get_main_module()
    if not main.udp_socket:
        return

    target_addr = addr or main.last_client_addr
    if not target_addr:
        return

    try:
        from .streaming_manager import (
            get_streaming_status,
            get_streaming_video_capability,
            is_streaming_running,
        )
        if is_streaming_running():
            streaming_status = get_streaming_status()
            from .streaming_manager import token_query
            streaming_url = f"{streaming_status['ip']}:{streaming_status['port']}/view{token_query()}"
            payload = {"enabled": True, "url": streaming_url}
            video = get_streaming_video_capability()
            if video:
                # Apps that know the protocol play it natively; older apps ignore the
                # field and keep loading the MJPEG URL.
                payload["video"] = video
            send_udp_json(main.udp_socket, target_addr, "streaming", payload)
        else:
            send_udp_json(main.udp_socket, target_addr, "streaming", {"enabled": False})
    except Exception as e:
        debug_print(f"Error sending streaming status: {e}")
        try:
            send_udp_json(main.udp_socket, target_addr, "streaming", {"enabled": False})
        except Exception:
            pass


def send_client_message(message, alert_type="info", duration_millis=None, addr=None):
    """Send a generic alert request to the connected Android client.

    Older clients safely ignore the unknown ``server_message`` event.  The
    payload stays UI-agnostic apart from a small alert severity vocabulary so
    future server-side notices can reuse the same transport.
    """
    main = get_main_module()
    target_addr = addr or getattr(main, "last_client_addr", None)
    if not getattr(main, "udp_socket", None) or not target_addr:
        return False

    normalized_message = str(message or "").strip()
    if not normalized_message:
        return False

    normalized_type = str(alert_type or "info").strip().lower()
    if normalized_type not in {"info", "success", "warning", "error"}:
        normalized_type = "info"

    payload = {
        "message": normalized_message,
        "alertType": normalized_type,
    }
    if duration_millis is not None:
        try:
            payload["durationMillis"] = max(800, int(duration_millis))
        except (TypeError, ValueError):
            pass

    send_udp_json(main.udp_socket, target_addr, "server_message", payload)
    return True

@persistent
def send_timeline_data_on_load(dummy):
    """Send timeline data when project loads"""
    # Only send and schedule timers if the server is running
    if not is_server_running():
        return
    from .camera_controller import register_global_timer
    register_global_timer()
    global last_animation_state
    last_animation_state = None
    scene = bpy.context.scene
    current_frame = scene.frame_current
    start_frame = scene.frame_start
    end_frame = scene.frame_end
    acceleration_factor = scene.acceleration_factor
    zoom_factor = getattr(scene, 'zoom_factor', 0.0)
    # Get reference to main module for global variables
    main = get_main_module()
    if main.udp_socket and main.last_client_addr:
        send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"frame": current_frame})
        send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"frame_start": start_frame})
        send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"frame_end": end_frame})
        send_udp_json(main.udp_socket, main.last_client_addr, "acceleration_factor", {"factor": acceleration_factor})
        send_udp_json(main.udp_socket, main.last_client_addr, "zoom_factor", {"factor": zoom_factor})
        fps_value = get_scene_fps_value(scene)
        if fps_value is not None:
            send_udp_json(
                main.udp_socket,
                main.last_client_addr,
                "fps",
                {"value": fps_value, "fps": int(scene.render.fps), "fps_base": float(scene.render.fps_base)},
            )
        _send_camera_inventory_if_changed(scene=scene, addr=main.last_client_addr, force=True)
        debug_print("Timeline data sent on project load.")

@persistent
def animation_state_handler():
    """Check if the animation starts or stops and notify the client accordingly."""
    main = get_main_module()
    global last_animation_state
    
    # CRITICAL: Validate context before accessing it
    try:
        if not bpy.context or not bpy.context.screen or not bpy.context.scene:
            debug_print("Invalid context in animation_state_handler, skipping")
            return 0.1
            
        current_state = bpy.context.screen.is_animation_playing
        current_frame = bpy.context.scene.frame_current
        if last_animation_state is None:
            last_animation_state = current_state
    except Exception as e:
        debug_print(f"Error accessing context in animation_state_handler: {e}")
        return 0.1

    if current_state and not last_animation_state:
        if main.udp_socket is not None and main.last_client_addr is not None:
            try:
                send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"state": "playing"})
                # Send the current frame as well
                debug_print("Animation play detected: sending TIMELINE[playing] and current frame:", current_frame)
            except Exception as e:
                debug_print("Failed to send play message via timer:", e)
    elif not current_state and last_animation_state:
        if main.udp_socket is not None and main.last_client_addr is not None:
            try:
                send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"state": "paused"})
                debug_print("Animation stop detected: sending TIMELINE[paused] and current frame:", current_frame)
            except Exception as e:
                debug_print("Failed to send pause message via timer:", e)
    last_animation_state = current_state
    return 0.1

@persistent
def timeline_update_handler(dummy):
    """Monitor timeline updates and send frame start/end changes."""
    global prev_frame_start, prev_frame_end, prev_scene_fps, prev_scene_fps_base
    
    # CRITICAL: Prevent race conditions with threading.Lock (non-blocking acquire)
    if not _handler_lock.acquire(blocking=False):
        return
    
    try:
        main = get_main_module()
        
        # CRITICAL: Validate context before accessing it
        try:
            if not bpy.context or not bpy.context.scene:
                debug_print("Invalid context in timeline_update_handler, skipping")
                return
                
            scene = bpy.context.scene
        except Exception as e:
            debug_print(f"Error accessing context in timeline_update_handler: {e}")
            return
        
        if prev_frame_start is None or prev_frame_end is None:
            prev_frame_start = scene.frame_start
            prev_frame_end = scene.frame_end
            try:
                prev_scene_fps = int(scene.render.fps)
                prev_scene_fps_base = float(scene.render.fps_base)
            except Exception:
                prev_scene_fps = None
                prev_scene_fps_base = None
            return

        if scene.frame_start != prev_frame_start:
            prev_frame_start = scene.frame_start
            if main.udp_socket and main.last_client_addr:
                try:
                    send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"frame_start": scene.frame_start})
                except Exception as e:
                    debug_print(f"Error sending frame_start update: {e}")

        if scene.frame_end != prev_frame_end:
            prev_frame_end = scene.frame_end
            if main.udp_socket and main.last_client_addr:
                try:
                    send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"frame_end": scene.frame_end})
                except Exception as e:
                    debug_print(f"Error sending frame_end update: {e}")

        try:
            current_fps = int(scene.render.fps)
            current_fps_base = float(scene.render.fps_base)
        except Exception:
            current_fps = None
            current_fps_base = None

        if current_fps is not None and current_fps_base is not None:
            if current_fps != prev_scene_fps or current_fps_base != prev_scene_fps_base:
                prev_scene_fps = current_fps
                prev_scene_fps_base = current_fps_base
                fps_value = get_scene_fps_value(scene)
                if fps_value is not None and main.udp_socket and main.last_client_addr:
                    try:
                        send_udp_json(
                            main.udp_socket,
                            main.last_client_addr,
                            "fps",
                            {"value": fps_value, "fps": int(scene.render.fps), "fps_base": float(scene.render.fps_base)},
                        )
                    except Exception as e:
                        debug_print(f"Error sending fps update: {e}")

        # Recording/baking do not intentionally change the camera inventory.
        # Avoid a full scene.objects scan for every depsgraph update in these hot paths.
        if (
            not getattr(main, "recording", False)
            and not getattr(main, "baking_in_progress", False)
            and main.udp_socket
            and main.last_client_addr
        ):
            _send_camera_inventory_if_changed(scene=scene, addr=main.last_client_addr)
    finally:
        _handler_lock.release()

@persistent
def timeline_frame_change_handler(scene):
    """Send timeline frame change notifications to the client."""
    global timeline_update_locked
    
    # CRITICAL: Prevent race conditions with threading.Lock (non-blocking acquire)
    if not _handler_lock.acquire(blocking=False):
        return None
    
    try:
        main = get_main_module()
        
        # CRITICAL: Validate context and parameters
        try:
            if not scene or not main.udp_socket or not main.last_client_addr:
                return None
                
            if timeline_update_locked:
                return None
        except Exception as e:
            debug_print(f"Error validating context in timeline_frame_change_handler: {e}")
            return None
            
        try:
            send_udp_json(main.udp_socket, main.last_client_addr, "timeline", {"frame": scene.frame_current})
        except Exception as e:
            debug_print("Failed to send timeline frame change:", e)
        return None
    finally:
        _handler_lock.release()


def _process_json_command(obj, addr):
    main = get_main_module()
    from . import camera_controller
    from .camera_controller import MIN_DELTA
    global timeline_update_locked

    msg_type = str(obj.get("type", "")).strip().lower()
    data = obj.get("data")
    if not isinstance(data, dict):
        data = {}

    if msg_type == "ping_routine":
        def safe_ping_routine(_addr=addr):
            try:
                _main = get_main_module()
                if _main.udp_socket:
                    scene = bpy.context.scene
                    version_suffix = f"{_main.VERSION}:{_main.SUFFIX.lower()}" if _main.SUFFIX else _main.VERSION
                    send_udp_json(
                        _main.udp_socket,
                        _addr,
                        "pong_routine",
                        _with_update_fields(_main, {
                            "version": version_suffix,
                            "isLightVersion": False,
                            "recording": bool(_main.recording or getattr(_main, "recording_preparing", False)),
                            "baking": bool(_main.baking_in_progress),
                        }),
                    )
                    if (
                        not _main.recording
                        and not getattr(_main, "recording_preparing", False)
                        and not _main.baking_in_progress
                    ):
                        _send_mode_sync_state(
                            _addr,
                            scene,
                            include_current_frame=False,
                            include_streaming=True,
                            include_config_server=True,
                            include_zoom_state=False,
                        )
            except Exception as e:
                debug_print(f"Error in safe_ping_routine: {e}")
            return None
        bpy.app.timers.register(safe_ping_routine, first_interval=0)
        return

    if msg_type == "camera_inventory_request":
        def safe_camera_inventory_request(_addr=addr):
            try:
                send_camera_inventory(addr=_addr, scene=bpy.context.scene)
            except Exception as e:
                debug_print(f"Error in safe_camera_inventory_request: {e}")
            return None
        bpy.app.timers.register(safe_camera_inventory_request, first_interval=0)
        return

    if msg_type == "active_camera":
        requested_name = str(data.get("name", "")).strip()
        if not requested_name:
            def safe_send_cam_inventory(_addr=addr):
                try:
                    send_camera_inventory(addr=_addr, scene=bpy.context.scene)
                except Exception as e:
                    debug_print(f"Error in safe_send_cam_inventory: {e}")
                return None
            bpy.app.timers.register(safe_send_cam_inventory, first_interval=0)
            return

        def safe_set_active_camera():
            try:
                scene = bpy.context.scene
                if scene is None:
                    return None

                camera_obj = next(
                    (
                        obj for obj in scene.objects
                        if obj.name == requested_name and getattr(obj, "type", None) == "CAMERA"
                    ),
                    None,
                )
                if camera_obj is not None:
                    scene.camera = camera_obj
                send_camera_inventory(addr=addr, scene=scene)
            except Exception as e:
                debug_print(f"Error setting active camera: {e}")
                try:
                    send_camera_inventory(addr=addr, scene=getattr(bpy.context, "scene", None))
                except Exception:
                    pass
            return None

        bpy.app.timers.register(safe_set_active_camera, first_interval=0)
        return

    if msg_type == "addon_update_request":
        # The phone asks Blender to update this add-on from its GitHub releases (it cannot send
        # or pick a package). Progress goes back as addon_update_status.
        def run_update_request(_addr=addr):
            try:
                _main = get_main_module()
                from . import remote_update

                def report(state, extra=None):
                    send_udp_json(_main.udp_socket, _addr, "addon_update_status", {"state": state, **(extra or {})})

                remote_update.handle_request(report)
            except Exception as e:
                debug_print(f"Error handling the app's update request: {e}")
            return None
        bpy.app.timers.register(run_update_request, first_interval=0)
        return

    if msg_type == "ping":
        _ping_data = data
        def safe_ping(_addr=addr, _data=_ping_data):
            try:
                _main = get_main_module()
                if _main.udp_socket:
                    scene = bpy.context.scene
                    is_camera_rotation_request = _data.get("request_camera_rotation") is True
                    if not _is_object_mode(scene) and not is_camera_rotation_request:
                        # Re-capture the current physical camera's FOV as the new session baseline
                        # so the zoom slider correctly starts exactly at 0.0 and aligns
                        # with the camera's true focal length.
                        from .camera_controller import capture_session_baseline
                        capture_session_baseline()

                    send_udp_json(_main.udp_socket, _addr, "pong", _build_pong_payload(_data))
                    _send_mode_sync_state(
                        _addr,
                        scene,
                        include_current_frame=True,
                        include_camera_inventory=True,
                        include_zoom_state=not is_camera_rotation_request,
                    )
            except Exception as e:
                debug_print(f"Error in safe_ping: {e}")
            return None
        bpy.app.timers.register(safe_ping, first_interval=0)
        return

    if msg_type == "streaming_mode":
        enabled = data.get("enabled")

        def safe_toggle_streaming():
            try:
                from .streaming_manager import start_streaming, cleanup_streaming
                if enabled is True:
                    try:
                        if bpy.context and bpy.context.screen:
                            for area in bpy.context.screen.areas:
                                if area.type == 'VIEW_3D':
                                    space = area.spaces.active
                                    region_3d = getattr(space, "region_3d", None)
                                    if region_3d and region_3d.view_perspective != 'CAMERA':
                                        region_3d.view_perspective = 'CAMERA'
                                    break
                    except Exception:
                        pass
                    start_streaming()
                elif enabled is False:
                    cleanup_streaming()
                send_streaming_status(addr)
            except Exception as e:
                debug_print(f"Error processing streaming_mode: {e}")
                try:
                    if main.udp_socket:
                        send_udp_json(main.udp_socket, addr, "streaming", {"enabled": False})
                except Exception:
                    pass
            return None

        bpy.app.timers.register(safe_toggle_streaming, first_interval=0)
        return

    if main.baking_in_progress:
        return

    if msg_type == "timeline" and not main.recording:
        timeline_update_locked = True
        try:
            if "frame" in data and "frame_start" not in data and "frame_end" not in data:
                main.pending_frame = int(data["frame"])
                schedule_frame_update()
            elif "frame_start" in data:
                _fs_val = int(data["frame_start"])
                def safe_set_frame_start(_val=_fs_val):
                    try:
                        bpy.context.scene.frame_start = _val
                    except Exception as e:
                        debug_print(f"Error setting frame_start: {e}")
                    return None
                bpy.app.timers.register(safe_set_frame_start, first_interval=0)
            elif "frame_end" in data:
                _fe_val = int(data["frame_end"])
                def safe_set_frame_end(_val=_fe_val):
                    try:
                        bpy.context.scene.frame_end = _val
                    except Exception as e:
                        debug_print(f"Error setting frame_end: {e}")
                    return None
                bpy.app.timers.register(safe_set_frame_end, first_interval=0)
            else:
                debug_print(f"Unknown timeline payload: {data}")
        except Exception as e:
            debug_print(f"Error processing timeline payload: {e}")
        finally:
            timeline_update_locked = False
        return

    if msg_type == "timeline_command":
        cmd_name = str(data.get("command", data.get("action", ""))).strip().lower()
        _addr = addr

        # Map each command name to the bpy operator + response label.
        # All ops run on the main thread via bpy.app.timers.
        def safe_timeline_command(_name=cmd_name, _a=_addr):
            _main = get_main_module()
            response = "unknown_command"
            try:
                if _name == "start":
                    bpy.ops.screen.frame_jump(end=False)
                    response = "first_frame"
                elif _name == "backward_keyframe":
                    bpy.ops.screen.keyframe_jump(next=False)
                    response = "previous_keyframe"
                elif _name == "reverse_play":
                    bpy.ops.screen.animation_play(reverse=True)
                    response = "reverse_play"
                elif _name == "pause":
                    bpy.ops.screen.animation_cancel(restore_frame=False)
                    response = "paused"
                elif _name == "play":
                    bpy.ops.screen.animation_play()
                    response = "normal_play"
                elif _name == "forward_keyframe":
                    bpy.ops.screen.keyframe_jump(next=True)
                    response = "next_keyframe"
                elif _name == "forward":
                    bpy.ops.screen.frame_jump(end=True)
                    response = "last_frame"
                else:
                    debug_print(f"Unknown timeline_command: {_name}")
            except Exception as e:
                response = f"error: {e}"
                debug_print(f"Error executing timeline_command '{_name}': {e}")
            debug_print(f"Timeline command '{_name}' -> {response}")
            try:
                if _main.udp_socket:
                    send_udp_json(_main.udp_socket, _a, "timeline", {"result": response})
            except Exception as e:
                debug_print(f"Failed to send timeline result: {e}")
            return None

        bpy.app.timers.register(safe_timeline_command, first_interval=0)
        return

    if msg_type in {"record_channels", "record_start"}:
        def safe_record_channels_command(_type=msg_type, _data=dict(data), _addr=addr):
            try:
                _main = get_main_module()
                scene = bpy.context.scene
                location_value = _data.get("location")
                rotation_value = _data.get("rotation")
                location = (
                    location_value
                    if isinstance(location_value, bool)
                    else bool(getattr(scene, "record_location_enabled", True))
                )
                rotation = (
                    rotation_value
                    if isinstance(rotation_value, bool)
                    else bool(getattr(scene, "record_rotation_enabled", True))
                )

                _main.updating_from_udp = True
                try:
                    scene.record_location_enabled = location
                    scene.record_rotation_enabled = rotation
                finally:
                    _main.updating_from_udp = False

                if _main.udp_socket:
                    send_udp_json(
                        _main.udp_socket,
                        _addr,
                        "record_channels",
                        {"location": location, "rotation": rotation},
                    )

                if _type == "record_start":
                    if _is_object_mode(scene):
                        object_control_mode.start_recording()
                    else:
                        start_recording()
            except Exception as e:
                debug_print(f"Error applying recording channels: {e}")
            return None

        bpy.app.timers.register(safe_record_channels_command, first_interval=0)
        return

    if _is_object_mode() and object_control_mode.handle_json_command(msg_type, data, addr):
        return

    if msg_type == "lock_height":
        enabled = data.get("enabled")
        def safe_lock_height(_enabled=enabled):
            try:
                _main = get_main_module()
                if _enabled is True:
                    scene = bpy.context.scene
                    camera = scene.camera
                    if camera and camera.name in bpy.data.objects:
                        camera = bpy.data.objects[camera.name]
                        scene.lock_height = True
                        scene.locked_height = camera.location.z
                        if _main.udp_socket and _main.last_client_addr:
                            send_udp_json(_main.udp_socket, _main.last_client_addr, "locked_height", {"height": scene.locked_height})
                elif _enabled is False:
                    bpy.context.scene.lock_height = False
                    if _main.udp_socket and _main.last_client_addr:
                        send_udp_json(_main.udp_socket, _main.last_client_addr, "lock_height", {"enabled": False})
            except Exception as e:
                debug_print(f"Error in safe_lock_height: {e}")
            return None
        bpy.app.timers.register(safe_lock_height, first_interval=0)
        return

    if msg_type == "lock_horizon":
        enabled = data.get("enabled")
        def safe_lock_horizon(_enabled=enabled):
            try:
                _main = get_main_module()
                scene = bpy.context.scene
                if _enabled is True:
                    scene.lock_horizon = True
                    if _main.udp_socket and _main.last_client_addr:
                        send_udp_json(_main.udp_socket, _main.last_client_addr, "lock_horizon", {"enabled": True})
                elif _enabled is False:
                    scene.lock_horizon = False
                    if _main.udp_socket and _main.last_client_addr:
                        send_udp_json(_main.udp_socket, _main.last_client_addr, "lock_horizon", {"enabled": False})
            except Exception as e:
                debug_print(f"Error in safe_lock_horizon: {e}")
            return None
        bpy.app.timers.register(safe_lock_horizon, first_interval=0)
        return

    if msg_type == "locked_height":
        try:
            _lh_val = float(data.get("height"))
        except Exception as e:
            debug_print(f"Error parsing locked_height: {e}")
            return
        def safe_locked_height(_val=_lh_val):
            try:
                _main = get_main_module()
                scene = bpy.context.scene
                scene.locked_height = _val
                if _main.udp_socket and _main.last_client_addr:
                    send_udp_json(_main.udp_socket, _main.last_client_addr, "locked_height", {"height": _val})
            except Exception as e:
                debug_print(f"Error in safe_locked_height: {e}")
            return None
        bpy.app.timers.register(safe_locked_height, first_interval=0)
        return

    if msg_type == "acceleration_factor":
        try:
            _af_val = max(0.01, min(10.00, float(data.get("factor"))))
        except Exception as e:
            debug_print(f"Error parsing acceleration_factor: {e}")
            return
        def safe_acceleration_factor(_val=_af_val, _addr=addr):
            try:
                _main = get_main_module()
                bpy.context.scene.acceleration_factor = _val
                if _main.udp_socket and _main.last_client_addr:
                    send_udp_json(_main.udp_socket, _addr, "acceleration_factor", {"factor": _val})
            except Exception as e:
                debug_print(f"Error in safe_acceleration_factor: {e}")
            return None
        bpy.app.timers.register(safe_acceleration_factor, first_interval=0)
        return

    if msg_type == "world_tracking_scale":
        try:
            _wts_val = max(0.01, min(20.0, float(data.get("scale", data.get("factor")))))
        except Exception as e:
            debug_print(f"Error parsing world_tracking_scale: {e}")
            return
        def safe_world_tracking_scale(_val=_wts_val):
            _main = get_main_module()
            try:
                _main.updating_from_udp = True
                bpy.context.scene.world_tracking_scale = _val
                _main.updating_from_udp = False
            except Exception as e:
                _main.updating_from_udp = False
                debug_print(f"Error in safe_world_tracking_scale: {e}")
            return None
        bpy.app.timers.register(safe_world_tracking_scale, first_interval=0)
        return

    if msg_type == "zoom_factor":
        try:
            _zf_val = max(-100.0, min(100.0, float(data.get("factor"))))
        except Exception as e:
            debug_print(f"Error parsing zoom_factor: {e}")
            return
        # _process_json_command already runs on the main thread from the command
        # dispatcher, and queue_zoom_factor only records the target for the shared
        # camera tick. An extra timer hop here just delayed every zoom sample by a
        # full main-loop iteration.
        try:
            _main = get_main_module()
            queue_zoom_factor(_zf_val)
            if hasattr(camera_controller, 'zoom_changed_during_recording'):
                if _main and _main.recording:
                    camera_controller.zoom_changed_during_recording = True
        except Exception as e:
            debug_print(f"Error applying zoom_factor: {e}")
        return

    if msg_type == "huds_enabled":
        enabled = data.get("enabled")
        def safe_huds_enabled(_enabled=enabled):
            _main = get_main_module()
            try:
                _main.updating_from_udp = True
                bpy.context.scene.huds_enabled = bool(_enabled)
                _main.updating_from_udp = False
            except Exception as e:
                _main.updating_from_udp = False
                debug_print(f"Error in safe_huds_enabled: {e}")
            return None
        bpy.app.timers.register(safe_huds_enabled, first_interval=0)
        return

    if msg_type == "camera_leveler_visible":
        visible = data.get("visible")
        def safe_camera_leveler_visible(_visible=visible):
            _main = get_main_module()
            try:
                _main.updating_from_udp = True
                bpy.context.scene.camera_leveler_visible = bool(_visible)
                _main.updating_from_udp = False
            except Exception as e:
                _main.updating_from_udp = False
                debug_print(f"Error in safe_camera_leveler_visible: {e}")
            return None
        bpy.app.timers.register(safe_camera_leveler_visible, first_interval=0)
        return

    if msg_type == "grid_lines_visible":
        visible = data.get("visible")
        def safe_grid_lines_visible(_visible=visible):
            _main = get_main_module()
            try:
                _main.updating_from_udp = True
                bpy.context.scene.grid_lines_visible = bool(_visible)
                _main.updating_from_udp = False
            except Exception as e:
                _main.updating_from_udp = False
                debug_print(f"Error in safe_grid_lines_visible: {e}")
            return None
        bpy.app.timers.register(safe_grid_lines_visible, first_interval=0)
        return

    if msg_type == "fps":
        try:
            fps_value = float(data.get("value", data.get("fps")))
        except Exception as e:
            debug_print(f"Error parsing fps: {e}")
            return
        def safe_set_fps():
            try:
                scene = bpy.context.scene
                apply_scene_fps(scene, fps_value)
                new_value = get_scene_fps_value(scene)
                if main.udp_socket and addr and new_value is not None:
                    send_udp_json(
                        main.udp_socket,
                        addr,
                        "fps",
                        {"value": new_value, "fps": int(scene.render.fps), "fps_base": float(scene.render.fps_base)},
                    )
            except Exception as e:
                debug_print(f"Error applying FPS: {e}")
            return None

        bpy.app.timers.register(safe_set_fps, first_interval=0)
        return

    if msg_type == "world_tracking_prepare":
        _wtp_clear = bool(data.get("clear_only", False))
        _wtp_sid = _normalize_world_tracking_session_id(data.get("session_id"))
        def safe_world_tracking_prepare(_clear_only=_wtp_clear, _sid=_wtp_sid):
            try:
                _main = get_main_module()
                _main.active_world_tracking_session_id = _sid
                _reset_pending_camera_motion_frame(reset_recording=False)
                if getattr(_main, "gesture_active", False) and _main.rotation_active:
                    commit_active_mode_rotation_to_gesture_baseline()
                _main.rotation_active = False
                _prepare_world_tracking_attempt(clear_only=_clear_only)
            except Exception as e:
                debug_print(f"Error in safe_world_tracking_prepare: {e}")
            return None
        bpy.app.timers.register(safe_world_tracking_prepare, first_interval=0)
        return

    if msg_type == "toggle_camera_view":
        from .utils import toggle_camera_view
        bpy.app.timers.register(toggle_camera_view, first_interval=0)
        return

    if msg_type == "camera_view":
        enabled = data.get("enabled")

        def safe_set_camera_view():
            try:
                if not bpy.context or not bpy.context.screen:
                    return None

                area_3d = None
                for area in bpy.context.screen.areas:
                    if area.type == 'VIEW_3D':
                        area_3d = area
                        break
                if not area_3d:
                    return None

                space = area_3d.spaces.active
                region_3d = getattr(space, "region_3d", None)
                if not region_3d:
                    return None

                if enabled is True:
                    if region_3d.view_perspective != 'CAMERA':
                        region_3d.view_perspective = 'CAMERA'
                elif enabled is False:
                    if region_3d.view_perspective == 'CAMERA':
                        region_3d.view_perspective = 'PERSP'
            except Exception as e:
                debug_print(f"Error processing camera_view: {e}")
            return None

        bpy.app.timers.register(safe_set_camera_view, first_interval=0)
        return

    if msg_type == "smooth_filter":
        _sf_enabled = data.get("enabled")
        def safe_smooth_filter(_enabled=_sf_enabled):
            try:
                if _enabled is True:
                    bpy.context.scene.smooth_enabled = True
                elif _enabled is False:
                    bpy.context.scene.smooth_enabled = False
            except Exception as e:
                debug_print(f"Error in safe_smooth_filter: {e}")
            return None
        bpy.app.timers.register(safe_smooth_filter, first_interval=0)
        return

    if msg_type == "delete_frames_left":
        mode = str(data.get("mode", "all")).strip().lower() or "all"
        invoke_with_ui_context(bpy.ops.bcc.delete_keyframes_left, mode=mode)
        return

    if msg_type == "delete_frames_right":
        mode = str(data.get("mode", "all")).strip().lower() or "all"
        invoke_with_ui_context(bpy.ops.bcc.delete_keyframes_right, mode=mode)
        return

    if msg_type == "delete_keyframes":
        mode = str(data.get("mode", "all")).strip().lower() or "all"
        bpy.app.timers.register(lambda: delete_camera_keyframes(mode=mode), first_interval=0)
        return

    if msg_type == "insert_location_keyframe":
        try:
            frame = int(data.get("frame"))
            invoke_with_ui_context(bpy.ops.bcc.insert_location_keyframe, frame=frame)
        except Exception as e:
            debug_print(f"Error inserting location keyframe: {e}")
        return

    if msg_type == "delete_location_keyframe":
        try:
            frame = int(data.get("frame"))
            invoke_with_ui_context(bpy.ops.bcc.delete_location_keyframe, frame=frame)
        except Exception as e:
            debug_print(f"Error deleting location keyframe: {e}")
        return

    if msg_type == "insert_zoom_keyframe":
        try:
            frame = int(data.get("frame"))
            invoke_with_ui_context(bpy.ops.bcc.insert_zoom_keyframe, frame=frame)
        except Exception as e:
            debug_print(f"Error inserting zoom keyframe: {e}")
        return

    if msg_type == "delete_zoom_keyframe":
        try:
            frame = int(data.get("frame"))
            invoke_with_ui_context(bpy.ops.bcc.delete_zoom_keyframe, frame=frame)
        except Exception as e:
            debug_print(f"Error deleting zoom keyframe: {e}")
        return

    if msg_type == "undo":
        # Invoke Blender's native Undo operator on the main thread with a valid UI context.
        # This is the same undo stack used by the Ctrl+Z shortcut.
        invoke_with_ui_context(bpy.ops.ed.undo)
        return

    if msg_type == "gesture_walk":
        try:
            dx = float(data.get("x"))
            dy = float(data.get("y"))
            acc = float(data.get("acc", 0.0))
            add_gesture_walk_data(dx, dy, acc)
        except Exception as e:
            debug_print(f"Error processing gesture walk: {e}")
        return

    if msg_type == "gesture_height":
        try:
            norm_y = float(data.get("y"))
            acc = float(data.get("acc", 0.0))
            add_gesture_vertical_data(norm_y, acc)
        except Exception as e:
            debug_print(f"Error processing gesture height: {e}")
        return

    if msg_type == "reset_rotation":
        bpy.app.timers.register(reset_camera_rotation, first_interval=0)
        return

    if msg_type == "reset_position":
        bpy.app.timers.register(reset_camera_position, first_interval=0)
        return

    if msg_type == "rotation_enable":
        def safe_rotation_enable():
            try:
                _main = get_main_module()
                _reset_pending_camera_motion_frame(reset_recording=False)
                save_rotation_baseline()
                save_position_baseline()
                reset_world_tracking_baseline()
                if getattr(_main, "gesture_active", False) and _main.world_tracking_enabled:
                    commit_active_mode_rotation_to_gesture_baseline()
                _main.rotation_active = True
                _main.world_tracking_enabled = False
                register_global_timer()
                register_frame_synced_update()
            except Exception as e:
                debug_print(f"Error in safe_rotation_enable: {e}")
            return None
        bpy.app.timers.register(safe_rotation_enable, first_interval=0)
        return

    if msg_type == "rotation_disable":
        def safe_rotation_disable():
            try:
                _main = get_main_module()
                _reset_pending_camera_motion_frame(reset_recording=False)
                if getattr(_main, "gesture_active", False) and _main.rotation_active:
                    commit_active_mode_rotation_to_gesture_baseline()
                _main.rotation_active = False
                if not (_main.walk_enabled or _main.world_tracking_enabled or getattr(_main, "gesture_active", False)):
                    unregister_frame_synced_update()
            except Exception as e:
                debug_print(f"Error in safe_rotation_disable: {e}")
            return None
        bpy.app.timers.register(safe_rotation_disable, first_interval=0)
        return

    if msg_type == "gesture_session":
        enabled = data.get("enabled")
        if enabled is True:
            def safe_enable_gesture_session():
                try:
                    reset_gesture_rotation_state()
                    camera_controller.save_gesture_rotation_baseline()
                    main = get_main_module()
                    main.gesture_active = True
                    register_global_timer()
                    register_frame_synced_update()
                except Exception as e:
                    debug_print(f"Error in safe_enable_gesture_session: {e}")
                return None
            bpy.app.timers.register(safe_enable_gesture_session, first_interval=0)
        elif enabled is False:
            def safe_disable_gesture_session():
                try:
                    commit_gesture_rotation_to_active_mode()
                    reset_gesture_rotation_state()
                    main = get_main_module()
                    main.gesture_active = False
                    if not (main.rotation_active or main.walk_enabled or main.world_tracking_enabled):
                        unregister_frame_synced_update()
                except Exception as e:
                    debug_print(f"Error in safe_disable_gesture_session: {e}")
                return None
            bpy.app.timers.register(safe_disable_gesture_session, first_interval=0)
        return


    if msg_type == "stop":
        def safe_stop():
            try:
                _main = get_main_module()
                _reset_pending_camera_motion_frame(reset_recording=False)
                reset_world_tracking_baseline()
                reset_gesture_rotation_state()
                reset_smooth_filters()
                _main.rotation_active = False
                _main.walk_enabled = False
                _main.world_tracking_enabled = False
                _main.gesture_active = False
                unregister_frame_synced_update()
            except Exception as e:
                debug_print(f"Error in safe_stop: {e}")
            return None
        bpy.app.timers.register(safe_stop, first_interval=0)
        return

    if msg_type == "gesture_rotate":
        try:
            pitch = float(data.get("pitch", 0.0))
            roll = float(data.get("roll", 0.0))
            yaw = float(data.get("yaw", 0.0))
            if abs(pitch) >= MIN_DELTA or abs(roll) >= MIN_DELTA or abs(yaw) >= MIN_DELTA:
                add_gesture_rotation_delta(pitch, roll, yaw)
        except Exception as e:
            debug_print(f"Error processing gesture rotation: {e}")
        return

    if msg_type == "record_stop":
        def safe_record_stop():
            _main = get_main_module()
            if getattr(_main, "recording_preparing", False):
                if _is_object_mode():
                    object_control_mode.request_recording_preparation_cancel()
                else:
                    camera_controller.request_recording_preparation_cancel()
            elif _main.recording:
                if _is_object_mode():
                    object_control_mode.stop_recording()
                else:
                    stop_recording()
            elif not _main.baking_in_progress and _main.udp_socket:
                send_udp_json(_main.udp_socket, addr, "baking_stopped")
            return None

        bpy.app.timers.register(safe_record_stop, first_interval=0)
        return

    if msg_type == "walk_mode":
        _wm_enabled = data.get("enabled")
        def safe_walk_mode(_enabled=_wm_enabled):
            try:
                _main = get_main_module()
                if _enabled is True:
                    _main.walk_enabled = True
                elif _enabled is False:
                    _reset_pending_camera_motion_frame(reset_recording=False)
                    _main.walk_enabled = False
            except Exception as e:
                debug_print(f"Error in safe_walk_mode: {e}")
            return None
        bpy.app.timers.register(safe_walk_mode, first_interval=0)
        return

    if msg_type == "camera_motion_frame":
        process_camera_motion_frame(data)
        return

    if msg_type == "world_tracking":
        _wt_enabled = data.get("enabled")
        _wt_session_id = _normalize_world_tracking_session_id(data.get("session_id"))
        _wt_data = data
        if _wt_enabled is True:
            def safe_wt_enable(_sid=_wt_session_id):
                try:
                    _main = get_main_module()
                    _main.active_world_tracking_session_id = _sid
                    prepared_session_id = _normalize_world_tracking_session_id(
                        getattr(_main, "prepared_world_tracking_session_id", None)
                    )
                    if prepared_session_id != _sid:
                        _prepare_world_tracking_attempt(clear_only=False)
                    else:
                        debug_print(f"Using prepared world tracking baseline for session {_sid}")
                    from .camera_controller import save_zoom_baseline
                    save_zoom_baseline()
                    if getattr(_main, "gesture_active", False) and _main.rotation_active:
                        commit_active_mode_rotation_to_gesture_baseline()
                    _main.rotation_active = False
                    _main.world_tracking_enabled = True
                    register_global_timer()
                    register_frame_synced_update()
                except Exception as e:
                    debug_print(f"Error in safe_wt_enable: {e}")
                return None
            bpy.app.timers.register(safe_wt_enable, first_interval=0)
            return
        if _wt_enabled is False:
            def safe_wt_disable(_sid=_wt_session_id):
                try:
                    _main = get_main_module()
                    active_session_id = getattr(_main, "active_world_tracking_session_id", None)
                    if active_session_id not in (None, _sid):
                        debug_print(f"Ignoring world tracking disable for stale session: {_sid}")
                        return None
                    if getattr(_main, "gesture_active", False) and _main.world_tracking_enabled:
                        commit_active_mode_rotation_to_gesture_baseline()
                    _prepare_world_tracking_attempt(clear_only=True)
                    _main.world_tracking_enabled = False
                    _main.active_world_tracking_session_id = None
                    _main.prepared_world_tracking_session_id = None
                    if not (_main.rotation_active or _main.walk_enabled or getattr(_main, "gesture_active", False)):
                        unregister_frame_synced_update()
                except Exception as e:
                    debug_print(f"Error in safe_wt_disable: {e}")
                return None
            bpy.app.timers.register(safe_wt_disable, first_interval=0)
            return
        active_session_id = getattr(main, "active_world_tracking_session_id", None)
        if active_session_id is not None and _wt_session_id != active_session_id:
            debug_print(f"Ignoring stale world tracking payload session={_wt_session_id} active={active_session_id}")
            return
        try:
            process_world_tracking_data(_wt_data)
        except Exception as e:
            debug_print(f"Error processing world_tracking payload: {e}")
        return

    debug_print(f"Unrecognized JSON command: {obj}")

def process_udp_command(cmd, addr):
    """Route incoming UDP data to the JSON command dispatcher.

    Only JSON-envelope messages ({"type": …}) are accepted.
    Plain-text legacy commands (UPPERCASE protocol) are no longer
    supported — the Android app has been JSON-only since V2.
    """
    try:
        json_obj = try_parse_udp_json(cmd)
        if json_obj is not None:
            _enqueue_json_command(json_obj, addr)
        else:
            _udp_debug_print(f"Ignored non-JSON packet (first 80 chars): {cmd[:80]}")
    except Exception as e:
        _udp_debug_print(f"Error in process_udp_command: {e}")
        
def udp_server(server_port):
    """Implement the UDP server to process incoming commands.
    
    Args:
        server_port: The UDP port to bind to. Must be read from bpy on the main
                     thread (by start_server) before this daemon thread starts,
                     because bpy.context is not safe to access from a secondary
                     thread.
    """
    main = get_main_module()
    global last_received_time, packet_counter, current_fps, last_fps_update_time

    # server_port is passed in from the main thread — do NOT read bpy here.
    try:
        main.udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        main.udp_socket.bind(("", server_port))
    except OSError as e:
        _udp_debug_print(f"Unable to bind UDP server on port {server_port}: {e}")
        if main.udp_socket:
            try:
                main.udp_socket.close()
            except Exception:
                pass
        main.udp_socket = None
        main.server_running = False
        return
    # On Windows, disable the automatic ICMP "Port Unreachable" -> WSAECONNRESET
    # behaviour which otherwise raises error 10054 on recvfrom after the client
    # closes its UDP socket.  This keeps the server alive instead of breaking
    # out of the receive loop.
    if sys.platform == "win32":
        try:
            import ctypes, ctypes.wintypes
            SIO_UDP_CONNRESET = 0x9800000C
            main.udp_socket.ioctl(SIO_UDP_CONNRESET, 0)
            _udp_debug_print("UDP connection-reset behaviour disabled (Windows)")
        except Exception as e:
            _udp_debug_print(f"Warning: could not disable UDP connection reset: {e}")
    main.server_running = True
    consecutive_socket_errors = 0

    while main.server_running:
        try:
            main.udp_socket.settimeout(1.0)
            data, addr = main.udp_socket.recvfrom(65535)
            consecutive_socket_errors = 0
            if _handle_addon_update_packet(data, addr):
                continue
            gate = getattr(main, "phone_gate", None)
            if gate is not None and not gate.admits(addr):
                # One phone at a time: tell the other phone, so the app can explain it.
                _tell_refused(gate, addr, "device_busy")
                continue
            if _answer_session_hello(data, addr) or _answer_pin_pairing(data, addr):
                continue
            session = getattr(main, "control_session", None)
            if session is not None:
                # Opens sealed datagrams (QR key), drops forged/replayed ones and refuses
                # plaintext while a secure phone is connected (or always, if required).
                raw = data
                data = session.accept(raw, addr)
                if data is None:
                    _udp_debug_print(f"Dropped unauthenticated datagram from {addr}")
                    if gate is not None and not raw.startswith(b"BC"):
                        # An unpaired (plaintext) phone: it must scan the QR code or enter the PIN.
                        _tell_refused(gate, addr, "pairing_required")
                    continue
            if gate is not None:
                if b'"client_goodbye"' in data:
                    gate.release(addr)
                    continue
                gate.mark_active(addr)
            main.last_client_addr = addr
            now = time.time()
            if data:
                last_received_time = now
                packet_counter += 1
                if now - last_fps_update_time >= 1.0:
                    current_fps = packet_counter
                    packet_counter = 0
                    last_fps_update_time = now

                decoded = data.decode("utf-8").strip()
                if not decoded:
                    continue
                commands = decoded.split(";")
                for token in commands:
                    cmd = token.strip()
                    if cmd:
                        process_udp_command(cmd, addr)
        except socket.timeout:
            continue
        except (ConnectionResetError, OSError) as e:
            # Ignore WSAECONNRESET (10054) errors that appear when the client
            # closes its socket – we want to keep the server running so that a
            # new client can reconnect.
            if getattr(e, "errno", None) == 10054 or getattr(e, "winerror", None) == 10054:
                _udp_debug_print("UDP reset (10054) received – continuing")
                continue
            consecutive_socket_errors += 1
            _udp_debug_print(
                f"Socket error in server ({consecutive_socket_errors}/3): {e}"
            )
            if consecutive_socket_errors >= 3:
                break
            time.sleep(0.1 * consecutive_socket_errors)
            continue
        except Exception as e:
            _udp_debug_print("Exception in server:", e)
            break

    if main.udp_socket:
        main.udp_socket.close()
        main.udp_socket = None  # Mark as closed so other handlers stop using it
    main.server_running = False  # Ensure UI knows server has stopped
    main.udp_server_cleanup_pending = True

def start_server(port):
    """Start the UDP server"""
    global server_thread, packet_counter, current_fps, last_fps_update_time
    global _streaming_state_hook_installed, last_camera_inventory_signature, _udp_debug_enabled
    global _rate_window_started_at
    main = get_main_module()
    
    packet_counter = 0
    current_fps = 0
    last_fps_update_time = time.time()
    last_camera_inventory_signature = None
    _clear_command_mailbox()
    main.udp_server_cleanup_pending = False
    _udp_debug_enabled = bool(getattr(bpy.context.scene, "debug_mode", False))
    _rate_window_started_at = time.time()
    
    from .utils import get_local_ip
    main.server_ip = get_local_ip()
    # Persistent pairing (QR scanned once) + a fresh session key every server start.
    start_pairing_session(main)
    
    # Read the UDP port on the main thread before spawning the daemon so that
    # the secondary thread never needs to touch bpy.context.
    udp_port = bpy.context.scene.udp_port
    server_thread = threading.Thread(target=udp_server, args=(udp_port,), daemon=True)
    server_thread.start()
    debug_print(f"Server started on {main.server_ip}:{port}")

    # These timers are registered from the operator/main thread. The receiver
    # thread performs socket I/O only and never touches bpy.
    if not bpy.app.timers.is_registered(_dispatch_udp_commands_on_main_thread):
        bpy.app.timers.register(_dispatch_udp_commands_on_main_thread, first_interval=0)
    bpy.app.timers.register(_start_server_runtime_on_main_thread, first_interval=0)

    # Register server-related handlers when server starts; timers are registered after server_running becomes True
    try:
        register_server_handlers()
    except Exception as e:
        debug_print(f"Error registering server handlers: {e}")

    if not _streaming_state_hook_installed:
        try:
            from .streaming_manager import add_streaming_state_callback

            def on_streaming_event(_payload):
                def send_status():
                    send_streaming_status()
                    return None

                try:
                    bpy.app.timers.register(send_status, first_interval=0)
                except Exception:
                    pass

            add_streaming_state_callback(on_streaming_event)
            _streaming_state_hook_installed = True
        except Exception as e:
            debug_print(f"Error setting streaming state hook: {e}")
    
    # Start camera leveler overlay
    try:
        from .camera_leveler import start_camera_leveler
        start_camera_leveler()
        debug_print("Camera leveler overlay started")
    except ImportError as e:
        debug_print(f"Could not import camera leveler: {e}")
    except Exception as e:
        debug_print(f"Error starting camera leveler: {e}")
    
    # Start grid lines overlay
    try:
        from .grid_lines import start_grid_lines
        start_grid_lines()
        debug_print("Grid lines overlay started")
    except ImportError as e:
        debug_print(f"Could not import grid lines: {e}")
    except Exception as e:
        debug_print(f"Error starting grid lines: {e}")

def pairing_directory():
    """Add-on user folder (kept across add-on updates), or Blender's config folder."""
    package = __package__ or "blender_camera_controller"
    try:
        return bpy.utils.extension_path_user(package, path="", create=True)
    except Exception:
        return bpy.utils.user_resource('CONFIG', path="blender_camera_controller", create=True)


def start_pairing_session(main, reset=False):
    """Load (or replace) the pairing key and derive this session's keys."""
    from . import pairing
    from .control_crypto import AddonControlSession
    directory = pairing_directory()
    if reset:
        main.pairing_server_id, main.pairing_key = pairing.reset_key(directory)
    else:
        main.pairing_server_id, main.pairing_key = pairing.load_or_create(directory)
    main.session_salt = pairing.new_salt()
    main.video_session_key = pairing.session_key(main.pairing_key, main.session_salt)
    main.control_session = AddonControlSession(main.video_session_key)
    from .pin_pairing import PinPairing
    main.pin_pairing = PinPairing(main.pairing_server_id, main.pairing_key)
    from .phone_gate import PhoneGate
    main.phone_gate = PhoneGate()


def _tell_refused(gate, addr, message_type):
    """Plaintext refusal (`device_busy` / `pairing_required`), at most once per second per sender."""
    main = get_main_module()
    if not gate.should_tell(addr) or not getattr(main, "udp_socket", None):
        return
    from .utils import encode_udp_json
    data = {"version": ".".join(map(str, main.ADDON_VERSION))}
    if message_type == "pairing_required":
        data["pin"] = True  # this add-on also pairs with the PIN shown in the panel
        data["blender"] = ".".join(map(str, bpy.app.version))
    try:
        main.udp_socket.sendto(encode_udp_json(message_type, data), addr)
    except OSError:
        pass


def _answer_session_hello(data, addr):
    """Plaintext `session_hello` -> `session_info` (UDP thread, no bpy). True if handled."""
    if b"session_hello" not in data or data[:2] == b"BC":
        return False
    obj = try_parse_udp_json(data.decode("utf-8", "replace").strip())
    if not obj or str(obj.get("type", "")).lower() != "session_hello":
        return False
    main = get_main_module()
    key = getattr(main, "pairing_key", None)
    if not key or not getattr(main, "udp_socket", None):
        return True
    from .pairing import session_info
    from .utils import encode_udp_json
    reply = encode_udp_json("session_info", session_info(main.pairing_server_id, key, main.session_salt))
    try:
        main.udp_socket.sendto(reply, addr)  # always plaintext: the phone has no session key yet
    except OSError:
        pass
    return True


def _answer_pin_pairing(data, addr):
    """Plaintext ``pin_hello`` / ``pin_proof`` (UDP thread, no bpy). True if handled."""
    if b'"pin_' not in data or data[:2] == b"BC":
        return False
    obj = try_parse_udp_json(data.decode("utf-8", "replace").strip())
    if not obj or str(obj.get("type", "")).lower() not in {"pin_hello", "pin_proof"}:
        return False
    main = get_main_module()
    pin_pairing = getattr(main, "pin_pairing", None)
    answer = pin_pairing.handle(obj) if pin_pairing is not None else None
    if answer is not None and getattr(main, "udp_socket", None):
        from .utils import encode_udp_json
        try:
            main.udp_socket.sendto(encode_udp_json(*answer), addr)
        except OSError:
            pass
    return True


def stop_server():
    """Stop the UDP server"""
    main = get_main_module()
    if main.last_client_addr and main.udp_socket:
        try:
            send_udp_json(main.udp_socket, main.last_client_addr, "disconnect_client")
            debug_print("Sent DISCONNECT_CLIENT to", main.last_client_addr)
        except Exception as e:
            debug_print("Error sending DISCONNECT_CLIENT:", e)
    main.server_running = False
    main.udp_server_cleanup_pending = False
    _clear_command_mailbox()
    
    # Stop camera leveler overlay
    try:
        from .camera_leveler import stop_camera_leveler
        stop_camera_leveler()
        debug_print("Camera leveler overlay stopped")
    except ImportError as e:
        debug_print(f"Could not import camera leveler: {e}")
    except Exception as e:
        debug_print(f"Error stopping camera leveler: {e}")
    
    # Stop grid lines overlay
    try:
        from .grid_lines import stop_grid_lines
        stop_grid_lines()
        debug_print("Grid lines overlay stopped")
    except ImportError as e:
        debug_print(f"Could not import grid lines: {e}")
    except Exception as e:
        debug_print(f"Error stopping grid lines: {e}")

    # Unregister handlers and timers when server stops
    try:
        unregister_server_handlers()
    except Exception as e:
        debug_print(f"Error unregistering server handlers: {e}")
    try:
        unregister_camera_timers()
    except Exception as e:
        debug_print(f"Error unregistering camera timers: {e}")
    try:
        unregister_frame_synced_update()
    except Exception as e:
        debug_print(f"Error unregistering frame-synced update: {e}")
    try:
        reset_camera_runtime_state()
    except Exception as e:
        debug_print(f"Error resetting Camera mode state: {e}")
    try:
        object_control_mode.reset_runtime_state()
    except Exception as e:
        debug_print(f"Error resetting Object mode state: {e}")
    
    # Stop streaming server if running
    try:
        from .streaming_manager import cleanup_streaming
        cleanup_streaming()
    except Exception as e:
        debug_print("Error stopping streaming:", e)


def stop_server_and_cleanup():
    """Run the same complete cleanup used by the sidebar Stop Server action."""
    stop_server()
    from .crop_config_server import cleanup_all_servers
    return cleanup_all_servers()


def _stop_server_for_lifecycle_event(event_name):
    """Stop active BCC services while Blender's Python runtime is available."""
    main = get_main_module()
    if main is None:
        return

    server_is_starting_or_running = (
        bool(getattr(main, "server_running", False))
        or getattr(main, "udp_socket", None) is not None
        or (server_thread is not None and server_thread.is_alive())
    )
    if not server_is_starting_or_running:
        return

    debug_print(f"Stopping Camera Controller server before {event_name}")
    try:
        stop_server_and_cleanup()
    except Exception as e:
        # The UDP stop has already run.  Do not let optional cleanup failures
        # interrupt Blender while it handles a lifecycle transition.
        debug_print(f"Error during {event_name} server cleanup: {e}")


@persistent
def stop_server_before_blend_load(_dummy):
    """Stop BCC services before Blender replaces the current file/scene."""
    _stop_server_for_lifecycle_event("loading a new file")


def stop_server_before_blender_exit(_dummy=None):
    """Stop BCC services before Blender exits when ``exit_pre`` is available."""
    _stop_server_for_lifecycle_event("exiting Blender")


def get_server_status():
    """Get current server status information"""
    main = get_main_module()
    return {
        'running': main.server_running,
        'ip': main.server_ip,
        'port': server_port,
        'fps': current_fps,
        'last_received': last_received_time,
        'connected': (time.time() - last_received_time) < 3 if last_received_time > 0 else False
    }

def register_server_handlers():
    """Register server-related handlers"""
    # Append the timeline frame change handler if it's not already present.
    if timeline_frame_change_handler not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(timeline_frame_change_handler)

    # Append the timeline dependency graph update handler if it's not already present.
    if timeline_update_handler not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(timeline_update_handler)

    # Register the animation state handler.
    if not bpy.app.timers.is_registered(animation_state_handler):
        bpy.app.timers.register(animation_state_handler, persistent=True)

    # Register handler so that it persists after loading new projects.
    if send_timeline_data_on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(send_timeline_data_on_load)

    # Stop the complete server stack before Blender replaces the active file.
    if stop_server_before_blend_load not in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.append(stop_server_before_blend_load)

    # Blender 5.1+ exposes exit_pre. Older supported Blender versions do not,
    # so this behavior is deliberately registered only when the API exists.
    exit_pre_handlers = getattr(bpy.app.handlers, "exit_pre", None)
    if (
        exit_pre_handlers is not None
        and stop_server_before_blender_exit not in exit_pre_handlers
    ):
        exit_pre_handlers.append(stop_server_before_blender_exit)

def unregister_server_handlers():
    """Unregister server-related handlers"""
    global timeline_update_locked, last_animation_state
    global prev_frame_start, prev_frame_end, prev_scene_fps, prev_scene_fps_base
    global last_camera_inventory_signature
    
    # Reset all state variables to prevent stale references.
    # _handler_lock is a threading.Lock() — release it only if currently held
    # so that subsequent handler invocations can acquire it normally.
    try:
        _handler_lock.release()
    except RuntimeError:
        pass  # Already released — that is fine
    timeline_update_locked = False
    last_animation_state = None
    prev_frame_start = None
    prev_frame_end = None
    prev_scene_fps = None
    prev_scene_fps_base = None
    last_camera_inventory_signature = None
    _clear_command_mailbox()

    if bpy.app.timers.is_registered(_dispatch_udp_commands_on_main_thread):
        bpy.app.timers.unregister(_dispatch_udp_commands_on_main_thread)
    if bpy.app.timers.is_registered(_start_server_runtime_on_main_thread):
        bpy.app.timers.unregister(_start_server_runtime_on_main_thread)
    
    # Remove timeline frame change handler
    if timeline_frame_change_handler in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(timeline_frame_change_handler)
    
    # Remove timeline update handler
    if timeline_update_handler in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(timeline_update_handler)
    
    # Remove animation state handler timer
    if bpy.app.timers.is_registered(animation_state_handler):
        bpy.app.timers.unregister(animation_state_handler)
    
    # Remove load_post handler
    if send_timeline_data_on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(send_timeline_data_on_load)

    if stop_server_before_blend_load in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(stop_server_before_blend_load)

    exit_pre_handlers = getattr(bpy.app.handlers, "exit_pre", None)
    if (
        exit_pre_handlers is not None
        and stop_server_before_blender_exit in exit_pre_handlers
    ):
        exit_pre_handlers.remove(stop_server_before_blender_exit)
