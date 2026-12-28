###############################################################################
# Camera Controller - Streaming Manager Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import threading
import time
import webbrowser
import platform
import importlib
import importlib.util
import bpy
from .utils import debug_print, get_local_ip
from .streaming_settings import (
    STREAMING_CODEC_DEFAULT,
    normalize_streaming_codec,
    CAPTURE_BACKEND_DEFAULT,
    JPEG_QUALITY_DEFAULT,
    normalize_capture_backend,
    normalize_jpeg_quality,
)

# Cache for monitor list to prevent repeated enumeration
_cached_monitor_list = None
_cache_timestamp = 0
_cache_duration = 5.0  # Cache for 5 seconds

# Callback(s) for streaming state changes
_streaming_state_callbacks = []

# Import viewport capture functions
try:
    from .blender_viewport_capture import (
        validate_camera_streaming_requirements,
        get_camera_capture_area
    )
    from .auto_crop_detector import apply_auto_capture_to_scene, build_auto_crop_sample
    from .viewport_updater import start_viewport_monitoring, stop_viewport_monitoring
    VIEWPORT_CAPTURE_AVAILABLE = True
    debug_print("✓ Viewport capture functions imported successfully")
except ImportError as e:
    debug_print(f"✗ Viewport capture not available: {e}")
    VIEWPORT_CAPTURE_AVAILABLE = False
    apply_auto_capture_to_scene = None
    build_auto_crop_sample = None

def _find_spec(module_name):
    try:
        return importlib.util.find_spec(module_name)
    except Exception:
        return None

def _has_module(module_name):
    return _find_spec(module_name) is not None

def _get_mss_class():
    try:
        if platform.system() == 'Linux':
            from mss.linux import MSS
        elif platform.system() == 'Darwin':
            from mss.darwin import MSS
        else:
            from mss.windows import MSS
        return MSS
    except Exception:
        return None

def _check_streaming_availability():
    if not _has_module("mss"):
        return False
    if not _has_module("flask"):
        return False
    if not _has_module("PIL"):
        return False
    if not _has_module("numpy"):
        return False
    if not _has_module("cv2"):
        return False
    if not _has_module("simplejpeg"):
        return False
    pkg = __package__ or __name__.rsplit(".", 1)[0]
    if not _has_module(f"{pkg}.stream_server"):
        return False
    return True

STREAMING_AVAILABLE = _check_streaming_availability()
WebScreenStreamer = None

# Global streaming state
streaming_server = None
streaming_thread = None
streaming_running = False

# Note: Dependencies now managed by main addon dependency system

def reload_streaming_modules():
    """Attempt to reload streaming modules after dependencies are installed"""
    global STREAMING_AVAILABLE
    
    importlib.invalidate_caches()
    STREAMING_AVAILABLE = _check_streaming_availability()
    if STREAMING_AVAILABLE:
        try:
            get_available_monitors()
        except Exception:
            pass
        try:
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        area.tag_redraw()
        except Exception:
            pass
    return STREAMING_AVAILABLE

# Import centralized module access
from .module_access import get_main_module

def get_available_monitors_dynamic(self, context):
    """Get list of available monitors - checks availability at runtime (Blender callback)"""
    global _cached_monitor_list, _cache_timestamp
    
    current_time = time.time()
    
    # Return cached list if it's still valid
    if _cached_monitor_list and (current_time - _cache_timestamp) < _cache_duration:
        return _cached_monitor_list
    
    if not _check_streaming_availability():
        _cached_monitor_list = [("0", "Streaming not available", "Dependencies missing")]
        _cache_timestamp = current_time
        return _cached_monitor_list
    
    try:
        mss_class = _get_mss_class()
        if not mss_class:
            raise Exception("MSS backend unavailable")

        with mss_class() as mss_instance:
            monitors = mss_instance.monitors
            monitor_list = []
            
            for i, monitor in enumerate(monitors):
                if i == 0:
                    continue  # Skip "All Monitors Combined" option
                else:
                    name = f"Monitor {i}"
                    desc = f"{monitor['width']}x{monitor['height']} at ({monitor['left']}, {monitor['top']})"
                
                monitor_list.append((str(i), name, desc))
            
            # Only print debug message if we're actually updating the cache
            if not _cached_monitor_list or (current_time - _cache_timestamp) >= _cache_duration:
                debug_print(f"Found {len(monitor_list)} monitors")
            
            _cached_monitor_list = monitor_list
            _cache_timestamp = current_time
            return monitor_list
            
    except Exception as e:
        debug_print(f"Error getting monitors: {e}")
        _cached_monitor_list = [("1", "Monitor 1 (Default)", "Default monitor")]
        _cache_timestamp = current_time
        return _cached_monitor_list

