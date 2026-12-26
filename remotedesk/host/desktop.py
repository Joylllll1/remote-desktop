"""Visible desktop capture and input for an explicitly started host.

Requires mss>=10.2,<11, Pillow and pynput. Linux hosts need a real X11
desktop session; Wayland and headless sessions are deliberately unsupported.
No input listeners, background service or permission prompts are installed.
"""

from __future__ import annotations

from collections import deque
import ctypes
from dataclasses import dataclass
import io
import logging
import math
import os
import sys
import threading
import time

from remotedesk.host.dxgi import (
    DXGIAccessLostError,
    DXGICapture,
    DXGIError,
    DXGIUnsupportedError,
    capture_backend_preference,
    enable_windows_dpi_awareness,
)


@dataclass
class CapturedVideoFrame:
    """One scaled 4:4:4 video frame plus separated capture/conversion timings."""

    frame: object
    width: int
    height: int
    fresh: bool
    backend: str
    tracks_freshness: bool
    wait_s: float = 0.0
    grab_s: float = 0.0
    convert_s: float = 0.0
    seed: bool = False


def _cycle_macos_input_source():
    """Cycle enabled macOS keyboard input sources (e.g. ABC <-> Pinyin)."""
    try:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        hitoolbox = ctypes.CDLL(
            "/System/Library/Frameworks/Carbon.framework/Frameworks/HIToolbox.framework/HIToolbox"
        )
    except OSError:
        return False
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    cf.CFEqual.restype = ctypes.c_bool
    cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
    cf.CFBooleanGetValue.restype = ctypes.c_bool
    hitoolbox.TISCopyCurrentKeyboardInputSource.restype = ctypes.c_void_p
    hitoolbox.TISCreateInputSourceList.argtypes = [ctypes.c_void_p, ctypes.c_bool]
    hitoolbox.TISCreateInputSourceList.restype = ctypes.c_void_p
    hitoolbox.TISGetInputSourceProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    hitoolbox.TISGetInputSourceProperty.restype = ctypes.c_void_p
    hitoolbox.TISSelectInputSource.argtypes = [ctypes.c_void_p]
    hitoolbox.TISSelectInputSource.restype = ctypes.c_int32
    try:
        k_id = ctypes.c_void_p.in_dll(hitoolbox, "kTISPropertyInputSourceID")
        k_cat = ctypes.c_void_p.in_dll(hitoolbox, "kTISPropertyInputSourceCategory")
        k_sel = ctypes.c_void_p.in_dll(hitoolbox, "kTISPropertyInputSourceIsSelectCapable")
        k_kb = ctypes.c_void_p.in_dll(hitoolbox, "kTISCategoryKeyboardInputSource")
    except ValueError:
        return False

    current = hitoolbox.TISCopyCurrentKeyboardInputSource()
    sources = hitoolbox.TISCreateInputSourceList(None, False)
    try:
        if not current or not sources:
            return False
        current_id = hitoolbox.TISGetInputSourceProperty(current, k_id)
        if not current_id:
            return False
        selectable = []
        current_index = -1
        for index in range(cf.CFArrayGetCount(sources)):
            source = cf.CFArrayGetValueAtIndex(sources, index)
            category = hitoolbox.TISGetInputSourceProperty(source, k_cat)
            capable = hitoolbox.TISGetInputSourceProperty(source, k_sel)
            if not (category and capable and cf.CFEqual(category, k_kb) and cf.CFBooleanGetValue(capable)):
                continue
            source_id = hitoolbox.TISGetInputSourceProperty(source, k_id)
            if source_id and cf.CFEqual(source_id, current_id):
                current_index = len(selectable)
            selectable.append(source)
        if len(selectable) < 2:
            return False
        target = selectable[(current_index + 1) % len(selectable)]
        return hitoolbox.TISSelectInputSource(target) == 0
    finally:
        if sources:
            cf.CFRelease(sources)
        if current:
            cf.CFRelease(current)


