###############################################################################
# Camera Controller Light - Panel
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################

import os

import bpy
import bpy.utils.previews

from . import object_control_mode, update_manager
from .camera_controller import is_zoom_dirty
from .module_access import get_main_module
from .server import get_server_status


def _draw_mode_selector(layout, scene, enabled):
    row = layout.row(align=True)
    row.enabled = enabled
    camera = row.operator(
        "bcc_light.set_control_mode_light",
        text="Camera",
        icon='CAMERA_DATA',
        depress=scene.bcc_control_mode_light == 'CAMERA',
    )
    camera.mode = 'CAMERA'
    obj = row.operator(
        "bcc_light.set_control_mode_light",
        text="Object",
        icon='OBJECT_DATA',
        depress=scene.bcc_control_mode_light == 'OBJECT',
    )
    obj.mode = 'OBJECT'


def _draw_received_update(layout):
    """Ask before installing a package the app sent; drawn at the top so it is seen while serving."""
    state = update_manager.get_ui_state()
    if state["phase"] != update_manager.PHASE_PACKAGE_RECEIVED:
        return
    # A new patch keeps connecting to the app, so it is offered quietly; a new X.Y is required.
    # The provenance warning stays in both, since the sender picks the version it announces.
    version = state['received_version']
    required = state.get('received_kind') != update_manager.UPDATE_KIND_OPTIONAL
    col = layout.box().column(align=True)
    if required:
        col.label(text=f"Required update: v{version}", icon='IMPORT')
    else:
        col.label(text=f"Optional update: v{version}", icon='INFO')
    details = col.box().column(align=True)
    if required:
        details.label(text="The app needs it to connect.", icon='ERROR')
    else:
        details.label(text="This version still connects.", icon='CHECKMARK')
    details.label(text=f"From {state['received_source']}", icon='INFO')
    if state['received_source'] == "GitHub":
        details.label(text="Checksum verified (SHA-256).", icon='CHECKMARK')
    else:
        details.label(text="Install only if you sent it.", icon='ERROR')
    details.label(text="Add-on reloads, server restarts.", icon='FILE_REFRESH')
    row = col.row(align=True)
    install_row = row.row(align=True)
    install_row.alert = required
    install_row.operator(
        "bcc_light.install_received_addon_update_light",
        text=f"Install v{version}",
        icon='CHECKMARK',
    )
    row.operator("bcc_light.discard_received_addon_update_light", text="Discard", icon='X')


def draw_github_updates(layout, check_operator, releases_operator):
    """Check for Updates (GitHub releases), with the last result."""
    from . import github_updates
    state = github_updates.get_state()
    box = layout.box()  # its own sub-box, apart from the buttons around it
    col = box.column(align=True)
    col.label(text="Add-on Updates", icon='FILE_REFRESH')
    row = col.row(align=True)
    checking = state["state"] == github_updates.STATE_CHECKING
    row.enabled = not checking
    row.operator(check_operator, text="Checking..." if checking else "Check for Updates", icon='URL')
    row.operator(releases_operator, text="", icon='HELP')
    if state["message"] and state["state"] != github_updates.STATE_AVAILABLE:
        message = col.row()
        message.scale_y = 0.8
        message.alert = state["state"] == github_updates.STATE_ERROR
        message.label(text=state["message"])


def _draw_update_status(layout):
    # The Install/Discard confirmation is drawn at the top of the panel by _draw_received_update.
    state = update_manager.get_ui_state()
    if state["phase"] not in {
        update_manager.PHASE_INSTALLING,
        update_manager.PHASE_RELOADING,
        update_manager.PHASE_UPDATE_COMPLETED,
        update_manager.PHASE_ERROR,
    }:
        return
    box = layout.box()
    col = box.column(align=True)
    if state["message"] == update_manager.RESTART_MESSAGE:
        col.label(text=update_manager.RESTART_LINES[0], icon='CHECKMARK')
        restart_row = col.row()
        restart_row.alert = True
        restart_row.label(text=update_manager.RESTART_LINES[1], icon='FILE_REFRESH')
        return
    message = col.row()
    message.alert = state["phase"] == update_manager.PHASE_ERROR
    message.label(text=state["message"], icon='ERROR' if message.alert else 'INFO')


