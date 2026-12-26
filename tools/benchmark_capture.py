r"""Reproducible host capture + convert + H.264 4:4:4 benchmark.

Run on Windows from a source checkout (or copy this script alongside the
installed runtime\python.exe with PYTHONPATH pointing to the install root;
the Windows installer does not bundle tools\):

    # Throughput benchmark (no per-frame pixel hashing overhead):
    .\.venv\Scripts\python.exe tools\benchmark_capture.py --backend dxgi --fps 60 --seconds 10 --output dxgi60.json
    .\.venv\Scripts\python.exe tools\benchmark_capture.py --backend mss  --fps 60 --seconds 10 --output mss60.json

    # Authenticity / duplicate-frame verification (active-pixel blake2b check,
    # especially for MSS which does not report OS present timestamps):
    .\.venv\Scripts\python.exe tools\benchmark_capture.py --backend dxgi --fps 60 --seconds 10 --verify-pixels --output dxgi60-verify.json
    .\.venv\Scripts\python.exe tools\benchmark_capture.py --backend mss  --fps 60 --seconds 10 --verify-pixels --output mss60-verify.json

For local non-display verification (macOS/Linux/CI), pass ``--synthetic``.
Synthetic runs are explicitly marked ``"synthetic": true`` and are not real
Windows measurements.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from remotedesk.host.desktop import CapturedVideoFrame, Desktop
from remotedesk.network.stream import (
    STATIC_HEARTBEAT_INTERVAL,
    _dxgi_slice_timeout_ms,
    _next_capture_deadline,
    _pace_capture_anchor,
)
from remotedesk.network.timing import FrameTimer
from remotedesk.network.video import DEFAULT_MAX_BITRATE, VideoEncoder


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def summarize_ms(values):
    if not values:
        return {"count": 0, "mean_ms": None, "p50_ms": None, "p95_ms": None, "max_ms": None}
    return {
        "count": len(values),
        "mean_ms": round(sum(values) / len(values) * 1000.0, 3),
        "p50_ms": round(percentile(values, 0.50) * 1000.0, 3),
        "p95_ms": round(percentile(values, 0.95) * 1000.0, 3),
        "max_ms": round(max(values) * 1000.0, 3),
    }


def frame_fingerprint(frame):
    """Hash active pixels only, excluding any row-alignment padding bytes."""
    digest = hashlib.blake2b(digest_size=16)
    for plane in frame.planes:
        view = memoryview(plane)
        active_w = plane.width
        height = plane.height
        line_size = plane.line_size
        if line_size == active_w:
            digest.update(view[:active_w * height])
        else:
            for row in range(height):
                offset = row * line_size
                digest.update(view[offset:offset + active_w])
    return digest.digest()


class _SyntheticCaptureDesktop:
    """In-memory BGR0 source for local pipeline/tool verification only."""

    def __init__(self, width, height, *, motion="moving", grab_ms=0.0, tracks_freshness=True):
        import av
        from av.video.reformatter import VideoReformatter

        self._width = width
        self._height = height
        self._motion = motion
        self._grab_s = grab_ms / 1000.0
        self._tracks_freshness = tracks_freshness
        self._raw = av.VideoFrame(width, height, "bgr0")
        self._reformatter = VideoReformatter()
        self._cached_yuv = None
        self._cached_size = None
        self._counter = 0
        self._fill_base()

    def _fill_base(self):
        plane = self._raw.planes[0]
        row = bytes([40, 70, 120, 0]) * self._width
        view = memoryview(plane)
        stride = self._width * 4
        for y in range(self._height):
            offset = y * plane.line_size
            view[offset:offset + stride] = row

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._raw = None
        self._cached_yuv = None
        self._reformatter = None

    @property
    def capture_backend(self):
        return "synthetic"

    @property
    def monitor(self):
        return {"left": 0, "top": 0, "width": self._width, "height": self._height}

    def _target_size(self, max_width):
        scale = min(1.0, max_width / self._width)
        return (max(1, int(self._width * scale)), max(1, int(self._height * scale)))

    def capture_video(self, max_width, *, timeout_ms=16, allow_repeat=True):
        size = self._target_size(max_width)
        if self._motion == "static" and self._counter > 0:
            if self._tracks_freshness:
                if not allow_repeat:
                    if timeout_ms > 0:
                        time.sleep(timeout_ms / 1000.0)
                    return None
                return CapturedVideoFrame(
                    frame=self._cached_yuv,
                    width=size[0],
                    height=size[1],
                    fresh=False,
                    backend="synthetic",
                    tracks_freshness=True,
                    wait_s=0.0,
                    grab_s=0.0,
                    convert_s=0.0,
                )
            # Untracked polling mode (models MSS): grabs identical pixels every call.
            t0 = time.monotonic()
            if self._grab_s > 0:
                time.sleep(self._grab_s)
            grab_s = time.monotonic() - t0
            t1 = time.monotonic()
            yuv = self._reformatter.reformat(
                self._raw, width=size[0], height=size[1], format="yuv444p", interpolation="BILINEAR",
            )
            convert_s = time.monotonic() - t1
            return CapturedVideoFrame(
                frame=yuv,
                width=size[0],
                height=size[1],
                fresh=True,
                backend="synthetic",
                tracks_freshness=False,
                wait_s=0.0,
                grab_s=grab_s,
                convert_s=convert_s,
            )

        t0 = time.monotonic()
        if self._grab_s > 0:
            time.sleep(self._grab_s)
        grab_s = time.monotonic() - t0

        t1 = time.monotonic()
        plane = self._raw.planes[0]
        view = memoryview(plane)
        band_y = (self._counter * 17) % max(1, self._height - 32)
        bar = bytes([(self._counter * 13) % 255, (self._counter * 29) % 255, 220, 0]) * min(320, self._width)
        for y in range(band_y, min(self._height, band_y + 32)):
            offset = y * plane.line_size
            view[offset:offset + len(bar)] = bar
        yuv = self._reformatter.reformat(
            self._raw, width=size[0], height=size[1], format="yuv444p", interpolation="BILINEAR",
        )
        convert_s = time.monotonic() - t1
        self._cached_yuv = yuv
        self._cached_size = size
        self._counter += 1
        return CapturedVideoFrame(
            frame=yuv,
            width=size[0],
            height=size[1],
            fresh=True,
            backend="synthetic",
            tracks_freshness=self._tracks_freshness,
            wait_s=0.0,
            grab_s=grab_s,
            convert_s=convert_s,
        )


@dataclass
class _SlotItem:
    captured: CapturedVideoFrame
    wait_s: float


def run_benchmark(args):
    previous_env = os.environ.get("REMOTEDESK_CAPTURE_BACKEND")
    if not args.synthetic:
        os.environ["REMOTEDESK_CAPTURE_BACKEND"] = args.backend
    frame_timer = FrameTimer()
    frame_timer.set_rate(args.fps)
    encoder = VideoEncoder(max_bitrate=DEFAULT_MAX_BITRATE, frame_rate=args.fps) if args.mode == "encode" else None
    interval = 1.0 / args.fps

    grab_times = []
    convert_times = []
    encode_times = []
    wait_times = []
    fingerprint_times = []
    emitted_times = []
    new_frame_times = []
    backend_fresh_frames = 0
    seed_frames = 0
    pixel_changed_frames = 0 if args.verify_pixels else None
    real_new_frames = 0
    repeat_frames = 0
    dropped_unencoded = 0
    keyframes = 0
    encoded_bytes = 0
    last_digest = None
    resolution = None
    backend_used = None
    tracks_freshness = False
    worker_errors = []

    def process_item(item):
        nonlocal backend_fresh_frames, seed_frames, pixel_changed_frames, real_new_frames
        nonlocal repeat_frames, keyframes, encoded_bytes, last_digest
        nonlocal resolution, backend_used, tracks_freshness

        captured = item.captured
        resolution = [captured.width, captured.height]
        backend_used = captured.backend
        tracks_freshness = tracks_freshness or bool(captured.tracks_freshness)
        is_seed = bool(getattr(captured, "seed", False))

        if encoder is not None:
            t_enc0 = time.monotonic()
            payload = encoder.encode_frame(captured.frame)
            encode_s = max(0.0, time.monotonic() - t_enc0)
            encode_times.append(encode_s)
            encoded_bytes += len(payload)
            if len(payload) >= 3 and (payload[2] & 1):
                keyframes += 1
        finished = time.monotonic()

        pixel_changed = None
        if args.verify_pixels:
            t_fp0 = time.monotonic()
            digest = frame_fingerprint(captured.frame)
            fingerprint_times.append(max(0.0, time.monotonic() - t_fp0))
            pixel_changed = (last_digest is None) or (digest != last_digest)
            last_digest = digest
            if pixel_changed:
                pixel_changed_frames += 1

        is_backend_fresh = bool(captured.fresh)
        if is_backend_fresh:
            backend_fresh_frames += 1
            if is_seed:
                seed_frames += 1
            else:
                grab_times.append(captured.grab_s)
                convert_times.append(captured.convert_s)

        if args.verify_pixels:
            is_real_new = is_backend_fresh and bool(pixel_changed)
        elif captured.tracks_freshness:
            is_real_new = is_backend_fresh
        else:
            is_real_new = None

        if is_real_new is True:
            real_new_frames += 1
            new_frame_times.append(finished)
        elif is_real_new is False:
            repeat_frames += 1

        emitted_times.append(finished)
        wait_times.append(item.wait_s + captured.wait_s)

    try:
        if args.synthetic:
            sw, sh = (int(part) for part in args.synthetic_size.lower().split("x", 1))
            desktop_ctx = _SyntheticCaptureDesktop(
                sw,
                sh,
                motion=args.synthetic_motion,
                grab_ms=args.synthetic_grab_ms,
                tracks_freshness=not getattr(args, "synthetic_untracked", False),
            )
        else:
            desktop_ctx = Desktop()

        with desktop_ctx as desktop:
            started = time.monotonic()
            deadline = started + args.seconds
            next_capture = 0.0
            last_submitted_at = None
            pending_idle_wait_s = 0.0

            if args.pipeline and args.mode == "encode":
                cond = threading.Condition()
                slot = None
                encoder_busy = False
                done = False

                def consumer():
                    nonlocal slot, encoder_busy
                    try:
                        while True:
                            with cond:
                                while not done and slot is None:
                                    cond.wait(0.1)
                                if slot is None and done:
                                    break
                                current = slot
                                slot = None
                                encoder_busy = True
                                cond.notify_all()
                            process_item(current)
                            with cond:
                                encoder_busy = False
                                cond.notify_all()
                    except Exception as error:
                        worker_errors.append(repr(error))
                        with cond:
                            encoder_busy = False
                            cond.notify_all()

                worker = threading.Thread(target=consumer, name="bench-encoder", daemon=True)
                worker.start()
                try:
                    while not worker_errors:
                        now = time.monotonic()
                        if now >= deadline:
                            break
                        wait_t0 = now
                        with cond:
                            while not worker_errors:
                                now = time.monotonic()
                                if now >= deadline:
                                    break
                                if slot is not None and not encoder_busy:
                                    cond.wait(min(0.05, max(0.0, deadline - now)))
                                    continue
                                delay = next_capture - now
                                if delay <= 0:
                                    busy_now = encoder_busy
                                    has_slot = slot is not None
                                    break
                                cond.wait(min(0.05, delay, max(0.0, deadline - now)))
                        if worker_errors or time.monotonic() >= deadline:
                            break
                        loop_wait_s = max(0.0, time.monotonic() - wait_t0)
                        now = time.monotonic()
                        need_heartbeat = (
                            not busy_now
                            and not has_slot
                            and (
                                last_submitted_at is None
                                or (now - last_submitted_at) >= args.static_heartbeat_s
                            )
                        )
                        if need_heartbeat:
                            timeout_ms = 0 if last_submitted_at is not None else _dxgi_slice_timeout_ms(now, None, True)
                        elif last_submitted_at is None:
                            timeout_ms = _dxgi_slice_timeout_ms(now, None, False)
                        else:
                            remaining_s = args.static_heartbeat_s - (now - last_submitted_at)
                            timeout_ms = min(16, max(1, math.ceil(remaining_s * 1000.0))) if remaining_s > 0 else 16

                        cap_t0 = time.monotonic()
                        captured = desktop.capture_video(
                            max_width=args.width, timeout_ms=timeout_ms, allow_repeat=need_heartbeat
                        )
                        cap_t1 = time.monotonic()
                        if captured is None:
                            pending_idle_wait_s += loop_wait_s + max(0.0, cap_t1 - cap_t0)
                            next_capture = 0.0
                            continue
                        anchor = _pace_capture_anchor(cap_t0, captured.wait_s, cap_t1)
                        next_capture = _next_capture_deadline(next_capture, anchor, interval)
                        last_submitted_at = cap_t1
                        wait_for_item = pending_idle_wait_s + loop_wait_s
                        pending_idle_wait_s = 0.0
                        with cond:
                            if slot is not None:
                                dropped_unencoded += 1
                                wait_for_item += slot.wait_s
                            slot = _SlotItem(captured=captured, wait_s=wait_for_item)
                            cond.notify_all()
                finally:
                    with cond:
                        done = True
                        cond.notify_all()
                    worker.join(5)
                    if worker.is_alive():
                        worker_errors.append("benchmark encoder worker leaked")
            else:
                while True:
                    now = time.monotonic()
                    if now >= deadline:
                        break
                    wait_t0 = now
                    delay = next_capture - now
                    if delay > 0:
                        time.sleep(min(delay, max(0.0, deadline - now)))
                    if time.monotonic() >= deadline:
                        break
                    loop_wait_s = max(0.0, time.monotonic() - wait_t0)
                    now = time.monotonic()
                    need_heartbeat = (
                        last_submitted_at is None
                        or (now - last_submitted_at) >= args.static_heartbeat_s
                    )
                    if need_heartbeat:
                        timeout_ms = 0 if last_submitted_at is not None else _dxgi_slice_timeout_ms(now, None, True)
                    elif last_submitted_at is None:
                        timeout_ms = _dxgi_slice_timeout_ms(now, None, False)
                    else:
                        remaining_s = args.static_heartbeat_s - (now - last_submitted_at)
                        timeout_ms = min(16, max(1, math.ceil(remaining_s * 1000.0))) if remaining_s > 0 else 16

                    cap_t0 = time.monotonic()
                    captured = desktop.capture_video(
                        max_width=args.width, timeout_ms=timeout_ms, allow_repeat=need_heartbeat
                    )
                    cap_t1 = time.monotonic()
                    if captured is None:
                        pending_idle_wait_s += loop_wait_s + max(0.0, cap_t1 - cap_t0)
                        next_capture = 0.0
                        continue
                    anchor = _pace_capture_anchor(cap_t0, captured.wait_s, cap_t1)
                    next_capture = _next_capture_deadline(next_capture, anchor, interval)
                    last_submitted_at = cap_t1
                    wait_for_item = pending_idle_wait_s + loop_wait_s
                    pending_idle_wait_s = 0.0
                    process_item(_SlotItem(captured=captured, wait_s=wait_for_item))

            elapsed = max(1e-6, time.monotonic() - started)
    finally:
        if encoder is not None:
            encoder.close()
        frame_timer.close()
        if not args.synthetic:
            if previous_env is None:
                os.environ.pop("REMOTEDESK_CAPTURE_BACKEND", None)
            else:
                os.environ["REMOTEDESK_CAPTURE_BACKEND"] = previous_env

    emitted_intervals = [b - a for a, b in zip(emitted_times, emitted_times[1:])]
    new_intervals = [b - a for a, b in zip(new_frame_times, new_frame_times[1:])]
    if tracks_freshness and args.verify_pixels:
        freshness_source = "dxgi+pixel_hash"
    elif tracks_freshness:
        freshness_source = "dxgi_present_time"
    elif args.verify_pixels:
        freshness_source = "pixel_hash"
    else:
        freshness_source = "unverified_poll"

    verified_freshness = freshness_source != "unverified_poll"
    return {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "synthetic": bool(args.synthetic),
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "cpu_count": os.cpu_count(),
        "requested_backend": "synthetic" if args.synthetic else args.backend,
        "actual_backend": backend_used,
        "tracks_freshness": tracks_freshness,
        "freshness_source": freshness_source,
        "mode": args.mode,
        "pipeline": bool(args.pipeline and args.mode == "encode"),
        "verify_pixels": bool(args.verify_pixels),
        "target_fps": args.fps,
        "requested_width": args.width,
        "output_resolution": resolution,
        "duration_s": round(elapsed, 4),
        "emitted_frames": len(emitted_times),
        "backend_fresh_frames": backend_fresh_frames,
        "seed_frames": seed_frames,
        "pixel_changed_frames": pixel_changed_frames,
        "real_new_frames": real_new_frames if verified_freshness else None,
        "repeat_frames": repeat_frames if verified_freshness else None,
        "dropped_unencoded": dropped_unencoded,
        "emitted_fps": round(len(emitted_times) / elapsed, 3),
        "real_new_fps": round(real_new_frames / elapsed, 3) if verified_freshness else None,
        "keyframes": keyframes,
        "encoded_mbps": round(encoded_bytes * 8 / elapsed / 1_000_000, 4) if args.mode == "encode" else None,
        "grab": summarize_ms(grab_times),
        "convert": summarize_ms(convert_times),
        "encode": summarize_ms(encode_times),
        "wait": summarize_ms(wait_times),
        "fingerprint": summarize_ms(fingerprint_times) if args.verify_pixels else None,
        "emitted_frame_interval": summarize_ms(emitted_intervals),
        "new_frame_interval": summarize_ms(new_intervals),
        "errors": worker_errors,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", choices=("auto", "dxgi", "mss"), default="auto")
    parser.add_argument("--fps", type=int, choices=(30, 60), default=60)
    parser.add_argument("--width", type=int, choices=(1280, 1920), default=1920)
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--mode", choices=("encode", "capture"), default="encode")
    parser.add_argument("--pipeline", dest="pipeline", action="store_true", default=True)
    parser.add_argument("--serial", dest="pipeline", action="store_false")
    parser.add_argument(
        "--verify-pixels",
        dest="verify_pixels",
        action="store_true",
        default=False,
        help="Verify active-pixel changes via blake2b (separate from raw throughput runs)",
    )
    parser.add_argument("--no-verify-pixels", dest="verify_pixels", action="store_false")
    parser.add_argument("--static-heartbeat-s", type=float, default=STATIC_HEARTBEAT_INTERVAL)
    parser.add_argument("--synthetic", action="store_true", help="Use synthetic in-memory desktop (not real Windows capture)")
    parser.add_argument("--synthetic-motion", choices=("moving", "static"), default="moving")
    parser.add_argument("--synthetic-size", default="1920x1200")
    parser.add_argument("--synthetic-grab-ms", type=float, default=0.0)
    parser.add_argument("--synthetic-untracked", action="store_true", help="Simulate polling backend without OS freshness")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 0.5 <= args.seconds <= 60.0 or args.static_heartbeat_s <= 0:
        parser.error("seconds must be 0.5..60 and static-heartbeat-s must be positive")
    report = run_benchmark(args)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text, flush=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    if report["errors"] or report["emitted_frames"] < 1:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
