"""Optional VisDrone FP32 detector for overhead field cameras only.

The ONNX output is normalized cx, cy, w, h followed by ten class scores.
Ordinary profiles keep detector categories for review only. The opt-in consensus
trial can also classify consistently observed cars and motorcycles missed by UVH.
"""
from collections import deque
from contextlib import closing
from hashlib import file_digest, sha256
import json
from time import perf_counter
from types import SimpleNamespace

from vision.async_inference import PreparedDetections
from backend.src.traffic_api.field_profile import OVERHEAD_PROFILES

DIGEST = "9fcba665e90280a903e96decf7d527a48e550519c40817d4eb3923f86f53ca87"
MODEL = "visdrone-yolov8n-det-fp32-640.onnx"
REVISION = "fe0657ddd8a2f678e5596e15efb9189aac198d1b"
URL = f"https://huggingface.co/EdgeFirst/visdrone-yolov8-det/resolve/{REVISION}/640/onnx/{MODEL}"
# People groups and both tricycle categories have no equivalent tracker label.
LABELS = ("person", None, "bicycle", "car", "car", "truck", None, None, "bus", "motorcycle")
# Tracker labels merge vans and cars. Retain the original winning plane only
# for review. A tracker category does not supply a UVH class or a vote.
REVIEW_CATEGORIES = {3: "car", 4: "van", 5: "truck", 8: "bus", 9: "motorcycle"}
REVIEW_CONFIDENCE = .65
REVIEW_SEPARATION_US = 200_000
REVIEW_SPAN_US = 500_000
CONSENSUS_POLICY = "visdrone_uvh26_consensus_v1"
CONSENSUS_REASON = "visdrone_consensus"
CONSENSUS_CLASSES = {"car": "LV", "motorcycle": "MC"}
CONSENSUS_SCORE = .70
CONSENSUS_VIEWS = 5
CONSENSUS_SPAN_US = 1_000_000
SIDE = 640
MIN_SCORE = 0.35
TILE_MIN_SCORE = 0.45
MOTOR = frozenset(("car", "truck", "bus", "motorcycle"))
MAX_BOXES = 300


def weights(root):
    return root / "models" / "weights" / "candidates" / MODEL


