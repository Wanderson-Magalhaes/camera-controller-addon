###############################################################################
# Camera Controller - Operators Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import bpy
import webbrowser
from .utils import debug_print, is_port_available, push_undo
from . import playback_audio

# Import viewport capture functions for camera streaming
try:
    from .blender_viewport_capture import is_camera_view, validate_camera_streaming_requirements
    VIEWPORT_CAPTURE_AVAILABLE = True
except ImportError:
    VIEWPORT_CAPTURE_AVAILABLE = False
from .server import start_server, stop_server_and_cleanup, is_server_running
from .camera_controller import (
    reset_camera_rotation, reset_camera_position, save_rotation_baseline, save_position_baseline,
    delete_camera_keyframes, insert_location_keyframe_at, delete_location_keyframe_at, 
    insert_zoom_keyframe_at, delete_zoom_keyframe_at,
    custom_playback_handler
)
from .qr_code_generator import (
    is_first_time_user, mark_help_as_shown, clean_old_help_flags,
    generate_qr_code, install_qrcode_async, qrcode_installing, qrcode_install_complete,
    trigger_qr_code_generation
)
from .streaming_manager import (
    start_streaming, stop_streaming, is_streaming_running, 
    open_streaming_browser, diagnose_dependencies,
    get_streaming_status,
    reload_streaming_modules
)
from . import streaming_manager
from . import object_control_mode
from . import update_manager

# Import centralized module access
from .module_access import get_main_module

# Operator that starts the UDP server
class BCC_OT_udp_server_start(bpy.types.Operator):
    bl_idname = "bcc.udp_server_start"
    bl_label = "Start UDP Server"
    bl_description = "Start the UDP server"

    def execute(self, context):
        global qr_code_generation_attempts

        server_port = context.scene.udp_port
        if object_control_mode.is_object_mode(context.scene):
            object_control_mode.ensure_controlled_object(context.scene, context)
        if object_control_mode.is_object_mode(context.scene) and not object_control_mode.can_start_object_mode(context.scene, context):
            self.report({'ERROR'}, "Select a controlled object before starting Object mode")
            return {'CANCELLED'}
        
        # First check if server is already running
        if is_server_running():
            self.report({'WARNING'}, "Server is already running!")
            return {'CANCELLED'}
        
        # Check if port is available
        if not is_port_available(server_port):
            self.report({'ERROR'}, 
                f"Port {server_port} is already in use! This usually means:\n"
                "1. Camera Controller is already running in another Blender instance\n"
                "2. Another application is using this port\n\n"
                "Please check if:\n"
                "- You have another Blender instance running with Camera Controller\n"
                "- Close any other instances of Blender using this addon\n"
                "- Restart Blender if the problem persists"
            )
            return {'CANCELLED'}
        
        # The phone connection is always encrypted: without OpenSSL the server cannot start
        from . import video_crypto
        crypto_ready, crypto_error = video_crypto.available()
        if not crypto_ready:
            self.report({'ERROR'}, f"Cannot start the server, encryption is unavailable: {crypto_error}")
            return {'CANCELLED'}

        # Check if this is the first time and show help modal
        if is_first_time_user():
            # Clean old help flags first
            clean_old_help_flags()
            # Show help modal
            bpy.ops.bcc.show_help('INVOKE_DEFAULT')
            # Mark as shown
            mark_help_as_shown()

        camera = bpy.context.scene.camera
        if camera:
            bpy.app.timers.register(save_rotation_baseline, first_interval=0)
            bpy.app.timers.register(save_position_baseline, first_interval=0)

        start_server(server_port)
        self.report({"INFO"}, f"Server started on port {server_port}")
        
        # Reset QR code generation attempts
        qr_code_generation_attempts = 0
        
        # Handle QR code generation
        try:
            # Try direct import first
            import qrcode as qrcode_module
            debug_print("QR code module already available")
            bpy.app.timers.register(generate_qr_code, first_interval=0.5)
            self.report({"INFO"}, "QR code generation scheduled")
        except ImportError:
            # If import fails, check installation status
            if qrcode_installing:
                # Installation in progress, schedule QR generation for later
                self.report({"INFO"}, "QR code module is being installed. QR code will be generated shortly.")
                bpy.app.timers.register(generate_qr_code, first_interval=3.0)
            elif qrcode_install_complete:
                # Installation completed but module still not loaded properly
                self.report({"WARNING"}, "QR code module installation completed but module not loaded. Trying again...")
                bpy.app.timers.register(generate_qr_code, first_interval=1.0)
            else:
                # Start installation and schedule QR generation
                self.report({"INFO"}, "QR code module not found. Starting installation...")
                install_qrcode_async()
                bpy.app.timers.register(generate_qr_code, first_interval=5.0)
        
        return {"FINISHED"}

# Operator to stop the UDP server
class BCC_OT_udp_server_stop(bpy.types.Operator):
    bl_idname = "bcc.udp_server_stop"
    bl_label = "Stop UDP Server"
    bl_description = "Stop the UDP server"

    def execute(self, context):
        if not is_server_running():
            self.report({"WARNING"}, "Server is not running")
            return {"CANCELLED"}
        
        try:
            cleanup_result = stop_server_and_cleanup()
            if cleanup_result:
                self.report({"INFO"}, "All servers stopped and properties reset")
            else:
                self.report({"WARNING"}, "UDP Server stopped, streaming cleanup had issues")
        except ImportError as e:
            from .utils import debug_print
            debug_print(f"Could not import cleanup function: {e}")
            self.report({"INFO"}, "UDP Server stopped (streaming cleanup not available)")
        except Exception as e:
            from .utils import debug_print
            debug_print(f"Error during server cleanup: {e}")
            self.report({"WARNING"}, f"UDP Server stopped, cleanup error: {str(e)}")
        
        return {"FINISHED"}

# Operator to reset camera rotation to baseline
class BCC_OT_reset_camera(bpy.types.Operator):
    bl_idname = "bcc.reset_camera"
    bl_label = "Reset Rotation Baseline"

    def execute(self, context):
        bpy.app.timers.register(reset_camera_rotation, first_interval=0)
        self.report({"INFO"}, "Camera rotation reset to baseline")
        return {"FINISHED"}

# Operator to reset camera position to baseline
class BCC_OT_reset_position(bpy.types.Operator):
    bl_idname = "bcc.reset_position"
    bl_label = "Reset Position Baseline"

    def execute(self, context):
        bpy.app.timers.register(reset_camera_position, first_interval=0)
        self.report({"INFO"}, "Camera position reset to baseline")
        return {"FINISHED"}


class BCC_OT_set_control_mode(bpy.types.Operator):
    bl_idname = "bcc.set_control_mode"
    bl_label = "Set Control Mode"
    bl_description = "Choose what the mobile client controls before the server starts"

    mode: bpy.props.EnumProperty(
        name="Mode",
        items=[
            ('CAMERA', "Camera", "Control the active camera"),
            ('OBJECT', "Object", "Control a selected object"),
        ],
        default='CAMERA'
    )

    def execute(self, context):
        if is_server_running():
            self.report({'WARNING'}, "Stop the server before changing the control mode")
            return {'CANCELLED'}
        context.scene.bcc_control_mode = self.mode
        object_control_mode.reset_runtime_state()
        self.report({'INFO'}, f"Control mode set to {self.mode.title()}")
        return {'FINISHED'}


class BCC_OT_reset_active_rotation(bpy.types.Operator):
    bl_idname = "bcc.reset_active_rotation"
    bl_label = "Reset Active Rotation"

    def execute(self, context):
        if object_control_mode.is_object_mode(context.scene):
            bpy.app.timers.register(object_control_mode.reset_object_rotation, first_interval=0)
            self.report({"INFO"}, "Object rotation reset to baseline")
        else:
            bpy.app.timers.register(reset_camera_rotation, first_interval=0)
            self.report({"INFO"}, "Camera rotation reset to baseline")
        return {'FINISHED'}


class BCC_OT_reset_active_position(bpy.types.Operator):
    bl_idname = "bcc.reset_active_position"
    bl_label = "Reset Active Position"

    def execute(self, context):
        if object_control_mode.is_object_mode(context.scene):
            bpy.app.timers.register(object_control_mode.reset_object_position, first_interval=0)
            self.report({"INFO"}, "Object position reset to baseline")
        else:
            bpy.app.timers.register(reset_camera_position, first_interval=0)
            self.report({"INFO"}, "Camera position reset to baseline")
        return {'FINISHED'}


class BCC_OT_reset_object_steering(bpy.types.Operator):
    bl_idname = "bcc.reset_object_steering"
    bl_label = "Reset Object Steering"
    bl_description = "Center the Object mode steering angle"

    def execute(self, context):
        object_control_mode.reset_object_steering()
        self.report({"INFO"}, "Object steering reset")
        return {'FINISHED'}


class BCC_OT_update_object_dynamic_axes(bpy.types.Operator):
    bl_idname = "bcc.update_object_dynamic_axes"
    bl_label = "Refresh Object Axes"
    bl_description = "Refresh the Object mode dynamic axes cache from the selected reference camera"

    def execute(self, context):
        object_control_mode.capture_dynamic_view_axes()
        self.report({"INFO"}, "Object reference axes refreshed")
        return {'FINISHED'}

# Operator to reset camera zoom to baseline
class BCC_OT_reset_zoom(bpy.types.Operator):
    bl_idname = "bcc.reset_zoom"
    bl_label = "Reset Zoom"
    bl_description = "Reverts the camera to the focal length captured when the client connected or the active camera changed"

    def execute(self, context):
        from .camera_controller import reset_zoom_to_session_baseline
        from .utils import send_udp_json_to_client
        
        def reset_and_sync():
            reset_zoom_to_session_baseline()
            # Re-center the mobile client's slider
            send_udp_json_to_client("zoom_factor", {"factor": 0.0})
            return None
            
        bpy.app.timers.register(reset_and_sync, first_interval=0)
        self.report({"INFO"}, "Camera zoom reset to session baseline")
        return {"FINISHED"}

