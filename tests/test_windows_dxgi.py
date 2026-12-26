"""Mocked Windows DXGI Desktop Duplication, fallback, ABI, and lifecycle tests.

These tests verify Windows x64 ctypes layouts, COM reference balance, primary
monitor/DPI/coordinate handling, static screen heartbeats, mode switches, and
MSS fallback on any OS. They do not substitute for live Windows hardware testing.
"""

from __future__ import annotations

import ctypes
import io
import os
import sys
import threading
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from mss.screenshot import ScreenShot
from PIL import Image, ImageChops

from remotedesk.host import desktop as desktop_mod
from remotedesk.host import dxgi


class FakeDXGIBackend:
    """In-memory COM/DXGI backend tracking every live pointer and call order."""

    def __init__(self, *, adapters=None, frames=None, support_output5=True,
                 dupl_rotation=dxgi.DXGI_MODE_ROTATION_IDENTITY,
                 dupl_format=dxgi.DXGI_FORMAT_B8G8R8A8_UNORM,
                 dupl_size=None,
                 duplicate_hr=dxgi.S_OK,
                 duplicate1_hr=dxgi.S_OK,
                 fail_create_device_hr=dxgi.S_OK):
        self._next_handle = 100
        self.live_refs = {}  # handle -> kind
        self.calls = []
        self.support_output5 = support_output5
        self.dupl_rotation = dupl_rotation
        self.dupl_format = dupl_format
        self.dupl_size = dupl_size
        self.duplicate_hr = duplicate_hr
        self.duplicate1_hr = duplicate1_hr
        self.fail_create_device_hr = fail_create_device_hr
        self.adapters = adapters if adapters is not None else [
            [
                {
                    "rect": (0, 0, 64, 36),
                    "attached": 1,
                    "rotation": dxgi.DXGI_MODE_ROTATION_IDENTITY,
                    "monitor": 0x1001,
                    "primary": True,
                }
            ]
        ]
        self.frames = list(frames or [])
        self._handles = {}
        self.staging_buffers = {}
        self.acquired_active = False
        self.mapped_active = False
        self.chosen_device_adapter = None

    def _alloc(self, kind, meta=None):
        handle = self._next_handle
        self._next_handle += 1
        self.live_refs[handle] = kind
        self._handles[handle] = (kind, meta)
        return handle

    def release(self, ptr):
        if not ptr:
            return
        if ptr not in self.live_refs:
            raise AssertionError(f"Double-release or unknown COM handle: {ptr}")
        kind = self.live_refs.pop(ptr)
        self.calls.append(("release", kind))

    def create_dxgi_factory1(self):
        self.calls.append(("create_dxgi_factory1",))
        return dxgi.S_OK, self._alloc("factory")

    def enum_adapters1(self, factory_ptr, index):
        assert factory_ptr in self.live_refs
        if index >= len(self.adapters):
            return dxgi.DXGI_ERROR_NOT_FOUND, 0
        return dxgi.S_OK, self._alloc("adapter", index)

    def enum_outputs(self, adapter_ptr, index):
        kind, adapter_idx = self._handles[adapter_ptr]
        assert kind == "adapter" and adapter_ptr in self.live_refs
        outputs = self.adapters[adapter_idx]
        if index >= len(outputs):
            return dxgi.DXGI_ERROR_NOT_FOUND, 0
        return dxgi.S_OK, self._alloc("output", outputs[index])

    def output_get_desc(self, output_ptr):
        _, meta = self._handles[output_ptr]
        desc = dxgi.DXGI_OUTPUT_DESC()
        left, top, right, bottom = meta["rect"]
        desc.DesktopCoordinates.left = left
        desc.DesktopCoordinates.top = top
        desc.DesktopCoordinates.right = right
        desc.DesktopCoordinates.bottom = bottom
        desc.AttachedToDesktop = meta.get("attached", 1)
        desc.Rotation = meta.get("rotation", dxgi.DXGI_MODE_ROTATION_IDENTITY)
        desc.Monitor = meta.get("monitor", 0x1001)
        return dxgi.S_OK, desc

    def is_primary_monitor(self, hmonitor):
        for outputs in self.adapters:
            for meta in outputs:
                if meta.get("monitor") == hmonitor:
                    return meta.get("primary")
        return None

    def create_d3d11_device(self, adapter_ptr):
        assert adapter_ptr in self.live_refs
        _, adapter_idx = self._handles[adapter_ptr]
        self.chosen_device_adapter = adapter_idx
        self.calls.append(("create_d3d11_device", adapter_idx))
        if self.fail_create_device_hr != dxgi.S_OK:
            return self.fail_create_device_hr, 0, 0
        return dxgi.S_OK, self._alloc("device", adapter_idx), self._alloc("context", adapter_idx)

    def query_interface(self, obj_ptr, iid):
        assert obj_ptr in self.live_refs
        kind, meta = self._handles[obj_ptr]
        if bytes(iid) == bytes(dxgi.IID_IDXGIOutput5):
            if not self.support_output5:
                return dxgi.E_NOTIMPL, 0
            return dxgi.S_OK, self._alloc("output5", meta)
        if bytes(iid) == bytes(dxgi.IID_IDXGIOutput1):
            return dxgi.S_OK, self._alloc("output1", meta)
        if bytes(iid) == bytes(dxgi.IID_ID3D11Texture2D):
            assert kind == "resource"
            return dxgi.S_OK, self._alloc("desktop_tex", meta)
        return dxgi.E_NOTIMPL, 0

    def duplicate_output1(self, output5_ptr, device_ptr, formats):
        assert output5_ptr in self.live_refs and device_ptr in self.live_refs
        _, meta = self._handles[output5_ptr]
        self.calls.append(("duplicate_output1", tuple(formats)))
        if self.duplicate1_hr != dxgi.S_OK:
            return self.duplicate1_hr, 0
        return dxgi.S_OK, self._alloc("duplication", meta)

    def duplicate_output(self, output1_ptr, device_ptr):
        assert output1_ptr in self.live_refs and device_ptr in self.live_refs
        _, meta = self._handles[output1_ptr]
        self.calls.append(("duplicate_output",))
        if self.duplicate_hr != dxgi.S_OK:
            return self.duplicate_hr, 0
        return dxgi.S_OK, self._alloc("duplication", meta)

    def duplication_get_desc(self, dupl_ptr):
        _, meta = self._handles[dupl_ptr]
        desc = dxgi.DXGI_OUTDUPL_DESC()
        left, top, right, bottom = meta["rect"]
        w, h = self.dupl_size if self.dupl_size is not None else (right - left, bottom - top)
        desc.ModeDesc.Width = w
        desc.ModeDesc.Height = h
        desc.ModeDesc.Format = self.dupl_format
        desc.Rotation = self.dupl_rotation
        desc.DesktopImageInSystemMemory = 0
        return desc

    def acquire_next_frame(self, dupl_ptr, timeout_ms):
        assert dupl_ptr in self.live_refs
        assert not self.acquired_active, "AcquireNextFrame called before previous ReleaseFrame"
        self.calls.append(("acquire_next_frame", timeout_ms))
        if not self.frames:
            return dxgi.DXGI_ERROR_WAIT_TIMEOUT, dxgi.DXGI_OUTDUPL_FRAME_INFO(), 0
        entry = self.frames.pop(0)
        if callable(entry):
            entry = entry(timeout_ms)
        hr = entry.get("hr", dxgi.S_OK)
        info = dxgi.DXGI_OUTDUPL_FRAME_INFO()
        info.LastPresentTime = entry.get("present_time", 0)
        info.AccumulatedFrames = entry.get("accumulated", 1 if info.LastPresentTime else 0)
        if hr != dxgi.S_OK:
            return hr, info, 0
        self.acquired_active = True
        return dxgi.S_OK, info, self._alloc("resource", entry)

    def release_frame(self, dupl_ptr):
        assert dupl_ptr in self.live_refs
        assert self.acquired_active, "ReleaseFrame called without acquired frame"
        self.acquired_active = False
        self.calls.append(("release_frame",))
        return dxgi.S_OK

    def texture_get_desc(self, tex_ptr):
        _, entry = self._handles[tex_ptr]
        desc = dxgi.D3D11_TEXTURE2D_DESC()
        desc.Width = entry["width"]
        desc.Height = entry["height"]
        desc.Format = entry.get("format", self.dupl_format)
        return desc

    def create_staging_texture(self, device_ptr, width, height, dxgi_format):
        assert device_ptr in self.live_refs
        self.calls.append(("create_staging_texture", width, height, dxgi_format))
        handle = self._alloc("staging", (width, height, dxgi_format))
        return dxgi.S_OK, handle

    def copy_resource(self, context_ptr, dst_ptr, src_ptr):
        assert context_ptr in self.live_refs and dst_ptr in self.live_refs and src_ptr in self.live_refs
        assert self.acquired_active, "CopyResource must run before ReleaseFrame"
        _, entry = self._handles[src_ptr]
        buf = ctypes.create_string_buffer(bytes(entry["data"]), len(entry["data"]))
        self.staging_buffers[dst_ptr] = (buf, entry["row_pitch"])
        self.calls.append(("copy_resource",))

    def map_read(self, context_ptr, staging_ptr):
        assert context_ptr in self.live_refs and staging_ptr in self.live_refs
        assert not self.acquired_active, "ReleaseFrame must happen BEFORE Map to avoid blocking DWM"
        assert not self.mapped_active
        self.mapped_active = True
        self.calls.append(("map_read",))
        buf, row_pitch = self.staging_buffers[staging_ptr]
        mapped = dxgi.D3D11_MAPPED_SUBRESOURCE()
        mapped.pData = ctypes.addressof(buf)
        mapped.RowPitch = row_pitch
        mapped.DepthPitch = len(buf)
        return dxgi.S_OK, mapped

    def unmap(self, context_ptr, staging_ptr):
        assert context_ptr in self.live_refs and staging_ptr in self.live_refs
        assert self.mapped_active
        self.mapped_active = False
        self.calls.append(("unmap",))


