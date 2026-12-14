###############################################################################
# Camera Controller - Automatic Crop Detection Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
import ctypes
import ctypes.util
import os
import re
import subprocess
import sys
import time
from ctypes import wintypes

import bpy
from bpy_extras.view3d_utils import location_3d_to_region_2d


if os.name == "nt":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    RECT = wintypes.RECT
    POINT = wintypes.POINT
    MONITORINFOF_PRIMARY = 1

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    MonitorEnumProc = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HANDLE,
        wintypes.HDC,
        ctypes.POINTER(RECT),
        wintypes.LPARAM,
    )
else:
    user32 = None


X11 = None
if sys.platform.startswith("linux"):
    x11_lib = ctypes.util.find_library("X11")
    if x11_lib:
        X11 = ctypes.CDLL(x11_lib)

CG = None
CF = None
if sys.platform == "darwin":
    core_graphics_lib = ctypes.util.find_library("CoreGraphics")
    core_foundation_lib = ctypes.util.find_library("CoreFoundation")
    if core_graphics_lib and core_foundation_lib:
        CG = ctypes.CDLL(core_graphics_lib)
        CF = ctypes.CDLL(core_foundation_lib)

if X11:
    X11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    X11.XOpenDisplay.restype = ctypes.c_void_p
    X11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    X11.XCloseDisplay.restype = ctypes.c_int
    X11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    X11.XDefaultRootWindow.restype = ctypes.c_ulong
    X11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    X11.XInternAtom.restype = ctypes.c_ulong
    X11.XGetWindowProperty.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_long,
        ctypes.c_long,
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
    ]
    X11.XGetWindowProperty.restype = ctypes.c_int
    X11.XQueryTree.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
        ctypes.POINTER(ctypes.c_uint),
    ]
    X11.XQueryTree.restype = ctypes.c_int
    X11.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
    X11.XGetWindowAttributes.restype = ctypes.c_int
    X11.XTranslateCoordinates.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong),
    ]
    X11.XTranslateCoordinates.restype = ctypes.c_int
    X11.XFetchName.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_char_p)]
    X11.XFetchName.restype = ctypes.c_int
    X11.XFree.argtypes = [ctypes.c_void_p]
    X11.XFree.restype = ctypes.c_int

    class XWindowAttributes(ctypes.Structure):
        _fields_ = [
            ("x", ctypes.c_int),
            ("y", ctypes.c_int),
            ("width", ctypes.c_int),
            ("height", ctypes.c_int),
            ("border_width", ctypes.c_int),
            ("depth", ctypes.c_int),
            ("visual", ctypes.c_void_p),
            ("root", ctypes.c_ulong),
            ("class", ctypes.c_int),
            ("bit_gravity", ctypes.c_int),
            ("win_gravity", ctypes.c_int),
            ("backing_store", ctypes.c_int),
            ("backing_planes", ctypes.c_ulong),
            ("backing_pixel", ctypes.c_ulong),
            ("save_under", ctypes.c_int),
            ("colormap", ctypes.c_ulong),
            ("map_installed", ctypes.c_int),
            ("map_state", ctypes.c_int),
            ("all_event_masks", ctypes.c_long),
            ("your_event_mask", ctypes.c_long),
            ("do_not_propagate_mask", ctypes.c_long),
            ("override_redirect", ctypes.c_int),
            ("screen", ctypes.c_void_p),
        ]

