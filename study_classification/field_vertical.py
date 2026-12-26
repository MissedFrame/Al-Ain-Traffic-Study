"""Independent, measured passes at a vertical gate in side and low-light views."""

from bisect import bisect_left
from collections import Counter, defaultdict
from math import hypot, log
from statistics import median
from types import SimpleNamespace

from study_classification.field_continuity import load_paths
from study_classification.field_gate_detection import encode
from study_classification.field_gate_recovery import Observation
from study_classification.field_line_recovery import add_records, link, support
from study_classification.field_vehicle_views import digest


def background_shift(before, after, boxes):
    """Estimate the pan from well-distributed background corners above traffic."""
    import cv2
    import numpy as np

    h, w = before.shape
    mask = np.zeros_like(before)
    mask[: round(h * 0.48)] = 255
    for x, y, r, b in boxes:
        cv2.rectangle(mask, (int(x * w), int(y * h)), (int(r * w), int(b * h)), 0, -1)
    points = cv2.goodFeaturesToTrack(before, 180, 0.01, 9, mask=mask)
    if points is None or len(points) < 24:
        return None
    found, ok, err = cv2.calcOpticalFlowPyrLK(before, after, points, None, winSize=(19, 19), maxLevel=3)
    good = (ok[:, 0] > 0) & (err[:, 0] < 26)
    if good.sum() < 24:
        return None
    matrix, inside = cv2.estimateAffinePartial2D(points[good], found[good], ransacReprojThreshold=2.6)
    if (
        matrix is None
        or inside.sum() < 22
        or inside.mean() < 0.7
        or abs(matrix[0, 0] - 1) > 0.035
        or abs(matrix[0, 1]) > 0.035
        or np.ptp(points[good][inside[:, 0] > 0, 0, 0]) < 0.45 * w
    ):
        return None
    dx = (matrix[0, 0] - 1) * 0.5 + (matrix[0, 1] * h * 0.58 + matrix[0, 2]) / w
    return float(dx) if abs(dx) < 0.10 else None


def _window(path, event):
    us = event["elapsed_us"]
    return path[bisect_left(path, (us - 190000,)) : bisect_left(path, (us + 190000,))]


def pan_artifact(points, event, shifts, x):
    """Veto apparent progress only with reliable camera motion on the full window."""
    if len(points) < 3 or not {event["frame_before"], event["frame_after"]} <= {p.frame for p in points}:
        return
    offset = 0.0
    compensated = []
    frame = points[0].frame
    for p in points:
        while frame < p.frame:
            frame += 1
            if shifts.get(frame) is None:
                return
            offset += shifts[frame]
        compensated.append(p.x - offset)
    step = [b - a for a, b in zip(compensated, compensated[1:])]
    j = max(range(len(step)), key=lambda i: abs(step[i]))
    a, b = points[j : j + 2]
    width = median(p.w for p in points)
    direction = 1 if event["direction"] == "positive_to_negative" else -1

    def span(seq):
        return max(seq) - min(seq)

    metrics = dict(
        background_dx=round(offset, 6),
        residual_dx=round(compensated[-1] - compensated[0], 6),
        frames=[points[0].frame, points[-1].frame],
    )
    # A single jump across unrelated objects can dominate the whole window.
    # Require stationary fragments on both sides or a severe scale break.
    if (
        abs(step[j]) > 0.55 * width
        and abs(step[j]) > 0.025
        and b.us - a.us <= 150000
        and max(span(compensated[: j + 1]), span(compensated[j + 1 :])) < 0.30 * width
        and (
            (len(points) >= 6 and abs(offset) > 0.018)
            or (min(a.w, b.w) * 2.5 < max(a.w, b.w) and b.frame - a.frame >= 2)
        )
    ):
        return dict(metrics, reason="motion_discontinuity", break_frames=[a.frame, b.frame])
    if (
        len(points) >= 5
        and direction * offset > max(0.03, 0.55 * width)
        and span(compensated) < 0.30 * width
        and abs(compensated[-1] - compensated[0]) < 0.18 * width
    ):
        return dict(metrics, reason="camera_pan")
    # A box which briefly crosses, then returns as its width changes, can
    # create a passage on a parked vehicle even with a stationary camera.
    if len(points) >= 10 and abs(offset) < 0.02:
        j = next(i for i, p in enumerate(points) if p.frame == event["frame_before"])
        d = [direction * (p.x - x) for p in points]
        if (
            j >= 3
            and j + 3 < len(points)
            and max(p.w for p in points) > 1.4 * min(p.w for p in points)
            and sum((u < 0) != (v < 0) for u, v in zip(d, d[1:])) >= 2
            and (median(d[j - 3 : j]) > 0 or median(d[-4:]) < 0)
            and (
                direction * (compensated[-1] - compensated[0]) <= 0
                or (d[j - 1] > 0 and -d[j] < 0.05 * width and d[j + 1] > 0)
            )
        ):
            return dict(metrics, reason="box_oscillation")