# Timeline operators
class BCC_OT_timeline_start(bpy.types.Operator):
    bl_idname = "bcc.timeline_start"
    bl_label = "Timeline Start"

    def execute(self, context):
        bpy.ops.screen.frame_jump(end=False)
        self.report({'INFO'}, "Timeline jumped to start (first frame)")
        return {'FINISHED'}

class BCC_OT_timeline_backward_keyframe(bpy.types.Operator):
    bl_idname = "bcc.timeline_backward_keyframe"
    bl_label = "Timeline Backward Keyframe"

    def execute(self, context):
        bpy.ops.screen.keyframe_jump(next=False)
        self.report({'INFO'}, "Moved to previous keyframe")
        return {'FINISHED'}

class BCC_OT_timeline_reverse_play(bpy.types.Operator):
    bl_idname = "bcc.timeline_reverse_play"
    bl_label = "Timeline Reverse Play"

    def execute(self, context):
        bpy.ops.screen.animation_play(reverse=True)
        self.report({'INFO'}, "Reverse play command executed")
        return {'FINISHED'}

class BCC_OT_timeline_pause(bpy.types.Operator):
    bl_idname = "bcc.timeline_pause"
    bl_label = "Timeline Pause"

    def execute(self, context):
        bpy.ops.screen.animation_cancel(restore_frame=False)
        self.report({'INFO'}, "Animation paused")
        return {'FINISHED'}

class BCC_OT_timeline_play(bpy.types.Operator):
    bl_idname = "bcc.timeline_play"
    bl_label = "Timeline Play"

    def execute(self, context):
        bpy.ops.screen.animation_play()
        self.report({'INFO'}, "Animation playing")
        return {'FINISHED'}

class BCC_OT_timeline_forward_keyframe(bpy.types.Operator):
    bl_idname = "bcc.timeline_forward_keyframe"
    bl_label = "Timeline Forward Keyframe"

    def execute(self, context):
        bpy.ops.screen.keyframe_jump(next=True)
        self.report({'INFO'}, "Moved to next keyframe")
        return {'FINISHED'}

class BCC_OT_timeline_forward(bpy.types.Operator):
    bl_idname = "bcc.timeline_forward"
    bl_label = "Timeline Forward"

    def execute(self, context):
        bpy.ops.screen.frame_jump(end=True)
        self.report({'INFO'}, "Timeline jumped to end (last frame)")
        return {'FINISHED'}

# Keyframe management operators
class BCC_OT_delete_keyframes_left(bpy.types.Operator):
    """Delete location/rotation/zoom keyframes to the left of the timeline cursor for the active camera"""
    bl_idname = "bcc.delete_keyframes_left"
    bl_label = "Delete Keyframes Left"
    bl_options = {'UNDO'}

    mode: bpy.props.EnumProperty(
        name="Delete Mode",
        description="Which keyframes to delete",
        items=[
            ('rotation', "Rotation", "Delete only rotation keyframes"),
            ('location', "Location", "Delete only location keyframes"),
            ('zoom', "Zoom", "Delete only zoom keyframes"),
            ('all', "All", "Delete all location, rotation, and zoom keyframes"),
        ],
        default='all'
    )

    def execute(self, context):
        if object_control_mode.is_object_mode(context.scene):
            result = object_control_mode.delete_object_keyframes_left(self.mode)
            if result == {'CANCELLED'}:
                self.report({'WARNING'}, "No controlled object or no keyframes found")
            return result
        scene = context.scene
        camera = scene.camera

        push_undo(f"Delete Keyframes Left ({self.mode})")

        if not camera:
            self.report({'WARNING'}, "No active camera found")
            return {'CANCELLED'}

        # Get fcurves with Blender 4.4+ compatibility
        from .camera_controller import get_action_fcurves
        
        animation_data = camera.animation_data
        action = animation_data.action if animation_data else None
        slot = animation_data.action_slot if animation_data and hasattr(animation_data, 'action_slot') else None
        fcurve_data = get_action_fcurves(action, slot) if action else []
        camera_data_animation = camera.data.animation_data
        camera_data_action = camera_data_animation.action if camera_data_animation else None
        if not action and not camera_data_action:
            self.report({'WARNING'}, "No camera keyframes found")
            return {'CANCELLED'}
        frame_current = scene.frame_current

        for fcurve in fcurve_data:
            if self.mode == 'all' and ("location" in fcurve.data_path or "rotation" in fcurve.data_path):
                indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x < frame_current]
                for index in sorted(indices, reverse=True):
                    fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
            elif self.mode == 'rotation' and "rotation" in fcurve.data_path:
                indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x < frame_current]
                for index in sorted(indices, reverse=True):
                    fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
            elif self.mode == 'location' and "location" in fcurve.data_path:
                indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x < frame_current]
                for index in sorted(indices, reverse=True):
                    fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
        
        # Handle zoom keyframes from camera.data (Focal Length)
        if self.mode in ['all', 'zoom'] and camera_data_action:
            camera_data_slot = camera_data_animation.action_slot if hasattr(camera_data_animation, 'action_slot') else None
            camera_data_fcurves = get_action_fcurves(camera_data_action, camera_data_slot)
            
            for fcurve in camera_data_fcurves:
                if "lens" in fcurve.data_path:
                    indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x < frame_current]
                    for index in sorted(indices, reverse=True):
                        fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
                    debug_print(f"Deleted {len(indices)} zoom keyframes to the left")

        scene.frame_set(frame_current)
        if context.window:
            for area in context.window.screen.areas:
                if area.type in {'DOPESHEET_EDITOR', 'GRAPH_EDITOR', 'TIMELINE'}:
                    area.tag_redraw()

        return {'FINISHED'}

class BCC_OT_delete_camera_keyframes(bpy.types.Operator):
    bl_idname = "bcc.delete_camera_keyframes"
    bl_label = "Delete Camera Keyframes"
    bl_description = "Deletes all keyframes for the active camera's rotation and location"
    bl_options = {'UNDO'}

    def execute(self, context):
        if object_control_mode.is_object_mode(context.scene):
            object_control_mode.delete_object_keyframes(mode=self.mode)
            self.report({'INFO'}, "Controlled object keyframes deleted")
            return {'FINISHED'}
        delete_camera_keyframes()
        self.report({'INFO'}, "Camera keyframes deleted")
        return {'FINISHED'}

class BCC_OT_delete_keyframes_right(bpy.types.Operator):
    """Delete all location, rotation, and zoom keyframes to the right of the timeline cursor for the active camera"""
    bl_idname = "bcc.delete_keyframes_right"
    bl_label = "Delete Keyframes Right"
    bl_options = {'UNDO'}

    mode: bpy.props.EnumProperty(
        name="Delete Mode",
        description="Which keyframes to delete",
        items=[
            ('rotation', "Rotation", "Delete only rotation keyframes"),
            ('location', "Location", "Delete only location keyframes"),
            ('zoom', "Zoom", "Delete only zoom keyframes"),
            ('all', "All", "Delete all location, rotation, and zoom keyframes"),
        ],
        default='all'
    )

    def execute(self, context):
        if object_control_mode.is_object_mode(context.scene):
            result = object_control_mode.delete_object_keyframes_right(self.mode)
            if result == {'CANCELLED'}:
                self.report({'WARNING'}, "No controlled object or no keyframes found")
            return result
        scene = context.scene
        camera = scene.camera

        push_undo(f"Delete Keyframes Right ({self.mode})")

        if not camera:
            self.report({'WARNING'}, "No active camera found")
            return {'CANCELLED'}

        # Get fcurves with Blender 4.4+ compatibility
        from .camera_controller import get_action_fcurves
        
        animation_data = camera.animation_data
        action = animation_data.action if animation_data else None
        slot = animation_data.action_slot if animation_data and hasattr(animation_data, 'action_slot') else None
        fcurve_data = get_action_fcurves(action, slot) if action else []
        camera_data_animation = camera.data.animation_data
        camera_data_action = camera_data_animation.action if camera_data_animation else None
        if not action and not camera_data_action:
            self.report({'WARNING'}, "No camera keyframes found")
            return {'CANCELLED'}
        frame_current = scene.frame_current

        for fcurve in fcurve_data:
            if self.mode == 'all' and ("location" in fcurve.data_path or "rotation" in fcurve.data_path):
                indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x > frame_current]
                for index in sorted(indices, reverse=True):
                    fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
            elif self.mode == 'rotation' and "rotation" in fcurve.data_path:
                indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x > frame_current]
                for index in sorted(indices, reverse=True):
                    fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
            elif self.mode == 'location' and "location" in fcurve.data_path:
                indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x > frame_current]
                for index in sorted(indices, reverse=True):
                    fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
        
        # Handle zoom keyframes from camera.data (Focal Length)
        if self.mode in ['all', 'zoom'] and camera_data_action:
            camera_data_slot = camera_data_animation.action_slot if hasattr(camera_data_animation, 'action_slot') else None
            camera_data_fcurves = get_action_fcurves(camera_data_action, camera_data_slot)
            
            for fcurve in camera_data_fcurves:
                if "lens" in fcurve.data_path:
                    indices = [i for i, kp in enumerate(fcurve.keyframe_points) if kp.co.x > frame_current]
                    for index in sorted(indices, reverse=True):
                        fcurve.keyframe_points.remove(fcurve.keyframe_points[index])
                    debug_print(f"Deleted {len(indices)} zoom keyframes to the right")

        # Update the timeline and force redraw of relevant areas
        scene.frame_set(frame_current)
        if context.window:
            for area in context.window.screen.areas:
                if area.type in {'DOPESHEET_EDITOR', 'GRAPH_EDITOR', 'TIMELINE'}:
                    area.tag_redraw()

        return {'FINISHED'}

