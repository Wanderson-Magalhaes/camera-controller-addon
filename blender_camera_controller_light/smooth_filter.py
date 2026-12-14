###############################################################################
# Camera Controller - Smooth Filter Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""
Smooth Filter implementation for Camera Controller
Based on the 1€ Filter algorithm by Géry Casiez, Nicolas Roussel, and Daniel Vogel

This filter reduces jitter in real-time input data while maintaining responsiveness.
It's particularly effective for AR/VR applications where sensor data can be noisy.
"""

import time
import mathutils
from typing import List, Tuple, Optional, Union

class LowPassFilter:
    """Low-pass filter implementation for the Smooth filter."""
    
    def __init__(self, alpha: float = 0.5):
        self.alpha = alpha
        self.previous_value = None
        self.initialized = False
    
    def filter(self, value: float, alpha: Optional[float] = None) -> float:
        """Apply low-pass filter to the input value."""
        if alpha is None:
            alpha = self.alpha
            
        if not self.initialized or self.previous_value is None:
            self.previous_value = value
            self.initialized = True
            return value
        
        filtered_value = alpha * value + (1 - alpha) * self.previous_value
        self.previous_value = filtered_value
        return filtered_value
    
    def reset(self):
        """Reset the filter state."""
        self.previous_value = None
        self.initialized = False

class SmoothFilter:
    """
    Smooth filter for smoothing scalar values.
    
    Args:
        min_cutoff: Minimum cutoff frequency (Hz)
        beta: Speed coefficient (higher = more responsive to speed changes)
        d_cutoff: Cutoff frequency for derivative calculation
    """
    
    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.007, d_cutoff: float = 1.0):
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        
        self.x_filter = LowPassFilter()
        self.dx_filter = LowPassFilter()
        
        self.last_time = None
        self.last_value = None
    
    def filter(self, value: float, timestamp: Optional[float] = None) -> float:
        """Apply Smooth filter to the input value."""
        if timestamp is None:
            timestamp = time.time()
        
        # Initialize on first call
        if self.last_time is None:
            self.last_time = timestamp
            self.last_value = value
            return value
        
        # Calculate time delta
        dt = timestamp - self.last_time
        if dt <= 0:
            dt = 1e-6  # Prevent division by zero
        
        # Calculate derivative
        if self.last_value is not None:
            dx = (value - self.last_value) / dt
        else:
            dx = 0.0
        
        # Apply low-pass filter to derivative
        dx_filtered = self.dx_filter.filter(dx, self._alpha(dt, self.d_cutoff))
        
        # Calculate adaptive cutoff frequency
        cutoff = self.min_cutoff + self.beta * abs(dx_filtered)
        
        # Apply low-pass filter to main signal
        filtered_value = self.x_filter.filter(value, self._alpha(dt, cutoff))
        
        # Update state
        self.last_time = timestamp
        self.last_value = value
        
        return filtered_value
    
    def _alpha(self, dt: float, cutoff: float) -> float:
        """Calculate alpha parameter for low-pass filter."""
        tau = 1.0 / (2 * 3.14159 * cutoff)
        return 1.0 / (1.0 + tau / dt)
    
    def reset(self):
        """Reset the filter state."""
        self.x_filter.reset()
        self.dx_filter.reset()
        self.last_time = None
        self.last_value = None

class SmoothVector3Filter:
    """Smooth filter for 3D vector values (position, rotation, etc.)."""
    
    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.007, d_cutoff: float = 1.0):
        self.x_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
        self.y_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
        self.z_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
    
    def filter(self, vector: Union[mathutils.Vector, mathutils.Euler, List[float], Tuple[float, float, float]], 
               timestamp: Optional[float] = None) -> mathutils.Vector:
        """Apply Smooth filter to 3D vector."""
        if isinstance(vector, (mathutils.Vector, mathutils.Euler)):
            x, y, z = float(vector.x), float(vector.y), float(vector.z)
        else:
            x, y, z = float(vector[0]), float(vector[1]), float(vector[2])
        
        filtered_x = self.x_filter.filter(x, timestamp)
        filtered_y = self.y_filter.filter(y, timestamp)
        filtered_z = self.z_filter.filter(z, timestamp)
        
        return mathutils.Vector((filtered_x, filtered_y, filtered_z))
    
    def reset(self):
        """Reset all filter states."""
        self.x_filter.reset()
        self.y_filter.reset()
        self.z_filter.reset()
    
    def update_parameters(self, min_cutoff: float, beta: float, d_cutoff: float = 1.0):
        """Update filter parameters for all axes."""
        self.x_filter.min_cutoff = min_cutoff
        self.x_filter.beta = beta
        self.x_filter.d_cutoff = d_cutoff
        
        self.y_filter.min_cutoff = min_cutoff
        self.y_filter.beta = beta
        self.y_filter.d_cutoff = d_cutoff
        
        self.z_filter.min_cutoff = min_cutoff
        self.z_filter.beta = beta
        self.z_filter.d_cutoff = d_cutoff

class SmoothQuaternionFilter:
    """Smooth filter for quaternion values (rotation)."""
    
    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.007, d_cutoff: float = 1.0):
        self.w_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
        self.x_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
        self.y_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
        self.z_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
    
    def filter(self, quaternion: Union[mathutils.Quaternion, List[float], Tuple[float, float, float, float]], 
               timestamp: Optional[float] = None) -> mathutils.Quaternion:
        """Apply Smooth filter to quaternion."""
        if isinstance(quaternion, mathutils.Quaternion):
            w, x, y, z = float(quaternion.w), float(quaternion.x), float(quaternion.y), float(quaternion.z)
        else:
            w, x, y, z = float(quaternion[0]), float(quaternion[1]), float(quaternion[2]), float(quaternion[3])
        
        filtered_w = self.w_filter.filter(w, timestamp)
        filtered_x = self.x_filter.filter(x, timestamp)
        filtered_y = self.y_filter.filter(y, timestamp)
        filtered_z = self.z_filter.filter(z, timestamp)
        
        # Create and normalize quaternion
        result = mathutils.Quaternion((filtered_w, filtered_x, filtered_y, filtered_z))
        result.normalize()
        
        return result
    
    def reset(self):
        """Reset all filter states."""
        self.w_filter.reset()
        self.x_filter.reset()
        self.y_filter.reset()
        self.z_filter.reset()
    
    def update_parameters(self, min_cutoff: float, beta: float, d_cutoff: float = 1.0):
        """Update filter parameters for all components."""
        self.w_filter.min_cutoff = min_cutoff
        self.w_filter.beta = beta
        self.w_filter.d_cutoff = d_cutoff
        
        self.x_filter.min_cutoff = min_cutoff
        self.x_filter.beta = beta
        self.x_filter.d_cutoff = d_cutoff
        
        self.y_filter.min_cutoff = min_cutoff
        self.y_filter.beta = beta
        self.y_filter.d_cutoff = d_cutoff
        
        self.z_filter.min_cutoff = min_cutoff
        self.z_filter.beta = beta
        self.z_filter.d_cutoff = d_cutoff

class SmoothWorldTrackingFilter:
    """Specialized Smooth filter for world tracking data (position + quaternion)."""
    
    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.007, d_cutoff: float = 1.0):
        self.position_filter = SmoothVector3Filter(min_cutoff, beta, d_cutoff)
        self.quaternion_filter = SmoothQuaternionFilter(min_cutoff, beta, d_cutoff)
    
    def filter(self, pos_x: float, pos_y: float, pos_z: float, 
               quat_x: float, quat_y: float, quat_z: float, quat_w: float,
               timestamp: Optional[float] = None) -> Tuple[mathutils.Vector, mathutils.Quaternion]:
        """Apply Smooth filter to world tracking data."""
        
        # Ensure quaternion sign continuity (q and -q represent the same orientation)
        if not hasattr(self, "_last_quat"):
            self._last_quat = None

        if self._last_quat is not None:
            dot = (quat_x * self._last_quat.x +
                   quat_y * self._last_quat.y +
                   quat_z * self._last_quat.z +
                   quat_w * self._last_quat.w)
            if dot < 0.0:
                quat_x, quat_y, quat_z, quat_w = -quat_x, -quat_y, -quat_z, -quat_w
 
        # Filter position
        filtered_position = self.position_filter.filter((pos_x, pos_y, pos_z), timestamp)
 
        # Filter quaternion
        filtered_quaternion = self.quaternion_filter.filter((quat_w, quat_x, quat_y, quat_z), timestamp)
 
        # Store for next frame continuity check
        self._last_quat = filtered_quaternion
 
        return filtered_position, filtered_quaternion
    
    def reset(self):
        """Reset all filter states."""
        self.position_filter.reset()
        self.quaternion_filter.reset()
    
    def update_parameters(self, min_cutoff: float, beta: float, d_cutoff: float = 1.0):
        """Update filter parameters for all components."""
        self.position_filter.update_parameters(min_cutoff, beta, d_cutoff)
        self.quaternion_filter.update_parameters(min_cutoff, beta, d_cutoff)

class SmoothWalkFilter:
    """Specialized Smooth filter for walk movement data."""
    
    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.007, d_cutoff: float = 1.0):
        self.dx_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
        self.dy_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
        self.acceleration_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
    
    def filter(self, dx: float, dy: float, acceleration: float, 
               timestamp: Optional[float] = None) -> Tuple[float, float, float]:
        """Apply Smooth filter to walk movement data."""
        
        filtered_dx = self.dx_filter.filter(dx, timestamp)
        filtered_dy = self.dy_filter.filter(dy, timestamp)
        filtered_acceleration = self.acceleration_filter.filter(acceleration, timestamp)
        
        return filtered_dx, filtered_dy, filtered_acceleration
    
    def reset(self):
        """Reset all filter states."""
        self.dx_filter.reset()
        self.dy_filter.reset()
        self.acceleration_filter.reset()
    
    def update_parameters(self, min_cutoff: float, beta: float, d_cutoff: float = 1.0):
        """Update filter parameters for all components."""
        self.dx_filter.min_cutoff = min_cutoff
        self.dx_filter.beta = beta
        self.dx_filter.d_cutoff = d_cutoff
        
        self.dy_filter.min_cutoff = min_cutoff
        self.dy_filter.beta = beta
        self.dy_filter.d_cutoff = d_cutoff
        
        self.acceleration_filter.min_cutoff = min_cutoff
        self.acceleration_filter.beta = beta
        self.acceleration_filter.d_cutoff = d_cutoff

class SmoothVerticalFilter:
    """Specialized Smooth filter for vertical movement data."""
    
    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.007, d_cutoff: float = 1.0):
        self.norm_y_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
        self.acceleration_filter = SmoothFilter(min_cutoff, beta, d_cutoff)
    
    def filter(self, norm_y: float, acceleration: float, 
               timestamp: Optional[float] = None) -> Tuple[float, float]:
        """Apply Smooth filter to vertical movement data."""
        
        filtered_norm_y = self.norm_y_filter.filter(norm_y, timestamp)
        filtered_acceleration = self.acceleration_filter.filter(acceleration, timestamp)
        
        return filtered_norm_y, filtered_acceleration
    
    def reset(self):
        """Reset all filter states."""
        self.norm_y_filter.reset()
        self.acceleration_filter.reset()
    
    def update_parameters(self, min_cutoff: float, beta: float, d_cutoff: float = 1.0):
        """Update filter parameters for all components."""
        self.norm_y_filter.min_cutoff = min_cutoff
        self.norm_y_filter.beta = beta
        self.norm_y_filter.d_cutoff = d_cutoff
        
        self.acceleration_filter.min_cutoff = min_cutoff
        self.acceleration_filter.beta = beta
        self.acceleration_filter.d_cutoff = d_cutoff 