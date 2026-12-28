###############################################################################
# Camera Controller Light - Operators
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################

import bpy

from . import object_control_mode, playback_audio, update_manager
from .camera_controller import (
    apply_post_bake_smoothing,
    apply_post_bake_zoom_smoothing,
    delete_location_keyframe_at,
    delete_camera_keyframes,
    delete_zoom_keyframe_at,
    get_action_fcurves,
    insert_location_keyframe_at,
    insert_zoom_keyframe_at,
    reset_camera_position,
    reset_camera_rotation,
    reset_zoom_to_session_baseline,
    save_position_baseline,
    save_rotation_baseline,
    stabilize_zoom_keyframe_interpolation,
    custom_playback_handler,
)
from .module_access import get_main_module
from .server import is_server_running, start_server, stop_server_and_cleanup
from .utils import is_port_available, push_undo, send_udp_json_to_client


_KEYFRAME_MODES = [
    ('rotation', "Rotation", "Delete only rotation keyframes"),
    ('location', "Location", "Delete only location keyframes"),
    ('zoom', "Zoom", "Delete only zoom keyframes"),
    ('all', "All", "Delete location, rotation, and zoom keyframes"),
]


def _delete_camera_keyframes_on_side(context, mode, *, delete_left):
    scene = context.scene
    camera = scene.camera
    if not camera:
        return False

    push_undo(f"Delete Keyframes {'Left' if delete_left else 'Right'} ({mode})")
    frame_current = scene.frame_current
    animation_data = camera.animation_data
    action = animation_data.action if animation_data else None
    slot = (
        animation_data.action_slot
        if animation_data and hasattr(animation_data, "action_slot")
        else None
    )
    object_fcurves = get_action_fcurves(action, slot) if action else []

    data_animation = camera.data.animation_data
    data_action = data_animation.action if data_animation else None
    data_slot = (
        data_animation.action_slot
        if data_animation and hasattr(data_animation, "action_slot")
        else None
    )
    data_fcurves = get_action_fcurves(data_action, data_slot) if data_action else []
    if not object_fcurves and not data_fcurves:
        return False

    def is_target(frame):
        return frame < frame_current if delete_left else frame > frame_current

    for fcurve in object_fcurves:
        is_rotation = "rotation" in fcurve.data_path
        is_location = "location" in fcurve.data_path
        if mode == 'all' and not (is_rotation or is_location):
            continue
        if mode == 'rotation' and not is_rotation:
            continue
        if mode == 'location' and not is_location:
            continue
        if mode == 'zoom':
            continue
        indices = [
            index
            for index, point in enumerate(fcurve.keyframe_points)
            if is_target(point.co.x)
        ]
        for index in reversed(indices):
            fcurve.keyframe_points.remove(fcurve.keyframe_points[index])

    if mode in {'all', 'zoom'}:
        for fcurve in data_fcurves:
            if "lens" not in fcurve.data_path:
                continue
            indices = [
                index
                for index, point in enumerate(fcurve.keyframe_points)
                if is_target(point.co.x)
            ]
            for index in reversed(indices):
                fcurve.keyframe_points.remove(fcurve.keyframe_points[index])

    scene.frame_set(frame_current)
    if context.window:
        for area in context.window.screen.areas:
            if area.type in {'DOPESHEET_EDITOR', 'GRAPH_EDITOR', 'TIMELINE'}:
                area.tag_redraw()
    return True


class BCC_OT_udp_server_start_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.udp_server_start_light"
    bl_label = "Start Light UDP Server"
    bl_description = "Start the dependency-free UDP server"

    def execute(self, context):
        scene = context.scene
        server_port = scene.udp_port_light
        if object_control_mode.is_object_mode(scene):
            object_control_mode.ensure_controlled_object(scene, context)
            if not object_control_mode.can_start_object_mode(scene, context):
                self.report({'ERROR'}, "Select a controlled object before starting Object mode")
                return {'CANCELLED'}
        if is_server_running():
            self.report({'WARNING'}, "Light server is already running")
            return {'CANCELLED'}
        if not is_port_available(server_port):
            self.report({'ERROR'}, f"Port {server_port} is already in use")
            return {'CANCELLED'}

        if scene.camera:
            bpy.app.timers.register(save_rotation_baseline, first_interval=0)
            bpy.app.timers.register(save_position_baseline, first_interval=0)
        if start_server(server_port) is False:
            self.report({"ERROR"}, f"Could not open UDP port {server_port}")
            return {"CANCELLED"}
        self.report({'INFO'}, f"Light server started on port {server_port}")
        return {'FINISHED'}