def _draw_keyframe_tools(layout, *, include_zoom):
    location_box = layout.box()
    location_col = location_box.column(align=True)
    location_col.label(text="Location Keyframes:", icon='KEY_HLT')
    location_row = location_col.row(align=True)
    location_row.operator(
        "bcc_light.insert_location_keyframe_light",
        text="Insert Keyframe",
        icon='KEYFRAME',
    )
    location_row.operator(
        "bcc_light.delete_location_keyframe_light",
        text="Delete Keyframe",
        icon='KEY_DEHLT',
    )

    if include_zoom:
        zoom_box = layout.box()
        zoom_col = zoom_box.column(align=True)
        zoom_col.label(text="Zoom / Focal Length Keyframes:", icon='CAMERA_DATA')
        zoom_row = zoom_col.row(align=True)
        zoom_row.operator(
            "bcc_light.insert_zoom_keyframe_light",
            text="Insert Keyframe",
            icon='KEYFRAME',
        )
        zoom_row.operator(
            "bcc_light.delete_zoom_keyframe_light",
            text="Delete Keyframe",
            icon='KEY_DEHLT',
        )

    delete_box = layout.box()
    delete_col = delete_box.column(align=True)
    delete_col.label(text="Delete Keyframes:", icon='INFO')
    delete_row = delete_col.row(align=True)
    delete_row.operator(
        "bcc_light.delete_keyframes_modal_light",
        text="Left",
        icon='PREV_KEYFRAME',
    ).side = 'left'
    delete_row.operator(
        "bcc_light.delete_keyframes_modal_light",
        text="All",
        icon='TRASH',
    ).side = 'all'
    delete_row.operator(
        "bcc_light.delete_keyframes_modal_light",
        text="Right",
        icon='NEXT_KEYFRAME',
    ).side = 'right'


def _draw_object_settings(layout, context):
    scene = context.scene
    controlled_obj = object_control_mode.get_controlled_object(scene)
    reference_camera = object_control_mode.get_reference_camera(scene)

    setup_box = layout.box()
    setup_col = setup_box.column(align=True)
    setup_col.label(text="Object Control", icon='OBJECT_DATA')

    object_box = setup_col.box()
    object_col = object_box.column(align=True)
    object_col.label(text="Controlled Object")
    object_col.prop(scene, "bcc_object_controlled_object_light", text="")
    if controlled_obj:
        object_col.label(text=f"Controlling: {controlled_obj.name}", icon='CHECKMARK')
        object_col.label(text=f"Type: {controlled_obj.type}", icon='INFO')
    else:
        object_col.alert = True
        object_col.label(text="Select the object to control.", icon='ERROR')

    camera_box = setup_col.box()
    camera_col = camera_box.column(align=True)
    camera_col.enabled = controlled_obj is not None
    camera_col.label(text="Reference Camera", icon='CAMERA_DATA')
    camera_col.prop(scene, "bcc_object_reference_camera_light", text="")
    if controlled_obj:
        if reference_camera:
            source = "Manual" if scene.bcc_object_reference_camera_light else "Active Scene Camera"
            camera_col.label(text=f"Using: {reference_camera.name} ({source})", icon='CHECKMARK')
        else:
            camera_col.alert = True
            camera_col.label(text="No reference camera available.", icon='ERROR')
        camera_col.operator(
            "bcc_light.update_object_dynamic_axes_light",
            text="Refresh Reference Axes",
            icon='FILE_REFRESH',
        )

    motion_box = layout.box()
    motion_col = motion_box.column(align=True)
    motion_col.label(text="Object Motion", icon='EMPTY_ARROWS')
    motion_col.operator("bcc_light.reset_active_rotation_light", text="Reset Rotation", icon='LOOP_BACK')
    motion_col.operator("bcc_light.reset_active_position_light", text="Reset Position", icon='LOOP_BACK')
    motion_col.prop(scene, "bcc_object_lock_height_light", text="Lock Height", icon='LOCKED')
    if scene.bcc_object_lock_height_light:
        motion_col.prop(scene, "bcc_object_locked_height_light", text="Locked Height (Z)")
    motion_col.prop(scene, "bcc_object_acceleration_factor_light", text="Walk Acceleration")
    motion_col.prop(scene, "bcc_object_world_tracking_scale_light", text="World Tracking Acceleration")
    motion_col.prop(scene, "bcc_object_keyframe_threshold_light", text="Keyframe Threshold")

    smooth_box = layout.box()
    smooth_col = smooth_box.column(align=True)
    smooth_col.prop(scene, "bcc_object_smooth_enabled_light", text="Enable Smooth Filtering", toggle=True)
    if scene.bcc_object_smooth_enabled_light:
        smooth_col.label(text="Smooth Filter Parameters:")
        smooth_col.prop(scene, "bcc_object_smooth_min_cutoff_light", text="Min Cutoff (Hz)")
        smooth_col.prop(scene, "bcc_object_smooth_beta_light", text="Beta (Speed)")
        smooth_col.separator()
        smooth_col.label(text="Lower Min Cutoff = More Smoothing", icon='INFO')
        smooth_col.label(text="Higher Beta = More Responsive", icon='INFO')

    drive_box = layout.box()
    drive_col = drive_box.column(align=True)
    drive_col.label(text="Drive Mode", icon='AUTO')
    drive_col.prop(scene, "bcc_object_drive_mode_light", text="Enable Drive Mode", toggle=True)
    if scene.bcc_object_drive_mode_light:
        drive_col.prop(scene, "bcc_object_realistic_steering_light", text="Realistic Steering", toggle=True)
        drive_col.prop(scene, "bcc_object_steering_sensitivity_light", text="Steering Sensitivity")
        physics_box = drive_col.box()
        physics_col = physics_box.column(align=True)
        physics_col.label(text="Car Physics", icon='PHYSICS')
        physics_col.prop(scene, "bcc_object_car_wheelbase_light", text="Wheelbase")
        physics_col.prop(scene, "bcc_object_max_steering_angle_light", text="Max Steering Angle")
        physics_col.label(text=f"Current: {scene.bcc_object_steering_angle_light:.1f}")
        steering_box = drive_col.box()
        steering_col = steering_box.column(align=True)
        steering_col.label(text="Steering Angle (for drivers)", icon='DRIVER')
        steering_col.prop(scene, "bcc_object_steering_angle_light", text="Current", slider=True)
        steering_col.operator(
            "bcc_light.reset_object_steering_light",
            text="Reset Steering",
            icon='LOOP_BACK',
        )
        steering_col.label(text="Driver Path:", icon='INFO')
        steering_col.label(text="bpy.context.scene.bcc_object_steering_angle_light")

    bake_box = layout.box()
    bake_col = bake_box.column(align=True)
    bake_col.label(text="After Bake", icon='MOD_SMOOTH')
    bake_col.prop(
        scene,
        "bcc_object_auto_butter_smooth_light",
        text="Auto Smooth Keyframes",
        toggle=True,
    )
    if scene.bcc_object_auto_butter_smooth_light:
        bake_col.prop(scene, "bcc_object_butterworth_factor_light", text="Butterworth Factor (Hz)")
        bake_col.label(text="Lower values smooth more", icon='INFO')

    _draw_keyframe_tools(layout, include_zoom=False)


