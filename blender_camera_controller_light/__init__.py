################################################################################
# Camera Controller Light
# SPDX-License-Identifier: GPL-3.0-or-later
################################################################################

import bpy
from bpy.props import BoolProperty, FloatProperty


ADDON_NAME = "Camera Controller Light"
ADDON_DESCRIPTION = "Dependency-free camera, object, and timeline control over UDP"
ADDON_AUTHOR = "Wanderson M. Pimenta"
ADDON_VERSION = (2, 8, 1)
ADDON_BLENDER_VERSION = (4, 2, 0)
ADDON_LOCATION = "View3D > Sidebar > Camera Controller Light"
ADDON_CATEGORY = "Camera"
ADDON_DOC_URL = "https://bcc.wanderson3d.com"
ADDON_TRACKER_URL = "https://play.google.com/store/apps/details?id=com.wpm.blender_camera_controller"
ADDON_SUPPORT = "COMMUNITY"
ADDON_ONLINE_DOCUMENTATION_URL = "https://bcc.wanderson3d.com"

bl_info = {
    "name": ADDON_NAME,
    "description": ADDON_DESCRIPTION,
    "author": ADDON_AUTHOR,
    "version": ADDON_VERSION,
    "blender": ADDON_BLENDER_VERSION,
    "location": ADDON_LOCATION,
    "category": ADDON_CATEGORY,
    "doc_url": ADDON_DOC_URL,
    "tracker_url": ADDON_TRACKER_URL,
    "support": ADDON_SUPPORT,
}

VERSION = ".".join(map(str, ADDON_VERSION))
SUFFIX = "LIGHT"
AUTHOR = ADDON_AUTHOR
EXTENSION_ID = "blender_camera_controller_light"

# Runtime state intentionally mirrors the full server contract.  All state is
# package-local, so both editions can be enabled in the same Blender process.
rotation_active = False
walk_enabled = False
world_tracking_enabled = False
gesture_active = False
recording = False
recording_preparing = False
baking_in_progress = False
baking_progress = 0.0
server_running = False
server_ip = None
last_client_addr = None
udp_socket = None
udp_server_cleanup_pending = False
pending_frame = None
updating_frame = False
last_animation_state = None
custom_playback_active = False
custom_playback_frame = None
custom_playback_last_time = None
updating_from_udp = False
active_world_tracking_session_id = None
prepared_world_tracking_session_id = None


def _purge_reloaded_submodules():
    """Drop cached submodules when Blender reloads this package after an update.

    Updaters up to 2.6.x finish with ``bpy.ops.script.reload()``, and Blender reloads
    only this ``__init__`` module: every submodule stays in ``sys.modules`` with
    the code of the previous version.  A new ``__init__`` combined with old
    submodules aborts ``register()`` half-way (missing callbacks, missing
    classes) and leaves the panels registered while the scene properties they
    read were never created.
    """
    import sys as _sys

    prefix = __name__ + "."
    package_globals = globals()
    for module_name in [name for name in _sys.modules if name.startswith(prefix)]:
        _sys.modules.pop(module_name, None)
        # ``from . import x`` reuses the attribute still bound on the package
        # object, so the stale module has to be dropped from both places.
        package_globals.pop(module_name[len(prefix):].partition(".")[0], None)


_purge_reloaded_submodules()


from . import camera_controller
from . import camera_leveler
from . import grid_lines
from . import object_control_mode
from . import operators
from . import panels
from . import server
from . import update_manager
from . import utils


def _update_auto_gaussian_smooth(self, _context):
    if bpy.app.version < (5, 0, 0):
        self.auto_gaussian_smooth_light = False


class CameraControllerPreferences_LIGHT(bpy.types.AddonPreferences):
    bl_idname = __package__ or EXTENSION_ID

    def draw(self, _context):
        layout = self.layout
        layout.label(text="Camera Controller Light", icon='INFO')
        layout.label(text="No Python dependencies are installed by this edition.")


