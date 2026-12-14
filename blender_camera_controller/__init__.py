####################################################################################
#                                                                                  #
#                        CAMERA CONTROLLER                                         #
#                              Main Module                                         #
#                                                                                  #
#  Copyright (C) 2025 Wanderson M. Pimenta.                                        #
#                                                                                  #
#  License Summary:                                                                #
#  - This Blender add-on source code uses SPDX:GPL-3.0-or-later.                   #
#  - The Android companion app is closed-source proprietary software.              #
#  - These proprietary terms apply only to the Android app/APK.                    #
#  - Redistribution, modification, and reverse engineering of the app/APK          #
#    are prohibited unless expressly authorized by the copyright holder.           #
#                                                                                  #
#  Official Android app:                                                           #
#  https://play.google.com/store/apps/details?id=com.wpm.blender_camera_controller #
#                                                                                  #
#  Official documentation (the add-on ships inside the Android app):               #
#  https://bcc.wanderson3d.com                                                     #
#                                                                                  #
####################################################################################

import bpy
import os
import shutil
import sys
import time
import threading
import platform
from bpy.props import FloatProperty, BoolProperty, StringProperty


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


from .streaming_settings import (
    STREAMING_CODEC_DEFAULT,
    STREAMING_CODEC_ENUM_ITEMS,
    CAPTURE_BACKEND_DEFAULT,
    CAPTURE_BACKEND_ENUM_ITEMS,
    JPEG_QUALITY_DEFAULT,
    JPEG_QUALITY_ENUM_ITEMS,
    normalize_capture_backend,
    normalize_jpeg_quality,
)

_updating_auto_smooth_method = False


def update_streaming_jpeg_quality(self, context):
    """Apply the scene quality selection to an active streamer without restarting it."""
    scene = self if self is not None else (
        context.scene if context else getattr(bpy.context, "scene", None)
    )
    if not scene:
        return

    quality = normalize_jpeg_quality(
        getattr(scene, "streaming_jpeg_quality", JPEG_QUALITY_DEFAULT)
    )
    try:
        from .streaming_manager import set_streaming_jpeg_quality
        set_streaming_jpeg_quality(quality)
    except Exception:
        # The dependency-backed streaming module may not be available yet.
        # The selected scene value is still used when streaming starts later.
        pass


def update_streaming_capture_backend(self, context):
    """Switch the active streamer's capture backend without restarting it."""
    scene = self if self is not None else (
        context.scene if context else getattr(bpy.context, "scene", None)
    )
    if not scene:
        return

    backend = normalize_capture_backend(
        getattr(scene, "streaming_capture_backend", CAPTURE_BACKEND_DEFAULT)
    )
    try:
        from .streaming_manager import set_streaming_capture_backend
        set_streaming_capture_backend(backend)
    except Exception:
        # Applied when streaming starts if the streaming module is not ready.
        pass


def _stop_services_for_update():
    """Before an update installs: stop server, streaming and the native engine; True if it ran."""
    was_running = bool(server.is_server_running())
    try:
        from . import streaming_manager
        streaming = streaming_manager.is_streaming_running()
    except Exception:
        streaming = False
    if was_running or streaming:
        server.stop_server_and_cleanup()
    return {"server": was_running, "streaming": streaming}


def update_streaming_video_settings(self, context):
    """Apply the streaming codec to a running streamer."""
    scene = self if self is not None else (
        context.scene if context else getattr(bpy.context, "scene", None)
    )
    if not scene:
        return
    try:
        from .streaming_manager import apply_streaming_video_settings
        apply_streaming_video_settings(scene)
    except Exception:
        # Applied when streaming starts if the streaming module is not ready.
        pass


def update_require_secure_connection(self, context):
    """Apply 'Require Secure Connection' to the running server at once."""
    scene = self if self is not None else (context.scene if context else None)
    main = sys.modules.get(__name__)
    if scene is None or main is None:
        return
    required = bool(getattr(scene, "require_secure_connection", True))
    main.require_secure_connection = required
    session = getattr(main, "control_session", None)
    if session is not None:
        session.require_secure = required


def update_streaming_manual_settings(self, context):
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if not scene:
        return

    try:
        from .crop_config_server import stop_config_server
        from .auto_crop_detector import apply_auto_capture_to_scene, build_auto_crop_sample
        from .viewport_updater import start_viewport_monitoring, stop_viewport_monitoring
        from .streaming_manager import streaming_running, streaming_server, apply_streaming_inner_crop, update_streaming_crop_area
    except Exception:
        return

    if scene.streaming_use_manual_fallback:
        try:
            stop_viewport_monitoring()
        except Exception:
            pass
        return

    try:
        stop_config_server(stop_blender_streaming=False)
    except Exception:
        pass

    if not streaming_running or not streaming_server:
        scene.streaming_auto_valid = False
        scene.streaming_auto_status = "Automatic framing will resume when streaming starts."
        return

    try:
        sample = build_auto_crop_sample()
        apply_auto_capture_to_scene(scene, sample)

        if sample.get("ok") and streaming_running and streaming_server:
            capture_area = apply_streaming_inner_crop(scene, sample["capture_absolute"])
            update_streaming_crop_area(capture_area)
            start_viewport_monitoring()
    except Exception as exc:
        scene.streaming_auto_valid = False
        scene.streaming_auto_status = f"Automatic framing is unavailable: {exc}"

def update_streaming_inner_crop(self, context):
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if not scene:
        return

    if getattr(scene, "streaming_use_manual_fallback", False):
        return

    try:
        from .auto_crop_detector import apply_auto_capture_to_scene, build_auto_crop_sample
        from .streaming_manager import streaming_running, streaming_server, apply_streaming_inner_crop, update_streaming_crop_area
    except Exception:
        return

    if not streaming_running or not streaming_server:
        return

    try:
        sample = build_auto_crop_sample()
        apply_auto_capture_to_scene(scene, sample)
        if sample.get("ok") and streaming_running and streaming_server:
            capture_area = apply_streaming_inner_crop(scene, sample["capture_absolute"])
            update_streaming_crop_area(capture_area)
    except Exception:
        return


def update_auto_crop_debug_overlay(self, context):
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if not scene:
        return

    try:
        from .auto_crop_debug_overlay import start_auto_crop_debug_overlay, stop_auto_crop_debug_overlay
    except Exception:
        return

    if scene.debug_mode and scene.streaming_auto_crop_debug_overlay:
        start_auto_crop_debug_overlay()
    else:
        stop_auto_crop_debug_overlay()


def update_debug_mode(self, context):
    scene = context.scene if context else getattr(bpy.context, "scene", None)
    if not scene:
        return

    try:
        from .auto_crop_debug_overlay import start_auto_crop_debug_overlay, stop_auto_crop_debug_overlay
    except Exception:
        return

    if scene.debug_mode and scene.streaming_auto_crop_debug_overlay:
        start_auto_crop_debug_overlay()
    else:
        stop_auto_crop_debug_overlay()

    try:
        from .streaming_manager import set_streaming_debug_logging
        set_streaming_debug_logging(scene.debug_mode)
    except Exception:
        pass