def get_available_monitors():
    """Legacy function for backward compatibility"""
    return get_available_monitors_dynamic(None, None)

def refresh_monitor_cache():
    """Force refresh of monitor cache"""
    global _cached_monitor_list, _cache_timestamp
    _cached_monitor_list = None
    _cache_timestamp = 0
    debug_print("Monitor cache refreshed")


def _calculate_limited_stream_resolution(width, height, max_output_long_edge):
    try:
        width = int(width)
        height = int(height)
        max_output_long_edge = max(0, int(max_output_long_edge or 0))
    except Exception:
        return None

    if width <= 0 or height <= 0:
        return None
    if max_output_long_edge <= 0:
        return (width, height)

    long_edge = max(width, height)
    if long_edge <= max_output_long_edge:
        return (width, height)

    scale = max_output_long_edge / float(long_edge)
    return (
        max(1, int(round(width * scale))),
        max(1, int(round(height * scale))),
    )

def apply_streaming_inner_crop(scene, capture_area):
    if not scene or not capture_area:
        return capture_area

    if getattr(scene, "streaming_use_manual_fallback", False):
        return capture_area

    try:
        width = int(capture_area.get("width", 0))
        height = int(capture_area.get("height", 0))
        if width <= 0 or height <= 0:
            return capture_area

        crop = int(getattr(scene, "streaming_inner_crop_px", 4))
        crop = max(1, min(10, crop))

        new_width = max(1, width - (crop * 2))
        new_height = max(1, height - (crop * 2))

        result = dict(capture_area)
        result["left"] = int(result.get("left", 0)) + crop
        result["top"] = int(result.get("top", 0)) + crop
        result["width"] = int(new_width)
        result["height"] = int(new_height)
        return result
    except Exception:
        return capture_area


def _build_manual_capture_area(scene):
    """Build MSS capture data from the legacy manual crop properties."""
    selected_monitor = getattr(scene, 'streaming_selected_monitor', 0)
    crop_x = getattr(scene, 'streaming_crop_x', 0)
    crop_y = getattr(scene, 'streaming_crop_y', 0)
    crop_width = getattr(scene, 'streaming_crop_width', 0)
    crop_height = getattr(scene, 'streaming_crop_height', 0)

    if selected_monitor == 0:
        raise Exception("Manual fallback requires a selected display.")
    if crop_width <= 0 or crop_height <= 0:
        raise Exception("Manual fallback requires a valid crop area.")

    mss_class = _get_mss_class()
    if not mss_class:
        raise Exception("Screen capture backend unavailable.")

    with mss_class() as mss_instance:
        monitors = mss_instance.monitors
        if selected_monitor >= len(monitors):
            raise Exception(f"Invalid monitor index: {selected_monitor}")
        monitor = monitors[selected_monitor]
        absolute_x = monitor['left'] + crop_x
        absolute_y = monitor['top'] + crop_y

    return {
        'monitor_id': selected_monitor,
        'monitor': selected_monitor,
        'capture_area': {
            'left': absolute_x,
            'top': absolute_y,
            'width': crop_width,
            'height': crop_height,
            'monitor_id': selected_monitor,
        },
        'area_size': (crop_width, crop_height),
        'mode': 'manual',
        'message': "Manual fallback crop ready.",
    }