class _MacKeyboard:
    """Post macOS Quartz events with proper FlagsChanged and arrow/Fn flags.

    pynput's macOS controller posts modifier keys as KeyDown and clears the
    SecondaryFn/NumericPad flags on arrow keys, which causes Mission Control,
    Spaces switching (Ctrl+Arrow), Cmd+Tab, and Caps Lock IME toggle to fail.
    """

    _ARROW_VKS = {123, 124, 125, 126}
    _FN_VKS = {
        64, 79, 80, 90, 96, 97, 98, 99, 100, 101, 103, 105, 106, 107, 109,
        111, 113, 115, 116, 117, 118, 119, 120, 121, 122,
    }

    def __init__(self, base, key_enum, quartz=None, cycle_input_source=_cycle_macos_input_source):
        if quartz is None:
            import Quartz as quartz
        self._base = base
        self._key_enum = key_enum
        self._quartz = quartz
        self._cycle_input_source = cycle_input_source
        self._modifiers = set()
        self._modifier_masks = {
            key_enum.cmd: quartz.kCGEventFlagMaskCommand,
            key_enum.cmd_l: quartz.kCGEventFlagMaskCommand,
            key_enum.cmd_r: quartz.kCGEventFlagMaskCommand,
            key_enum.ctrl: quartz.kCGEventFlagMaskControl,
            key_enum.ctrl_l: quartz.kCGEventFlagMaskControl,
            key_enum.ctrl_r: quartz.kCGEventFlagMaskControl,
            key_enum.alt: quartz.kCGEventFlagMaskAlternate,
            key_enum.alt_l: quartz.kCGEventFlagMaskAlternate,
            key_enum.alt_r: quartz.kCGEventFlagMaskAlternate,
            key_enum.alt_gr: quartz.kCGEventFlagMaskAlternate,
            key_enum.shift: quartz.kCGEventFlagMaskShift,
            key_enum.shift_l: quartz.kCGEventFlagMaskShift,
            key_enum.shift_r: quartz.kCGEventFlagMaskShift,
        }
        self._caps_cycled = False

    def _flags(self, extra=0):
        flags = extra
        for key in self._modifiers:
            flags |= self._modifier_masks.get(key, 0)
        return flags

    def _post(self, key, down):
        quartz = self._quartz
        if key == self._key_enum.caps_lock:
            if down:
                self._caps_cycled = bool(self._cycle_input_source())
                if self._caps_cycled:
                    return
            elif self._caps_cycled:
                self._caps_cycled = False
                return
        if key in self._modifier_masks:
            if down:
                self._modifiers.add(key)
            else:
                self._modifiers.discard(key)
            vk = key.value.vk
            event = quartz.CGEventCreateKeyboardEvent(None, vk, down)
            quartz.CGEventSetType(event, quartz.kCGEventFlagsChanged)
            quartz.CGEventSetFlags(event, self._flags())
            quartz.CGEventPost(quartz.kCGHIDEventTap, event)
            return

        if isinstance(key, self._key_enum):
            vk = key.value.vk
            char = None
        else:
            char = key
            vk = getattr(self._base, "_mapping", {}).get(char)
        extra = 0
        if vk in self._ARROW_VKS:
            extra = quartz.kCGEventFlagMaskNumericPad | quartz.kCGEventFlagMaskSecondaryFn
        elif vk in self._FN_VKS:
            extra = quartz.kCGEventFlagMaskSecondaryFn
        event = quartz.CGEventCreateKeyboardEvent(None, 0 if vk is None else vk, down)
        quartz.CGEventSetFlags(event, self._flags(extra))
        if vk is None and isinstance(char, str):
            quartz.CGEventKeyboardSetUnicodeString(event, len(char), char)
        quartz.CGEventPost(quartz.kCGHIDEventTap, event)

    def press(self, key):
        self._post(key, True)

    def release(self, key):
        self._post(key, False)


