###############################################################################
# Camera Controller - Viewport Capture Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
from .auto_crop_detector import (
    apply_auto_capture_to_scene,
    build_auto_crop_sample,
    detect_blender_monitor,
    get_auto_capture_area,
    get_best_view3d_context,
    validate_auto_capture_requirements,
)


def is_camera_view(context):
    """Check if the provided context is currently in camera view."""
    space = getattr(context, "space_data", None)
    return bool(space and space.region_3d and space.region_3d.view_perspective == "CAMERA")


def get_camera_capture_area(context=None):
    """Get the current camera capture area in absolute screen coordinates."""
    sample = build_auto_crop_sample()
    if not sample.get("ok"):
        return None
    return sample.get("capture_absolute")


def validate_camera_streaming_requirements(context=None):
    """Validate that automatic viewport-based streaming is ready."""
    return validate_auto_capture_requirements(context=context)


def test_camera_detection():
    """Simple console test for the automatic camera detection pipeline."""
    sample = build_auto_crop_sample()
    print("=== Camera Viewport Detection Test ===")
    print(f"Valid: {sample.get('ok', False)}")
    print(f"Status: {sample.get('status') or sample.get('error')}")
    if sample.get("ok"):
        print(f"Monitor: {sample['monitor']['monitor_id']}")
        print(f"Capture area: {sample['capture_absolute']}")
    print("=== End Test ===")


if __name__ == "__main__":
    test_camera_detection()