class BCC_OT_delete_keyframes_modal(bpy.types.Operator):
    bl_idname = "bcc.delete_keyframes_modal"
    bl_label = "Delete Keyframes"
    bl_options = {'REGISTER', 'UNDO'}

    side: bpy.props.EnumProperty(
        name="Side",
        description="Which side to delete",
        items=[
            ('left', "Left", "Delete keyframes to the left"),
            ('right', "Right", "Delete keyframes to the right"),
            ('all', "All", "Delete all keyframes"),
        ],
        default='all'
    )

    mode: bpy.props.EnumProperty(
        name="Delete Mode",
        description="Which keyframes to delete",
        items=[
            ('rotation', "Rotation", "Delete only rotation keyframes"),
            ('location', "Location", "Delete only location keyframes"),
            ('zoom', "Zoom", "Delete only zoom keyframes"),
            ('all', "All", "Delete all location, rotation, and zoom keyframes"),
        ],
        default='all'
    )

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "mode", expand=True)

    def execute(self, context):
        if self.side == 'left':
            bpy.ops.bcc.delete_keyframes_left(mode=self.mode)
        elif self.side == 'right':
            bpy.ops.bcc.delete_keyframes_right(mode=self.mode)
        elif self.side == 'all':
            if object_control_mode.is_object_mode(context.scene):
                object_control_mode.delete_object_keyframes(mode=self.mode)
            else:
                delete_camera_keyframes(mode=self.mode)
        return {'FINISHED'}

class BCC_OT_insert_location_keyframe(bpy.types.Operator):
    bl_idname = "bcc.insert_location_keyframe"
    bl_label = "Insert Location Keyframe"
    bl_options = {'UNDO'}

    frame: bpy.props.IntProperty(
        name="Frame",
        description="Frame to insert keyframe",
        default=-1
    )

    def execute(self, context):
        # Se frame não foi passado, usa o frame atual da cena
        frame = self.frame if self.frame >= 0 else context.scene.frame_current
        if object_control_mode.is_object_mode(context.scene):
            object_control_mode.insert_location_keyframe_at(frame)
            self.report({'INFO'}, f"Inserted object location keyframe at frame {frame}")
        else:
            insert_location_keyframe_at(frame)
            self.report({'INFO'}, f"Inserted location keyframe at frame {frame}")
        return {'FINISHED'}

class BCC_OT_delete_location_keyframe(bpy.types.Operator):
    bl_idname = "bcc.delete_location_keyframe"
    bl_label = "Delete Location Keyframe"
    bl_description = "Delete a location keyframe for the active camera at the specified frame"
    bl_options = {'UNDO'}

    frame: bpy.props.IntProperty(
        name="Frame",
        description="Frame to delete location keyframe",
        default=-1
    )

    def execute(self, context):
        # Se frame não foi passado, usa o frame atual da cena
        frame = self.frame if self.frame >= 0 else context.scene.frame_current
        if object_control_mode.is_object_mode(context.scene):
            object_control_mode.delete_location_keyframe_at(frame)
            self.report({'INFO'}, f"Deleted object location keyframe at frame {frame}")
        else:
            delete_location_keyframe_at(frame)
            self.report({'INFO'}, f"Deleted location keyframe at frame {frame}")
        return {'FINISHED'}

class BCC_OT_delete_zoom_keyframe(bpy.types.Operator):
    bl_idname = "bcc.delete_zoom_keyframe"
    bl_label = "Delete Zoom Keyframe"
    bl_description = "Delete a zoom keyframe for the active camera at the specified frame"
    bl_options = {'UNDO'}

    frame: bpy.props.IntProperty(
        name="Frame",
        description="Frame to delete zoom keyframe",
        default=-1
    )

    def execute(self, context):
        # Se frame não foi passado, usa o frame atual da cena
        frame = self.frame if self.frame >= 0 else context.scene.frame_current
        delete_zoom_keyframe_at(frame)
        self.report({'INFO'}, f"Deleted zoom keyframe at frame {frame}")
        return {'FINISHED'}

class BCC_OT_insert_zoom_keyframe(bpy.types.Operator):
    bl_idname = "bcc.insert_zoom_keyframe"
    bl_label = "Insert Zoom Keyframe"
    bl_description = "Insert a zoom keyframe for the active camera at the specified frame"
    bl_options = {'UNDO'}

    frame: bpy.props.IntProperty(
        name="Frame",
        description="Frame to insert zoom keyframe",
        default=-1
    )

    def execute(self, context):
        # Se frame não foi passado, usa o frame atual da cena
        frame = self.frame if self.frame >= 0 else context.scene.frame_current
        insert_zoom_keyframe_at(frame)
        self.report({'INFO'}, f"Inserted zoom keyframe at frame {frame}")
        return {'FINISHED'}

# Custom playback operators
class BCC_OT_custom_playback_start(bpy.types.Operator):
    bl_idname = "bcc.custom_playback_start"
    bl_label = "Start Custom Playback"
    bl_description = "Start custom frame-by-frame playback to avoid rotation lag"
    bl_options = {'UNDO'}
    
    def execute(self, context):
        main = get_main_module()
        
        # Prevent starting custom playback if recording is active
        if main.recording:
            self.report({'WARNING'}, "Cannot start custom playback while recording.")
            return {'CANCELLED'}
        
        # Stop Blender's animation if it's playing
        if bpy.context.screen.is_animation_playing:
            bpy.ops.screen.animation_cancel(restore_frame=False)
        
        # Start custom playback - use main module variables
        main.custom_playback_active = True
        main.custom_playback_frame = None  # Will be initialized in the handler
        
        # Register the handler if not already registered
        if not bpy.app.timers.is_registered(custom_playback_handler):
            bpy.app.timers.register(custom_playback_handler)
        
        # Force immediate UI refresh to show Stop button
        for area in context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
        
        self.report({'INFO'}, "Custom playback started")
        return {'FINISHED'}

class BCC_OT_custom_playback_stop(bpy.types.Operator):
    bl_idname = "bcc.custom_playback_stop"
    bl_label = "Stop Custom Playback"
    bl_description = "Stop custom playback"
    
    def execute(self, context):
        main = get_main_module()
        
        # Stop custom playback - use main module variables
        main.custom_playback_active = False

        # Unregister the handler
        if bpy.app.timers.is_registered(custom_playback_handler):
            bpy.app.timers.unregister(custom_playback_handler)
        playback_audio.stop()
        
        # Force immediate UI refresh to show Start button
        for area in context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
        
        self.report({'INFO'}, "Custom playback stopped")
        return {'FINISHED'}

class BCC_OT_undo(bpy.types.Operator):
    """Undo last operation"""
    bl_idname = "bcc.undo"
    bl_label = "Undo"
    bl_description = "Undo last operation"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        for area in context.window.screen.areas:
            if area.type in {'VIEW_3D', 'GRAPH_EDITOR',
                             'DOPESHEET_EDITOR', 'TIMELINE'}:
                region = next((r for r in area.regions if r.type == 'WINDOW'),
                              area.regions[-1])
                with context.temp_override(window=context.window,
                                           area=area,
                                           region=region):
                    if bpy.ops.ed.undo.poll():
                        bpy.ops.ed.undo()
                        return {'FINISHED'}
        self.report({'WARNING'}, "Nothing to undo")
        return {'CANCELLED'}

