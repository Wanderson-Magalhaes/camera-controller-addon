###############################################################################
# Camera Controller - Utils Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import bpy
from contextlib import contextmanager
import socket
import math
import time
import json

# Import centralized module access
from .module_access import get_main_module

def debug_print(*args, **kwargs):
    """Print debug messages only if debug mode is enabled."""
    try:
        if bpy.context.scene.debug_mode:
            print(*args, **kwargs)
    except (AttributeError, RuntimeError):
        pass

def encode_udp_json(message_type, data=None):
    payload = {"type": str(message_type).strip().lower()}
    if data is not None:
        payload["data"] = data
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

def try_parse_udp_json(text):
    if not isinstance(text, str):
        return None
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict) and "type" in obj:
            return obj
    except Exception:
        return None
    return None

def send_udp_json(udp_socket, addr, message_type, data=None):
    if not udp_socket or not addr:
        return
    try:
        payload = encode_udp_json(message_type, data)
        try:
            session = getattr(get_main_module(), "control_session", None)
        except Exception:
            session = None
        if session is not None:
            payload = session.wrap(addr, payload)  # sealed for the secure phone
        udp_socket.sendto(payload, addr)
    except Exception as e:
        debug_print(f"Error sending UDP JSON message {message_type}: {e}")

def send_udp_json_to_client(message_type, data=None):
    try:
        main = get_main_module()
        if main and main.udp_socket and main.last_client_addr and main.server_running:
            send_udp_json(main.udp_socket, main.last_client_addr, message_type, data)
    except Exception as e:
        debug_print(f"Error sending UDP JSON message to client {message_type}: {e}")

def get_scene_fps_value(scene):
    try:
        fps = float(scene.render.fps)
        fps_base = float(scene.render.fps_base) if float(scene.render.fps_base) != 0.0 else 1.0
        return fps / fps_base
    except Exception:
        return None

