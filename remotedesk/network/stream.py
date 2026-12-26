"""Full-duplex input with versioned image updates or H.264 video.

V4+ send fresh images/video within a decode-acknowledged window.
Older peers retain request/reply framing. Socket mode stays nonblocking so one
direction cannot change the other's timeout. Capture stays in its owning
thread; the independent control reader owns input injection and its lease.
"""

from collections import deque
from contextlib import suppress
from dataclasses import dataclass
import json
import math
import os
import select
import socket
import struct
import threading
import time

from remotedesk.network.session import MAX_FRAME, MAX_INPUT, check_events
from remotedesk.network.timing import FrameTimer
from remotedesk.network.rate import VideoRateControl
from remotedesk.network.video import validate_frame_rate

READY_V2 = b"remote-desktop/2 ready"
READY_V3 = b"remote-desktop/3 ready"
READY = b"remote-desktop/4 ready"
READY_V5 = b"remote-desktop/5 ready"
READY_V6 = b"remote-desktop/6 ready"
BUSY = b"remote-desktop/2 busy"
INPUT_LEASE = 3.0
CONTROL_IDLE = 20.0
TRANSFER_IDLE = 12.0
TRANSFER_TOTAL = 60.0
# The byte window includes the packet length and frame envelope. A frame larger
# than this budget is allowed only as the sole outstanding frame (<= MAX_FRAME).
MAX_IN_FLIGHT_FRAMES = 3
# At 60 fps four credits cover a 40 ms RTT plus encoding/decoding without
# expanding the byte budget. Higher-RTT healthy paths may scale up to 8 frames
# (still capped by MAX_IN_FLIGHT_BYTES); at 30 fps the three-credit limit applies.
MAX_IN_FLIGHT_FRAMES_60 = 4
MAX_IN_FLIGHT_FRAMES_60_HIGH_RTT = 8
MAX_IN_FLIGHT_BYTES = 512 * 1024
FRAME_INTERVAL = 0.1
# Keep static DXGI desktops below the viewer's 2 s staleness / input-freshness
# threshold without inflating real new-frame FPS.
STATIC_HEARTBEAT_INTERVAL = 0.5
DXGI_WAIT_SLICE_MS = 16
FRAME_HEADER = struct.Struct("!QH")  # sequence, requested resolution profile


@dataclass
class _PendingVideoFrame:
    captured: object
    width: int
    frame_rate: int
    started_at: float
    wait_s: float
    config_gen: int
    submit_gen: int


def _pace_capture_anchor(capture_started, wait_s, capture_finished):
    """Anchor capture pacing to when the frame became available, not grab/convert end."""
    return min(capture_finished, capture_started + max(0.0, wait_s))


def _dxgi_slice_timeout_ms(now, last_sent_at, need_heartbeat):
    if need_heartbeat:
        return 0 if last_sent_at is not None else DXGI_WAIT_SLICE_MS
    if last_sent_at is None:
        return DXGI_WAIT_SLICE_MS
    remaining_s = STATIC_HEARTBEAT_INTERVAL - (now - last_sent_at)
    if remaining_s <= 0:
        return DXGI_WAIT_SLICE_MS
    return min(DXGI_WAIT_SLICE_MS, max(1, math.ceil(remaining_s * 1000.0)))


class _StreamStats:
    """Track 5-second separated timing and real-vs-repeat frame counters."""

    def __init__(self, now=None):
        self.reset(time.monotonic() if now is None else now)

    def reset(self, now):
        self.report_at = now
        self.sent_frames = 0
        self.new_frames = 0
        self.seed_frames = 0
        self.repeat_frames = 0
        self.dropped_unencoded = 0
        self.sent_bytes = 0
        self.grab_s = 0.0
        self.convert_s = 0.0
        self.encode_s = 0.0
        self.send_s = 0.0
        self.wait_s = 0.0
        self.backend = ""
        self.tracks_freshness = False

    def add_wait(self, wait_s):
        if wait_s > 0:
            self.wait_s += wait_s

    def add_dropped_unencoded(self, wait_s=0.0):
        self.dropped_unencoded += 1
        if wait_s > 0:
            self.wait_s += wait_s

    def record_frame(self, *, now, payload_bytes, fresh, backend, tracks_freshness,
                     grab_s, convert_s, encode_s, send_s, wait_s, seed=False):
        self.sent_frames += 1
        if fresh:
            self.new_frames += 1
            if seed:
                self.seed_frames += 1
        else:
            self.repeat_frames += 1
        self.sent_bytes += payload_bytes
        if not seed:
            self.grab_s += max(0.0, grab_s)
            self.convert_s += max(0.0, convert_s)
        self.encode_s += max(0.0, encode_s)
        self.send_s += max(0.0, send_s)
        self.wait_s += max(0.0, wait_s)
        if backend:
            self.backend = backend
        self.tracks_freshness = self.tracks_freshness or bool(tracks_freshness)
        elapsed = now - self.report_at
        if elapsed < 5.0 or self.sent_frames <= 0:
            return None
        line = self.format_line(elapsed)
        self.reset(now)
        return line

    def format_line(self, elapsed):
        sent_fps = self.sent_frames / elapsed
        new_fps = self.new_frames / elapsed
        mbps = self.sent_bytes * 8 / elapsed / 1_000_000
        if self.tracks_freshness:
            timed_new = self.new_frames - self.seed_frames
            grab_ms = (self.grab_s * 1000 / timed_new) if timed_new > 0 else 0.0
            convert_ms = (self.convert_s * 1000 / timed_new) if timed_new > 0 else 0.0
        else:
            grab_ms = self.grab_s * 1000 / self.sent_frames
            convert_ms = self.convert_s * 1000 / self.sent_frames
        encode_ms = self.encode_s * 1000 / self.sent_frames
        send_ms = self.send_s * 1000 / self.sent_frames
        wait_ms = self.wait_s * 1000 / self.sent_frames
        notes = []
        if self.seed_frames:
            notes.append(f"首帧种子 {self.seed_frames}")
        if self.dropped_unencoded:
            notes.append(f"覆盖未编码 {self.dropped_unencoded}")
        suffix = ("，" + "，".join(notes)) if notes else ""
        label = self.backend.upper() if self.backend else "默认"
        if self.tracks_freshness:
            return (
                "画面统计（%s）：新画面 %.1f 帧/秒（总发送 %.1f，重复 %d%s），%.2f Mbps，"
                "截屏 %.1f ms，复制缩放色转 %.1f ms，编码 %.1f ms，发送 %.1f ms，等待 %.1f ms。"
                % (
                    label, new_fps, sent_fps, self.repeat_frames, suffix, mbps,
                    grab_ms, convert_ms, encode_ms, send_ms, wait_ms,
                )
            )
        extra = f"（覆盖未编码 {self.dropped_unencoded}）" if self.dropped_unencoded else ""
        return (
            "画面统计（%s）：发送 %.1f 帧/秒%s，%.2f Mbps，"
            "截屏 %.1f ms，复制缩放色转 %.1f ms，编码 %.1f ms，发送 %.1f ms，等待 %.1f ms。"
            % (
                label, sent_fps, extra, mbps,
                grab_ms, convert_ms, encode_ms, send_ms, wait_ms,
            )
        )