def resolve_streaming_capture(scene):
    """Resolve the capture area using automatic framing or the legacy manual fallback."""
    use_manual_fallback = getattr(scene, 'streaming_use_manual_fallback', False)

    if not use_manual_fallback:
        if not VIEWPORT_CAPTURE_AVAILABLE or not build_auto_crop_sample or not apply_auto_capture_to_scene:
            scene.streaming_auto_valid = False
            scene.streaming_auto_status = "Automatic framing is unavailable because viewport integration could not be loaded."
            raise Exception(scene.streaming_auto_status)

        sample = build_auto_crop_sample()
        apply_auto_capture_to_scene(scene, sample)
        if sample.get("ok"):
            capture_area = apply_streaming_inner_crop(scene, sample['capture_absolute'])
            return {
                'monitor_id': int(capture_area['monitor_id']),
                'monitor': int(capture_area['monitor_id']),
                'capture_area': capture_area,
                'area_size': (int(capture_area['width']), int(capture_area['height'])),
                'mode': 'auto',
                'message': sample.get('status', "Automatic framing ready."),
            }

        raise Exception(sample.get('error', "Automatic framing is unavailable."))

    scene.streaming_auto_valid = False
    scene.streaming_auto_status = "Manual fallback enabled."
    return _build_manual_capture_area(scene)

def update_streaming_crop_area(crop_data):
    """Update streaming server with new crop area in real-time"""
    global streaming_server
    
    try:
        if streaming_server and hasattr(streaming_server, 'update_crop_area'):
            try:
                from .streaming_warning_overlay import notify_streaming_warning_overlay_capture_changed
            except Exception:
                notify_streaming_warning_overlay_capture_changed = None

            # Update the streaming server's crop area
            streaming_server.update_crop_area(crop_data)
            if notify_streaming_warning_overlay_capture_changed:
                notify_streaming_warning_overlay_capture_changed(crop_data)
            debug_print(f"Updated streaming crop area: {crop_data}")
            return True
        else:
            debug_print("Streaming server not available for crop update")
            return False
    except Exception as e:
        debug_print(f"Error updating streaming crop area: {e}")
        return False

def add_streaming_state_callback(callback):
    """Register an additional callback for streaming state changes"""
    global _streaming_state_callbacks
    if not callback:
        return
    if callback in _streaming_state_callbacks:
        return
    _streaming_state_callbacks.append(callback)
    debug_print("Added streaming state callback")

def notify_streaming_state_change(running, event_type="status_change"):
    """Notify that streaming state has changed"""
    global _streaming_state_callbacks
    if not _streaming_state_callbacks:
        return

    payload = {
        'running': running,
        'event': event_type,
        'timestamp': time.time()
    }

    for cb in list(_streaming_state_callbacks):
        try:
            cb(payload)
        except Exception as e:
            debug_print(f"Error in streaming state callback: {e}")

def _trigger_streaming_ui_refresh():
    try:
        def refresh_ui():
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    area.tag_redraw()
            return None

        bpy.app.timers.register(refresh_ui, first_interval=0.0)
    except Exception as e:
        debug_print(f"Error triggering UI refresh: {e}")

def is_streaming_running():
    """Check if streaming server is running"""
    global streaming_running, streaming_server
    return streaming_running and streaming_server is not None

