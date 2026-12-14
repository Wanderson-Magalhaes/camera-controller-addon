###############################################################################
# Camera Controller - Module Access Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""
Centralized module access system to avoid circular imports.
This module provides a single source of truth for accessing the main addon module.
"""

import sys
import importlib
from typing import Optional, Any

# Global cache for the main module
_main_module_cache = None


def _get_root_package_name() -> Optional[str]:
    """Return the package name for the addon root."""
    package_name = __package__
    if package_name:
        return package_name
    if "." in __name__:
        return __name__.rsplit(".", 1)[0]
    return None

def get_main_module() -> Optional[Any]:
    """
    Get reference to main module to avoid circular imports - Cross-platform compatible.
    
    Returns:
        The main addon module or None if not found
    """
    global _main_module_cache
    
    # Return cached version if available
    if _main_module_cache is not None:
        return _main_module_cache
    
    root_package = _get_root_package_name()

    # Method 1: Resolve the root package from the current module package.
    try:
        if root_package:
            _main_module_cache = importlib.import_module(root_package)
            return _main_module_cache
    except ImportError:
        pass
    
    # Method 2: Try to find the exact root package in sys.modules.
    try:
        if root_package and root_package in sys.modules:
            _main_module_cache = sys.modules[root_package]
            return _main_module_cache
    except Exception:
        pass
    
    # Method 3: Try a legacy direct import for non-extension installs.
    try:
        _main_module_cache = importlib.import_module("blender_camera_controller_light")
        return _main_module_cache
    except ImportError:
        pass
    
    # Method 4: Fallback to modules that look like the root addon package.
    try:
        for module_name, module in sys.modules.items():
            if not module_name.endswith("blender_camera_controller_light"):
                continue
            if hasattr(module, "VERSION") and hasattr(module, "register") and hasattr(module, "unregister"):
                _main_module_cache = module
                return _main_module_cache
    except Exception:
        pass
    
    # Method 5: Last resort - return None and handle gracefully
    return None
