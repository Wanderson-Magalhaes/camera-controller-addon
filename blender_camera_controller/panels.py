###############################################################################
# Camera Controller - Panels Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import bpy
import bpy.utils.previews
import os
import platform
from .server import get_server_status
from .qr_code_generator import get_qr_code_info
from .streaming_manager import (
    get_streaming_status,
)
from . import streaming_manager
from . import object_control_mode
from . import update_manager

# Import viewport capture functions for camera streaming UI
try:
    from .blender_viewport_capture import is_camera_view
    VIEWPORT_UI_AVAILABLE = True
except ImportError:
    VIEWPORT_UI_AVAILABLE = False

# Import centralized module access
from .module_access import get_main_module

IS_WINDOWS = platform.system() == 'Windows'

# Panel for Camera Controller using custom prefix

def main_module_for_panel():
    try:
        from .module_access import get_main_module
        return get_main_module()
    except Exception:
        return None

def draw_control_mode_selector(layout, scene, enabled=True):
    box = layout.box()
    col = box.column(align=True)
    col.label(text="Control Mode", icon='EMPTY_ARROWS')
    row = col.row(align=True)
    row.enabled = enabled
    op_camera = row.operator(
        "bcc.set_control_mode",
        text="Camera",
        icon='CAMERA_DATA',
        depress=getattr(scene, "bcc_control_mode", "CAMERA") == 'CAMERA',
    )
    op_camera.mode = 'CAMERA'
    op_object = row.operator(
        "bcc.set_control_mode",
        text="Object",
        icon='OBJECT_DATA',
        depress=getattr(scene, "bcc_control_mode", "CAMERA") == 'OBJECT',
    )
    op_object.mode = 'OBJECT'
    if not enabled:
        alert_col = col.column(align=True)
        alert_switch_box = alert_col.box()
        alert_switch_col = alert_switch_box.column(align=True)
        alert_switch_col.alert = True
        alert_switch_col.label(text="Stop server to switch", icon='ERROR')


def draw_streaming_codec_settings(layout, scene, active):
    """Codec selector; H.264 options and live status only when H.264 is chosen."""
    codec_row = layout.row(align=True)
    codec_row.prop(scene, "streaming_codec", text="Codec")
    if getattr(scene, "streaming_codec", "MJPEG") != "H264":
        return
    h264_box = layout.box()
    h264_col = h264_box.column(align=True)
    if not active:
        hint = h264_col.column(align=True)
        hint.scale_y = 0.8
        try:
            from . import video_stream
            has_engine = video_stream.find_native_streamer() is not None
            tag = video_stream.platform_tag()
        except Exception:
            has_engine, tag = False, "this system"
        if has_engine:
            hint.label(text="Size, bitrate and encoder are set automatically.", icon='INFO')
        elif tag.startswith("linux"):
            # On purpose: no H.264 encoder can be shipped for Linux (patent licensing).
            hint.alert = True
            hint.label(text="H.264 is not available on Linux: the phone uses MJPEG.", icon='ERROR')
        else:
            hint.alert = True
            hint.label(text=f"No native engine for {tag}: phone uses MJPEG.", icon='ERROR')
        hint.label(text="App falls back to MJPEG if it cannot play H.264.")
        return
    try:
        from .streaming_manager import get_streaming_video_status
        status = get_streaming_video_status() or {}
    except Exception:
        status = {}
    status_col = h264_col.column(align=True)
    status_col.scale_y = 0.8
    state = status.get("state", "off")
    if state == "probing":
        status_col.label(text=status.get("message") or "Detecting encoders...", icon='TIME')
    elif state == "error":
        status_col.alert = True
        status_col.label(text="H.264 unavailable, phone uses MJPEG", icon='ERROR')
        status_col.label(text=str(status.get("message", ""))[:90])
    elif state == "ready":
        stats = status.get("stats") or {}
        encoder_name = stats.get("encoder") or status.get("message", "")
        status_col.label(text=f"Native: {encoder_name}", icon='CHECKMARK')
        if status.get("subscribed"):
            status_col.label(
                text=(
                    f"{stats.get('width', 0)}x{stats.get('height', 0)}  "
                    f"{stats.get('fps', 0):.0f} FPS  {stats.get('kbps', 0) / 1000:.1f} Mbit/s  "
                    f"encode {stats.get('encode_ms', 0):.1f} ms"
                )
            )
            client = status.get("client") or {}
            if client:
                status_col.label(
                    text=(
                        f"Phone: {client.get('fps', 0):.0f} FPS  decode {client.get('decode_ms', 0):.1f} ms  "
                        f"lost {client.get('lost', 0)}  recovered {client.get('recovered', 0)}"
                    )
                )
        else:
            status_col.label(text="Waiting for the app's native player")
        if stats.get("last_error"):
            status_col.alert = True
            status_col.label(text=str(stats["last_error"])[:90])


def draw_capture_backend_status(layout, scene, streaming_status):
    backend_row = layout.row(align=True)
    backend_row.prop(scene, "streaming_capture_backend", text="Capture")
    active = streaming_status.get('capture_backend')
    if not active:
        return
    reason = streaming_status.get('capture_fallback_reason')
    status_col = layout.column(align=True)
    status_col.scale_y = 0.8
    if reason:
        status_col.label(text=f"Capturing with {active} (DXGI unavailable)", icon='INFO')
        status_col.label(text=reason)
    else:
        status_col.label(text=f"Capturing with {active}", icon='CHECKMARK')


def draw_received_addon_update(col, state, install_operator, discard_operator):
    """Ask before installing a package the app sent: it replaces this add-on's code.

    A new patch keeps connecting to the app, so it is offered quietly; a new X.Y is required.
    The provenance warning stays in both, since the sender picks the version it announces.
    """
    version = state['received_version']
    required = state.get('received_kind') != update_manager.UPDATE_KIND_OPTIONAL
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
    install_row.operator(install_operator, text=f"Install v{version}", icon='CHECKMARK')
    row.operator(discard_operator, text="Discard", icon='X')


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