def update_auto_gaussian_smooth(self, context):
    global _updating_auto_smooth_method
    if _updating_auto_smooth_method:
        return
    scene = context.scene if context else None
    if not scene:
        return
    _updating_auto_smooth_method = True
    try:
        if bpy.app.version < (5, 0, 0):
            scene.auto_gaussian_smooth = False
            scene.auto_butterworth_smooth = True
            return

        if scene.auto_gaussian_smooth:
            if scene.auto_butterworth_smooth:
                scene.auto_butterworth_smooth = False
        else:
            if not scene.auto_butterworth_smooth:
                scene.auto_butterworth_smooth = True
    finally:
        _updating_auto_smooth_method = False

def update_auto_butterworth_smooth(self, context):
    global _updating_auto_smooth_method
    if _updating_auto_smooth_method:
        return
    scene = context.scene if context else None
    if not scene:
        return
    _updating_auto_smooth_method = True
    try:
        if bpy.app.version < (5, 0, 0):
            scene.auto_gaussian_smooth = False
            scene.auto_butterworth_smooth = True
            return

        if scene.auto_butterworth_smooth:
            if scene.auto_gaussian_smooth:
                scene.auto_gaussian_smooth = False
        else:
            if not scene.auto_gaussian_smooth:
                scene.auto_gaussian_smooth = True
    finally:
        _updating_auto_smooth_method = False

# Addon metadata
ADDON_NAME = "Camera Controller"
ADDON_DESCRIPTION = "Control camera movements using a mobile device via UDP connection"
ADDON_AUTHOR = "Wanderson M. Pimenta"
ADDON_VERSION = (2, 8, 0)
ADDON_BLENDER_VERSION = (4, 2, 0)
ADDON_LOCATION = "View3D > Sidebar > Camera Controller"
ADDON_CATEGORY = "Camera"
ADDON_DOC_URL = "https://bcc.wanderson3d.com"
ADDON_TRACKER_URL = "https://play.google.com/store/apps/details?id=com.wpm.blender_camera_controller"
ADDON_SUPPORT = "COMMUNITY"
ADDON_ONLINE_DOCUMENTATION_URL = "https://bcc.wanderson3d.com"

# Keep bl_info for compatibility with legacy add-on workflows.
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
    "support": ADDON_SUPPORT
}

# Version and Suffix
VERSION = ".".join(map(str, ADDON_VERSION))
SUFFIX = ""
AUTHOR = ADDON_AUTHOR
EXTENSION_ID = "blender_camera_controller"

# Global state variables - these need to be accessible across modules
rotation_active = False
walk_enabled = False
world_tracking_enabled = False
gesture_active = False
recording = False
recording_preparing = False
baking_in_progress = False
baking_progress = 0.0

# New pre-recording mode flag

# Server state variables
server_running = False
server_ip = None
last_client_addr = None
udp_socket = None

# Frame update variables
pending_frame = None
updating_frame = False

# Timeline animation state
last_animation_state = None

# Custom playback variables  
custom_playback_active = False
custom_playback_frame = None
custom_playback_last_time = None

# UDP update flags to prevent feedback loops
updating_from_udp = False

# Required modules for the addon  
# Format: [pip_install_name, expected_folder_name_or_list]
#
# Version-aware dependency resolution:
# Some dependencies require different versions depending on the Python version
# bundled with Blender (e.g., Blender 5.1+ ships Python 3.13).

def get_module_version(module_name, version_map, default=None):
    """
    Select the correct module version based on the current Python version.
    
    Args:
        module_name: Base module name (e.g., 'gevent')
        version_map: Dict mapping Python (major, minor) tuples to version strings.
                     Use None as key for the default/fallback version.
        default: Default version if no match found. If None, module is skipped.
    
    Returns:
        str: Full pip install specifier (e.g., 'gevent==24.11.1') or None to skip.
    """
    py_version = (sys.version_info.major, sys.version_info.minor)
    
    # Check for exact match first
    if py_version in version_map:
        version = version_map[py_version]
        if version is None:
            return None  # Explicitly skip this module for this Python version
        return f"{module_name}=={version}" if '==' not in str(version) else str(version)
    
    # Check for >= comparisons (find the best matching entry)
    for key, version in sorted(version_map.items(), key=lambda x: x[0] if x[0] is not None else (0, 0), reverse=True):
        if key is None:
            continue
        if py_version >= key:
            if version is None:
                return None
            return f"{module_name}=={version}" if '==' not in str(version) else str(version)
    
    # Use default from version_map or fallback
    if None in version_map:
        version = version_map[None]
        if version is None:
            return None
        return f"{module_name}=={version}" if '==' not in str(version) else str(version)
    
    if default is not None:
        return f"{module_name}=={default}"
    return module_name


# Gevent version mapping:
#   Python 3.13+ (Blender 5.1+) -> gevent 24.11.1 (first stable release with cp313 wheels)
#   Python 3.12 and below        -> gevent 23.9.1  (proven stable for Blender 4.x/5.0)
GEVENT_VERSION_MAP = {
    (3, 13): '24.11.1',  # Python 3.13+ (Blender 5.1+)
    None:    '23.9.1',   # Default for older Python versions
}

_gevent_spec = get_module_version('gevent', GEVENT_VERSION_MAP)
_waitress_spec = 'waitress==3.0.2' if platform.system() == 'Darwin' else 'waitress==2.1.2'

# Binary-wheel versions verified for the Python runtimes bundled with Blender:
#   Blender 5.0 -> Python 3.11
#   Blender 5.1 -> Python 3.13
# simplejpeg 1.9.0 provides libjpeg-turbo-backed wheels for both runtimes on
# Windows, Linux and macOS. OpenCV remains only for resizing/cropping and uses
# the headless distribution because its GUI components are not needed.
SIMPLEJPEG_VERSION_MAP = {
    (3, 13): '1.9.0',
    None:    '1.9.0',
}
OPENCV_HEADLESS_VERSION_MAP = {
    (3, 13): '4.11.0.86',
    None:    '4.10.0.84',
}

_simplejpeg_spec = get_module_version('simplejpeg', SIMPLEJPEG_VERSION_MAP)
_opencv_headless_spec = get_module_version('opencv-python-headless', OPENCV_HEADLESS_VERSION_MAP)

REQUIRED_MODULES = [
    ['qrcode[pil]', ['qrcode', 'PIL']],
    ['mss', 'mss'],
    ['Flask==3.1.1', 'flask'],
    ['Werkzeug==3.1.3', 'werkzeug'],
    ['MarkupSafe==3.0.2', 'markupsafe'],
    ['Jinja2==3.1.6', 'jinja2'],
    ['itsdangerous==2.2.0', 'itsdangerous'],
    ['blinker==1.9.0', 'blinker'],
    ['click==8.2.1', 'click'],
    [_opencv_headless_spec, 'cv2'],
    [_simplejpeg_spec, 'simplejpeg'],
    [_waitress_spec, 'waitress'],
    ['gunicorn==21.2.0', 'gunicorn'],
    ['packaging', 'packaging'],
    ['greenlet', 'greenlet'],
]

if _gevent_spec is not None:
    REQUIRED_MODULES.append([_gevent_spec, 'gevent'])

