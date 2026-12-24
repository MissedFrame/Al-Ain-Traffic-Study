"""Detect independently of the primary tracker in a crop around a counting line."""

import gzip
import json
from pathlib import Path
from time import monotonic

from study_classification.field_vehicle_views import digest

POLICY = "uvh_gate_detection_v1"
FLOOR = 0.16


def region(line, width, height, *, wide=False, vertical=False):
    x, y, end, bottom = line
    if vertical:
        if not (0 < x < 1 and x == end and 0 <= y < bottom <= 1):
            raise ValueError("Expected a vertical line from top to bottom")
        pad = 0.43 if wide else 0.30
        return (
            max(0, round((x - pad) * width)),
            max(0, round((y - 0.24) * height)),
            min(width, round((x + pad) * width)),
            min(height, round((bottom + 0.12) * height)),
        )
    if not (0 <= x < end <= 1 and 0 < y < 1 and y == bottom):
        raise ValueError("Expected a horizontal line from left to right")
    pad = max(0.08, (0.65 if wide else 0.25) * (end - x))
    return (
        max(0, round((x - pad) * width)),
        max(0, round((y - 0.46) * height)),
        min(width, round((end + pad) * width)),
        min(height, round((y + 0.25) * height)),
    )


def encode(image, detections, bounds, dimensions):
    import numpy as np
    from PIL import Image

    left, t, r, b = bounds
    width, height = dimensions
    seen = set()
    rows = []
    for query, (label, score, box) in detections:
        if score < FLOOR or query in seen:
            continue
        seen.add(query)
        x, y, X, Y = box
        w, h = image.shape[1], image.shape[0]
        if min((X - x) * w, (Y - y) * h) < 9:
            continue
        roi = image[
            round((y + 0.12 * (Y - y)) * h) : round((Y - 0.12 * (Y - y)) * h),
            round((x + 0.12 * (X - x)) * w) : round((X - 0.12 * (X - x)) * w),
        ]
        # A compact texture and colour descriptor helps separate similar riders.
        texture = np.asarray(Image.fromarray(roi).resize((4, 4), Image.Resampling.BOX))
        rectangle = (
            (left + x * (r - left)) / width,
            (t + y * (b - t)) / height,
            (left + X * (r - left)) / width,
            (t + Y * (b - t)) / height,
        )
        rows.append([label, round(score, 5), *[round(q, 6) for q in rectangle], texture.tobytes().hex()])
    return rows


def detect(
    result, video, target, detector, *, stride=1, batch_size=8, wide=False, skip_samples=0, vertical=False
):
    import av
    import numpy as np

    if stride < 1 or batch_size < 1 or skip_samples < 0 or skip_samples * stride >= result["frames"]:
        raise ValueError("Invalid sampling or batch size")
    info = result["source_info"]
    if info["sha256"] != digest(video):
        raise ValueError("Input video differs from the recorded session")
    dims = info["dimensions"]
    bounds = region(result["line"], *dims, wide=wide, vertical=vertical)
    left, t, r, b = bounds
    start = monotonic()
    last = -1
    count = 0
    sampled = 0
    meta = dict(
        policy=POLICY,
        source=info["sha256"],
        session=result["session_id"],
        line=result["line"],
        frames=result["frames"],
        dimensions=dims,
        bounds=bounds,
        stride=stride,
        wide=wide,
        skip_samples=skip_samples,
        model=detector.provenance["checkpoint_sha256"],
        device=detector.provenance["device"],
        floor=FLOOR,
    )
    with av.open(str(video)) as src, gzip.open(Path(target), "xt", encoding="utf8", compresslevel=1) as f:
        stream = src.streams.video[0]
        stream.thread_type = "AUTO"
        f.write(json.dumps(meta) + "\n")
        batch = []

        def flush():
            nonlocal sampled
            if not batch:
                return
            raw = detector.predict_query_evidence([image for _, _, image in batch])
            for (frame, us, image), preds in zip(batch, raw, strict=True):
                rows = encode(image, preds, bounds, dims)
                f.write(json.dumps([frame, us, rows], separators=(",", ":")) + "\n")
            sampled += len(batch)
            batch.clear()
            if sampled % 400 < batch_size:
                print(
                    "Observed",
                    sampled,
                    "of",
                    (meta["frames"] + stride - 1) // stride - skip_samples,
                    "sampled frames in",
                    round(monotonic() - start, 1),
                    "s",
                    flush=True,
                )
                f.flush()

        for count, frame in enumerate(src.decode(stream), 1):
            if [frame.width, frame.height] != dims or frame.pts is None:
                raise ValueError("Invalid frame size or missing timestamp")
            if count == 1:
                first = frame.pts
            us = round((frame.pts - first) * frame.time_base * 1000000)
            if us <= last:
                raise ValueError("Non-monotonic video clock")
            last = us
            if (count - 1) % stride == 0 and count > skip_samples * stride:
                rgb = frame.to_ndarray(format="rgb24")
                batch.append((count, us, np.ascontiguousarray(rgb[t:b, left:r])))
                if len(batch) == batch_size:
                    flush()
        flush()
        if count != meta["frames"]:
            raise ValueError("Wrong number of source frames")
        f.write(json.dumps(dict(decoded=count, sampled=sampled)) + "\n")
    return meta