def _pipeline_enabled(desktop, pipeline):
    if pipeline is not None:
        return bool(pipeline)
    env = os.environ.get("REMOTEDESK_PIPELINE", "1").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    return callable(getattr(desktop, "capture_video", None))


def _next_capture_deadline(previous, started, interval):
    # Keep normal timer overshoot from accumulating into a lower frame rate.
    # After real backpressure, or after an early immediate capture (hot switch /
    # resend before previous), re-anchor instead of stacking intervals into the future.
    if previous <= 0 or started < previous or started - previous >= interval:
        return started + interval
    return previous + interval


def _wait(sock, writing, timeout):
    try:
        reads, writes, _ = select.select([] if writing else [sock], [sock] if writing else [], [], timeout)
        return bool(writes if writing else reads)
    except (ValueError, OSError) as error:
        raise ConnectionError("连接已关闭。") from error


def _read(sock, size, *, deadline, idle, tick=None, label="数据", cancelled=None):
    data = bytearray()
    last_progress = time.monotonic()
    while len(data) < size:
        if cancelled is not None and cancelled.is_set():
            raise EOFError("连接已关闭。")
        now = time.monotonic()
        if tick is not None:
            tick(now)
        remaining = min(deadline - now, idle - (now - last_progress))
        if remaining <= 0:
            raise TimeoutError(f"接收{label}超时（{len(data)}/{size} 字节）。")
        if not _wait(sock, False, min(0.2, remaining)):
            continue
        try:
            block = sock.recv(min(65536, size - len(data)))
        except (BlockingIOError, InterruptedError):
            continue
        if not block:
            raise EOFError(f"对端已断开连接（{label} {len(data)}/{size} 字节）。")
        data.extend(block)
        last_progress = time.monotonic()
    return bytes(data)


def read_packet(sock, limit, *, idle=TRANSFER_IDLE, total=TRANSFER_TOTAL, tick=None, label="数据", cancelled=None):
    deadline = time.monotonic() + total
    header = _read(sock, 4, deadline=deadline, idle=idle, tick=tick, label=label + "长度", cancelled=cancelled)
    size, = struct.unpack("!I", header)
    if not 0 < size <= limit:
        raise ValueError("远程桌面数据包长度无效。")
    return _read(sock, size, deadline=deadline, idle=idle, tick=tick, label=label, cancelled=cancelled)


def write_packet(sock, payload, limit, *, idle=TRANSFER_IDLE, total=TRANSFER_TOTAL, cancelled=None):
    if not 0 < len(payload) <= limit:
        raise ValueError("远程桌面数据包长度无效。")
    data = memoryview(struct.pack("!I", len(payload)) + payload)
    started = last_progress = time.monotonic()
    sent = 0
    while sent < len(data):
        if cancelled is not None and cancelled.is_set():
            raise EOFError("连接已关闭。")
        now = time.monotonic()
        remaining = min(total - (now - started), idle - (now - last_progress))
        if remaining <= 0:
            raise TimeoutError(f"发送画面或指令超时（{sent}/{len(data)} 字节）。")
        if not _wait(sock, True, min(0.2, remaining)):
            continue
        try:
            count = sock.send(data[sent:sent + 65536])
        except (BlockingIOError, InterruptedError):
            continue
        if count == 0:
            raise EOFError("对端已断开连接。")
        sent += count
        last_progress = time.monotonic()