class BCC_OT_show_help(bpy.types.Operator):
    bl_idname = "bcc.show_help"
    bl_label = "Camera Controller Help"
    bl_description = "Show help and usage instructions for Camera Controller"
    bl_options = {'REGISTER'}

    def execute(self, context):
        return {'FINISHED'}

    def invoke(self, context, event):        
        return context.window_manager.invoke_props_dialog(self, width=650)

    def draw(self, context):
        layout = self.layout
        
        # Dynamic title based on first time usage
        box_welcome = layout.box()
        if is_first_time_user():
            box_welcome.label(text="Welcome to Camera Controller!", icon='INFO')
            box_welcome.label(text="THIS IS YOUR FIRST USE, READ ALL INSTRUCTIONS CAREFULLY", icon='FORWARD')
        else:
            box_welcome.label(text="Camera Controller - Help & Instructions", icon='HELP')
        
        layout.separator()
        
        # Create a column with scroll capability by organizing content better
        main_col = layout.column(align=True)
        
        # Error reporting section (collapsible)
        box = main_col.box()
        header_row = box.row()
        header_row.label(text="Problem Reporting", icon='ERROR')
        
        col = box.column(align=True)
        col.scale_y = 0.9  # Make text smaller
        col.label(text="For issues, contact: batchrendercreator@gmail.com")
        col.label(text="Please DO NOT post technical problems in Play Store reviews.")
        col.label(text="Reviews are for opinions, using it to report harms the development of the application.")
        col.label(text="Use the Play Store review to express your opinion about the application.")
        
        main_col.separator()
        
        # Getting Started section
        box = main_col.box()
        header_row = box.row()
        header_row.label(text="1. Network Setup", icon='NETWORK_DRIVE')
        
        col = box.column(align=True)
        col.scale_y = 0.9
        
        # Network subsection
        row = col.row()
        row.label(text="Connection Options:", icon='PREFERENCES')
        
        sub_col = col.column(align=True)
        sub_col.label(text="   - WiFi: use 5GHz or higher connection for best performance")
        sub_col.label(text="   - USB: use USB tethering as a second option if you have problems with Wifi (search YouTube tutorials)")
        sub_col.label(text="   INFO: avoid heavy downloads during use")
        
        main_col.separator()
        
        # Mobile App section
        box = main_col.box()
        header_row = box.row()
        header_row.label(text="2. Mobile App Setup", icon='OUTLINER_OB_CAMERA')
        
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Install the app from Google Play. App and add-on must use the same version to work")
        col.label(text="INFO: the add-on is included in the app (Blender Add-on page)")
        
        main_col.separator()
        
        # Server Setup section
        box = main_col.box()
        header_row = box.row()
        header_row.label(text="3. Server Configuration", icon='WORLD')
        
        col = box.column(align=True)
        col.scale_y = 0.9
        
        # VPN Warning
        row = col.row()
        row.label(text="Important:", icon='ERROR')
        sub_col = col.column(align=True)
        sub_col.label(text="   - Using a VPN can disrupt your local connection, avoid using it while in use")
        sub_col.label(text="   - Default port: 5005 (change if needed)")
        
        col.separator(factor=0.5)
        
        # Connection steps
        row = col.row()
        row.label(text="Connection Steps:", icon='LINKED')
        sub_col = col.column(align=True)
        sub_col.label(text="   1. Click 'Start Server' in Blender")
        sub_col.label(text="   2. Open Camera Controller app (not camera)")
        sub_col.label(text="   3. Scan QR code or enter IP/port manually")
        sub_col.label(text="   4. Click 'Connect' for full controls")
        
        main_col.separator()
        
        # Troubleshooting section (compact)
        box = main_col.box()
        header_row = box.row()
        header_row.label(text="4. Troubleshooting", icon='QUESTION')
        
        col = box.column(align=True)
        col.scale_y = 0.9
        
        row = col.row()
        row.label(text="Connection Issues:", icon='CANCEL')
        sub_col = col.column(align=True)
        sub_col.label(text="   - Check same local network")
        sub_col.label(text="   - Verify firewall settings")
        sub_col.label(text="   - Try different port")
        sub_col.label(text="   - Some routers separate wired/WiFi, check if this is the problem")
        
        main_col.separator()
        
        # Contact info (compact)
        box = main_col.box()
        col = box.column(align=True)
        col.scale_y = 0.8
        col.label(text="Still need help? Email with detailed information:")
        col.label(text="batchrendercreator@gmail.com", icon='WORLD')

class BCC_OT_show_streaming_help(bpy.types.Operator):
    bl_idname = "bcc.show_streaming_help"
    bl_label = "Streaming Setup Help"
    bl_description = "Show step-by-step instructions for setting up camera streaming"
    bl_options = {'REGISTER'}

    help_mode: bpy.props.EnumProperty(
        name="Mode",
        items=[
            ('AUTO', "Auto Crop", "Show the automatic streaming workflow"),
            ('MANUAL', "Manual Settings", "Show the manual streaming workflow"),
        ],
        default='AUTO',
    )

    def execute(self, context):
        return {'FINISHED'}

    def invoke(self, context, event):        
        return context.window_manager.invoke_props_dialog(self, width=700)

    def _draw_auto_help(self, layout):
        box = layout.box()
        header_row = box.row()
        header_row.label(text="Auto Crop Workflow", icon='OUTLINER_DATA_CAMERA')

        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Auto Crop is the main workflow and should be used in most cases.")
        col.label(text="It detects the visible camera frame automatically and updates the crop live.")

        layout.separator()

        box = layout.box()
        box.label(text="1. Start UDP Server", icon='PLUGIN')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Start the main server first so the Android app can connect.")

        layout.separator()

        box = layout.box()
        box.label(text="2. Enter Camera View", icon='VIEW_CAMERA')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Switch the active 3D viewport to Camera View before streaming.")
        col.label(text="If needed, use the panel button 'Enter Camera View'.")

        layout.separator()

        box = layout.box()
        box.label(text="3. Keep Manual Settings Disabled", icon='CHECKBOX_DEHLT')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Leave 'Use Manual Settings' turned off for the automatic workflow.")
        col.label(text="The panel will show 'Detected Display' and 'Auto Crop' when detection is ready.")

        layout.separator()

        box = layout.box()
        box.label(text="4. Start Streaming", icon='PLAY')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Click 'Start Streaming' to start the MJPEG stream.")
        col.label(text="The crop updates automatically if the viewport or window changes.")

        layout.separator()

        box = layout.box()
        box.label(text="5. Open Browser Or Use Android", icon='URL')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Use 'Open Browser' to preview the desktop stream in a browser.")
        col.label(text="The Android client continues to receive the streaming URL normally.")

        layout.separator()

        box = layout.box()
        box.label(text="When To Use Auto Crop", icon='INFO')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Recommended for Windows, Linux and macOS when window geometry is detected correctly.")
        col.label(text="Best choice when you want one-click setup and live crop updates.")

    def _draw_manual_help(self, layout):
        box = layout.box()
        header_row = box.row()
        header_row.label(text="Manual Settings Workflow", icon='TOOL_SETTINGS')

        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Use this mode only when automatic detection is blocked or unavailable.")
        col.label(text="Example: strict Wayland setups or systems that deny accurate window geometry.")

        layout.separator()

        box = layout.box()
        box.label(text="1. Enable Manual Settings", icon='CHECKBOX_HLT')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Turn on 'Use Manual Settings' in the streaming panel.")
        col.label(text="This reveals the manual setup controls.")

        layout.separator()

        box = layout.box()
        box.label(text="2. Select Display", icon='DESKTOP')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Click 'Select Display' and choose the monitor where Blender is visible.")
        col.label(text="After selection, the panel stores the chosen display and crop values.")

        layout.separator()

        box = layout.box()
        box.label(text="3. Launch Manual Crop Server", icon='WORLD')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Adjust 'Config Port' if needed and optionally keep 'Auto Open Browser' enabled.")
        col.label(text="Then click 'Open Manual Crop Server'.")

        layout.separator()

        box = layout.box()
        box.label(text="4. Define The Crop Area", icon='BORDERMOVE')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="In the browser, frame the area you want to capture.")
        col.label(text="You can refresh the screenshot, reopen the page, or stop the config server later.")

        layout.separator()

        box = layout.box()
        box.label(text="5. Start Streaming", icon='PLAY')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Once the crop is correct, click 'Start Streaming' in the add-on panel.")
        col.label(text="The stream uses the manual crop until you disable 'Use Manual Settings'.")

        layout.separator()

        box = layout.box()
        box.label(text="Switching Back To Auto Crop", icon='FILE_REFRESH')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Disable 'Use Manual Settings' to stop the crop server automatically.")
        col.label(text="If streaming is already active, auto crop is restored without stopping the stream.")

    def _draw_common_tips(self, layout):
        layout.separator()

        box = layout.box()
        box.label(text="Tips", icon='INFO')
        col = box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Keep Blender in the foreground while streaming, because screen capture records the desktop area.")
        col.label(text="Smaller crop areas usually improve FPS and reduce latency.")
        col.label(text="Use 5 GHz Wi-Fi or a fast local network for the best mobile preview.")
        col.label(text="If detection fails, the panel status message usually explains why.")

    def draw(self, context):
        layout = self.layout

        box_title = layout.box()
        col_title = box_title.column(align=True)
        col_title.label(text="Camera Streaming Setup Guide", icon='CAMERA_DATA')
        col_title.label(text="Auto Crop is the main workflow. Manual Settings is the backup workflow.", icon='INFO')

        layout.separator()

        mode_row = layout.row(align=True)
        mode_row.prop(self, "help_mode", expand=True)

        main_col = layout.column(align=True)
        if self.help_mode == 'AUTO':
            self._draw_auto_help(main_col)
        else:
            self._draw_manual_help(main_col)

        self._draw_common_tips(main_col)

# Streaming operators
class BCC_OT_streaming_start(bpy.types.Operator):
    bl_idname = "bcc.streaming_start"
    bl_label = "Start Screen Streaming"
    bl_description = "Start screen streaming server"
    
    def _update_config_server_status(self, is_streaming):
        """Update crop configuration server with streaming status"""
        try:
            from .crop_config_server import get_config_server_status
            config_status = get_config_server_status()
            
            if config_status['running']:
                # Send streaming status update to config server
                from .crop_config_server import config_server
                if config_server:
                    config_server.streaming_active = is_streaming
                    debug_print(f"Updated config server streaming status: {is_streaming}")
        except Exception as e:
            debug_print(f"Error updating config server status: {e}")
    
    def execute(self, context):
        if not streaming_manager.STREAMING_AVAILABLE:
            self.report({'ERROR'}, "Streaming not available. Please install required dependencies.")
            return {'CANCELLED'}
        
        if is_streaming_running():
            self.report({'WARNING'}, "Streaming server is already running!")
            return {'CANCELLED'}

        try:
            if start_streaming():
                status = get_streaming_status()
                mode_label = "manual fallback" if getattr(context.scene, 'streaming_use_manual_fallback', False) else "automatic framing"

                # Update config server streaming status
                self._update_config_server_status(True)

                self.report({'INFO'}, f"Streaming started with {mode_label} on {str(status['url']).split('?')[0]}")
                return {'FINISHED'}
            else:
                self.report({'ERROR'}, "Failed to start streaming server")
                return {'CANCELLED'}
        except Exception as e:
            self.report({'ERROR'}, f"Error starting streaming: {str(e)}")
            return {'CANCELLED'}