def get_streaming_status():
    """Get current streaming server status"""
    global streaming_server, streaming_running
    
    main = get_main_module()
    server_ip = getattr(main, 'server_ip', get_local_ip())
    
    # Get FPS from streaming server if available
    streaming_fps = 0.0
    mjpeg_fps = 0.0
    client_count = 0
    scene = bpy.context.scene
    jpeg_quality = normalize_jpeg_quality(
        getattr(scene, 'streaming_jpeg_quality', JPEG_QUALITY_DEFAULT)
    )
    capture_backend = None
    capture_fallback_reason = None
    if streaming_running and streaming_server:
        try:
            streaming_fps = getattr(streaming_server, 'fps_counter', 0.0)
            mjpeg_fps = getattr(streaming_server, 'mjpeg_fps_counter', 0.0)
            client_count = getattr(streaming_server, 'mjpeg_clients', 0)
            if hasattr(streaming_server, 'get_jpeg_quality'):
                jpeg_quality = streaming_server.get_jpeg_quality()
            if hasattr(streaming_server, 'get_capture_backend_status'):
                capture_backend, capture_fallback_reason = streaming_server.get_capture_backend_status()
        except Exception:
            streaming_fps = 0.0
            mjpeg_fps = 0.0
            client_count = 0
    
    return {
        'running': streaming_running,
        'ip': server_ip,
        'port': bpy.context.scene.streaming_port if hasattr(bpy.context.scene, 'streaming_port') else 8080,
        'monitor': bpy.context.scene.streaming_monitor if hasattr(bpy.context.scene, 'streaming_monitor') else "1",
        'url': (
            f"http://{server_ip}:{getattr(bpy.context.scene, 'streaming_port', 8080)}/{token_query()}"
            if streaming_running else None
        ),
        'fps': streaming_fps,
        'mjpeg_fps': mjpeg_fps,
        'clients': client_count,
        'jpeg_quality': jpeg_quality,
        'capture_backend': capture_backend,
        'capture_fallback_reason': capture_fallback_reason,
    }

def current_mjpeg_token():
    """MJPEG access token for this server session (derived from the QR key), or None."""
    key = getattr(get_main_module(), "video_session_key", None)
    if not key:
        return None
    from .video_crypto import mjpeg_token
    return mjpeg_token(key)


def token_query():
    """"?t=<token>" for URLs given to the app and the browser, or ""."""
    token = current_mjpeg_token()
    return f"?t={token}" if token else ""