# DXGI capture ships with Windows, so it is listed with the dependencies but
# never installed; the probe result is cached for the Preferences draw.
_dxgi_probe_result = None


def get_dxgi_probe_result():
    global _dxgi_probe_result
    if _dxgi_probe_result is None:
        try:
            from .windows_screen_capture import probe_dxgi
            _dxgi_probe_result = probe_dxgi()
        except Exception as exc:
            _dxgi_probe_result = (False, str(exc))
    return _dxgi_probe_result

# Dependency checking state
dependency_check_running = False
dependency_check_complete = False

# Add progress tracking variables
dependency_installation_progress = 0
dependency_installation_total = 0
dependency_installation_current_module = ""
dependency_installation_detail = ""
dependency_installation_status = {}  # Track which modules are installed/failed
dependency_installation_descriptions = {
    'qrcode[pil]': 'QR Code generation for easy mobile device connection',
    'mss': 'Screen capture for viewport streaming functionality',
    'Flask': 'Web server framework for streaming and configuration interfaces',
    'Werkzeug': 'WSGI toolkit required by Flask web framework',
    'MarkupSafe': 'String handling library required by Flask',
    'Jinja2': 'Template engine for web interface generation',
    'itsdangerous': 'Security library for Flask session management',
    'blinker': 'Signal library for Flask event handling',
    'click': 'Command line interface library for Flask',
    'opencv-python-headless': 'Headless image resizing for viewport streaming',
    'simplejpeg': 'libjpeg-turbo JPEG encoder for low-latency streaming',
    'waitress': 'Production WSGI server used by the embedded Blender runtime',
    'gunicorn': 'Production WSGI server for Unix systems',
    'packaging': 'Version parsing library required by Gunicorn',
    'greenlet': 'Coroutine library required by gevent for async workers',
    'gevent': 'Async networking library for Gunicorn workers'
}

# Import modules - order is important to avoid circular imports
try:
    from . import utils
    from . import qr_code_generator
    from . import dependency_manager
    from . import camera_controller
    from . import server
    from . import operators
    from . import panels
    from . import camera_utils
    from . import camera_leveler
    from . import grid_lines
    from . import object_control_mode
    from . import update_manager
    # Do not import monitor_setup here - it depends on flask
    # from . import monitor_setup
    
    # Make important variables accessible to submodules
    bl_info_ref = bl_info
    
except ImportError as e:
    print(f"Error importing Camera Controller core modules: {e}")
    raise e

# Global variable to track if dependency modules are loaded
dependency_modules_loaded = False
_dependency_start_thread_timer_cb = None
_dependency_completion_message_timer_cb = None
_zoom_init_timer_cb = None
_temp_cleanup_timer_cb = None
_streaming_availability_timer_cb = None
_streaming_availability_attempts = {"count": 0}

def _cleanup_leftover_extension_temp_dirs():
    if not hasattr(bpy.utils, "extension_path_user"):
        return None

    try:
        candidates = []
        for key in (globals().get("__package__"), globals().get("__name__"), EXTENSION_ID):
            if not key:
                continue
            try:
                root = bpy.utils.extension_path_user(key, path="", create=False)
            except Exception:
                root = None
            if root:
                candidates.append(root)

        extension_root = next((c for c in candidates if isinstance(c, str) and c), None)
        if not extension_root:
            return None

        parent = os.path.dirname(extension_root.rstrip("\\/"))
        if not parent or not os.path.isdir(parent):
            return None

        prefix = f".{EXTENSION_ID}.~temp~"
        try:
            entries = os.listdir(parent)
        except Exception:
            return None

        temp_dirs = []
        for entry in entries:
            if not entry.startswith(prefix):
                continue
            path = os.path.join(parent, entry)
            if os.path.isdir(path):
                temp_dirs.append(path)

        if not temp_dirs:
            return None

        def onerror(func, path, exc_info):
            try:
                os.chmod(path, 0o700)
                func(path)
            except Exception:
                pass

        for temp_dir in temp_dirs:
            for attempt in range(3):
                try:
                    shutil.rmtree(temp_dir, onerror=onerror)
                    print(f"Camera Controller: Removed leftover extension temp dir: {temp_dir}")
                    break
                except PermissionError as e:
                    if attempt == 2:
                        print(f"Camera Controller: Could not remove temp dir (locked): {temp_dir} ({e})")
                    else:
                        time.sleep(0.2 * (attempt + 1))
                except Exception as e:
                    print(f"Camera Controller: Could not remove temp dir: {temp_dir} ({e})")
                    break
    except Exception:
        return None

    return None

def _refresh_streaming_availability_after_startup():
    try:
        _streaming_availability_attempts["count"] += 1
        if _streaming_availability_attempts["count"] > 120:
            return None

        main = sys.modules.get(__name__)
        if main and getattr(main, "dependency_check_running", False):
            return 0.5

        if main and (not getattr(main, "dependency_check_complete", False)) and (not getattr(main, "dependency_check_running", False)):
            return 0.5

        try:
            dep_probe = dependency_manager.DependencyManager([], prefer_extension_storage=True)
            dep_probe._create_module_directory()
        except Exception:
            pass

        try:
            from . import streaming_manager
            available = streaming_manager.reload_streaming_modules()
            if available:
                print("Camera Controller: Streaming dependencies detected and enabled.")
            else:
                print("Camera Controller: Streaming dependencies not detected yet.")
        except Exception:
            pass
    except Exception:
        pass

    return None

def load_dependency_modules():
    """Load modules that require external dependencies."""
    global dependency_modules_loaded
    
    if dependency_modules_loaded:
        return True
    
    dependency_modules_loaded = True
    print("Camera Controller: Dependency modules will be imported lazily")
    return True