def _register_scene_properties():
    object_control_mode.register_properties()

    bpy.types.Scene.butterworth_factor_light = FloatProperty(
        name="Butterworth Factor",
        default=5.0,
        min=0.1,
        max=12.0,
    )
    bpy.types.Scene.auto_butter_smooth_light = BoolProperty(
        name="Auto Smooth",
        default=True,
    )
    bpy.types.Scene.auto_gaussian_smooth_light = BoolProperty(
        name="Smooth (Gaussian)",
        default=False,
        update=_update_auto_gaussian_smooth,
    )
    bpy.types.Scene.gaussian_factor_light = FloatProperty(
        name="Gaussian Factor",
        default=50.0,
        min=0.0,
        max=100.0,
        subtype='PERCENTAGE',
    )
    bpy.types.Scene.auto_gaussian_smooth_zoom_light = BoolProperty(
        name="Smooth Zoom (Gaussian 50%)",
        default=True,
    )
    bpy.types.Scene.acceleration_factor_light = FloatProperty(
        name="Acceleration Factor",
        default=4.0,
        min=0.01,
        max=10.0,
        update=utils.update_acceleration_factor,
    )
    bpy.types.Scene.world_tracking_scale_light = FloatProperty(
        name="World Tracking Scale",
        default=1.0,
        min=0.01,
        max=20.0,
        update=utils.update_world_tracking_scale,
    )
    bpy.types.Scene.zoom_factor_light = FloatProperty(
        name="Zoom Factor",
        default=0.0,
        min=-100.0,
        max=100.0,
        update=utils.update_zoom_factor,
    )
    bpy.types.Scene.debug_mode_light = BoolProperty(name="Debug Mode", default=False)
    bpy.types.Scene.recording_telemetry_enabled_light = BoolProperty(
        name="Recording Telemetry",
        default=True,
    )
    bpy.types.Scene.record_location_enabled_light = BoolProperty(
        name="Record Location",
        default=True,
        update=utils.update_record_channels,
    )
    bpy.types.Scene.record_rotation_enabled_light = BoolProperty(
        name="Record Rotation",
        default=True,
        update=utils.update_record_channels,
    )
    bpy.types.Scene.lock_height_light = BoolProperty(
        name="Lock Height",
        default=False,
        update=utils.on_lock_height_update,
    )
    bpy.types.Scene.locked_height_light = FloatProperty(
        name="Locked Height",
        default=0.0,
        update=utils.update_locked_height,
    )
    bpy.types.Scene.lock_horizon_light = BoolProperty(
        name="Lock Horizon",
        default=False,
        update=utils.on_lock_horizon_update,
    )
    bpy.types.Scene.keyframe_threshold_light = FloatProperty(
        name="Keyframe Threshold",
        default=0.001,
        min=0.00001,
        max=1.0,
        precision=5,
    )
    bpy.types.Scene.smooth_min_cutoff_light = FloatProperty(
        name="Smooth Min Cutoff",
        default=10.0,
        min=0.01,
        max=20.0,
    )
    bpy.types.Scene.smooth_beta_light = FloatProperty(
        name="Smooth Beta",
        default=0.005,
        min=0.0,
        max=1.0,
        precision=4,
    )
    bpy.types.Scene.smooth_enabled_light = BoolProperty(name="Smooth Filtering", default=True)
    bpy.types.Scene.sync_live_motion_to_animation_light = BoolProperty(
        name="Sync Live Motion to Animation",
        default=True,
    )
    bpy.types.Scene.udp_port_light = bpy.props.IntProperty(
        name="UDP Port",
        default=5005,
        min=1024,
        max=65535,
    )
    bpy.types.Scene.camera_leveler_visible_light = BoolProperty(
        name="Camera Leveler",
        default=True,
        update=utils.update_camera_leveler_visible,
    )
    bpy.types.Scene.camera_leveler_scale_light = FloatProperty(
        name="Leveler Size",
        default=100.0,
        min=25.0,
        max=250.0,
        subtype='PERCENTAGE',
    )
    bpy.types.Scene.huds_enabled_light = BoolProperty(
        name="HUDs",
        default=True,
        update=utils.update_huds_enabled,
    )
    bpy.types.Scene.grid_lines_visible_light = BoolProperty(
        name="Grid Lines",
        default=False,
        update=utils.update_grid_lines_visible,
    )
    bpy.types.Scene.grid_horizontal_lines_light = bpy.props.IntProperty(
        name="Horizontal Lines",
        default=2,
        min=0,
        max=20,
    )
    bpy.types.Scene.grid_vertical_lines_light = bpy.props.IntProperty(
        name="Vertical Lines",
        default=2,
        min=0,
        max=20,
    )
    bpy.types.Scene.pause_3d_animation_during_bake_light = BoolProperty(
        name="Pause 3D Animation During Bake",
        default=True,
    )
    bpy.types.Scene.bcc_section_server_expanded_light = BoolProperty(default=True)
    bpy.types.Scene.bcc_section_settings_expanded_light = BoolProperty(default=False)