class BCC_OT_udp_server_stop_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.udp_server_stop_light"
    bl_label = "Stop Light UDP Server"

    def execute(self, _context):
        if not is_server_running():
            self.report({'WARNING'}, "Light server is not running")
            return {'CANCELLED'}
        stop_server_and_cleanup()
        self.report({'INFO'}, "Light server stopped")
        return {'FINISHED'}


class BCC_OT_set_control_mode_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.set_control_mode_light"
    bl_label = "Set Light Control Mode"

    mode: bpy.props.EnumProperty(
        name="Mode",
        items=[
            ('CAMERA', "Camera", "Control the active camera"),
            ('OBJECT', "Object", "Control a selected object"),
        ],
        default='CAMERA',
    )

    def execute(self, context):
        if is_server_running():
            self.report({'WARNING'}, "Stop the server before changing the control mode")
            return {'CANCELLED'}
        context.scene.bcc_control_mode_light = self.mode
        object_control_mode.reset_runtime_state()
        return {'FINISHED'}


class BCC_OT_reset_active_rotation_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.reset_active_rotation_light"
    bl_label = "Reset Active Rotation"

    def execute(self, context):
        callback = (
            object_control_mode.reset_object_rotation
            if object_control_mode.is_object_mode(context.scene)
            else reset_camera_rotation
        )
        bpy.app.timers.register(callback, first_interval=0)
        return {'FINISHED'}


class BCC_OT_reset_active_position_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.reset_active_position_light"
    bl_label = "Reset Active Position"

    def execute(self, context):
        callback = (
            object_control_mode.reset_object_position
            if object_control_mode.is_object_mode(context.scene)
            else reset_camera_position
        )
        bpy.app.timers.register(callback, first_interval=0)
        return {'FINISHED'}


class BCC_OT_reset_zoom_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.reset_zoom_light"
    bl_label = "Reset Zoom"

    def execute(self, _context):
        def reset_and_sync():
            reset_zoom_to_session_baseline()
            send_udp_json_to_client("zoom_factor", {"factor": 0.0})
            return None

        bpy.app.timers.register(reset_and_sync, first_interval=0)
        return {'FINISHED'}


class BCC_OT_update_object_dynamic_axes_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.update_object_dynamic_axes_light"
    bl_label = "Refresh Object Axes"

    def execute(self, _context):
        object_control_mode.capture_dynamic_view_axes()
        return {'FINISHED'}


class BCC_OT_reset_object_steering_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.reset_object_steering_light"
    bl_label = "Reset Object Steering"

    def execute(self, _context):
        object_control_mode.reset_object_steering()
        return {'FINISHED'}


class BCC_OT_delete_keyframes_left_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.delete_keyframes_left_light"
    bl_label = "Delete Keyframes Left"
    bl_options = {'UNDO'}

    mode: bpy.props.EnumProperty(name="Delete Mode", items=_KEYFRAME_MODES, default='all')

    def execute(self, context):
        if object_control_mode.is_object_mode(context.scene):
            return object_control_mode.delete_object_keyframes_left(self.mode)
        if not _delete_camera_keyframes_on_side(context, self.mode, delete_left=True):
            self.report({'WARNING'}, "No camera keyframes found")
            return {'CANCELLED'}
        return {'FINISHED'}


class BCC_OT_delete_keyframes_right_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.delete_keyframes_right_light"
    bl_label = "Delete Keyframes Right"
    bl_options = {'UNDO'}

    mode: bpy.props.EnumProperty(name="Delete Mode", items=_KEYFRAME_MODES, default='all')

    def execute(self, context):
        if object_control_mode.is_object_mode(context.scene):
            return object_control_mode.delete_object_keyframes_right(self.mode)
        if not _delete_camera_keyframes_on_side(context, self.mode, delete_left=False):
            self.report({'WARNING'}, "No camera keyframes found")
            return {'CANCELLED'}
        return {'FINISHED'}