def check_and_install_dependencies():
    """Background function to check and install missing dependencies."""
    global dependency_check_running, dependency_check_complete
    global dependency_installation_progress, dependency_installation_total
    global dependency_installation_current_module, dependency_installation_detail
    global dependency_installation_status
    
    if dependency_check_running:
        return  # Already running
    
    dependency_check_running = True
    dependency_check_complete = False
    dependency_installation_progress = 0
    dependency_installation_total = len(REQUIRED_MODULES)
    dependency_installation_current_module = ""
    dependency_installation_detail = "Checking required modules..."
    dependency_installation_status = {}
    
    # Start continuous UI updates
    from . import utils
    utils.start_dependency_progress_ui_updates()
    
    def show_completion_message():
        """Show completion message using operator report"""
        def show_message():
            try:
                # Use the dedicated operator to show completion message
                bpy.ops.bcc.dependency_installation_complete()
            except Exception as e:
                print(f"Error showing completion message: {e}")
                # Fallback to console message
                print("Camera Controller: All dependencies installed successfully!")

        global _dependency_completion_message_timer_cb
        _dependency_completion_message_timer_cb = show_message
        bpy.app.timers.register(_dependency_completion_message_timer_cb, first_interval=0.5)
    
    def dependency_thread(prefer_extension_storage=True):
        global dependency_check_running, dependency_check_complete
        global dependency_installation_progress, dependency_installation_current_module
        global dependency_installation_total, dependency_installation_detail
        
        try:
            print("Camera Controller: Checking required dependencies...")
            dependency_installation_detail = "Analyzing addon dependencies..."
            
            # Create dependency manager instance
            dep_manager = dependency_manager.DependencyManager(REQUIRED_MODULES, prefer_extension_storage=prefer_extension_storage)
            if not dep_manager._create_module_directory():
                raise RuntimeError("Dependency installation directory is not available")
            
            # Check which modules are missing
            missing = dep_manager.check_dependencies()
            dependency_installation_total = len(missing) if missing else len(REQUIRED_MODULES)
            
            if missing:
                print(f"Camera Controller: Missing dependencies found: {missing}")
                print("Camera Controller: Installing missing dependencies in background...")
                dependency_installation_detail = "Downloading and installing modules. On macOS, the first installation may take a few minutes."
                
                # Install missing dependencies with progress tracking
                for i, module_info in enumerate(missing):
                    # Extract module name for display
                    if isinstance(module_info, list) and len(module_info) == 2:
                        install_name = module_info[0]
                    else:
                        install_name = module_info
                    
                    dependency_installation_current_module = install_name
                    dependency_installation_progress = i
                    dependency_installation_detail = f"Installing {install_name}. Do not close Blender until this finishes."
                    
                    print(f"Installing {install_name}...")
                    success = dep_manager._install_module(install_name)
                    dependency_installation_status[install_name] = success
                    
                    if success:
                        print(f"✓ Successfully installed {install_name}")
                    else:
                        print(f"✗ Failed to install {install_name}")
                
                dependency_installation_progress = len(missing)
                dependency_installation_current_module = "Complete"
                dependency_installation_detail = "Validating installed modules..."
                
                # Final verification
                still_missing = dep_manager.check_dependencies()
                if not still_missing:
                    print("Camera Controller: All dependencies installed successfully!")
                    
                    # Show completion message
                    show_completion_message()
                    
                    # Now try to load the dependency modules
                    if load_dependency_modules():
                        print("Camera Controller: Dependency modules loaded successfully")
                    try:
                        from . import streaming_manager
                        if streaming_manager.reload_streaming_modules():
                            print("Camera Controller: Streaming modules reloaded successfully")
                    except Exception as reload_error:
                        print(f"Camera Controller: Could not reload streaming modules automatically: {reload_error}")
                    
                    # Check if qrcode was installed and trigger QR generation
                    if dependency_installation_status.get('qrcode[pil]', False):
                        print("QR code module was installed, forcing QR code generation...")
                        qr_code_generator.force_qr_code_generation()
                    dependency_installation_detail = "All set. The full addon features are now ready to use."
                else:
                    print("Camera Controller: Some dependencies could not be installed:")
                    for module_name, installed in dependency_installation_status.items():
                        if not installed:
                            error = dep_manager.installation_errors.get(module_name, "Unknown error")
                            print(f"  - Failed to install {module_name}: {error}")
                    dependency_installation_detail = "Some modules could not be installed automatically."
            else:
                print("Camera Controller: All required dependencies are already installed.")
                
                # Mark all as installed
                for module_info in REQUIRED_MODULES:
                    if isinstance(module_info, list) and len(module_info) == 2:
                        install_name = module_info[0]
                    else:
                        install_name = module_info
                    dependency_installation_status[install_name] = True
                
                dependency_installation_progress = dependency_installation_total
                dependency_installation_current_module = "Complete"
                dependency_installation_detail = "All required modules were already available."
                
                # Try to load dependency modules since dependencies are available
                if load_dependency_modules():
                    print("Camera Controller: Dependency modules loaded successfully")
                try:
                    from . import streaming_manager
                    streaming_manager.reload_streaming_modules()
                except Exception as reload_error:
                    print(f"Camera Controller: Streaming reload skipped: {reload_error}")

            
            dependency_check_complete = True
            
        except Exception as e:
            print(f"Camera Controller: Error during dependency check: {e}")
            dependency_installation_current_module = f"Error: {str(e)}"
            dependency_installation_detail = "Automatic dependency installation failed."
        finally:
            dependency_check_running = False
    
    # Start the dependency check thread
    attempts = {"count": 0}

    def start_thread_when_ready():
        global dependency_installation_current_module, dependency_installation_detail
        try:
            dep_probe = dependency_manager.DependencyManager([], prefer_extension_storage=True)
            if dep_probe._create_module_directory():
                dependency_installation_current_module = ""
                dependency_installation_detail = "Module directory is ready. Starting installation..."
                thread = threading.Thread(target=lambda: dependency_thread(True), daemon=True)
                thread.start()
                return None
        except Exception:
            pass

        attempts["count"] += 1
        dependency_installation_current_module = "Waiting for module directory..."
        dependency_installation_detail = "Preparing the module storage area..."

        if attempts["count"] >= 20:
            dependency_installation_current_module = "Module directory unavailable, using fallback..."
            dependency_installation_detail = "Using the addon fallback module directory..."
            thread = threading.Thread(target=lambda: dependency_thread(False), daemon=True)
            thread.start()
            return None

        return 0.5

    global _dependency_start_thread_timer_cb
    _dependency_start_thread_timer_cb = start_thread_when_ready
    bpy.app.timers.register(_dependency_start_thread_timer_cb, first_interval=0.1)