class BCC_OT_streaming_stop(bpy.types.Operator):
    bl_idname = "bcc.streaming_stop"
    bl_label = "Stop Screen Streaming"
    bl_description = "Stop screen streaming server"
    
    def _update_config_server_status(self, is_streaming):
        """Update crop configuration server with streaming status"""
        try:
            from .crop_config_server import get_config_server_status
            config_status = get_config_server_status()
            
            if config_status['running']:
                # Send streaming status update to config server
                from .crop_config_server import config_server
                if config_server:
                    config_server.streaming_active = is_streaming
                    debug_print(f"Updated config server streaming status: {is_streaming}")
        except Exception as e:
            debug_print(f"Error updating config server status: {e}")
    
    def execute(self, context):
        if not is_streaming_running():
            self.report({'WARNING'}, "Streaming server is not running")
            return {'CANCELLED'}
        
        try:
            if stop_streaming():
                # Update config server streaming status
                self._update_config_server_status(False)
                
                self.report({'INFO'}, "Streaming server stopped")
                return {'FINISHED'}
            else:
                self.report({'ERROR'}, "Failed to stop streaming server")
                return {'CANCELLED'}
        except Exception as e:
            self.report({'ERROR'}, f"Error stopping streaming: {str(e)}")
            return {'CANCELLED'}

class BCC_OT_streaming_open_browser(bpy.types.Operator):
    bl_idname = "bcc.streaming_open_browser"
    bl_label = "Open in Browser"
    bl_description = "Open streaming URL in default browser"
    
    def execute(self, context):
        if not is_streaming_running():
            self.report({'WARNING'}, "Streaming server is not running")
            return {'CANCELLED'}
        
        try:
            if open_streaming_browser():
                self.report({'INFO'}, "Opened streaming URL in browser")
                return {'FINISHED'}
            else:
                self.report({'ERROR'}, "Failed to open browser")
                return {'CANCELLED'}
        except Exception as e:
            self.report({'ERROR'}, f"Error opening browser: {str(e)}")
            return {'CANCELLED'}

class BCC_OT_streaming_copy_link(bpy.types.Operator):
    """Copy the camera view's browser link, with its access token, to watch it on another device."""
    bl_idname = "bcc.streaming_copy_link"
    bl_label = "Copy Link"
    bl_description = (
        "Copy the browser link of the camera view, with its private access token, so another "
        "device on this network can watch it. Only one phone can control Blender at a time"
    )

    def execute(self, context):
        if not is_streaming_running():
            self.report({'WARNING'}, "Streaming server is not running")
            return {'CANCELLED'}
        from .streaming_manager import get_streaming_status
        url = (get_streaming_status() or {}).get("url")
        if not url:
            self.report({'ERROR'}, "No streaming link yet")
            return {'CANCELLED'}
        context.window_manager.clipboard = url
        self.report({'INFO'}, "Link copied: open it in a browser on the other device")
        return {'FINISHED'}


class BCC_OT_streaming_diagnose(bpy.types.Operator):
    bl_idname = "bcc.streaming_diagnose"
    bl_label = "Diagnose Streaming Dependencies"
    bl_description = "Run diagnostic check for streaming dependencies (check console output)"
    
    def execute(self, context):
        result = diagnose_dependencies()
        if result:
            self.report({'INFO'}, "All dependencies available! Check console for details.")
        else:
            self.report({'WARNING'}, "Some dependencies missing. Check console for details.")
        return {'FINISHED'}

class BCC_OT_streaming_reload(bpy.types.Operator):
    bl_idname = "bcc.streaming_reload"
    bl_label = "Reload Streaming Modules"
    bl_description = "Try to reload streaming modules after dependencies are installed"
    
    def execute(self, context):
        try:
            success = reload_streaming_modules()
            if success:
                self.report({'INFO'}, "Streaming modules reloaded successfully! Streaming is now available.")
                return {'FINISHED'}
            else:
                self.report({'WARNING'}, "Failed to reload streaming modules. Some dependencies may still be missing.")
                return {'CANCELLED'}
        except Exception as e:
            self.report({'ERROR'}, f"Error reloading streaming modules: {str(e)}")
            return {'CANCELLED'}

# Streaming dependencies now installed via main addon dependency system

class BCC_OT_enter_camera_view(bpy.types.Operator):
    """Operator to enter camera view mode"""
    bl_idname = "bcc.enter_camera_view"
    bl_label = "Enter Camera View"
    bl_description = "Switch to camera view mode (equivalent to pressing Numpad 0)"

    def execute(self, context):
        # Check if we have a camera
        if not context.scene.camera:
            self.report({'ERROR'}, "No active camera in scene. Please add a camera first.")
            return {'CANCELLED'}
        
        # Check if we're in a 3D viewport
        if context.space_data.type != 'VIEW_3D':
            self.report({'ERROR'}, "Must be in 3D Viewport to enter camera view")
            return {'CANCELLED'}
        
        # Switch to camera view
        try:
            bpy.ops.view3d.view_camera()
            self.report({'INFO'}, "Entered camera view mode")
            return {'FINISHED'}
        except Exception as e:
            self.report({'ERROR'}, f"Failed to enter camera view: {e}")
            return {'CANCELLED'}

class BCC_OT_check_camera_requirements(bpy.types.Operator):
    """Operator to check camera streaming requirements"""
    bl_idname = "bcc.check_camera_requirements"
    bl_label = "Check Camera Requirements"
    bl_description = "Validate camera streaming setup"

    def execute(self, context):
        if not VIEWPORT_CAPTURE_AVAILABLE:
            self.report({'ERROR'}, "Viewport capture not available")
            return {'CANCELLED'}
        
        is_valid, message = validate_camera_streaming_requirements(context)
        if is_valid:
            self.report({'INFO'}, f"Camera streaming ready: {message}")
        else:
            self.report({'WARNING'}, f"Camera streaming not ready: {message}")
        
        return {'FINISHED'}

class BCC_OT_test_capture_area(bpy.types.Operator):
    """Operator to test and debug capture area calculation"""
    bl_idname = "bcc.test_capture_area"
    bl_label = "Test Capture Area"
    bl_description = "Test capture area calculation and show debug info"

    def execute(self, context):
        if not VIEWPORT_CAPTURE_AVAILABLE:
            self.report({'ERROR'}, "Viewport capture not available")
            return {'CANCELLED'}
        
        from .blender_viewport_capture import get_camera_capture_area, is_camera_view
        
        # Check camera view
        if not is_camera_view(context):
            self.report({'WARNING'}, "Not in camera view. Enter camera view first (Numpad 0)")
            return {'CANCELLED'}
        
        # Test capture area calculation
        capture_area = get_camera_capture_area(context)
        if capture_area:
            self.report({'INFO'}, f"Capture area: {capture_area['width']}x{capture_area['height']} at ({capture_area['left']}, {capture_area['top']})")
            
            # Check if it seems reasonable
            if capture_area['width'] < 50 or capture_area['height'] < 50:
                self.report({'WARNING'}, "Capture area seems too small - check camera viewport")
            elif capture_area['width'] > 4000 or capture_area['height'] > 4000:
                self.report({'WARNING'}, "Capture area seems too large - check calculation")
            else:
                self.report({'INFO'}, "Capture area looks good!")
        else:
            self.report({'ERROR'}, "Could not calculate capture area")
        
        return {'FINISHED'}

# Monitor setup and crop configuration operators
class BCC_OT_monitor_setup(bpy.types.Operator):
    """Setup display selection and crop area for camera streaming"""
    bl_idname = "bcc.monitor_setup"
    bl_label = "Setup Display"
    bl_description = "Select display and define crop area for camera streaming"
    
    def invoke(self, context, event):
        from .monitor_setup import capture_monitor_thumbnails, monitor_thumbnails
        
        # Reset setup state
        context.scene.streaming_setup_complete = False
        
        # Capture monitor thumbnails once
        debug_print("Capturing monitor screenshots...")
        if capture_monitor_thumbnails():
            debug_print(f"Successfully captured {len(monitor_thumbnails)} monitor screenshots")
            # Open display selection dialog (no timer needed)
            return context.window_manager.invoke_props_dialog(self, width=550)
        else:
            self.report({'ERROR'}, "Failed to capture display thumbnails")
            return {'CANCELLED'}
    
    def draw(self, context):
        from .monitor_setup import monitor_thumbnails
        
        layout = self.layout
        
        if not monitor_thumbnails:
            layout.label(text="No displays available", icon='ERROR')
            return
        
        layout.label(text="Select Display for Streaming", icon='DESKTOP')
        
        # Create grid layout for displays (max 2 columns)
        grid = layout.grid_flow(row_major=True, columns=2, even_columns=True, even_rows=True)
        
        selected_monitor_id = getattr(context.scene, 'streaming_selected_monitor', 0)
        
        for monitor_id, monitor_info in monitor_thumbnails.items():
            col = grid.column()
            box = col.box()
            
            # Display thumbnail using template_icon
            if 'icon_id' in monitor_info:
                thumbnail_col = box.column(align=True)
                thumbnail_col.template_icon(icon_value=monitor_info['icon_id'], scale=8.0)
            
            # Display info
            info_col = box.column(align=True)
            info_col.label(text=monitor_info['name'].replace('Monitor', 'Display'), icon='DESKTOP')
            info_col.label(text=monitor_info['resolution'])
            info_col.label(text=f"Position: {monitor_info['position']}")
            
            # Selection button with reactive state
            btn_row = info_col.row()
            if selected_monitor_id == monitor_id:
                btn_row.alert = True
                op = btn_row.operator("bcc.select_monitor", text="✓ Selected", icon='RESTRICT_VIEW_OFF')
            else:
                op = btn_row.operator("bcc.select_monitor", text="Select", icon='RESTRICT_VIEW_ON')
            op.monitor_id = monitor_id
        
        # Show selected display info if a display is selected
        if selected_monitor_id > 0 and selected_monitor_id in monitor_thumbnails:
            layout.separator()
            
            monitor_info = monitor_thumbnails[selected_monitor_id]
            
            # Show selected display confirmation
            success_box = layout.box()
            success_col = success_box.column(align=True)
            success_col.label(text="✓ Display Selected", icon='CHECKMARK')
            success_col.label(text=f"Display {selected_monitor_id}: {monitor_info['resolution']}")
            success_col.label(text="Configure crop area in the panel after closing this dialog.")
    
    def execute(self, context):
        # This is called when OK is clicked
        selected_monitor_id = getattr(context.scene, 'streaming_selected_monitor', 0)
        
        if selected_monitor_id > 0:
            self.report({'INFO'}, f"✓ Display {selected_monitor_id} selected! Ready to start configuration server.")
            
            # Force UI redraw to update the panel instantly
            try:
                for window in context.window_manager.windows:
                    for area in window.screen.areas:
                        if area.type == 'VIEW_3D':
                            area.tag_redraw()
            except Exception:
                pass
                
            return {'FINISHED'}
        else:
            self.report({'ERROR'}, "Please select a display")
            return {'CANCELLED'}
    
    def _cleanup_preview_cache(self):
        """Clean up preview cache to prevent UI slowdown"""
        try:
            from .monitor_setup import monitor_preview_collections
            pcoll = monitor_preview_collections.get("monitor_thumbnails")
            if pcoll:
                # Remove all crop preview keys to free memory
                keys_to_remove = [key for key in pcoll.keys() if "crop_preview" in key]
                for key in keys_to_remove:
                    pcoll.pop(key)
                debug_print(f"Cleaned up {len(keys_to_remove)} preview cache items")
        except Exception as e:
            debug_print(f"Error cleaning preview cache: {e}")
    
    def cancel(self, context):
        # Clean up preview cache
        self._cleanup_preview_cache()
        
        return {'CANCELLED'}

