###############################################################################
# Camera Controller - Windows Screen Capture Module
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Zero-dependency DXGI Desktop Duplication region capture for Windows.

Only ``ctypes`` and NumPy (bundled with every Blender build) are used, so the
same file runs unchanged on Blender 4.2-5.0 (Python 3.11) and Blender 5.1+
(Python 3.13). The crop happens on the GPU with ``CopySubresourceRegion`` into
a staging texture sized to the capture area, so only the requested pixels are
read back to system memory.

``ScreenCaptureSource`` is what the stream server uses: it prefers DXGI, waits
for the compositor to present a new frame instead of sleeping on a fixed
cadence, and falls back to MSS whenever DXGI cannot serve the area. The study
behind this lives in ``experiments/capture_latency_lab``.

COM vtable indices were verified against the Windows 10.0.26100 SDK headers
(dxgi.h, dxgi1_2.h, d3d11.h).
"""

import ctypes
import time
import uuid
from ctypes import wintypes

import numpy as np

HRESULT = ctypes.c_long

S_OK = 0
DXGI_ERROR_NOT_FOUND = -0x7785FFFE  # 0x887A0002
DXGI_ERROR_ACCESS_LOST = -0x7785FFDA  # 0x887A0026
DXGI_ERROR_WAIT_TIMEOUT = -0x7785FFD9  # 0x887A0027
DXGI_ERROR_INVALID_CALL = -0x7785FFFF  # 0x887A0001

D3D_DRIVER_TYPE_UNKNOWN = 0
D3D11_SDK_VERSION = 7
D3D11_USAGE_DEFAULT = 0
D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_MAP_READ = 1
DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_MODE_ROTATION_UNSPECIFIED = 0
DXGI_MODE_ROTATION_IDENTITY = 1

# Vtable slots (IUnknown = 0..2, IDXGIObject = 3..6).
_RELEASE = 2
_QUERY_INTERFACE = 0
_FACTORY1_ENUM_ADAPTERS1 = 12
_ADAPTER_ENUM_OUTPUTS = 7
_OUTPUT_GET_DESC = 7
_OUTPUT1_DUPLICATE_OUTPUT = 22
_DUPL_GET_DESC = 7
_DUPL_ACQUIRE_NEXT_FRAME = 8
_DUPL_RELEASE_FRAME = 14
_DEVICE_CREATE_TEXTURE2D = 5
_CONTEXT_MAP = 14
_CONTEXT_UNMAP = 15
_CONTEXT_COPY_SUBRESOURCE_REGION = 46
_CONTEXT_COPY_RESOURCE = 47


def _guid(text):
    raw = uuid.UUID(text).bytes_le
    return (ctypes.c_byte * 16).from_buffer_copy(raw)


IID_IDXGIFactory1 = _guid("770aae78-f26f-4dba-a829-253c83d1b387")
IID_IDXGIOutput1 = _guid("00cddea8-939b-4b83-a340-a685226666cc")
IID_ID3D11Texture2D = _guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c")


class DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [
        ("DeviceName", wintypes.WCHAR * 32),
        ("DesktopCoordinates", wintypes.RECT),
        ("AttachedToDesktop", wintypes.BOOL),
        ("Rotation", ctypes.c_uint),
        ("Monitor", ctypes.c_void_p),
    ]


class DXGI_OUTDUPL_POINTER_POSITION(ctypes.Structure):
    _fields_ = [("Position", wintypes.POINT), ("Visible", wintypes.BOOL)]


class DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    _fields_ = [
        ("LastPresentTime", ctypes.c_int64),
        ("LastMouseUpdateTime", ctypes.c_int64),
        ("AccumulatedFrames", ctypes.c_uint),
        ("RectsCoalesced", wintypes.BOOL),
        ("ProtectedContentMaskedOut", wintypes.BOOL),
        ("PointerPosition", DXGI_OUTDUPL_POINTER_POSITION),
        ("TotalMetadataBufferSize", ctypes.c_uint),
        ("PointerShapeBufferSize", ctypes.c_uint),
    ]


class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint),
        ("Height", ctypes.c_uint),
        ("MipLevels", ctypes.c_uint),
        ("ArraySize", ctypes.c_uint),
        ("Format", ctypes.c_uint),
        ("SampleCount", ctypes.c_uint),
        ("SampleQuality", ctypes.c_uint),
        ("Usage", ctypes.c_uint),
        ("BindFlags", ctypes.c_uint),
        ("CPUAccessFlags", ctypes.c_uint),
        ("MiscFlags", ctypes.c_uint),
    ]


class D3D11_BOX(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_uint),
        ("top", ctypes.c_uint),
        ("front", ctypes.c_uint),
        ("right", ctypes.c_uint),
        ("bottom", ctypes.c_uint),
        ("back", ctypes.c_uint),
    ]


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", ctypes.c_uint),
        ("DepthPitch", ctypes.c_uint),
    ]


class DXGICaptureUnavailable(RuntimeError):
    """Raised when DXGI duplication cannot serve the requested area.

    Callers are expected to fall back to the MSS/GDI path.
    """


def _method(ptr, slot, restype, *argtypes):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    function = prototype(vtbl[slot])
    return lambda *args: function(ptr, *args)


def _release(ptr):
    if ptr:
        _method(ptr, _RELEASE, ctypes.c_ulong)()


def _check(hr, what):
    if hr != S_OK:
        raise DXGICaptureUnavailable(f"{what} failed: HRESULT 0x{hr & 0xFFFFFFFF:08X}")


def _query(ptr, iid):
    out = ctypes.c_void_p()
    hr = _method(ptr, _QUERY_INTERFACE, HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
        ctypes.addressof(iid), ctypes.byref(out)
    )
    _check(hr, "QueryInterface")
    return out.value


class DXGIRegionCapture:
    """Capture one rectangle of the virtual desktop with DXGI duplication.

    ``area`` uses the MSS dictionary format (left/top/width/height in virtual
    desktop pixels). The area must lie entirely on one non-rotated output.
    """

    def __init__(self, area):
        self._dxgi = ctypes.WinDLL("dxgi")
        self._d3d11 = ctypes.WinDLL("d3d11")
        self._factory = None
        self._adapter = None
        self._output = None
        self._device = None
        self._context = None
        self._duplication = None
        self._staging = None
        self._cache = None
        self._cache_valid = False
        self._recrop = False
        self._area = None
        self._output_rect = None
        self._frame = None
        self.last_present_qpc = 0
        self.last_copy_ms = 0.0  # GPU crop + readback, excluding the wait for a new frame
        self.recreate_count = 0
        try:
            self.set_area(area)
        except Exception:
            self._teardown()
            raise

    # -- lifecycle ---------------------------------------------------------
    def set_area(self, area):
        area = {k: int(area[k]) for k in ("left", "top", "width", "height")}
        if area == self._area and self._duplication:
            return
        same_output = self._output_contains(area)
        self._area = area
        if not same_output:
            self._teardown()
            self._open_output_for_area(area)
            self._open_duplication()
            self._create_cache()
        self._create_staging()
        # DXGI only reports desktop changes, so a new crop of a static screen
        # is cut from the cached desktop image instead of waiting for motion.
        self._recrop = self._cache_valid

    def close(self):
        self._teardown()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _teardown(self):
        self._cache_valid = False
        self._recrop = False
        for name in ("_staging", "_cache", "_duplication", "_context", "_device", "_output", "_adapter", "_factory"):
            ptr = getattr(self, name)
            setattr(self, name, None)
            try:
                _release(ptr)
            except Exception:
                pass
        self._output_rect = None

    def _output_contains(self, area):
        rect = self._output_rect
        if not rect or not self._duplication:
            return False
        return (
            area["left"] >= rect.left
            and area["top"] >= rect.top
            and area["left"] + area["width"] <= rect.right
            and area["top"] + area["height"] <= rect.bottom
        )

    def _open_output_for_area(self, area):
        factory = ctypes.c_void_p()
        create_factory = self._dxgi.CreateDXGIFactory1
        create_factory.restype = HRESULT
        create_factory.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        _check(create_factory(ctypes.addressof(IID_IDXGIFactory1), ctypes.byref(factory)), "CreateDXGIFactory1")
        self._factory = factory.value

        enum_adapters = _method(self._factory, _FACTORY1_ENUM_ADAPTERS1, HRESULT, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
        adapter_index = 0
        while True:
            adapter = ctypes.c_void_p()
            if enum_adapters(adapter_index, ctypes.byref(adapter)) != S_OK:
                break
            adapter_index += 1
            enum_outputs = _method(adapter.value, _ADAPTER_ENUM_OUTPUTS, HRESULT, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
            output_index = 0
            while True:
                output = ctypes.c_void_p()
                if enum_outputs(output_index, ctypes.byref(output)) != S_OK:
                    break
                output_index += 1
                desc = DXGI_OUTPUT_DESC()
                _method(output.value, _OUTPUT_GET_DESC, HRESULT, ctypes.POINTER(DXGI_OUTPUT_DESC))(ctypes.byref(desc))
                rect = desc.DesktopCoordinates
                inside = (
                    desc.AttachedToDesktop
                    and area["left"] >= rect.left
                    and area["top"] >= rect.top
                    and area["left"] + area["width"] <= rect.right
                    and area["top"] + area["height"] <= rect.bottom
                )
                if inside:
                    if desc.Rotation not in (DXGI_MODE_ROTATION_UNSPECIFIED, DXGI_MODE_ROTATION_IDENTITY):
                        _release(output.value)
                        _release(adapter.value)
                        raise DXGICaptureUnavailable("rotated outputs are not supported")
                    self._adapter = adapter.value
                    self._output = output.value
                    self._output_rect = wintypes.RECT(rect.left, rect.top, rect.right, rect.bottom)
                    self.output_name = desc.DeviceName
                    return
                _release(output.value)
            _release(adapter.value)
        raise DXGICaptureUnavailable("capture area does not fit inside a single output")

    def _open_duplication(self):
        device = ctypes.c_void_p()
        context = ctypes.c_void_p()
        feature_level = ctypes.c_uint()
        levels = (ctypes.c_uint * 4)(0xB100, 0xB000, 0xA100, 0xA000)
        create_device = self._d3d11.D3D11CreateDevice
        create_device.restype = HRESULT
        create_device.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_void_p),
        ]
        _check(
            create_device(
                self._adapter, D3D_DRIVER_TYPE_UNKNOWN, None, 0, levels, 4, D3D11_SDK_VERSION,
                ctypes.byref(device), ctypes.byref(feature_level), ctypes.byref(context),
            ),
            "D3D11CreateDevice",
        )
        self._device = device.value
        self._context = context.value

        output1 = _query(self._output, IID_IDXGIOutput1)
        try:
            duplication = ctypes.c_void_p()
            hr = _method(output1, _OUTPUT1_DUPLICATE_OUTPUT, HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                self._device, ctypes.byref(duplication)
            )
            _check(hr, "DuplicateOutput")
            self._duplication = duplication.value
        finally:
            _release(output1)

        self._acquire = _method(
            self._duplication, _DUPL_ACQUIRE_NEXT_FRAME, HRESULT,
            ctypes.c_uint, ctypes.POINTER(DXGI_OUTDUPL_FRAME_INFO), ctypes.POINTER(ctypes.c_void_p),
        )
        self._release_frame = _method(self._duplication, _DUPL_RELEASE_FRAME, HRESULT)
        self._copy_region = _method(
            self._context, _CONTEXT_COPY_SUBRESOURCE_REGION, None,
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
            ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(D3D11_BOX),
        )
        self._copy_resource = _method(
            self._context, _CONTEXT_COPY_RESOURCE, None, ctypes.c_void_p, ctypes.c_void_p,
        )
        self._map = _method(
            self._context, _CONTEXT_MAP, HRESULT,
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE),
        )
        self._unmap = _method(self._context, _CONTEXT_UNMAP, None, ctypes.c_void_p, ctypes.c_uint)
        self._frame_info = DXGI_OUTDUPL_FRAME_INFO()
        self._resource = ctypes.c_void_p()
        self._mapped = D3D11_MAPPED_SUBRESOURCE()

    def _create_staging(self):
        _release(self._staging)
        self._staging = None
        width, height = self._area["width"], self._area["height"]
        self._staging = self._create_texture(width, height, D3D11_USAGE_STAGING, D3D11_CPU_ACCESS_READ)
        rect = self._output_rect
        left = self._area["left"] - rect.left
        top = self._area["top"] - rect.top
        self._box = D3D11_BOX(left, top, 0, left + width, top + height, 1)
        self._frame = np.empty((height, width, 4), dtype=np.uint8)

    def _create_cache(self):
        rect = self._output_rect
        self._cache = self._create_texture(rect.right - rect.left, rect.bottom - rect.top, D3D11_USAGE_DEFAULT, 0)
        self._cache_valid = False

    def _create_texture(self, width, height, usage, cpu_access):
        desc = D3D11_TEXTURE2D_DESC(
            width, height, 1, 1, DXGI_FORMAT_B8G8R8A8_UNORM, 1, 0,
            usage, 0, cpu_access, 0,
        )
        texture = ctypes.c_void_p()
        hr = _method(
            self._device, _DEVICE_CREATE_TEXTURE2D, HRESULT,
            ctypes.POINTER(D3D11_TEXTURE2D_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(ctypes.byref(desc), None, ctypes.byref(texture))
        _check(hr, "CreateTexture2D")
        return texture.value

    def _recreate_duplication(self):
        area = self._area
        self._teardown()
        self._area = None
        self.recreate_count += 1
        self.set_area(area)

    # -- capture -------------------------------------------------------------
    def grab(self, timeout_ms=0):
        """Return the newest BGRA frame, or ``None`` when nothing changed.

        ``timeout_ms`` > 0 blocks (with the GIL released) until DWM composes a
        new desktop frame, which lets callers react on the compositor beat
        instead of a free-running sleep. The returned array is reused by the
        next call.
        """
        if self._recrop:
            self._recrop = False
            copy_start = time.perf_counter()
            return self._read_crop(copy_start)

        info = self._frame_info
        resource = self._resource
        hr = self._acquire(int(timeout_ms), ctypes.byref(info), ctypes.byref(resource))
        if hr == DXGI_ERROR_WAIT_TIMEOUT:
            return None
        if hr == DXGI_ERROR_ACCESS_LOST or hr == DXGI_ERROR_INVALID_CALL:
            self._recreate_duplication()
            return None
        _check(hr, "AcquireNextFrame")
        copy_start = time.perf_counter()
        try:
            if info.LastPresentTime == 0:
                # No new desktop image: a pointer-only update, or the first
                # acquire after DuplicateOutput, whose texture is still black.
                # The full desktop image follows as the next frame.
                return None
            texture = _query(resource.value, IID_ID3D11Texture2D)
            try:
                self._copy_resource(self._cache, texture)
            finally:
                _release(texture)
            self._cache_valid = True
            self.last_present_qpc = info.LastPresentTime
        finally:
            _release(resource.value)
            resource.value = None
            self._release_frame()
        return self._read_crop(copy_start)

    def _read_crop(self, copy_start):
        self._copy_region(self._staging, 0, 0, 0, 0, self._cache, 0, ctypes.byref(self._box))
        mapped = self._mapped
        _check(self._map(self._staging, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped)), "Map")
        try:
            height, width = self._frame.shape[:2]
            pitch = mapped.RowPitch
            source = np.ctypeslib.as_array(
                (ctypes.c_ubyte * (pitch * height)).from_address(mapped.pData)
            ).reshape(height, pitch)[:, : width * 4]
            np.copyto(self._frame.reshape(height, width * 4), source)
        finally:
            self._unmap(self._staging, 0)
        self.last_copy_ms = (time.perf_counter() - copy_start) * 1000.0
        return self._frame


def probe_dxgi():
    """Return ``(available, detail)`` for the Preferences dependency list.

    DXGI ships with Windows, so nothing is installed: this only checks that
    the system DLLs load and that at least one display output can be found.
    """
    factory = ctypes.c_void_p()
    try:
        dxgi = ctypes.WinDLL("dxgi")
        ctypes.WinDLL("d3d11")
        create_factory = dxgi.CreateDXGIFactory1
        create_factory.restype = HRESULT
        create_factory.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        _check(create_factory(ctypes.addressof(IID_IDXGIFactory1), ctypes.byref(factory)), "CreateDXGIFactory1")
        enum_adapters = _method(factory.value, _FACTORY1_ENUM_ADAPTERS1, HRESULT, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
        index = 0
        while True:
            adapter = ctypes.c_void_p()
            if enum_adapters(index, ctypes.byref(adapter)) != S_OK:
                return False, "no display output found"
            index += 1
            output = ctypes.c_void_p()
            enum_outputs = _method(adapter.value, _ADAPTER_ENUM_OUTPUTS, HRESULT, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
            found = enum_outputs(0, ctypes.byref(output)) == S_OK
            _release(output.value)
            _release(adapter.value)
            if found:
                return True, "built into Windows"
    except Exception as exc:
        return False, str(exc)
    finally:
        _release(factory.value)
