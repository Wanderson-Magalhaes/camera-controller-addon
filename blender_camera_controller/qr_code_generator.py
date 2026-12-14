###############################################################################
# Camera Controller - QR Code Generator Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import os
import sys
import threading
import tempfile
import importlib
import time
import bpy
from bpy.utils import previews

# Module-level variables for dependency state
qrcode = None
qrcode_installing = False
qrcode_install_complete = False
qr_code_generation_attempts = 0
MAX_QR_GENERATION_ATTEMPTS = 10

# Preview collections for QR codes
preview_collections = {}

# QR code key
new_qr_key = None

# Import centralized module access
from .module_access import get_main_module

def debug_print(*args, **kwargs):
    """Print debug messages only if debug mode is enabled."""
    try:
        if bpy.context.scene.debug_mode:
            print(*args, **kwargs)
    except (AttributeError, RuntimeError):
        pass

def get_help_flag_file_path():
    """Get the path for the help flag file based on addon version"""
    main = get_main_module()
    addon_dir = os.path.dirname(os.path.realpath(__file__))
    if main is not None and hasattr(main, "ADDON_VERSION"):
        version_string = "_".join(map(str, main.ADDON_VERSION))
    elif main is not None and hasattr(main, "VERSION"):
        version_string = str(main.VERSION).replace(".", "_")
    else:
        version_string = "unknown"
    flag_filename = f"bcc_help_shown_v{version_string}.txt"
    return os.path.join(addon_dir, flag_filename)

def is_first_time_user():
    """Check if this is the first time the user is starting the server"""
    flag_file_path = get_help_flag_file_path()
    return not os.path.exists(flag_file_path)

