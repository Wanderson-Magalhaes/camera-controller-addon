###############################################################################
# Camera Controller - Monitor Setup Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import bpy
import os
import time
import tempfile
import platform
import stat
from pathlib import Path
from bpy.utils import previews
from .utils import debug_print

# Try importing MSS for monitor capture
try:
    import mss
    from PIL import Image
    MSS_AVAILABLE = True
except ImportError:
    MSS_AVAILABLE = False

# Global variables for monitor setup
monitor_thumbnails = {}
monitor_preview_collections = {}
monitor_cache_dir = None

def init_monitor_cache():
    """Initialize monitor cache directory and preview collections"""
    global monitor_cache_dir, monitor_preview_collections
    
    try:
        # Create cache directory in temp folder
        temp_dir = tempfile.gettempdir()
        monitor_cache_dir = Path(temp_dir) / "blender_camera_controller_monitors"
        monitor_cache_dir.mkdir(exist_ok=True)
        
        # Set permissions on non-Windows systems
        if platform.system() != 'Windows':
            os.chmod(monitor_cache_dir, stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO)
        
        # Initialize preview collections if not exists
        if "monitor_thumbnails" not in monitor_preview_collections:
            monitor_preview_collections["monitor_thumbnails"] = previews.new()
        
        debug_print(f"Monitor cache initialized at: {monitor_cache_dir}")
        return True
        
    except Exception as e:
        debug_print(f"Error initializing monitor cache: {e}")
        return False

def cleanup_monitor_cache():
    """Clean up monitor cache directory and preview collections"""
    global monitor_cache_dir, monitor_preview_collections
    
    try:
        # Clear preview collections
        for pcoll in monitor_preview_collections.values():
            previews.remove(pcoll)
        monitor_preview_collections.clear()
        
        # Clean up cache files
        if monitor_cache_dir and monitor_cache_dir.exists():
            for file_path in monitor_cache_dir.glob("monitor_*.png"):
                try:
                    file_path.unlink()
                except Exception as e:
                    debug_print(f"Error removing cache file {file_path}: {e}")
        
        debug_print("Monitor cache cleaned up")
        
    except Exception as e:
        debug_print(f"Error cleaning up monitor cache: {e}")

