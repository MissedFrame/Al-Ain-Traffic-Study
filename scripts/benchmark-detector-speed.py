"""Measure one detector factory's latency per frame and peak GPU memory on fixed frames of a recording."""
from __future__ import annotations

import argparse
from importlib import import_module
import json
from pathlib import Path
from statistics import median, quantiles
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from study_classification.recording_visual_classification import SCORE_BATCH_PIXELS  # noqa: E402
from study_classification.uvh26_matching import matching_policy  # noqa: E402

DEFAULT_FACTORY = 'study_classification.uvh26_detector:create_detector'
DEFAULT_VIDEO = ROOT / 'data/media/youtube/MNn9qKG2UFI.mp4'
MEBIBYTE = 1024 * 1024


def load_factory(dotted_path: str):
    module_name, separator, function_name = dotted_path.partition(':')
    if not separator or not module_name or not function_name:
        raise ValueError('A factory is written as package.module:function')
    return getattr(import_module(module_name), function_name)


def sample_seconds(duration: float, count: int) -> list[float]:
    """Spread the samples over the whole recording, one at the middle of each equal slice."""
    return [(index + 0.5) * duration / count for index in range(count)]


def production_batch_size(width: int, height: int) -> int:
    """Mirror the batch that study_classification.recording_uvh26 selects for a source size."""
    return max(1, min(8, SCORE_BATCH_PIXELS // (width * height)))


def latency_summary(seconds_per_frame: list[float]) -> dict[str, float]:
    return {
        'median_milliseconds_per_frame': round(1000 * median(seconds_per_frame), 2),
        'percentile_95_milliseconds_per_frame': round(
            1000 * quantiles(seconds_per_frame, n=20, method='inclusive')[18], 2),
        'frames_per_second_at_median': round(1 / median(seconds_per_frame), 2),
    }


def decode_frames(video: Path, count: int):
    import av

    images = []
    with av.open(str(video)) as container:
        stream = container.streams.video[0]
        for second in sample_seconds(float(stream.duration * stream.time_base), count):
            container.seek(int(second / stream.time_base), stream=stream)
            for frame in container.decode(stream):
                if frame.pts * stream.time_base >= second:
                    images.append(frame.to_ndarray(format='rgb24'))
                    break
    if len(images) != count:
        raise RuntimeError(f'Decoded {len(images)} of {count} requested frames')
    return images


def measure(detector, images, *, batch_size: int, repeats: int, warm_up_batches: int) -> dict:
    import torch

    on_gpu = detector.provenance['device'].startswith('cuda')
    minimum_score = matching_policy()['min_detection_score']
    batches = [images[start:start + batch_size] for start in range(0, len(images), batch_size)]

    def timed(batch):
        if on_gpu:
            torch.cuda.synchronize()
        started = perf_counter()
        detections = detector.predict(batch)
        if on_gpu:
            torch.cuda.synchronize()
        return (perf_counter() - started) / len(batch), detections

    for _ in range(warm_up_batches):
        timed(batches[0])
    seconds_per_frame, confident = [], 0
    for repeat in range(repeats):
        for batch in batches:
            seconds, detections = timed(batch)
            seconds_per_frame.append(seconds)
            if repeat == 0:
                confident += sum(score >= minimum_score for frame in detections for _, score, _ in frame)
    report = {
        'batch_size': batch_size,
        'timed_batches': len(seconds_per_frame),
        **latency_summary(seconds_per_frame),
        'mean_detections_per_frame_at_production_threshold': round(confident / len(images), 2),
    }
    if on_gpu:
        free_bytes, total_bytes = torch.cuda.mem_get_info()
        report.update({
            'peak_allocated_mebibytes': round(torch.cuda.max_memory_allocated() / MEBIBYTE),
            'peak_reserved_mebibytes': round(torch.cuda.max_memory_reserved() / MEBIBYTE),
            # Whole card, so it includes the CUDA context and any other process.
            'device_used_mebibytes_at_end': round((total_bytes - free_bytes) / MEBIBYTE),
            'device_total_mebibytes': round(total_bytes / MEBIBYTE),
        })
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--factory', default=DEFAULT_FACTORY,
                        help=f'package.module:function (default: {DEFAULT_FACTORY})')
    parser.add_argument('--device', choices=('cuda', 'cpu'), default='cuda')
    parser.add_argument('--video', type=Path, default=DEFAULT_VIDEO)
    parser.add_argument('--frames', type=int, default=60, help='Frames spread across the recording (default: 60)')
    parser.add_argument('--batch-size', type=int, help='Default: the batch production selects for this frame size')
    parser.add_argument('--repeats', type=int, default=3, help='Timed passes over the frames (default: 3)')
    parser.add_argument('--warm-up-batches', type=int, default=3)
    arguments = parser.parse_args()

    images = decode_frames(arguments.video, arguments.frames)
    height, width = images[0].shape[:2]
    batch_size = arguments.batch_size or production_batch_size(width, height)
    started = perf_counter()
    detector = load_factory(arguments.factory)(ROOT, arguments.device)
    load_seconds = perf_counter() - started
    report = {
        'factory': arguments.factory,
        'video': arguments.video.name,
        'frames': len(images),
        'frame_size': [width, height],
        'load_seconds': round(load_seconds, 1),
        **measure(detector, images, batch_size=batch_size, repeats=arguments.repeats,
                  warm_up_batches=arguments.warm_up_batches),
        'provenance': detector.provenance,
    }
    print(json.dumps(report, indent=1))


if __name__ == '__main__':
    main()