def _shutdown(sock):
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _configure(sock):
    sock.setblocking(False)
    if sock.family in (socket.AF_INET, socket.AF_INET6):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with suppress(OSError, AttributeError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for option, value in (("TCP_KEEPIDLE", 15), ("TCP_KEEPALIVE", 15), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, option):
                with suppress(OSError):
                    sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)


class StreamClient:
    """One receiver and a serialized, independent control writer."""

    def __init__(self, sock, *, version=4):
        self.sock = sock
        self.version = version
        _configure(self.sock)
        self._writer = threading.Lock()
        self._receiver = threading.Lock()
        self._closed = threading.Event()
        self._previous = None
        self._decoder = None
        self._video_decoder = None
        self._video_requested = False
        self.media_format = "图片"
        if version >= 5:
            from remotedesk.network.video import decoder_available
            self._video_requested = decoder_available()
        self._width = 1920
        self._frame_rate = 60 if version >= 6 else 30
        self._started = False
        self._received_sequence = 0

    def set_resolution(self, width):
        if type(width) is not int or width not in (1280, 1920):
            raise ValueError("画面宽度须为 1280 或 1920。")
        with self._writer:
            changed = self._width != width
            self._width = width
            if self.version >= 4 and self._started and changed:
                self._write_command({"events": [], "frame": False, "width": width})

    def set_frame_rate(self, frame_rate):
        frame_rate = validate_frame_rate(frame_rate)
        if self.version < 6:
            raise RuntimeError("请升级共享端以选择视频帧率。")
        with self._writer:
            changed = self._frame_rate != frame_rate
            self._frame_rate = frame_rate
            if self._started and changed:
                self._write_command({"events": [], "frame": False, "fps": frame_rate})

    def _write_command(self, command):
        if self._closed.is_set():
            raise ConnectionError("连接已关闭。")
        payload = json.dumps(command).encode("utf-8")
        write_packet(self.sock, payload, MAX_INPUT, idle=12, total=12, cancelled=self._closed)

    def _command(self, events, frame, *, ack=None):
        check_events(events)
        with self._writer:
            command = {"events": events, "frame": frame}
            if self.version >= 3 and frame:
                command["width"] = self._width
            if self.version >= 5 and frame and not self._started:
                command["codec"] = "h264" if self._video_requested else "tiles"
            if self.version >= 6 and frame and not self._started:
                command["fps"] = self._frame_rate
            if ack is not None:
                command["ack"] = ack
            self._write_command(command)
            if self.version >= 4 and frame:
                self._started = True

    def send_input(self, events):
        self._command(events, False)

    def exchange(self, events):
        if self.version >= 3:
            import io
            with self.exchange_image(events) as image:
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=75, subsampling=0)
                return output.getvalue()
        self._command(events, True)
        payload = read_packet(self.sock, MAX_FRAME + 1, label="桌面画面", cancelled=self._closed)
        if payload == b"U":
            if self._previous is None:
                raise ValueError("共享端尚未提供完整画面。")
            return self._previous
        if payload[:1] != b"J" or len(payload) == 1:
            raise ValueError("共享端返回了无效的画面格式。")
        self._previous = payload[1:]
        return self._previous

    def exchange_image(self, events):
        from remotedesk.network.tiles import TileDecoder
        check_events(events)
        with self._receiver:
            if self._closed.is_set():
                raise ConnectionError("连接已关闭。")
            if self._decoder is None:
                self._decoder = TileDecoder()
            if self.version < 3:
                return self._decoder.decode(b"J" + self.exchange(events))
            if self.version < 4:
                self._command(events, True)
                payload = read_packet(self.sock, MAX_FRAME + 1, label="桌面画面", cancelled=self._closed)
                return self._decoder.decode(payload)
            try:
                if not self._started:
                    self._command(events, True)
                elif events:
                    self.send_input(events)
                while True:
                    payload = read_packet(self.sock, MAX_FRAME + 1 + FRAME_HEADER.size,
                                          label="桌面画面", cancelled=self._closed)
                    if len(payload) <= FRAME_HEADER.size:
                        raise ValueError("共享端返回了无效的画面封装。")
                    sequence, width = FRAME_HEADER.unpack_from(payload)
                    if sequence != self._received_sequence + 1 or width not in (1280, 1920):
                        raise ValueError("共享端返回了无效的画面序号或宽度。")
                    body = payload[FRAME_HEADER.size:]
                    if body[:1] == b"H":
                        if self.version < 5 or not self._video_requested:
                            raise ValueError("共享端发送了未协商的视频格式。")
                        if self._video_decoder is None:
                            from remotedesk.network.video import VideoDecoder
                            self._video_decoder = VideoDecoder()
                        image = self._video_decoder.decode(body)
                        self.media_format = "H.264 · 4:4:4"
                    else:
                        image = self._decoder.decode(body)
                        self.media_format = "图片"
                    try:
                        # Decode every delta in order, including buffered images
                        # from the old profile. Only validated images free credit.
                        self._command([], False, ack=sequence)
                        self._received_sequence = sequence
                    except BaseException:
                        image.close()
                        raise
                    if width == self._width:
                        return image
                    image.close()
            except BaseException:
                _shutdown(self.sock)
                raise

    def close(self):
        self._closed.set()
        _shutdown(self.sock)
        # Shutdown interrupts a reader or ACK writer before waiting for its
        # decoder, so cross-thread cancellation cannot strand this lock.
        with self._receiver:
            if self._decoder is not None:
                self._decoder.close()
                self._decoder = None
            if self._video_decoder is not None:
                self._video_decoder.close()
                self._video_decoder = None


