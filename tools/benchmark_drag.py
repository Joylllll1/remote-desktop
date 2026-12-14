"""Measure a moving text region, then the same region once the drag stops.

Run with .venv/bin/python tools/benchmark_drag.py. No desktop or network access.
The source cadence may be lower than the negotiated encoder frame rate.
"""

import json
import math
import statistics
import time

from PIL import ImageChops, ImageStat

from benchmark_video import SyntheticDesktop
from remotedesk.network.video import VideoDecoder, VideoEncoder


def psnr(errors):
    mse = statistics.mean(errors)
    return round(10 * math.log10(255 ** 2 / mse), 2) if mse else None


def trial(background, window, mbps, fps, cadence):
    encoder = VideoEncoder(max_bitrate=mbps * 1_000_000, frame_rate=fps)
    decoder = VideoDecoder()
    moving, stopped, timings = [], [], []
    total_bytes = 0
    try:
        for index in range(3 * cadence):
            # Same path at all cadences, up to 2300 horizontal pixels/s.
            t = min(index / cadence, 2)
            x = 480 + round(460 * math.sin(t * 5))
            y = 150 + round(135 * math.cos(t * 5))
            with background.copy() as source:
                source.paste(window, (x, y))
                started = time.perf_counter()
                packet = encoder.encode(source)
                timings.append((time.perf_counter() - started) * 1000)
            total_bytes += len(packet)
            with decoder.decode(packet) as image:
                if index < cadence // 2:
                    continue
                box = (x, y, x + window.width, y + window.height)
                with image.crop(box) as region, ImageChops.difference(window, region) as diff:
                    mse = sum(ImageStat.Stat(diff).sum2) / (window.width * window.height * 3)
                (moving if t < 2 else stopped).append(mse)
    finally:
        encoder.close()
        decoder.close()
    return dict(limit_mbps=mbps, target_fps=fps, source_fps=cadence,
                moving_db=psnr(moving), stopped_db=psnr(stopped[-(cadence // 2):]),
                payload_mbps=round(total_bytes * 8 / 3e6, 2),
                encode_mean_ms=round(statistics.mean(timings), 2),
                encode_p95_ms=round(statistics.quantiles(timings, n=20)[18], 2))


if __name__ == '__main__':
    scene = SyntheticDesktop('window_drag')
    try:
        with scene.render(0) as background, background.crop((250, 130, 1190, 870)) as window:
            for limit in (2, 8):
                for target, actual in ((30, 30), (60, 60), (60, 20)):
                    print(json.dumps(trial(background, window, limit, target, actual)), flush=True)
    finally:
        scene.close()
