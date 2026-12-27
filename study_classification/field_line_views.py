"""Cropped views of a horizontal counting line for a top-down camera."""

import gzip
import json

from study_classification.field_gate_detection import encode
from study_classification.field_vehicle_views import digest
from vision import field_overhead

POLICY = "visdrone_line_views_v1"


def aerial_bounds(line, dimensions):
    left, y, right, end = line
    if not (0 <= left < right <= 1 and 0 < y < 1 and end == y):
        raise ValueError("Expected a left-to-right overhead counting line")
    width, height = dimensions
    pad = max(0.06, (right - left) * 0.30)
    return [
        max(0, round((left - pad) * width)),
        max(0, round((y - 0.29) * height)),
        min(width, round((right + pad) * width)),
        min(height, round((y + 0.29) * height)),
    ]


def metadata(result):
    dims = result["source_info"]["dimensions"]
    return dict(
        source=result["source_info"]["sha256"],
        line=result["line"],
        session=result["session_id"],
        frames=result["frames"],
        policy=POLICY,
        model=field_overhead.DIGEST,
        bounds=aerial_bounds(result["line"], dims),
        dimensions=dims,
        stride=1,
        device="cpu",
    )


def detect_roofs(result, video, target, root):
    import av
    import cv2
    import numpy as np

    meta = metadata(result)
    if digest(video) != meta["source"]:
        raise ValueError("Wrong source recording")
    left, top, right, bottom = meta["bounds"]
    width, height = right - left, bottom - top
    model = field_overhead.OverheadDetector(root, 1)
    request = model.compiled.create_infer_request()
    last = -1
    count = 0
    with av.open(str(video)) as src, gzip.open(target, "xt", encoding="utf8") as out:
        stream = src.streams.video[0]
        stream.thread_type = "AUTO"
        out.write(json.dumps(meta) + "\n")
        for count, frame in enumerate(src.decode(stream), 1):
            if [frame.width, frame.height] != meta["dimensions"] or frame.pts is None:
                raise ValueError("Invalid dimensions or timestamp")
            if count == 1:
                start = frame.pts
            us = round((frame.pts - start) * frame.time_base * 1000000)
            if us <= last:
                raise ValueError("Invalid clock")
            last = us
            img = np.ascontiguousarray(frame.to_ndarray(format="bgr24")[top:bottom, left:right])
            blob, geometry = field_overhead.prepare(img)
            outputs = request.infer([blob])
            hits = field_overhead.decode(outputs[model.compiled.output(0)], geometry)
            boxes = []
            for n, hit in enumerate(hits):
                if hit.label not in field_overhead.MOTOR:
                    continue
                box = hit.x / width, hit.y / height, (hit.x + hit.w) / width, (hit.y + hit.h) / height
                boxes.append((n, (hit.category or "ambiguous", hit.conf, box)))
            rows = encode(cv2.cvtColor(img, cv2.COLOR_BGR2RGB), boxes, meta["bounds"], meta["dimensions"])
            out.write(json.dumps([count, us, rows], separators=(",", ":")) + "\n")
        if count != meta["frames"]:
            raise ValueError("Wrong number of frames")
        out.write(json.dumps(dict(decoded=count, sampled=count)) + "\n")
    return meta