class BCC_OT_select_monitor(bpy.types.Operator):
    """Select a display for streaming"""
    bl_idname = "bcc.select_monitor"
    bl_label = "Select Display"
    
    monitor_id: bpy.props.IntProperty()
    
    def execute(self, context):
        from .monitor_setup import select_monitor
        
        select_monitor(self.monitor_id)
        
        # Force UI redraw to visually update the selection state instantly
        try:
            for window in context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        area.tag_redraw()
        except Exception:
            pass
            
        return {'FINISHED'}

class BCC_OT_crop_area_modal(bpy.types.Operator):
    """Dialog operator for defining crop area"""
    bl_idname = "bcc.crop_area_modal"
    bl_label = "Define Crop Area"
    bl_description = "Define the crop area for camera streaming"
    
    # Crop area properties
    crop_x: bpy.props.IntProperty(name="X", default=0, min=0)
    crop_y: bpy.props.IntProperty(name="Y", default=0, min=0)
    crop_width: bpy.props.IntProperty(name="Width", default=800, min=50)
    crop_height: bpy.props.IntProperty(name="Height", default=600, min=50)
    
    def invoke(self, context, event):
        from .monitor_setup import monitor_thumbnails
        
        selected_monitor_id = getattr(context.scene, 'streaming_selected_monitor', 0)
        if not selected_monitor_id or selected_monitor_id not in monitor_thumbnails:
            self.report({'ERROR'}, "No display selected")
            return {'CANCELLED'}
        
        # Initialize crop area to 60% of screen center
        monitor_info = monitor_thumbnails[selected_monitor_id]
        monitor_width = monitor_info['monitor']['width']
        monitor_height = monitor_info['monitor']['height']
        
        self.crop_width = int(monitor_width * 0.6)
        self.crop_height = int(monitor_height * 0.6)
        self.crop_x = int((monitor_width - self.crop_width) / 2)
        self.crop_y = int((monitor_height - self.crop_height) / 2)
        
        return context.window_manager.invoke_props_dialog(self, width=400)
    
    def draw(self, context):
        from .monitor_setup import monitor_thumbnails
        
        layout = self.layout
        
        selected_monitor_id = getattr(context.scene, 'streaming_selected_monitor', 0)
        if not selected_monitor_id or selected_monitor_id not in monitor_thumbnails:
            layout.label(text="No display selected", icon='ERROR')
            return
        
        monitor_info = monitor_thumbnails[selected_monitor_id]
        monitor = monitor_info['monitor']
        
        # Display info
        layout.label(text=f"Display {selected_monitor_id}: {monitor['width']}x{monitor['height']}", icon='DESKTOP')
        layout.separator()
        
        # Crop area controls
        layout.label(text="Crop Area Settings:", icon='BORDERMOVE')
        
        # Position
        row = layout.row()
        row.prop(self, "crop_x")
        row.prop(self, "crop_y")
        
        # Size
        row = layout.row()
        row.prop(self, "crop_width")
        row.prop(self, "crop_height")
        
        layout.separator()
        
        # Preview info
        box = layout.box()
        col = box.column(align=True)
        col.label(text="Preview:", icon='INFO')
        col.label(text=f"Position: ({self.crop_x}, {self.crop_y})")
        col.label(text=f"Size: {self.crop_width} × {self.crop_height}")
        col.label(text=f"End: ({self.crop_x + self.crop_width}, {self.crop_y + self.crop_height})")
        
        layout.separator()
        
        # Quick preset buttons
        layout.label(text="Quick Presets:")
        row = layout.row(align=True)
        
        # Center 60% preset
        op = row.operator("bcc.crop_area_preset", text="Center 60%")
        op.preset_x = int((monitor['width'] - int(monitor['width'] * 0.6)) / 2)
        op.preset_y = int((monitor['height'] - int(monitor['height'] * 0.6)) / 2)
        op.preset_width = int(monitor['width'] * 0.6)
        op.preset_height = int(monitor['height'] * 0.6)
        
        # Center 75% preset
        op = row.operator("bcc.crop_area_preset", text="Center 75%")
        op.preset_x = int((monitor['width'] - int(monitor['width'] * 0.75)) / 2)
        op.preset_y = int((monitor['height'] - int(monitor['height'] * 0.75)) / 2)
        op.preset_width = int(monitor['width'] * 0.75)
        op.preset_height = int(monitor['height'] * 0.75)
        
        # Full screen preset
        op = row.operator("bcc.crop_area_preset", text="Full Screen")
        op.preset_x = 0
        op.preset_y = 0
        op.preset_width = monitor['width']
        op.preset_height = monitor['height']
        
        layout.separator()
        layout.label(text="Tip: You can manually adjust values above")
    
    def execute(self, context):
        from .monitor_setup import monitor_thumbnails, create_crop_area
        
        selected_monitor_id = getattr(context.scene, 'streaming_selected_monitor', 0)
        if not selected_monitor_id or selected_monitor_id not in monitor_thumbnails:
            self.report({'ERROR'}, "No display selected")
            return {'CANCELLED'}
        
        monitor_info = monitor_thumbnails[selected_monitor_id]
        monitor = monitor_info['monitor']
        
        # Clamp values to monitor bounds
        max_x = monitor['width'] - 50
        max_y = monitor['height'] - 50
        
        self.crop_x = max(0, min(self.crop_x, max_x))
        self.crop_y = max(0, min(self.crop_y, max_y))
        self.crop_width = max(50, min(self.crop_width, monitor['width'] - self.crop_x))
        self.crop_height = max(50, min(self.crop_height, monitor['height'] - self.crop_y))
        
        # Save crop area
        if create_crop_area(selected_monitor_id, self.crop_x, self.crop_y, self.crop_width, self.crop_height):
            self.report({'INFO'}, f"Crop area defined: {self.crop_width}×{self.crop_height} at ({self.crop_x}, {self.crop_y})")
            
            # Trigger UI refresh
            try:
                for window in context.window_manager.windows:
                    for area in window.screen.areas:
                        if area.type == 'VIEW_3D':
                            area.tag_redraw()
            except Exception:
                pass
            
            return {'FINISHED'}
        else:
            self.report({'ERROR'}, "Failed to create crop area")
            return {'CANCELLED'}

class BCC_OT_crop_area_preset(bpy.types.Operator):
    """Apply crop area presets"""
    bl_idname = "bcc.crop_area_preset"
    bl_label = "Apply Crop Preset"
    
    preset_x: bpy.props.IntProperty()
    preset_y: bpy.props.IntProperty()
    preset_width: bpy.props.IntProperty()
    preset_height: bpy.props.IntProperty()
    
    def execute(self, context):
        # Update scene properties directly
        context.scene.streaming_crop_x = self.preset_x
        context.scene.streaming_crop_y = self.preset_y
        context.scene.streaming_crop_width = self.preset_width
        context.scene.streaming_crop_height = self.preset_height
        
        self.report({'INFO'}, f"Applied preset: {self.preset_width}×{self.preset_height} at ({self.preset_x}, {self.preset_y})")
        return {'FINISHED'}

class BCC_OT_init_crop_defaults(bpy.types.Operator):
    """Initialize default crop area values"""
    bl_idname = "bcc.init_crop_defaults"
    bl_label = "Initialize Crop Defaults"
    
    def execute(self, context):
        from .monitor_setup import capture_monitor_thumbnails, monitor_thumbnails
        
        scene = context.scene
        selected_monitor_id = getattr(scene, 'streaming_selected_monitor', 0)
        
        if selected_monitor_id == 0:
            return {'CANCELLED'}
        
        # If monitor thumbnails are not available, capture them first
        if selected_monitor_id not in monitor_thumbnails:
            if not capture_monitor_thumbnails():
                return {'CANCELLED'}
            
            # Check again after capturing
            if selected_monitor_id not in monitor_thumbnails:
                return {'CANCELLED'}
        
        # Initialize default crop values if not set
        if (getattr(scene, 'streaming_crop_width', 0) == 0 or 
            getattr(scene, 'streaming_crop_height', 0) == 0):
            
            monitor = monitor_thumbnails[selected_monitor_id]['monitor']
            crop_width = int(monitor['width'] * 0.5)
            crop_height = int(monitor['height'] * 0.5)
            crop_x = int((monitor['width'] - crop_width) / 2)
            crop_y = int((monitor['height'] - crop_height) / 2)
            
            scene.streaming_crop_x = crop_x
            scene.streaming_crop_y = crop_y
            scene.streaming_crop_width = crop_width
            scene.streaming_crop_height = crop_height
        
        return {'FINISHED'}

