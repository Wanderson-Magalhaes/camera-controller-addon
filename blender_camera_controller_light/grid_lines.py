###############################################################################
# Camera Controller - Grid Lines Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import bpy
import gpu
from gpu_extras.batch import batch_for_shader
from .utils import debug_print
from .camera_utils import (
    is_camera_view, 
    get_camera_render_frame_info
)

# Global state for grid lines
grid_lines_active = False
grid_lines_draw_handler = None

def draw_grid_lines(context):
    """
    Draw the grid lines overlay - horizontal and vertical lines.
    
    Args:
        context: Blender context
        
    Returns:
        bool: True if grid lines were drawn, False otherwise
    """
    global grid_lines_active
    
    # Check if HUDs are enabled and grid lines are visible in settings
    if not getattr(context.scene, 'huds_enabled_light', True) or not getattr(context.scene, 'grid_lines_visible_light', True):
        debug_print("HUDs disabled or grid lines hidden in settings")
        return False
    
    # Only draw if grid lines are active and we're in camera view
    if not grid_lines_active or not is_camera_view(context):
        debug_print("Grid lines not active or not in camera view")
        return False
    
    # Get comprehensive camera frame information using utility function
    frame_info = get_camera_render_frame_info(context)
    if not frame_info:
        debug_print("Could not get camera frame information")
        return False
    
    # Extract information from frame_info
    center_x = frame_info['center_x']
    center_y = frame_info['center_y']
    render_width = frame_info['width']
    render_height = frame_info['height']
    
    # Get grid line settings
    scene = context.scene
    num_horizontal = getattr(scene, 'grid_horizontal_lines_light', 2)
    num_vertical = getattr(scene, 'grid_vertical_lines_light', 2)
    
    debug_print(f"Drawing grid lines at ({center_x:.1f}, {center_y:.1f}), size={render_width:.1f}x{render_height:.1f}, h={num_horizontal}, v={num_vertical}")
    
    # Draw horizontal lines (white with 40% opacity)
    draw_horizontal_lines(context, center_x, center_y, render_width, render_height, num_horizontal, (1.0, 1.0, 1.0, 0.4))
    
    # Draw vertical lines (white with 40% opacity)
    draw_vertical_lines(context, center_x, center_y, render_width, render_height, num_vertical, (1.0, 1.0, 1.0, 0.4))
    
    return True

def draw_horizontal_lines(context, center_x, center_y, width, height, num_lines, color):
    """
    Draw horizontal grid lines.
    
    Args:
        context: Blender context
        center_x: X coordinate of center
        center_y: Y coordinate of center
        width: Width of render frame
        height: Height of render frame
        num_lines: Number of horizontal lines to draw
        color: RGBA color tuple
    """
    try:
        # Enable blending for smooth lines
        gpu.state.blend_set('ALPHA')
        
        # Set up shader for the lines
        shader = gpu.shader.from_builtin('UNIFORM_COLOR')
        shader.bind()
        shader.uniform_float("color", color)
        
        # Calculate line spacing
        if num_lines <= 1:
            # Single line at center
            line_positions = [center_y]
        else:
            # Multiple lines evenly spaced
            spacing = height / (num_lines + 1)
            line_positions = []
            for i in range(num_lines):
                y_pos = center_y - height/2 + spacing * (i + 1)
                line_positions.append(y_pos)
        
        # Draw each horizontal line
        for y_pos in line_positions:
            # Line extends across the full width
            line_vertices = [
                (center_x - width/2, y_pos),  # Left end
                (center_x + width/2, y_pos)   # Right end
            ]
            
            # Draw multiple passes for antialiasing effect
            # Draw background line first (slightly thicker and darker)
            if len(color) >= 4 and color[3] > 0.1:  # Only if not fully transparent
                # Create background color (slightly darker)
                bg_color = (color[0] * 0.3, color[1] * 0.3, color[2] * 0.3, color[3] * 0.5)
                shader.uniform_float("color", bg_color)
                
                # Draw background line (slightly offset)
                bg_line_vertices = [
                    (center_x - width/2, y_pos + 0.5),  # Left end
                    (center_x + width/2, y_pos + 0.5)   # Right end
                ]
                bg_batch = batch_for_shader(shader, 'LINES', {"pos": bg_line_vertices})
                bg_batch.draw(shader)
                
                # Draw another background line (slightly offset in other direction)
                bg_line_vertices2 = [
                    (center_x - width/2, y_pos - 0.5),  # Left end
                    (center_x + width/2, y_pos - 0.5)   # Right end
                ]
                bg_batch2 = batch_for_shader(shader, 'LINES', {"pos": bg_line_vertices2})
                bg_batch2.draw(shader)
            
            # Draw main line
            shader.uniform_float("color", color)
            batch = batch_for_shader(shader, 'LINES', {"pos": line_vertices})
            batch.draw(shader)
        
        # Disable blending to restore default state
        gpu.state.blend_set('NONE')
        
    except Exception as e:
        debug_print(f"Error drawing horizontal lines: {e}")
        # Ensure blending is disabled even on error
        gpu.state.blend_set('NONE')