def _draw_camera_settings(layout, scene):
    motion_box = layout.box()
    motion_col = motion_box.column(align=True)
    motion_col.label(text="Camera Control", icon='CAMERA_DATA')
    motion_col.operator("bcc_light.reset_active_rotation_light", text="Reset Rotation", icon='LOOP_BACK')
    motion_col.operator("bcc_light.reset_active_position_light", text="Reset Position", icon='LOOP_BACK')
    motion_col.prop(scene, "lock_height_light", text="Lock Height", icon='LOCKED')
    if scene.lock_height_light:
        motion_col.prop(scene, "locked_height_light", text="Locked Height (Z)")
    motion_col.prop(scene, "lock_horizon_light", text="Lock Horizon", icon='ORIENTATION_VIEW')
    motion_col.prop(scene, "acceleration_factor_light", text="Acceleration Factor")
    motion_col.prop(scene, "world_tracking_scale_light", text="World Tracking Scale")
    motion_col.prop(scene, "zoom_factor_light", text="Zoom Factor", icon='VIEW_CAMERA')
    if is_zoom_dirty():
        reset_zoom = motion_col.row(align=True)
        reset_zoom.alert = True
        reset_zoom.operator("bcc_light.reset_zoom_light", text="Reset Zoom", icon='VIEW_CAMERA')
    motion_col.prop(scene, "keyframe_threshold_light", text="Keyframe Threshold")

    hud_box = layout.box()
    hud_col = hud_box.column(align=True)
    hud_col.prop(scene, "huds_enabled_light", text="Enable HUDs", toggle=True)
    if scene.huds_enabled_light:
        hud_col.prop(scene, "camera_leveler_visible_light", text="Show Camera Leveler")
        if scene.camera_leveler_visible_light:
            hud_col.prop(scene, "camera_leveler_scale_light", text="Leveler Size")
        hud_col.prop(scene, "grid_lines_visible_light", text="Show Grid Lines")
        if scene.grid_lines_visible_light:
            grid_box = hud_col.box()
            grid_col = grid_box.column(align=True)
            grid_col.label(text="Grid Lines Settings:", icon='GRID')
            grid_col.prop(scene, "grid_horizontal_lines_light", text="Horizontal Lines")
            grid_col.prop(scene, "grid_vertical_lines_light", text="Vertical Lines")

    smooth_box = layout.box()
    smooth_col = smooth_box.column(align=True)
    smooth_col.prop(scene, "smooth_enabled_light", text="Enable Smooth Filtering", toggle=True)
    smooth_col.prop(
        scene,
        "sync_live_motion_to_animation_light",
        text="Sync Live Motion to Animation",
        toggle=True,
    )
    if scene.smooth_enabled_light:
        smooth_col.label(text="Smooth Filter Parameters:")
        smooth_col.prop(scene, "smooth_min_cutoff_light", text="Min Cutoff (Hz)")
        smooth_col.prop(scene, "smooth_beta_light", text="Beta (Speed)")
        smooth_col.separator()
        smooth_col.label(text="Lower Min Cutoff = More Smoothing", icon='INFO')
        smooth_col.label(text="Higher Beta = More Responsive", icon='INFO')

    bake_box = layout.box()
    bake_col = bake_box.column(align=True)
    bake_col.label(text="After Bake:", icon='MOD_SMOOTH')
    bake_col.prop(scene, "auto_butter_smooth_light", text="Auto Smooth Keyframes", toggle=True)
    if scene.auto_butter_smooth_light:
        if bpy.app.version >= (5, 0, 0):
            bake_col.prop(scene, "auto_gaussian_smooth_light", text="Smooth (Gaussian)", toggle=True)
        if bpy.app.version >= (5, 0, 0) and scene.auto_gaussian_smooth_light:
            bake_col.label(text="Gaussian Factor:")
            bake_col.prop(scene, "gaussian_factor_light", text="")
        else:
            bake_col.label(text="Butterworth Factor (Hz):")
            bake_col.prop(scene, "butterworth_factor_light", text="")
            bake_col.label(text="Lower values smooth more", icon='INFO')
        if bpy.app.version >= (5, 0, 0):
            bake_col.separator()
            bake_col.prop(
                scene,
                "auto_gaussian_smooth_zoom_light",
                text="Smooth Zoom (Gaussian 50%)",
                toggle=True,
            )
        if scene.debug_mode_light:
            bake_col.operator(
                "bcc_light.apply_smoothing_test_light",
                text="Apply Smoothing Now",
                icon='MOD_SMOOTH',
            )

    _draw_keyframe_tools(layout, include_zoom=True)