def roof_jump(path, event):
    """Reject cross-lane ID teleports in otherwise slow overhead traffic."""
    j = bisect_left(path, (event["elapsed_us"],))
    if not 0 < j < len(path):
        return False
    a, b = path[j - 1 : j + 1]
    if (a.frame, b.frame) != (event["frame_before"], event["frame_after"]):
        return False
    dx, dy = abs(b.x - a.x) / max(a.w, b.w), abs(b.y - a.y) / max(a.h, b.h)
    if b.us - a.us > 400000 or not (dx > 3 or (dx > 1.5 and dy > 0.40) or (dx > 0.9 and dy > 1.35)):
        return False
    slow = False
    for group in (path[max(0, j - 4) : j], path[j : j + 4]):
        if len(group) < 2:
            continue
        # Retain a fast vehicle when either fragment supports that speed.
        delta = [
            hypot((v.x - u.x) / a.w, (v.y - u.y) / a.h) * (b.us - a.us) / (v.us - u.us)
            for u, v in zip(group, group[1:])
        ]
        if median(delta) >= 0.45 * hypot(dx, dy) and (group[-1].x - group[0].x) * (b.x - a.x) > 0:
            return False
        if median(delta) < 0.45 * hypot(dx, dy):
            slow = True
    return slow


def _cost(path, b):
    a = path[-1]
    dt = b.us - a.us
    if not 0 < dt <= 200000:
        return
    dx, dy = (b.x - a.x) / a.width, (b.bottom - a.bottom) / a.height
    scale = abs(log(b.width / a.width)) + abs(log(b.height / a.height))
    if abs(dx) > 0.75 or abs(dy) > 0.54 or scale > 0.96:
        return
    if len(path) > 1:
        c = path[max(0, len(path) - 4)]
        factor = dt / (a.us - c.us)
        dx -= (a.x - c.x) * factor / a.width
        dy -= (a.bottom - c.bottom) * factor / a.height
    color = sum(abs(x - y) for x, y in zip(a.texture, b.texture)) / 48
    return hypot(dx, dy) * 2.1 + scale * 0.75 + color / 65 + dt / 400000


def crossings(line, frames):
    """Retain measured bottom-center intersections and support on both sides."""
    gate, top, _, bottom = line

    def rows():
        for n, us, boxes in frames:
            yield (
                us,
                [
                    Observation(n, us, (x + r) / 2, b, r - x, b - y, name, score, bytes.fromhex(tex))
                    for name, score, x, y, r, b, tex in boxes
                    if top - 0.10 <= b <= bottom + 0.12 and abs((x + r) * 0.5 - gate) < 0.35
                ],
            )

    for path in link(rows(), _cost, 200000):
        for a, b in zip(path, path[1:]):
            if (a.x < gate) == (b.x < gate):
                continue
            fraction = (gate - a.x) / (b.x - a.x)
            y = a.bottom + fraction * (b.bottom - a.bottom)
            if not top <= y <= bottom:
                continue
            us = round(a.us + fraction * (b.us - a.us))
            pts = [v for v in path if abs(v.us - us) < 600000]
            sign = 1 if b.x > a.x else -1
            if len(pts) >= 8 and (pts[-1].x - pts[0].x) * sign >= 0.30 * median(v.width for v in pts):
                yield us, y, pts, a, b
                break