class BCC_OT_delete_keyframes_modal_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.delete_keyframes_modal_light"
    bl_label = "Delete Keyframes"
    bl_options = {'REGISTER', 'UNDO'}

    side: bpy.props.EnumProperty(
        name="Side",
        items=[
            ('left', "Left", "Delete keyframes to the left of the current frame"),
            ('right', "Right", "Delete keyframes to the right of the current frame"),
            ('all', "All", "Delete all matching keyframes"),
        ],
        default='all',
    )
    mode: bpy.props.EnumProperty(name="Delete Mode", items=_KEYFRAME_MODES, default='all')

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, _context):
        self.layout.prop(self, "mode", expand=True)

    def execute(self, context):
        if self.side == 'left':
            return BCC_OT_delete_keyframes_left_LIGHT.execute(self, context)
        if self.side == 'right':
            return BCC_OT_delete_keyframes_right_LIGHT.execute(self, context)

        if object_control_mode.is_object_mode(context.scene):
            object_control_mode.delete_object_keyframes(mode=self.mode)
        else:
            delete_camera_keyframes(mode=self.mode)
        return {'FINISHED'}


class BCC_OT_insert_location_keyframe_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.insert_location_keyframe_light"
    bl_label = "Insert Location Keyframe"
    bl_options = {'UNDO'}

    frame: bpy.props.IntProperty(name="Frame", default=-1)

    def execute(self, context):
        frame = self.frame if self.frame >= 0 else context.scene.frame_current
        if object_control_mode.is_object_mode(context.scene):
            object_control_mode.insert_location_keyframe_at(frame)
        else:
            insert_location_keyframe_at(frame)
        return {'FINISHED'}


class BCC_OT_delete_location_keyframe_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.delete_location_keyframe_light"
    bl_label = "Delete Location Keyframe"
    bl_options = {'UNDO'}

    frame: bpy.props.IntProperty(name="Frame", default=-1)

    def execute(self, context):
        frame = self.frame if self.frame >= 0 else context.scene.frame_current
        if object_control_mode.is_object_mode(context.scene):
            object_control_mode.delete_location_keyframe_at(frame)
        else:
            delete_location_keyframe_at(frame)
        return {'FINISHED'}


class BCC_OT_insert_zoom_keyframe_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.insert_zoom_keyframe_light"
    bl_label = "Insert Zoom Keyframe"
    bl_options = {'UNDO'}

    frame: bpy.props.IntProperty(name="Frame", default=-1)

    def execute(self, context):
        frame = self.frame if self.frame >= 0 else context.scene.frame_current
        insert_zoom_keyframe_at(frame)
        return {'FINISHED'}


class BCC_OT_delete_zoom_keyframe_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.delete_zoom_keyframe_light"
    bl_label = "Delete Zoom Keyframe"
    bl_options = {'UNDO'}

    frame: bpy.props.IntProperty(name="Frame", default=-1)

    def execute(self, context):
        frame = self.frame if self.frame >= 0 else context.scene.frame_current
        delete_zoom_keyframe_at(frame)
        return {'FINISHED'}


class BCC_OT_apply_smoothing_test_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.apply_smoothing_test_light"
    bl_label = "Apply Smoothing Now"
    bl_description = "Apply the selected post-bake smoothing to the active camera"

    def execute(self, context):
        camera = context.scene.camera
        if not camera:
            self.report({'ERROR'}, "No active camera found")
            return {'CANCELLED'}
        if not (camera.animation_data and camera.animation_data.action):
            self.report({'ERROR'}, "No animation data/action found on the active camera")
            return {'CANCELLED'}

        try:
            apply_post_bake_smoothing(camera)
            apply_post_bake_zoom_smoothing(camera)
            stabilize_zoom_keyframe_interpolation(camera)
        except Exception as exc:
            self.report({'ERROR'}, f"Failed to apply smoothing: {exc}")
            return {'CANCELLED'}

        self.report({'INFO'}, "Applied configured post-bake smoothing")
        return {'FINISHED'}


class BCC_OT_custom_playback_start_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.custom_playback_start_light"
    bl_label = "Start Custom Playback"
    bl_description = "Start frame-synchronized playback to keep live motion smooth"
    bl_options = {'UNDO'}

    def execute(self, context):
        main = get_main_module()
        if main is None:
            self.report({'ERROR'}, "Light add-on is not initialized")
            return {'CANCELLED'}
        if main.recording:
            self.report({'WARNING'}, "Cannot start custom playback while recording")
            return {'CANCELLED'}

        screen = getattr(context, "screen", None)
        if screen and screen.is_animation_playing and bpy.ops.screen.animation_cancel.poll():
            bpy.ops.screen.animation_cancel(restore_frame=False)

        handler = (
            object_control_mode.custom_playback_handler
            if object_control_mode.is_object_mode(context.scene)
            else custom_playback_handler
        )
        main.custom_playback_active = True
        main.custom_playback_frame = None
        main.custom_playback_last_time = None
        if not bpy.app.timers.is_registered(handler):
            bpy.app.timers.register(handler)

        for area in getattr(screen, "areas", ()):
            if area.type == 'VIEW_3D':
                area.tag_redraw()
        self.report({'INFO'}, "Custom playback started")
        return {'FINISHED'}