class BCC_OT_launch_crop_config(bpy.types.Operator):
    """Launch Flask crop configuration server and open browser"""
    bl_idname = "bcc.launch_crop_config"
    bl_label = "Launch Crop Configuration"
    bl_description = "Start web-based crop configuration interface"
    
    def execute(self, context):
        from .monitor_setup import (
            monitor_thumbnails, capture_monitor_thumbnails, capture_monitor_screenshot
        )
        from .crop_config_server import (
            start_config_server, check_port_available,
            update_config_server_crop, update_config_server_screenshot
        )
        from .utils import get_local_ip
        
        scene = context.scene
        selected_monitor_id = getattr(scene, 'streaming_selected_monitor', 0)
        config_port = getattr(scene, 'streaming_config_port', 8081)
        
        if selected_monitor_id == 0:
            self.report({'ERROR'}, "Please select a display first")
            return {'CANCELLED'}
        
        # Check if port is available
        if not check_port_available(config_port):
            self.report({'ERROR'}, f"Port {config_port} is not available")
            return {'CANCELLED'}
        
        try:
            # Get monitor info first - capture thumbnails if not available
            if selected_monitor_id not in monitor_thumbnails:
                # Need to capture monitor thumbnails first
                if not capture_monitor_thumbnails():
                    self.report({'ERROR'}, "Failed to capture monitor information")
                    return {'CANCELLED'}
                
                # Check again after capturing
                if selected_monitor_id not in monitor_thumbnails:
                    self.report({'ERROR'}, f"Display {selected_monitor_id} not found after capture")
                    return {'CANCELLED'}
            
            monitor_info = monitor_thumbnails[selected_monitor_id]
            
            # Get current crop data from scene
            current_crop = {
                'x': getattr(scene, 'streaming_crop_x', 0),
                'y': getattr(scene, 'streaming_crop_y', 0),
                'width': getattr(scene, 'streaming_crop_width', 0),
                'height': getattr(scene, 'streaming_crop_height', 0)
            }
            
            # Start configuration server first
            success, actual_port = start_config_server(
                port=config_port,
                monitor_info=monitor_info,
                screenshot_path=None  # Will capture on-demand
            )
            
            if not success:
                self.report({'ERROR'}, f"Failed to start configuration server")
                return {'CANCELLED'}
            
            # Update server with current crop data
            update_config_server_crop(current_crop)
            
            # Capture screenshot after server starts
            screenshot_path = capture_monitor_screenshot(selected_monitor_id)
            if screenshot_path:
                # Update server with screenshot
                update_config_server_screenshot(screenshot_path)
            
            # Open browser to configuration interface if enabled
            server_ip = get_local_ip()
            from .crop_config_server import get_config_server_status
            url = f"http://{server_ip}:{actual_port}/settings{get_config_server_status().get('access_query', '')}"
            
            if getattr(scene, 'streaming_auto_open_browser', True):
                try:
                    webbrowser.open(url)
                    self.report({'INFO'}, f"Configuration interface opened at {url.split('?')[0]}")
                except Exception as e:
                    debug_print(f"Error opening browser: {e}")
                    self.report({'WARNING'}, f"Server started but couldn't open browser. Visit: {url}")
            else:
                self.report({'INFO'}, f"Configuration server started. Visit: {url}")
            
            return {'FINISHED'}
            
        except Exception as e:
            debug_print(f"Error launching crop configuration: {e}")
            self.report({'ERROR'}, f"Failed to launch configuration: {str(e)}")
            return {'CANCELLED'}

class BCC_OT_update_crop_screenshot(bpy.types.Operator):
    """Update screenshot in crop configuration server"""
    bl_idname = "bcc.update_crop_screenshot"
    bl_label = "Update Screenshot"
    bl_description = "Capture fresh screenshot and update configuration server"
    
    def execute(self, context):
        from .monitor_setup import capture_monitor_screenshot
        from .crop_config_server import get_config_server_status, update_config_server_screenshot
        
        config_status = get_config_server_status()
        
        if not config_status['running']:
            self.report({'ERROR'}, "Configuration server is not running")
            return {'CANCELLED'}
        
        # Capture fresh screenshot
        selected_monitor_id = getattr(context.scene, 'streaming_selected_monitor', 0)
        if selected_monitor_id > 0:
            screenshot_path = capture_monitor_screenshot(selected_monitor_id)
            if screenshot_path:
                update_config_server_screenshot(screenshot_path)
                self.report({'INFO'}, f"Screenshot updated successfully")
            else:
                self.report({'ERROR'}, "Failed to capture screenshot")
        else:
            self.report({'ERROR'}, "No display selected")
        
        return {'FINISHED'}

class BCC_OT_open_crop_config(bpy.types.Operator):
    """Open crop configuration interface in browser"""
    bl_idname = "bcc.open_crop_config"
    bl_label = "Open Configuration"
    bl_description = "Open crop configuration interface in browser"
    
    def execute(self, context):
        from .monitor_setup import capture_monitor_screenshot
        from .crop_config_server import get_config_server_status, update_config_server_screenshot
        from .utils import get_local_ip
        
        config_status = get_config_server_status()
        
        if not config_status['running']:
            self.report({'ERROR'}, "Configuration server is not running")
            return {'CANCELLED'}
        
        # Capture fresh screenshot before opening browser
        selected_monitor_id = getattr(context.scene, 'streaming_selected_monitor', 0)
        if selected_monitor_id > 0:
            screenshot_path = capture_monitor_screenshot(selected_monitor_id)
            if screenshot_path:
                update_config_server_screenshot(screenshot_path)
        
        # Use real IP address
        server_ip = get_local_ip()
        url = f"http://{server_ip}:{config_status['port']}/settings{config_status.get('access_query', '')}"
        try:
            webbrowser.open(url)
            self.report({'INFO'}, f"Opened configuration interface")
        except Exception as e:
            debug_print(f"Error opening browser: {e}")
            self.report({'ERROR'}, f"Failed to open browser: {str(e)}")
        
        return {'FINISHED'}

class BCC_OT_stop_crop_config(bpy.types.Operator):
    """Stop crop configuration server"""
    bl_idname = "bcc.stop_crop_config"
    bl_label = "Stop Configuration Server"
    bl_description = "Stop the web-based crop configuration server and streaming"
    
    def execute(self, context):
        from .crop_config_server import stop_config_server
        
        try:
            # Check if streaming is running and stop it first
            from .streaming_manager import get_streaming_status, cleanup_streaming
            streaming_status = get_streaming_status()
            if streaming_status['running']:
                cleanup_streaming()
                self.report({'INFO'}, "Stopped streaming and configuration server")
            
            # Stop configuration server
            if stop_config_server():
                if not streaming_status['running']:
                    self.report({'INFO'}, "Configuration server stopped")
            else:
                self.report({'WARNING'}, "Configuration server was not running")
        except Exception as e:
            debug_print(f"Error stopping config server: {e}")
            self.report({'ERROR'}, f"Failed to stop server: {str(e)}")
        
        return {'FINISHED'}

class BCC_OT_toggle_camera_leveler(bpy.types.Operator):
    """Toggle camera leveler overlay on/off"""
    bl_idname = "bcc.toggle_camera_leveler"
    bl_label = "Toggle Camera Leveler"
    bl_description = "Toggle the camera leveler overlay on/off"
    bl_options = {'REGISTER'}

    def execute(self, context):
        try:
            from .camera_leveler import is_camera_leveler_active, start_camera_leveler, stop_camera_leveler
            
            if is_camera_leveler_active():
                stop_camera_leveler()
                self.report({'INFO'}, "Camera leveler disabled")
            else:
                start_camera_leveler()
                self.report({'INFO'}, "Camera leveler enabled")
                
        except ImportError as e:
            self.report({'ERROR'}, f"Camera leveler not available: {e}")
        except Exception as e:
            self.report({'ERROR'}, f"Error toggling camera leveler: {e}")
            
        return {'FINISHED'}

class BCC_OT_toggle_grid_lines(bpy.types.Operator):
    """Toggle grid lines overlay on/off"""
    bl_idname = "bcc.toggle_grid_lines"
    bl_label = "Toggle Grid Lines"
    bl_description = "Toggle the grid lines overlay on/off"
    bl_options = {'REGISTER'}

    def execute(self, context):
        try:
            from .grid_lines import is_grid_lines_active, start_grid_lines, stop_grid_lines
            
            if is_grid_lines_active():
                stop_grid_lines()
                self.report({'INFO'}, "Grid lines disabled")
            else:
                start_grid_lines()
                self.report({'INFO'}, "Grid lines enabled")
                
        except ImportError as e:
            self.report({'ERROR'}, f"Grid lines not available: {e}")
        except Exception as e:
            self.report({'ERROR'}, f"Error toggling grid lines: {e}")
            
        return {'FINISHED'}