class Desktop:
    """Capture one display and apply normalized input while inside ``with``.

    The primary display is used, or the first when it cannot be identified.
    Calls are serialized by the host. JPEG resizing never changes the
    coordinate space used for input.
    """

    MAX_EVENTS = 128
    MAX_SCROLL = 100
    MAX_HELD_KEYS = 64
    JPEG_QUALITY = 70
    MAX_WIDTH = 1920
    MAX_CAPTURE_SIDE = 3840
    MAX_CAPTURE_PIXELS = 8_294_400
    # Start with a small first frame. The next request arrives only after the
    # viewer has received and decoded the previous one (including on v1 clients).
    _FRAME_PROFILES = ((800, 42), (1280, 55), (1920, 70))
    # These valid pynput names are absent from some platforms' Key enums.
    _OPTIONAL_KEYS = {"insert", "menu", "num_lock", "pause", "print_screen", "scroll_lock"}
    _FIELDS = {
        "move": {"type", "x", "y"},
        "button": {"type", "button", "down", "x", "y"},
        "scroll": {"type", "dx", "dy", "x", "y"},
        "key": {"type", "key", "down"},
        "release": {"type"},
    }

    _DXGI_RETRY_COOLDOWN = 5.0
    _DXGI_INITIAL_TIMEOUT_MS = 80
    _DXGI_FIRST_FRAME_TIMEOUT = 1.5
    _DXGI_REBUILD_WINDOW = 2.0
    _DXGI_MAX_REBUILDS_IN_WINDOW = 3

    def __init__(self):
        self._open = False
        self._capture = None
        self._dxgi = None
        self._mss_factory = None
        self._backend_preference = "auto"
        self._capture_backend_name = "mss"
        self._dxgi_disabled = False
        self._dxgi_retry_after = None
        self._dxgi_opened_at = None
        self._dxgi_rebuilds = deque()
        self._image = None
        self._monitor = None
        self._mouse = None
        self._keyboard = None
        self._button_names = {}
        self._key_names = {}
        self._held_buttons = {}
        self._held_keys = {}
        self._video_reformatter = None
        self._video_frame = None
        self._image_raw = None  # (width, height, pixel_format, bytearray) for PyAV-free capture_image
        self._has_dxgi_raw = False
        self._cached_yuv_frame = None
        self._cached_yuv_size = None
        self._owner_thread = None
        self.reset_stream()

    @property
    def capture_backend(self):
        return self._capture_backend_name

    def _create_dxgi(self):
        return DXGICapture()

    @staticmethod
    def _monitor_geometry(monitor):
        geometry = {
            name: int(monitor[name])
            for name in ("left", "top", "width", "height")
        }
        if geometry["width"] < 1 or geometry["height"] < 1:
            raise RuntimeError("The selected display has no usable area")
        return geometry

    def _invalidate_video_cache(self):
        self._has_dxgi_raw = False
        self._cached_yuv_frame = None
        self._cached_yuv_size = None
        self._image_raw = None

    def _close_dxgi(self):
        dxgi = self._dxgi
        self._dxgi = None
        if dxgi is not None:
            try:
                dxgi.close()
            except Exception:
                pass

    def _close_mss(self):
        capture = self._capture
        self._capture = None
        if capture is not None:
            try:
                capture.close()
            except Exception:
                pass

    def _ensure_mss(self, *, refresh_monitor=False, recreate=False):
        if recreate and self._mss_factory is not None:
            self._close_mss()
        if self._capture is None:
            factory = self._mss_factory
            if factory is None:
                from mss import MSS
                factory = MSS
                self._mss_factory = factory
            self._capture = factory()
            refresh_monitor = True
        if refresh_monitor:
            monitor = getattr(self._capture, "primary_monitor", None)
            if monitor is not None:
                self._monitor = self._monitor_geometry(monitor)
        return self._capture

    def reset_stream(self, *, minimum_width=800):
        self._minimum_level = next((i for i, (width, _) in enumerate(self._FRAME_PROFILES)
                                    if width >= minimum_width), len(self._FRAME_PROFILES) - 1)
        self._frame_level = self._minimum_level
        self._fast_frames = 0
        self._last_frame_start = None
        self._measure_previous_frame = True

    def frame_transmitted(self, changed):
        # A tiny unchanged reply measures RTT, not full-image bandwidth.
        self._measure_previous_frame = changed

    def _frame_profile(self):
        now = time.monotonic()
        if self._last_frame_start is not None and self._measure_previous_frame:
            interval = now - self._last_frame_start
            if interval >= 0.65:
                self._frame_level = max(self._minimum_level, self._frame_level - 1)
                self._fast_frames = 0
            elif interval <= 0.30:
                self._fast_frames += 1
                if self._fast_frames >= 8:
                    self._frame_level = min(len(self._FRAME_PROFILES) - 1, self._frame_level + 1)
                    self._fast_frames = 0
            else:
                self._fast_frames = 0
        self._last_frame_start = now
        self._measure_previous_frame = True
        width, quality = self._FRAME_PROFILES[self._frame_level]
        return min(self.MAX_WIDTH, width), min(self.JPEG_QUALITY, quality)

    @staticmethod
    def _platform_hint():
        if sys.platform == "darwin":
            application = "RemoteDesktop 应用" if getattr(sys, "frozen", False) else "运行此主机的终端或 Python"
            return (
                f"请在「系统设置 → 隐私与安全性」中，为{application}"
                "开启「屏幕录制」（部分版本为「屏幕与系统音频录制」）和「辅助功能」权限，"
                "然后退出并重新打开该应用。"
            )
        if sys.platform.startswith("linux"):
            return "请在已登录的 X11 桌面会话中启动主机，并确保 DISPLAY 环境变量正确。"
        return "请在已登录的 Windows 桌面会话中启动主机。"

    @classmethod
    def _preflight(cls):
        if sys.platform.startswith("linux"):
            if (
                os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
                or os.environ.get("WAYLAND_DISPLAY")
            ):
                raise RuntimeError("暂不支持 Wayland，请先登录 X11 桌面会话。")
            if not os.environ.get("DISPLAY"):
                raise RuntimeError(cls._platform_hint())
            for name in (
                "PYNPUT_BACKEND", "PYNPUT_BACKEND_MOUSE", "PYNPUT_BACKEND_KEYBOARD"
            ):
                if os.environ.get(name) not in (None, "", "xorg"):
                    raise RuntimeError("Linux 输入需要 pynput 的 xorg 后端，请移除其他后端设置。")
        elif sys.platform == "darwin":
            try:
                import HIServices
                import Quartz
            except ImportError as error:
                raise RuntimeError(
                    "请安装 pynput 及其 macOS PyObjC 依赖。"
                ) from error
            screen_check = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
            missing = []
            if screen_check is not None and not screen_check():
                missing.append("屏幕录制")
            if not HIServices.AXIsProcessTrusted():
                missing.append("辅助功能")
            if missing:
                raise RuntimeError(
                    "缺少 macOS 权限：" + "、".join(missing) + "。"
                    + cls._platform_hint()
                )
        elif sys.platform != "win32":
            raise RuntimeError("被控端支持 Windows、macOS 和 Linux X11。")

    def __enter__(self):
        if self._open or self._capture is not None or self._dxgi is not None:
            raise RuntimeError("Desktop is already open")
        self._preflight()
        try:
            from mss import MSS
            from PIL import Image
        except ImportError as error:
            raise RuntimeError("Install mss>=10.2,<11, Pillow and pynput.") from error
        capture = None
        dxgi_capture = None
        try:
            self._owner_thread = threading.get_ident()
            self._backend_preference = capture_backend_preference()
            self._mss_factory = MSS
            self._dxgi_disabled = sys.platform != "win32" or self._backend_preference == "mss"
            self._dxgi_retry_after = None
            self._dxgi_opened_at = None
            self._dxgi_rebuilds.clear()
            self._invalidate_video_cache()

            if sys.platform == "win32":
                # Establish Windows Per-Monitor DPI awareness before opening
                # DXGI, MSS, or pynput so capture and pointer coordinates agree.
                enable_windows_dpi_awareness()

            if sys.platform == "win32" and self._backend_preference != "mss":
                try:
                    dxgi_capture = self._create_dxgi()
                    geometry = self._monitor_geometry(dxgi_capture.monitor)
                except Exception as dxgi_error:
                    if dxgi_capture is not None:
                        try:
                            dxgi_capture.close()
                        except Exception:
                            pass
                        dxgi_capture = None
                    if self._backend_preference == "dxgi":
                        raise
                    self._dxgi_disabled = True
                    print(f"DXGI 桌面复制不可用（{dxgi_error}），已自动回退到 MSS。", flush=True)
                else:
                    self._dxgi = dxgi_capture
                    self._dxgi_opened_at = time.monotonic()
                    self._capture_backend_name = "dxgi"
                    print(
                        f"采集后端：Windows DXGI 桌面复制（{geometry['width']}×{geometry['height']}）。",
                        flush=True,
                    )

            if self._dxgi is None:
                # MSS also establishes Windows DPI awareness before input controllers
                # are created, so capture and pointer coordinates agree there.
                capture = MSS()
                geometry = self._monitor_geometry(capture.primary_monitor)
                # Fail during startup if screen capture is unavailable. This
                # preflight never presses a key or moves the user's pointer.
                capture.grab(geometry)
                self._capture = capture
                self._capture_backend_name = "mss"
                if sys.platform == "win32" and self._backend_preference == "mss":
                    print("采集后端：MSS（已通过环境变量禁用 DXGI）。", flush=True)

            from pynput import keyboard, mouse

            self._mouse = mouse.Controller()
            controller = keyboard.Controller()
            self._keyboard = (
                _MacKeyboard(controller, keyboard.Key) if sys.platform == "darwin" else controller
            )
            self._button_names = {
                name: getattr(mouse.Button, name)
                for name in ("left", "right", "middle")
            }
            self._key_names = dict(keyboard.Key.__members__)
            self._image = Image
            self._monitor = geometry
            self._open = True
            return self
        except BaseException as error:
            if dxgi_capture is not None:
                try:
                    dxgi_capture.close()
                except Exception:
                    pass
            if capture is not None:
                try:
                    capture.close()
                except Exception:
                    pass
            self._open = False
            self._dxgi = self._capture = self._mss_factory = None
            self._mouse = self._keyboard = None
            self._dxgi_opened_at = None
            self._owner_thread = None
            if not isinstance(error, Exception):
                raise
            raise RuntimeError(
                "无法打开桌面：" + str(error) + "。" + self._platform_hint()
            ) from error

    def __exit__(self, exc_type, exc, traceback):
        errors = self._release_all()
        try:
            if self._dxgi is not None:
                self._dxgi.close()
        except Exception as error:
            errors.append(error)
        try:
            if self._capture is not None:
                self._capture.close()
        except Exception as error:
            errors.append(error)
        finally:
            self._open = False
            self._dxgi = self._capture = self._mss_factory = self._monitor = self._image = None
            self._mouse = self._keyboard = None
            self._video_reformatter = self._video_frame = None
            self._invalidate_video_cache()
            self._dxgi_retry_after = None
            self._dxgi_opened_at = None
            self._dxgi_rebuilds.clear()
            self._owner_thread = None
            self._held_buttons.clear()
            self._held_keys.clear()
        if errors:
            message = "Desktop cleanup failed; some input releases may not have reached the OS"
            if exc_type is None:
                raise RuntimeError(message) from errors[0]
            logging.getLogger(__name__).warning("%s: %s", message, errors[0])

    def _require_open(self):
        # Use session lifetime (_open) so control-thread input stays alive while
        # DXGI closes and rebuilds on the capture thread; also allow unit tests
        # that inject _capture or _dxgi directly without __enter__.
        if not self._open and self._capture is None and self._dxgi is None:
            raise RuntimeError("Use Desktop inside a with block")

    def _require_capture_thread(self):
        self._require_open()
        if self._owner_thread is not None and threading.get_ident() != self._owner_thread:
            raise RuntimeError("Desktop capture must stay on its owning thread")

    @property
    def has_held_input(self):
        return bool(self._held_keys or self._held_buttons)

    def _validate_max_width(self, max_width):
        self._require_capture_thread()
        if type(max_width) is not int or not 1 <= max_width <= self.MAX_CAPTURE_SIDE:
            raise ValueError("Capture width must be an integer from 1 to 3840")

    def _target_size(self, width, height, max_width):
        scale = min(1, max_width / width, self.MAX_CAPTURE_SIDE / height,
                    math.sqrt(self.MAX_CAPTURE_PIXELS / (width * height)))
        return (max(1, int(width * scale)), max(1, int(height * scale)))

    def _grab_mss(self, max_width):
        self._validate_max_width(max_width)
        capture = self._ensure_mss(refresh_monitor=False)
        t0 = time.monotonic()
        try:
            shot = capture.grab(self._monitor)
        except Exception as first_error:
            # MSS 10.2 caches monitors per instance; rebuild MSS to observe a
            # display mode change when a factory is available.
            try:
                if self._mss_factory is not None:
                    capture = self._ensure_mss(refresh_monitor=True, recreate=True)
                else:
                    monitor = getattr(capture, "primary_monitor", None)
                    if monitor is None:
                        raise first_error
                    self._monitor = self._monitor_geometry(monitor)
                shot = capture.grab(self._monitor)
            except Exception as retry_error:
                raise RuntimeError("无法截取桌面。" + self._platform_hint()) from retry_error
        grab_s = max(0.0, time.monotonic() - t0)
        width, height = shot.size
        return shot, self._target_size(width, height, max_width), grab_s

    def _grab(self, max_width):
        shot, size, _ = self._grab_mss(max_width)
        return shot, size

    def _ensure_raw_video_frame(self, width, height, pixel_format):
        import av

        frame = self._video_frame
        if (frame is None or frame.width != width or frame.height != height
                or frame.format.name != pixel_format):
            frame = av.VideoFrame(width, height, pixel_format)
            self._video_frame = frame
        return frame

    def _reformat_raw_to_yuv(self, size):
        from av.video.reformatter import VideoReformatter

        if self._video_reformatter is None:
            self._video_reformatter = VideoReformatter()
        yuv = self._video_reformatter.reformat(
            self._video_frame, width=size[0], height=size[1], format="yuv444p", interpolation="BILINEAR",
        )
        self._cached_yuv_frame = yuv
        self._cached_yuv_size = size
        return yuv

    def _copy_dxgi_pixels(self, p_data, row_pitch, width, height, pixel_format):
        frame = self._ensure_raw_video_frame(width, height, pixel_format)
        plane = frame.planes[0]
        stride = width * 4
        dst_ptr = plane.buffer_ptr
        dst_pitch = plane.line_size
        if row_pitch == dst_pitch:
            ctypes.memmove(dst_ptr, p_data, (height - 1) * dst_pitch + stride)
        else:
            for row in range(height):
                ctypes.memmove(dst_ptr + row * dst_pitch, p_data + row * row_pitch, stride)
        self._has_dxgi_raw = True

    def _copy_shot_to_raw_frame(self, shot):
        width, height = shot.size
        frame = self._ensure_raw_video_frame(width, height, "bgr0")
        plane = frame.planes[0]
        stride = width * 4
        if plane.line_size == stride:
            plane.update(shot.raw)
        else:
            # FFmpeg aligns rows, including on odd-width monitors.
            source, target = memoryview(shot.raw), memoryview(plane)
            for row in range(height):
                offset = row * plane.line_size
                target[offset:offset + stride] = source[row * stride:(row + 1) * stride]
        self._has_dxgi_raw = True

    def _copy_dxgi_to_image_buf(self, p_data, row_pitch, width, height, pixel_format):
        stride = width * 4
        size = stride * height
        cached = self._image_raw
        if cached is not None and cached[:3] == (width, height, pixel_format) and len(cached[3]) == size:
            buf = cached[3]
        else:
            buf = bytearray(size)
            self._image_raw = (width, height, pixel_format, buf)
        dst = (ctypes.c_char * size).from_buffer(buf)
        dst_ptr = ctypes.addressof(dst)
        if row_pitch == stride:
            ctypes.memmove(dst_ptr, p_data, size)
        else:
            for row in range(height):
                ctypes.memmove(dst_ptr + row * stride, p_data + row * row_pitch, stride)

    def _fallback_to_mss(self, error, *, permanent=False, reason=None):
        self._invalidate_video_cache()
        self._close_dxgi()
        self._dxgi_opened_at = None
        if self._backend_preference == "dxgi":
            raise RuntimeError(f"无法截取桌面（DXGI）：{error}。" + self._platform_hint()) from error
        if permanent:
            self._dxgi_disabled = True
            self._dxgi_retry_after = None
            message = reason or f"DXGI 桌面复制不再兼容当前显示模式（{error}），已自动回退到 MSS。"
        else:
            self._dxgi_retry_after = time.monotonic() + self._DXGI_RETRY_COOLDOWN
            message = reason or f"DXGI 桌面复制暂时不可用（{error}），已自动回退到 MSS。"
        # Recreate MSS so MSS 10.2 refreshes cached monitor geometry after mode changes.
        self._ensure_mss(refresh_monitor=True, recreate=True)
        self._capture_backend_name = "mss"
        print(message, flush=True)
        return False

    def _recover_or_fallback_dxgi(self, error):
        self._invalidate_video_cache()
        self._close_dxgi()
        self._dxgi_opened_at = None
        if isinstance(error, DXGIAccessLostError):
            now = time.monotonic()
            while self._dxgi_rebuilds and now - self._dxgi_rebuilds[0] > self._DXGI_REBUILD_WINDOW:
                self._dxgi_rebuilds.popleft()
            if len(self._dxgi_rebuilds) >= self._DXGI_MAX_REBUILDS_IN_WINDOW:
                return self._fallback_to_mss(
                    error,
                    permanent=False,
                    reason=f"DXGI 桌面复制短时间内连续重建过多（{error}），已自动回退到 MSS。",
                )
            self._dxgi_rebuilds.append(now)
            last_error = error
            for attempt in range(2):
                if attempt > 0:
                    time.sleep(0.05)
                rebuilt = None
                try:
                    rebuilt = self._create_dxgi()
                    geometry = self._monitor_geometry(rebuilt.monitor)
                except DXGIAccessLostError as retry_error:
                    if rebuilt is not None:
                        rebuilt.close()
                    last_error = retry_error
                    continue
                except Exception as retry_error:
                    if rebuilt is not None:
                        rebuilt.close()
                    last_error = retry_error
                    break
                else:
                    self._dxgi = rebuilt
                    self._dxgi_opened_at = time.monotonic()
                    self._monitor = geometry
                    self._capture_backend_name = "dxgi"
                    self._dxgi_retry_after = None
                    print(
                        f"采集后端：显示模式已变更，已重建 DXGI 桌面复制（{geometry['width']}×{geometry['height']}）。",
                        flush=True,
                    )
                    return True
            error = last_error

        return self._fallback_to_mss(error, permanent=isinstance(error, DXGIUnsupportedError))

    def _maybe_restore_dxgi(self):
        if (self._dxgi is not None or self._dxgi_disabled
                or self._dxgi_retry_after is None or time.monotonic() < self._dxgi_retry_after):
            return
        rebuilt = None
        try:
            rebuilt = self._create_dxgi()
            geometry = self._monitor_geometry(rebuilt.monitor)
        except DXGIUnsupportedError:
            if rebuilt is not None:
                rebuilt.close()
            self._dxgi_disabled = True
            self._dxgi_retry_after = None
        except Exception:
            if rebuilt is not None:
                rebuilt.close()
            self._dxgi_retry_after = time.monotonic() + self._DXGI_RETRY_COOLDOWN
        else:
            self._dxgi = rebuilt
            self._dxgi_opened_at = time.monotonic()
            self._monitor = geometry
            self._capture_backend_name = "dxgi"
            self._dxgi_retry_after = None
            self._invalidate_video_cache()
            print(
                f"采集后端：已恢复 Windows DXGI 桌面复制（{geometry['width']}×{geometry['height']}）。",
                flush=True,
            )

    def _capture_video_mss(self, max_width, *, backend_label="mss", tracks_freshness=False, wait_s=0.0, seed=False):
        shot, size, grab_s = self._grab_mss(max_width)
        t0 = time.monotonic()
        self._copy_shot_to_raw_frame(shot)
        yuv = self._reformat_raw_to_yuv(size)
        convert_s = max(0.0, time.monotonic() - t0)
        return CapturedVideoFrame(
            frame=yuv,
            width=size[0],
            height=size[1],
            fresh=True,
            backend=backend_label,
            tracks_freshness=tracks_freshness,
            wait_s=wait_s,
            grab_s=grab_s,
            convert_s=convert_s,
            seed=seed,
        )

    def _dxgi_first_frame_timed_out(self):
        if self._dxgi_opened_at is None:
            self._dxgi_opened_at = time.monotonic()
            return False
        return (time.monotonic() - self._dxgi_opened_at) >= self._DXGI_FIRST_FRAME_TIMEOUT

    def capture_video(self, max_width, *, timeout_ms=16, allow_repeat=True):
        """Capture one scaled 4:4:4 video frame with split capture/convert timing.

        On DXGI, returns ``None`` when the desktop did not change within
        ``timeout_ms`` and ``allow_repeat`` is False; returns a cached heartbeat
        frame with ``fresh=False`` when ``allow_repeat`` is True.
        """
        self._validate_max_width(max_width)
        self._maybe_restore_dxgi()

        if self._dxgi is not None:
            effective_timeout = timeout_ms
            if not self._has_dxgi_raw:
                effective_timeout = max(timeout_ms, self._DXGI_INITIAL_TIMEOUT_MS)
            result = None
            for attempt in range(2):
                try:
                    result = self._dxgi.acquire_into(self._copy_dxgi_pixels, timeout_ms=effective_timeout)
                except DXGIError as error:
                    if attempt == 0 and self._recover_or_fallback_dxgi(error):
                        effective_timeout = max(timeout_ms, self._DXGI_INITIAL_TIMEOUT_MS)
                        continue
                    if attempt > 0:
                        self._fallback_to_mss(
                            error,
                            permanent=isinstance(error, DXGIUnsupportedError),
                            reason=f"DXGI 桌面复制连续失败（{error}），已自动回退到 MSS。",
                        )
                    return self._capture_video_mss(max_width)
                break

            if result.monitor is not None:
                self._monitor = dict(result.monitor)

            if result.fresh:
                size = self._target_size(result.width, result.height, max_width)
                t0 = time.monotonic()
                yuv = self._reformat_raw_to_yuv(size)
                reformat_s = max(0.0, time.monotonic() - t0)
                return CapturedVideoFrame(
                    frame=yuv,
                    width=size[0],
                    height=size[1],
                    fresh=True,
                    backend="dxgi",
                    tracks_freshness=True,
                    wait_s=result.wait_s,
                    grab_s=result.grab_s,
                    convert_s=result.copy_s + reformat_s,
                )

            # Desktop was static during timeout_ms.
            if not allow_repeat:
                if not self._has_dxgi_raw and self._backend_preference == "dxgi" and self._dxgi_first_frame_timed_out():
                    raise RuntimeError(
                        "无法截取桌面（纯 DXGI 模式下静止桌面等待首帧超时，可移动画面或改用 auto/mss 后端）。"
                    )
                return None

            if self._has_dxgi_raw and self._video_frame is not None:
                size = self._target_size(self._video_frame.width, self._video_frame.height, max_width)
                if self._cached_yuv_frame is not None and self._cached_yuv_size == size:
                    return CapturedVideoFrame(
                        frame=self._cached_yuv_frame,
                        width=size[0],
                        height=size[1],
                        fresh=False,
                        backend="dxgi",
                        tracks_freshness=True,
                        wait_s=result.wait_s,
                        grab_s=0.0,
                        convert_s=0.0,
                    )
                t0 = time.monotonic()
                yuv = self._reformat_raw_to_yuv(size)
                convert_s = max(0.0, time.monotonic() - t0)
                return CapturedVideoFrame(
                    frame=yuv,
                    width=size[0],
                    height=size[1],
                    fresh=False,
                    backend="dxgi",
                    tracks_freshness=True,
                    wait_s=result.wait_s,
                    grab_s=0.0,
                    convert_s=convert_s,
                )

            # First frame on an already-static desktop: in auto mode, seed once
            # via MSS (explicitly marked seed=True) so we never send a black frame
            # while keeping DXGI active for updates. In forced dxgi mode, fail
            # cleanly once the first-frame deadline elapses instead of silently
            # switching to MSS or waiting forever.
            if self._backend_preference != "dxgi":
                return self._capture_video_mss(
                    max_width, backend_label="dxgi", tracks_freshness=True, wait_s=result.wait_s, seed=True
                )
            if self._dxgi_first_frame_timed_out():
                raise RuntimeError(
                    "无法截取桌面（纯 DXGI 模式下静止桌面等待首帧超时，可移动画面或改用 auto/mss 后端）。"
                )
            return None

        return self._capture_video_mss(max_width)

    def capture_video_frame(self, max_width):
        """Convert captured pixels directly into the encoder's scaled 4:4:4 format."""
        while True:
            captured = self.capture_video(max_width, timeout_ms=self._DXGI_INITIAL_TIMEOUT_MS, allow_repeat=True)
            if captured is not None:
                return captured.frame

    def _image_from_raw(self, raw_tuple, max_width):
        width, height, pixel_format, buf = raw_tuple
        size = self._target_size(width, height, max_width)
        image_mod = self._image
        if image_mod is None:
            from PIL import Image as image_mod
        decoder_mode = "BGRX" if pixel_format == "bgr0" else "RGBX"
        image = None
        try:
            image = image_mod.frombytes("RGB", (width, height), bytes(buf), "raw", decoder_mode)
            if image.size != size:
                image.thumbnail(size, image_mod.Resampling.BILINEAR)
            return image
        except Exception as error:
            if image is not None:
                image.close()
            raise RuntimeError("无法截取桌面。" + self._platform_hint()) from error

    def capture_image(self, max_width=1920):
        """Return an owned RGB image without importing PyAV; never changes input coordinates."""
        self._validate_max_width(max_width)
        self._maybe_restore_dxgi()
        if self._dxgi is not None:
            while True:
                effective_timeout = self._DXGI_INITIAL_TIMEOUT_MS
                result = None
                for attempt in range(2):
                    try:
                        result = self._dxgi.acquire_into(self._copy_dxgi_to_image_buf, timeout_ms=effective_timeout)
                    except DXGIError as error:
                        if attempt == 0 and self._recover_or_fallback_dxgi(error):
                            continue
                        if attempt > 0:
                            self._fallback_to_mss(
                                error,
                                permanent=isinstance(error, DXGIUnsupportedError),
                                reason=f"DXGI 桌面复制连续失败（{error}），已自动回退到 MSS。",
                            )
                        result = None
                        break
                    break
                if self._dxgi is None:
                    break
                if result is not None and result.monitor is not None:
                    self._monitor = dict(result.monitor)
                if self._image_raw is not None:
                    return self._image_from_raw(self._image_raw, max_width)
                if self._backend_preference != "dxgi":
                    # Static initial desktop in auto mode: seed from MSS while keeping DXGI active.
                    shot, size = self._grab(max_width)
                    self._image_raw = (shot.size[0], shot.size[1], "bgr0", bytearray(shot.bgra))
                    image = None
                    try:
                        image_mod = self._image
                        if image_mod is None:
                            from PIL import Image as image_mod
                        image = image_mod.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                        if image.size != size:
                            image.thumbnail(size, image_mod.Resampling.BILINEAR)
                        return image
                    except Exception as error:
                        if image is not None:
                            image.close()
                        raise RuntimeError("无法截取桌面。" + self._platform_hint()) from error
                if self._dxgi_first_frame_timed_out():
                    raise RuntimeError(
                        "无法截取桌面（纯 DXGI 模式下静止桌面等待首帧超时，可移动画面或改用 auto/mss 后端）。"
                    )
        shot, size = self._grab(max_width)
        image = None
        try:
            image_mod = self._image
            if image_mod is None:
                from PIL import Image as image_mod
            image = image_mod.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            if image.size != size:
                image.thumbnail(size, image_mod.Resampling.BILINEAR)
            return image
        except Exception as error:
            if image is not None:
                image.close()
            raise RuntimeError("无法截取桌面。" + self._platform_hint()) from error

    def frame(self) -> bytes:
        """Legacy JPEG with its existing adaptive width and quality profiles."""
        self._require_open()
        max_width, quality = self._frame_profile()
        try:
            with self.capture_image(max_width=max_width) as image:
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=quality)
                return output.getvalue()
        except Exception as error:
            raise RuntimeError(
                "无法截取桌面。" + self._platform_hint()
            ) from error

    def _point(self, event):
        values = []
        for name in ("x", "y"):
            value = event[name]
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ValueError("x and y must be finite numbers from 0 to 1")
            values.append(value)
        monitor = self._monitor
        return (
            monitor["left"] + round(values[0] * (monitor["width"] - 1)),
            monitor["top"] + round(values[1] * (monitor["height"] - 1)),
        )

    def _decode(self, events):
        if type(events) is not list or len(events) > self.MAX_EVENTS:
            raise ValueError("events must be a list of at most 128 events")
        decoded = []
        held_keys = set(self._held_keys)
        for event in events:
            if type(event) is not dict:
                raise ValueError("Each event must be an object")
            kind = event.get("type")
            if not isinstance(kind, str) or kind not in self._FIELDS:
                raise ValueError("Unsupported input event type")
            if set(event) != self._FIELDS[kind]:
                raise ValueError("Unexpected or missing fields in " + kind + " event")
            if kind == "release":
                decoded.append((kind,))
                held_keys.clear()
            elif kind == "move":
                decoded.append((kind, self._point(event)))
            elif kind == "scroll":
                for name in ("dx", "dy"):
                    if type(event[name]) is not int or abs(event[name]) > self.MAX_SCROLL:
                        raise ValueError("Scroll dx and dy must be integers from -100 to 100")
                decoded.append((kind, self._point(event), event["dx"], event["dy"]))
            else:
                if type(event["down"]) is not bool:
                    raise ValueError("down must be a boolean")
                if kind == "button":
                    name = event["button"]
                    if not isinstance(name, str) or name not in self._button_names:
                        raise ValueError("button must be left, right or middle")
                    decoded.append((kind, self._point(event), self._button_names[name], event["down"]))
                else:
                    name = event["key"]
                    if not isinstance(name, str) or not 1 <= len(name) <= 32:
                        raise ValueError("key must be a pynput key name or one printable character")
                    key = self._key_names.get(name)
                    if key is None:
                        if name in self._OPTIONAL_KEYS:
                            continue
                        if len(name) != 1 or not name.isprintable():
                            raise ValueError("Unknown or non-printable key")
                        key = name
                    if event["down"]:
                        held_keys.add(key)
                    else:
                        held_keys.discard(key)
                    if len(held_keys) > self.MAX_HELD_KEYS:
                        raise ValueError("At most 64 keys may be held simultaneously")
                    decoded.append((kind, key, event["down"]))
        return decoded

    def _release_all(self):
        errors = []
        for held, controller in (
            (self._held_buttons, self._mouse), (self._held_keys, self._keyboard)
        ):
            for value in reversed(tuple(held)):
                try:
                    controller.release(value)
                except Exception as error:
                    errors.append(error)
                else:
                    held.pop(value, None)
        return errors

    def apply(self, events: list[dict]) -> None:
        """Validate the entire batch before injecting it; release on OS errors.

        Positive scroll dy follows pynput's convention (up). Unmatched releases
        are ignored, so they cannot release a key held only by the local user.
        """
        self._require_open()
        decoded = self._decode(events)
        try:
            for event in decoded:
                kind = event[0]
                if kind == "release":
                    errors = self._release_all()
                    if errors:
                        raise RuntimeError("Could not release all held inputs") from errors[0]
                elif kind == "move":
                    self._mouse.position = event[1]
                elif kind == "scroll":
                    self._mouse.position = event[1]
                    self._mouse.scroll(event[2], event[3])
                else:
                    if kind == "button":
                        self._mouse.position = event[1]
                        value, down = event[2:]
                        controller, held = self._mouse, self._held_buttons
                    else:
                        value, down = event[1:]
                        controller, held = self._keyboard, self._held_keys
                    if down:
                        # Track before posting: an OS call could post input
                        # successfully and then fail while returning.
                        held[value] = None
                        controller.press(value)
                    elif value in held:
                        controller.release(value)
                        held.pop(value, None)
        except Exception as error:
            self._release_all()
            raise RuntimeError(
                "无法传递键鼠输入。" + self._platform_hint()
            ) from error
