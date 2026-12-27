"""Additional perspective-matched vehicle detections on original overhead pixels."""
from collections import defaultdict
import json
from pathlib import Path
from types import SimpleNamespace

from study_classification.field_vehicle_views import digest
from vision import field_overhead


def match(target, detections):
    """Require one precise association and no competing overlapping detection."""
    x, y, b, z = target
    candidates = []
    for det in detections:
        left, top = max(x, det.x), max(y, det.y)
        right, bottom = min(b, det.x+det.w), min(z, det.y+det.h)
        area = max(0, right-left)*max(0, bottom-top)
        iou = area/((b-x)*(z-y) + det.w*det.h - area)
        if iou >= .3:
            candidates.append((iou, det))
    if len(candidates) != 1:
        return None
    iou, det = candidates[0]
    category = getattr(det, "category", None)
    if iou < .62 or not category or det.conf < .6:
        return None
    return dict(category=category, confidence=round(det.conf, 5), iou=round(iou, 5))


def _windows(video, meta):
    import av
    by_frame = defaultdict(list)
    for v in meta["views"]:
        by_frame[v["frame"]].append(v)
    with av.open(str(video)) as stream:
        decoded = 0
        for decoded, frame in enumerate(stream.decode(video=0), 1):
            views = by_frame.pop(meta.get("first_frame", 1) + decoded - 1, [])
            if not views:
                continue
            image = frame.to_ndarray(format="bgr24")
            h,w = image.shape[:2]
            for v in views:
                x,y,b,z = v["box"]
                x,b,y,z = x*w,b*w,y*h,z*h
                side = min(w,h, max(320, round(max(b-x,z-y)*7)))
                left = min(w-side, max(0, round((x+b-side)/2)))
                top = min(h-side, max(0, round((y+z-side)/2)))
                yield SimpleNamespace(name=v["name"], target=(x-left,y-top,b-left,z-top),
                                      bgr=image[top:top+side, left:left+side].copy())
        if decoded != meta["frames"] or by_frame:
            raise ValueError("Missing frame in overhead review")


def zoom(video, directory, target):
    index = Path(directory)/"views.json"
    meta = json.loads(index.read_text(encoding="utf8"))
    if meta["source"] != digest(video) or meta.get("selection") != "adaptive_v1":
        raise ValueError("Wrong video or crop index")
    model = field_overhead.OverheadDetector(Path(__file__).resolve().parents[1], 2)
    evidence = {}
    for view, prediction in model.ordered(_windows(video, meta), defaultdict(float)):
        evidence[view.name] = match(view.target, prediction.detected.detections)
    with Path(target).open("x",encoding="utf8") as handle:
        json.dump(dict(weights=field_overhead.DIGEST, source=meta["source"], session=meta["session"],
                       index=digest(index), scores=evidence), handle, allow_nan=False)