def fps_value_to_render_settings(value):
    v = float(value)

    if abs(v - 23.98) < 0.02 or abs(v - 23.976) < 0.02:
        return 24000, 1001.0
    if abs(v - 29.97) < 0.02:
        return 30000, 1001.0
    if abs(v - 59.94) < 0.02:
        return 60000, 1001.0

    if abs(v - round(v)) < 1e-6:
        return int(round(v)), 1.0

    scale = 1000
    scaled = int(round(v * scale))
    g = math.gcd(abs(scaled), scale) if scaled != 0 else scale
    fps_int = int(scaled // g)
    fps_base = float(scale // g)
    return fps_int, fps_base

def apply_scene_fps(scene, value):
    fps_int, fps_base = fps_value_to_render_settings(value)
    scene.render.fps = int(max(1, fps_int))
    scene.render.fps_base = float(max(1e-6, fps_base))
    return fps_int, fps_base

def get_local_ip():
    """Get the local IP address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def is_port_available(port):
    """Check if the specified port is available."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(('', port))
            return True
    except OSError:
        return False

def smooth_exponential_curve(x, min_val=0.01, max_val=10.0):
    """
    Smooth exponential curve that starts very slow and gradually accelerates.
    This creates a natural feeling progression.
    """
    # Normalize input to 0-1
    normalized = (x - min_val) / (max_val - min_val)
    
    # Apply smooth exponential curve
    # Starts very slow, accelerates gradually, then faster towards the end
    if normalized <= 0.3:  # First 30% - very gentle
        curve_factor = normalized * normalized * 0.5
    elif normalized <= 0.7:  # Middle 40% - moderate acceleration
        base = 0.3 * 0.3 * 0.5  # Value at 0.3
        progress = (normalized - 0.3) / 0.4
        curve_factor = base + progress * progress * 1.5
    else:  # Final 30% - faster acceleration
        base = 0.3 * 0.3 * 0.5 + 1.5  # Previous sections
        progress = (normalized - 0.7) / 0.3
        curve_factor = base + progress * 3.0
    
    return curve_factor

def parse_walk_command(val):
    """Parse walk command from mobile device"""
    try:
        if val.upper().startswith("WALK:"):
            val = val[len("WALK:"):]
        trimmed = val.strip("[]")
        parts = trimmed.split(",")
        if len(parts) == 3:
            dx = float(parts[0].strip())
            dy = float(parts[1].strip())
            acc = float(parts[2].strip())
            debug_print(f"DEBUG: Walk command received (numeric): dx={dx}, dy={dy}, acc={acc}")
            return (dx, dy, acc)
        elif len(parts) == 2:
            dir_str = parts[0].strip().upper()
            acc = float(parts[1].strip())
            if dir_str == "CENTER":
                dx, dy = 0.0, 0.0
            else:
                mapping = {"W": (0.0, 1.0), "A": (-1.0, 0.0), "S": (0.0, -1.0), "D": (1.0, 0.0)}
                dx, dy = 0.0, 0.0
                tokens = dir_str.split("+")
                for token in tokens:
                    if token in mapping:
                        mx, my = mapping[token]
                        dx += mx
                        dy += my
            debug_print(f"DEBUG: Walk command received (direction): dx={dx}, dy={dy}, acc={acc}")
            return (dx, dy, acc)
        else:
            raise ValueError("Invalid format for walk command")
    except Exception as e:
        debug_print("Walk command parsing error:", e)
        debug_print(f"DEBUG: Walk command received (invalid): {val}")
        return (0.0, 0.0, 0.0)

def schedule_frame_update():
    """Schedule a frame update using the global timer system"""
    main = get_main_module()
    if main is None:
        return
    if not main.updating_frame:
        main.updating_frame = True
        bpy.app.timers.register(frame_update_timer, first_interval=0.2)

def frame_update_timer():
    """Timer function to update the current frame"""
    main = get_main_module()
    if main is None:
        return None
    if main.pending_frame is not None:
        # CRITICAL: Validate context before accessing it
        try:
            if not bpy.context or not bpy.context.screen or not bpy.context.scene:
                debug_print("Invalid context in frame_update_timer, skipping frame update")
                main.pending_frame = None
                main.updating_frame = False
                return None
                
            is_playing = bpy.context.screen.is_animation_playing
            if not is_playing:
                bpy.context.scene.frame_set(main.pending_frame)
                debug_print("Frame updated to:", main.pending_frame)
        except Exception as e:
            debug_print("Error updating frame:", e)
        main.pending_frame = None
    main.updating_frame = False
    # Return None so that the timer doesn't repeat automatically.
    return None

@contextmanager
def safe_temp_override(**members):
    """``temp_override`` for running operators, safe next to the streaming threads."""
    from .quiet_threads import quiet
    with quiet(), bpy.context.temp_override(**members):
        yield


def push_undo(message: str = "Remote change"):
    """
    Push the current state to Blender's undo stack, always using a valid
    UI context so the operation is actually recorded.
    """
    try:
        # Enhanced context validation to avoid crashes
        if not bpy.context or not bpy.context.window or not bpy.context.window.screen:
            debug_print("Invalid context in push_undo, skipping undo push")
            return
            
        # Prefer a 3D‑View, Graph Editor, etc.
        for area in bpy.context.window.screen.areas:
            if area.type in {'VIEW_3D', 'DOPESHEET_EDITOR', 'GRAPH_EDITOR',
                             'TIMELINE'}:
                region = next((r for r in area.regions if r.type == 'WINDOW'),
                              area.regions[-1])
                with safe_temp_override(window=bpy.context.window,
                                               area=area,
                                               region=region):
                    if bpy.ops.ed.undo_push.poll():
                        bpy.ops.ed.undo_push(message=message)
                        debug_print(f"Undo pushed: {message}")
                return   # done
    except Exception as e:
        debug_print(f"Error in push_undo: {e}")
        return
    # Fallback (very rare)
    try:
        if bpy.ops.ed.undo_push.poll():
            bpy.ops.ed.undo_push(message=message)
            debug_print(f"Undo pushed (fallback): {message}")
    except RuntimeError:
        debug_print("WARNING: could not push undo – no valid context.")

def invoke_with_ui_context(op_callable, **kwargs):
    """
    Ensure `op_callable(**kwargs)` runs with a proper area / region so
    Blender can register the undo step. Uses safe context validation.
    """
    def _do():
        try:
            # Validate context before proceeding
            if not bpy.context or not bpy.context.window or not bpy.context.window.screen:
                debug_print("Invalid context for UI operation")
                return None
                
            for area in bpy.context.window.screen.areas:
                if area.type in {'VIEW_3D', 'DOPESHEET_EDITOR',
                                 'GRAPH_EDITOR', 'TIMELINE'}:
                    region = next((r for r in area.regions if r.type == 'WINDOW'),
                                  area.regions[-1])
                    
                    # Create safe context override
                    with safe_temp_override(window=bpy.context.window,
                                                   area=area,
                                                   region=region):
                        try:
                            if op_callable.poll():           # operator poll
                                op_callable(**kwargs)
                        except Exception as e:
                            debug_print(f"Error in UI context operation: {e}")
                    break
        except Exception as e:
            debug_print(f"Error setting up UI context: {e}")
        return None
    bpy.app.timers.register(_do, first_interval=0)

def toggle_camera_view():
    """Toggle between camera and user perspective views."""
    try:
        area_3d = None
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                area_3d = area
                break
        if area_3d:
            if area_3d.spaces[0].region_3d.view_perspective == 'CAMERA':
                area_3d.spaces[0].region_3d.view_perspective = 'PERSP'
                debug_print("Switched to User perspective view")
            else:
                area_3d.spaces[0].region_3d.view_perspective = 'CAMERA'
                debug_print("Switched to Camera view")
        else:
            debug_print("No 3D View area found")
    except Exception as e:
        debug_print(f"Error toggling camera view: {e}")
    return None

def update_acceleration_factor(self, context):
    """Called when the acceleration factor is updated, sending the new value to the client."""
    main = get_main_module()
    if main is None:
        return None
    last_client_addr = main.last_client_addr
    udp_socket = main.udp_socket
    if last_client_addr and udp_socket:
        try:
            acceleration_factor = context.scene.acceleration_factor
            send_udp_json(udp_socket, last_client_addr, "acceleration_factor", {"factor": acceleration_factor})
            debug_print(f"Sent updated acceleration factor {acceleration_factor} to client")
        except Exception as e:
            debug_print(f"Error sending acceleration factor update: {e}")
    return None

def update_world_tracking_scale(self, context):
    main = get_main_module()
    if main is None:
        return None
    last_client_addr = main.last_client_addr
    udp_socket = main.udp_socket
    is_from_udp = hasattr(main, 'updating_from_udp') and main.updating_from_udp
    if last_client_addr and udp_socket:
        try:
            factor = float(getattr(context.scene, "world_tracking_scale", 1.0))
            if not is_from_udp:
                send_udp_json(udp_socket, last_client_addr, "world_tracking_scale", {"scale": factor})
                debug_print(f"Sent updated world tracking scale {factor} to client")
        except Exception as e:
            debug_print(f"Error sending world tracking scale update: {e}")
    return None


def update_record_channels(self, context):
    """Synchronize the independently selectable recording-channel properties."""
    main = get_main_module()
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if main is None or scene is None:
        return None

    is_from_udp = bool(getattr(main, "updating_from_udp", False))
    if not is_from_udp:
        send_udp_json_to_client(
            "record_channels",
            {
                "location": bool(getattr(scene, "record_location_enabled", True)),
                "rotation": bool(getattr(scene, "record_rotation_enabled", True)),
            },
        )
    return None

def on_lock_height_update(self, context):
    """When activated, capture the current camera height, if needed."""
    main = get_main_module()
    if main is None:
        return
    udp_socket = main.udp_socket
    last_client_addr = main.last_client_addr
    
    if context.scene.lock_height:
        camera = context.scene.camera
        if camera:
            context.scene.locked_height = camera.location.z

    # Send UDP command to client based on the current state.
    if udp_socket and last_client_addr:
        send_udp_json(udp_socket, last_client_addr, "lock_height", {"enabled": bool(context.scene.lock_height)})
        debug_print("Sent lock_height state to client")

def on_lock_horizon_update(self, context):
    """When activated, align the current camera roll to the scene horizon."""
    main = get_main_module()
    if main is None:
        return

    if context.scene.lock_horizon:
        try:
            from .camera_controller import apply_horizon_lock_to_camera
            camera = context.scene.camera
            if camera:
                apply_horizon_lock_to_camera(camera, context.scene)
        except Exception as e:
            debug_print("Error applying horizon lock:", e)

    udp_socket = main.udp_socket
    last_client_addr = main.last_client_addr
    if udp_socket and last_client_addr:
        send_udp_json(udp_socket, last_client_addr, "lock_horizon", {"enabled": bool(context.scene.lock_horizon)})
        debug_print("Sent lock_horizon state to client")

def update_locked_height(self, context):
    """Update the locked height and send it to the client."""
    main = get_main_module()
    if main is None:
        return
    udp_socket = main.udp_socket
    last_client_addr = main.last_client_addr
    
    scene = context.scene
    camera = scene.camera
    if scene.lock_height and camera:
        current_loc = camera.location.copy()
        current_loc.z = scene.locked_height
        camera.location = current_loc
    # Check if there is an active UDP connection with any client and lock_height is active
    if udp_socket and last_client_addr and scene.lock_height:
        try:
            send_udp_json(udp_socket, last_client_addr, "locked_height", {"height": scene.locked_height})
            debug_print("Locked height updated and sent")
        except Exception as e:
            debug_print("Error sending locked height update:", e)

def update_zoom_factor(self, context):
    """Called when the zoom factor is updated, applying it to the camera and sending to client."""
    from . import camera_controller
    if camera_controller.updating_from_camera:
        return None
    main = get_main_module()
    if main is None:
        return None
    last_client_addr = main.last_client_addr
    udp_socket = main.udp_socket
    
    # Check if this update is coming from UDP to prevent feedback loop
    is_from_udp = hasattr(main, 'updating_from_udp') and main.updating_from_udp
    
    try:
        zoom_factor = context.scene.zoom_factor
        
        # Apply zoom to camera immediately (always do this)
        scene = context.scene
        camera = scene.camera
        if camera:
            from .camera_controller import apply_zoom_to_camera
            success = apply_zoom_to_camera(camera, zoom_factor)
            if success:
                debug_print(f"Applied zoom factor {zoom_factor} to camera")
            else:
                debug_print(f"Failed to apply zoom factor {zoom_factor} to camera")
        
        # Send to client if connected (only for non-UDP updates to prevent feedback loop)
        if not is_from_udp and last_client_addr and udp_socket:
            try:
                send_udp_json(udp_socket, last_client_addr, "zoom_factor", {"factor": zoom_factor})
                debug_print(f"Sent updated zoom factor {zoom_factor} to client")
            except Exception as e:
                debug_print(f"Error sending zoom factor update: {e}")
    except Exception as e:
        debug_print(f"Error in update_zoom_factor: {e}")
    
    return None

def update_huds_enabled(self, context):
    """Called when huds_enabled is updated, sending the new value to the client."""
    main = get_main_module()
    if main is None:
        return None
    last_client_addr = main.last_client_addr
    udp_socket = main.udp_socket
    is_from_udp = hasattr(main, 'updating_from_udp') and main.updating_from_udp
    if last_client_addr and udp_socket and not is_from_udp:
        try:
            enabled = bool(context.scene.huds_enabled)
            send_udp_json(udp_socket, last_client_addr, "huds_enabled", {"enabled": enabled})
            debug_print(f"Sent updated huds_enabled {enabled} to client")
        except Exception as e:
            debug_print(f"Error sending huds_enabled update: {e}")
    return None

def update_camera_leveler_visible(self, context):
    """Called when camera_leveler_visible is updated, sending the new value to the client."""
    main = get_main_module()
    if main is None:
        return None
    last_client_addr = main.last_client_addr
    udp_socket = main.udp_socket
    is_from_udp = hasattr(main, 'updating_from_udp') and main.updating_from_udp
    if last_client_addr and udp_socket and not is_from_udp:
        try:
            visible = bool(context.scene.camera_leveler_visible)
            send_udp_json(udp_socket, last_client_addr, "camera_leveler_visible", {"visible": visible})
            debug_print(f"Sent updated camera_leveler_visible {visible} to client")
        except Exception as e:
            debug_print(f"Error sending camera_leveler_visible update: {e}")
    return None

def update_grid_lines_visible(self, context):
    """Called when grid_lines_visible is updated, sending the new value to the client."""
    main = get_main_module()
    if main is None:
        return None
    last_client_addr = main.last_client_addr
    udp_socket = main.udp_socket
    is_from_udp = hasattr(main, 'updating_from_udp') and main.updating_from_udp
    if last_client_addr and udp_socket and not is_from_udp:
        try:
            visible = bool(context.scene.grid_lines_visible)
            send_udp_json(udp_socket, last_client_addr, "grid_lines_visible", {"visible": visible})
            debug_print(f"Sent updated grid_lines_visible {visible} to client")
        except Exception as e:
            debug_print(f"Error sending grid_lines_visible update: {e}")
    return None

def sync_zoom_factor_from_camera(self, context):
    """Called when camera lens_unit changes, syncs zoom factor with current camera state."""
    try:
        scene = context.scene
        camera = scene.camera
        if camera:
            from .camera_controller import convert_camera_value_to_zoom_factor
            current_zoom = convert_camera_value_to_zoom_factor(camera)
            scene.zoom_factor = current_zoom
            debug_print(f"Synced zoom factor from camera lens change: {current_zoom}")
    except Exception as e:
        debug_print(f"Error syncing zoom factor from camera: {e}")
    
    return None

def get_dependency_progress():
    """Get current dependency installation progress"""
    try:
        main = get_main_module()
        if main is None:
            raise AttributeError("Main module unavailable")
        return {
            'running': main.dependency_check_running,
            'complete': main.dependency_check_complete,
            'progress': main.dependency_installation_progress,
            'total': main.dependency_installation_total,
            'current_module': main.dependency_installation_current_module,
            'status': main.dependency_installation_status
        }
    except (AttributeError, ImportError):
        return {
            'running': False,
            'complete': True,
            'progress': 0,
            'total': 0,
            'current_module': '',
            'status': {}
        }

def update_dependency_progress_ui():
    """Update the UI with current dependency installation progress"""
    try:
        if not bpy.context.scene:
            return
            
        progress_info = get_dependency_progress()
        
        # Update the progress property
        percentage = (progress_info['progress'] / progress_info['total'] * 100) if progress_info['total'] > 0 else 0
        bpy.context.scene.dependency_installation_progress = percentage
        
        # Force UI refresh for all VIEW_3D areas
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
                
        # If installation is still running, schedule another update
        if progress_info['running'] and not progress_info['complete']:
            bpy.app.timers.register(update_dependency_progress_ui, first_interval=0.3, persistent=True)
        else:
            # Installation completed - ensure we show 100% and do a final refresh
            if progress_info['complete']:
                bpy.context.scene.dependency_installation_progress = 100.0
                # Do a few more refreshes to ensure the UI is properly updated
                for i in range(3):
                    bpy.app.timers.register(lambda: force_ui_refresh(), first_interval=0.1 * (i + 1))
            
    except Exception as e:
        debug_print(f"Error updating dependency progress UI: {e}")

def force_ui_refresh():
    """Force a UI refresh"""
    try:
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
    except Exception as e:
        debug_print(f"Error forcing UI refresh: {e}")

def start_dependency_progress_ui_updates():
    """Start continuous UI updates for dependency installation progress"""
    try:
        if not bpy.app.timers.is_registered(update_dependency_progress_ui):
            bpy.app.timers.register(update_dependency_progress_ui, first_interval=0.1, persistent=True)
    except Exception as e:
        debug_print(f"Error starting dependency progress UI updates: {e}")