def draw_vertical_lines(context, center_x, center_y, width, height, num_lines, color):
    """
    Draw vertical grid lines.
    
    Args:
        context: Blender context
        center_x: X coordinate of center
        center_y: Y coordinate of center
        width: Width of render frame
        height: Height of render frame
        num_lines: Number of vertical lines to draw
        color: RGBA color tuple
    """
    try:
        # Enable blending for smooth lines
        gpu.state.blend_set('ALPHA')
        
        # Set up shader for the lines
        shader = gpu.shader.from_builtin('UNIFORM_COLOR')
        shader.bind()
        shader.uniform_float("color", color)
        
        # Calculate line spacing
        if num_lines <= 1:
            # Single line at center
            line_positions = [center_x]
        else:
            # Multiple lines evenly spaced
            spacing = width / (num_lines + 1)
            line_positions = []
            for i in range(num_lines):
                x_pos = center_x - width/2 + spacing * (i + 1)
                line_positions.append(x_pos)
        
        # Draw each vertical line
        for x_pos in line_positions:
            # Line extends across the full height
            line_vertices = [
                (x_pos, center_y - height/2),  # Bottom end
                (x_pos, center_y + height/2)   # Top end
            ]
            
            # Draw multiple passes for antialiasing effect
            # Draw background line first (slightly thicker and darker)
            if len(color) >= 4 and color[3] > 0.1:  # Only if not fully transparent
                # Create background color (slightly darker)
                bg_color = (color[0] * 0.3, color[1] * 0.3, color[2] * 0.3, color[3] * 0.5)
                shader.uniform_float("color", bg_color)
                
                # Draw background line (slightly offset)
                bg_line_vertices = [
                    (x_pos + 0.5, center_y - height/2),  # Bottom end
                    (x_pos + 0.5, center_y + height/2)   # Top end
                ]
                bg_batch = batch_for_shader(shader, 'LINES', {"pos": bg_line_vertices})
                bg_batch.draw(shader)
                
                # Draw another background line (slightly offset in other direction)
                bg_line_vertices2 = [
                    (x_pos - 0.5, center_y - height/2),  # Bottom end
                    (x_pos - 0.5, center_y + height/2)   # Top end
                ]
                bg_batch2 = batch_for_shader(shader, 'LINES', {"pos": bg_line_vertices2})
                bg_batch2.draw(shader)
            
            # Draw main line
            shader.uniform_float("color", color)
            batch = batch_for_shader(shader, 'LINES', {"pos": line_vertices})
            batch.draw(shader)
        
        # Disable blending to restore default state
        gpu.state.blend_set('NONE')
        
    except Exception as e:
        debug_print(f"Error drawing vertical lines: {e}")
        # Ensure blending is disabled even on error
        gpu.state.blend_set('NONE')

def grid_lines_draw_callback(context):
    """
    Draw callback for the grid lines overlay.
    
    Args:
        context: Blender context
    """
    try:
        draw_grid_lines(context)
    except Exception as e:
        debug_print(f"Error in grid lines draw callback: {e}")

def start_grid_lines():
    """
    Start the grid lines overlay.
    """
    global grid_lines_active, grid_lines_draw_handler
    
    if grid_lines_active:
        debug_print("Grid lines are already active")
        return
    
    # Register the draw handler
    grid_lines_draw_handler = bpy.types.SpaceView3D.draw_handler_add(
        grid_lines_draw_callback, (bpy.context,), 'WINDOW', 'POST_PIXEL'
    )
    
    grid_lines_active = True
    debug_print("Grid lines started")
    
    # Force a redraw with context validation
    try:
        if bpy.context and bpy.context.screen:
            for area in bpy.context.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except Exception as e:
        debug_print(f"Error in start_grid_lines redraw: {e}")

def stop_grid_lines():
    """
    Stop the grid lines overlay.
    """
    global grid_lines_active, grid_lines_draw_handler
    
    if not grid_lines_active:
        debug_print("Grid lines are not active")
        return
    
    # Remove the draw handler
    if grid_lines_draw_handler:
        bpy.types.SpaceView3D.draw_handler_remove(grid_lines_draw_handler, 'WINDOW')
        grid_lines_draw_handler = None
    
    grid_lines_active = False
    debug_print("Grid lines stopped")
    
    # Force a redraw with context validation
    try:
        if bpy.context and bpy.context.screen:
            for area in bpy.context.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except Exception as e:
        debug_print(f"Error in stop_grid_lines redraw: {e}")

def is_grid_lines_active():
    """
    Check if the grid lines are currently active.
    
    Returns:
        bool: True if grid lines are active, False otherwise
    """
    return grid_lines_active

def cleanup_grid_lines():
    """
    Clean up grid lines resources.
    """
    stop_grid_lines() 
