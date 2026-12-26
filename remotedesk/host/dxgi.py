"""Windows DXGI Desktop Duplication capture using stdlib ctypes only.

Zero third-party dependencies so the existing offline Windows installer build
remains unchanged. All COM objects are owned, used, rebuilt, and released on
one owning thread. Callers can disable DXGI with REMOTEDESK_CAPTURE_BACKEND=mss.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import math
import os
import sys
import threading
import time


# Win32 / DXGI / D3D11 constants
MONITORINFOF_PRIMARY = 0x00000001
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
PROCESS_PER_MONITOR_DPI_AWARE = 2

D3D_DRIVER_TYPE_UNKNOWN = 0
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x00000020
D3D11_SDK_VERSION = 7
D3D_FEATURE_LEVEL_11_0 = 0xB000
D3D_FEATURE_LEVEL_10_1 = 0xA100
D3D_FEATURE_LEVEL_10_0 = 0xA000

D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x00020000
D3D11_MAP_READ = 1

DXGI_FORMAT_R8G8B8A8_UNORM = 28
DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_FORMAT_B8G8R8X8_UNORM = 88

DXGI_MODE_ROTATION_UNSPECIFIED = 0
DXGI_MODE_ROTATION_IDENTITY = 1

S_OK = 0x00000000
E_ACCESSDENIED = 0x80070005
E_INVALIDARG = 0x80070057
E_NOTIMPL = 0x80004001
DXGI_ERROR_NOT_FOUND = 0x887A0002
DXGI_ERROR_UNSUPPORTED = 0x887A0004
DXGI_ERROR_DEVICE_REMOVED = 0x887A0005
DXGI_ERROR_DEVICE_HUNG = 0x887A0006
DXGI_ERROR_DEVICE_RESET = 0x887A0007
DXGI_ERROR_NOT_CURRENTLY_AVAILABLE = 0x887A0022
DXGI_ERROR_MODE_CHANGE_IN_PROGRESS = 0x887A0025
DXGI_ERROR_ACCESS_LOST = 0x887A0026
DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027
DXGI_ERROR_SESSION_DISCONNECTED = 0x887A0028
DXGI_ERROR_ACCESS_DENIED = 0x887A002B

# Error codes indicating a recoverable mode switch / UAC / session / GPU reset.
RECOVERABLE_HRESULTS = frozenset({
    DXGI_ERROR_ACCESS_LOST,
    DXGI_ERROR_MODE_CHANGE_IN_PROGRESS,
    DXGI_ERROR_NOT_CURRENTLY_AVAILABLE,
    DXGI_ERROR_DEVICE_REMOVED,
    DXGI_ERROR_DEVICE_HUNG,
    DXGI_ERROR_DEVICE_RESET,
    DXGI_ERROR_SESSION_DISCONNECTED,
    DXGI_ERROR_ACCESS_DENIED,
    E_ACCESSDENIED,
})

# Supported 8-bit 4-byte-per-pixel DXGI formats -> PyAV VideoFrame pixel format.
SUPPORTED_PIXEL_FORMATS = {
    DXGI_FORMAT_B8G8R8A8_UNORM: "bgr0",
    DXGI_FORMAT_B8G8R8X8_UNORM: "bgr0",
    DXGI_FORMAT_R8G8B8A8_UNORM: "rgb0",
}

# Verified Windows SDK COM vtable slot indices (0-based).
VTBL_IUNKNOWN_QUERY_INTERFACE = 0
VTBL_IUNKNOWN_ADD_REF = 1
VTBL_IUNKNOWN_RELEASE = 2

VTBL_DXGIFACTORY1_ENUM_ADAPTERS1 = 12
VTBL_DXGIFACTORY1_IS_CURRENT = 13

VTBL_DXGIADAPTER_ENUM_OUTPUTS = 7

VTBL_DXGIOUTPUT_GET_DESC = 7
VTBL_DXGIOUTPUT1_DUPLICATE_OUTPUT = 22
VTBL_DXGIOUTPUT5_DUPLICATE_OUTPUT1 = 26

VTBL_DXGIOUTDUPL_GET_DESC = 7
VTBL_DXGIOUTDUPL_ACQUIRE_NEXT_FRAME = 8
VTBL_DXGIOUTDUPL_RELEASE_FRAME = 14

VTBL_D3D11DEVICE_CREATE_TEXTURE2D = 5
VTBL_D3D11TEXTURE2D_GET_DESC = 10

VTBL_D3D11CONTEXT_MAP = 14
VTBL_D3D11CONTEXT_UNMAP = 15
VTBL_D3D11CONTEXT_COPY_RESOURCE = 47

_MAX_POINTER_ONLY_RETRIES = 8


class DXGIError(RuntimeError):
    """Base error for DXGI Desktop Duplication."""

    def __init__(self, message, hresult=None):
        super().__init__(message)
        self.hresult = None if hresult is None else (hresult & 0xFFFFFFFF)


class DXGIUnsupportedError(DXGIError):
    """Non-recoverable incompatibility; caller should fall back to MSS."""


class DXGIAccessLostError(DXGIError):
    """Mode switch, UAC secure desktop, session disconnect, or GPU reset."""


# Fixed-width Win32/DXGI/D3D11 structures matching Windows x64 MSVC ABI on all OSes.
class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("bottom", ctypes.c_int32),
    ]


class POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
    ]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", ctypes.c_uint32),
        ("szDevice", ctypes.c_uint16 * 32),
    ]


class DXGI_RATIONAL(ctypes.Structure):
    _fields_ = [
        ("Numerator", ctypes.c_uint32),
        ("Denominator", ctypes.c_uint32),
    ]


class DXGI_MODE_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint32),
        ("Height", ctypes.c_uint32),
        ("RefreshRate", DXGI_RATIONAL),
        ("Format", ctypes.c_uint32),
        ("ScanlineOrdering", ctypes.c_uint32),
        ("Scaling", ctypes.c_uint32),
    ]


class DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [
        ("DeviceName", ctypes.c_uint16 * 32),
        ("DesktopCoordinates", RECT),
        ("AttachedToDesktop", ctypes.c_int32),
        ("Rotation", ctypes.c_int32),
        ("Monitor", ctypes.c_void_p),
    ]


class DXGI_OUTDUPL_DESC(ctypes.Structure):
    _fields_ = [
        ("ModeDesc", DXGI_MODE_DESC),
        ("Rotation", ctypes.c_uint32),
        ("DesktopImageInSystemMemory", ctypes.c_int32),
    ]


class DXGI_OUTDUPL_POINTER_POSITION(ctypes.Structure):
    _fields_ = [
        ("Position", POINT),
        ("Visible", ctypes.c_int32),
    ]


class DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    _fields_ = [
        ("LastPresentTime", ctypes.c_int64),
        ("LastMouseUpdateTime", ctypes.c_int64),
        ("AccumulatedFrames", ctypes.c_uint32),
        ("RectsCoalesced", ctypes.c_int32),
        ("ProtectedContentMaskedOut", ctypes.c_int32),
        ("PointerPosition", DXGI_OUTDUPL_POINTER_POSITION),
        ("TotalMetadataBufferSize", ctypes.c_uint32),
        ("PointerShapeBufferSize", ctypes.c_uint32),
    ]


class DXGI_SAMPLE_DESC(ctypes.Structure):
    _fields_ = [
        ("Count", ctypes.c_uint32),
        ("Quality", ctypes.c_uint32),
    ]


class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint32),
        ("Height", ctypes.c_uint32),
        ("MipLevels", ctypes.c_uint32),
        ("ArraySize", ctypes.c_uint32),
        ("Format", ctypes.c_uint32),
        ("SampleDesc", DXGI_SAMPLE_DESC),
        ("Usage", ctypes.c_uint32),
        ("BindFlags", ctypes.c_uint32),
        ("CPUAccessFlags", ctypes.c_uint32),
        ("MiscFlags", ctypes.c_uint32),
    ]


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", ctypes.c_uint32),
        ("DepthPitch", ctypes.c_uint32),
    ]


IID_IDXGIFactory1 = GUID(
    0x770AAE78, 0xF26F, 0x4DBA, (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87)
)
IID_IDXGIOutput1 = GUID(
    0x00CDDEA8, 0x939B, 0x4B83, (ctypes.c_ubyte * 8)(0xA3, 0x40, 0xA6, 0x85, 0x22, 0x66, 0x66, 0xCC)
)
IID_IDXGIOutput5 = GUID(
    0x80A07424, 0xAB52, 0x42EB, (ctypes.c_ubyte * 8)(0x83, 0x3C, 0x0C, 0x42, 0xFD, 0x28, 0x2D, 0x98)
)
IID_ID3D11Texture2D = GUID(
    0x6F15AAF2, 0xD208, 0x4E89, (ctypes.c_ubyte * 8)(0x9A, 0xB4, 0x48, 0x95, 0x35, 0xD3, 0x4F, 0x9C)
)


def _u32(hr):
    return hr & 0xFFFFFFFF


def _failed(hr):
    return (hr & 0xFFFFFFFF) >= 0x80000000


def _fmt_hr(hr):
    return f"0x{_u32(hr):08X}"


def capture_backend_preference():
    """Return configured backend preference: 'auto', 'dxgi', or 'mss'."""
    value = os.environ.get("REMOTEDESK_CAPTURE_BACKEND", "auto").strip().lower()
    if value in ("", "auto"):
        return "auto"
    if value in ("dxgi", "mss"):
        return value
    return "auto"


def enable_windows_dpi_awareness():
    """Establish Per-Monitor DPI awareness on Windows before capture or input.

    Safe to call repeatedly; returns the name of the API that succeeded, or
    None when unavailable or non-Windows.
    """
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
    except (AttributeError, OSError):
        return None
    try:
        set_context = user32.SetProcessDpiAwarenessContext
        set_context.argtypes = [ctypes.c_void_p]
        set_context.restype = ctypes.c_int32
        if set_context(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            return "SetProcessDpiAwarenessContext"
    except (AttributeError, OSError):
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        set_awareness = shcore.SetProcessDpiAwareness
        set_awareness.argtypes = [ctypes.c_int32]
        set_awareness.restype = ctypes.c_int32
        hr = _u32(set_awareness(PROCESS_PER_MONITOR_DPI_AWARE))
        if hr in (S_OK, E_ACCESSDENIED):
            return "SetProcessDpiAwareness"
    except (AttributeError, OSError):
        pass
    try:
        legacy = user32.SetProcessDPIAware
        legacy.argtypes = []
        legacy.restype = ctypes.c_int32
        if legacy():
            return "SetProcessDPIAware"
    except (AttributeError, OSError):
        pass
    return None


class _Win32COMBackend:
    """Thin Win32 DLL + COM vtable caller. Replaced in unit tests on macOS/Linux."""

    def __init__(self):
        if sys.platform != "win32" or not hasattr(ctypes, "WinDLL") or not hasattr(ctypes, "WINFUNCTYPE"):
            raise DXGIUnsupportedError("DXGI 仅支持 Windows 平台。")
        try:
            self._dxgi = ctypes.WinDLL("dxgi", use_last_error=True)
            self._d3d11 = ctypes.WinDLL("d3d11", use_last_error=True)
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        except OSError as error:
            raise DXGIUnsupportedError(f"无法加载 DXGI/D3D11 系统库：{error}") from error

        self._create_factory1 = self._dxgi.CreateDXGIFactory1
        self._create_factory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        self._create_factory1.restype = ctypes.c_int32

        self._create_device = self._d3d11.D3D11CreateDevice
        self._create_device.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._create_device.restype = ctypes.c_int32

        self._get_monitor_info = self._user32.GetMonitorInfoW
        self._get_monitor_info.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFOEXW)]
        self._get_monitor_info.restype = ctypes.c_int32

        wf = ctypes.WINFUNCTYPE
        self._fn_qi = wf(ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
        self._fn_release = wf(ctypes.c_uint32, ctypes.c_void_p)
        self._fn_enum_adapters1 = wf(ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))
        self._fn_enum_outputs = wf(ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))
        self._fn_output_get_desc = wf(ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(DXGI_OUTPUT_DESC))
        self._fn_dup_output = wf(
            ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )
        self._fn_dup_output1 = wf(
            ctypes.c_int32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._fn_dupl_get_desc = wf(None, ctypes.c_void_p, ctypes.POINTER(DXGI_OUTDUPL_DESC))
        self._fn_acquire = wf(
            ctypes.c_int32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(DXGI_OUTDUPL_FRAME_INFO),
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._fn_release_frame = wf(ctypes.c_int32, ctypes.c_void_p)
        self._fn_create_tex2d = wf(
            ctypes.c_int32,
            ctypes.c_void_p,
            ctypes.POINTER(D3D11_TEXTURE2D_DESC),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._fn_tex2d_get_desc = wf(None, ctypes.c_void_p, ctypes.POINTER(D3D11_TEXTURE2D_DESC))
        self._fn_copy_resource = wf(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        self._fn_map = wf(
            ctypes.c_int32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE),
        )
        self._fn_unmap = wf(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32)

    @staticmethod
    def _vtable_method(obj_ptr, slot, proto):
        if not obj_ptr:
            raise DXGIError("空 COM 接口指针。")
        vtbl_ptr = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        if not vtbl_ptr:
            raise DXGIError("空 COM 虚表指针。")
        addr = vtbl_ptr[slot]
        if not addr:
            raise DXGIError(f"COM 虚表槽位 {slot} 为空。")
        return proto(addr)

    def create_dxgi_factory1(self):
        out = ctypes.c_void_p()
        hr = self._create_factory1(ctypes.byref(IID_IDXGIFactory1), ctypes.byref(out))
        return hr, out.value

    def create_d3d11_device(self, adapter_ptr):
        levels = (ctypes.c_uint32 * 3)(D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_10_1, D3D_FEATURE_LEVEL_10_0)
        feature_level = ctypes.c_uint32()
        device = ctypes.c_void_p()
        context = ctypes.c_void_p()
        hr = self._create_device(
            adapter_ptr,
            D3D_DRIVER_TYPE_UNKNOWN,
            None,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            levels,
            len(levels),
            D3D11_SDK_VERSION,
            ctypes.byref(device),
            ctypes.byref(feature_level),
            ctypes.byref(context),
        )
        return hr, device.value, context.value

    def query_interface(self, obj_ptr, iid):
        out = ctypes.c_void_p()
        fn = self._vtable_method(obj_ptr, VTBL_IUNKNOWN_QUERY_INTERFACE, self._fn_qi)
        hr = fn(obj_ptr, ctypes.byref(iid), ctypes.byref(out))
        return hr, out.value

    def release(self, obj_ptr):
        if obj_ptr:
            fn = self._vtable_method(obj_ptr, VTBL_IUNKNOWN_RELEASE, self._fn_release)
            fn(obj_ptr)

    def enum_adapters1(self, factory_ptr, index):
        out = ctypes.c_void_p()
        fn = self._vtable_method(factory_ptr, VTBL_DXGIFACTORY1_ENUM_ADAPTERS1, self._fn_enum_adapters1)
        hr = fn(factory_ptr, index, ctypes.byref(out))
        return hr, out.value

    def enum_outputs(self, adapter_ptr, index):
        out = ctypes.c_void_p()
        fn = self._vtable_method(adapter_ptr, VTBL_DXGIADAPTER_ENUM_OUTPUTS, self._fn_enum_outputs)
        hr = fn(adapter_ptr, index, ctypes.byref(out))
        return hr, out.value

    def output_get_desc(self, output_ptr):
        desc = DXGI_OUTPUT_DESC()
        fn = self._vtable_method(output_ptr, VTBL_DXGIOUTPUT_GET_DESC, self._fn_output_get_desc)
        hr = fn(output_ptr, ctypes.byref(desc))
        return hr, desc

    def is_primary_monitor(self, hmonitor):
        if not hmonitor:
            return None
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not self._get_monitor_info(hmonitor, ctypes.byref(info)):
            return None
        return bool(info.dwFlags & MONITORINFOF_PRIMARY)

    def duplicate_output1(self, output5_ptr, device_ptr, formats):
        out = ctypes.c_void_p()
        arr = (ctypes.c_uint32 * len(formats))(*formats)
        fn = self._vtable_method(output5_ptr, VTBL_DXGIOUTPUT5_DUPLICATE_OUTPUT1, self._fn_dup_output1)
        hr = fn(output5_ptr, device_ptr, 0, len(formats), arr, ctypes.byref(out))
        return hr, out.value

    def duplicate_output(self, output1_ptr, device_ptr):
        out = ctypes.c_void_p()
        fn = self._vtable_method(output1_ptr, VTBL_DXGIOUTPUT1_DUPLICATE_OUTPUT, self._fn_dup_output)
        hr = fn(output1_ptr, device_ptr, ctypes.byref(out))
        return hr, out.value

    def duplication_get_desc(self, dupl_ptr):
        desc = DXGI_OUTDUPL_DESC()
        fn = self._vtable_method(dupl_ptr, VTBL_DXGIOUTDUPL_GET_DESC, self._fn_dupl_get_desc)
        fn(dupl_ptr, ctypes.byref(desc))
        return desc

    def acquire_next_frame(self, dupl_ptr, timeout_ms):
        info = DXGI_OUTDUPL_FRAME_INFO()
        resource = ctypes.c_void_p()
        fn = self._vtable_method(dupl_ptr, VTBL_DXGIOUTDUPL_ACQUIRE_NEXT_FRAME, self._fn_acquire)
        hr = fn(dupl_ptr, timeout_ms, ctypes.byref(info), ctypes.byref(resource))
        return hr, info, resource.value

    def release_frame(self, dupl_ptr):
        fn = self._vtable_method(dupl_ptr, VTBL_DXGIOUTDUPL_RELEASE_FRAME, self._fn_release_frame)
        return fn(dupl_ptr)

    def texture_get_desc(self, tex_ptr):
        desc = D3D11_TEXTURE2D_DESC()
        fn = self._vtable_method(tex_ptr, VTBL_D3D11TEXTURE2D_GET_DESC, self._fn_tex2d_get_desc)
        fn(tex_ptr, ctypes.byref(desc))
        return desc

    def create_staging_texture(self, device_ptr, width, height, dxgi_format):
        desc = D3D11_TEXTURE2D_DESC()
        desc.Width = width
        desc.Height = height
        desc.MipLevels = 1
        desc.ArraySize = 1
        desc.Format = dxgi_format
        desc.SampleDesc.Count = 1
        desc.SampleDesc.Quality = 0
        desc.Usage = D3D11_USAGE_STAGING
        desc.BindFlags = 0
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ
        desc.MiscFlags = 0
        out = ctypes.c_void_p()
        fn = self._vtable_method(device_ptr, VTBL_D3D11DEVICE_CREATE_TEXTURE2D, self._fn_create_tex2d)
        hr = fn(device_ptr, ctypes.byref(desc), None, ctypes.byref(out))
        return hr, out.value

    def copy_resource(self, context_ptr, dst_ptr, src_ptr):
        fn = self._vtable_method(context_ptr, VTBL_D3D11CONTEXT_COPY_RESOURCE, self._fn_copy_resource)
        fn(context_ptr, dst_ptr, src_ptr)

    def map_read(self, context_ptr, staging_ptr):
        mapped = D3D11_MAPPED_SUBRESOURCE()
        fn = self._vtable_method(context_ptr, VTBL_D3D11CONTEXT_MAP, self._fn_map)
        hr = fn(context_ptr, staging_ptr, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped))
        return hr, mapped

    def unmap(self, context_ptr, staging_ptr):
        fn = self._vtable_method(context_ptr, VTBL_D3D11CONTEXT_UNMAP, self._fn_unmap)
        fn(context_ptr, staging_ptr, 0)


@dataclass(frozen=True)
class DXGIAcquireResult:
    fresh: bool
    width: int
    height: int
    pixel_format: str
    monitor: dict
    wait_s: float
    grab_s: float
    copy_s: float
    accumulated_frames: int = 0


def _raise_for_hr(context, hr):
    code = _u32(hr)
    message = f"{context}失败（HRESULT={_fmt_hr(code)}）"
    if code in RECOVERABLE_HRESULTS:
        raise DXGIAccessLostError(message, code)
    raise DXGIUnsupportedError(message, code)


class DXGICapture:
    """Single-threaded owner of a Windows DXGI Desktop Duplication session."""

    def __init__(self, *, backend=None, clock=time.monotonic):
        self._backend = backend if backend is not None else _Win32COMBackend()
        self._clock = clock
        self._owner_thread = threading.get_ident()
        self._factory = None
        self._adapter = None
        self._output = None
        self._device = None
        self._context = None
        self._duplication = None
        self._staging = None
        self._staging_spec = None  # (width, height, dxgi_format)
        self._monitor = None
        self._pixel_format = "bgr0"
        self._dxgi_format = DXGI_FORMAT_B8G8R8A8_UNORM
        self._closed = False
        try:
            self._open()
        except BaseException:
            self.close()
            raise

    @property
    def monitor(self):
        return dict(self._monitor) if self._monitor is not None else None

    @property
    def pixel_format(self):
        return self._pixel_format

    def _require_owner_thread(self):
        if threading.get_ident() != self._owner_thread:
            raise RuntimeError("DXGICapture 必须在创建它的线程中使用和释放。")
        if self._closed or self._duplication is None:
            raise RuntimeError("DXGICapture 已关闭。")

    def _select_primary_output(self, factory):
        best = None  # (priority, adapter, output, geometry, rotation)
        try:
            adapter_index = 0
            while True:
                hr, adapter = self._backend.enum_adapters1(factory, adapter_index)
                adapter_index += 1
                if _u32(hr) == DXGI_ERROR_NOT_FOUND:
                    break
                if _failed(hr) or not adapter:
                    continue
                adapter_kept = False
                try:
                    output_index = 0
                    while True:
                        hr_out, output = self._backend.enum_outputs(adapter, output_index)
                        output_index += 1
                        if _u32(hr_out) == DXGI_ERROR_NOT_FOUND:
                            break
                        if _failed(hr_out) or not output:
                            continue
                        output_kept = False
                        try:
                            hr_desc, desc = self._backend.output_get_desc(output)
                            if _failed(hr_desc) or not desc.AttachedToDesktop:
                                continue
                            rect = desc.DesktopCoordinates
                            width = int(rect.right - rect.left)
                            height = int(rect.bottom - rect.top)
                            if width < 1 or height < 1:
                                continue
                            geometry = {
                                "left": int(rect.left),
                                "top": int(rect.top),
                                "width": width,
                                "height": height,
                            }
                            primary_flag = self._backend.is_primary_monitor(desc.Monitor)
                            if primary_flag is True:
                                priority = 3
                            elif geometry["left"] == 0 and geometry["top"] == 0:
                                priority = 2
                            else:
                                priority = 1
                            if best is None or priority > best[0]:
                                if best is not None:
                                    _, old_adapter, old_output, _, _ = best
                                    self._backend.release(old_output)
                                    if old_adapter != adapter:
                                        self._backend.release(old_adapter)
                                best = (priority, adapter, output, geometry, int(desc.Rotation))
                                output_kept = True
                                adapter_kept = True
                        finally:
                            if not output_kept:
                                self._backend.release(output)
                        if best is not None and best[0] == 3:
                            break
                finally:
                    if not adapter_kept:
                        self._backend.release(adapter)
                if best is not None and best[0] == 3:
                    break
        except BaseException:
            if best is not None:
                _, old_adapter, old_output, _, _ = best
                self._backend.release(old_output)
                self._backend.release(old_adapter)
            raise
        if best is None:
            raise DXGIUnsupportedError("未找到已连接到桌面的 DXGI 显示输出。")
        _, adapter, output, geometry, rotation = best
        return adapter, output, geometry, rotation

    def _create_duplication(self, output, device):
        # Prefer DXGI 1.5 DuplicateOutput1 so HDR desktops can output SDR BGRA.
        hr_q5, output5 = self._backend.query_interface(output, IID_IDXGIOutput5)
        if not _failed(hr_q5) and output5:
            try:
                hr_dup1, dupl = self._backend.duplicate_output1(
                    output5, device, (DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_FORMAT_R8G8B8A8_UNORM)
                )
                if not _failed(hr_dup1) and dupl:
                    return dupl
                if _u32(hr_dup1) in RECOVERABLE_HRESULTS:
                    _raise_for_hr("DuplicateOutput1", hr_dup1)
            finally:
                self._backend.release(output5)

        hr_q1, output1 = self._backend.query_interface(output, IID_IDXGIOutput1)
        if _failed(hr_q1) or not output1:
            _raise_for_hr("查询 IDXGIOutput1", hr_q1)
        try:
            hr_dup, dupl = self._backend.duplicate_output(output1, device)
            if _failed(hr_dup) or not dupl:
                _raise_for_hr("DuplicateOutput", hr_dup)
            return dupl
        finally:
            self._backend.release(output1)

    def _open(self):
        hr, factory = self._backend.create_dxgi_factory1()
        if _failed(hr) or not factory:
            _raise_for_hr("CreateDXGIFactory1", hr)
        self._factory = factory

        adapter, output, geometry, output_rotation = self._select_primary_output(factory)
        self._adapter = adapter
        self._output = output

        if output_rotation not in (DXGI_MODE_ROTATION_UNSPECIFIED, DXGI_MODE_ROTATION_IDENTITY):
            raise DXGIUnsupportedError(f"暂不支持旋转显示器的 DXGI 复制（rotation={output_rotation}）。")

        hr_dev, device, context = self._backend.create_d3d11_device(adapter)
        if _failed(hr_dev) or not device or not context:
            if context:
                self._backend.release(context)
            if device:
                self._backend.release(device)
            _raise_for_hr("D3D11CreateDevice", hr_dev)
        self._device = device
        self._context = context

        dupl = self._create_duplication(output, device)
        self._duplication = dupl

        dupl_desc = self._backend.duplication_get_desc(dupl)
        if int(dupl_desc.Rotation) not in (DXGI_MODE_ROTATION_UNSPECIFIED, DXGI_MODE_ROTATION_IDENTITY):
            raise DXGIUnsupportedError(f"暂不支持旋转显示器的 DXGI 复制（rotation={int(dupl_desc.Rotation)}）。")
        mode_w = int(dupl_desc.ModeDesc.Width)
        mode_h = int(dupl_desc.ModeDesc.Height)
        dxgi_fmt = int(dupl_desc.ModeDesc.Format)
        if dxgi_fmt not in SUPPORTED_PIXEL_FORMATS:
            raise DXGIUnsupportedError(f"暂不支持该 DXGI 像素格式（format={dxgi_fmt}）。")
        if mode_w < 1 or mode_h < 1:
            raise DXGIUnsupportedError("DXGI 输出分辨率无效。")
        if mode_w != geometry["width"] or mode_h != geometry["height"]:
            raise DXGIUnsupportedError(
                f"DXGI 输出尺寸（{mode_w}x{mode_h}）与桌面坐标（{geometry['width']}x{geometry['height']}）不一致。"
            )
        self._monitor = geometry
        self._dxgi_format = dxgi_fmt
        self._pixel_format = SUPPORTED_PIXEL_FORMATS[dxgi_fmt]

    def _ensure_staging(self, width, height, dxgi_format):
        spec = (width, height, dxgi_format)
        if self._staging is not None and self._staging_spec == spec:
            return self._staging
        if self._staging is not None:
            self._backend.release(self._staging)
            self._staging = None
            self._staging_spec = None
        hr, staging = self._backend.create_staging_texture(self._device, width, height, dxgi_format)
        if _failed(hr) or not staging:
            _raise_for_hr("创建 DXGI staging 纹理", hr)
        self._staging = staging
        self._staging_spec = spec
        return staging

    def acquire_into(self, copy_fn, *, timeout_ms=16):
        """Acquire the latest desktop frame and invoke ``copy_fn`` while mapped.

        ``copy_fn(p_data, row_pitch, width, height, pixel_format)`` runs while the
        staging texture is mapped for CPU read and must copy out any needed bytes
        before returning.
        """
        self._require_owner_thread()
        timeout_ms = max(0, int(timeout_ms))
        wait_s = 0.0
        grab_s = 0.0
        deadline = self._clock() + timeout_ms / 1000.0
        retries = 0
        first_try = True

        while True:
            # Probe with 0 ms first so an already-ready frame records 0 wait time.
            if first_try:
                call_timeout = 0
                first_try = False
            else:
                remaining_s = deadline - self._clock()
                if remaining_s <= 0:
                    return DXGIAcquireResult(
                        fresh=False,
                        width=self._monitor["width"],
                        height=self._monitor["height"],
                        pixel_format=self._pixel_format,
                        monitor=self.monitor,
                        wait_s=wait_s,
                        grab_s=0.0,
                        copy_s=0.0,
                    )
                # Use ceiling ms so sub-millisecond remainders never truncate to 0
                # and trigger a 1 ms busy-wait loop before a heartbeat deadline.
                call_timeout = max(1, math.ceil(remaining_s * 1000.0))

            t0 = self._clock()
            hr, info, resource = self._backend.acquire_next_frame(self._duplication, call_timeout)
            t1 = self._clock()
            code = _u32(hr)

            if code == DXGI_ERROR_WAIT_TIMEOUT:
                if call_timeout > 0:
                    wait_s += max(0.0, t1 - t0)
                    return DXGIAcquireResult(
                        fresh=False,
                        width=self._monitor["width"],
                        height=self._monitor["height"],
                        pixel_format=self._pixel_format,
                        monitor=self.monitor,
                        wait_s=wait_s,
                        grab_s=0.0,
                        copy_s=0.0,
                    )
                if timeout_ms == 0:
                    return DXGIAcquireResult(
                        fresh=False,
                        width=self._monitor["width"],
                        height=self._monitor["height"],
                        pixel_format=self._pixel_format,
                        monitor=self.monitor,
                        wait_s=wait_s,
                        grab_s=0.0,
                        copy_s=0.0,
                    )
                continue

            if _failed(hr):
                if resource:
                    self._backend.release(resource)
                _raise_for_hr("AcquireNextFrame", hr)

            if call_timeout > 0:
                wait_s += max(0.0, t1 - t0)
            else:
                grab_s += max(0.0, t1 - t0)

            # LastPresentTime == 0 indicates a pointer-only metadata update without a new desktop image.
            if int(info.LastPresentTime) == 0:
                try:
                    if resource:
                        self._backend.release(resource)
                finally:
                    hr_rel = self._backend.release_frame(self._duplication)
                if _failed(hr_rel):
                    _raise_for_hr("ReleaseFrame", hr_rel)
                retries += 1
                remaining_s = deadline - self._clock()
                if retries >= _MAX_POINTER_ONLY_RETRIES or timeout_ms == 0 or remaining_s <= 0:
                    # Avoid tight spinning if rapid pointer-only updates exhaust retries early.
                    if retries >= _MAX_POINTER_ONLY_RETRIES and remaining_s > 0:
                        sleep_for = min(remaining_s, 0.004)
                        sleep_t0 = self._clock()
                        time.sleep(sleep_for)
                        wait_s += max(0.0, self._clock() - sleep_t0)
                    return DXGIAcquireResult(
                        fresh=False,
                        width=self._monitor["width"],
                        height=self._monitor["height"],
                        pixel_format=self._pixel_format,
                        monitor=self.monitor,
                        wait_s=wait_s,
                        grab_s=0.0,
                        copy_s=0.0,
                    )
                continue

            # New desktop image acquired: copy to staging texture and release frame immediately.
            grab_started = self._clock()
            desktop_tex = None
            staging = None
            width = height = 0
            pixel_format = self._pixel_format
            try:
                if not resource:
                    raise DXGIAccessLostError("AcquireNextFrame 返回了空纹理资源。")
                hr_qi, desktop_tex = self._backend.query_interface(resource, IID_ID3D11Texture2D)
                if _failed(hr_qi) or not desktop_tex:
                    _raise_for_hr("查询 ID3D11Texture2D", hr_qi)
                tex_desc = self._backend.texture_get_desc(desktop_tex)
                dxgi_fmt = int(tex_desc.Format)
                if dxgi_fmt not in SUPPORTED_PIXEL_FORMATS:
                    raise DXGIUnsupportedError(f"桌面纹理切换为不支持的格式（format={dxgi_fmt}）。")
                width, height = int(tex_desc.Width), int(tex_desc.Height)
                if width < 1 or height < 1:
                    raise DXGIAccessLostError("桌面纹理尺寸无效。")
                pixel_format = SUPPORTED_PIXEL_FORMATS[dxgi_fmt]
                self._dxgi_format = dxgi_fmt
                self._pixel_format = pixel_format
                if width != self._monitor["width"] or height != self._monitor["height"]:
                    self._monitor = {
                        "left": self._monitor["left"],
                        "top": self._monitor["top"],
                        "width": width,
                        "height": height,
                    }
                staging = self._ensure_staging(width, height, dxgi_fmt)
                self._backend.copy_resource(self._context, staging, desktop_tex)
            finally:
                if desktop_tex:
                    self._backend.release(desktop_tex)
                if resource:
                    self._backend.release(resource)
                hr_rel = self._backend.release_frame(self._duplication)
            if _failed(hr_rel):
                _raise_for_hr("ReleaseFrame", hr_rel)

            hr_map, mapped = self._backend.map_read(self._context, staging)
            map_done = self._clock()
            if _failed(hr_map):
                _raise_for_hr("Map staging 纹理", hr_map)
            grab_s += max(0.0, map_done - grab_started)
            copy_s = 0.0
            try:
                if not mapped.pData or int(mapped.RowPitch) < width * 4:
                    raise DXGIAccessLostError("DXGI staging 纹理映射指针或行距无效。")
                copy_started = self._clock()
                copy_fn(mapped.pData, int(mapped.RowPitch), width, height, pixel_format)
                copy_s = max(0.0, self._clock() - copy_started)
            finally:
                unmap_started = self._clock()
                self._backend.unmap(self._context, staging)
                grab_s += max(0.0, self._clock() - unmap_started)

            return DXGIAcquireResult(
                fresh=True,
                width=width,
                height=height,
                pixel_format=pixel_format,
                monitor=self.monitor,
                wait_s=wait_s,
                grab_s=grab_s,
                copy_s=copy_s,
                accumulated_frames=int(info.AccumulatedFrames),
            )

    def close(self):
        if self._closed:
            return
        self._closed = True
        for attr in ("_staging", "_duplication", "_context", "_device", "_output", "_adapter", "_factory"):
            ptr = getattr(self, attr, None)
            setattr(self, attr, None)
            if ptr:
                try:
                    self._backend.release(ptr)
                except Exception:
                    pass
        self._staging_spec = None