def start_streaming():
    """Start the streaming server with enhanced restart support"""
    global streaming_server, streaming_thread, streaming_running
    
    if not STREAMING_AVAILABLE:
        raise Exception("Streaming dependencies not available. Please check if required packages are installed.")
    
    # Enhanced restart check - ensure complete cleanup
    if streaming_running or streaming_server is not None or streaming_thread is not None:
        debug_print("⚠️ Streaming components still active, forcing cleanup...")
        stop_streaming()  # Force cleanup first
        time.sleep(1)  # Give time for cleanup to complete
    
    debug_print("🚀 Starting streaming server...")
    
    try:
        global WebScreenStreamer
        if WebScreenStreamer is None:
            from .stream_server import WebScreenStreamer as _WebScreenStreamer
            WebScreenStreamer = _WebScreenStreamer

        scene = bpy.context.scene
        streaming_port = getattr(scene, 'streaming_port', 8080)

        resolved_capture = resolve_streaming_capture(scene)
        selected_monitor = resolved_capture['monitor']
        custom_capture_area = resolved_capture['capture_area']
        capture_width, capture_height = resolved_capture['area_size']
        capture_mode = resolved_capture['mode']

        debug_print(
            f"Using {capture_mode} capture on monitor {selected_monitor}: "
            f"{capture_width}x{capture_height} at "
            f"({custom_capture_area['left']}, {custom_capture_area['top']})"
        )

        target_fps = 60
        quality = normalize_jpeg_quality(
            getattr(scene, 'streaming_jpeg_quality', JPEG_QUALITY_DEFAULT)
        )
        max_output_long_edge = 1920
        capture_backend = normalize_capture_backend(
            getattr(scene, 'streaming_capture_backend', CAPTURE_BACKEND_DEFAULT)
        )

        resolution = None
        planned_resolution = _calculate_limited_stream_resolution(
            capture_width,
            capture_height,
            max_output_long_edge,
        )

        debug_print(
            f"Streaming settings: {target_fps} FPS, JPEG quality {quality}, "
            f"output resolution {planned_resolution or (capture_width, capture_height)}, "
            f"max output long edge {max_output_long_edge}"
        )
        
        # Create NEW streaming server instance (important for restart)
        debug_print("Creating new WebScreenStreamer instance...")
        debug_logging = bool(getattr(scene, "debug_mode", False))
        streaming_server = WebScreenStreamer(
            host='0.0.0.0',
            port=streaming_port,
            monitor=selected_monitor,
            area=(capture_width, capture_height),
            resolution=resolution,
            quality=quality,
            show_fps=False,
            target_fps=target_fps,
            debug_logging=debug_logging,
            max_output_long_edge=max_output_long_edge,
            capture_backend=capture_backend,
            access_token=current_mjpeg_token(),
        )
        debug_print("✅ WebScreenStreamer instance created")
        streaming_server.on_video_changed = _mark_video_announce_pending
        streaming_server.configure_video(video_config_from_scene(scene))
        
        # Store initial custom capture area and notify the overlay immediately.
        update_streaming_crop_area(custom_capture_area)
        debug_print("✅ Custom capture area configured")
        
        # Create NEW server thread (important for restart)
        debug_print("Creating new streaming thread...")
        streaming_thread = threading.Thread(
            target=_streaming_thread_runner,
            daemon=True,
            name="StreamingServerThread"  # Add name for easier debugging
        )
        streaming_thread.start()
        debug_print("✅ Streaming thread started")
        
        # Wait a moment for server to start with better feedback
        debug_print("Waiting for server initialization...")
        for i in range(10):  # Wait up to 5 seconds
            time.sleep(0.5)
            if streaming_running or (streaming_server and streaming_server.is_running.is_set()):
                break
            debug_print(f"  Waiting... ({i+1}/10)")
        
        # Verify startup
        if not streaming_running:
            debug_print("⚠️ Setting streaming_running flag (may have been missed)")
            streaming_running = True
        
        # Start dynamic viewport monitoring if using camera viewport capture
        if capture_mode == 'auto' and VIEWPORT_CAPTURE_AVAILABLE and hasattr(streaming_server, '_custom_capture_area'):
            try:
                start_viewport_monitoring()
                debug_print("✅ Started dynamic viewport monitoring")
            except Exception as e:
                debug_print(f"⚠️ Failed to start viewport monitoring: {e}")
        
        main = get_main_module()
        server_ip = getattr(main, 'server_ip', get_local_ip())
        debug_print(f"🎉 Streaming server started successfully on http://{server_ip}:{streaming_port}")
        
        # Notify that streaming has started
        notify_streaming_state_change(True, "started")
        _trigger_streaming_ui_refresh()
        
        return True
        
    except Exception as e:
        debug_print(f"❌ Error starting streaming server: {e}")
        # Ensure cleanup on failure
        streaming_running = False
        streaming_server = None
        streaming_thread = None
        raise e

def _streaming_thread_runner():
    """Thread runner for streaming server - safe from Blender API access"""
    global streaming_server, streaming_running
    
    try:
        if streaming_server:
            # Ensure no direct Blender API access in streaming thread
            debug_print("Starting streaming server from thread (no Blender API access)")
            from . import quiet_threads
            with quiet_threads.worker():
                streaming_server.start()
    except Exception as e:
        debug_print(f"Streaming server error: {e}")
    finally:
        streaming_running = False
        streaming_server = None