def _scan(models, video, result, regions, night, shifts):
    """Sample an independent detector without moving the configured gate."""
    import av
    import cv2

    info = result["source_info"]
    width, height = info["dimensions"]
    x, top, _, bottom = result["line"]
    stride = max(1, round((info.get("frame_rate") or 1) / (15 if night else 30)))

    def feed():
        with av.open(str(video)) as src:
            stream = src.streams.video[0]
            stream.thread_type = "AUTO"
            count = 0
            last = -1
            gray = None
            for count, frame in enumerate(src.decode(stream), 1):
                if (frame.width, frame.height) != (width, height) or frame.pts is None:
                    raise ValueError("Invalid vertical review frame")
                if count == 1:
                    start = frame.pts
                us = round((frame.pts - start) * frame.time_base * 1000000)
                if us <= last:
                    raise ValueError("Invalid vertical review clock")
                last = us
                if not night:
                    prev = gray
                    gray = None
                    if count in regions:
                        gray = cv2.resize(
                            frame.to_ndarray(format="gray"),
                            (512, round(512 * height / width)),
                            interpolation=cv2.INTER_AREA,
                        )
                        if prev is not None:
                            shifts[count] = background_shift(prev, gray, regions[count - 1])
                if (count - 1) % stride:
                    continue
                img = frame.to_ndarray(format="bgr24")
                if night:
                    y = round((top + bottom) * height / 2)
                    pad = round((bottom - top) * height / 2 + 0.07 * height)
                    left, r = max(0, round(x * width) - pad), min(width, round(x * width) + pad)
                    t, b = max(0, y - pad), min(height, y + pad)
                    # Preserve native exposure. Raising gamma washes out the
                    # roof boundary between headlights and bright asphalt.
                    yield SimpleNamespace(bgr=img[t:b, left:r].copy(), item=(count, us, (left, t, r, b)))
                else:
                    yield count, us, img
            if count != result["frames"]:
                raise ValueError("Wrong vertical review frame count")

    if night:
        for view, pred in models.overhead.ordered(feed(), defaultdict(float)):
            n, us, bounds = view.item
            h, w = view.bgr.shape[:2]
            raw = [
                (
                    j,
                    (
                        q.category or "ambiguous",
                        q.conf,
                        (q.x / w, q.y / h, min(1, (q.x + q.w) / w), min(1, (q.y + q.h) / h)),
                    ),
                )
                for j, q in enumerate(pred.detected.detections)
            ]
            yield n, us, encode(view.bgr, raw, bounds, (width, height))
        return

    def detect(batch):
        preds = models.checker[1].predict(
            [im for n, us, im in batch],
            device=models.device,
            imgsz=640,
            rect=True,
            verbose=False,
            classes=[2, 3, 5, 7],
            conf=0.38,
            iou=0.45,
        )
        for (n, us, image), pred in zip(batch, preds, strict=True):
            boxes = pred.boxes.cpu()
            raw = [
                (j, (pred.names[int(k)], float(s), tuple(map(float, bb))))
                for j, (k, s, bb) in enumerate(zip(boxes.cls, boxes.conf, boxes.xyxyn, strict=True))
            ]
            yield n, us, encode(image, raw, (0, 0, width, height), (width, height))

    batch = []
    for item in feed():
        batch.append(item)
        if len(batch) == 12:
            yield from detect(batch)
            batch.clear()
    if batch:
        yield from detect(batch)


def _dark(video):
    import av
    import numpy as np

    with av.open(str(video)) as src:
        levels = [
            np.median(frame.to_ndarray(format="gray")[::8, ::8])
            for _, frame in zip(range(6), src.decode(video=0))
        ]
    return len(levels) == 6 and median(levels) < 68


def _agreement(points, track):
    """Require a tight detector match at the same frame, never nearest time alone."""
    shared = []
    for p in points:
        t = track.get(p.frame)
        if t is None:
            continue
        if (
            abs(t.x - p.x) < 0.35 * min(t.w, p.width)
            and abs(t.box[3] - p.bottom) < 0.35 * min(t.h, p.height)
            and 0.55 <= t.w / p.width <= 1.8
            and 0.55 <= t.h / p.height <= 1.8
        ):
            shared.append(p.frame)
    return shared


def _car_class(row, us, night):
    from study_classification.field_passage_review import _hit, _shape

    views = [
        v
        for v in row.get("passage_check", {}).get("views", ())
        if abs(v["us"] - us) <= 550000 and v["cover"] <= 0.45
    ]
    if night:
        if any(
            _hit(v, k, {"van", "truck", "bus", "motorcycle"}, 0.6) for v in views for k in ("roof", "wide")
        ):
            return False
        return sum(any(_hit(v, k, {"car"}, 0.55, 0.52) for k in ("roof", "wide")) for v in views) >= 2
    if any(
        _hit(v, "uvh", {"LCV", "Truck", "Bus", "Van", "Two-wheeler", "Three-wheeler"}, 0.65)
        or _shape(v, {"van", "pickup", "truck", "bus", "motorcycle"}, 0.7)
        for v in views
    ):
        return False
    agreed = [v for v in views if _shape(v, {"car"}, 0.65) and _hit(v, "local", {"car"}, 0.65, 0.68)]
    return len(agreed) >= 2 and agreed[-1]["us"] - agreed[0]["us"] >= 80000