def _unregister_scene_properties():
    object_control_mode.unregister_properties()
    scene_properties = (
        "butterworth_factor_light",
        "auto_butter_smooth_light",
        "auto_gaussian_smooth_light",
        "gaussian_factor_light",
        "auto_gaussian_smooth_zoom_light",
        "acceleration_factor_light",
        "world_tracking_scale_light",
        "zoom_factor_light",
        "debug_mode_light",
        "recording_telemetry_enabled_light",
        "record_location_enabled_light",
        "record_rotation_enabled_light",
        "lock_height_light",
        "locked_height_light",
        "lock_horizon_light",
        "keyframe_threshold_light",
        "smooth_min_cutoff_light",
        "smooth_beta_light",
        "smooth_enabled_light",
        "sync_live_motion_to_animation_light",
        "udp_port_light",
        "camera_leveler_visible_light",
        "camera_leveler_scale_light",
        "huds_enabled_light",
        "grid_lines_visible_light",
        "grid_horizontal_lines_light",
        "grid_vertical_lines_light",
        "pause_3d_animation_during_bake_light",
        "bcc_section_server_expanded_light",
        "bcc_section_settings_expanded_light",
    )
    for name in scene_properties:
        if hasattr(bpy.types.Scene, name):
            delattr(bpy.types.Scene, name)


def _initialize_zoom_factor():
    try:
        scene = bpy.context.scene
        if scene and scene.camera:
            scene.zoom_factor_light = camera_controller.convert_camera_value_to_zoom_factor(scene.camera)
    except Exception:
        pass
    return None


def _register_impl():
    operators.register_operators()
    panels.register_panels()
    bpy.utils.register_class(CameraControllerPreferences_LIGHT)
    _register_scene_properties()
    camera_controller.register_zoom_handler()

    update_manager.initialize(ADDON_VERSION)
    update_manager.set_service_hooks(_stop_services_for_update, "bcc_light.udp_server_start_light")

    # 2.8.0+: updates come from the public GitHub releases again (Allow Online Access only).
    from . import github_updates
    github_updates.initialize(
        ADDON_VERSION,
        lambda path, workspace, version: update_manager.accept_received_package(path, workspace, version, "GitHub"),
    )
    github_updates.schedule_startup_check()

    # Persistent: opening a .blend directly loads it right after registration,
    # and Blender drops non-persistent timers on file load.
    bpy.app.timers.register(_initialize_zoom_factor, first_interval=0.5, persistent=True)
    print("Camera Controller Light: registered without external dependencies")


def _stop_services_for_update():
    """Before an update installs: stop the server; True if it was running."""
    was_running = bool(server.is_server_running())
    if was_running:
        server.stop_server_and_cleanup()
    return was_running


def register():
    try:
        _register_impl()
    except Exception as error:
        print(f"Camera Controller Light: registration failed: {error}")
        # A half-registered add-on keeps its panels drawing against scene
        # properties that were never created, which floods the console on every
        # redraw. Roll the partial registration back before reporting.
        try:
            unregister()
        except Exception as cleanup_error:
            print(f"Camera Controller Light: rollback after failed register failed: {cleanup_error}")
        raise


def unregister():
    global server_running, udp_socket
    server_running = False
    try:
        if bpy.app.timers.is_registered(_initialize_zoom_factor):
            bpy.app.timers.unregister(_initialize_zoom_factor)
    except Exception:
        pass
    update_manager.shutdown()
    try:
        server.stop_server()
    except Exception:
        pass
    try:
        server.unregister_server_handlers()
    except Exception:
        pass
    camera_controller.unregister_frame_synced_update()
    camera_controller.unregister_camera_timers()
    camera_controller.unregister_camera_handlers()
    camera_controller.unregister_record_handler()
    camera_controller.unregister_zoom_handler()
    object_control_mode.reset_runtime_state()
    camera_leveler.cleanup_camera_leveler()
    grid_lines.cleanup_grid_lines()
    if udp_socket:
        try:
            udp_socket.close()
        except Exception:
            pass
        udp_socket = None
    _unregister_scene_properties()
    panels.unregister_panels()
    operators.unregister_operators()
    try:
        bpy.utils.unregister_class(CameraControllerPreferences_LIGHT)
    except Exception:
        pass
    print("Camera Controller Light: unregistered")


if __name__ == "__main__":
    register()