def register():
    """Register addon classes, properties, timers, and handlers."""
    try:
        global _temp_cleanup_timer_cb
        _temp_cleanup_timer_cb = _cleanup_leftover_extension_temp_dirs
        bpy.app.timers.register(_temp_cleanup_timer_cb, first_interval=0.2)

        global _streaming_availability_timer_cb
        _streaming_availability_attempts["count"] = 0
        _streaming_availability_timer_cb = _refresh_streaming_availability_after_startup
        bpy.app.timers.register(_streaming_availability_timer_cb, first_interval=0.5)

        # Initialize QR code generator first
        qr_code_generator.init_qrcode()
        qr_code_generator.init_preview_collections()
        
        # Register operators and panels
        operators.register_operators()
        panels.register_panels()
        
        # Register the new zoom handler
        camera_controller.register_zoom_handler()

        try:
            from .auto_crop_debug_overlay import start_auto_crop_debug_overlay
            start_auto_crop_debug_overlay()
        except ImportError:
            pass
        try:
            from .streaming_warning_overlay import start_streaming_warning_overlay
            start_streaming_warning_overlay()
        except ImportError:
            pass
        
        # Register preferences
        bpy.utils.register_class(CameraControllerPreferences)
        update_manager.initialize(ADDON_VERSION)
        update_manager.set_service_hooks(_stop_services_for_update, "bcc.udp_server_start")

        # 2.8.0+: updates come from the public GitHub releases again (Allow Online Access only).
        from . import github_updates
        github_updates.initialize(
            ADDON_VERSION,
            lambda path, workspace, version: update_manager.accept_received_package(path, workspace, version, "GitHub"),
        )
        github_updates.schedule_startup_check()

        
        # Don't register monitor_setup here - it will be registered after dependencies are installed
        # monitor_setup.register_monitor_setup()
        
        # Register scene properties
        object_control_mode.register_properties()

        bpy.types.Scene.butterworth_factor = FloatProperty(
            name="Butterworth Factor",
            description="Cut-off frequency (Hz) for Butterworth smoothing applied after recording",
            default=5.0,
            min=0.1,
            max=12.0,
            subtype='FACTOR'
        )
        bpy.types.Scene.auto_butter_smooth = BoolProperty(
            name="Auto Smooth",
            description="Automatically apply smoothing to keyframes after recording",
            default=True
        )
        use_gaussian_default = False
        bpy.types.Scene.auto_gaussian_smooth = BoolProperty(
            name="Smooth (Gaussian)",
            description="Automatically apply Gaussian smoothing to keyframes after recording",
            default=use_gaussian_default,
            update=update_auto_gaussian_smooth
        )
        bpy.types.Scene.auto_butterworth_smooth = BoolProperty(
            name="Butterworth",
            description="Automatically apply Butterworth smoothing to keyframes after recording",
            default=not use_gaussian_default,
            update=update_auto_butterworth_smooth
        )
        bpy.types.Scene.gaussian_factor = FloatProperty(
            name="Gaussian Factor",
            description="Blend factor for Gaussian smoothing",
            default=50.0,
            min=0.0,
            max=100.0,
            subtype='PERCENTAGE'
        )
        bpy.types.Scene.auto_gaussian_smooth_zoom = BoolProperty(
            name="Smooth Zoom (Gaussian 50%)",
            description="Apply Gaussian smoothing at 50 percent only to focal length after the primary post-bake filter",
            default=True
        )
        if bpy.app.version >= (5, 0, 0):
            try:
                for sc in bpy.data.scenes:
                    if hasattr(sc, "gaussian_factor") and sc.gaussian_factor <= 1.0:
                        sc.gaussian_factor = sc.gaussian_factor * 100.0
                    if (
                        hasattr(sc, "auto_gaussian_smooth")
                        and hasattr(sc, "auto_butterworth_smooth")
                        and sc.auto_gaussian_smooth is True
                        and sc.auto_butterworth_smooth is False
                    ):
                        sc.auto_gaussian_smooth = False
                        sc.auto_butterworth_smooth = True
            except Exception:
                pass
        bpy.types.Scene.acceleration_factor = FloatProperty(
            name="Acceleration Factor",
            description="Initial acceleration factor for camera movement (walk mode only)",
            default=4.0,
            min=0.01,
            max=10.0,
            subtype='FACTOR',
            update=utils.update_acceleration_factor
        )
        bpy.types.Scene.world_tracking_scale = FloatProperty(
            name="World Tracking Scale",
            description="Scale factor applied to world tracking position updates",
            default=1.0,
            min=0.01,
            max=20.0,
            subtype='FACTOR',
            update=utils.update_world_tracking_scale
        )
        bpy.types.Scene.zoom_factor = FloatProperty(
            name="Zoom Factor",
            description="Camera zoom factor (-100 to 100) - independent of lens unit",
            default=0.0,
            min=-100.0,
            max=100.0,
            precision=1,
            subtype='FACTOR',
            update=utils.update_zoom_factor
        )
        bpy.types.Scene.server_qr_path = StringProperty(
            name="Server QR Code",
            description="Path to the generated QR code image",
            default=""
        )
        bpy.types.Scene.debug_mode = BoolProperty(
            name="Debug Mode",
            description="Enable debug messages in the console",
            default=False,
            update=update_debug_mode
        )
        bpy.types.Scene.streaming_auto_crop_debug_overlay = BoolProperty(
            name="Auto Crop Overlay",
            description="Show Auto Crop debug information in the 3D View when Debug Mode is enabled",
            default=True,
            update=update_auto_crop_debug_overlay
        )
        bpy.types.Scene.streaming_show_resolution_warning = BoolProperty(
            name="Streaming Resolution Warning",
            description="Show a 3D View warning when the capture area exceeds 50% of the monitor",
            default=True
        )
        bpy.types.Scene.recording_telemetry_enabled = BoolProperty(
            name="Record Telemetry",
            description="Show lightweight camera-view warnings when recording playback drops frames or the viewport is not using solid mode",
            default=True
        )
        bpy.types.Scene.record_location_enabled = BoolProperty(
            name="Record Location",
            description="Capture, cut, bake, and smooth Location; disable with Rotation for zoom-only camera recording",
            default=True,
            update=utils.update_record_channels,
        )
        bpy.types.Scene.record_rotation_enabled = BoolProperty(
            name="Record Rotation",
            description="Capture, cut, bake, and smooth Rotation; disable with Location for zoom-only camera recording",
            default=True,
            update=utils.update_record_channels,
        )
        bpy.types.Scene.lock_height = BoolProperty(
            name="Lock Height",
            description="Locks the camera's Z axis based on the current height",
            default=False,
            update=utils.on_lock_height_update
        )
        bpy.types.Scene.locked_height = FloatProperty(
            name="Locked Height",
            description="Controls the height of the camera when Lock Height is active",
            default=0.0,
            update=utils.update_locked_height
        )
        bpy.types.Scene.lock_horizon = BoolProperty(
            name="Lock Horizon",
            description="Keeps the active camera leveled to the scene horizon by removing roll when possible",
            default=False,
            update=utils.on_lock_horizon_update
        )
        bpy.types.Scene.keyframe_threshold = FloatProperty(
            name="Keyframe Threshold",
            description="Minimum change required to record a new keyframe during animation recording",
            default=0.001,
            min=0.0001,
            max=0.1,
            precision=4,
            subtype='FACTOR'
        )
        
        # Smooth Filter Properties
        bpy.types.Scene.smooth_min_cutoff = FloatProperty(
            name="Min Cutoff",
            description="Minimum cutoff frequency for Smooth filter (lower = more smoothing)",
            default=10.0,
            min=0.1,
            max=10.0,
            precision=1,
            subtype='NONE'
        )
        bpy.types.Scene.smooth_beta = FloatProperty(
            name="Beta",
            description="Speed coefficient for Smooth filter (higher = more responsive to speed changes)",
            default=0.01,
            min=0.001,
            max=0.1,
            precision=3,
            subtype='NONE'
        )
        bpy.types.Scene.smooth_enabled = BoolProperty(
            name="Enable Smooth Filter",
            description="Enable Smooth filtering for smoother camera movement",
            default=True
        )
        bpy.types.Scene.sync_live_motion_to_animation = BoolProperty(
            name="Sync Live Motion to Animation",
            description="When playback or recording is active, apply live camera motion on animation frame updates instead of a parallel timer to reduce visual desynchronization in animated scenes",
            default=True
        )
        bpy.types.Scene.udp_port = bpy.props.IntProperty(
            name="UDP Port",
            description="Port number for the UDP server (change before starting server)",
            default=5005,
            min=1024,
            max=65535
        )

        bpy.types.Scene.require_secure_connection = bpy.props.BoolProperty(
            name="Require Secure Connection",
            description=(
                "Accept only phones paired with this computer (they scanned its QR code "
                "once): commands are encrypted and authenticated, and anything else on "
                "the network is refused. Unpaired phones are asked to scan the QR code. "
                "On by default"
            ),
            default=True,
            update=update_require_secure_connection,
        )
        
        # Streaming properties
        bpy.types.Scene.streaming_port = bpy.props.IntProperty(
            name="Streaming Port",
            description="Port number for the screen streaming server",
            default=8080,
            min=1024,
            max=65535
        )

        bpy.types.Scene.streaming_jpeg_quality = bpy.props.EnumProperty(
            name="JPEG Quality",
            description=(
                "Controls Camera Streaming JPEG quality; lower values reduce bandwidth "
                "and decoding load on less powerful phones, where 100% may cause stutter; "
                "test different levels to find the best result for each device; changes "
                "apply without restarting streaming"
            ),
            items=JPEG_QUALITY_ENUM_ITEMS,
            default=str(JPEG_QUALITY_DEFAULT),
            update=update_streaming_jpeg_quality,
        )

        bpy.types.Scene.streaming_capture_backend = bpy.props.EnumProperty(
            name="Capture Backend",
            description=(
                "Windows screen capture method for Camera Streaming. DXGI lowers "
                "latency and CPU use and falls back to MSS automatically when it "
                "cannot capture the area; changes apply without restarting streaming"
            ),
            items=CAPTURE_BACKEND_ENUM_ITEMS,
            default=CAPTURE_BACKEND_DEFAULT,
            update=update_streaming_capture_backend,
        )
        
        bpy.types.Scene.streaming_codec = bpy.props.EnumProperty(
            name="Streaming Codec",
            description=(
                "MJPEG works with every app version. H.264 Low Latency sends hardware "
                "H.264 over UDP to the app's native player from the add-on's native "
                "engine; changes apply without restarting streaming"
            ),
            items=STREAMING_CODEC_ENUM_ITEMS,
            default=STREAMING_CODEC_DEFAULT,
            update=update_streaming_video_settings,
        )

        bpy.types.Scene.streaming_config_port = bpy.props.IntProperty(
            name="Configuration Port",
            description="Port number for the crop configuration web interface",
            default=8081,
            min=1024,
            max=65535
        )
        
        bpy.types.Scene.streaming_auto_open_browser = bpy.props.BoolProperty(
            name="Auto Open Browser",
            description="Automatically open browser when starting crop configuration server",
            default=True
        )

        bpy.types.Scene.streaming_use_manual_fallback = bpy.props.BoolProperty(
            name="Use Manual Fallback",
            description="Use the legacy manual display and crop workflow instead of automatic camera framing",
            default=False,
            update=update_streaming_manual_settings
        )

        bpy.types.Scene.streaming_inner_crop_px = bpy.props.IntProperty(
            name="Inner Crop (px)",
            description="Internal safety crop applied equally on all sides inside the detected camera frame (auto framing only)",
            default=2,
            min=1,
            max=10,
            update=update_streaming_inner_crop
        )

        bpy.types.Scene.streaming_auto_valid = bpy.props.BoolProperty(
            name="Automatic Framing Valid",
            description="Whether the automatic camera framing system currently has a valid capture area",
            default=False
        )

        bpy.types.Scene.streaming_auto_status = bpy.props.StringProperty(
            name="Automatic Framing Status",
            description="Latest automatic framing status or error message",
            default=""
        )
        
        # Monitor selection properties (these don't depend on external modules)
        bpy.types.Scene.streaming_monitor = bpy.props.EnumProperty(
            name="Monitor",
            description="Select which monitor to stream",
            items=[('0', 'Monitor 1', 'Primary monitor')]  # Default item, will be updated after dependencies load
        )
        
        bpy.types.Scene.streaming_selected_monitor = bpy.props.IntProperty(
            name="Selected Monitor",
            description="Currently selected monitor for streaming",
            default=0
        )
        
        bpy.types.Scene.streaming_crop_x = bpy.props.IntProperty(
            name="Crop X",
            description="X coordinate of crop area",
            default=0,
            min=0
        )
        
        bpy.types.Scene.streaming_crop_y = bpy.props.IntProperty(
            name="Crop Y", 
            description="Y coordinate of crop area",
            default=0,
            min=0
        )
        
        bpy.types.Scene.streaming_crop_width = bpy.props.IntProperty(
            name="Crop Width",
            description="Width of crop area",
            default=0,
            min=50
        )
        
        bpy.types.Scene.streaming_crop_height = bpy.props.IntProperty(
            name="Crop Height",
            description="Height of crop area", 
            default=0,
            min=50
        )
        
        bpy.types.Scene.streaming_setup_complete = bpy.props.BoolProperty(
            name="Setup Complete",
            description="Whether monitor selection and crop area setup is complete",
            default=False
        )
        
        # Dependency installation progress property
        bpy.types.Scene.dependency_installation_progress = bpy.props.FloatProperty(
            name="Installation Progress",
            description="Current dependency installation progress percentage",
            default=0.0,
            min=0.0,
            max=100.0,
            subtype='PERCENTAGE'
        )
        
        # Make dependency descriptions accessible to preferences
        globals()['dependency_installation_descriptions'] = dependency_installation_descriptions
        
        # Camera Leveler Visibility Property
        bpy.types.Scene.camera_leveler_visible = BoolProperty(
            name="Camera Leveler",
            description="Show or hide the camera leveler overlay",
            default=True,
            update=utils.update_camera_leveler_visible
        )
        bpy.types.Scene.camera_leveler_scale = FloatProperty(
            name="Camera Leveler Scale",
            description="Scale of the camera leveler HUD group where 100% keeps the current size",
            default=100.0,
            min=50.0,
            max=150.0,
            subtype='PERCENTAGE'
        )
        
        # Master HUD Control Property
        bpy.types.Scene.huds_enabled = BoolProperty(
            name="HUDs",
            description="Enable or disable all HUD overlays (camera leveler and future HUDs)",
            default=True,
            update=utils.update_huds_enabled
        )
        
        # Grid Lines Visibility Property
        bpy.types.Scene.grid_lines_visible = BoolProperty(
            name="Grid Lines",
            description="Show or hide the grid lines overlay",
            default=False,
            update=utils.update_grid_lines_visible
        )
        
        # Grid Lines Count Properties
        bpy.types.Scene.grid_horizontal_lines = bpy.props.IntProperty(
            name="Horizontal Lines",
            description="Number of horizontal grid lines to display",
            default=2,
            min=1,
            max=6
        )
        
        bpy.types.Scene.grid_vertical_lines = bpy.props.IntProperty(
            name="Vertical Lines",
            description="Number of vertical grid lines to display",
            default=2,
            min=1,
            max=6
        )
        
        # 3D view animation control during baking
        bpy.types.Scene.pause_3d_animation_during_bake = bpy.props.BoolProperty(
            name="Pause 3D Animation During Bake",
            description="Pause 3D view animation during baking to prevent performance issues and crashes in heavy scenes",
            default=True
        )
        
        # UI Section collapse toggles
        bpy.types.Scene.bcc_section_server_expanded = BoolProperty(
            name="Server Section",
            description="Show or hide the Server Online section details",
            default=True
        )
        bpy.types.Scene.bcc_section_streaming_expanded = BoolProperty(
            name="Camera Streaming Section",
            description="Show or hide the Camera Streaming section details",
            default=True
        )
        bpy.types.Scene.bcc_section_settings_expanded = BoolProperty(
            name="Settings Section",
            description="Show or hide the Settings section details",
            default=False
        )
        
        # Register camera and server handlers only if server is already running
        # During normal addon load, the server is offline so we avoid activating timers
        if server.is_server_running():
            camera_controller.register_global_timer()
            server.register_server_handlers()
        
        # Initialize zoom factor from current camera state
        def initialize_zoom_factor():
            try:
                scene = bpy.context.scene
                camera = scene.camera
                if camera:
                    from .camera_controller import convert_camera_value_to_zoom_factor
                    from .utils import debug_print
                    current_zoom = convert_camera_value_to_zoom_factor(camera)
                    scene.zoom_factor = current_zoom
                    debug_print(f"Initialized zoom factor from camera: {current_zoom}")
            except Exception as e:
                from .utils import debug_print
                debug_print(f"Error initializing zoom factor: {e}")
            return None
        
        # Schedule zoom factor initialization
        global _zoom_init_timer_cb
        _zoom_init_timer_cb = initialize_zoom_factor
        bpy.app.timers.register(_zoom_init_timer_cb, first_interval=0.5)
        
        # Add property to camera data to sync zoom factor when lens_unit changes
        def camera_lens_unit_update(self, context):
            """Update zoom factor when camera lens_unit changes"""
            try:
                from .utils import sync_zoom_factor_from_camera
                sync_zoom_factor_from_camera(self, context)
            except Exception as e:
                from .utils import debug_print
                debug_print(f"Error in camera lens_unit update: {e}")
        
        # Register the update function for camera lens_unit
        bpy.types.Camera.lens_unit_update = camera_lens_unit_update
        
        # Start background dependency checking
        check_and_install_dependencies()
        
        print("Camera Controller: Successfully registered core components")
        
    except Exception as e:
        print(f"Error registering Camera Controller: {e}")
        # A half-registered add-on keeps its panels drawing against scene
        # properties that were never created, which floods the console on every
        # redraw. Roll the partial registration back before reporting.
        try:
            unregister()
        except Exception as cleanup_error:
            print(f"Camera Controller: Rollback after failed register failed: {cleanup_error}")
        raise e