def _lane_switch(event, lookup, matches):
    """Both halves of a lane-changing ID must already have a separate crossing."""
    k = event["track_id"]
    a, b = (lookup[k][event[key]] for key in ("frame_before", "frame_after"))
    if b.us - a.us > 90000 or abs(a.y - b.y) < 1.3 * max(a.h, b.h):
        return False
    neighbors = [set(), set()]
    for us, y, linked in matches:
        if abs(us - event["elapsed_us"]) > 200000:
            continue
        ids = {
            e["track_id"]
            for e, shared in linked
            if len(shared) >= 5
            and e["direction"] == event["direction"]
            and abs(e["elapsed_us"] - us) < 120000
        }
        for e, shared in linked:
            if e is not event:
                continue
            if max(shared) <= a.frame and abs(a.box[3] - y) < 0.5 * a.h:
                neighbors[0].update(ids - {k})
            if min(shared) >= b.frame and abs(b.box[3] - y) < 0.5 * b.h:
                neighbors[1].update(ids - {k})
    return any(left != right for left in neighbors[0] for right in neighbors[1])


def _reconcile(control, paths, trial, hits, shifts, night):
    line = control["line"]
    kept, rejected, proposals, decisions = [], list(control["rejected"]), [], []
    matches = []
    lookup = {k: {p.frame: p for p in path} for k, path in paths.items()}
    heavy = defaultdict(list)
    for k, row in trial.items():
        if row["trial"] == "HV":
            for p in paths[k]:
                heavy[p.frame].append((k, p))
    for event in control["events"]:
        k = event["track_id"]
        veto = None
        if k in paths and event["reason"] == "original":
            if night and roof_jump(paths[k], event):
                veto = dict(reason="overhead_id_jump")
            elif not night:
                veto = pan_artifact(_window(paths[k], event), event, shifts, line[0])
        if veto:
            rejected.append(dict(event, **veto))
        else:
            kept.append(dict(event))
    multiplicity = Counter(e["track_id"] for e in kept)
    times = [e["elapsed_us"] for e in kept]

    def level(event):
        path = lookup.get(event["track_id"], {})
        return [path[i].box[3] for i in (event["frame_before"], event["frame_after"]) if i in path]

    for us, y, pts, a, b in sorted(hits, key=lambda h: h[0]):
        direction = "positive_to_negative" if b.x > a.x else "negative_to_positive"
        window = kept[bisect_left(times, us - 450000) : bisect_left(times, us + 450000)]
        nearby = [e for e in window if e["direction"] == direction]
        car = all(p.label == "car" or p.score < 0.6 for p in pts)
        votes = sum(p.score >= (0.60 if night else 0.75) and p.label == "car" for p in pts)
        bus = not night and sum(p.score >= 0.80 and p.label == "bus" for p in pts) >= 0.70 * len(pts)
        if not bus and not (car and votes >= (5 if night else 7) and votes >= 0.35 * len(pts)):
            continue
        method = "low_light_roof" if night else "side_sequence"
        measured = support(pts)
        for sample in measured:
            sample[2] = {"bus": "HV", "car": "LV"}.get(sample[2], "UNKNOWN")
        item = dict(
            elapsed_us=us,
            x=line[0],
            bottom=y,
            frame_before=a.frame,
            frame_after=b.frame,
            direction=direction,
            method=method,
            support=measured,
            label="HV" if bus else "LV",
        )
        # Use the independent path to identify a prior unknown only if its
        # own body/roof evidence agrees. No transfer between neighboring IDs.
        linked = []
        for e in nearby:
            k = e["track_id"]
            shared = _agreement(pts, lookup.get(k, {}))
            if len(shared) >= 3:
                linked.append((e, shared))
        if linked:
            if night:
                matches.append((us, y, linked))
            elif len(linked) > 1:
                continue
            for e, shared in sorted(linked, key=lambda pair: abs(pair[0]["elapsed_us"] - us)):
                k = e["track_id"]
                if (
                    car
                    and e["trial"] == "UNKNOWN"
                    and multiplicity[k] == 1
                    and abs(e["elapsed_us"] - us) <= 200000
                    and _car_class(trial[k], e["elapsed_us"], night)
                ):
                    e.update(pre_gate="UNKNOWN", trial="LV", class_reason=method)
                    decisions.append(dict(item, action="classified", track_id=k, shared=shared))
                    break
            continue
        if proposals and us - proposals[-1]["elapsed_us"] < 400000:
            continue
        if night:
            if (
                any(
                    abs(e["elapsed_us"] - us) < 350000
                    and (not level(e) or abs(median(level(e)) - y) < 1.5 * a.height)
                    for e in window
                )
                or len(pts) < 12
                or b.us - a.us > 150000
                or min(sum((p.x - line[0]) * s > 0.22 * p.width for p in pts) for s in (-1, 1)) < 3
                or abs(pts[-1].x - pts[0].x) < 1.2 * a.width
            ):
                continue
        else:
            # The side checker cannot disambiguate a distant queue, a van
            # or a pickup on its own. Recover only a sustained large bus or
            # a passenger body interrupted by a measured heavy vehicle.
            if (
                window
                or min(a.width, b.width) < 0.18
                or min(a.height, b.height) < 0.18
                or min(sum((p.x - line[0]) * s > 0.035 for p in pts) for s in (-1, 1)) < 3
                or abs(pts[-1].x - pts[0].x) < 0.33
            ):
                continue
            if bus:
                ids = {k for p in pts for k, _ in heavy[p.frame]}
                if not any(len(_agreement(pts, lookup[k])) >= 5 for k in ids):
                    continue
            else:
                covered = [
                    p.frame
                    for p in pts
                    if any(
                        q.h > p.height and q.box[0] < p.x < q.box[2] and q.box[3] > p.bottom
                        for _, q in heavy[p.frame]
                    )
                ]
                if len(covered) < 2:
                    continue
                item.update(screened_frames=covered, method="screened_side_car")
        proposals.append(item)
    if night:
        clean = []
        for e in kept:
            if e["reason"] == "original" and _lane_switch(e, lookup, matches):
                rejected.append(dict(e, reason="overhead_lane_switch"))
            else:
                clean.append(e)
        kept = clean
    events, added = add_records(dict(control, events=kept), paths, proposals)
    indexes = Counter()
    for event in events:
        indexes[event["track_id"]] += 1
        event["crossing_index"] = indexes[event["track_id"]]
    records = control.get("line_evidence", []) + decisions + added
    return dict(
        control,
        events=events,
        rejected=rejected,
        line_evidence=records,
        counts=dict(Counter(e["trial"] for e in events)),
        line_counts=dict(Counter(e["action"] for e in records)),
        vertical_review="low_light" if night else "motion",
        skip_reason=None,
    )