class BCC_OT_dependency_installation_complete(bpy.types.Operator):
    """Operator to show dependency installation completion message"""
    bl_idname = "bcc.dependency_installation_complete"
    bl_label = "Dependency Installation Complete"
    bl_description = "Show completion message for dependency installation"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        self.report({'INFO'}, "All dependencies have been installed successfully for Camera Controller!")
        return {'FINISHED'}

class BCC_OT_regenerate_qr_code(bpy.types.Operator):
    """Operator to manually regenerate QR code"""
    bl_idname = "bcc.regenerate_qr_code"
    bl_label = "Regenerate QR Code"
    bl_description = "Manually regenerate the QR code for server connection"

    def execute(self, context):
        if trigger_qr_code_generation():
            self.report({'INFO'}, "QR code generation triggered")
        else:
            self.report({'ERROR'}, "Server not running. Start the server first to generate QR code.")
        return {'FINISHED'}


class BCC_OT_check_addon_updates(bpy.types.Operator):
    """Check the public GitHub releases for a newer Camera Controller add-on"""
    bl_idname = "bcc.check_addon_updates"
    bl_label = "Check for Updates"
    bl_description = (
        "Look for a newer version on GitHub. Needs Allow Online Access in "
        "Preferences > System. A newer version is downloaded and offered for install"
    )

    def invoke(self, context, event):
        from . import github_updates
        if not github_updates.online_access_allowed():
            # Blender blocks internet access for add-ons: explain it in a centered dialog and
            # offer to open Preferences > System, where the option lives.
            return context.window_manager.invoke_props_dialog(
                self, width=430, title="Allow Online Access Is Off", confirm_text="Open Preferences")
        return self.execute(context)

    def draw(self, _context):
        col = self.layout.column(align=True)
        col.label(text="Checking for updates needs internet access, and Blender", icon='ERROR')
        col.label(text="blocks it for add-ons until you allow it.", icon='BLANK1')
        col.separator()
        col.label(text="1. Open Preferences > System.", icon='PREFERENCES')
        col.label(text="2. Under Network, turn on Allow Online Access.", icon='CHECKBOX_HLT')
        col.label(text="3. Click Check for Updates again.", icon='FILE_REFRESH')

    def execute(self, context):
        from . import github_updates
        if not github_updates.online_access_allowed():
            try:
                context.preferences.active_section = 'SYSTEM'
                bpy.ops.screen.userpref_show('INVOKE_DEFAULT')
            except Exception as error:
                self.report({'WARNING'}, f"Open Edit > Preferences > System: {error}")
                return {'CANCELLED'}
            self.report({'INFO'}, "Turn on Allow Online Access under Network, then check again.")
            return {'FINISHED'}
        if github_updates.start_check(manual=True):
            self.report({'INFO'}, "Checking GitHub for updates...")
            return {'FINISHED'}
        self.report({'WARNING'}, github_updates.get_state().get("message") or "A check is already running.")
        return {'CANCELLED'}


class BCC_OT_open_addon_releases(bpy.types.Operator):
    """Open the public GitHub releases page"""
    bl_idname = "bcc.open_addon_releases"
    bl_label = "Releases Page"
    bl_description = "Open the Camera Controller add-on releases on GitHub in the web browser"

    def execute(self, _context):
        import webbrowser
        from . import github_updates
        webbrowser.open(github_updates.RELEASES_PAGE)
        return {'FINISHED'}


class BCC_OT_forget_paired_phones(bpy.types.Operator):
    """Replace the pairing key: every paired phone must scan the QR code again"""
    bl_idname = "bcc.forget_paired_phones"
    bl_label = "Forget Paired Phones"
    bl_description = (
        "Revoke secure access for every phone that scanned the QR code (for example a "
        "lost or lent phone). They must scan the new QR code to connect securely again"
    )

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        main = get_main_module()
        from .server import start_pairing_session
        try:
            start_pairing_session(main, reset=True)
        except Exception as exc:
            self.report({'ERROR'}, f"Could not reset pairing: {exc}")
            return {'CANCELLED'}
        # The session keys changed: restart the encrypted video and the MJPEG token.
        try:
            from . import streaming_manager
            streaming_manager.apply_streaming_video_settings(context.scene)
            server = streaming_manager.streaming_server
            if server is not None:
                server.access_token = streaming_manager.current_mjpeg_token()
        except Exception:
            pass
        if getattr(main, "server_running", False):
            trigger_qr_code_generation()
        self.report({'INFO'}, "Paired phones forgotten. Scan the new QR code to pair again.")
        return {'FINISHED'}


class BCC_OT_install_received_addon_update(bpy.types.Operator):
    """Install the add-on version the Camera Controller app sent over the local network."""
    bl_idname = "bcc.install_received_addon_update"
    bl_label = "Install Add-on Update From the App"
    bl_description = (
        "Stop the server, install the downloaded add-on version, reload the add-on "
        "and start the server again"
    )
    bl_options = {'REGISTER'}

    def execute(self, context):
        main = get_main_module()
        if main and getattr(main, "dependency_check_running", False):
            self.report({'WARNING'}, "Wait for dependency installation to finish before installing an update.")
            return {'CANCELLED'}
        # update_manager stops the server, streaming and engine itself (set_service_hooks), and
        # starts the server again once the new version is loaded.
        success, message = update_manager.install_received_package()
        self.report({'INFO'} if success else {'ERROR'}, message)
        return {'FINISHED'} if success else {'CANCELLED'}


class BCC_OT_discard_received_addon_update(bpy.types.Operator):
    """Delete the add-on package the app sent without installing it."""
    bl_idname = "bcc.discard_received_addon_update"
    bl_label = "Discard Add-on Update From the App"
    bl_description = "Delete the add-on package the Camera Controller app sent, without installing it"
    bl_options = {'REGISTER'}

    def execute(self, context):
        update_manager.discard_received_package()
        return {'FINISHED'}

# Operator to apply smoothing manually (debug)
class BCC_OT_apply_smoothing_test(bpy.types.Operator):
    bl_idname = "bcc.apply_smoothing_test"
    bl_label = "Apply Smoothing Now"
    bl_description = "Apply the selected smoothing method to the camera keyframes"

    def execute(self, context):
        scene = context.scene
        camera = scene.camera
        if not camera:
            self.report({"ERROR"}, "No active camera found")
            return {"CANCELLED"}
        if not (camera.animation_data and camera.animation_data.action):
            self.report({"ERROR"}, "No animation data/action found on the active camera")
            return {"CANCELLED"}

        try:
            from .camera_controller import (
                apply_post_bake_smoothing,
                apply_post_bake_zoom_smoothing,
                stabilize_zoom_keyframe_interpolation,
            )

            apply_post_bake_smoothing(camera)
            apply_post_bake_zoom_smoothing(camera)
            stabilize_zoom_keyframe_interpolation(camera)
            self.report({"INFO"}, "Applied configured post-bake smoothing")
            return {"FINISHED"}
        except Exception as e:
            debug_print(f"Error applying smoothing test: {e}")
            self.report({"ERROR"}, f"Failed to apply smoothing: {str(e)}")
            return {"CANCELLED"}

# List of all operator classes
operator_classes = [
    BCC_OT_udp_server_start,
    BCC_OT_udp_server_stop,
    BCC_OT_reset_camera,
    BCC_OT_reset_position,
    BCC_OT_set_control_mode,
    BCC_OT_reset_active_rotation,
    BCC_OT_reset_active_position,
    BCC_OT_reset_object_steering,
    BCC_OT_update_object_dynamic_axes,
    BCC_OT_reset_zoom,
    BCC_OT_timeline_start,
    BCC_OT_timeline_backward_keyframe,
    BCC_OT_timeline_reverse_play,
    BCC_OT_timeline_pause,
    BCC_OT_timeline_play,
    BCC_OT_timeline_forward_keyframe,
    BCC_OT_timeline_forward,
    BCC_OT_delete_keyframes_left,
    BCC_OT_delete_camera_keyframes,
    BCC_OT_delete_keyframes_right,
    BCC_OT_delete_keyframes_modal,
    BCC_OT_insert_location_keyframe,
    BCC_OT_delete_location_keyframe,
    BCC_OT_insert_zoom_keyframe,
    BCC_OT_delete_zoom_keyframe,
    BCC_OT_custom_playback_start,
    BCC_OT_custom_playback_stop,
    BCC_OT_undo,
    BCC_OT_show_help,
    BCC_OT_show_streaming_help,
    BCC_OT_streaming_start,
    BCC_OT_streaming_stop,
    BCC_OT_streaming_open_browser,
    BCC_OT_streaming_copy_link,
    BCC_OT_streaming_diagnose,
    BCC_OT_streaming_reload,
    BCC_OT_enter_camera_view,
    BCC_OT_check_camera_requirements,
    BCC_OT_test_capture_area,
    BCC_OT_monitor_setup,
    BCC_OT_select_monitor,
    BCC_OT_crop_area_modal,
    BCC_OT_crop_area_preset,
    BCC_OT_init_crop_defaults,
    BCC_OT_launch_crop_config,
    BCC_OT_update_crop_screenshot,
    BCC_OT_open_crop_config,
    BCC_OT_stop_crop_config,
    BCC_OT_toggle_camera_leveler,
    BCC_OT_toggle_grid_lines,
    BCC_OT_dependency_installation_complete,
    BCC_OT_regenerate_qr_code,
    BCC_OT_forget_paired_phones,
    BCC_OT_check_addon_updates,
    BCC_OT_open_addon_releases,
    BCC_OT_install_received_addon_update,
    BCC_OT_discard_received_addon_update,
    BCC_OT_apply_smoothing_test,
]

def register_operators():
    """Register all operator classes"""
    for cls in operator_classes:
        bpy.utils.register_class(cls)

def unregister_operators():
    """Unregister all operator classes"""
    for cls in reversed(operator_classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