# Add preferences class for the Add-ons tab
class CameraControllerPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__

    def draw(self, context):
        layout = self.layout
        
        # Import here to avoid circular imports
        main = sys.modules[__name__]
        
        # Define dependency descriptions directly in preferences
        dependency_descriptions = {
            'qrcode[pil]': 'QR Code generation for easy mobile device connection',
            'mss': 'Screen capture for viewport streaming functionality',
            'Flask': 'Web server framework for streaming and configuration interfaces',
            'Werkzeug': 'WSGI toolkit required by Flask web framework',
            'MarkupSafe': 'String handling library required by Flask',
            'Jinja2': 'Template engine for web interface generation',
            'itsdangerous': 'Security library for Flask session management',
            'blinker': 'Signal library for Flask event handling',
            'click': 'Command line interface library for Flask',
            'opencv-python-headless': 'Headless image resizing for viewport streaming',
            'simplejpeg': 'libjpeg-turbo JPEG encoder for low-latency streaming',
            'waitress': 'Production WSGI server used by the embedded Blender runtime',
            'gunicorn': 'Production WSGI server for Unix systems',
            'packaging': 'Version parsing library required by Gunicorn',
            'greenlet': 'Coroutine library required by gevent for async workers',
            'gevent': 'Async networking library for Gunicorn workers'
        }
        
        def get_description(install_name):
            """Get description for a module name, handling version numbers and case differences"""
            if not install_name:
                return "Required for addon functionality"
            
            # Convert to string and strip version numbers
            name_str = str(install_name).split('==')[0].split('=')[0].strip()
            
            # Try exact match first
            if name_str in dependency_descriptions:
                return dependency_descriptions[name_str]
            
            # Try case-insensitive match
            name_lower = name_str.lower()
            for key, description in dependency_descriptions.items():
                if key.lower() == name_lower:
                    return description
            
            # Try partial match (for cases like 'qrcode[pil]' vs 'qrcode')
            for key, description in dependency_descriptions.items():
                if name_lower in key.lower() or key.lower() in name_lower:
                    return description
            
            return "Required for addon functionality"

        # Header
        box = layout.box()
        row = box.row()
        row.label(text="Camera Controller - Dependencies", icon='PREFERENCES')
        
        # Installation status
        if main.dependency_check_running:
            progress_box = layout.box()
            col = progress_box.column(align=True)
            col.label(text="Installing Dependencies...", icon='PREFERENCES')
            
            # Progress bar
            progress = main.dependency_installation_progress
            total = main.dependency_installation_total
            percentage = (progress / total * 100) if total > 0 else 0
            
            col.label(text=f"Progress: {progress}/{total} ({percentage:.0f}%)")
            if main.dependency_installation_current_module:
                col.label(text=f"Current: {main.dependency_installation_current_module}")
            
            # Progress visualization
            row = col.row()
            row.scale_y = 0.5
            for i in range(total):
                if i < progress:
                    row.label(text="■", icon='CHECKMARK')
                else:
                    row.label(text="□", icon='BLANK1')
        
        # Module list
        box = layout.box()
        col = box.column(align=True)
        col.label(text="Required Modules:", icon='SCRIPTPLUGINS')
        
        for module_info in main.REQUIRED_MODULES:
            if isinstance(module_info, list) and len(module_info) == 2:
                install_name = module_info[0]
            else:
                install_name = module_info
            
            # Get module description using the smart lookup function
            description = get_description(install_name)
            
            # Check installation status
            if main.dependency_check_complete:
                is_installed = main.dependency_installation_status.get(install_name, False)
                status_icon = 'CHECKMARK' if is_installed else 'X'
                status_text = "Installed" if is_installed else "Failed"
            elif main.dependency_check_running:
                if install_name in main.dependency_installation_status:
                    is_installed = main.dependency_installation_status[install_name]
                    status_icon = 'CHECKMARK' if is_installed else 'X'
                    status_text = "Installed" if is_installed else "Failed"
                else:
                    status_icon = 'TIME'
                    status_text = "Pending"
            else:
                status_icon = 'QUESTION'
                status_text = "Unknown"
            
            # Module row
            module_box = col.box()
            module_col = module_box.column(align=True)
            
            # Module name and status
            row = module_col.row()
            row.label(text=str(install_name), icon='PACKAGE')
            row.label(text=status_text, icon=status_icon)
            
            # Description
            desc_row = module_col.row()
            desc_row.scale_y = 0.8
            desc_row.label(text=description)

        if platform.system() == 'Windows':
            available, detail = main.get_dxgi_probe_result()
            module_box = col.box()
            module_col = module_box.column(align=True)
            row = module_col.row()
            row.label(text="DXGI Desktop Duplication", icon='PACKAGE')
            row.label(
                text="Built into Windows" if available else "Unavailable",
                icon='CHECKMARK' if available else 'X',
            )
            desc_row = module_col.row()
            desc_row.scale_y = 0.8
            desc_row.label(
                text="Low-latency screen capture for streaming; no download needed"
                if available else f"Streaming uses MSS instead ({detail})"
            )