def draw_addon_update_box(layout):
    """Render the status of an update sent by the app, state by state."""
    state = update_manager.get_ui_state()
    phase = state["phase"]
    if phase not in {
        update_manager.PHASE_INSTALLING,
        update_manager.PHASE_RELOADING,
        update_manager.PHASE_UPDATE_COMPLETED,
        update_manager.PHASE_PACKAGE_RECEIVED,
        update_manager.PHASE_ERROR,
    }:
        return

    box = layout.box()
    col = box.column(align=True)

    if phase == update_manager.PHASE_PACKAGE_RECEIVED:
        draw_received_addon_update(
            col,
            state,
            "bcc.install_received_addon_update",
            "bcc.discard_received_addon_update",
        )
    elif phase == update_manager.PHASE_INSTALLING:
        col.label(text=state["message"], icon='PREFERENCES')
    elif phase == update_manager.PHASE_RELOADING:
        col.label(text=state["message"], icon='FILE_REFRESH')
    elif phase == update_manager.PHASE_UPDATE_COMPLETED:
        col.label(text=state["message"], icon='CHECKMARK')
    elif state["message"] == update_manager.RESTART_MESSAGE:
        col.label(text=update_manager.RESTART_LINES[0], icon='CHECKMARK')
        restart_row = col.row()
        restart_row.alert = True
        restart_row.label(text=update_manager.RESTART_LINES[1], icon='FILE_REFRESH')
    else:
        error_col = col.column(align=True)
        error_col.alert = True
        error_col.label(text=state["message"], icon='ERROR')


def draw_object_settings(col_settings, context):
    scene = context.scene
    controlled_obj = object_control_mode.get_controlled_object(scene)
    reference_camera = object_control_mode.get_reference_camera(scene)
    server_running = get_server_status().get("running", False)

    container = col_settings.column()
    setup_col = container.column()
    step1_box = setup_col.box()
    step1_col = step1_box.column(align=True)
    step1_col.label(text="Step 1 - Controlled Object", icon='OBJECT_DATA')
    controlled_object_box = step1_col.box()
    controlled_object_col = controlled_object_box.column(align=True)
    controlled_object_col.label(text="Controlled Object")
    controlled_object_col.prop(scene, "bcc_object_controlled_object", text="")
    if controlled_obj:
        step1_col.label(text=f"Controlling: {controlled_obj.name}", icon='CHECKMARK')
        step1_col.label(text=f"Type: {controlled_obj.type}", icon='INFO')
    else:
        step1_col.alert = True
        step1_col.label(text="First, select an object that will be controlled.", icon='ERROR')
        if server_running:
            step1_col.label(text="Object motion is paused.", icon='PAUSE')

    step2_box = setup_col.box()
    step2_col = step2_box.column(align=True)
    step2_col.enabled = controlled_obj is not None
    step2_col.label(text="Step 2 - Reference Camera", icon='CAMERA_DATA')
    reference_camera_box = step2_col.box()
    reference_camera_col = reference_camera_box.column(align=True)
    reference_camera_col.label(text="Reference Camera")
    reference_camera_col.prop(scene, "bcc_object_reference_camera", text="")
    if controlled_obj:
        if reference_camera:
            camera_source = "Manual" if getattr(scene, "bcc_object_reference_camera", None) else "Active Scene Camera"
            step2_col.label(text=f"Using: {reference_camera.name} ({camera_source})", icon='CHECKMARK')
        else:
            step2_col.label(text="No reference camera available.", icon='ERROR')
        step2_col.operator("bcc.update_object_dynamic_axes", text="Refresh Reference Axes", icon='FILE_REFRESH')
    else:
        step2_col.label(text="Choose the controlled object first.", icon='INFO')

    col_settings.operator("bcc.reset_active_rotation", text="Reset Rotation", icon='LOOP_BACK')
    col_settings.operator("bcc.reset_active_position", text="Reset Position", icon='LOOP_BACK')
    col_settings.prop(scene, "bcc_object_lock_height", text="Lock Height", icon='LOCKED')
    if scene.bcc_object_lock_height:
        col_settings.prop(scene, "bcc_object_locked_height", text="Locked Height (Z)")
    col_settings.prop(scene, "bcc_object_acceleration_factor", text="Walk Acceleration")
    col_settings.prop(scene, "bcc_object_world_tracking_scale", text="World Tracking Acceleration")
    col_settings.prop(scene, "bcc_object_keyframe_threshold", text="Keyframe Threshold")

    col_settings.separator()
    box_smooth = col_settings.box()
    col_smooth = box_smooth.column(align=True)
    col_smooth.prop(scene, "bcc_object_smooth_enabled", text="Enable Smooth Filtering", toggle=True)
    if scene.bcc_object_smooth_enabled:
        col_smooth.label(text="Smooth Filter Parameters:")
        col_smooth.prop(scene, "bcc_object_smooth_min_cutoff", text="Min Cutoff (Hz)")
        col_smooth.prop(scene, "bcc_object_smooth_beta", text="Beta (Speed)")
        col_smooth.separator()
        col_smooth.label(text="Lower Min Cutoff = More Smoothing", icon='INFO')
        col_smooth.label(text="Higher Beta = More Responsive", icon='INFO')

    col_settings.separator()
    drive_box = col_settings.box()
    drive_col = drive_box.column(align=True)
    drive_col.label(text="Drive Mode", icon='AUTO')
    drive_col.prop(scene, "bcc_object_drive_mode", text="Enable Drive Mode", toggle=True)
    if scene.bcc_object_drive_mode:
        drive_col.prop(scene, "bcc_object_realistic_steering", text="Realistic Steering", toggle=True)
        drive_col.prop(scene, "bcc_object_steering_sensitivity", text="Steering Sensitivity")
        physics_box = drive_col.box()
        physics_col = physics_box.column(align=True)
        physics_col.label(text="Car Physics", icon='PHYSICS')
        physics_col.prop(scene, "bcc_object_car_wheelbase", text="Wheelbase")
        physics_col.prop(scene, "bcc_object_max_steering_angle", text="Max Steering Angle")
        physics_col.label(text=f"Current: {scene.bcc_object_max_steering_angle:.1f} deg")
        steering_box = drive_col.box()
        steering_col = steering_box.column(align=True)
        steering_col.label(text="Steering Angle (for drivers)", icon='DRIVER')
        steering_col.prop(scene, "bcc_object_steering_angle", text="Current", slider=True)
        steering_col.operator("bcc.reset_object_steering", text="Reset Steering", icon='LOOP_BACK')
        steering_col.label(text="Driver Path:", icon='INFO')
        steering_col.label(text="bpy.context.scene.bcc_object_steering_angle")

    col_settings.separator()
    box_butterworth = col_settings.box()
    col_butterworth = box_butterworth.column(align=True)
    col_butterworth.label(text="After Bake", icon='MOD_SMOOTH')
    col_butterworth.prop(scene, "bcc_object_auto_butter_smooth", text="Auto Smooth Keyframes", toggle=True)
    if scene.bcc_object_auto_butter_smooth:
        col_butterworth.prop(scene, "bcc_object_butterworth_factor", text="Butterworth Factor")

    col_settings.separator()
    box_location = col_settings.box()
    col_location = box_location.column(align=True)
    col_location.label(text="Location Keyframes:", icon='KEY_HLT')
    row_location = col_location.row(align=True)
    row_location.operator("bcc.insert_location_keyframe", text="Insert Keyframe", icon='KEYFRAME')
    row_location.operator("bcc.delete_location_keyframe", text="Delete Keyframe", icon='KEY_DEHLT')

    box_delete = col_settings.box()
    col_delete = box_delete.column(align=True)
    col_delete.label(text="Delete Keyframes:", icon='INFO')
    row_delete = box_delete.row(align=True)
    row_delete.operator("bcc.delete_keyframes_modal", text="Left", icon='PREV_KEYFRAME').side = 'left'
    row_delete.operator("bcc.delete_keyframes_modal", text="All", icon='TRASH').side = 'all'
    row_delete.operator("bcc.delete_keyframes_modal", text="Right", icon='NEXT_KEYFRAME').side = 'right'