if CG and CF:
    kCFStringEncodingUTF8 = 0x08000100
    kCFNumberSInt64Type = 4
    kCFNumberFloat64Type = 6
    kCGWindowListOptionOnScreenOnly = 1
    kCGNullWindowID = 0

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class CGSize(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    class CGRect(ctypes.Structure):
        _fields_ = [("origin", CGPoint), ("size", CGSize)]

    CG.CGGetActiveDisplayList.argtypes = [
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    CG.CGGetActiveDisplayList.restype = ctypes.c_int32
    CG.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    CG.CGDisplayBounds.restype = CGRect
    CG.CGMainDisplayID.argtypes = []
    CG.CGMainDisplayID.restype = ctypes.c_uint32
    CG.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    CG.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
    CG.CGRectMakeWithDictionaryRepresentation.argtypes = [ctypes.c_void_p, ctypes.POINTER(CGRect)]
    CG.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool

    CF.CFRelease.argtypes = [ctypes.c_void_p]
    CF.CFRelease.restype = None
    CF.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    CF.CFArrayGetCount.restype = ctypes.c_long
    CF.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    CF.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    CF.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    CF.CFDictionaryGetValue.restype = ctypes.c_void_p
    CF.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    CF.CFStringCreateWithCString.restype = ctypes.c_void_p
    CF.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    CF.CFStringGetCString.restype = ctypes.c_bool
    CF.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    CF.CFNumberGetValue.restype = ctypes.c_bool


def _state_error(message, *, view_ctx=None, platform_name=None):
    return {
        "ok": False,
        "error": message,
        "platform": platform_name or _platform_name(),
        "timestamp": time.time(),
        "view_ctx": view_ctx,
    }


def _platform_name():
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return "unsupported"


def _screen_rect(left, top, right, bottom):
    return (float(left), float(top), float(right), float(bottom))


def _screen_rect_size(rect):
    return max(0.0, rect[2] - rect[0]), max(0.0, rect[3] - rect[1])


def _screen_rect_area(rect):
    width, height = _screen_rect_size(rect)
    return width * height


def _intersect_screen_rect(a_rect, b_rect):
    left = max(a_rect[0], b_rect[0])
    top = max(a_rect[1], b_rect[1])
    right = min(a_rect[2], b_rect[2])
    bottom = min(a_rect[3], b_rect[3])
    if right <= left or bottom <= top:
        return None
    return _screen_rect(left, top, right, bottom)


def _clip_region_rect(rect, region_width, region_height):
    left = max(0.0, rect[0])
    bottom = max(0.0, rect[1])
    right = min(float(region_width), rect[2])
    top = min(float(region_height), rect[3])
    if right <= left or top <= bottom:
        return None
    return (left, bottom, right, top)


def _cf_string(text):
    if not CF:
        return None
    return CF.CFStringCreateWithCString(None, text.encode("utf-8"), kCFStringEncodingUTF8)


def _cf_lookup(dictionary_ref, key_name):
    if not CF or not dictionary_ref:
        return None
    key_ref = _cf_string(key_name)
    if not key_ref:
        return None
    try:
        return CF.CFDictionaryGetValue(dictionary_ref, key_ref)
    finally:
        CF.CFRelease(key_ref)


def _cf_string_value(obj_ref):
    if not CF or not obj_ref:
        return ""
    buffer = ctypes.create_string_buffer(2048)
    if CF.CFStringGetCString(obj_ref, buffer, len(buffer), kCFStringEncodingUTF8):
        return buffer.value.decode("utf-8", "ignore")
    return ""


def _cf_number_int(obj_ref):
    if not CF or not obj_ref:
        return None
    value = ctypes.c_longlong()
    if CF.CFNumberGetValue(obj_ref, kCFNumberSInt64Type, ctypes.byref(value)):
        return int(value.value)
    return None


def _cf_number_float(obj_ref):
    if not CF or not obj_ref:
        return None
    value = ctypes.c_double()
    if CF.CFNumberGetValue(obj_ref, kCFNumberFloat64Type, ctypes.byref(value)):
        return float(value.value)
    return None


def _win_rect_to_tuple(rect):
    return _screen_rect(rect.left, rect.top, rect.right, rect.bottom)


def enum_display_monitors_windows():
    monitors = []

    @MonitorEnumProc
    def _callback(hmonitor, hdc, lprect, lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            monitor_rect = _win_rect_to_tuple(info.rcMonitor)
            work_rect = _win_rect_to_tuple(info.rcWork)
            monitors.append(
                {
                    "handle": int(hmonitor),
                    "device": info.szDevice,
                    "rect": monitor_rect,
                    "work_rect": work_rect,
                    "is_primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                    "size": _screen_rect_size(monitor_rect),
                }
            )
        return True

    user32.EnumDisplayMonitors(0, 0, _callback, 0)
    for index, monitor in enumerate(monitors, 1):
        monitor["monitor_id"] = index
    return monitors


def enum_process_windows_windows(process_id=None):
    if process_id is None:
        process_id = os.getpid()

    windows = []

    @EnumWindowsProc
    def _callback(hwnd, lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != process_id or not user32.IsWindowVisible(hwnd):
            return True

        outer_rect_raw = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(outer_rect_raw))
        outer_rect = _win_rect_to_tuple(outer_rect_raw)
        if _screen_rect_area(outer_rect) <= 0:
            return True

        title_len = user32.GetWindowTextLengthW(hwnd)
        title_buf = ctypes.create_unicode_buffer(title_len + 1)
        user32.GetWindowTextW(hwnd, title_buf, title_len + 1)
        title = title_buf.value.strip()

        client_origin = POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(client_origin))
        client_rect_raw = RECT()
        user32.GetClientRect(hwnd, ctypes.byref(client_rect_raw))
        client_rect = _screen_rect(
            client_origin.x,
            client_origin.y,
            client_origin.x + client_rect_raw.right,
            client_origin.y + client_rect_raw.bottom,
        )
        if not title and _screen_rect_area(outer_rect) < 100000:
            return True

        windows.append(
            {
                "handle": int(hwnd),
                "title": title or "<untitled>",
                "rect": outer_rect,
                "client_rect_screen": client_rect,
                "client_origin": (float(client_rect[0]), float(client_rect[1])),
                "client_size": _screen_rect_size(client_rect),
                "client_offset": (
                    float(client_rect[0] - outer_rect[0]),
                    float(client_rect[1] - outer_rect[1]),
                ),
                "frame_extents": (
                    float(client_rect[0] - outer_rect[0]),
                    float(outer_rect[2] - client_rect[2]),
                    float(client_rect[1] - outer_rect[1]),
                    float(outer_rect[3] - client_rect[3]),
                ),
                "area": _screen_rect_area(outer_rect),
            }
        )
        return True

    user32.EnumWindows(_callback, 0)
    return windows


def _x11_atom(display, name):
    return X11.XInternAtom(display, name.encode("utf-8"), 0)


def _x11_get_property(display, window, prop_name, expected_type=None, max_items=1024):
    prop_atom = _x11_atom(display, prop_name)
    req_type = _x11_atom(display, expected_type) if expected_type else 0
    actual_type = ctypes.c_ulong()
    actual_format = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    prop_ptr = ctypes.POINTER(ctypes.c_ubyte)()

    status = X11.XGetWindowProperty(
        display,
        window,
        prop_atom,
        0,
        max_items,
        0,
        req_type,
        ctypes.byref(actual_type),
        ctypes.byref(actual_format),
        ctypes.byref(nitems),
        ctypes.byref(bytes_after),
        ctypes.byref(prop_ptr),
    )
    if status != 0 or not prop_ptr:
        return None

    try:
        if actual_format.value == 8:
            return ctypes.string_at(prop_ptr, nitems.value)
        if actual_format.value == 16:
            array = ctypes.cast(prop_ptr, ctypes.POINTER(ctypes.c_ushort))
            return [int(array[i]) for i in range(nitems.value)]
        if actual_format.value == 32:
            array = ctypes.cast(prop_ptr, ctypes.POINTER(ctypes.c_ulong))
            return [int(array[i]) for i in range(nitems.value)]
    finally:
        X11.XFree(prop_ptr)
    return None


def _x11_window_title(display, window):
    data = _x11_get_property(display, window, "_NET_WM_NAME", "UTF8_STRING")
    if isinstance(data, (bytes, bytearray)) and data:
        return data.decode("utf-8", "ignore").strip()

    name_ptr = ctypes.c_char_p()
    if X11.XFetchName(display, window, ctypes.byref(name_ptr)) and name_ptr.value:
        try:
            return name_ptr.value.decode("utf-8", "ignore").strip()
        finally:
            X11.XFree(name_ptr)
    return ""


def _x11_window_pid(display, window):
    data = _x11_get_property(display, window, "_NET_WM_PID", "CARDINAL")
    if isinstance(data, list) and data:
        return int(data[0])
    return None


def _x11_frame_extents(display, window):
    data = _x11_get_property(display, window, "_NET_FRAME_EXTENTS", "CARDINAL")
    if isinstance(data, list) and len(data) >= 4:
        return tuple(float(value) for value in data[:4])
    return (0.0, 0.0, 0.0, 0.0)


def _x11_client_list(display, root):
    data = _x11_get_property(display, root, "_NET_CLIENT_LIST", "WINDOW", max_items=4096)
    if isinstance(data, list) and data:
        return [int(value) for value in data]

    root_ret = ctypes.c_ulong()
    parent_ret = ctypes.c_ulong()
    children = ctypes.POINTER(ctypes.c_ulong)()
    count = ctypes.c_uint()
    result = []
    if X11.XQueryTree(display, root, ctypes.byref(root_ret), ctypes.byref(parent_ret), ctypes.byref(children), ctypes.byref(count)):
        try:
            for index in range(count.value):
                result.append(int(children[index]))
        finally:
            if children:
                X11.XFree(children)
    return result


def _x11_window_geometry(display, root, window):
    attrs = XWindowAttributes()
    if not X11.XGetWindowAttributes(display, window, ctypes.byref(attrs)):
        return None
    if attrs.map_state == 0:
        return None

    dst_x = ctypes.c_int()
    dst_y = ctypes.c_int()
    child = ctypes.c_ulong()
    if not X11.XTranslateCoordinates(display, window, root, 0, 0, ctypes.byref(dst_x), ctypes.byref(dst_y), ctypes.byref(child)):
        return None

    client_left = float(dst_x.value)
    client_top = float(dst_y.value)
    client_rect = _screen_rect(
        client_left,
        client_top,
        client_left + attrs.width,
        client_top + attrs.height,
    )

    frame_extents = _x11_frame_extents(display, window)
    outer_rect = _screen_rect(
        client_rect[0] - frame_extents[0],
        client_rect[1] - frame_extents[2],
        client_rect[2] + frame_extents[1],
        client_rect[3] + frame_extents[3],
    )

    return {
        "rect": outer_rect,
        "client_rect_screen": client_rect,
        "client_origin": (client_rect[0], client_rect[1]),
        "client_size": _screen_rect_size(client_rect),
        "client_offset": (frame_extents[0], frame_extents[2]),
        "frame_extents": frame_extents,
        "area": _screen_rect_area(outer_rect),
    }


def enum_process_windows_linux(process_id=None):
    if process_id is None:
        process_id = os.getpid()
    if not X11:
        return []

    display = X11.XOpenDisplay(None)
    if not display:
        return []

    windows = []
    try:
        root = X11.XDefaultRootWindow(display)
        for window in _x11_client_list(display, root):
            pid = _x11_window_pid(display, window)
            if pid != process_id:
                continue

            title = _x11_window_title(display, window)
            geometry = _x11_window_geometry(display, root, window)
            if not geometry or geometry["area"] <= 0:
                continue

            if not title and geometry["area"] < 100000:
                continue

            windows.append(
                {
                    "handle": int(window),
                    "title": title or "<untitled>",
                    **geometry,
                }
            )
    finally:
        X11.XCloseDisplay(display)

    return windows


def enum_display_monitors_linux():
    try:
        output = subprocess.check_output(
            ["xrandr", "--listmonitors"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except Exception:
        return []

    monitors = []
    for index, line in enumerate(output.splitlines()[1:], 1):
        match = re.search(r"(\d+)/\d+x(\d+)/\d+\+(-?\d+)\+(-?\d+)", line)
        if not match:
            continue
        width = int(match.group(1))
        height = int(match.group(2))
        left = int(match.group(3))
        top = int(match.group(4))
        device = line.split()[-1]
        monitors.append(
            {
                "monitor_id": index,
                "handle": device,
                "device": device,
                "rect": _screen_rect(left, top, left + width, top + height),
                "work_rect": _screen_rect(left, top, left + width, top + height),
                "is_primary": "*" in line,
                "size": (float(width), float(height)),
            }
        )
    return monitors


def enum_display_monitors_macos():
    if not CG:
        return []

    max_displays = 32
    active_displays = (ctypes.c_uint32 * max_displays)()
    display_count = ctypes.c_uint32()
    status = CG.CGGetActiveDisplayList(max_displays, active_displays, ctypes.byref(display_count))
    if status != 0:
        return []

    main_display_id = CG.CGMainDisplayID()
    monitors = []
    for index in range(display_count.value):
        display_id = int(active_displays[index])
        bounds = CG.CGDisplayBounds(display_id)
        left = float(bounds.origin.x)
        top = float(bounds.origin.y)
        width = float(bounds.size.width)
        height = float(bounds.size.height)
        rect = _screen_rect(left, top, left + width, top + height)
        monitors.append(
            {
                "monitor_id": index + 1,
                "handle": display_id,
                "device": f"Display {index + 1}",
                "rect": rect,
                "work_rect": rect,
                "is_primary": display_id == main_display_id,
                "size": (width, height),
            }
        )
    return monitors


def enum_process_windows_macos(process_id=None):
    if process_id is None:
        process_id = os.getpid()
    if not CG or not CF:
        return []

    window_list = CG.CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
    if not window_list:
        return []

    windows = []
    try:
        count = CF.CFArrayGetCount(window_list)
        for index in range(count):
            item = CF.CFArrayGetValueAtIndex(window_list, index)
            if not item:
                continue

            owner_pid = _cf_number_int(_cf_lookup(item, "kCGWindowOwnerPID"))
            if owner_pid != process_id:
                continue

            layer = _cf_number_int(_cf_lookup(item, "kCGWindowLayer"))
            if layer not in (None, 0):
                continue

            bounds_ref = _cf_lookup(item, "kCGWindowBounds")
            bounds = CGRect()
            if not bounds_ref or not CG.CGRectMakeWithDictionaryRepresentation(bounds_ref, ctypes.byref(bounds)):
                continue

            left = float(bounds.origin.x)
            top = float(bounds.origin.y)
            width = float(bounds.size.width)
            height = float(bounds.size.height)
            rect = _screen_rect(left, top, left + width, top + height)
            area = _screen_rect_area(rect)
            if area <= 0:
                continue

            owner_name = _cf_string_value(_cf_lookup(item, "kCGWindowOwnerName")).strip()
            title = _cf_string_value(_cf_lookup(item, "kCGWindowName")).strip()
            full_title = title or owner_name or "<untitled>"

            alpha = _cf_number_float(_cf_lookup(item, "kCGWindowAlpha"))
            if alpha is not None and alpha <= 0.0:
                continue

            windows.append(
                {
                    "handle": index,
                    "title": full_title,
                    "rect": rect,
                    "client_rect_screen": rect,
                    "client_origin": (left, top),
                    "client_size": _screen_rect_size(rect),
                    "client_offset": (0.0, 0.0),
                    "frame_extents": (0.0, 0.0, 0.0, 0.0),
                    "area": area,
                }
            )
    finally:
        CF.CFRelease(window_list)

    return windows


def enum_display_monitors():
    platform_name = _platform_name()
    if platform_name == "windows":
        return enum_display_monitors_windows()
    if platform_name == "macos":
        return enum_display_monitors_macos()
    if platform_name == "linux":
        return enum_display_monitors_linux()
    return []


def enum_process_windows(process_id=None):
    platform_name = _platform_name()
    if platform_name == "windows":
        return enum_process_windows_windows(process_id)
    if platform_name == "macos":
        return enum_process_windows_macos(process_id)
    if platform_name == "linux":
        return enum_process_windows_linux(process_id)
    return []


def _adjust_macos_window_info(candidate):
    if not candidate:
        return None

    try:
        wm = bpy.context.window_manager
        if not wm.windows:
            return candidate

        window = getattr(bpy.context, "window", None) or wm.windows[0]
        client_width = float(getattr(window, "width", 0) or 0)
        client_height = float(getattr(window, "height", 0) or 0)
        if client_width <= 0 or client_height <= 0:
            return candidate

        outer_left, outer_top, outer_right, outer_bottom = candidate["rect"]
        outer_width = max(0.0, outer_right - outer_left)
        outer_height = max(0.0, outer_bottom - outer_top)
        if outer_width <= 0 or outer_height <= 0:
            return candidate

        horizontal_inset = max(0.0, (outer_width - client_width) / 2.0)
        vertical_inset = max(0.0, outer_height - client_height)
        top_inset = max(0.0, vertical_inset - horizontal_inset)
        bottom_inset = max(0.0, vertical_inset - top_inset)

        client_left = outer_left + horizontal_inset
        client_top = outer_top + top_inset
        client_rect = _screen_rect(
            client_left,
            client_top,
            client_left + client_width,
            client_top + client_height,
        )

        return {
            **candidate,
            "client_rect_screen": client_rect,
            "client_origin": (client_rect[0], client_rect[1]),
            "client_size": _screen_rect_size(client_rect),
            "client_offset": (horizontal_inset, top_inset),
            "frame_extents": (horizontal_inset, horizontal_inset, top_inset, bottom_inset),
        }
    except Exception:
        return candidate


def get_blender_window_info():
    candidates = enum_process_windows(os.getpid())
    if not candidates:
        return None

    def _sort_key(item):
        title = item["title"].lower()
        return ("blender" not in title, -item["area"])

    best_candidate = sorted(candidates, key=_sort_key)[0]
    if _platform_name() == "macos":
        return _adjust_macos_window_info(best_candidate)
    return best_candidate


def get_monitor_for_rect(target_rect, monitors=None):
    monitors = monitors or enum_display_monitors()
    if not monitors or not target_rect:
        return None

    best_monitor = None
    best_area = -1
    for monitor in monitors:
        overlap = _intersect_screen_rect(target_rect, monitor["rect"])
        overlap_area = _screen_rect_area(overlap) if overlap else 0
        if overlap_area > best_area:
            best_area = overlap_area
            best_monitor = monitor
    return best_monitor


def get_best_view3d_context():
    context = bpy.context

    if (
        getattr(context, "window", None)
        and getattr(context, "area", None)
        and getattr(context, "region", None)
        and context.area.type == "VIEW_3D"
        and context.region.type == "WINDOW"
    ):
        return {
            "window": context.window,
            "area": context.area,
            "region": context.region,
            "space": context.space_data,
            "region_3d": context.region_data or context.space_data.region_3d,
        }

    camera_view_candidate = None
    for window in context.window_manager.windows:
        screen = window.screen
        if not screen:
            continue
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((item for item in area.regions if item.type == "WINDOW"), None)
            if not region:
                continue
            space = area.spaces.active
            candidate = {
                "window": window,
                "area": area,
                "region": region,
                "space": space,
                "region_3d": space.region_3d,
            }
            if space.region_3d and space.region_3d.view_perspective == "CAMERA":
                return candidate
            if camera_view_candidate is None:
                camera_view_candidate = candidate

    return camera_view_candidate


def get_scene_from_view(view_ctx):
    window = view_ctx["window"]
    return getattr(window, "scene", None) or bpy.context.scene


def get_region_rect_on_screen(blender_window_info, region):
    if not blender_window_info:
        return None

    client_left, client_top = blender_window_info["client_origin"]
    client_width, client_height = blender_window_info["client_size"]

    left = client_left + region.x
    top = client_top + (client_height - (region.y + region.height))
    right = left + region.width
    bottom = top + region.height
    return _screen_rect(left, top, right, bottom)


def region_rect_to_screen_rect(rect_region, region_rect_screen, region_height):
    if not rect_region or not region_rect_screen:
        return None

    left, bottom, right, top = rect_region
    region_left, region_top, _, _ = region_rect_screen
    screen_left = region_left + left
    screen_right = region_left + right
    screen_top = region_top + (region_height - top)
    screen_bottom = region_top + (region_height - bottom)
    return _screen_rect(screen_left, screen_top, screen_right, screen_bottom)


def project_camera_frame_to_region(scene, region, region_3d, camera_obj):
    if not camera_obj or camera_obj.type != "CAMERA":
        return None

    frame_local = camera_obj.data.view_frame(scene=scene)
    points_region = []
    for corner in frame_local:
        corner_world = camera_obj.matrix_world @ corner
        point_2d = location_3d_to_region_2d(region, region_3d, corner_world)
        if point_2d is None:
            return None
        points_region.append((float(point_2d.x), float(point_2d.y)))

    x_values = [point[0] for point in points_region]
    y_values = [point[1] for point in points_region]
    rect_region = (min(x_values), min(y_values), max(x_values), max(y_values))
    visible_rect_region = _clip_region_rect(rect_region, region.width, region.height)

    return {
        "points_region": points_region,
        "rect_region": rect_region,
        "visible_rect_region": visible_rect_region,
    }


def _build_crop_payload(capture_rect, monitor):
    if not capture_rect or not monitor:
        return None

    width, height = _screen_rect_size(capture_rect)
    if width < 10 or height < 10:
        return None

    monitor_left, monitor_top, _, _ = monitor["rect"]
    absolute = {
        "left": int(round(capture_rect[0])),
        "top": int(round(capture_rect[1])),
        "width": int(round(width)),
        "height": int(round(height)),
        "monitor_id": int(monitor["monitor_id"]),
    }
    relative = {
        "x": int(round(capture_rect[0] - monitor_left)),
        "y": int(round(capture_rect[1] - monitor_top)),
        "width": absolute["width"],
        "height": absolute["height"],
        "monitor_id": int(monitor["monitor_id"]),
    }
    return {
        "absolute": absolute,
        "relative": relative,
    }


def build_auto_crop_sample(view_ctx=None):
    platform_name = _platform_name()
    if platform_name == "unsupported":
        return _state_error("Automatic camera streaming is not supported on this operating system.")

    view_ctx = view_ctx or get_best_view3d_context()
    if not view_ctx:
        return _state_error("No VIEW_3D window region was found.", view_ctx=view_ctx, platform_name=platform_name)

    scene = get_scene_from_view(view_ctx)
    camera = scene.camera if scene and scene.camera and scene.camera.type == "CAMERA" else None
    if not camera:
        return _state_error("No active camera in the scene.", view_ctx=view_ctx, platform_name=platform_name)

    if view_ctx["region_3d"].view_perspective != "CAMERA":
        return _state_error("Enter Camera View to use automatic framing.", view_ctx=view_ctx, platform_name=platform_name)

    blender_window = get_blender_window_info()
    if not blender_window:
        if platform_name == "linux" and os.environ.get("WAYLAND_DISPLAY") and not X11:
            return _state_error(
                "Automatic window geometry is unavailable on pure Wayland. Enable manual fallback to configure the crop server.",
                view_ctx=view_ctx,
                platform_name=platform_name,
            )
        if platform_name == "linux":
            return _state_error(
                "Could not read Blender window geometry. On Linux, use X11 or XWayland, or enable manual fallback.",
                view_ctx=view_ctx,
                platform_name=platform_name,
            )
        return _state_error("Could not read Blender window geometry.", view_ctx=view_ctx, platform_name=platform_name)

    monitors = enum_display_monitors()
    if not monitors:
        return _state_error("No monitors were detected for streaming.", view_ctx=view_ctx, platform_name=platform_name)

    region = view_ctx["region"]
    region_rect_screen = get_region_rect_on_screen(blender_window, region)
    frame = project_camera_frame_to_region(scene, region, view_ctx["region_3d"], camera)
    if not frame:
        return _state_error(
            "Could not project the camera frame to the viewport. Keep the camera frame visible in the viewport.",
            view_ctx=view_ctx,
            platform_name=platform_name,
        )

    capture_rect = region_rect_to_screen_rect(frame["visible_rect_region"], region_rect_screen, region.height)
    if not capture_rect:
        return _state_error(
            "The camera frame is outside the visible viewport region. Reframe the viewport or enable manual fallback.",
            view_ctx=view_ctx,
            platform_name=platform_name,
        )

    monitor = get_monitor_for_rect(capture_rect, monitors)
    if not monitor:
        return _state_error("Could not match the camera frame to a monitor.", view_ctx=view_ctx, platform_name=platform_name)

    crop = _build_crop_payload(capture_rect, monitor)
    if not crop:
        return _state_error("Calculated capture area is too small to stream.", view_ctx=view_ctx, platform_name=platform_name)

    return {
        "ok": True,
        "timestamp": time.time(),
        "platform": platform_name,
        "view_ctx": view_ctx,
        "blender_window": blender_window,
        "monitor": monitor,
        "monitors": monitors,
        "region_rect_screen": region_rect_screen,
        "camera_frame": {
            **frame,
            "rect_screen": region_rect_to_screen_rect(frame["rect_region"], region_rect_screen, region.height),
            "visible_rect_screen": capture_rect,
            "is_camera_view": True,
        },
        "capture_rect": capture_rect,
        "capture_absolute": crop["absolute"],
        "capture_relative": crop["relative"],
        "status": "Automatic framing ready.",
    }


def get_auto_capture_area(view_ctx=None):
    sample = build_auto_crop_sample(view_ctx=view_ctx)
    if not sample.get("ok"):
        return None
    return sample["capture_absolute"]


def detect_blender_monitor():
    sample = build_auto_crop_sample()
    if not sample.get("ok"):
        return 1
    return int(sample["monitor"]["monitor_id"])


def validate_auto_capture_requirements(context=None):
    sample = build_auto_crop_sample()
    if sample.get("ok"):
        return True, sample.get("status", "Automatic framing ready.")
    return False, sample.get("error", "Automatic framing is unavailable.")


def apply_auto_capture_to_scene(scene, sample):
    if not scene or not sample:
        return False

    if sample.get("ok"):
        relative = sample["capture_relative"]
        scene.streaming_selected_monitor = int(relative["monitor_id"])
        scene.streaming_crop_x = int(relative["x"])
        scene.streaming_crop_y = int(relative["y"])
        scene.streaming_crop_width = int(relative["width"])
        scene.streaming_crop_height = int(relative["height"])
        scene.streaming_setup_complete = True
        scene.streaming_auto_valid = True
        scene.streaming_auto_status = sample.get("status", "Automatic framing ready.")
        return True

    scene.streaming_auto_valid = False
    scene.streaming_auto_status = sample.get("error", "Automatic framing is unavailable.")
    return False