def unregister():
    """Unregister the addon classes, properties, and clean up resources."""
    def safe_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            try:
                name = getattr(fn, "__name__", str(fn))
            except Exception:
                name = "call"
            print(f"Camera Controller: Unregister step failed ({name}): {e}")
            return None

    def safe_unregister_timer(timer_fn):
        if not timer_fn:
            return
        try:
            if bpy.app.timers.is_registered(timer_fn):
                bpy.app.timers.unregister(timer_fn)
        except Exception as e:
            print(f"Camera Controller: Failed to unregister timer: {e}")

    global server_running, udp_socket
    server_running = False
    safe_call(update_manager.shutdown)

    try:
        import sys as _sys
        if "cv2" in _sys.modules:
            print("Camera Controller: Warning: OpenCV (cv2) is loaded. On Windows this can prevent Blender from deleting the extension folder until Blender is restarted.")
    except Exception:
        pass

    safe_unregister_timer(_zoom_init_timer_cb)
    safe_unregister_timer(_temp_cleanup_timer_cb)
    safe_unregister_timer(_streaming_availability_timer_cb)
    safe_unregister_timer(_dependency_start_thread_timer_cb)
    safe_unregister_timer(_dependency_completion_message_timer_cb)

    try:
        from . import utils as _utils
        safe_unregister_timer(getattr(_utils, "update_dependency_progress_ui", None))
        safe_unregister_timer(getattr(_utils, "frame_update_timer", None))
    except Exception:
        pass

    safe_call(server.stop_server)
    safe_call(object_control_mode.reset_runtime_state)
    if getattr(server, "server_thread", None):
        try:
            if server.server_thread.is_alive():
                server.server_thread.join(timeout=2.0)
        except Exception as e:
            print(f"Camera Controller: Error waiting server thread: {e}")

    safe_call(server.unregister_server_handlers)
    safe_call(camera_controller.unregister_frame_synced_update)
    safe_call(camera_controller.unregister_camera_timers)
    safe_call(camera_controller.unregister_camera_handlers)
    safe_call(camera_controller.unregister_record_handler)
    safe_call(camera_controller.unregister_zoom_handler)

    if udp_socket:
        safe_call(udp_socket.close)
        udp_socket = None

    safe_call(panels.unregister_panels)
    safe_call(operators.unregister_operators)
    safe_call(bpy.utils.unregister_class, CameraControllerPreferences)

    pkg = __package__ or __name__.rsplit(".", 1)[0]
    monitor_setup_mod = sys.modules.get(f"{pkg}.monitor_setup")
    if monitor_setup_mod and hasattr(monitor_setup_mod, "unregister_monitor_setup"):
        safe_call(monitor_setup_mod.unregister_monitor_setup)

    safe_call(lambda: __import__(f"{__package__}.camera_leveler", fromlist=["cleanup_camera_leveler"]).cleanup_camera_leveler())
    safe_call(lambda: __import__(f"{__package__}.auto_crop_debug_overlay", fromlist=["cleanup_auto_crop_debug_overlay"]).cleanup_auto_crop_debug_overlay())
    safe_call(lambda: __import__(f"{__package__}.streaming_warning_overlay", fromlist=["cleanup_streaming_warning_overlay"]).cleanup_streaming_warning_overlay())
    safe_call(lambda: __import__(f"{__package__}.grid_lines", fromlist=["cleanup_grid_lines"]).cleanup_grid_lines())

    try:
        from .viewport_updater import stop_viewport_monitoring as _stop_viewport_monitoring
        safe_call(_stop_viewport_monitoring)
    except Exception:
        pass
    try:
        from .blender_viewport.viewport_updater import stop_viewport_monitoring as _stop_viewport_monitoring2
        safe_call(_stop_viewport_monitoring2)
    except Exception:
        pass

    if dependency_modules_loaded:
        try:
            from .streaming_manager import cleanup_streaming
            safe_call(cleanup_streaming)
        except Exception:
            pass
        try:
            from .crop_config_server import stop_config_server
            safe_call(stop_config_server)
        except Exception:
            pass

    try:
        object_control_mode.unregister_properties()
        del bpy.types.Scene.butterworth_factor
        del bpy.types.Scene.auto_butter_smooth
        del bpy.types.Scene.auto_gaussian_smooth
        del bpy.types.Scene.auto_butterworth_smooth
        del bpy.types.Scene.gaussian_factor
        del bpy.types.Scene.auto_gaussian_smooth_zoom
        del bpy.types.Scene.acceleration_factor
        del bpy.types.Scene.world_tracking_scale
        del bpy.types.Scene.zoom_factor
        del bpy.types.Scene.server_qr_path
        del bpy.types.Scene.debug_mode
        del bpy.types.Scene.streaming_auto_crop_debug_overlay
        del bpy.types.Scene.streaming_show_resolution_warning
        del bpy.types.Scene.recording_telemetry_enabled
        del bpy.types.Scene.record_location_enabled
        del bpy.types.Scene.record_rotation_enabled
        del bpy.types.Scene.lock_height
        del bpy.types.Scene.locked_height
        del bpy.types.Scene.lock_horizon
        del bpy.types.Scene.keyframe_threshold
        del bpy.types.Scene.smooth_min_cutoff
        del bpy.types.Scene.smooth_beta
        del bpy.types.Scene.smooth_enabled
        del bpy.types.Scene.sync_live_motion_to_animation
        del bpy.types.Scene.udp_port
        del bpy.types.Scene.require_secure_connection
        del bpy.types.Scene.streaming_port
        del bpy.types.Scene.streaming_jpeg_quality
        del bpy.types.Scene.streaming_capture_backend
        del bpy.types.Scene.streaming_codec
        del bpy.types.Scene.streaming_config_port
        del bpy.types.Scene.streaming_auto_open_browser
        del bpy.types.Scene.streaming_use_manual_fallback
        del bpy.types.Scene.streaming_auto_valid
        del bpy.types.Scene.streaming_auto_status
        del bpy.types.Scene.streaming_monitor
        del bpy.types.Scene.streaming_selected_monitor
        del bpy.types.Scene.streaming_crop_x
        del bpy.types.Scene.streaming_crop_y
        del bpy.types.Scene.streaming_crop_width
        del bpy.types.Scene.streaming_crop_height
        del bpy.types.Scene.streaming_setup_complete
        del bpy.types.Scene.dependency_installation_progress
        del bpy.types.Scene.camera_leveler_visible
        del bpy.types.Scene.camera_leveler_scale
        del bpy.types.Scene.huds_enabled
        del bpy.types.Scene.grid_lines_visible
        del bpy.types.Scene.grid_horizontal_lines
        del bpy.types.Scene.grid_vertical_lines
        del bpy.types.Scene.pause_3d_animation_during_bake
        del bpy.types.Scene.bcc_section_server_expanded
        del bpy.types.Scene.bcc_section_streaming_expanded
        del bpy.types.Scene.bcc_section_settings_expanded
    except Exception:
        pass

    try:
        del bpy.types.Camera.lens_unit_update
    except Exception:
        pass

    safe_call(qr_code_generator.cleanup_preview_collections)

    print("Camera Controller: Successfully unregistered all components")

# Main entry point for running the addon
if __name__ == "__main__":
    register()