class BCC_OT_custom_playback_stop_LIGHT(bpy.types.Operator):
    bl_idname = "bcc_light.custom_playback_stop_light"
    bl_label = "Stop Custom Playback"
    bl_description = "Stop frame-synchronized playback"

    def execute(self, context):
        main = get_main_module()
        if main is None:
            return {'CANCELLED'}

        main.custom_playback_active = False
        main.custom_playback_frame = None
        main.custom_playback_last_time = None
        for handler in (
            custom_playback_handler,
            object_control_mode.custom_playback_handler,
        ):
            if bpy.app.timers.is_registered(handler):
                bpy.app.timers.unregister(handler)
        playback_audio.stop()

        for area in getattr(getattr(context, "screen", None), "areas", ()):
            if area.type == 'VIEW_3D':
                area.tag_redraw()
        self.report({'INFO'}, "Custom playback stopped")
        return {'FINISHED'}


class BCC_OT_check_addon_updates_LIGHT(bpy.types.Operator):
    """Check the public GitHub releases for a newer Camera Controller Light add-on"""
    bl_idname = "bcc_light.check_addon_updates_light"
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


class BCC_OT_open_addon_releases_LIGHT(bpy.types.Operator):
    """Open the public GitHub releases page"""
    bl_idname = "bcc_light.open_addon_releases_light"
    bl_label = "Releases Page"
    bl_description = "Open the Camera Controller Light add-on releases on GitHub in the web browser"

    def execute(self, _context):
        import webbrowser
        from . import github_updates
        webbrowser.open(github_updates.RELEASES_PAGE)
        return {'FINISHED'}


class BCC_OT_install_received_addon_update_LIGHT(bpy.types.Operator):
    """Install the Light version the Camera Controller app sent over the local network."""
    bl_idname = "bcc_light.install_received_addon_update_light"
    bl_label = "Install Light Update From the App"
    bl_description = (
        "Stop the server, install the downloaded Light version, reload it "
        "and start the server again"
    )

    def execute(self, _context):
        # update_manager stops the server itself (set_service_hooks) and starts it again once
        # the new version is loaded.
        started, message = update_manager.install_received_package()
        self.report({'INFO'} if started else {'WARNING'}, message)
        return {'FINISHED'} if started else {'CANCELLED'}


class BCC_OT_discard_received_addon_update_LIGHT(bpy.types.Operator):
    """Delete the Light package the app sent without installing it."""
    bl_idname = "bcc_light.discard_received_addon_update_light"
    bl_label = "Discard Light Update From the App"
    bl_description = "Delete the Light package the Camera Controller app sent, without installing it"

    def execute(self, _context):
        update_manager.discard_received_package()
        return {'FINISHED'}


operator_classes = (
    BCC_OT_udp_server_start_LIGHT,
    BCC_OT_udp_server_stop_LIGHT,
    BCC_OT_set_control_mode_LIGHT,
    BCC_OT_reset_active_rotation_LIGHT,
    BCC_OT_reset_active_position_LIGHT,
    BCC_OT_reset_zoom_LIGHT,
    BCC_OT_update_object_dynamic_axes_LIGHT,
    BCC_OT_reset_object_steering_LIGHT,
    BCC_OT_delete_keyframes_left_LIGHT,
    BCC_OT_delete_keyframes_right_LIGHT,
    BCC_OT_delete_keyframes_modal_LIGHT,
    BCC_OT_insert_location_keyframe_LIGHT,
    BCC_OT_delete_location_keyframe_LIGHT,
    BCC_OT_insert_zoom_keyframe_LIGHT,
    BCC_OT_delete_zoom_keyframe_LIGHT,
    BCC_OT_apply_smoothing_test_LIGHT,
    BCC_OT_custom_playback_start_LIGHT,
    BCC_OT_custom_playback_stop_LIGHT,
    BCC_OT_install_received_addon_update_LIGHT,
    BCC_OT_discard_received_addon_update_LIGHT,
    BCC_OT_check_addon_updates_LIGHT,
    BCC_OT_open_addon_releases_LIGHT,
)


def register_operators():
    for cls in operator_classes:
        bpy.utils.register_class(cls)


def unregister_operators():
    for cls in reversed(operator_classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