def stop_streaming():
    """Stop the streaming server with comprehensive cleanup"""
    global streaming_server, streaming_thread, streaming_running
    
    if not streaming_running:
        debug_print("Streaming server not running")
        return False
    
    debug_print("🛑 Starting streaming server shutdown...")
    
    try:
        # Step 1: Set global flag to stopping state
        streaming_running = False
        debug_print("Global streaming flag set to False")
        
        # Step 2: Stop the streaming server (this does comprehensive cleanup)
        if streaming_server:
            debug_print("Calling streaming_server.stop()...")
            success = streaming_server.stop()
            if success:
                debug_print("✅ Streaming server stopped successfully")
            else:
                debug_print("⚠️ Streaming server stop returned False")
        else:
            debug_print("No streaming server instance to stop")
        
        # Step 3: Handle the server thread
        if streaming_thread and streaming_thread.is_alive():
            debug_print("Waiting for streaming thread to finish...")
            streaming_thread.join(timeout=5.0)  # Increased timeout
            if streaming_thread.is_alive():
                debug_print("⚠️ Streaming thread did not finish within timeout")
            else:
                debug_print("✅ Streaming thread finished successfully")
        
        # Step 4: Force cleanup of global references
        debug_print("Cleaning up global references...")
        streaming_server = None
        streaming_thread = None
        
        # Step 5: Stop dynamic viewport monitoring
        if VIEWPORT_CAPTURE_AVAILABLE:
            try:
                stop_viewport_monitoring()
                debug_print("✅ Stopped dynamic viewport monitoring")
            except Exception as e:
                debug_print(f"⚠️ Error stopping viewport monitoring: {e}")
        
        # Step 6: Clear cached monitor list to force refresh on next start
        refresh_monitor_cache()
        debug_print("✅ Monitor cache cleared")
        
        # Step 7: Notify that streaming has stopped
        notify_streaming_state_change(False, "stopped")
        _trigger_streaming_ui_refresh()
        debug_print("✅ Notified streaming state change")
        
        debug_print("🎉 Streaming server stopped and cleaned up successfully!")
        return True
        
    except Exception as e:
        debug_print(f"❌ Error stopping streaming server: {e}")
        import traceback
        traceback.print_exc()
        
        # Force cleanup even if there were errors
        streaming_running = False
        streaming_server = None
        streaming_thread = None
        
        return False

def open_streaming_browser():
    """Open streaming URL in default browser"""
    status = get_streaming_status()
    if status['running'] and status['url']:
        try:
            webbrowser.open(status['url'])
            debug_print(f"Opened browser to {status['url']}")
            return True
        except Exception as e:
            debug_print(f"Error opening browser: {e}")
            return False
    return False

def cleanup_streaming():
    """Cleanup streaming resources when addon shuts down"""
    global streaming_running
    
    if streaming_running:
        debug_print("Cleaning up streaming resources...")
        stop_streaming()
    
    auto_reload_fn = globals().get("auto_reload_check")
    if auto_reload_fn:
        try:
            if bpy.app.timers.is_registered(auto_reload_fn):
                bpy.app.timers.unregister(auto_reload_fn)
                debug_print("Auto-reload timer stopped")
        except Exception:
            pass

def set_streaming_debug_logging(enabled):
    global streaming_server
    if streaming_server and hasattr(streaming_server, "set_debug_logging"):
        try:
            streaming_server.set_debug_logging(bool(enabled))
        except Exception:
            pass


def set_streaming_jpeg_quality(quality):
    """Apply a validated quality value to the active capture thread, if any."""
    global streaming_server

    normalized_quality = normalize_jpeg_quality(quality)
    server = streaming_server
    if server is None or not hasattr(server, "set_jpeg_quality"):
        return False

    try:
        applied_quality = server.set_jpeg_quality(normalized_quality)
        debug_print(f"Streaming JPEG quality updated to {applied_quality}%")
        return True
    except Exception as exc:
        debug_print(f"Could not update streaming JPEG quality: {exc}")
        return False

_video_announce_pending = threading.Event()


def _mark_video_announce_pending():
    """Called from worker threads; Blender's main-thread UDP timer re-announces."""
    # bpy timers must not be registered from this thread; the main-thread
    # dispatcher polls this flag, re-announces and redraws the panel.
    _video_announce_pending.set()