def draw_phone_pairing(layout, scene):
    """The two ways to pair a phone: the QR code, or the PIN after typing the address."""
    qr_info = get_qr_code_info()
    col = layout.box().column(align=True)
    if qr_info['available']:
        col.label(text="Connect with your phone:", icon='INFO')
        col.template_icon(icon_value=qr_info['icon_id'], scale=8.0)
    else:
        col.label(text="QR Code not available", icon='ERROR')
        if qr_info.get('error'):
            col.label(text=qr_info['error'])
    if scene.debug_mode or not qr_info['available']:
        col.operator("bcc.regenerate_qr_code", text="Generate QR Code", icon='FILE_REFRESH')

    main = main_module_for_panel()
    pin_pairing = getattr(main, "pin_pairing", None)
    if pin_pairing is not None:
        pin = pin_pairing.pin
        pin_col = col.box().column(align=True)
        pin_col.label(
            text="Or enter this PIN in the app:" if qr_info['available'] else "Enter this PIN in the app:",
            icon='KEYINGSET')
        row = pin_col.box().row()
        row.alignment = 'CENTER'
        row.scale_y = 1.2
        row.label(text=f"{pin[:3]}  {pin[3:]}")

    secure_col = col.column(align=True)
    secure_col.scale_y = 0.9
    session = getattr(main, "control_session", None)
    if session is not None and session.secure_active():
        secure_col.label(text="Phone connected securely", icon='LOCKED')
    secure_col.label(text="Pair only once per phone.", icon='INFO')
    secure_col.operator("bcc.forget_paired_phones", text="Forget Paired Phones", icon='UNLINKED')