def _draw_settings(layout, context):
    scene = context.scene
    settings_box = layout.box()
    settings_col = settings_box.column(align=True)
    header = settings_col.row(align=True)
    header.label(text="Settings:", icon='PRESET')
    header.prop(
        scene,
        "bcc_section_settings_expanded_light",
        text="",
        icon='TRIA_DOWN' if scene.bcc_section_settings_expanded_light else 'TRIA_RIGHT',
        emboss=True,
    )
    if not scene.bcc_section_settings_expanded_light:
        return

    telemetry_box = settings_col.box()
    telemetry_col = telemetry_box.column(align=True)
    telemetry_col.label(text="Recording Telemetry", icon='TIME')
    telemetry_col.prop(
        scene,
        "recording_telemetry_enabled_light",
        text="Show record warnings",
        toggle=True,
    )

    channels_box = settings_col.box()
    channels_col = channels_box.column(align=True)
    channels_col.label(text="Recording Channels", icon='KEY_HLT')
    channels_col.prop(scene, "record_location_enabled_light", text="Location", toggle=True)
    channels_col.prop(scene, "record_rotation_enabled_light", text="Rotation", toggle=True)

    if object_control_mode.is_object_mode(scene):
        _draw_object_settings(settings_col, context)
    else:
        _draw_camera_settings(settings_col, scene)


