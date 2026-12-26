"""Bounded latest-frame video pipeline, static heartbeat, and split stats tests."""

from __future__ import annotations

from contextlib import redirect_stdout, suppress
import io
import json
import os
import socket
import threading
import time
import types
import unittest
from unittest.mock import patch

import av

from remotedesk.host.desktop import CapturedVideoFrame
from remotedesk.network import session, stream, video
from tools import benchmark_capture


def _make_yuv_frame(width, height, shade):
    frame = av.VideoFrame(width, height, "yuv444p")
    for idx, value in enumerate((shade, 128, 128)):
        plane = frame.planes[idx]
        plane.update(bytes([value]) * (plane.line_size * height))
    return frame


class PipelinedVideoDesktop:
    """Synthetic video-frame desktop supporting DXGI freshness, sleep, and input."""

    def __init__(self, *, width=128, height=72, capture_delay=0.0,
                 static_after=None, tracks_freshness=True, backend="dxgi"):
        self.width = width
        self.height = height
        self.capture_delay = capture_delay
        self.static_after = static_after
        self.tracks_freshness = tracks_freshness
        self.capture_backend = backend
        self.condition = threading.Condition()
        self.calls = []
        self.capture_calls = []
        self.fresh_count = 0
        self.repeat_count = 0
        self._held = False
        self._cached = {}

    @property
    def has_held_input(self):
        with self.condition:
            return self._held

    def apply(self, events):
        with self.condition:
            self.calls.append([dict(event) for event in events])
            for event in events:
                if event["type"] == "release":
                    self._held = False
                elif event["type"] in ("key", "button"):
                    self._held = event["down"]
            self.condition.notify_all()

    def capture_image(self, max_width):
        raise AssertionError("video pipeline should use capture_video, not capture_image")

    def capture_video(self, max_width, *, timeout_ms=16, allow_repeat=True):
        out_w = min(self.width, max_width)
        out_h = max(16, int(self.height * (out_w / self.width)))
        with self.condition:
            is_static = self.static_after is not None and self.fresh_count >= self.static_after
        if is_static:
            if not allow_repeat:
                if timeout_ms > 0:
                    time.sleep(min(timeout_ms / 1000.0, 0.01))
                return None
            with self.condition:
                self.repeat_count += 1
                self.capture_calls.append(("repeat", max_width, time.monotonic()))
                frame = self._cached.get((out_w, out_h))
                if frame is None:
                    frame = _make_yuv_frame(out_w, out_h, 90)
                    self._cached[(out_w, out_h)] = frame
                self.condition.notify_all()
            return CapturedVideoFrame(
                frame=frame,
                width=out_w,
                height=out_h,
                fresh=False,
                backend=self.capture_backend,
                tracks_freshness=self.tracks_freshness,
                wait_s=0.0,
                grab_s=0.0,
                convert_s=0.0,
            )

        t0 = time.monotonic()
        if self.capture_delay > 0:
            time.sleep(self.capture_delay)
        grab_s = time.monotonic() - t0
        with self.condition:
            self.fresh_count += 1
            shade = (30 + self.fresh_count * 17) % 220
            self.capture_calls.append(("fresh", max_width, time.monotonic()))
            frame = _make_yuv_frame(out_w, out_h, shade)
            self._cached[(out_w, out_h)] = frame
            self.condition.notify_all()
        return CapturedVideoFrame(
            frame=frame,
            width=out_w,
            height=out_h,
            fresh=True,
            backend=self.capture_backend,
            tracks_freshness=self.tracks_freshness,
            wait_s=0.0,
            grab_s=grab_s,
            convert_s=0.001,
        )

    def wait_for(self, predicate, timeout=3):
        with self.condition:
            return self.condition.wait_for(predicate, timeout)