def serve_stream(conn, desktop, *, version=4, pipeline=None):
    """Serve one authorized client. The caller owns Desktop's lifetime."""
    if version >= 3 and not callable(getattr(desktop, "capture_image", None)):
        raise RuntimeError("共享端缺少新版屏幕采集组件，请重新安装完整版本。")
    _configure(conn)
    greeting = (READY_V6 if version >= 6 else READY_V5 if version >= 5 else
                READY if version >= 4 else READY_V3 if version >= 3 else READY_V2)
    write_packet(conn, greeting, 128, idle=12, total=12)
    if version < 3 and hasattr(desktop, "reset_stream"):
        desktop.reset_stream(minimum_width=1280)
    stopped = threading.Event()
    requested = threading.Event()
    failures = []
    last_command = time.monotonic()
    requested_width = 1920
    request_lock = threading.Condition()
    streaming = False
    requested_codec = "tiles"
    requested_frame_rate = 60 if version >= 6 else 30
    outstanding = deque()
    outstanding_bytes = 0
    last_sequence = last_ack = 0
    drain_window = False
    rate_control = VideoRateControl()
    config_gen = 0
    submitted_config_gen = -1
    submit_gen = 0
    resend_target_gen = 0
    last_sent_at = None
    last_sent_submit_gen = 0
    last_sent_config_gen = -1

    def release_if_expired(now):
        if now - last_command >= INPUT_LEASE and desktop.has_held_input:
            desktop.apply([{"type": "release"}])
            print("控制心跳延迟，已释放按键和鼠标；继续等待连接恢复。", flush=True)

    def controls():
        nonlocal last_command, requested_width, streaming, outstanding_bytes, last_ack, requested_codec, requested_frame_rate, config_gen
        try:
            while not stopped.is_set():
                raw = read_packet(conn, MAX_INPUT, idle=CONTROL_IDLE, total=CONTROL_IDLE,
                                  tick=release_if_expired, label="控制指令", cancelled=stopped)
                command = json.loads(raw)
                allowed = {"events", "frame", "width", "ack"} if version >= 4 else {"events", "frame", "width"}
                if version >= 5:
                    allowed.add("codec")
                if version >= 6:
                    allowed.add("fps")
                if (type(command) is not dict or not {"events", "frame"} <= set(command)
                        or not set(command) <= allowed or type(command["frame"]) is not bool):
                    raise ValueError("控制指令格式无效。")
                if "codec" in command:
                    if streaming or not command["frame"] or command["codec"] not in ("h264", "tiles"):
                        raise ValueError("视频格式只能在首次画面请求中协商。")
                    requested_codec = command["codec"]
                width = command.get("width", 1920)
                if (type(width) is not int or width not in (1280, 1920)
                        or ("width" in command and (version < 3 or (version < 4 and not command["frame"])))):
                    raise ValueError("画面宽度指令无效。")
                if "fps" in command:
                    validate_frame_rate(command["fps"])
                check_events(command["events"])
                if "ack" in command:
                    with request_lock:
                        if type(command["ack"]) is not int or not last_ack < command["ack"] <= last_sequence:
                            raise ValueError("画面确认序号无效。")
                desktop.apply(command["events"])
                last_command = time.monotonic()
                with request_lock:
                    if "ack" in command:
                        last_ack = command["ack"]
                        while outstanding and outstanding[0][0] <= last_ack:
                            _, size, sent_at = outstanding.popleft()
                            outstanding_bytes -= size
                            if video:
                                rate_control.acknowledge(last_command - sent_at, last_command)
                    if version >= 4:
                        if "width" in command and requested_width != width:
                            requested_width = width
                            config_gen += 1
                        if "fps" in command and requested_frame_rate != command["fps"]:
                            requested_frame_rate = command["fps"]
                            config_gen += 1
                        streaming = streaming or command["frame"]
                        request_lock.notify_all()
                    elif command["frame"]:
                        requested_width = width
                        requested.set()
        except EOFError:
            pass
        except Exception as error:
            if not stopped.is_set():
                failures.append(error)
        finally:
            stopped.set()
            with request_lock:
                request_lock.notify_all()
            _shutdown(conn)
            with suppress(Exception):
                desktop.apply([{"type": "release"}])

    reader = threading.Thread(target=controls, name="desktop-controls", daemon=True)
    encoder = None
    if version >= 3:
        from remotedesk.network.tiles import TileEncoder
        encoder = TileEncoder()
    frame_timer = FrameTimer()
    reader.start()
    previous = None
    phase = "等待画面请求"
    next_capture = 0.0
    codec_selected = False
    video = False
    stats = _StreamStats()
    applied_bitrate = rate_control.bitrate
    encoder_thread = None
    encoder_failures = []
    capture_failed = False

    def _frame_limit():
        if video and requested_frame_rate == 60:
            return rate_control.frame_window(MAX_IN_FLIGHT_FRAMES_60, MAX_IN_FLIGHT_FRAMES_60_HIGH_RTT, 60)
        return MAX_IN_FLIGHT_FRAMES

    def _capture_video_candidate(width, *, timeout_ms, allow_repeat):
        if callable(getattr(desktop, "capture_video", None)):
            return desktop.capture_video(max_width=width, timeout_ms=timeout_ms, allow_repeat=allow_repeat)
        t0 = time.monotonic()
        if callable(getattr(desktop, "capture_video_frame", None)):
            frame = desktop.capture_video_frame(max_width=width)
            is_image = False
        else:
            frame = desktop.capture_image(max_width=width)
            is_image = True
        elapsed = max(0.0, time.monotonic() - t0)
        from remotedesk.host.desktop import CapturedVideoFrame
        return CapturedVideoFrame(
            frame=frame,
            width=frame.width,
            height=frame.height,
            fresh=True,
            backend=getattr(desktop, "capture_backend", "") or ("mss" if not is_image else "image"),
            tracks_freshness=False,
            wait_s=0.0,
            grab_s=elapsed,
            convert_s=0.0,
        )

    def _run_video_pipeline():
        nonlocal phase, next_capture, last_sent_at, last_sent_submit_gen, last_sent_config_gen
        nonlocal last_sequence, outstanding_bytes, drain_window, applied_bitrate, encoder_thread
        nonlocal submit_gen, submitted_config_gen, resend_target_gen, capture_failed
        pending_slot = None
        encoder_busy = False
        encoder_sending = False
        capture_done = False

        def _close_unencoded(item):
            frame_obj = item.captured.frame
            if hasattr(frame_obj, "close") and not hasattr(frame_obj, "planes"):
                with suppress(Exception):
                    frame_obj.close()

        def _encode_send_worker():
            nonlocal pending_slot, encoder_busy, encoder_sending
            nonlocal last_sequence, outstanding_bytes, drain_window, applied_bitrate
            nonlocal last_sent_at, last_sent_submit_gen, last_sent_config_gen, resend_target_gen
            worker_phase = "等待编码画面"
            try:
                while True:
                    with request_lock:
                        while not stopped.is_set() and not capture_done and pending_slot is None:
                            request_lock.wait(0.2)
                        if stopped.is_set() or (capture_done and pending_slot is None):
                            break
                        item = pending_slot
                        pending_slot = None
                        encoder_busy = True
                        frame_limit = _frame_limit()
                        if not outstanding:
                            drain_window = False
                        can_admit = (
                            len(outstanding) < frame_limit
                            and outstanding_bytes < MAX_IN_FLIGHT_BYTES
                            and (not drain_window or not outstanding)
                        )
                        bitrate = rate_control.bitrate
                        target_rate = requested_frame_rate
                        request_lock.notify_all()

                    if not can_admit:
                        _close_unencoded(item)
                        with request_lock:
                            # Require at least one newer submission once credit frees,
                            # without polling or polluting the H.264 reference chain.
                            resend_target_gen = max(resend_target_gen, item.submit_gen + 1)
                            encoder_busy = False
                            request_lock.notify_all()
                        continue

                    try:
                        encoder.set_frame_rate(target_rate)
                        encoder.set_bitrate(bitrate)
                        if bitrate != applied_bitrate:
                            print("根据画面接收耗时调整视频码率上限：%.1f Mbps。" %
                                  (bitrate / 1_000_000), flush=True)
                            applied_bitrate = bitrate

                        worker_phase = "编码桌面画面"
                        encode_started = time.monotonic()
                        frame_obj = item.captured.frame
                        if hasattr(frame_obj, "planes"):
                            payload = encoder.encode_frame(frame_obj)
                        else:
                            payload = encoder.encode(frame_obj)
                        encoded_at = time.monotonic()
                        encode_s = max(0.0, encoded_at - encode_started)
                    finally:
                        _close_unencoded(item)

                    wire_size = 4 + FRAME_HEADER.size + len(payload)
                    with request_lock:
                        frame_limit = _frame_limit()
                        if stopped.is_set():
                            sequence = None
                        elif len(outstanding) >= frame_limit:
                            sequence = None
                        elif outstanding and outstanding_bytes + wire_size > MAX_IN_FLIGHT_BYTES:
                            drain_window = True
                            sequence = None
                        else:
                            last_sequence += 1
                            sequence = last_sequence
                            outstanding.append((sequence, wire_size, encoded_at))
                            outstanding_bytes += wire_size
                            encoder_sending = True
                    if sequence is None:
                        del payload
                        encoder.close()
                        with request_lock:
                            resend_target_gen = max(resend_target_gen, item.submit_gen + 1)
                            encoder_busy = False
                            encoder_sending = False
                            request_lock.notify_all()
                        continue

                    worker_phase = "发送桌面画面"
                    send_wait_started = time.monotonic()
                    while not stopped.is_set() and not _wait(conn, True, 0.2):
                        if time.monotonic() - send_wait_started >= TRANSFER_IDLE:
                            raise TimeoutError("发送缓冲区持续拥塞，等待发送空间超时。")
                    send_space_wait_s = max(0.0, time.monotonic() - send_wait_started)
                    if stopped.is_set():
                        del payload
                        with request_lock:
                            encoder_busy = False
                            encoder_sending = False
                            request_lock.notify_all()
                        break

                    send_started = time.monotonic()
                    packet = FRAME_HEADER.pack(sequence, item.width) + payload
                    write_packet(conn, packet, MAX_FRAME + 1 + FRAME_HEADER.size, cancelled=stopped)
                    finished = time.monotonic()
                    send_s = max(0.0, finished - send_started)

                    log_line = None
                    with request_lock:
                        last_sent_at = finished
                        if item.submit_gen > last_sent_submit_gen:
                            last_sent_submit_gen = item.submit_gen
                        if item.config_gen > last_sent_config_gen:
                            last_sent_config_gen = item.config_gen
                        if (resend_target_gen and last_sent_submit_gen >= resend_target_gen
                                and last_sent_config_gen >= config_gen):
                            resend_target_gen = 0
                        log_line = stats.record_frame(
                            now=finished,
                            payload_bytes=len(packet),
                            fresh=item.captured.fresh,
                            backend=item.captured.backend,
                            tracks_freshness=item.captured.tracks_freshness,
                            grab_s=item.captured.grab_s,
                            convert_s=item.captured.convert_s,
                            encode_s=encode_s,
                            send_s=send_s,
                            wait_s=item.wait_s + send_space_wait_s,
                            seed=getattr(item.captured, "seed", False),
                        )
                        encoder_busy = False
                        encoder_sending = False
                        request_lock.notify_all()
                    if log_line:
                        print(log_line, flush=True)
                    if finished - item.started_at >= 1.0 and item.captured.fresh:
                        print("慢帧：截屏 %.2f 秒，转换 %.2f 秒，编码 %.2f 秒，发送 %.2f 秒，%d 字节。" %
                              (item.captured.grab_s, item.captured.convert_s, encode_s, send_s, len(packet)),
                              flush=True)
                    del payload, packet, item
                    worker_phase = "等待编码画面"
            except Exception as error:
                if not stopped.is_set():
                    encoder_failures.append((worker_phase, error))
            finally:
                stopped.set()
                with request_lock:
                    encoder_busy = False
                    encoder_sending = False
                    if pending_slot is not None:
                        _close_unencoded(pending_slot)
                        pending_slot = None
                    request_lock.notify_all()
                _shutdown(conn)
                encoder.close()

        worker = threading.Thread(target=_encode_send_worker, name="desktop-encoder", daemon=True)
        worker.start()
        encoder_thread = worker
        try:
            while not stopped.is_set():
                wait_started = time.monotonic()
                with request_lock:
                    while not stopped.is_set():
                        frame_timer.set_rate(requested_frame_rate)
                        frame_limit = _frame_limit()
                        if not outstanding:
                            drain_window = False
                        in_flight = len(outstanding) + (1 if encoder_busy else 0)
                        slot_blocks = pending_slot is not None and (
                            not encoder_busy or encoder_sending or in_flight + 1 >= frame_limit
                        )
                        available = (
                            streaming
                            and not drain_window
                            and not encoder_sending
                            and in_flight < frame_limit
                            and outstanding_bytes < MAX_IN_FLIGHT_BYTES
                            and not slot_blocks
                        )
                        if available:
                            now = time.monotonic()
                            delay = next_capture - now
                            # Each rejection or config change permits at most ONE immediate
                            # capture bypass; once submitted, normal 30/60 pacing resumes.
                            immediate_resend = submit_gen < resend_target_gen
                            immediate_config = submit_gen > 0 and submitted_config_gen < config_gen
                            if delay <= 0 or immediate_resend or immediate_config:
                                width = requested_width
                                frame_rate = requested_frame_rate
                                snap_config_gen = config_gen
                                busy_now = encoder_busy
                                has_slot = pending_slot is not None
                                sent_at_snap = last_sent_at
                                urgent_snap = (
                                    submit_gen == 0
                                    or immediate_resend
                                    or submitted_config_gen < config_gen
                                )
                                break
                            request_lock.wait(min(0.2, delay))
                        else:
                            request_lock.wait(0.2)
                if stopped.is_set():
                    break
                loop_wait_s = max(0.0, time.monotonic() - wait_started)
                interval = 1.0 / frame_rate
                now = time.monotonic()
                heartbeat_due = sent_at_snap is not None and (now - sent_at_snap) >= STATIC_HEARTBEAT_INTERVAL
                need_heartbeat = (not busy_now and not has_slot) and (urgent_snap or heartbeat_due)
                timeout_ms = _dxgi_slice_timeout_ms(now, sent_at_snap, need_heartbeat)

                phase = "采集桌面"
                cap_t0 = time.monotonic()
                captured = _capture_video_candidate(width, timeout_ms=timeout_ms, allow_repeat=need_heartbeat)
                cap_t1 = time.monotonic()
                if captured is None:
                    with request_lock:
                        stats.add_wait(loop_wait_s + max(0.0, cap_t1 - cap_t0))
                    next_capture = 0.0
                    continue

                total_wait_s = loop_wait_s + captured.wait_s
                pace_anchor = _pace_capture_anchor(cap_t0, captured.wait_s, cap_t1)
                next_capture = _next_capture_deadline(next_capture, pace_anchor, interval)
                with request_lock:
                    if stopped.is_set():
                        if hasattr(captured.frame, "close") and not hasattr(captured.frame, "planes"):
                            with suppress(Exception):
                                captured.frame.close()
                        break
                    submit_gen += 1
                    if snap_config_gen > submitted_config_gen:
                        submitted_config_gen = snap_config_gen
                    item = _PendingVideoFrame(
                        captured=captured,
                        width=width,
                        frame_rate=frame_rate,
                        started_at=cap_t0,
                        wait_s=total_wait_s,
                        config_gen=snap_config_gen,
                        submit_gen=submit_gen,
                    )
                    if pending_slot is not None:
                        _close_unencoded(pending_slot)
                        stats.add_dropped_unencoded(pending_slot.wait_s)
                    pending_slot = item
                    request_lock.notify_all()
                phase = "等待画面请求"
        except BaseException:
            if not stopped.is_set():
                capture_failed = True
            raise
        finally:
            # Cancel & unblock any congested socket write before joining encoder_thread.
            stopped.set()
            with request_lock:
                capture_done = True
                request_lock.notify_all()
            _shutdown(conn)
            encoder_thread.join()
            encoder_thread = None

    try:
        while not stopped.is_set():
            wait_started = time.monotonic()
            if version >= 4:
                with request_lock:
                    while not stopped.is_set():
                        frame_timer.set_rate(requested_frame_rate if video else 30)
                        frame_limit = _frame_limit()
                        if not outstanding:
                            drain_window = False
                        available = (streaming and len(outstanding) < frame_limit
                                     and outstanding_bytes < MAX_IN_FLIGHT_BYTES
                                     and (not drain_window or not outstanding))
                        delay = next_capture - time.monotonic()
                        immediate_resend = video and (submit_gen < resend_target_gen)
                        immediate_config = (
                            video and submit_gen > 0 and submitted_config_gen < config_gen
                        )
                        if available and (delay <= 0 or immediate_resend or immediate_config):
                            break
                        request_lock.wait(min(0.2, delay) if available and delay > 0 else 0.2)
                if stopped.is_set():
                    break
                # Do not capture ahead while the previous write is stalled or
                # the socket has no send space. Input has its own reader.
                send_wait_started = time.monotonic()
                while not stopped.is_set() and not _wait(conn, True, 0.2):
                    if time.monotonic() - send_wait_started >= TRANSFER_IDLE:
                        raise TimeoutError("发送缓冲区持续拥塞，等待发送空间超时。")
                with request_lock:
                    width = requested_width
                    frame_rate = requested_frame_rate
                    snap_config_gen = config_gen
                    bitrate = rate_control.bitrate
                    if not outstanding:
                        drain_window = False
                    sent_at_snap = last_sent_at
                    urgent_snap = (
                        submit_gen == 0
                        or submit_gen < resend_target_gen
                        or submitted_config_gen < config_gen
                    )
            else:
                if not requested.wait(0.2):
                    continue
                with request_lock:
                    requested.clear()
                    width = requested_width
                    frame_rate = requested_frame_rate
                    snap_config_gen = config_gen
                    sent_at_snap = last_sent_at
                    urgent_snap = False
            if stopped.is_set():
                break
            loop_wait_s = max(0.0, time.monotonic() - wait_started)
            if version >= 5 and not codec_selected:
                if requested_codec == "h264":
                    from remotedesk.network.video import VideoEncoder, encoder_available
                    if encoder_available():
                        encoder.close()
                        encoder = VideoEncoder(frame_rate=frame_rate)
                        video = True
                codec_selected = True
                print(f"画面传输：H.264 4:4:4，最高 {frame_rate} 帧/秒，保留所选分辨率。" if video else
                      "画面传输：图片兼容模式，最高 10 帧/秒。", flush=True)
                if video and _pipeline_enabled(desktop, pipeline):
                    _run_video_pipeline()
                    break
            if video:
                encoder.set_frame_rate(frame_rate)
                encoder.set_bitrate(bitrate)
                if bitrate != applied_bitrate:
                    print("根据画面接收耗时调整视频码率上限：%.1f Mbps。" %
                          (bitrate / 1_000_000), flush=True)
                    applied_bitrate = bitrate
            frame_timer.set_rate(frame_rate if video else 30)
            phase = "采集桌面"
            started = time.monotonic()
            interval = 1 / frame_rate if video else FRAME_INTERVAL
            grab_s = convert_s = capture_wait_s = 0.0
            fresh = True
            seed_frame = False
            backend_name = getattr(desktop, "capture_backend", "") or ""
            tracks_freshness = False
            current_submit_gen = 0
            if video and callable(getattr(desktop, "capture_video", None)):
                heartbeat_due = sent_at_snap is not None and (started - sent_at_snap) >= STATIC_HEARTBEAT_INTERVAL
                need_heartbeat = urgent_snap or heartbeat_due
                timeout_ms = _dxgi_slice_timeout_ms(started, sent_at_snap, need_heartbeat)
                captured_info = desktop.capture_video(
                    max_width=width, timeout_ms=timeout_ms, allow_repeat=need_heartbeat
                )
                captured = time.monotonic()
                if captured_info is None:
                    stats.add_wait(loop_wait_s + max(0.0, captured - started))
                    next_capture = 0.0
                    continue
                with request_lock:
                    submit_gen += 1
                    current_submit_gen = submit_gen
                    if snap_config_gen > submitted_config_gen:
                        submitted_config_gen = snap_config_gen
                grab_s = captured_info.grab_s
                convert_s = captured_info.convert_s
                capture_wait_s = captured_info.wait_s
                fresh = captured_info.fresh
                seed_frame = getattr(captured_info, "seed", False)
                backend_name = captured_info.backend
                tracks_freshness = captured_info.tracks_freshness
                pace_anchor = _pace_capture_anchor(started, capture_wait_s, captured)
                next_capture = _next_capture_deadline(next_capture, pace_anchor, interval)
                payload = encoder.encode_frame(captured_info.frame)
                del captured_info
            elif video and callable(getattr(desktop, "capture_video_frame", None)):
                next_capture = _next_capture_deadline(next_capture, started, interval)
                frame = desktop.capture_video_frame(max_width=width)
                captured = time.monotonic()
                with request_lock:
                    submit_gen += 1
                    current_submit_gen = submit_gen
                    if snap_config_gen > submitted_config_gen:
                        submitted_config_gen = snap_config_gen
                grab_s = max(0.0, captured - started)
                payload = encoder.encode_frame(frame)
                del frame
            elif encoder is not None:
                next_capture = _next_capture_deadline(next_capture, started, interval)
                with desktop.capture_image(max_width=width) as frame:
                    captured = time.monotonic()
                    if video:
                        with request_lock:
                            submit_gen += 1
                            current_submit_gen = submit_gen
                            if snap_config_gen > submitted_config_gen:
                                submitted_config_gen = snap_config_gen
                    grab_s = max(0.0, captured - started)
                    payload = encoder.encode(frame)
            else:
                next_capture = _next_capture_deadline(next_capture, started, interval)
                frame = desktop.frame()
                payload = b"U" if frame == previous else b"J" + frame
                captured = time.monotonic()
                grab_s = max(0.0, captured - started)
            encoded = time.monotonic()
            encode_s = max(0.0, encoded - captured)
            if version >= 4:
                wire_size = 4 + FRAME_HEADER.size + len(payload)
                with request_lock:
                    frame_limit = _frame_limit()
                    if len(outstanding) >= frame_limit:
                        # The reader can lower 60 -> 30 while capture/encoding
                        # is running. Do not reserve a fourth frame afterward.
                        sequence = None
                    elif outstanding and outstanding_bytes + wire_size > MAX_IN_FLIGHT_BYTES:
                        drain_window = True
                        sequence = None
                    else:
                        # Reserve before writing: the peer may decode and ACK
                        # the last bytes before write_packet returns here.
                        last_sequence += 1
                        sequence = last_sequence
                        outstanding.append((sequence, wire_size, encoded))
                        outstanding_bytes += wire_size
                if sequence is None:
                    # Encoded length is unknowable before capture. Never keep
                    # an unsent old image while waiting for byte credit, and
                    # reset its unsent delta base before the next fresh capture.
                    del payload
                    encoder.close()
                    if video and current_submit_gen > 0:
                        with request_lock:
                            resend_target_gen = max(resend_target_gen, current_submit_gen + 1)
                    continue
                payload = FRAME_HEADER.pack(sequence, width) + payload
            phase = "发送桌面画面"
            write_packet(conn, payload, MAX_FRAME + 1 + (FRAME_HEADER.size if version >= 4 else 0),
                         cancelled=stopped)
            finished = time.monotonic()
            send_s = max(0.0, finished - encoded)
            if version >= 5:
                with request_lock:
                    last_sent_at = finished
                    if current_submit_gen > last_sent_submit_gen:
                        last_sent_submit_gen = current_submit_gen
                    if snap_config_gen > last_sent_config_gen:
                        last_sent_config_gen = snap_config_gen
                    if (resend_target_gen and last_sent_submit_gen >= resend_target_gen
                            and last_sent_config_gen >= config_gen):
                        resend_target_gen = 0
                    log_line = stats.record_frame(
                        now=finished,
                        payload_bytes=len(payload),
                        fresh=fresh,
                        backend=backend_name,
                        tracks_freshness=tracks_freshness,
                        grab_s=grab_s,
                        convert_s=convert_s,
                        encode_s=encode_s,
                        send_s=send_s,
                        wait_s=loop_wait_s + capture_wait_s,
                        seed=seed_frame,
                    )
                if log_line:
                    print(log_line, flush=True)
            if version < 3 and hasattr(desktop, "frame_transmitted"):
                desktop.frame_transmitted(payload != b"U")
            if finished - started >= 1 and fresh:
                print("慢帧：截屏 %.2f 秒，转换 %.2f 秒，编码 %.2f 秒，发送 %.2f 秒，%d 字节。" %
                      (grab_s, convert_s, encode_s, send_s, len(payload)), flush=True)
            if encoder is None:
                previous = frame
            del payload
            phase = "等待画面请求"
        if encoder_failures:
            fail_phase, fail_error = encoder_failures[0]
            if isinstance(fail_error, (OSError, EOFError)):
                raise type(fail_error)(f"{fail_phase}失败：{fail_error}") from fail_error
            raise RuntimeError(f"{fail_phase}失败：{fail_error}") from fail_error
    except (OSError, EOFError) as error:
        if capture_failed:
            raise type(error)(f"{phase}失败：{error}") from error
        if encoder_failures:
            raise
        if not stopped.is_set():
            raise type(error)(f"{phase}失败：{error}") from error
    except Exception as error:
        if capture_failed:
            raise RuntimeError(f"{phase}失败：{error}") from error
        if encoder_failures:
            raise
        raise RuntimeError(f"{phase}失败：{error}") from error
    finally:
        frame_timer.close()
        stopped.set()
        with request_lock:
            request_lock.notify_all()
        _shutdown(conn)
        if encoder_thread is not None:
            encoder_thread.join()
        # Never let a replacement desktop overlap a reader still applying input.
        reader.join()
        if encoder is not None:
            encoder.close()
    if failures:
        error = failures[0]
        raise RuntimeError(f"接收控制指令失败：{error}") from error