class WindowsDXGIABITests(unittest.TestCase):
    def test_windows_x64_struct_sizes_offsets_and_vtable_slots(self):
        self.assertEqual(ctypes.sizeof(dxgi.GUID), 16)
        self.assertEqual(ctypes.sizeof(dxgi.RECT), 16)
        self.assertEqual(ctypes.sizeof(dxgi.POINT), 8)
        self.assertEqual(ctypes.sizeof(dxgi.MONITORINFOEXW), 104)
        self.assertEqual(ctypes.sizeof(dxgi.DXGI_RATIONAL), 8)
        self.assertEqual(ctypes.sizeof(dxgi.DXGI_MODE_DESC), 28)
        self.assertEqual(ctypes.sizeof(dxgi.DXGI_OUTPUT_DESC), 96)
        self.assertEqual(dxgi.DXGI_OUTPUT_DESC.DesktopCoordinates.offset, 64)
        self.assertEqual(dxgi.DXGI_OUTPUT_DESC.AttachedToDesktop.offset, 80)
        self.assertEqual(dxgi.DXGI_OUTPUT_DESC.Rotation.offset, 84)
        self.assertEqual(dxgi.DXGI_OUTPUT_DESC.Monitor.offset, 88)
        self.assertEqual(ctypes.sizeof(dxgi.DXGI_OUTDUPL_DESC), 36)
        self.assertEqual(ctypes.sizeof(dxgi.DXGI_OUTDUPL_FRAME_INFO), 48)
        self.assertEqual(dxgi.DXGI_OUTDUPL_FRAME_INFO.PointerPosition.offset, 28)
        self.assertEqual(dxgi.DXGI_OUTDUPL_FRAME_INFO.TotalMetadataBufferSize.offset, 40)
        self.assertEqual(ctypes.sizeof(dxgi.D3D11_TEXTURE2D_DESC), 44)
        self.assertEqual(ctypes.sizeof(dxgi.D3D11_MAPPED_SUBRESOURCE), 16)

        # Verified COM vtable indices from Windows SDK headers.
        self.assertEqual(dxgi.VTBL_IUNKNOWN_QUERY_INTERFACE, 0)
        self.assertEqual(dxgi.VTBL_IUNKNOWN_RELEASE, 2)
        self.assertEqual(dxgi.VTBL_DXGIFACTORY1_ENUM_ADAPTERS1, 12)
        self.assertEqual(dxgi.VTBL_DXGIADAPTER_ENUM_OUTPUTS, 7)
        self.assertEqual(dxgi.VTBL_DXGIOUTPUT_GET_DESC, 7)
        self.assertEqual(dxgi.VTBL_DXGIOUTPUT1_DUPLICATE_OUTPUT, 22)
        self.assertEqual(dxgi.VTBL_DXGIOUTPUT5_DUPLICATE_OUTPUT1, 26)
        self.assertEqual(dxgi.VTBL_DXGIOUTDUPL_GET_DESC, 7)
        self.assertEqual(dxgi.VTBL_DXGIOUTDUPL_ACQUIRE_NEXT_FRAME, 8)
        self.assertEqual(dxgi.VTBL_DXGIOUTDUPL_RELEASE_FRAME, 14)
        self.assertEqual(dxgi.VTBL_D3D11DEVICE_CREATE_TEXTURE2D, 5)
        self.assertEqual(dxgi.VTBL_D3D11TEXTURE2D_GET_DESC, 10)
        self.assertEqual(dxgi.VTBL_D3D11CONTEXT_MAP, 14)
        self.assertEqual(dxgi.VTBL_D3D11CONTEXT_UNMAP, 15)
        self.assertEqual(dxgi.VTBL_D3D11CONTEXT_COPY_RESOURCE, 47)

    def test_vtable_method_invokes_exact_slot_and_rejects_null_pointers(self):
        proto = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int32)
        seen = []

        @proto
        def slot0(this, value):
            seen.append((0, this, value))
            return value + 1

        @proto
        def slot1(this, value):
            seen.append((1, this, value))
            return value + 2

        vtbl = (ctypes.c_void_p * 3)(
            ctypes.cast(slot0, ctypes.c_void_p).value,
            ctypes.cast(slot1, ctypes.c_void_p).value,
            0,
        )
        obj = ctypes.c_void_p(ctypes.addressof(vtbl))
        obj_ptr = ctypes.addressof(obj)

        fn1 = dxgi._Win32COMBackend._vtable_method(obj_ptr, 1, proto)
        self.assertEqual(fn1(obj_ptr, 40), 42)
        self.assertEqual(seen, [(1, obj_ptr, 40)])
        with self.assertRaises(dxgi.DXGIError):
            dxgi._Win32COMBackend._vtable_method(0, 0, proto)
        with self.assertRaises(dxgi.DXGIError):
            dxgi._Win32COMBackend._vtable_method(obj_ptr, 2, proto)