def _draw_debug_controls(layout, context, main):
    debug_box = layout.box()
    debug_col = debug_box.column(align=True)
    debug_col.label(text="Debug:", icon='INFO')
    debug_col.prop(context.scene, "debug_mode_light", text="Debug Mode", icon='CONSOLE', toggle=True)
    if not context.scene.debug_mode_light:
        return

    playback_box = debug_col.box()
    playback_col = playback_box.column(align=True)
    playback_col.label(text="Smooth Camera Playback", icon='INFO')
    playback_col.label(text="Use this to avoid rotation lag")
    if main.custom_playback_active:
        playback_col.operator(
            "bcc_light.custom_playback_stop_light",
            text="Stop Playback",
            icon='PAUSE',
        )
        playback_col.label(text=f"Current Frame: {int(context.scene.frame_current)}")
    else:
        playback_col.operator(
            "bcc_light.custom_playback_start_light",
            text="Start Custom Playback",
            icon='PLAY',
        )

    scene_info = debug_col.box().column(align=True)
    scene_info.label(text="Scene Information:", icon='INFO')
    scene_info.label(text=f"Start: {context.scene.frame_start} - End: {context.scene.frame_end}")
    scene_info.label(text=f"FPS: {context.scene.render.fps}/{context.scene.render.fps_base}")


class BCC_PT_udp_server_LIGHT(bpy.types.Panel):
    bl_label = "Camera Controller Light"
    bl_idname = "BCC_PT_udp_server_LIGHT"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Camera Controller Light'

    def draw_header(self, _context):
        if custom_icons and "app_logo" in custom_icons:
            self.layout.label(text="", icon_value=custom_icons["app_logo"].icon_id)
        else:
            self.layout.label(text="", icon='CON_CAMERASOLVER')

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        main = get_main_module()
        if main is None:
            layout.label(text="Light add-on is not initialized", icon='ERROR')
            return

        status = get_server_status()
        server_running = status["running"]

        if not server_running and custom_icons and "app_logo" in custom_icons:
            layout.template_icon(icon_value=custom_icons["app_logo"].icon_id, scale=6.0)

        _draw_received_update(layout)
        _draw_mode_selector(layout, scene, enabled=not server_running)

        server_box = layout.box()
        server_col = server_box.column(align=True)
        if server_running:
            server_col.label(text="LIGHT SERVER ONLINE", icon='WORLD')
            address_box = server_col.box()
            address_col = address_box.column(align=True)
            address_col.scale_y = 1.35
            address_col.label(text=f"IP: {status['ip']}", icon='NETWORK_DRIVE')
            address_col.label(text=f"PORT: {scene.udp_port_light}", icon='PLUGIN')
            address_col.label(
                text="Connected" if status["connected"] else "Waiting for app",
                icon='CHECKMARK' if status["connected"] else 'TIME',
            )
            stop = server_col.row()
            stop.scale_y = 1.6
            stop.alert = True
            stop.operator("bcc_light.udp_server_stop_light", text="Stop Light Server", icon='SNAP_FACE')
        else:
            server_col.label(text="Light Server", icon='INFO')
            server_col.prop(scene, "udp_port_light", text="Port")
            start = server_col.row()
            start.scale_y = 1.6
            start.operator("bcc_light.udp_server_start_light", text="Start Light Server", icon='PLAY')

        info_box = layout.box()
        info_col = info_box.column(align=True)
        info_col.label(text="Manual app connection", icon='INFO')
        info_col.label(text="Enter the highlighted IP and port in the app.")
        info_col.label(text="Streaming is not included in the Light edition.")

        if server_running:
            _draw_settings(layout, context)

        if main.recording:
            recording_box = layout.box()
            recording_box.column(align=True).label(text="Recording active", icon='RECORD_ON')

        if main.baking_in_progress:
            baking_box = layout.box()
            baking_box.column(align=True).label(
                text=f"Baking in progress: {main.baking_progress:.2f}%",
                icon='KEYTYPE_KEYFRAME_VEC',
            )

        if server_running:
            _draw_debug_controls(layout, context, main)

        _draw_update_status(layout)
        draw_github_updates(layout, "bcc_light.check_addon_updates_light", "bcc_light.open_addon_releases_light")

        about = layout.box().column(align=True)
        about.label(text=f"Light version: {main.VERSION}", icon='INFO')
        about.label(text=f"Author: {main.AUTHOR}")


custom_icons = None
panel_classes = (BCC_PT_udp_server_LIGHT,)


def register_panels():
    global custom_icons
    custom_icons = bpy.utils.previews.new()
    logo_path = os.path.join(os.path.dirname(__file__), "images", "app_logo.png")
    if os.path.exists(logo_path):
        custom_icons.load("app_logo", logo_path, 'IMAGE')
    for cls in panel_classes:
        bpy.utils.register_class(cls)


def unregister_panels():
    global custom_icons
    for cls in reversed(panel_classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    if custom_icons:
        try:
            bpy.utils.previews.remove(custom_icons)
        except Exception:
            pass
        custom_icons = None