def review(models, result, previous, control, video, trace, mode):
    line = result["line"]
    if line[0] != line[2] or line[1] >= line[3] or mode not in ("side", "overhead"):
        return control
    night = mode == "overhead"
    if not night and not any(
        e["trial"] == "UNKNOWN" or e.get("crossing_index", 1) > 1 for e in control["events"]
    ):
        return control
    if night and not _dark(video):
        return control
    if (
        control["source"] != result["source_info"]["sha256"]
        or digest(video) != control["source"]
        or control["line"] != line
        or control["session"] != result["session_id"]
        or control["trace"] != result["counter_replay"]["observations_sha256"]
    ):
        raise ValueError("Mismatched vertical review inputs")
    paths, _, trial = load_paths(result, previous, trace)
    for pair in control["links"]:
        paths[pair["left"]] += paths[pair["right"]]
    regions = {}
    if not night:
        for event in control["events"]:
            window = _window(paths.get(event["track_id"], []), event)
            if window:
                for frame in range(window[0].frame, window[-1].frame + 1):
                    regions[frame] = []
        for path in paths.values():
            for p in path:
                if p.frame in regions:
                    regions[p.frame].append(p.box)
    shifts = {}
    hits = list(crossings(line, _scan(models, video, result, regions, night, shifts)))
    return _reconcile(control, paths, trial, hits, shifts, night)