def capture_monitor_screenshot(monitor_id):
    """Capture a full screenshot of the specified monitor and save to temp folder"""
    global monitor_cache_dir
    
    if not MSS_AVAILABLE or monitor_id not in monitor_thumbnails:
        debug_print("Cannot capture screenshot: MSS not available or invalid monitor")
        return None
    
    # Initialize cache if needed
    if not init_monitor_cache():
        return None
    
    try:
        with mss.mss() as sct:
            monitor = monitor_thumbnails[monitor_id]['monitor']
            
            # Capture monitor screenshot
            screenshot = sct.grab(monitor)
            
            # Convert to PIL Image
            img = Image.frombytes("RGB", screenshot.size, screenshot.rgb)
            
            # Save full-size screenshot for config interface
            timestamp = int(time.time() * 1000)  # milliseconds for uniqueness
            config_screenshot_filename = f"monitor_{monitor_id}_config_{timestamp}.png"
            config_screenshot_path = monitor_cache_dir / config_screenshot_filename
            img.save(config_screenshot_path, "PNG")
            
            # Set file permissions on non-Windows systems
            if platform.system() != 'Windows':
                os.chmod(config_screenshot_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
            
            debug_print(f"Captured monitor {monitor_id} screenshot: {config_screenshot_path}")
            return str(config_screenshot_path)
            
    except Exception as e:
        debug_print(f"Error capturing monitor screenshot: {e}")
        return None

def capture_monitor_thumbnails():
    """Capture thumbnails of all available monitors and cache them for Blender UI"""
    global monitor_thumbnails, monitor_cache_dir, monitor_preview_collections
    
    if not MSS_AVAILABLE:
        debug_print("MSS not available for monitor capture")
        return False
    
    # Initialize cache if needed
    if not init_monitor_cache():
        return False
    
    try:
        with mss.mss() as sct:
            monitors = sct.monitors[1:]  # Skip "All Monitors Combined"
            monitor_thumbnails.clear()
            
            # Clear existing preview collection
            pcoll = monitor_preview_collections["monitor_thumbnails"]
            pcoll.clear()
            
            for i, monitor in enumerate(monitors, 1):
                # Capture monitor screenshot
                screenshot = sct.grab(monitor)
                
                # Convert to PIL Image (MSS captures in BGRA format)
                img = Image.frombytes("RGB", screenshot.size, screenshot.rgb)
                
                # Create thumbnail (max 200x150 for UI display)
                thumbnail = img.copy()
                thumbnail.thumbnail((200, 150), Image.Resampling.LANCZOS)
                
                # Save thumbnail to cache
                cache_filename = f"monitor_{i}_thumb.png"
                cache_path = monitor_cache_dir / cache_filename
                thumbnail.save(cache_path, "PNG")
                
                # Set file permissions on non-Windows systems
                if platform.system() != 'Windows':
                    os.chmod(cache_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
                
                # Load thumbnail into Blender preview collection
                preview_key = f"monitor_{i}"
                preview = pcoll.load(preview_key, str(cache_path), 'IMAGE')
                
                # Save full-size screenshot for crop area modal
                full_cache_filename = f"monitor_{i}_full.png"
                full_cache_path = monitor_cache_dir / full_cache_filename
                img.save(full_cache_path, "PNG")
                
                # Set file permissions on non-Windows systems
                if platform.system() != 'Windows':
                    os.chmod(full_cache_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
                
                # Store monitor info
                monitor_thumbnails[i] = {
                    'monitor': monitor,
                    'name': f"Monitor {i}",
                    'resolution': f"{monitor['width']}x{monitor['height']}",
                    'position': f"({monitor['left']}, {monitor['top']})",
                    'selected': False,
                    'preview_key': preview_key,
                    'icon_id': preview.icon_id,
                    'thumbnail_path': str(cache_path),
                    'full_screenshot_path': str(full_cache_path)
                }
            
            debug_print(f"Captured and cached {len(monitor_thumbnails)} monitor thumbnails")
            return True
            
    except Exception as e:
        debug_print(f"Error capturing monitor thumbnails: {e}")
        return False

def select_monitor(monitor_id):
    """Select a monitor for streaming"""
    if monitor_id in monitor_thumbnails:
        # Store in scene properties
        scene = bpy.context.scene
        scene.streaming_selected_monitor = monitor_id
        
        # Set basic default crop area (center 60%) - simple and fast
        monitor = monitor_thumbnails[monitor_id]['monitor']
        crop_width = int(monitor['width'] * 0.6)
        crop_height = int(monitor['height'] * 0.6)
        crop_x = int((monitor['width'] - crop_width) / 2)
        crop_y = int((monitor['height'] - crop_height) / 2)
        
        # Set crop properties directly without validation
        scene.streaming_crop_x = crop_x
        scene.streaming_crop_y = crop_y
        scene.streaming_crop_width = crop_width
        scene.streaming_crop_height = crop_height
        
        debug_print(f"Selected monitor {monitor_id} with default crop: {crop_width}x{crop_height} at ({crop_x}, {crop_y})")
        return True
    
    return False

def create_crop_area(monitor_id, x, y, width, height):
    """Create crop area for the selected monitor"""
    if monitor_id not in monitor_thumbnails:
        return False
    
    monitor = monitor_thumbnails[monitor_id]['monitor']
    
    # Validate crop area bounds
    max_width = monitor['width']
    max_height = monitor['height']
    
    # Clamp values to monitor bounds
    x = max(0, min(x, max_width - 10))
    y = max(0, min(y, max_height - 10))
    width = max(10, min(width, max_width - x))
    height = max(10, min(height, max_height - y))
    
    # Store in scene properties
    scene = bpy.context.scene
    scene.streaming_selected_monitor = monitor_id
    scene.streaming_crop_x = x
    scene.streaming_crop_y = y
    scene.streaming_crop_width = width
    scene.streaming_crop_height = height
    scene.streaming_setup_complete = True
    
    debug_print(f"Created crop area: {width}x{height} at ({x}, {y}) on monitor {monitor_id}")
    return True

# Note: All operator classes (BCC_OT_monitor_setup, BCC_OT_select_monitor,
# BCC_OT_crop_area_modal, BCC_OT_crop_area_preset, BCC_OT_init_crop_defaults,
# BCC_OT_launch_crop_config, BCC_OT_update_crop_screenshot, BCC_OT_open_crop_config,
# BCC_OT_stop_crop_config) have been moved to operators.py for centralized registration.

def unregister_monitor_setup():
    """Clean up monitor setup resources (operators are unregistered in operators.py)"""
    cleanup_monitor_cache()