def mark_help_as_shown():
    """Create the flag file to mark that help has been shown"""
    main = get_main_module()
    VERSION = main.VERSION
    flag_file_path = get_help_flag_file_path()
    addon_dir = os.path.dirname(flag_file_path)
    
    try:
        # Ensure addon directory exists
        if not os.path.exists(addon_dir):
            os.makedirs(addon_dir)
            if os.name != 'nt':  # Not Windows
                os.chmod(addon_dir, 0o755)
        
        # Create the flag file
        with open(flag_file_path, 'w', encoding='utf-8') as f:
            f.write(f"Help modal shown for Camera Controller v{VERSION}\n")
            f.write(f"Timestamp: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        
        # Set file permissions (not Windows)
        if os.name != 'nt':
            os.chmod(flag_file_path, 0o644)
        
        debug_print(f"Help flag file created: {flag_file_path}")
        return True
        
    except Exception as e:
        debug_print(f"Error creating help flag file: {e}")
        return False

def clean_old_help_flags():
    """Remove old version flag files to keep addon directory clean"""
    addon_dir = os.path.dirname(os.path.realpath(__file__))
    current_flag = os.path.basename(get_help_flag_file_path())
    
    try:
        for file in os.listdir(addon_dir):
            if file.startswith("bcc_help_shown_v") and file.endswith(".txt") and file != current_flag:
                try:
                    os.remove(os.path.join(addon_dir, file))
                    debug_print(f"Removed old help flag: {file}")
                except:
                    pass
    except Exception as e:
        debug_print(f"Error cleaning old help flags: {e}")

def generate_qr_code():
    """Generate QR code for server connection"""
    global qrcode, new_qr_key, qr_code_generation_attempts
    
    # Get server info from parent module - import at runtime to get latest values
    from .server import get_server_status
    
    server_status = get_server_status()
    server_ip = server_status['ip']
    server_port = bpy.context.scene.udp_port
    
    # Increment attempt counter
    qr_code_generation_attempts += 1
    
    # Check if we've exceeded maximum attempts
    if qr_code_generation_attempts > MAX_QR_GENERATION_ATTEMPTS:
        debug_print("Maximum QR code generation attempts reached. Giving up.")
        return None
    
    try:
        # Try to import qrcode again
        importlib.invalidate_caches()
        
        # Check if qrcode module is available in common locations
        qrcode_found = False
        
        # First try direct import
        try:
            import qrcode as qrcode_module
            qrcode = qrcode_module
            qrcode_found = True
            debug_print("Successfully imported qrcode module directly")
        except ImportError:
            # Check common installation locations
            modules_dir = None
            if hasattr(bpy.utils, "extension_path_user") and bpy.app.version >= (4, 2, 0):
                try:
                    modules_dir = bpy.utils.extension_path_user(__package__, path="modules", create=True)
                except Exception:
                    modules_dir = None

            if not modules_dir:
                if hasattr(bpy.utils, "extension_path_user") and bpy.app.version >= (4, 2, 0):
                    debug_print("Extension modules directory is not available yet. Waiting for dependency installer.")
                    return 5.0
                modules_dir = os.path.join(os.path.dirname(os.path.realpath(__file__)), "modules")
            addon_dir = os.path.dirname(os.path.realpath(__file__))
            
            # Check if qrcode folder exists in modules directory
            modules_qrcode_path = os.path.join(modules_dir, "qrcode")
            addon_qrcode_path = os.path.join(addon_dir, "qrcode")
            
            if os.path.exists(modules_qrcode_path):
                debug_print(f"Found qrcode folder in modules directory: {modules_qrcode_path}")
                # Add modules directory to path if not already there
                if modules_dir not in sys.path:
                    sys.path.insert(0, modules_dir)
                    debug_print(f"Added {modules_dir} to sys.path")
                
                try:
                    importlib.invalidate_caches()
                    import qrcode as qrcode_module
                    qrcode = qrcode_module
                    qrcode_found = True
                    debug_print("Successfully imported qrcode from modules directory")
                except ImportError as e:
                    debug_print(f"Failed to import qrcode from modules directory: {e}")
            
            elif os.path.exists(addon_qrcode_path):
                debug_print(f"Found qrcode folder in addon directory: {addon_qrcode_path}")
                # Add addon directory to path if not already there
                if addon_dir not in sys.path:
                    sys.path.insert(0, addon_dir)
                    debug_print(f"Added {addon_dir} to sys.path")
                
                try:
                    importlib.invalidate_caches()
                    import qrcode as qrcode_module
                    qrcode = qrcode_module
                    qrcode_found = True
                    debug_print("Successfully imported qrcode from addon directory")
                except ImportError as e:
                    debug_print(f"Failed to import qrcode from addon directory: {e}")
            
            if not qrcode_found:
                debug_print("qrcode module not found in any location. Dependency manager should install it.")
                debug_print(f"Checked locations: {modules_qrcode_path}, {addon_qrcode_path}")
                return 5.0  # Try again in 5 seconds (give dependency manager more time)
        
        # If we got here, qrcode is successfully imported
        if qrcode is not None:
            # The video key changes every server session, so it is part of the cache name.
            from .module_access import get_main_module
            from .video_crypto import key_id, key_to_qr
            # Persistent pairing key + computer id: scanned once, stored by the app.
            main_module = get_main_module()
            video_key = getattr(main_module, "pairing_key", None)
            server_id = getattr(main_module, "pairing_server_id", None)
            key_suffix = f"_{key_id(video_key)}" if video_key else ""
            new_qr_key = f"qrcode_{server_ip}_{server_port}{key_suffix}"
            # Create both formats: direct IP:PORT and custom URL scheme. Older apps
            # ignore the extra `k` parameter (the low-latency video key).
            qr_data = f"bcc://connect?ip={server_ip}&port={server_port}"
            if video_key and server_id:
                qr_data += f"&k={key_to_qr(video_key)}&s={server_id}"
            
            # Create a dedicated directory in the addon folder for QR codes
            addon_dir = os.path.dirname(os.path.realpath(__file__))
            qr_cache_dir = os.path.join(addon_dir, "qr_cache")
            
            # Create the cache directory if it doesn't exist
            if not os.path.exists(qr_cache_dir):
                try:
                    os.makedirs(qr_cache_dir)
                    # Set directory permissions to 755 (rwxr-xr-x)
                    if os.name != 'nt':  # Skip on Windows
                        os.chmod(qr_cache_dir, 0o755)
                    debug_print(f"Created QR cache directory at: {qr_cache_dir}")
                except Exception as e:
                    debug_print(f"Failed to create QR cache directory: {e}")
                    # Fall back to system temp directory
                    qr_cache_dir = tempfile.gettempdir()
            
            # Try to save in our addon cache directory first
            temp_path = os.path.join(qr_cache_dir, f"{new_qr_key}.png")
            
            # Clean up old QR codes
            try:
                for file in os.listdir(qr_cache_dir):
                    if file.startswith("qrcode_") and file.endswith(".png") and file != f"{new_qr_key}.png":
                        try:
                            os.remove(os.path.join(qr_cache_dir, file))
                            debug_print(f"Removed old QR code: {file}")
                        except:
                            pass
            except Exception as e:
                debug_print(f"Error cleaning up old QR codes: {e}")
            
            # Generate QR code
            try:
                qr = qrcode.make(qr_data)
                qr.save(temp_path)
                
                # Set file permissions to 644 (rw-r--r--)
                if os.name != 'nt':  # Skip on Windows
                    os.chmod(temp_path, 0o644)
                    
                debug_print("QR code generated at:", temp_path)
                
                # Verify the file exists and is readable
                if not os.path.exists(temp_path) or not os.access(temp_path, os.R_OK):
                    raise Exception(f"Generated QR code file is not accessible: {temp_path}")
                
                # Safely set the QR path in scene properties
                try:
                    if bpy.context and bpy.context.scene:
                        bpy.context.scene.server_qr_path = temp_path
                        debug_print(f"Set QR path in scene: {temp_path}")
                    else:
                        debug_print("No valid context to set QR path")
                except Exception as e:
                    debug_print(f"Error setting QR path in scene: {e}")
            except Exception as e:
                debug_print(f"Failed to save QR code to addon cache directory: {e}")
                # Fall back to system temp directory as a last resort
                temp_path = os.path.join(tempfile.gettempdir(), f"{new_qr_key}.png")
                try:
                    qr = qrcode.make(qr_data)
                    qr.save(temp_path)
                    
                    # Set permissions on the temp file too
                    if os.name != 'nt':  # Skip on Windows
                        os.chmod(temp_path, 0o644)
                        
                    debug_print("QR code fallback generated at:", temp_path)
                    # Safely set the QR path in scene properties
                    try:
                        if bpy.context and bpy.context.scene:
                            bpy.context.scene.server_qr_path = temp_path
                            debug_print(f"Set fallback QR path in scene: {temp_path}")
                        else:
                            debug_print("No valid context to set fallback QR path")
                    except Exception as e:
                        debug_print(f"Error setting fallback QR path in scene: {e}")
                except Exception as e2:
                    debug_print(f"Failed to save QR code to system temp directory: {e2}")
                    return 2.0  # Try again in 2 seconds
            
            # Load QR code into preview collection
            pcoll = preview_collections["generated"]
            # If a QR code already exists, remove it before loading the new one.
            if new_qr_key in pcoll:
                try:
                    del pcoll[new_qr_key]
                    debug_print(f"Removed existing QR code: {new_qr_key}")
                except Exception as e:
                    debug_print(f"Error removing existing QR code: {e}")
            
            try:
                pcoll.load(new_qr_key, temp_path, 'IMAGE')
                debug_print(f"Successfully loaded QR code into preview collection: {new_qr_key}")
                
                # Force UI redraw to show the QR code - with safe context checking
                try:
                    if bpy.context and bpy.context.screen:
                        for area in bpy.context.screen.areas:
                            if area.type == 'VIEW_3D':
                                area.tag_redraw()
                        debug_print("UI redraw triggered for QR code display")
                    else:
                        debug_print("No valid screen context for UI redraw")
                except Exception as e:
                    debug_print(f"Error during UI redraw: {e}")
                
                # Reset attempt counter on success
                qr_code_generation_attempts = 0
                debug_print("QR code generation completed successfully")
                return None  # Don't repeat the timer
            except Exception as e:
                debug_print(f"Failed to load QR code into preview collection: {e}")
                debug_print(f"Preview collection available: {'generated' in preview_collections}")
                if 'generated' in preview_collections:
                    debug_print(f"Preview collection items: {list(preview_collections['generated'].keys())}")
                return 2.0  # Try again in 2 seconds
        else:
            debug_print(f"QR code module still not available (attempt {qr_code_generation_attempts})")
            return 2.0  # Try again in 2 seconds
    except Exception as e:
        debug_print(f"QR Code generation failed (attempt {qr_code_generation_attempts}):", e)
        return 2.0  # Try again in 2 seconds

def install_qrcode():
    """Install the qrcode module using the dependency manager."""
    global qrcode_install_complete
    
    try:
        # Use the dependency manager to install qrcode
        from .dependency_manager import DependencyManager
        
        # Create dependency manager instance for qrcode only
        dep_manager = DependencyManager(['qrcode[pil]'], prefer_extension_storage=True)
        
        # Check and install if needed
        success = dep_manager.ensure_dependencies()
        
        if success:
            qrcode_install_complete = True
            debug_print("qrcode module successfully installed via dependency manager")
        else:
            debug_print("Failed to install qrcode module via dependency manager")
            qrcode_install_complete = False
            
    except Exception as e:
        debug_print("Failed to install qrcode:", e)
        qrcode_install_complete = False

def install_qrcode_async():
    """Run asynchronous installation in a new thread."""
    global qrcode_installing, qrcode_install_complete
    # Run asynchronous installation in a new thread.
    qrcode_installing = True
    qrcode_install_complete = False
    
    def installation_thread():
        global qrcode_installing, qrcode_install_complete
        main = get_main_module()
        install_qrcode()
        qrcode_installing = False
        # Schedule QR code generation if server is running
        if main.server_running:
            bpy.app.timers.register(generate_qr_code, first_interval=1.0)
    
    thread = threading.Thread(target=installation_thread)
    thread.start()

def init_qrcode():
    """Initialize QR code functionality"""
    global qrcode
    try:
        import qrcode as qrcode_module
        qrcode = qrcode_module
        debug_print("QR code module imported successfully")
    except ImportError:
        qrcode = None
        debug_print("qrcode module not found. Will be handled by dependency manager...")
        # Don't start async installation here - let the dependency manager handle it

def init_preview_collections():
    """Initialize preview collections for QR codes"""
    global preview_collections
    preview_collections["generated"] = previews.new()
    debug_print("Preview collections initialized for QR codes")

def cleanup_preview_collections():
    """Clean up preview collections"""
    global preview_collections
    for pcoll in list(preview_collections.values()):
        try:
            previews.remove(pcoll)
        except Exception:
            pass
    preview_collections.clear()

def get_qr_code_info():
    """Get QR code display information"""
    global new_qr_key, preview_collections
    
    if "generated" in preview_collections and new_qr_key and new_qr_key in preview_collections["generated"]:
        return {
            'available': True,
            'icon_id': preview_collections["generated"][new_qr_key].icon_id,
            'key': new_qr_key
        }
    
    debug_print("QR code not available")
    return {'available': False}

def force_qr_code_generation():
    """Force QR code generation retry (called after dependency installation)"""
    global qr_code_generation_attempts
    # Reset attempt counter and try to generate QR code
    qr_code_generation_attempts = 0
    debug_print("Forcing QR code generation retry after dependency installation")
    
    # Check if server is running before attempting QR generation
    main = get_main_module()
    if main.server_running:
        # Schedule QR code generation
        bpy.app.timers.register(generate_qr_code, first_interval=1.0)
        debug_print("Scheduled QR code generation")
    else:
        debug_print("Server not running, QR code generation skipped")

def trigger_qr_code_generation():
    """Manually trigger QR code generation (for debugging)"""
    global qr_code_generation_attempts
    qr_code_generation_attempts = 0
    debug_print("Manually triggering QR code generation")
    
    # Check if server is running
    main = get_main_module()
    if main.server_running:
        # Schedule immediate QR code generation
        bpy.app.timers.register(generate_qr_code, first_interval=0.1)
        debug_print("Scheduled immediate QR code generation")
        return True
    else:
        debug_print("Server not running, cannot generate QR code")
        return False