def consume_video_announce():
    """Main thread: True once after the H.264 offer changed."""
    if _video_announce_pending.is_set():
        _video_announce_pending.clear()
        return True
    return False


def video_config_from_scene(scene):
    return {
        "codec": normalize_streaming_codec(getattr(scene, "streaming_codec", STREAMING_CODEC_DEFAULT)),
        "key": (getattr(get_main_module(), "video_session_key", b"") or b"").hex(),
    }


def apply_streaming_video_settings(scene):
    """Main thread: apply the scene's codec settings to a running streamer."""
    server = streaming_server
    if server is None or not hasattr(server, "configure_video"):
        return False
    try:
        server.configure_video(video_config_from_scene(scene))
        return True
    except Exception as exc:
        debug_print(f"Could not update streaming video settings: {exc}")
        return False


def get_streaming_video_capability():
    """The ``video`` field of the UDP ``streaming`` event, or None (MJPEG only)."""
    server = streaming_server
    if server is None or not hasattr(server, "get_video_capability"):
        return None
    try:
        return server.get_video_capability()
    except Exception:
        return None


def get_streaming_video_status():
    server = streaming_server
    if server is None or not hasattr(server, "get_video_status"):
        return None
    try:
        return server.get_video_status()
    except Exception:
        return None


def handle_video_message(msg_type, client_ip, data):
    """UDP listener thread (no bpy): forward subscriptions to the publisher."""
    server = streaming_server
    if server is None or not hasattr(server, "handle_video_message"):
        return
    try:
        server.handle_video_message(msg_type, client_ip, data)
    except Exception as exc:
        debug_print(f"Error handling {msg_type}: {exc}")


def set_streaming_capture_backend(backend):
    """Apply a validated capture backend to the active capture thread, if any."""
    server = streaming_server
    if server is None or not hasattr(server, "set_capture_backend"):
        return False

    try:
        applied_backend = server.set_capture_backend(normalize_capture_backend(backend))
        debug_print(f"Streaming capture backend set to {applied_backend}")
        _trigger_streaming_ui_refresh()
        return True
    except Exception as exc:
        debug_print(f"Could not update streaming capture backend: {exc}")
        return False

# Dependency installation now handled by main addon system in __init__.py

def diagnose_dependencies():
    """Diagnose which dependencies are missing - for debugging"""
    debug_print("=== Streaming Dependencies Diagnosis ===")
    
    dependencies = [
        ("cv2", "opencv-python-headless"),
        ("simplejpeg", "simplejpeg/libjpeg-turbo"),
        ("numpy", "numpy"), 
        ("flask", "Flask"),
        ("PIL", "Pillow"),
        ("mss", "mss"),
        ("threading", "built-in"),
        ("webbrowser", "built-in"),
        ("platform", "built-in"),
        ("time", "built-in")
    ]
    
    missing_packages = []
    
    for module_name, package_name in dependencies:
        try:
            if _has_module(module_name):
                debug_print(f"  ✓ {module_name} ({package_name}) - OK")
            else:
                raise ImportError(module_name)
        except ImportError as e:
            debug_print(f"  ✗ {module_name} ({package_name}) - MISSING: {e}")
            if package_name != "built-in":
                missing_packages.append(package_name)
        except Exception as e:
            debug_print(f"  ? {module_name} ({package_name}) - ERROR: {e}")
    
    debug_print("=== End Diagnosis ===")
    
    # Suggest installation if packages are missing
    if missing_packages:
        debug_print(f"Missing packages detected: {missing_packages}")
        debug_print("These will be installed automatically by the addon's dependency system")
        debug_print("Restart Blender after installation completes to enable streaming")
    
    return STREAMING_AVAILABLE

try:
    if STREAMING_AVAILABLE:
        get_available_monitors()
except Exception:
    pass

# Buffer management and monitoring integration