def verify(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size != 12294361:
        raise ValueError("Install the optional VisDrone 640 FP32 ONNX weights on this worker.")
    with path.open("rb") as f:
        if file_digest(f, "sha256").hexdigest() != DIGEST:
            raise ValueError("Overhead detector checksum mismatch")


def prepare(image):
    import cv2
    import numpy as np
    from vision.openvino_runtime import full_hd_input, rgb_input

    h, w = image.shape[:2]
    if SIDE == 640 and image.shape == (1080, 1920, 3) and image.dtype == np.uint8:
        return full_hd_input(image), (w, h, 640, 360, 0, 140)
    scale = SIDE / max(w, h)
    rw, rh = max(1, round(w * scale)), max(1, round(h * scale))
    x, y = (SIDE - rw) // 2, (SIDE - rh) // 2
    canvas = np.full((SIDE, SIDE, 3), 114, dtype=np.uint8)
    cv2.resize(image, (rw, rh), dst=canvas[y:y + rh, x:x + rw])
    blob = rgb_input(canvas)
    return blob, (w, h, rw, rh, x, y)


def decode(tensor, geometry):
    import cv2
    import numpy as np

    if tensor.shape != (1, 14, 8400) or tensor.dtype != np.float32 or not np.isfinite(tensor).all():
        raise ValueError("Unexpected VisDrone output")
    w, h, rw, rh, x, y = geometry
    data = tensor[0].T
    scores = data[:, 4:].max(axis=1)
    selected = np.flatnonzero((scores >= MIN_SCORE) & (scores <= 1))
    # Gather only passing anchors before argmax. The network emits ten
    # separated score planes, so argmax on all 8,400 rows copies every plane.
    ids = data[selected, 4:].argmax(axis=1)
    boxes, conf, labels, categories = [], [], [], []
    for i, class_id in zip(selected, ids):
        label = LABELS[class_id]
        if label is None:
            continue
        cx, cy, bw, bh = map(float, data[i, :4])
        left = max(0., ((cx - bw / 2) * SIDE - x) * w / rw)
        top = max(0., ((cy - bh / 2) * SIDE - y) * h / rh)
        right = min(float(w), ((cx + bw / 2) * SIDE - x) * w / rw)
        bottom = min(float(h), ((cy + bh / 2) * SIDE - y) * h / rh)
        if right - left < 2 or bottom - top < 2:
            continue
        labels.append(label)
        # A near tie between output categories is not a reliable cue for
        # review, even if non-maximum suppression keeps this detection.
        category = REVIEW_CATEGORIES.get(class_id)
        if category and np.count_nonzero(data[i, 4:] >= scores[i] - .10) != 1:
            category = None
        categories.append(category)
        boxes.append([left, top, right - left, bottom - top])
        conf.append(float(scores[i]))
    # Suppress duplicate car/van predictions in the same tracking family.
    keep = []
    for label in sorted(set(labels)):
        group = [i for i, name in enumerate(labels) if name == label]
        indices = cv2.dnn.NMSBoxes([boxes[i] for i in group], [conf[i] for i in group], 0., .45)
        keep.extend(group[int(j)] for j in np.asarray(indices).reshape(-1))
    return [SimpleNamespace(label=labels[i], category=categories[i], conf=conf[i], x=boxes[i][0], y=boxes[i][1],
                            w=boxes[i][2], h=boxes[i][3])
            for i in sorted(keep, key=lambda i: (-conf[i], i))[:MAX_BOXES]]


def attach_categories(metadata, prediction, shape):
    """Join the exact measured detection to its tracker output, never a nearest neighbour."""
    detections = getattr(getattr(prediction, "detected", None), "detections", ())
    height, width = shape[:2]
    by_box = {}
    for det in detections:
        if det.label not in MOTOR or not hasattr(det, "category"):
            continue
        box = (round(det.x / width, 6), round(det.y / height, 6),
               round((det.x + det.w) / width, 6), round((det.y + det.h) / height, 6))
        # Refuse a rounded coordinate collision instead of guessing an identity.
        by_box[box] = None if box in by_box else det
    for obj in metadata["objects"]:
        if not obj["observed"] or not obj["confirmed"] or obj["label"] not in MOTOR:
            continue
        box = tuple(obj["box"])
        if box not in by_box:
            continue
        det = by_box[box]
        if det is None or det.label != obj["label"] or round(det.conf, 5) != obj.get("confidence"):
            obj["_visdrone"] = None
        else:
            obj["_visdrone"] = det.category


def consensus_digest(uvh_policy):
    spec = dict(policy=CONSENSUS_POLICY, detector=DIGEST, primary=uvh_policy,
                classes=CONSENSUS_CLASSES, min_views=CONSENSUS_VIEWS, min_score=CONSENSUS_SCORE,
                separation=REVIEW_SEPARATION_US, span=CONSENSUS_SPAN_US, uvh="unmatched_only")
    return sha256(json.dumps(spec, sort_keys=True).encode("ascii")).hexdigest()


def observe_category(row, obj, fid, elapsed, *, consensus=False):
    """Track consistent, separated, unclipped VisDrone observations in constant space."""
    category = obj["_visdrone"]
    old = row.get("_visdrone", {})
    if old is None:
        return
    if consensus and obj["confidence"] < CONSENSUS_SCORE:
        # Ignore weak detections, but never credit them towards the minimum.
        return
    if not category or (old and old["category"] != category):
        row["_visdrone"] = None  # Any conflicting category makes the cue unavailable permanently.
        return
    if not old:
        old = row["_visdrone"] = {"category": category, "views": 0}
    score = obj["confidence"]
    left, top, right, bottom = obj["box"]
    if not REVIEW_CONFIDENCE <= score <= 1 or min(left, top, 1-right, 1-bottom) < .01:
        return
    if old["views"] and elapsed - old["last_us"] < REVIEW_SEPARATION_US:
        return
    row["_visdrone"] = dict(category=category, views=old["views"] + 1,
                            first_frame=old.get("first_frame", fid), last_frame=fid,
                            first_us=old.get("first_us", elapsed), last_us=elapsed,
                            min_confidence=min(score, old.get("min_confidence", 1.)))


def review_hint(history, evidence):
    """Only show tracker evidence where UVH never associated any class or veto."""
    if (not history or history["views"] < 3 or not evidence or evidence.get("veto")
            or not evidence["primary"] or evidence["unmatched"] != evidence["primary"] + evidence["extra"]):
        return None
    span = history["last_us"] - history["first_us"]
    if span < REVIEW_SPAN_US:
        return None
    return dict(source="visdrone", category=history["category"], views=history["views"],
                first_frame=history["first_frame"], last_frame=history["last_frame"],
                span_us=span, min_confidence=history["min_confidence"])


def consensus_decision(row):
    """Use the exact VisDrone output plane, never the merged car/van tracker label."""
    evidence = row.get("uvh_evidence")
    hint = review_hint(row.get("_visdrone"), evidence)
    if (not hint or not row.get("label_consistent") or row["label"] != hint["category"]
            or hint["category"] not in CONSENSUS_CLASSES or hint["min_confidence"] < CONSENSUS_SCORE
            or hint["views"] < CONSENSUS_VIEWS or hint["span_us"] < CONSENSUS_SPAN_US
            or evidence["primary"] < 3 or evidence["base_reason"] != "no_matched_views"):
        return None
    return CONSENSUS_CLASSES[hint["category"]], CONSENSUS_REASON, hint["views"]


def validate_category(row, state):
    """Reject malformed tracker diagnostics at a field checkpoint boundary."""
    if "review_hint" in row:
        raise ValueError("Review hints must be derived, not restored")
    consensus = state.survey.get("scene_profile") == "overhead_consensus"
    if row.get("reason") == CONSENSUS_REASON and (not consensus or not row.get("_visdrone")):
        raise ValueError("Missing overhead consensus provenance")
    if "_visdrone" not in row:
        return
    if state.survey.get("scene_profile") not in OVERHEAD_PROFILES:
        raise ValueError("Unexpected overhead evidence")
    h = row["_visdrone"]
    if h is None:
        return
    if (not isinstance(h, dict) or h.get("category") not in REVIEW_CATEGORIES.values()
            or type(h.get("views")) is not int or not 0 <= h["views"] <= state.frame_id):
        raise ValueError("Invalid VisDrone observations")
    if not h["views"] and set(h) == {"category", "views"}:
        if row.get("reason") == CONSENSUS_REASON:
            raise ValueError("Empty overhead consensus history")
        return
    fields = {"first_frame", "last_frame", "first_us", "last_us"}
    if (not h["views"] or set(h) != fields | {"category", "views", "min_confidence"}
            or any(type(h[k]) is not int for k in fields)
            or not 1 <= row["first_frame"] <= h["first_frame"] <= h["last_frame"] <= row["last_frame"] <= state.frame_id
            or not 0 <= h["first_us"] <= h["last_us"] <= state.last_us
            or h["views"] > h["last_frame"] - h["first_frame"] + 1
            or h["last_us"] - h["first_us"] < (h["views"] - 1) * REVIEW_SEPARATION_US
            or type(h["min_confidence"]) not in (int, float)
            or not REVIEW_CONFIDENCE <= h["min_confidence"] <= 1):
        raise ValueError("Invalid VisDrone observation span")
    if row.get("reason") == CONSENSUS_REASON and consensus_decision(row) != (
            row["study_class"], row["reason"], row["supporting_views"]):
        raise ValueError("Unsubstantiated overhead decision")


def tile_windows(width, height):
    """Extra views in original pixels. Two squares at 1080p, four crops near 1:1."""
    if min(width, height) < 4:
        raise ValueError("Invalid overhead frame dimensions")
    # Cover at least 9/16 along each split axis for 1/8 overlap across a seam.
    w, h = (width * 9 + 15) // 16, (height * 9 + 15) // 16
    if width * 2 >= 3 * height:
        w, h = max(w, height), height
    elif height * 2 >= 3 * width:
        w, h = width, max(h, width)
    return [(x, y, x + w, y + h)
            for y in ((0, height - h) if h < height else (0,))
            for x in ((0, width - w) if w < width else (0,))]


def _views(source):
    for frame in source:
        height, width = frame.bgr.shape[:2]
        windows = [(0, 0, width, height), *tile_windows(width, height)]
        for index, (x, y, right, bottom) in enumerate(windows):
            yield SimpleNamespace(frame=frame, bgr=frame.bgr[y:bottom, x:right], x=x, y=y,
                                  first=index == 0, last=index == len(windows) - 1)


def _candidates(view, boxes):
    height, width = view.frame.bgr.shape[:2]
    h, w = view.bgr.shape[:2]
    margin = max(w, h) * 2 / SIDE
    for b in boxes:
        if b.label not in MOTOR or b.conf < TILE_MIN_SCORE:
            continue
        # A cut vehicle should still be visible in the adjacent tile or full frame.
        if ((view.x > 0 and b.x <= margin) or (view.y > 0 and b.y <= margin)
                or (view.x + w < width and b.x + b.w >= w - margin)
                or (view.y + h < height and b.y + b.h >= h - margin)):
            continue
        projected = SimpleNamespace(label=b.label, conf=b.conf, x=b.x + view.x, y=b.y + view.y, w=b.w, h=b.h)
        if hasattr(b, "category"):
            projected.category = b.category
        yield projected


def _duplicate(a, b):
    dx = min(a.x + a.w, b.x + b.w) - max(a.x, b.x)
    if dx <= 0:
        return False
    dy = min(a.y + a.h, b.y + b.h) - max(a.y, b.y)
    if dy <= 0:
        return False
    intersection = dx * dy
    aa, ab = a.w * a.h, b.w * b.h
    # IoU alone misses fragments inside a larger full-frame vehicle.
    return intersection >= .4 * (aa + ab - intersection) or intersection >= .7 * min(aa, ab)


def merge_vehicles(base, candidates):
    """Preserve the original full-frame detections, including their order and labels."""
    result = list(base)
    vehicles = [b for b in base if b.label in MOTOR]
    for box in sorted(candidates, key=lambda b: -b.conf):
        if len(result) >= MAX_BOXES:
            break
        if not any(_duplicate(box, b) for b in vehicles):
            result.append(box)
            vehicles.append(box)
    return result


class OverheadDetector:
    def __init__(self, root, requests):
        import openvino as ov

        if requests not in (1, 2, 3):
            raise ValueError("Invalid overhead request count")
        path = weights(root)
        verify(path)
        self.compiled = ov.Core().compile_model(str(path), "CPU", {
            "INFERENCE_PRECISION_HINT": "f32", "INFERENCE_NUM_THREADS": 6,
            "PERFORMANCE_HINT": "THROUGHPUT" if requests > 1 else "LATENCY",
        })
        if (tuple(self.compiled.input().shape) != (1, 3, SIDE, SIDE)
                or tuple(self.compiled.output().shape) != (1, 14, 8400)
                or self.compiled.get_property("INFERENCE_PRECISION_HINT") != ov.Type.f32):
            raise ValueError("Unexpected overhead detector format")
        self.count = requests

    def ordered(self, source, telemetry, *, precision=False):
        if not precision:
            yield from self._ordered(source, telemetry)
            return
        telemetry.update(overhead_tile_passes=0, overhead_tile_candidates=0,
                         overhead_tile_added=0, overhead_base_vehicles=0)
        # Share the same bounded request pool across views. No OpenVINO
        # arrays escape the request pool.
        frame = None
        with closing(self._ordered(_views(source), telemetry)) as stream:
            for view, prediction in stream:
                started = perf_counter()
                boxes = prediction.detected.detections
                if view.first:
                    if frame is not None:
                        raise RuntimeError("Incomplete overhead frame")
                    frame, base, candidates = view.frame, boxes, []
                    began, times = prediction.started_at, dict(prediction.stages_ms)
                    telemetry["overhead_base_vehicles"] += sum(b.label in MOTOR for b in boxes)
                else:
                    if view.frame is not frame:
                        raise RuntimeError("Mismatched overhead source frame")
                    for key, value in prediction.stages_ms.items():
                        times[key] += value
                    candidates.extend(_candidates(view, boxes))
                    telemetry["overhead_tile_passes"] += 1
                if view.last:
                    merged = merge_vehicles(base, candidates)
                    telemetry["overhead_tile_candidates"] += len(candidates)
                    telemetry["overhead_tile_added"] += len(merged) - len(base)
                times["postprocess"] += 1000 * (perf_counter() - started)
                if view.last:
                    yield frame, PreparedDetections(frame, SimpleNamespace(detections=merged), times, began, 0.)
                    frame = None
        if frame is not None:
            raise RuntimeError("Incomplete overhead frame")

    def _ordered(self, source, telemetry):
        """Retain every input until its completion. Never share a slot between camera jobs."""
        free = deque(self.compiled.create_infer_request() for _ in range(self.count))
        busy = deque()

        def collect(*, reuse):
            request, frame, blob, geometry, began, preprocess = busy[0]
            if not request.wait_for(5000):
                raise TimeoutError("Overhead inference timed out")
            started = perf_counter()
            output = request.get_output_tensor().data
            if reuse:
                # Detach before another inference overwrites the request.
                # The final drain can decode directly without copying.
                output = output.copy()
            times = dict(preprocess=preprocess, forward=float(request.latency),
                         postprocess=1000 * (perf_counter() - started))
            busy.popleft()
            free.append(request)
            return frame, output, geometry, times, began

        def postprocess(collected):
            frame, output, geometry, times, began = collected
            started = perf_counter()
            boxes = decode(output, geometry)
            times["postprocess"] += 1000 * (perf_counter() - started)
            return frame, PreparedDetections(frame, SimpleNamespace(detections=boxes), times, began, 0.)

        try:
            while True:
                started = perf_counter()
                frame = next(source, None)
                telemetry["decode_wait_ms"] += 1000 * (perf_counter() - started)
                if frame is None:
                    break
                began = perf_counter()
                blob, geometry = prepare(frame.bgr)
                preprocess = 1000 * (perf_counter() - began)
                ready = collect(reuse=True) if not free else None
                request = free.popleft()
                busy.append((request, frame, blob, geometry, began, preprocess))
                request.start_async({self.compiled.input(): blob}, share_inputs=True)
                if ready is not None:
                    yield postprocess(ready)
            while busy:
                yield postprocess(collect(reuse=False))
        finally:
            for request, *_ in busy:
                try:
                    request.cancel()
                except RuntimeError:
                    pass
                try:
                    request.wait()
                except RuntimeError:
                    pass
