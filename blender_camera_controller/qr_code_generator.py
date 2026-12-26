###############################################################################
# Camera Controller - QR Code Generator Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Connection QR code shown in the sidebar.

Made with the standard library (qr_encoder.py) and handed to Blender as pixels: no pip
package and no file on disk, so it does not depend on what is installed on the computer.
"""
import os
import shutil
import time
import traceback
import bpy
from bpy.utils import previews

# Preview collections for QR codes
preview_collections = {}

# Preview key of the QR code on display
new_qr_key = None

# Why the last QR code could not be made (shown in the panel), or None
last_error = None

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

def connection_link():
    """What the QR code carries: address, pairing key and computer id."""
    from .video_crypto import key_to_qr
    main = get_main_module()
    link = f"bcc://connect?ip={main.server_ip}&port={bpy.context.scene.udp_port}"
    pairing_key = getattr(main, "pairing_key", None)
    server_id = getattr(main, "pairing_server_id", None)
    if pairing_key and server_id:
        link += f"&k={key_to_qr(pairing_key)}&s={server_id}"
    return link

def generate_qr_code():
    """Make the QR code for the running server. Main thread only. True on success."""
    global new_qr_key, last_error
    new_qr_key = None
    try:
        from . import qr_encoder
        side, pixels = qr_encoder.to_pixels(qr_encoder.encode(connection_link().encode("ascii")))
        if "generated" not in preview_collections:
            init_preview_collections()
        collection = preview_collections["generated"]
        collection.clear()
        # A new name every time: Blender may keep drawing the old image of a reused one.
        name = f"qrcode_{time.monotonic_ns()}"
        preview = collection.new(name)
        preview.image_size = (side, side)
        preview.image_pixels_float = pixels
        new_qr_key = name
        last_error = None
    except Exception as error:
        last_error = str(error) or type(error).__name__
        print("Camera Controller: could not generate the QR code")
        traceback.print_exc()
    _remove_old_qr_files()
    _redraw_viewports()
    return last_error is None

def _remove_old_qr_files():
    """Versions up to 2.8.2 saved the QR code, with the pairing key in it, as a PNG file."""
    shutil.rmtree(os.path.join(os.path.dirname(os.path.realpath(__file__)), "qr_cache"), ignore_errors=True)

def _redraw_viewports():
    try:
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except Exception as error:
        debug_print(f"Error during UI redraw: {error}")

def init_preview_collections():
    """Initialize preview collections for QR codes"""
    preview_collections["generated"] = previews.new()

def cleanup_preview_collections():
    """Clean up preview collections"""
    global new_qr_key
    new_qr_key = None
    for pcoll in list(preview_collections.values()):
        try:
            previews.remove(pcoll)
        except Exception:
            pass
    preview_collections.clear()

def get_qr_code_info():
    """Get QR code display information"""
    collection = preview_collections.get("generated")
    if collection is not None and new_qr_key and new_qr_key in collection:
        return {
            'available': True,
            'icon_id': collection[new_qr_key].icon_id,
            'key': new_qr_key
        }
    return {'available': False, 'error': last_error}

def trigger_qr_code_generation():
    """Make the QR code again if the server is running. Returns whether there is one now."""
    if not get_main_module().server_running:
        return False
    return generate_qr_code()