class BCC_PT_udp_server(bpy.types.Panel):
    bl_label = "Camera Controller"
    bl_idname = "BCC_PT_udp_server"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Camera Controller'

    def draw_header(self, context):
        if custom_icons and "app_logo" in custom_icons:
            self.layout.label(text="", icon_value=custom_icons["app_logo"].icon_id)
        else:
            self.layout.label(text="", icon='CON_CAMERASOLVER')


    def draw(self, context):
        layout = self.layout
        scene = context.scene
        
        # Import here to avoid circular imports
        main = get_main_module()
        
        # Check if main module is available
        if main is None:
            layout.label(text="Addon not properly initialized", icon='ERROR')
            return
        
        # Check if dependency installation is running
        if main.dependency_check_running and not main.dependency_check_complete:
            # Show installation progress
            box = layout.box()
            col = box.column(align=True)
            col.label(text="Installing Dependencies...", icon='PREFERENCES')
            
            # Progress information
            progress = main.dependency_installation_progress
            total = main.dependency_installation_total
            percentage = (progress / total * 100) if total > 0 else 0
            
            col.label(text=f"Progress: {progress}/{total}", icon='SORTTIME')
            
            # Progress bar visualization
            progress_box = col.box()
            progress_col = progress_box.column(align=True)
            progress_col.scale_y = 0.8
            
            # Progress percentage using FloatProperty
            progress_col.label(text="Installation Progress:", icon='TIME')
            progress_row = progress_col.row()
            progress_row.enabled = False  # Disable user interaction
            progress_row.prop(scene, "dependency_installation_progress", text="", slider=True)
            
            # Current module being installed
            if main.dependency_installation_current_module:
                progress_col.separator(factor=0.5)
                if main.dependency_installation_current_module == "Complete":
                    progress_col.label(text="✓ Installation Complete", icon='CHECKMARK')
                elif main.dependency_installation_current_module.startswith("Error:"):
                    progress_col.label(text=main.dependency_installation_current_module, icon='ERROR')
                else:
                    progress_col.label(text=f"Installing: {main.dependency_installation_current_module}")

            installation_detail = getattr(main, "dependency_installation_detail", "")
            if installation_detail:
                progress_col.label(text=installation_detail, icon='INFO')

            if platform.system() == 'Darwin':
                progress_col.separator(factor=0.5)
                progress_col.label(text="macOS: please wait for the first installation to finish.", icon='TIME')
                progress_col.label(text="Do not close Blender during this process.", icon='LOCKED')
            
            # Add some space
            layout.separator()
            
            # Show ABOUT section even during installation
            box = layout.box()
            col = box.column(align=True)
            col.label(text="ABOUT:", icon='INFO')
            col.label(text=f"Version: {main.VERSION} - {main.SUFFIX.capitalize()}" if main.SUFFIX else f"Version: {main.VERSION}")
            col.label(text=f"Author: {main.AUTHOR}")

            col_btns = col.column(align=True)
            col_btns.scale_y = 1.2
            col_btns.operator("bcc.show_help", text="Show Help & Instructions", icon='HELP')
            open_docs = col_btns.operator("wm.url_open", text="Open Online Documentation", icon='URL')
            open_docs.url = main.ADDON_ONLINE_DOCUMENTATION_URL
            
            # Exit early - don't show the rest of the interface during installation
            return
        
        # Normal interface when not installing
        # Get server status
        server_status = get_server_status()
        server_running = server_status['running']
        server_ip = server_status['ip']
        server_port = context.scene.udp_port
        current_fps = server_status['fps']
        last_received_time = server_status['last_received']

        if not server_running:
            col_welcome = layout.column(align=True)
            # Display the application logo if available
            if custom_icons and "app_logo" in custom_icons:
                col_welcome.template_icon(icon_value=custom_icons["app_logo"].icon_id, scale=6.0)
            draw_addon_update_box(layout)
            draw_github_updates(layout, "bcc.check_addon_updates", "bcc.open_addon_releases")
        elif update_manager.get_ui_state()["phase"] in {
            update_manager.PHASE_RELOADING,
            update_manager.PHASE_UPDATE_COMPLETED,
            update_manager.PHASE_PACKAGE_RECEIVED,
            update_manager.PHASE_ERROR,
        }:
            draw_addon_update_box(layout)

        draw_control_mode_selector(layout, scene, enabled=not server_running)
        
        box = layout.box()
        col = box.column(align=True)
        connection_status = "Connected" if server_status['connected'] else "Disconnected"

        if server_running:
            row_server_header = col.row(align=False)
            row_server_header.label(text="Server Online", icon='WORLD')
            row_server_header.prop(
                scene, "bcc_section_server_expanded",
                text="",
                icon='TRIA_DOWN' if scene.bcc_section_server_expanded else 'TRIA_UP',
                emboss=True
            )
            row = col.row(align=True)
            row.scale_y = 2.0
            row.operator("bcc.udp_server_stop", text="Stop Server", icon='SNAP_FACE')
            
            if scene.bcc_section_server_expanded:
                draw_phone_pairing(col, scene)

                box_server = col.box()
                col_server = box_server.column(align=True)
                col_server.label(text=f"Server Running on:")
                col_server.label(text=f"IP: {server_ip}", icon='WORLD')
                col_server.label(text=f"Port: {server_port}", icon='PLUGIN')
                col_server.label(text=f"Client Status: {connection_status}")
                col_server.label(text=f"Packets/s: {current_fps}")

            # Camera Streaming box - smart viewport streaming
            streaming_available = bool(streaming_manager.STREAMING_AVAILABLE)

            # Camera Constraint Warning box
            active_camera = context.scene.camera
            if not object_control_mode.is_object_mode(scene) and active_camera and active_camera.constraints:
                box_constraint_warn = layout.box()
                col_constraint_warn = box_constraint_warn.column(align=True)

                # Title sub-box
                box_constraint_title = col_constraint_warn.box()
                box_constraint_title.label(text="Camera Constraint Detected:", icon='ERROR')

                # Warning message
                col_constraint_warn.alert = True
                col_constraint_warn.separator(factor=0.5)
                col_constraint_warn.scale_y = 0.8
                col_constraint_warn.label(text=" A constraint is active on the camera.")
                col_constraint_warn.label(text=" Constraints can interfere with the")
                col_constraint_warn.label(text=" location or rotation controlled by")
                col_constraint_warn.label(text=" this addon, causing unexpected behavior.")
                col_constraint_warn.label(text=" It is recommended to avoid using them.")
                col_constraint_warn.label(text=" If you do, make sure you know what")
                col_constraint_warn.label(text=" you are doing.")

            if streaming_available:
                box_streaming = layout.box()
                col_streaming = box_streaming.column(align=True)
                row_streaming_header = col_streaming.row(align=False)
                row_streaming_header.label(text="Camera Streaming:", icon='CAMERA_DATA')
                row_streaming_header.prop(
                    scene, "bcc_section_streaming_expanded",
                    text="",
                    icon='TRIA_DOWN' if scene.bcc_section_streaming_expanded else 'TRIA_UP',
                    emboss=True
                )
                
                streaming_status = get_streaming_status()
                streaming_running = streaming_status['running']

                in_camera_view = True
                if VIEWPORT_UI_AVAILABLE:
                    in_camera_view = is_camera_view(context)

                if scene.bcc_section_streaming_expanded:
                    manual_fallback = getattr(scene, 'streaming_use_manual_fallback', False)
                    auto_valid = getattr(scene, 'streaming_auto_valid', False)
                    auto_status = getattr(scene, 'streaming_auto_status', "")
                    selected_monitor_id = getattr(scene, 'streaming_selected_monitor', 0)
                    crop_width = getattr(scene, 'streaming_crop_width', 0)
                    crop_height = getattr(scene, 'streaming_crop_height', 0)

                    from .crop_config_server import get_config_server_status
                    config_status = get_config_server_status()
                    config_running = config_status['running']

                    if not in_camera_view:
                        alert_box = col_streaming.box()
                        alert_col = alert_box.column(align=True)
                        alert_col.alert = True
                        alert_col.label(text="Camera View required!", icon='ERROR')
                        if context.scene.camera:
                            camera_row = alert_col.row()
                            camera_row.scale_y = 1.3
                            camera_row.operator("bcc.enter_camera_view", text="Enter Camera View", icon='VIEW_CAMERA')
                        else:
                            alert_col.label(text="No active camera in scene", icon='ERROR')

                    elif not streaming_running:
                        if not manual_fallback:
                            if auto_valid and crop_width > 0 and crop_height > 0:
                                crop_box = col_streaming.box()
                                crop_col = crop_box.column(align=True)
                                crop_x = getattr(scene, 'streaming_crop_x', 0)
                                crop_y = getattr(scene, 'streaming_crop_y', 0)
                                crop_col.label(text=f"Detected Display: {selected_monitor_id}", icon='DESKTOP')
                                crop_col.label(text=f"Auto Crop: {crop_width}x{crop_height} at ({crop_x},{crop_y})")

                        manual_settings_box = col_streaming.box()
                        manual_settings_col = manual_settings_box.column(align=True)
                        manual_settings_col.prop(scene, "streaming_use_manual_fallback", text="Use Manual Settings")

                        if manual_fallback or config_running:
                            manual_box = manual_settings_col.box()
                            manual_col = manual_box.column(align=True)
                            manual_col.label(text="Manual Setup", icon='TOOL_SETTINGS')

                            if selected_monitor_id == 0:
                                row_setup = manual_col.row(align=True)
                                row_setup.scale_y = 1.3
                                row_setup.operator("bcc.monitor_setup", text="Select Display", icon='RESTRICT_VIEW_ON')
                            else:
                                manual_col.label(text=f"Display {selected_monitor_id} selected", icon='DESKTOP')
                                if crop_width > 0 and crop_height > 0:
                                    crop_x = getattr(scene, 'streaming_crop_x', 0)
                                    crop_y = getattr(scene, 'streaming_crop_y', 0)
                                    manual_col.label(text=f"Crop: {crop_width}x{crop_height} at ({crop_x},{crop_y})", icon='BORDERMOVE')

                                change_row = manual_col.row(align=True)
                                change_row.operator("bcc.monitor_setup", text="Change Display", icon='RESTRICT_VIEW_OFF')

                                if not config_running:
                                    port_row = manual_col.row(align=True)
                                    port_row.prop(scene, "streaming_config_port", text="Config Port")
                                    browser_row = manual_col.row(align=True)
                                    browser_row.prop(scene, "streaming_auto_open_browser", text="Auto Open Browser")
                                    config_row = manual_col.row(align=True)
                                    config_row.scale_y = 1.3
                                    config_row.operator("bcc.launch_crop_config", text="Open Manual Crop Server", icon='WORLD')
                                else:
                                    from .utils import get_local_ip
                                    server_ip = get_local_ip()
                                    config_url = f"http://{server_ip}:{config_status['port']}/settings"
                                    manual_col.label(text="Manual crop server running", icon='CHECKMARK')
                                    manual_col.label(text=f"{config_url}", icon='URL')
                                    config_row = manual_col.row(align=True)
                                    config_row.operator("bcc.update_crop_screenshot", text="Update Screenshot", icon='FILE_REFRESH')
                                    config_row2 = manual_col.row(align=True)
                                    config_row2.operator("bcc.open_crop_config", text="Open Crop Settings", icon='URL')
                                    stop_row = manual_col.row(align=True)
                                    stop_row.scale_y = 1.3
                                    stop_row.alert = True
                                    stop_row.operator("bcc.stop_crop_config", text="Stop Configuration Server", icon='SNAP_FACE')

                        port_row = col_streaming.row(align=True)
                        port_row.prop(scene, "streaming_port", text="Stream Port")

                        draw_streaming_codec_settings(col_streaming, scene, active=False)
                        quality_row = col_streaming.row(align=True)
                        quality_row.prop(scene, "streaming_jpeg_quality", text="JPEG Quality")
                        if IS_WINDOWS:
                            backend_row = col_streaming.row(align=True)
                            backend_row.prop(scene, "streaming_capture_backend", text="Capture")

                        start_row = col_streaming.row(align=True)
                        start_row.scale_y = 1.5
                        start_row.operator("bcc.streaming_start", text="Start Streaming", icon='PLAY')

                    else:
                        if not manual_fallback and auto_valid and crop_width > 0 and crop_height > 0:
                            crop_box = col_streaming.box()
                            crop_col = crop_box.column(align=True)
                            crop_x = getattr(scene, 'streaming_crop_x', 0)
                            crop_y = getattr(scene, 'streaming_crop_y', 0)
                            crop_col.label(text=f"Detected Display: {selected_monitor_id}", icon='DESKTOP')
                            crop_col.label(text=f"Auto Crop: {crop_width}x{crop_height} at ({crop_x},{crop_y})")

                        manual_settings_box = col_streaming.box()
                        manual_settings_col = manual_settings_box.column(align=True)
                        manual_settings_col.prop(scene, "streaming_use_manual_fallback", text="Use Manual Settings")

                        if not manual_fallback and not config_running:
                            settings_box = col_streaming.box()
                            settings_col = settings_box.column(align=True)
                            settings_col.label(text="Settings", icon='PREFERENCES')
                            settings_col.prop(scene, "streaming_inner_crop_px")

                        if manual_fallback or config_running:
                            manual_box = manual_settings_col.box()
                            manual_col = manual_box.column(align=True)
                            manual_col.label(text="Manual Setup", icon='TOOL_SETTINGS')

                            if selected_monitor_id == 0:
                                row_setup = manual_col.row(align=True)
                                row_setup.scale_y = 1.3
                                row_setup.operator("bcc.monitor_setup", text="Select Display", icon='RESTRICT_VIEW_ON')
                            else:
                                manual_col.label(text=f"Display {selected_monitor_id} selected", icon='DESKTOP')
                                if crop_width > 0 and crop_height > 0:
                                    crop_x = getattr(scene, 'streaming_crop_x', 0)
                                    crop_y = getattr(scene, 'streaming_crop_y', 0)
                                    manual_col.label(text=f"Crop: {crop_width}x{crop_height} at ({crop_x},{crop_y})", icon='BORDERMOVE')

                                change_row = manual_col.row(align=True)
                                change_row.operator("bcc.monitor_setup", text="Change Display", icon='RESTRICT_VIEW_OFF')

                                if not config_running:
                                    port_row = manual_col.row(align=True)
                                    port_row.prop(scene, "streaming_config_port", text="Config Port")
                                    browser_row = manual_col.row(align=True)
                                    browser_row.prop(scene, "streaming_auto_open_browser", text="Auto Open Browser")
                                    config_row = manual_col.row(align=True)
                                    config_row.scale_y = 1.3
                                    config_row.operator("bcc.launch_crop_config", text="Open Manual Crop Server", icon='WORLD')
                                else:
                                    from .utils import get_local_ip
                                    server_ip = get_local_ip()
                                    config_url = f"http://{server_ip}:{config_status['port']}/settings"
                                    manual_col.label(text="Manual crop server running", icon='CHECKMARK')
                                    manual_col.label(text=f"{config_url}", icon='URL')
                                    config_row = manual_col.row(align=True)
                                    config_row.operator("bcc.update_crop_screenshot", text="Update Screenshot", icon='FILE_REFRESH')
                                    config_row2 = manual_col.row(align=True)
                                    config_row2.operator("bcc.open_crop_config", text="Open Crop Settings", icon='URL')
                                    stop_row = manual_col.row(align=True)
                                    stop_row.scale_y = 1.3
                                    stop_row.alert = True
                                    stop_row.operator("bcc.stop_crop_config", text="Stop Configuration Server", icon='SNAP_FACE')

                        warning_box = col_streaming.box()
                        warning_col = warning_box.column(align=True)
                        warning_col.label(text="Streaming Warning Overlay", icon='ERROR')
                        warning_col.prop(
                            scene,
                            "streaming_show_resolution_warning",
                            text="Show Resolution Warning",
                            toggle=True,
                        )

                        streaming_box = col_streaming.box()
                        streaming_col = streaming_box.column(align=True)
                        streaming_col.label(text="Camera Streaming Active", icon='RADIOBUT_ON')
                        streaming_col.label(text=f"{str(streaming_status['url']).split('?')[0]}", icon='URL')
                        streaming_col.label(text=f"Capture FPS: {streaming_status['fps']:.1f}", icon='TIME')
                        streaming_col.label(text=f"MJPEG FPS: {streaming_status['mjpeg_fps']:.1f}", icon='OUTLINER_DATA_CAMERA')
                        streaming_col.label(text=f"Active Clients: {streaming_status['clients']}", icon='USER')

                        status_box = streaming_col.box()
                        status_col = status_box.column(align=True)
                        status_col.scale_y = 0.8
                        if manual_fallback:
                            status_col.label(text="Manual settings enabled.", icon='TOOL_SETTINGS')
                        if auto_status and not manual_fallback:
                            status_col.label(text=auto_status, icon='INFO')

                        row_controls = streaming_col.row(align=True)
                        row_controls.operator("bcc.streaming_open_browser", text="Open Browser", icon='URL')
                        row_controls.operator("bcc.streaming_copy_link", text="Copy Link", icon='COPYDOWN')
                        draw_streaming_codec_settings(streaming_col, scene, active=True)
                        quality_row = streaming_col.row(align=True)
                        quality_row.prop(scene, "streaming_jpeg_quality", text="JPEG Quality")
                        if IS_WINDOWS:
                            draw_capture_backend_status(streaming_col, scene, streaming_status)
                        row_controls2 = streaming_col.row(align=True)
                        row_controls2.scale_y = 1.5
                        row_controls2.alert = True
                        row_controls2.operator("bcc.streaming_stop", text="Stop", icon='SNAP_FACE')
            else:
                # Show streaming unavailable message - but allow dynamic reload
                box_streaming = layout.box()
                col_streaming = box_streaming.column(align=True)
                col_streaming.label(text="Camera Streaming: Unavailable", icon='ERROR')
                col_streaming.label(text="Missing Flask dependencies")
                col_streaming.label(text="Dependencies installing automatically...", icon='INFO')
                
                # Action buttons
                row_buttons = col_streaming.row(align=True)
                row_buttons.operator("bcc.streaming_reload", text="Try Enable Streaming", icon='FILE_REFRESH')
                row_buttons.operator("bcc.streaming_diagnose", text="Diagnose", icon='CONSOLE')
                
            # Add Learn How to Use button
            row_help = col_streaming.row(align=True)
            row_help.scale_y = 1.2
            row_help.operator("bcc.show_streaming_help", text="Learn How to Use", icon='HELP')

            box_settings = layout.box()
            col_settings = box_settings.column(align=True)
            row_settings_header = col_settings.row(align=False)
            row_settings_header.label(text="Settings:", icon='PRESET')
            row_settings_header.prop(
                scene, "bcc_section_settings_expanded",
                text="",
                icon='TRIA_DOWN' if scene.bcc_section_settings_expanded else 'TRIA_UP',
                emboss=True
            )
            if scene.bcc_section_settings_expanded:
                record_box = col_settings.box()
                record_col = record_box.column(align=True)
                record_col.label(text="Recording Telemetry", icon='TIME')
                record_col.prop(
                    scene,
                    "recording_telemetry_enabled",
                    text="Show record warnings",
                    toggle=True,
                )
                record_channels_box = col_settings.box()
                record_channels_col = record_channels_box.column(align=True)
                record_channels_col.label(text="Recording Channels", icon='KEY_HLT')
                record_channels_col.prop(scene, "record_location_enabled", text="Location", toggle=True)
                record_channels_col.prop(scene, "record_rotation_enabled", text="Rotation", toggle=True)
                if object_control_mode.is_object_mode(scene):
                    draw_object_settings(col_settings, context)
                else:
                    col_settings.operator("bcc.reset_camera", text="Reset Rotation", icon='LOOP_BACK')
                    col_settings.operator("bcc.reset_position", text="Reset Position", icon='LOOP_BACK')
                        
                    col_settings.prop(scene, "lock_height", text="Lock Height", icon='LOCKED')
                    if scene.lock_height:
                        col_settings.prop(scene, "locked_height", text="Locked Height (Z)")
                    col_settings.prop(scene, "lock_horizon", text="Lock Horizon", icon='ORIENTATION_VIEW')
                    col_settings.prop(scene, "acceleration_factor", text="Acceleration Factor")
                    col_settings.prop(scene, "world_tracking_scale", text="World Tracking Scale")
                    col_settings.prop(scene, "zoom_factor", text="Zoom Factor", icon='VIEW_CAMERA')
                    from .camera_controller import is_zoom_dirty
                    if is_zoom_dirty():
                        col_reset_zoom = col_settings.row(align=True)
                        col_reset_zoom.scale_y = 1.0
                        col_reset_zoom.alert = True
                        col_reset_zoom.operator("bcc.reset_zoom", text="Reset Zoom", icon='VIEW_CAMERA')
                    col_settings.prop(scene, "keyframe_threshold", text="Keyframe Threshold")
                    # HUD Settings
                    col_settings.separator()
                    box_huds = col_settings.box()
                    col_huds = box_huds.column(align=True)
                    col_huds.prop(scene, "huds_enabled", text="Enable HUDs", toggle=True)
                    if getattr(scene, 'huds_enabled', True):
                        col_huds.prop(scene, "camera_leveler_visible", text="Show Camera Leveler")
                        if getattr(scene, 'camera_leveler_visible', True):
                            col_huds.prop(scene, "camera_leveler_scale", text="Leveler Size")
                        col_huds.prop(scene, "grid_lines_visible", text="Show Grid Lines")
                        if getattr(scene, 'grid_lines_visible', True):
                            grid_box = col_huds.box()
                            grid_col = grid_box.column(align=True)
                            grid_col.label(text="Grid Lines Settings:", icon='GRID')
                            row_h = grid_col.row(align=True)
                            row_h.prop(scene, "grid_horizontal_lines", text="Horizontal Lines")
                            row_v = grid_col.row(align=True)
                            row_v.prop(scene, "grid_vertical_lines", text="Vertical Lines")
                    
                    col_settings.separator()
                    box_smooth = col_settings.box()
                    col_smooth = box_smooth.column(align=True)
                    col_smooth.prop(scene, "smooth_enabled", text="Enable Smooth Filtering", toggle=True)
                    col_smooth.prop(scene, "sync_live_motion_to_animation", text="Sync Live Motion to Animation", toggle=True)
                    if scene.smooth_enabled:
                        col_smooth.label(text="Smooth Filter Parameters:")
                        col_smooth.prop(scene, "smooth_min_cutoff", text="Min Cutoff (Hz)")
                        col_smooth.prop(scene, "smooth_beta", text="Beta (Speed)")
                        col_smooth.separator()
                        col_smooth.label(text="Lower Min Cutoff = More Smoothing", icon='INFO')
                        col_smooth.label(text="Higher Beta = More Responsive", icon='INFO')
                    
                    col_settings.separator()
                    box_butterworth = col_settings.box()
                    col_butterworth = box_butterworth.column(align=True)
                    col_butterworth.label(text="After Bake:", icon='MOD_SMOOTH')
                    col_butterworth.prop(scene, "auto_butter_smooth", text="Auto Smooth Keyframes", toggle=True)
                    if scene.auto_butter_smooth:
                        is_gaussian_available = bpy.app.version >= (5, 0, 0)
                        if is_gaussian_available:
                            row_method = col_butterworth.row(align=True)
                            row_method.prop(scene, "auto_butterworth_smooth", text="Butterworth", toggle=True)
                            row_method.prop(scene, "auto_gaussian_smooth", text="Smooth (Gaussian)", toggle=True)
                            
                            if scene.auto_gaussian_smooth:
                                col_butterworth.label(text="Gaussian Factor:")
                                col_butterworth.prop(scene, "gaussian_factor", text="")
                                if scene.debug_mode:
                                    col_butterworth.operator("bcc.apply_smoothing_test", text="Apply Smoothing Now", icon='MOD_SMOOTH')
                            else:
                                col_butterworth.label(text="Butterworth Factor (Hz):")
                                col_butterworth.prop(scene, "butterworth_factor", text="")
                                col_butterworth.label(text="Lower values smooth more")
                                if scene.debug_mode:
                                    col_butterworth.operator("bcc.apply_smoothing_test", text="Apply Smoothing Now", icon='MOD_SMOOTH')
                        else:
                            col_butterworth.prop(scene, "auto_butterworth_smooth", text="Butterworth", toggle=True)
                            col_butterworth.label(text="Butterworth Factor (Hz):")
                            col_butterworth.prop(scene, "butterworth_factor", text="")
                            col_butterworth.label(text="Lower values smooth more")
                            if scene.debug_mode:
                                col_butterworth.operator("bcc.apply_smoothing_test", text="Apply Smoothing Now", icon='MOD_SMOOTH')
                        if is_gaussian_available:
                            col_butterworth.separator()
                            col_butterworth.prop(
                                scene,
                                "auto_gaussian_smooth_zoom",
                                text="Smooth Zoom (Gaussian 50%)",
                                toggle=True
                            )
                    col_settings.separator()
                    box_location = col_settings.box()
                    col_location = box_location.column(align=True)
                    col_location.label(text="Location Keyframes:", icon='KEY_HLT')
                    row_location = col_location.row(align=True)
                    row_location.operator("bcc.insert_location_keyframe", text="Insert Keyframe", icon='KEYFRAME')
                    row_location.operator("bcc.delete_location_keyframe", text="Delete Keyframe", icon='KEY_DEHLT')
                    box_zoom = col_settings.box()
                    col_zoom = box_zoom.column(align=True)
                    col_zoom.label(text="Zoom / Focal Length Keyframes:", icon='CAMERA_DATA')
                    row_zoom = col_zoom.row(align=True)
                    row_zoom.operator("bcc.insert_zoom_keyframe", text="Insert Keyframe", icon='KEYFRAME')
                    row_zoom.operator("bcc.delete_zoom_keyframe", text="Delete Keyframe", icon='KEY_DEHLT')
                    col_settings.separator()
                    box_delete = col_settings.box()
                    col_delete = box_delete.column(align=True)
                    col_delete.label(text="Delete Keyframes:", icon='INFO')
                    row_delete = box_delete.row(align=True)
                    row_delete.operator("bcc.delete_keyframes_modal", text="Left", icon='PREV_KEYFRAME').side = 'left'
                    row_delete.operator("bcc.delete_keyframes_modal", text="All", icon='TRASH').side = 'all'
                    row_delete.operator("bcc.delete_keyframes_modal", text="Right", icon='NEXT_KEYFRAME').side = 'right'
                    col_settings.separator()
        else:                
            col.label(text="Server Stopped", icon='INFO')
            # Add UDP port setting before the start button
            box_settings = col.box()
            col_settings = box_settings.column(align=True)
            col_settings.label(text="Server Settings:", icon='SETTINGS')
            col_settings.prop(scene, "udp_port", text="Port")
            row = col_settings.row(align=True)
            row.scale_y = 2.0
            row.operator("bcc.udp_server_start", text="Start Server", icon='RESTRICT_INSTANCED_OFF')

        if main.recording:
            box_recording = layout.box()
            col_recording = box_recording.column(align=True)
            col_recording.label(text="Recording active", icon='RECORD_ON')

        if main.baking_in_progress:
            box_baking = layout.box()
            col_baking = box_baking.column(align=True)
            col_baking.label(text=f"Baking in progress: {main.baking_progress:.2f}%", icon='KEYTYPE_KEYFRAME_VEC')

        box = layout.box()
        col = box.column(align=True)
        col.label(text="DEBUG:", icon='INFO')
        # Create a new box specifically for Debug Mode
        box_debug = col.box()
        col_debug = box_debug.column(align=True)
        col_debug.label(text="Debug Controls")
        col_debug.prop(scene, "debug_mode", text="Debug Mode", icon='CONSOLE', toggle=True)
        # If debug is enabled, show an informational label
        if scene.debug_mode:
            overlay_box = col_debug.box()
            overlay_col = overlay_box.column(align=True)
            overlay_col.label(text="Auto Crop Debug Overlay", icon='OUTLINER_DATA_CAMERA')
            overlay_col.prop(
                scene,
                "streaming_auto_crop_debug_overlay",
                text="Show In 3D View",
                toggle=True,
            )

            box = col_debug.box()
            col = box.column(align=True)
            col.label(text="Smooth Camera Playback", icon='INFO')
            col.label(text="Use this to avoid rotation lag")
            col.separator()
            
            if main.custom_playback_active:
                row = col.row(align=True)
                row.operator("bcc.custom_playback_stop", text="Stop Playback", icon='PAUSE')
                col.label(text=f"Current Frame: {int(bpy.context.scene.frame_current)}")
            else:
                row = col.row(align=True)
                row.operator("bcc.custom_playback_start", text="Start Custom Playback", icon='PLAY')
            
            col.separator()
            box_info = col.box()
            col_info = box_info.column(align=True)
            col_info.label(text="Scene Information:")
            col_info.label(text=f"Start: {scene.frame_start} - End: {scene.frame_end}")
            col_info.label(text=f"FPS: {scene.render.fps}/{scene.render.fps_base}")

            # Info
            col_debug.separator()
            box_info = col_debug.box()
            col_win = box_info.column(align=True)
            col_win.label( text="If you are on Windows,", icon='INFO')
            col_win.label( text="disable 'QuickEdit Mode'")
            col_win.label( text="in your console to avoid freezes!")
        
        col.separator()

        box = layout.box()
        col = box.column(align=True)
        # Show version and suffix
        col.label(text="ABOUT:", icon='INFO')
        col.label(text=f"Version: {main.VERSION} - {main.SUFFIX.capitalize()}" if main.SUFFIX else f"Version: {main.VERSION}")
        col.label(text=f"Author: {main.AUTHOR}")

        col_btns = col.column(align=True)
        col_btns.scale_y = 1.2
        col_btns.operator("bcc.show_help", text="Show Help & Instructions", icon='HELP')
        open_docs = col_btns.operator("wm.url_open", text="Open Online Documentation", icon='URL')
        open_docs.url = main.ADDON_ONLINE_DOCUMENTATION_URL
        col.separator()

# Global variable for custom icons
custom_icons = None

# List of all panel classes
panel_classes = [
    BCC_PT_udp_server,
]

def register_panels():
    """Register all panel classes"""
    global custom_icons
    custom_icons = bpy.utils.previews.new()
    
    # Load app logo
    icons_dir = os.path.join(os.path.dirname(__file__), "images")
    logo_path = os.path.join(icons_dir, "app_logo.png")
    if os.path.exists(logo_path):
        custom_icons.load("app_logo", logo_path, 'IMAGE')
    
    for cls in panel_classes:
        bpy.utils.register_class(cls)

def unregister_panels():
    """Unregister all panel classes"""
    global custom_icons
    try:
        for cls in reversed(panel_classes):
            try:
                bpy.utils.unregister_class(cls)
            except Exception:
                pass
    finally:
        if custom_icons:
            try:
                bpy.utils.previews.remove(custom_icons)
            except Exception:
                pass
            custom_icons = None