class DXGICaptureTests(unittest.TestCase):
    def test_selects_primary_monitor_across_adapters_and_releases_every_com_ref(self):
        adapters = [
            [{"rect": (-1920, 0, 0, 1080), "attached": 1, "monitor": 0x1, "primary": False}],
            [
                {"rect": (1920, 0, 3840, 1200), "attached": 1, "monitor": 0x2, "primary": False},
                {"rect": (0, 0, 1920, 1200), "attached": 1, "monitor": 0x3, "primary": True},
            ],
        ]
        backend = FakeDXGIBackend(adapters=adapters)
        cap = dxgi.DXGICapture(backend=backend)
        self.assertEqual(cap.monitor, {"left": 0, "top": 0, "width": 1920, "height": 1200})
        self.assertEqual(backend.chosen_device_adapter, 1)
        cap.close()
        cap.close()  # Idempotent close.
        self.assertEqual(backend.live_refs, {}, "COM pointers leaked after close")

    def test_output5_fallback_to_output1_and_row_pitch_copy_with_early_release_frame(self):
        width, height = 321, 27
        row_pitch = 1536  # Larger than width * 4 = 1284 (256-byte GPU alignment)
        with Image.new("RGB", (width, height)) as source:
            source.paste((215, 45, 25), (0, 0, width, 9))
            source.paste((25, 200, 60), (0, 9, width, 18))
            source.paste((35, 55, 225), (0, 18, width, 27))
            raw_bgrx = source.tobytes("raw", "BGRX")
            padded = bytearray(row_pitch * height)
            stride = width * 4
            for row in range(height):
                padded[row * row_pitch:row * row_pitch + stride] = raw_bgrx[row * stride:(row + 1) * stride]

            backend = FakeDXGIBackend(
                adapters=[[{"rect": (0, 0, width, height), "attached": 1, "monitor": 0x9, "primary": True}]],
                support_output5=False,
                frames=[
                    # Pointer-only update first (LastPresentTime=0), followed by real frame.
                    {"present_time": 0, "width": width, "height": height, "data": padded, "row_pitch": row_pitch},
                    {"present_time": 123456, "width": width, "height": height, "data": padded, "row_pitch": row_pitch},
                ],
            )
            desktop = desktop_mod.Desktop()
            desktop._dxgi = dxgi.DXGICapture(backend=backend)
            desktop._monitor = desktop._dxgi.monitor
            desktop._capture_backend_name = "dxgi"
            try:
                captured = desktop.capture_video(1920, timeout_ms=50, allow_repeat=False)
                self.assertIsNotNone(captured)
                self.assertTrue(captured.fresh)
                self.assertTrue(captured.tracks_freshness)
                self.assertEqual(captured.backend, "dxgi")
                self.assertEqual(captured.frame.format.name, "yuv444p")
                with captured.frame.to_image() as out, ImageChops.difference(source, out) as diff:
                    self.assertLessEqual(max(high for _, high in diff.getextrema()), 3)
                # Verify CopyResource -> ReleaseFrame -> Map -> Unmap order on the real frame.
                names = [call[0] for call in backend.calls]
                copy_idx = names.index("copy_resource")
                release_idx = names.index("release_frame", copy_idx)
                map_idx = names.index("map_read", release_idx)
                unmap_idx = names.index("unmap", map_idx)
                self.assertLess(copy_idx, release_idx)
                self.assertLess(release_idx, map_idx)
                self.assertLess(map_idx, unmap_idx)
            finally:
                desktop._dxgi.close()
            self.assertEqual(backend.live_refs, {})

    def test_static_timeout_and_pointer_only_updates_never_claim_fresh_frames(self):
        width, height = 64, 36
        row_pitch = width * 4
        pixels = bytes([30, 80, 200, 255]) * width * height
        backend = FakeDXGIBackend(
            adapters=[[{"rect": (0, 0, width, height), "attached": 1, "monitor": 0x1, "primary": True}]],
            frames=[
                {"present_time": 100, "width": width, "height": height, "data": pixels, "row_pitch": row_pitch},
                {"hr": dxgi.DXGI_ERROR_WAIT_TIMEOUT},
                {"hr": dxgi.DXGI_ERROR_WAIT_TIMEOUT},
                {"present_time": 0, "width": width, "height": height, "data": pixels, "row_pitch": row_pitch},
            ],
        )
        desktop = desktop_mod.Desktop()
        desktop._dxgi = dxgi.DXGICapture(backend=backend)
        desktop._monitor = desktop._dxgi.monitor
        desktop._capture_backend_name = "dxgi"
        try:
            first = desktop.capture_video(1920, timeout_ms=10, allow_repeat=True)
            self.assertTrue(first.fresh)

            # Static timeout with allow_repeat=False returns None (no fake frame).
            idle = desktop.capture_video(1920, timeout_ms=0, allow_repeat=False)
            self.assertIsNone(idle)

            # Heartbeat with allow_repeat=True reuses cached YUV frame and marks fresh=False.
            hb = desktop.capture_video(1920, timeout_ms=0, allow_repeat=True)
            self.assertIsNotNone(hb)
            self.assertFalse(hb.fresh)
            self.assertEqual(hb.grab_s, 0.0)
            self.assertEqual(hb.convert_s, 0.0)
            self.assertEqual((hb.width, hb.height), (64, 36))

            # Resolution change while static reformats from cached raw frame cleanly.
            scaled_hb = desktop.capture_video(32, timeout_ms=0, allow_repeat=True)
            self.assertIsNotNone(scaled_hb)
            self.assertFalse(scaled_hb.fresh)
            self.assertEqual((scaled_hb.width, scaled_hb.height), (32, 18))
        finally:
            desktop._dxgi.close()
        self.assertEqual(backend.live_refs, {})

    def test_initial_static_desktop_seeds_once_via_mss_without_black_frame(self):
        width, height = 64, 36
        backend = FakeDXGIBackend(
            adapters=[[{"rect": (0, 0, width, height), "attached": 1, "monitor": 0x1, "primary": True}]],
            frames=[{"hr": dxgi.DXGI_ERROR_WAIT_TIMEOUT}],
        )
        mss_capture = Mock()
        mss_capture.primary_monitor = {"left": 0, "top": 0, "width": width, "height": height}
        mss_capture.grab.return_value = ScreenShot.from_size(
            bytearray([15, 180, 90, 255]) * width * height, width, height
        )
        desktop = desktop_mod.Desktop()
        desktop._dxgi = dxgi.DXGICapture(backend=backend)
        desktop._monitor = desktop._dxgi.monitor
        desktop._mss_factory = Mock(return_value=mss_capture)
        desktop._capture_backend_name = "dxgi"
        try:
            seeded = desktop.capture_video(1920, timeout_ms=0, allow_repeat=True)
            self.assertIsNotNone(seeded)
            self.assertEqual(seeded.backend, "dxgi")
            self.assertTrue(seeded.tracks_freshness)
            with seeded.frame.to_image() as img:
                pixel = img.getpixel((10, 10))
                self.assertGreater(pixel[1], 160, "Seeded first frame must contain real screen pixels, not black")
            # DXGI remains active after initial seed.
            self.assertIsNotNone(desktop._dxgi)
            mss_capture.grab.assert_called_once()
        finally:
            desktop._dxgi.close()
        self.assertEqual(backend.live_refs, {})

    def test_mode_switch_access_lost_rebuilds_dxgi_and_updates_input_coordinates(self):
        old_backend = FakeDXGIBackend(
            adapters=[[{"rect": (0, 0, 1920, 1200), "attached": 1, "monitor": 0x1, "primary": True}]],
            frames=[{"hr": dxgi.DXGI_ERROR_ACCESS_LOST}],
        )
        new_w, new_h = 1280, 800
        new_pixels = bytes([20, 40, 200, 255]) * new_w * new_h
        new_backend = FakeDXGIBackend(
            adapters=[[{"rect": (100, 50, 100 + new_w, 50 + new_h), "attached": 1, "monitor": 0x2, "primary": True}]],
            frames=[{"present_time": 999, "width": new_w, "height": new_h, "data": new_pixels, "row_pitch": new_w * 4}],
        )
        mouse = Mock()
        desktop = desktop_mod.Desktop()
        desktop._dxgi = dxgi.DXGICapture(backend=old_backend)
        desktop._monitor = desktop._dxgi.monitor
        desktop._mouse = mouse
        desktop._keyboard = Mock()
        desktop._capture_backend_name = "dxgi"
        desktop._create_dxgi = Mock(return_value=dxgi.DXGICapture(backend=new_backend))
        try:
            with redirect_stdout(io.StringIO()):
                captured = desktop.capture_video(1920, timeout_ms=10, allow_repeat=True)
            self.assertTrue(captured.fresh)
            self.assertEqual((captured.width, captured.height), (1280, 800))
            self.assertEqual(old_backend.live_refs, {}, "Old DXGI COM resources must be freed on mode switch")
            # Input coordinates must now map to the rebuilt monitor geometry.
            desktop.apply([{"type": "move", "x": 1.0, "y": 1.0}])
            self.assertEqual(mouse.position, (100 + 1279, 50 + 799))
        finally:
            if desktop._dxgi is not None:
                desktop._dxgi.close()
        self.assertEqual(new_backend.live_refs, {})

    def test_rotated_or_unsupported_format_falls_back_to_mss_without_leaking_com(self):
        for kwargs in (
            {"dupl_rotation": 2},
            {"dupl_format": 10},  # DXGI_FORMAT_R16G16B16A16_FLOAT (HDR)
            {"dupl_size": (1280, 720)},  # DPI/mode mismatch vs 64x36 DesktopCoordinates
        ):
            with self.subTest(kwargs=kwargs):
                backend = FakeDXGIBackend(**kwargs)
                with self.assertRaises(dxgi.DXGIUnsupportedError):
                    dxgi.DXGICapture(backend=backend)
                self.assertEqual(backend.live_refs, {}, "Failed DXGI init leaked COM pointers")

    def test_transient_access_denied_falls_back_to_mss_and_recovers_after_cooldown(self):
        failing_backend = FakeDXGIBackend(frames=[{"hr": dxgi.E_ACCESSDENIED}])
        recovered_pixels = bytes([50, 120, 210, 255]) * 64 * 36
        recovered_backend = FakeDXGIBackend(
            frames=[{"present_time": 777, "width": 64, "height": 36, "data": recovered_pixels, "row_pitch": 64 * 4}]
        )
        mss_capture = Mock()
        mss_capture.primary_monitor = {"left": 0, "top": 0, "width": 64, "height": 36}
        mss_capture.grab.return_value = ScreenShot.from_size(bytearray([10, 20, 30, 255]) * 64 * 36, 64, 36)

        desktop = desktop_mod.Desktop()
        desktop._dxgi = dxgi.DXGICapture(backend=failing_backend)
        desktop._monitor = desktop._dxgi.monitor
        desktop._mss_factory = Mock(return_value=mss_capture)
        desktop._capture_backend_name = "dxgi"

        rebuild_calls = 0

        def create_dxgi():
            nonlocal rebuild_calls
            rebuild_calls += 1
            if rebuild_calls <= 2:
                raise dxgi.DXGIAccessLostError("UAC secure desktop", dxgi.E_ACCESSDENIED)
            return dxgi.DXGICapture(backend=recovered_backend)

        desktop._create_dxgi = create_dxgi
        try:
            with patch.object(desktop_mod.time, "sleep"), redirect_stdout(io.StringIO()):
                fallback_frame = desktop.capture_video(1920, timeout_ms=10, allow_repeat=True)
            self.assertEqual(fallback_frame.backend, "mss")
            self.assertEqual(desktop.capture_backend, "mss")
            self.assertEqual(failing_backend.live_refs, {})
            self.assertIsNotNone(desktop._dxgi_retry_after)

            # After cooldown expires, DXGI recovers automatically.
            desktop._dxgi_retry_after = 0.0
            with redirect_stdout(io.StringIO()):
                recovered = desktop.capture_video(1920, timeout_ms=10, allow_repeat=True)
            self.assertEqual(recovered.backend, "dxgi")
            self.assertEqual(desktop.capture_backend, "dxgi")
            self.assertTrue(recovered.fresh)
        finally:
            if desktop._dxgi is not None:
                desktop._dxgi.close()
        self.assertEqual(recovered_backend.live_refs, {})

    def test_env_var_disables_dxgi_and_dpi_runs_before_input_controllers(self):
        order = []
        geometry = {"left": 0, "top": 0, "width": 1920, "height": 1200}
        mss_inst = Mock()
        mss_inst.primary_monitor = geometry
        mss_inst.grab.return_value = ScreenShot.from_size(bytearray([10, 20, 30, 255]) * 64 * 36, 64, 36)

        def fake_dpi():
            order.append("dpi")
            return "SetProcessDpiAwarenessContext"

        def open_mss():
            order.append("mss")
            return mss_inst

        def open_mouse():
            order.append("mouse")
            return Mock()

        def open_keyboard():
            order.append("keyboard")
            return Mock()

        mss_mod = types.ModuleType("mss")
        mss_mod.MSS = open_mss
        pynput_mod = types.ModuleType("pynput")
        pynput_mod.mouse = types.SimpleNamespace(
            Controller=open_mouse, Button=types.SimpleNamespace(left=1, right=2, middle=3)
        )
        pynput_mod.keyboard = types.SimpleNamespace(
            Controller=open_keyboard, Key=types.SimpleNamespace(__members__={})
        )

        with patch.dict(os.environ, {"REMOTEDESK_CAPTURE_BACKEND": "mss"}), \
                patch.object(desktop_mod.sys, "platform", "win32"), \
                patch.object(desktop_mod, "enable_windows_dpi_awareness", side_effect=fake_dpi), \
                patch.object(desktop_mod.Desktop, "_create_dxgi", side_effect=AssertionError("DXGI must be disabled")), \
                patch.dict(sys.modules, {"mss": mss_mod, "pynput": pynput_mod}), \
                redirect_stdout(io.StringIO()):
            with desktop_mod.Desktop() as d:
                self.assertEqual(d.capture_backend, "mss")
                self.assertIsNone(d._dxgi)
        self.assertEqual(order, ["dpi", "mss", "mouse", "keyboard"])

    def test_thread_affinity_blocks_cross_thread_capture_but_allows_control_apply(self):
        backend = FakeDXGIBackend()
        cap = dxgi.DXGICapture(backend=backend)
        desktop = desktop_mod.Desktop()
        desktop._dxgi = cap
        desktop._monitor = cap.monitor
        desktop._owner_thread = threading.get_ident()
        desktop._mouse = Mock()
        desktop._keyboard = Mock()
        capture_error = []
        apply_error = []

        def other_thread():
            try:
                desktop.capture_video(1920)
            except Exception as err:
                capture_error.append(err)
            try:
                desktop.apply([{"type": "move", "x": 0.5, "y": 0.5}])
            except Exception as err:
                apply_error.append(err)

        worker = threading.Thread(target=other_thread)
        worker.start()
        worker.join(2)
        cap.close()
        self.assertEqual(len(capture_error), 1)
        self.assertIn("owning thread", str(capture_error[0]))
        self.assertEqual(apply_error, [])
        self.assertEqual(backend.live_refs, {})

    def test_control_apply_succeeds_during_dxgi_rebuild_when_both_backends_none(self):
        old_backend = FakeDXGIBackend(
            adapters=[[{"rect": (0, 0, 1920, 1200), "attached": 1, "monitor": 0x1, "primary": True}]],
            frames=[{"hr": dxgi.DXGI_ERROR_ACCESS_LOST}],
        )
        new_pixels = bytes([20, 40, 200, 255]) * 64 * 36
        new_backend = FakeDXGIBackend(
            adapters=[[{"rect": (0, 0, 64, 36), "attached": 1, "monitor": 0x2, "primary": True}]],
            frames=[{"present_time": 123, "width": 64, "height": 36, "data": new_pixels, "row_pitch": 64 * 4}],
        )
        entered_rebuild = threading.Event()
        release_rebuild = threading.Event()
        mouse = Mock()
        desktop = desktop_mod.Desktop()
        desktop._open = True
        desktop._dxgi = dxgi.DXGICapture(backend=old_backend)
        desktop._monitor = desktop._dxgi.monitor
        desktop._mouse = mouse
        desktop._keyboard = Mock()
        desktop._capture_backend_name = "dxgi"

        def blocked_rebuild():
            # At this exact point both _dxgi and _capture are None!
            self.assertIsNone(desktop._dxgi)
            self.assertIsNone(desktop._capture)
            entered_rebuild.set()
            self.assertTrue(release_rebuild.wait(3))
            return dxgi.DXGICapture(backend=new_backend)

        desktop._create_dxgi = blocked_rebuild
        apply_errors = []

        def control_worker():
            if not entered_rebuild.wait(3):
                apply_errors.append(AssertionError("did not reach rebuild window"))
                return
            try:
                desktop.apply([])
                desktop.apply([{"type": "move", "x": 0.5, "y": 0.5}])
            except Exception as err:
                apply_errors.append(err)
            finally:
                release_rebuild.set()

        t = threading.Thread(target=control_worker)
        t.start()
        try:
            with redirect_stdout(io.StringIO()):
                frame = desktop.capture_video(1920, timeout_ms=10, allow_repeat=True)
            self.assertTrue(frame.fresh)
        finally:
            release_rebuild.set()
            t.join(3)
            if desktop._dxgi is not None:
                desktop._dxgi.close()
            desktop._open = False
        self.assertEqual(apply_errors, [])
        self.assertEqual(mouse.position, (round(0.5 * 1919), round(0.5 * 1199)))
        self.assertEqual(old_backend.live_refs, {})
        self.assertEqual(new_backend.live_refs, {})

    def test_capture_image_on_dxgi_does_not_import_pyav(self):
        width, height = 64, 36
        pixels = bytes([15, 190, 80, 255]) * width * height
        backend = FakeDXGIBackend(
            adapters=[[{"rect": (0, 0, width, height), "attached": 1, "monitor": 0x1, "primary": True}]],
            frames=[
                {"present_time": 100, "width": width, "height": height, "data": pixels, "row_pitch": width * 4},
                {"hr": dxgi.DXGI_ERROR_WAIT_TIMEOUT},
            ],
        )
        desktop = desktop_mod.Desktop()
        desktop._open = True
        desktop._dxgi = dxgi.DXGICapture(backend=backend)
        desktop._monitor = desktop._dxgi.monitor
        desktop._image = Image
        desktop._capture_backend_name = "dxgi"
        try:
            with patch.dict(sys.modules, {"av": None, "av.video": None, "av.video.reformatter": None}):
                with desktop.capture_image(max_width=32) as img1:
                    self.assertEqual(img1.mode, "RGB")
                    self.assertEqual(img1.size, (32, 18))
                    self.assertEqual(img1.getpixel((5, 5)), (80, 190, 15))
                with desktop.capture_image(max_width=64) as img2:
                    self.assertEqual(img2.size, (64, 36))
                    self.assertEqual(img2.getpixel((5, 5)), (80, 190, 15))
        finally:
            desktop._dxgi.close()
            desktop._open = False
        self.assertEqual(backend.live_refs, {})

    def test_mss_instance_rebuilt_to_refresh_cached_monitors_on_fallback_and_grab_error(self):
        created = []

        def make_mss():
            idx = len(created)
            geom = {"left": 0, "top": 0, "width": 64, "height": 36} if idx == 0 else {
                "left": 10, "top": 20, "width": 80, "height": 40
            }
            inst = Mock()
            inst.primary_monitor = geom
            if idx == 0:
                inst.grab.side_effect = [
                    ScreenShot.from_size(bytearray([10, 20, 30, 255]) * 64 * 36, 64, 36),
                    RuntimeError("display mode changed"),
                ]
            else:
                inst.grab.return_value = ScreenShot.from_size(
                    bytearray([40, 50, 60, 255]) * 80 * 40, 80, 40
                )
            created.append(inst)
            return inst

        # Case 1: MSS grab error recreates MSS instance and refreshes monitor geometry.
        desktop = desktop_mod.Desktop()
        desktop._open = True
        desktop._mss_factory = make_mss
        desktop._capture = make_mss()
        desktop._monitor = dict(desktop._capture.primary_monitor)
        f1 = desktop.capture_video(1920)
        self.assertEqual((f1.width, f1.height), (64, 36))
        f2 = desktop.capture_video(1920)
        self.assertEqual((f2.width, f2.height), (80, 40))
        self.assertEqual(desktop._monitor, {"left": 10, "top": 20, "width": 80, "height": 40})
        created[0].close.assert_called_once()
        self.assertEqual(len(created), 2)

        # Case 2: DXGI fallback with an already-existing MSS seed instance rebuilds MSS cleanly.
        created.clear()
        old_seed_mss = make_mss()
        failing_dxgi = FakeDXGIBackend(frames=[{"hr": dxgi.DXGI_ERROR_UNSUPPORTED}])
        d2 = desktop_mod.Desktop()
        d2._open = True
        d2._dxgi = dxgi.DXGICapture(backend=failing_dxgi)
        d2._monitor = d2._dxgi.monitor
        d2._mss_factory = make_mss
        d2._capture = old_seed_mss  # Stale MSS instance from earlier seed.
        try:
            with redirect_stdout(io.StringIO()):
                fb = d2.capture_video(1920, timeout_ms=0, allow_repeat=True)
            self.assertEqual(fb.backend, "mss")
            self.assertEqual((fb.width, fb.height), (80, 40))
            self.assertEqual(d2._monitor, {"left": 10, "top": 20, "width": 80, "height": 40})
            old_seed_mss.close.assert_called_once()
        finally:
            if d2._dxgi is not None:
                d2._dxgi.close()
        self.assertEqual(failing_dxgi.live_refs, {})

    def test_forced_dxgi_static_first_frame_times_out_and_never_switches_to_mss(self):
        backend = FakeDXGIBackend(frames=[{"hr": dxgi.DXGI_ERROR_WAIT_TIMEOUT}] * 10)
        mss_factory = Mock(side_effect=AssertionError("forced dxgi must never open MSS"))
        desktop = desktop_mod.Desktop()
        desktop._open = True
        desktop._backend_preference = "dxgi"
        desktop._DXGI_FIRST_FRAME_TIMEOUT = 0.02
        desktop._DXGI_INITIAL_TIMEOUT_MS = 5
        desktop._dxgi = dxgi.DXGICapture(backend=backend)
        desktop._dxgi_opened_at = desktop_mod.time.monotonic() - 1.0
        desktop._monitor = desktop._dxgi.monitor
        desktop._mss_factory = mss_factory
        try:
            with self.assertRaisesRegex(RuntimeError, "纯 DXGI"):
                desktop.capture_video(1920, timeout_ms=0, allow_repeat=True)
            with self.assertRaisesRegex(RuntimeError, "纯 DXGI"):
                desktop.capture_image(1920)
        finally:
            desktop._dxgi.close()
            desktop._open = False
        mss_factory.assert_not_called()
        self.assertEqual(backend.live_refs, {})

    def test_forced_dxgi_consecutive_rebuild_failures_never_silently_use_mss(self):
        b1 = FakeDXGIBackend(frames=[{"hr": dxgi.DXGI_ERROR_ACCESS_LOST}])
        b2 = FakeDXGIBackend(frames=[{"hr": dxgi.DXGI_ERROR_ACCESS_LOST}])
        mss_factory = Mock(side_effect=AssertionError("forced dxgi must never silently use MSS"))
        desktop = desktop_mod.Desktop()
        desktop._open = True
        desktop._backend_preference = "dxgi"
        desktop._dxgi = dxgi.DXGICapture(backend=b1)
        desktop._monitor = desktop._dxgi.monitor
        desktop._mss_factory = mss_factory
        desktop._create_dxgi = Mock(return_value=dxgi.DXGICapture(backend=b2))
        try:
            with redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "DXGI"):
                desktop.capture_video(1920, timeout_ms=0, allow_repeat=True)
        finally:
            if desktop._dxgi is not None:
                desktop._dxgi.close()
            desktop._open = False
        mss_factory.assert_not_called()
        self.assertEqual(b1.live_refs, {})
        self.assertEqual(b2.live_refs, {})

    def test_transient_hresults_0x887a0022_and_0x887a0025_recoverable_and_rate_limited(self):
        for code in (dxgi.DXGI_ERROR_NOT_CURRENTLY_AVAILABLE, dxgi.DXGI_ERROR_MODE_CHANGE_IN_PROGRESS):
            with self.subTest(hr=hex(code)):
                backend = FakeDXGIBackend(frames=[{"hr": code}])
                cap = dxgi.DXGICapture(backend=backend)
                try:
                    with self.assertRaises(dxgi.DXGIAccessLostError):
                        cap.acquire_into(lambda *args: None, timeout_ms=0)
                finally:
                    cap.close()
                self.assertEqual(backend.live_refs, {})

        # Rapid repeated recoverable errors hit rebuild rate limit and fall back cleanly to MSS.
        mss_inst = Mock()
        mss_inst.primary_monitor = {"left": 0, "top": 0, "width": 64, "height": 36}
        mss_inst.grab.return_value = ScreenShot.from_size(bytearray([10, 20, 30, 255]) * 64 * 36, 64, 36)
        desktop = desktop_mod.Desktop()
        desktop._open = True
        desktop._mss_factory = Mock(return_value=mss_inst)
        desktop._DXGI_MAX_REBUILDS_IN_WINDOW = 2
        created_backends = []

        def make_rebuilt():
            b = FakeDXGIBackend(frames=[{"hr": dxgi.DXGI_ERROR_MODE_CHANGE_IN_PROGRESS}])
            created_backends.append(b)
            return dxgi.DXGICapture(backend=b)

        first_b = FakeDXGIBackend(frames=[{"hr": dxgi.DXGI_ERROR_NOT_CURRENTLY_AVAILABLE}])
        desktop._dxgi = dxgi.DXGICapture(backend=first_b)
        desktop._monitor = desktop._dxgi.monitor
        desktop._create_dxgi = make_rebuilt
        try:
            with redirect_stdout(io.StringIO()):
                # 1st rebuild succeeds, 2nd fails in same call -> falls back cleanly; or across calls hits limit.
                desktop._recover_or_fallback_dxgi(dxgi.DXGIAccessLostError("1", dxgi.DXGI_ERROR_MODE_CHANGE_IN_PROGRESS))
                self.assertIsNotNone(desktop._dxgi)
                desktop._recover_or_fallback_dxgi(dxgi.DXGIAccessLostError("2", dxgi.DXGI_ERROR_MODE_CHANGE_IN_PROGRESS))
                self.assertIsNotNone(desktop._dxgi)
                # 3rd rebuild within window triggers rate-limit fallback to MSS without creating another D3D device.
                ok = desktop._recover_or_fallback_dxgi(dxgi.DXGIAccessLostError("3", dxgi.DXGI_ERROR_MODE_CHANGE_IN_PROGRESS))
                self.assertFalse(ok)
                self.assertEqual(desktop.capture_backend, "mss")
                self.assertIsNotNone(desktop._dxgi_retry_after)
                self.assertEqual(len(created_backends), 2)
        finally:
            if desktop._dxgi is not None:
                desktop._dxgi.close()
            desktop._open = False
        self.assertEqual(first_b.live_refs, {})
        for b in created_backends:
            self.assertEqual(b.live_refs, {})

    def test_submillisecond_timeout_uses_ceil_and_pointer_only_burst_is_bounded(self):
        # Clock advances 0.2ms on first_try (call_timeout=0), leaving 0.8ms of a 1ms budget.
        # Ceiling ensures the second call passes timeout=1 instead of truncating to 0 and spinning.
        t = [10.0]

        def clock():
            return t[0]

        def entry(timeout_ms):
            t[0] += 0.0002 if timeout_ms == 0 else timeout_ms / 1000.0
            return {"hr": dxgi.DXGI_ERROR_WAIT_TIMEOUT}

        backend = FakeDXGIBackend(frames=[entry, entry])
        cap = dxgi.DXGICapture(backend=backend, clock=clock)
        try:
            res = cap.acquire_into(lambda *args: None, timeout_ms=1)
            self.assertFalse(res.fresh)
            acquire_timeouts = [c[1] for c in backend.calls if c[0] == "acquire_next_frame"]
            self.assertEqual(acquire_timeouts, [0, 1])
        finally:
            cap.close()
        self.assertEqual(backend.live_refs, {})

        # Rapid pointer-only burst caps retries at _MAX_POINTER_ONLY_RETRIES and does not leak frames.
        pixels = bytes([0, 0, 0, 255]) * 64 * 36
        p_backend = FakeDXGIBackend(
            frames=[{"present_time": 0, "width": 64, "height": 36, "data": pixels, "row_pitch": 64 * 4}] * 12
        )
        p_cap = dxgi.DXGICapture(backend=p_backend)
        try:
            with patch.object(dxgi.time, "sleep") as sleeper:
                p_res = p_cap.acquire_into(lambda *args: None, timeout_ms=16)
            self.assertFalse(p_res.fresh)
            self.assertFalse(p_backend.acquired_active)
            acquires = [c for c in p_backend.calls if c[0] == "acquire_next_frame"]
            self.assertEqual(len(acquires), dxgi._MAX_POINTER_ONLY_RETRIES)
            sleeper.assert_called_once()
        finally:
            p_cap.close()
        self.assertEqual(p_backend.live_refs, {})


if __name__ == "__main__":
    unittest.main()