@unittest.skipUnless(video.encoder_available() and video.decoder_available(), "PyAV codecs unavailable")
class VideoPipelineTests(unittest.TestCase):
    def setUp(self):
        self.peers = []
        self.workers = []
        self.errors = []

    def tearDown(self):
        for peer in self.peers:
            with suppress(OSError):
                peer.shutdown(socket.SHUT_RDWR)
            peer.close()
        for worker in self.workers:
            worker.join(3)
            self.assertFalse(worker.is_alive(), "pipeline worker leaked")

    def start_host(self, desktop, *, version=6, pipeline=None):
        client, server = socket.socketpair()
        client.settimeout(4)
        self.peers.extend((client, server))
        stdout_buf = io.StringIO()

        def run():
            try:
                with redirect_stdout(stdout_buf):
                    stream.serve_stream(server, desktop, version=version, pipeline=pipeline)
            except (OSError, EOFError):
                pass
            except Exception as error:
                self.errors.append(error)

        worker = threading.Thread(target=run, name="test-pipelined-host", daemon=True)
        self.workers.append(worker)
        worker.start()
        return client, stdout_buf

    def test_pipeline_overlaps_capture_and_encode(self):
        capture_sleep = 0.030
        encode_sleep = 0.030
        original_encode = video.VideoEncoder.encode_frame

        def slow_encode(enc, frame):
            time.sleep(encode_sleep)
            return original_encode(enc, frame)

        def measure(use_pipeline):
            desktop = PipelinedVideoDesktop(capture_delay=capture_sleep)
            sock, _ = self.start_host(desktop, version=6, pipeline=use_pipeline)
            client = session.Session(sock)
            try:
                with client.exchange_image([]):
                    pass  # Warm up initial IDR.
                t0 = time.monotonic()
                for _ in range(10):
                    with client.exchange_image([]) as image:
                        self.assertEqual(image.size, (128, 72))
                return time.monotonic() - t0
            finally:
                client.close()
                self.workers[-1].join(3)

        with patch.object(video.VideoEncoder, "encode_frame", slow_encode):
            serial_s = measure(False)
            pipelined_s = measure(True)

        self.assertEqual(self.errors, [])
        # Serial ~= 10 * 60 ms = 0.60 s; overlapped ~= 10 * 30 ms = 0.30 s.
        self.assertLess(pipelined_s, serial_s * 0.78, f"expected overlap speedup: {pipelined_s:.3f}s vs {serial_s:.3f}s")

    def test_slow_encoder_overwrites_stale_unencoded_slot_without_dropping_references(self):
        original_encode = video.VideoEncoder.encode_frame
        encoded_count = 0

        def slow_encode(enc, frame):
            nonlocal encoded_count
            encoded_count += 1
            if encoded_count <= 4:
                time.sleep(0.055)
            return original_encode(enc, frame)

        desktop = PipelinedVideoDesktop(capture_delay=0.002)
        with patch.object(video.VideoEncoder, "encode_frame", slow_encode):
            sock, _ = self.start_host(desktop, version=6, pipeline=True)
            client = session.Session(sock)
            try:
                for _ in range(6):
                    with client.exchange_image([]) as image:
                        self.assertEqual(image.size, (128, 72))
            finally:
                client.close()
                self.workers[-1].join(3)

        self.assertEqual(self.errors, [])
        # Capture ran faster than slow encoder, overwriting unencoded frames cleanly.
        self.assertGreater(desktop.fresh_count, 6)

    def test_static_screen_sends_heartbeats_and_hot_switches_width_and_fps(self):
        desktop = PipelinedVideoDesktop(width=1920, height=120, static_after=1)
        with patch.object(stream, "STATIC_HEARTBEAT_INTERVAL", 0.08):
            sock, _ = self.start_host(desktop, version=6, pipeline=True)
            client = session.Session(sock)
            try:
                with client.exchange_image([]) as first:
                    self.assertEqual(first.width, 1920)
                # Static screen emits heartbeats without claiming new desktop frames.
                for _ in range(3):
                    with client.exchange_image([]) as hb:
                        self.assertEqual(hb.width, 1920)
                self.assertEqual(desktop.fresh_count, 1)
                self.assertGreaterEqual(desktop.repeat_count, 3)

                # Hot resolution switch works immediately even while desktop is static.
                client.set_resolution(1280)
                with client.exchange_image([]) as resized:
                    self.assertEqual(resized.width, 1280)

                # Hot 60 -> 30 -> 60 fps switch and input release work cleanly.
                client.set_frame_rate(30)
                with client.exchange_image([]) as at30:
                    self.assertEqual(at30.width, 1280)
                client.set_frame_rate(60)
                with client.exchange_image([]) as at60:
                    self.assertEqual(at60.width, 1280)
                event = {"type": "key", "key": "a", "down": True}
                client.send_input([event])
                self.assertTrue(desktop.wait_for(lambda: [event] in desktop.calls))
            finally:
                client.close()
                self.workers[-1].join(3)

        self.assertEqual(self.errors, [])
        self.assertFalse(desktop.has_held_input)

    def test_pipelined_credit_bounds_and_disable_env_var(self):
        desktop = PipelinedVideoDesktop()
        sock, _ = self.start_host(desktop, version=6, pipeline=True)
        self.assertEqual(session.receive(sock, 128), stream.READY_V6)
        session.send(sock, json.dumps({"events": [], "frame": True, "codec": "h264", "fps": 60}).encode(),
                     session.MAX_INPUT)
        decoder = video.VideoDecoder()
        try:
            for seq in range(1, stream.MAX_IN_FLIGHT_FRAMES_60 + 1):
                pkt = session.receive(sock, session.MAX_FRAME)
                actual_seq, _ = stream.FRAME_HEADER.unpack_from(pkt)
                self.assertEqual(actual_seq, seq)
                with decoder.decode(pkt[stream.FRAME_HEADER.size:]) as img:
                    self.assertEqual(img.size, (128, 72))
            sock.settimeout(0.15)
            with self.assertRaises(socket.timeout):
                sock.recv(1)
            self.assertEqual(desktop.fresh_count, stream.MAX_IN_FLIGHT_FRAMES_60)
        finally:
            decoder.close()
            sock.shutdown(socket.SHUT_RDWR)
            self.workers[-1].join(3)
        self.assertEqual(self.errors, [])

        with patch.dict(os.environ, {"REMOTEDESK_PIPELINE": "0"}):
            self.assertFalse(stream._pipeline_enabled(desktop, None))
        with patch.dict(os.environ, {"REMOTEDESK_PIPELINE": "1"}):
            self.assertTrue(stream._pipeline_enabled(desktop, None))

    def test_split_stats_formatting_distinguishes_dxgi_new_vs_repeat_and_mss(self):
        dxgi_stats = stream._StreamStats(now=10.0)
        dxgi_stats.add_wait(0.45)
        dxgi_stats.add_dropped_unencoded()
        dxgi_stats.record_frame(
            now=12.0, payload_bytes=10_000, fresh=True, backend="dxgi",
            tracks_freshness=True, grab_s=0.002, convert_s=0.003, encode_s=0.005, send_s=0.0002, wait_s=0.005,
        )
        line = dxgi_stats.record_frame(
            now=15.0, payload_bytes=500, fresh=False, backend="dxgi",
            tracks_freshness=True, grab_s=0.0, convert_s=0.0, encode_s=0.001, send_s=0.0001, wait_s=0.500,
        )
        self.assertIsNotNone(line)
        self.assertIn("画面统计（DXGI）", line)
        self.assertIn("新画面 0.2 帧/秒", line)
        self.assertIn("总发送 0.4", line)
        self.assertIn("重复 1", line)
        self.assertIn("覆盖未编码 1", line)
        self.assertIn("截屏 2.0 ms", line)
        self.assertIn("复制缩放色转 3.0 ms", line)
        self.assertIn("编码 3.0 ms", line)
        self.assertIn("发送 0.2 ms", line)
        self.assertIn("等待 ", line)

        mss_stats = stream._StreamStats(now=20.0)
        mss_line = mss_stats.record_frame(
            now=25.0, payload_bytes=5000, fresh=True, backend="mss",
            tracks_freshness=False, grab_s=0.025, convert_s=0.004, encode_s=0.006, send_s=0.0002, wait_s=0.001,
        )
        self.assertIn("画面统计（MSS）", mss_line)
        self.assertNotIn("新画面", mss_line)
        self.assertIn("截屏 25.0 ms", mss_line)
        self.assertIn("复制缩放色转 4.0 ms", mss_line)

    def test_benchmark_capture_tool_distinguishes_moving_vs_static_synthetic_frames(self):
        for motion in ("moving", "static"):
            with self.subTest(motion=motion):
                args = type("Args", (), {
                    "backend": "auto", "fps": 60, "width": 1920, "seconds": 0.6,
                    "mode": "encode", "pipeline": True, "verify_pixels": True,
                    "static_heartbeat_s": 0.15, "synthetic": True,
                    "synthetic_motion": motion, "synthetic_size": "320x200",
                    "synthetic_grab_ms": 0.0, "synthetic_untracked": False, "output": None,
                })()
                report = benchmark_capture.run_benchmark(args)
                self.assertTrue(report["synthetic"])
                self.assertEqual(report["errors"], [])
                self.assertEqual(report["output_resolution"], [320, 200])
                self.assertEqual(report["freshness_source"], "dxgi+pixel_hash")
                self.assertIsNotNone(report["fingerprint"]["p95_ms"])
                self.assertIsNotNone(report["grab"]["p95_ms"])
                self.assertIsNotNone(report["encode"]["p95_ms"])
                if motion == "moving":
                    self.assertGreater(report["real_new_frames"], 10)
                    self.assertEqual(report["repeat_frames"], 0)
                    self.assertIsNotNone(report["new_frame_interval"]["p95_ms"])
                else:
                    self.assertEqual(report["real_new_frames"], 1)
                    self.assertGreaterEqual(report["repeat_frames"], 2)

    def test_pipelined_oversized_idr_checks_byte_budget_before_encode_and_resends_last_frame(self):
        # Frame 1 (IDR) exceeds MAX_IN_FLIGHT_BYTES as sole outstanding frame.
        # Frame 2 is pre-captured while Frame 1 encodes, then desktop goes static.
        # can_admit must reject Frame 2 BEFORE encoding (preserving reference chain,
        # no encoder.close()), and once ACK 1 arrives Frame 2 must be sent promptly.
        desktop = PipelinedVideoDesktop(width=128, height=72, static_after=2)
        second_captured = threading.Event()
        allow_first_encode_done = threading.Event()
        original_encode = video.VideoEncoder.encode_frame
        original_close = video.VideoEncoder.close
        encode_calls = 0
        close_calls = 0

        def tracked_encode(enc, frame):
            nonlocal encode_calls
            encode_calls += 1
            if encode_calls == 1:
                allow_first_encode_done.wait(1.0)
            return original_encode(enc, frame)

        def tracked_close(enc):
            nonlocal close_calls
            close_calls += 1
            return original_close(enc)

        original_capture = desktop.capture_video

        def tracked_capture(max_width, *, timeout_ms=16, allow_repeat=True):
            res = original_capture(max_width, timeout_ms=timeout_ms, allow_repeat=allow_repeat)
            if res is not None and desktop.fresh_count == 2:
                second_captured.set()
                allow_first_encode_done.set()
            return res

        desktop.capture_video = tracked_capture
        with patch.object(stream, "MAX_IN_FLIGHT_BYTES", 64), \
                patch.object(stream, "STATIC_HEARTBEAT_INTERVAL", 5.0), \
                patch.object(video.VideoEncoder, "encode_frame", tracked_encode), \
                patch.object(video.VideoEncoder, "close", tracked_close):
            sock, _ = self.start_host(desktop, version=6, pipeline=True)
            self.assertEqual(session.receive(sock, 128), stream.READY_V6)
            session.send(sock, json.dumps({"events": [], "frame": True, "codec": "h264", "fps": 60}).encode(),
                         session.MAX_INPUT)
            decoder = video.VideoDecoder()
            try:
                pkt1 = session.receive(sock, session.MAX_FRAME)
                seq1, _ = stream.FRAME_HEADER.unpack_from(pkt1)
                self.assertEqual(seq1, 1)
                self.assertTrue(bool(pkt1[stream.FRAME_HEADER.size + 2] & 1))
                with decoder.decode(pkt1[stream.FRAME_HEADER.size:]):
                    pass
                self.assertTrue(second_captured.wait(2))
                # No second frame while oversized Frame 1 occupies byte budget.
                sock.settimeout(0.15)
                with self.assertRaises(socket.timeout):
                    sock.recv(1)
                sock.settimeout(3)
                # Reference chain must NOT have been polluted/reset by encoding Frame 2
                # (VideoEncoder.encode_frame calls close() once when initializing Frame 1).
                self.assertEqual(encode_calls, 1)
                self.assertEqual(close_calls, 1)

                # ACK Frame 1: last frame must arrive immediately (not wait 5s heartbeat)
                # as a P-frame (proving reference chain stayed intact).
                t_ack = time.monotonic()
                session.send(sock, json.dumps({"events": [], "frame": False, "ack": 1}).encode(), session.MAX_INPUT)
                pkt2 = session.receive(sock, session.MAX_FRAME)
                self.assertLess(time.monotonic() - t_ack, 1.0)
                seq2, _ = stream.FRAME_HEADER.unpack_from(pkt2)
                self.assertEqual(seq2, 2)
                self.assertFalse(bool(pkt2[stream.FRAME_HEADER.size + 2] & 1))
                with decoder.decode(pkt2[stream.FRAME_HEADER.size:]) as img2:
                    self.assertEqual(img2.size, (128, 72))
            finally:
                allow_first_encode_done.set()
                decoder.close()
                sock.shutdown(socket.SHUT_RDWR)
                self.workers[-1].join(3)
        self.assertEqual(self.errors, [])

    def test_byte_rejection_on_static_desktop_resends_immediately_both_modes(self):
        # Measure Frame 1 wire size, set MAX_IN_FLIGHT_BYTES so Frame 1 fits alone
        # while Frame 1 + Frame 2 exceeds budget (triggering sequence is None + drain).
        probe_enc = video.VideoEncoder(frame_rate=60)
        try:
            first_payload = probe_enc.encode_frame(_make_yuv_frame(128, 72, 47))
            budget = 4 + stream.FRAME_HEADER.size + len(first_payload) + 1
        finally:
            probe_enc.close()

        for use_pipeline in (False, True):
            with self.subTest(pipeline=use_pipeline):
                desktop = PipelinedVideoDesktop(width=128, height=72, static_after=2)
                with patch.object(stream, "MAX_IN_FLIGHT_BYTES", budget), \
                        patch.object(stream, "STATIC_HEARTBEAT_INTERVAL", 5.0):
                    sock, _ = self.start_host(desktop, version=6, pipeline=use_pipeline)
                    self.assertEqual(session.receive(sock, 128), stream.READY_V6)
                    session.send(sock, json.dumps({"events": [], "frame": True, "codec": "h264", "fps": 60}).encode(),
                                 session.MAX_INPUT)
                    decoder = video.VideoDecoder()
                    try:
                        pkt1 = session.receive(sock, session.MAX_FRAME)
                        with decoder.decode(pkt1[stream.FRAME_HEADER.size:]):
                            pass
                        # Wait for Frame 2 to be rejected due to byte budget.
                        self.assertTrue(desktop.wait_for(lambda: desktop.fresh_count >= 2, timeout=2))
                        sock.settimeout(0.15)
                        with self.assertRaises(socket.timeout):
                            sock.recv(1)
                        sock.settimeout(3)

                        # Once ACK 1 drains window, static desktop must resend fresh IDR immediately (< 1s, not 5s).
                        t_ack = time.monotonic()
                        session.send(sock, json.dumps({"events": [], "frame": False, "ack": 1}).encode(),
                                     session.MAX_INPUT)
                        pkt2 = session.receive(sock, session.MAX_FRAME)
                        self.assertLess(time.monotonic() - t_ack, 1.0)
                        seq2, _ = stream.FRAME_HEADER.unpack_from(pkt2)
                        self.assertEqual(seq2, 2)
                        self.assertTrue(bool(pkt2[stream.FRAME_HEADER.size + 2] & 1), "drained reset must emit IDR")
                        with decoder.decode(pkt2[stream.FRAME_HEADER.size:]) as img2:
                            self.assertEqual(img2.size, (128, 72))
                    finally:
                        decoder.close()
                        sock.shutdown(socket.SHUT_RDWR)
                        self.workers[-1].join(3)
        self.assertEqual(self.errors, [])

    def test_pace_capture_anchor_excludes_grab_convert_and_keeps_60hz_cadence(self):
        interval = 1.0 / 60.0
        # 1ms VSync wait + 8ms grab/convert must NOT push next_capture by 8ms.
        cap_t0 = 10.000
        wait_s = 0.001
        cap_t1 = 10.009
        anchor = stream._pace_capture_anchor(cap_t0, wait_s, cap_t1)
        self.assertAlmostEqual(anchor, 10.001)
        next_deadline = stream._next_capture_deadline(10.000, anchor, interval)
        self.assertAlmostEqual(next_deadline, 10.000 + interval)
        # Long idle wait resets cleanly from frame arrival without bursting.
        idle_anchor = stream._pace_capture_anchor(10.000, 0.200, 10.206)
        self.assertAlmostEqual(idle_anchor, 10.200)
        self.assertAlmostEqual(stream._next_capture_deadline(10.000, idle_anchor, interval), 10.200 + interval)
        # Sub-millisecond remaining heartbeat time rounds up to >= 1ms (no 0ms busy-spin).
        self.assertEqual(stream._dxgi_slice_timeout_ms(10.4994, 10.0, False), 1)

    def test_capture_error_during_congested_write_unblocks_promptly_and_releases_input(self):
        desktop = PipelinedVideoDesktop(width=128, height=72)
        second_started = threading.Event()
        send_blocked = threading.Event()
        original_encode = video.VideoEncoder.encode_frame
        original_write = stream.write_packet
        encode_seen = 0

        def gated_encode(enc, frame):
            nonlocal encode_seen
            encode_seen += 1
            if encode_seen == 1:
                # Hold Frame 1 in encode until Frame 2 has entered capture_video,
                # then let Frame 1 enter congested write_packet.
                second_started.wait(2.0)
            return original_encode(enc, frame)

        def slow_write(sock, payload, *args, cancelled=None, **kwargs):
            if len(payload) > stream.FRAME_HEADER.size and payload[stream.FRAME_HEADER.size:][:1] == b"H":
                send_blocked.set()
                if cancelled is not None:
                    cancelled.wait(5.0)
                raise EOFError("连接已关闭。")
            return original_write(sock, payload, *args, cancelled=cancelled, **kwargs)

        original_capture = desktop.capture_video
        calls = 0

        def failing_capture(max_width, *, timeout_ms=16, allow_repeat=True):
            nonlocal calls
            calls += 1
            if calls == 2:
                second_started.set()
                self.assertTrue(send_blocked.wait(3))
                raise RuntimeError("capture-boom")
            return original_capture(max_width, timeout_ms=timeout_ms, allow_repeat=allow_repeat)

        desktop.capture_video = failing_capture
        host_errors = []
        done = threading.Event()
        client_sock, server_sock = socket.socketpair()
        client_sock.settimeout(3)
        self.peers.extend((client_sock, server_sock))

        def run():
            try:
                with redirect_stdout(io.StringIO()):
                    stream.serve_stream(server_sock, desktop, version=6, pipeline=True)
            except Exception as err:
                host_errors.append(err)
            finally:
                done.set()

        with patch.object(video.VideoEncoder, "encode_frame", gated_encode), \
                patch.object(stream, "write_packet", slow_write):
            worker = threading.Thread(target=run, daemon=True)
            self.workers.append(worker)
            worker.start()
            self.assertEqual(session.receive(client_sock, 128), stream.READY_V6)
            held = {"type": "key", "key": "q", "down": True}
            session.send(
                client_sock,
                json.dumps({"events": [held], "frame": True, "codec": "h264", "fps": 60}).encode(),
                session.MAX_INPUT,
            )
            self.assertTrue(desktop.wait_for(lambda: [held] in desktop.calls, timeout=2))
            self.assertTrue(send_blocked.wait(2))
            t0 = time.monotonic()
            self.assertTrue(done.wait(2.0), "capture error must cancel congested write instead of waiting TRANSFER_IDLE")
            self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(len(host_errors), 1)
        self.assertIn("capture-boom", str(host_errors[0]))
        self.assertFalse(desktop.has_held_input)

    def test_unstarted_encoder_thread_failure_preserves_original_error(self):
        desktop = PipelinedVideoDesktop(width=128, height=72)
        real_start = threading.Thread.start

        def fail_encoder_start(thread_self):
            if thread_self.name == "desktop-encoder":
                raise RuntimeError("cannot-spawn-encoder")
            return real_start(thread_self)

        client_sock, server_sock = socket.socketpair()
        client_sock.settimeout(3)
        self.peers.extend((client_sock, server_sock))
        host_errors = []

        def run():
            try:
                with redirect_stdout(io.StringIO()):
                    stream.serve_stream(server_sock, desktop, version=6, pipeline=True)
            except Exception as err:
                host_errors.append(err)

        with patch.object(threading.Thread, "start", fail_encoder_start):
            worker = threading.Thread(target=run, daemon=True)
            self.workers.append(worker)
            worker.start()
            self.assertEqual(session.receive(client_sock, 128), stream.READY_V6)
            session.send(
                client_sock,
                json.dumps({"events": [{"type": "key", "key": "a", "down": True}], "frame": True, "codec": "h264"}).encode(),
                session.MAX_INPUT,
            )
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(host_errors), 1)
        self.assertIn("cannot-spawn-encoder", str(host_errors[0]))
        self.assertNotIn("cannot join thread before it is started", str(host_errors[0]))
        self.assertFalse(desktop.has_held_input)

    def test_frame_fingerprint_ignores_row_padding_and_benchmark_separates_modes(self):
        f1 = av.VideoFrame(321, 27, "yuv444p")
        f2 = av.VideoFrame(321, 27, "yuv444p")
        for frame, pad_byte in ((f1, 0x00), (f2, 0xFF)):
            for idx, active_byte in enumerate((0x44, 0x80, 0x80)):
                plane = frame.planes[idx]
                self.assertGreater(plane.line_size, plane.width)
                pad_len = plane.line_size - plane.width
                row = bytes([active_byte]) * plane.width + bytes([pad_byte]) * pad_len
                plane.update(row * plane.height)
        self.assertEqual(benchmark_capture.frame_fingerprint(f1), benchmark_capture.frame_fingerprint(f2))
        # Modifying one active pixel must change the digest.
        view = memoryview(f2.planes[0])
        view[0] = 0x99
        self.assertNotEqual(benchmark_capture.frame_fingerprint(f1), benchmark_capture.frame_fingerprint(f2))

        # Untracked polling (MSS-like) refuses to fabricate real_new_fps without --verify-pixels.
        raw_args = types.SimpleNamespace(
            backend="auto", fps=60, width=1920, seconds=0.5,
            mode="encode", pipeline=True, verify_pixels=False,
            static_heartbeat_s=0.15, synthetic=True,
            synthetic_motion="static", synthetic_size="320x200",
            synthetic_grab_ms=0.0, synthetic_untracked=True, output=None,
        )
        raw_report = benchmark_capture.run_benchmark(raw_args)
        self.assertEqual(raw_report["freshness_source"], "unverified_poll")
        self.assertIsNone(raw_report["real_new_frames"])
        self.assertIsNone(raw_report["real_new_fps"])
        self.assertIsNone(raw_report["fingerprint"])

        verify_args = types.SimpleNamespace(**{**vars(raw_args), "verify_pixels": True})
        verify_report = benchmark_capture.run_benchmark(verify_args)
        self.assertEqual(verify_report["freshness_source"], "pixel_hash")
        self.assertEqual(verify_report["real_new_frames"], 1)
        self.assertGreater(verify_report["repeat_frames"], 0)
        self.assertIsNotNone(verify_report["fingerprint"]["p95_ms"])

    def test_seed_frame_does_not_pollute_dxgi_grab_timing_stats(self):
        stats = stream._StreamStats(now=10.0)
        stats.record_frame(
            now=11.0, payload_bytes=8000, fresh=True, backend="dxgi", tracks_freshness=True,
            grab_s=0.040, convert_s=0.010, encode_s=0.005, send_s=0.0002, wait_s=0.002, seed=True,
        )
        line = stats.record_frame(
            now=15.0, payload_bytes=4000, fresh=True, backend="dxgi", tracks_freshness=True,
            grab_s=0.002, convert_s=0.003, encode_s=0.005, send_s=0.0002, wait_s=0.002, seed=False,
        )
        self.assertIn("首帧种子 1", line)
        self.assertIn("截屏 2.0 ms", line)
        self.assertIn("复制缩放色转 3.0 ms", line)

    def test_stale_frame_completion_does_not_suppress_new_config_resend_on_static_screen(self):
        desktop = PipelinedVideoDesktop(width=1920, height=120, static_after=1)
        in_encode = threading.Event()
        release_encode = threading.Event()
        original_encode = video.VideoEncoder.encode_frame
        encode_calls = 0

        def gated_encode(enc, frame):
            nonlocal encode_calls
            encode_calls += 1
            if encode_calls == 1:
                in_encode.set()
                release_encode.wait(2.0)
            return original_encode(enc, frame)

        with patch.object(stream, "STATIC_HEARTBEAT_INTERVAL", 5.0), \
                patch.object(video.VideoEncoder, "encode_frame", gated_encode):
            sock, _ = self.start_host(desktop, version=6, pipeline=True)
            client = session.Session(sock)
            try:
                # Start stream on a helper thread so we can switch resolution while Frame 1 encodes.
                received = []
                err = []

                def get_first():
                    try:
                        with client.exchange_image([]) as img:
                            received.append(img.width)
                    except Exception as e:
                        err.append(e)

                t = threading.Thread(target=get_first)
                t.start()
                self.assertTrue(in_encode.wait(2.0))
                # Client switches resolution to 1280 BEFORE Frame 1 (1920) finishes encoding/sending.
                client.set_resolution(1280)
                t_switch = time.monotonic()
                release_encode.set()
                t.join(3.0)
                self.assertEqual(err, [])
                # StreamClient skips old-width 1920 and returns 1280 promptly (< 1s, not 5s heartbeat).
                self.assertEqual(received, [1280])
                self.assertLess(time.monotonic() - t_switch, 1.5)
            finally:
                release_encode.set()
                client.close()
                self.workers[-1].join(3)
        self.assertEqual(self.errors, [])

    def test_continuous_ack_recovery_after_single_rejection_preserves_30_and_60_fps_cap(self):
        # Reproduce & guard against sticky needs_resend bypassing delay forever
        # under continuous ACKs (where N+1 is submitted before N finishes).
        for target_fps in (30, 60):
            with self.subTest(fps=target_fps):
                desktop = PipelinedVideoDesktop(width=128, height=72, capture_delay=0.001)
                original_encode = video.VideoEncoder.encode_frame
                enc_count = 0

                def slightly_slow_encode(enc, frame):
                    nonlocal enc_count
                    enc_count += 1
                    # Keep encode > capture so capture can overlap and submit N+1 while N encodes.
                    time.sleep(0.004)
                    return original_encode(enc, frame)

                probe_enc = video.VideoEncoder(frame_rate=target_fps)
                try:
                    p1 = probe_enc.encode_frame(_make_yuv_frame(128, 72, 47))
                    tiny_budget = 4 + stream.FRAME_HEADER.size + len(p1) + 1
                finally:
                    probe_enc.close()

                rejection_seen = threading.Event()
                orig_close = video.VideoEncoder.close

                def restore_on_reset(enc):
                    res = orig_close(enc)
                    if enc_count >= 2 and not rejection_seen.is_set():
                        stream.MAX_IN_FLIGHT_BYTES = 512 * 1024
                        rejection_seen.set()
                    return res

                saved_budget = stream.MAX_IN_FLIGHT_BYTES
                try:
                    stream.MAX_IN_FLIGHT_BYTES = tiny_budget
                    with patch.object(video.VideoEncoder, "encode_frame", slightly_slow_encode), \
                            patch.object(video.VideoEncoder, "close", restore_on_reset):
                        sock, _ = self.start_host(desktop, version=6, pipeline=True)
                        self.assertEqual(session.receive(sock, 128), stream.READY_V6)
                        session.send(
                            sock,
                            json.dumps({"events": [], "frame": True, "codec": "h264", "fps": target_fps}).encode(),
                            session.MAX_INPUT,
                        )
                        decoder = video.VideoDecoder()
                        try:
                            # Receive Frame 1 without ACKing yet so Frame 2 hits byte rejection.
                            pkt1 = session.receive(sock, session.MAX_FRAME)
                            seq1, _ = stream.FRAME_HEADER.unpack_from(pkt1)
                            self.assertEqual(seq1, 1)
                            with decoder.decode(pkt1[stream.FRAME_HEADER.size:]):
                                pass
                            self.assertTrue(rejection_seen.wait(2.0), "test did not trigger single byte rejection")

                            # ACK Frame 1 to recover, drain 2 frames, then run continuous ACKs for 0.40 s.
                            last_seq = 1
                            session.send(sock, json.dumps({"events": [], "frame": False, "ack": last_seq}).encode(),
                                         session.MAX_INPUT)
                            for _ in range(2):
                                pkt = session.receive(sock, session.MAX_FRAME)
                                last_seq, _ = stream.FRAME_HEADER.unpack_from(pkt)
                                with decoder.decode(pkt[stream.FRAME_HEADER.size:]):
                                    pass
                                session.send(sock, json.dumps({"events": [], "frame": False, "ack": last_seq}).encode(),
                                             session.MAX_INPUT)

                            start_captures = desktop.fresh_count
                            t0 = time.monotonic()
                            received = 0
                            while time.monotonic() - t0 < 0.40:
                                pkt = session.receive(sock, session.MAX_FRAME)
                                last_seq, _ = stream.FRAME_HEADER.unpack_from(pkt)
                                with decoder.decode(pkt[stream.FRAME_HEADER.size:]) as img:
                                    self.assertEqual(img.size, (128, 72))
                                received += 1
                                session.send(sock, json.dumps({"events": [], "frame": False, "ack": last_seq}).encode(),
                                             session.MAX_INPUT)
                            elapsed = time.monotonic() - t0
                            captures = desktop.fresh_count - start_captures
                            max_expected = int(target_fps * elapsed) + 5
                            self.assertLessEqual(
                                received,
                                max_expected,
                                f"send rate exceeded {target_fps} fps cap after rejection: {received} in {elapsed:.3f}s",
                            )
                            self.assertLessEqual(
                                captures,
                                max_expected + 2,
                                f"capture rate exceeded {target_fps} fps cap after rejection: {captures} in {elapsed:.3f}s",
                            )
                            self.assertGreaterEqual(received, max(4, int(target_fps * elapsed * 0.5)))
                        finally:
                            decoder.close()
                            sock.shutdown(socket.SHUT_RDWR)
                            self.workers[-1].join(3)
                finally:
                    stream.MAX_IN_FLIGHT_BYTES = saved_budget
        self.assertEqual(self.errors, [])

    def test_continuous_ack_after_hot_switches_preserves_fps_cap_and_static_tail_does_not_burst(self):
        desktop = PipelinedVideoDesktop(width=1920, height=120, capture_delay=0.001)
        with patch.object(stream, "STATIC_HEARTBEAT_INTERVAL", 5.0):
            sock, _ = self.start_host(desktop, version=6, pipeline=True)
            client = session.Session(sock)
            try:
                for width, fps in ((1280, 30), (1920, 60), (1280, 30)):
                    client.set_resolution(width)
                    client.set_frame_rate(fps)
                    with client.exchange_image([]) as img:
                        self.assertEqual(img.width, width)

                # Settled at 30 fps: continuous ACKs for 0.40 s must respect 30 fps pacing.
                start_captures = desktop.fresh_count
                t0 = time.monotonic()
                received = 0
                while time.monotonic() - t0 < 0.40:
                    with client.exchange_image([]) as img:
                        self.assertEqual(img.width, 1280)
                        received += 1
                elapsed = time.monotonic() - t0
                captures = desktop.fresh_count - start_captures
                max_expected = int(30 * elapsed) + 5
                self.assertLessEqual(received, max_expected, f"30fps runaway after hot switch: {received}/{elapsed:.3f}s")
                self.assertLessEqual(captures, max_expected + 2, f"30fps capture runaway: {captures}/{elapsed:.3f}s")

                # Stop desktop motion -> after draining in-flight frames, static screen must NOT burst repeats.
                with desktop.condition:
                    desktop.static_after = desktop.fresh_count
                    repeats_before = desktop.repeat_count
                time.sleep(0.20)
                with desktop.condition:
                    self.assertEqual(desktop.repeat_count, repeats_before)
            finally:
                client.close()
                self.workers[-1].join(3)
        self.assertEqual(self.errors, [])

    def test_serial_mode_hot_switches_preserve_fps_cap_including_legacy_capture_image(self):
        from PIL import Image

        class LegacyImageDesktop:
            def __init__(self):
                self.captures = 0

            def capture_image(self, max_width=1920):
                self.captures += 1
                width = min(1920, max_width)
                height = max(2, int(round(width * 120 / 1920)))
                if height % 2:
                    height += 1
                color = ((self.captures * 29) % 256, 80, 140)
                return Image.new("RGB", (width, height), color)

            def apply(self, events):
                pass

            def release_inputs(self):
                pass

        for label, desktop in (
            ("capture_video", PipelinedVideoDesktop(width=1920, height=120, capture_delay=0.001)),
            ("legacy_capture_image", LegacyImageDesktop()),
        ):
            with self.subTest(desktop=label), patch.object(stream, "STATIC_HEARTBEAT_INTERVAL", 5.0):
                sock, _ = self.start_host(desktop, version=6, pipeline=False)
                client = session.Session(sock)
                try:
                    for width, fps in ((1280, 30), (1920, 60), (1280, 30)):
                        client.set_resolution(width)
                        client.set_frame_rate(fps)
                        with client.exchange_image([]) as img:
                            self.assertEqual(img.width, width)

                    start_captures = desktop.fresh_count if hasattr(desktop, "fresh_count") else desktop.captures
                    t0 = time.monotonic()
                    received = 0
                    while time.monotonic() - t0 < 0.35:
                        with client.exchange_image([]) as img:
                            self.assertEqual(img.width, 1280)
                            received += 1
                    elapsed = time.monotonic() - t0
                    end_captures = desktop.fresh_count if hasattr(desktop, "fresh_count") else desktop.captures
                    captures = end_captures - start_captures
                    max_expected = int(30 * elapsed) + 5
                    self.assertLessEqual(received, max_expected, f"{label} runaway: {received}/{elapsed:.3f}s")
                    self.assertLessEqual(captures, max_expected + 2, f"{label} capture runaway: {captures}/{elapsed:.3f}s")
                finally:
                    client.close()
                    self.workers[-1].join(3)
        self.assertEqual(self.errors, [])

    def test_early_capture_reanchors_deadline_without_stacking_stall(self):
        interval_30 = 1.0 / 30.0
        interval_60 = 1.0 / 60.0

        # Normal overshoot still corrects against previous deadline (no FPS drift).
        self.assertAlmostEqual(
            stream._next_capture_deadline(10.000, 10.003, interval_60),
            10.000 + interval_60,
        )
        # Real backpressure (>= interval late) resets to started + interval.
        self.assertAlmostEqual(
            stream._next_capture_deadline(10.000, 10.050, interval_60),
            10.050 + interval_60,
        )
        # First frame (previous <= 0) anchors to started + interval.
        self.assertAlmostEqual(
            stream._next_capture_deadline(0.0, 10.000, interval_30),
            10.000 + interval_30,
        )

        # Four rapid early captures (e.g. consecutive hot switches at 30fps)
        # must re-anchor to started + interval rather than stacking +4*interval.
        deadline = 10.000 + interval_30
        for started in (10.004, 10.008, 10.012, 10.016):
            deadline = stream._next_capture_deadline(deadline, started, interval_30)
            self.assertAlmostEqual(deadline, started + interval_30)
        # Next normal wait from 10.016 is exactly one interval (~33.3ms), not >100ms.
        self.assertLess(deadline - 10.016, interval_30 + 1e-6)

    def test_rapid_consecutive_hot_switches_do_not_stall_next_steady_frame(self):
        desktop = PipelinedVideoDesktop(width=1920, height=120, capture_delay=0.001)
        with patch.object(stream, "STATIC_HEARTBEAT_INTERVAL", 5.0):
            sock, _ = self.start_host(desktop, version=6, pipeline=True)
            client = session.Session(sock)
            try:
                # Establish initial 30fps stream so next_capture is ~33ms in the future.
                client.set_frame_rate(30)
                with client.exchange_image([]) as img:
                    self.assertEqual(img.width, 1920)

                # Four rapid consecutive hot switches before the 33ms deadline expires.
                for width, fps in ((1280, 30), (1920, 30), (1280, 30), (1920, 30)):
                    client.set_resolution(width)
                    client.set_frame_rate(fps)
                    with client.exchange_image([]) as img:
                        self.assertEqual(img.width, width)

                # Immediately measure the gap to the next two steady-state 30fps frames.
                # Without re-anchoring when started < previous, 4 early switches stack
                # ~133ms into the future causing an immediate >100ms stall.
                t_after_switch = time.monotonic()
                with client.exchange_image([]) as img:
                    self.assertEqual(img.width, 1920)
                first_steady_gap = time.monotonic() - t_after_switch
                self.assertLess(
                    first_steady_gap,
                    0.085,
                    f"post-hot-switch stall detected: {first_steady_gap * 1000:.1f}ms",
                )
            finally:
                client.close()
                self.workers[-1].join(3)
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
