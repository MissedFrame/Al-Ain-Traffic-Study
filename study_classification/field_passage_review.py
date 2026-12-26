"""Read-only recheck of unresolved line crossings with local, time-aligned evidence."""

from collections import Counter, defaultdict
import json
import math
from pathlib import Path
from time import perf_counter

from study_classification.field_vehicle_views import digest, observations
from study_classification.field_three_wheeler import _images, POLICY as PREVIOUS
from study_classification.uvh26_matching import match_frame

POLICY = "field_passage_review_v1"
WEIGHTS = {
    "yolov8n": "f59b3d833e2ff32e194b5bb8e08d211dc7c5bdf144b90d2c8412c47ccfc83b36",
    "yolov8s": "1f47a78bf100391c2a140b7ac73a1caae18c32779be7d310658112f7ac9aa78a",
    "yolo11x": "7bc158aa95c0ebfdd87f70f01653c1131b93e92522dbe15c228bcd742e773a24",
}
WINDOW = 1_500_000


def _events(result, previous, controls=0):
    if (
        previous["source"] != result["source_info"]["sha256"]
        or previous["session"] != result["session_id"]
        or previous["policy"] != PREVIOUS
    ):
        raise ValueError("Wrong recording or prior pass")
    labels = {v["track"]: v["trial"] for v in previous["tracks"]}
    if (
        len(labels) != len(previous["tracks"])
        or len(labels) != len(result["tracks_detail"])
        or any(
            t["track_id"] not in labels
            or (t["study_class"] != "UNKNOWN" and labels[t["track_id"]] != t["study_class"])
            for t in result["tracks_detail"]
        )
    ):
        raise ValueError("Incompatible track inventory")
    events = defaultdict(list)
    for e, old in zip(result.get("events", ()), previous["events"], strict=True):
        k = e["track_id"]
        if dict(e, trial=labels[k]) != old:
            raise ValueError("Passage identity or timing changed")
        if labels[k] == "UNKNOWN" or k in events or controls > 0:
            if labels[k] != "UNKNOWN" and k not in events:
                controls -= 1
            events[k].append(e["elapsed_us"])
    return events


def _choose(rows, time):
    # Preserve a view right at the line. Spread the rest across the visible
    # approach and exit, including frames that clear a partial obstruction.
    if len(rows) < 2:
        return []
    gap = min(200_000, max(30_000, (rows[-1]["us"] - rows[0]["us"]) // 8))
    chosen = [min(rows, key=lambda v: (abs(v["us"] - time), -v["quality"]))]
    while len(chosen) < 8:
        options = []
        for v in rows:
            dt = min(abs(v["us"] - s["us"]) for s in chosen)
            if dt >= gap:
                options.append((v["quality"] * math.sqrt(min(dt / gap, 3)), v))
        if not options:
            break
        chosen.append(max(options, key=lambda x: x[0])[1])
    return sorted(chosen, key=lambda v: v["frame"])


def _focus(image, boxes, key, *, side=None):
    h, w = image.shape[:2]
    x, y, b, z = boxes[key]
    size = max((b - x) * w, (z - y) * h)
    if side is None:
        side = max(240, round(size * (5 if size < 80 else 2.7)))
    width, height = min(w, side), min(h, side)
    left = max(0, min(w - width, round((x + b) * w / 2 - width / 2)))
    top = max(0, min(h - height, round((y + z) * h / 2 - height / 2)))
    local = {}
    for k, (x, y, b, z) in boxes.items():
        x, y = max(0, (x * w - left) / width), max(0, (y * h - top) / height)
        b, z = min(1, (b * w - left) / width), min(1, (z * h - top) / height)
        if b > x and z > y:
            local[k] = (x, y, b, z)
    return image[top : top + height, left : left + width].copy(), local


def collect(result, previous, video, archive, directory, controls=0):
    import av
    import cv2

    directory = Path(directory)
    events = _events(result, previous, controls)
    tracks = {x["track_id"]: x for x in result["tracks_detail"]}
    with av.open(str(video)) as src:
        st = src.streams.video[0]
        w, h = st.width, st.height
    rows = defaultdict(list)
    for fid, us, boxes in observations(result, archive, recover=True):
        for k, x, y, b, z in boxes:
            if k not in events or not any(abs(us - t) <= WINDOW for t in events[k]):
                continue
            if not (0 <= x < b <= 1 and 0 <= y < z <= 1):
                raise ValueError("Invalid target geometry")
            width, height = w * (b - x), h * (z - y)
            if min(width, height) < 13:
                continue
            area = (b - x) * (z - y)
            cover = max(
                (
                    max(0, min(b, c) - max(x, a)) * max(0, min(z, f) - max(y, d)) / area
                    for other, a, d, c, f in boxes
                    if k != other
                ),
                default=0.0,
            )
            if cover > 0.60:
                continue
            edge = min(x, y, 1 - b, 1 - z) < 0.002
            quality = math.sqrt(width * height) * (1 - cover) ** 2 * (0.45 if edge else 1)
            rows[k].append(
                dict(
                    track=k,
                    frame=fid,
                    us=us,
                    box=[x, y, b, z],
                    cover=round(cover, 4),
                    edge=edge,
                    width=round(width),
                    height=round(height),
                    quality=round(quality, 3),
                    early=fid < tracks[k]["first_frame"],
                )
            )
    selected = {}
    for k, times in events.items():
        choices = {
            v["frame"]: v
            for t in times
            for v in _choose([p for p in rows[k] if abs(p["us"] - t) <= WINDOW], t)
        }
        selected[k] = list(choices.values())
    directory.mkdir(parents=True, exist_ok=False)
    views = []
    for k, v, image, local in _images(video, result, archive, selected, context=_focus):
        name = f"{k}-{v['frame']}.png"
        bgr = image[:, :, ::-1]
        ih, iw = bgr.shape[:2]
        x, y, b, z = local[k]
        pad = 0.12 if min(v["width"], v["height"]) >= 52 else 0.16
        dx, dy = pad * (b - x), pad * (z - y)
        patch = bgr[
            max(0, int((y - dy) * ih)) : math.ceil((z + dy) * ih),
            max(0, int((x - dx) * iw)) : math.ceil((b + dx) * iw),
        ]
        for path, img in ((name, patch), ("context-" + name, bgr)):
            ok, buf = cv2.imencode(".png", img, [cv2.IMWRITE_PNG_COMPRESSION, 1])
            if not ok:
                raise ValueError("Cannot encode evidence")
            (directory / path).write_bytes(buf)
        views.append(
            dict(
                v,
                name=name,
                pad=pad,
                local=local,
                sha256=digest(directory / name),
                context_sha256=digest(directory / ("context-" + name)),
            )
        )
    meta = dict(
        source=previous["source"],
        session=previous["session"],
        frames=result["frames"],
        policy=POLICY,
        controls=controls,
        views=views,
        overhead=result["profile"].get("scene_profile", "").startswith("overhead"),
    )
    with (directory / "views.json").open("x", encoding="utf8") as f:
        json.dump(meta, f, allow_nan=False)
    return meta


def _load(directory, v):
    import cv2
    import numpy as np

    path = directory / ("context-" + v["name"])
    if digest(path) != v["context_sha256"]:
        raise ValueError("Changed scene crop")
    return cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), 1)


def _save(directory, model, weights, scores, elapsed):
    data = dict(
        index=digest(directory / "views.json"), model=model, weights=weights, scores=scores, seconds=elapsed
    )
    with (directory / (model + ".json")).open("x", encoding="utf8") as f:
        json.dump(data, f, allow_nan=False)


def _associate(v, detections):
    tracks = {int(k): box for k, box in v["local"].items()}
    found = match_frame(tracks, detections).get(v["track"])
    if not found:
        return None
    return dict(
        raw=found.raw_label,
        confidence=round(found.confidence, 6),
        overlap=round(found.overlap, 6),
        label=found.study_class,
    )


def specialist(directory, detector):
    from study_classification.field_three_wheeler import WEIGHTS as UVH
    from study_classification.uvh26_revised import compare_queries

    views = json.loads((directory / "views.json").read_text(encoding="utf8"))["views"]
    scores = {}
    start = perf_counter()
    for n in range(0, len(views), 4):
        batch = views[n : n + 4]
        output = detector.predict_query_evidence([_load(directory, v)[:, :, ::-1].copy() for v in batch])
        for v, q in zip(batch, output, strict=True):
            scores[v["name"]] = _associate(v, compare_queries(q)[1])
    _save(directory, "uvh", UVH, scores, perf_counter() - start)


def roofs(directory, model):
    from types import SimpleNamespace
    from vision.field_overhead import DIGEST

    views = json.loads((directory / "views.json").read_text(encoding="utf8"))["views"]
    windows = (SimpleNamespace(bgr=_load(directory, v), item=v) for v in views)
    _score_roofs(directory, model, windows, "roof", DIGEST)


def wide_roofs(result, video, archive, directory, model):
    """Check road context at a second scale. Both scales share one timestamp."""
    from types import SimpleNamespace
    from vision.field_overhead import DIGEST

    meta = json.loads((directory / "views.json").read_text(encoding="utf8"))
    if not meta["overhead"] or meta["source"] != result["source_info"]["sha256"]:
        raise ValueError("Wrong overhead recording")
    selection = defaultdict(list)
    for v in meta["views"]:
        selection[v["track"]].append(v)

    def wider(image, boxes, key):
        x, y, b, z = boxes[key]
        h, w = image.shape[:2]
        side = min(h, w, max(380, round(9 * max((b - x) * w, (z - y) * h))))
        return _focus(image, boxes, key, side=side)

    def stream():
        for _, view, rgb, boxes in _images(video, result, archive, selection, context=wider):
            yield SimpleNamespace(bgr=rgb[:, :, ::-1].copy(), item=dict(view, local=boxes))

    _score_roofs(directory, model, stream(), "wide", DIGEST)


def _score_roofs(directory, model, windows, key, sha):
    scores = {}
    start = perf_counter()
    for window, prediction in model.ordered(windows, defaultdict(float)):
        h, w = window.bgr.shape[:2]
        detections = [
            (
                box.category or "ambiguous",
                float(box.conf),
                (box.x / w, box.y / h, min(1, (box.x + box.w) / w), min(1, (box.y + box.h) / h)),
            )
            for box in prediction.detected.detections
        ]
        scores[window.item["name"]] = _associate(window.item, detections)
    _save(directory, key, sha, scores, perf_counter() - start)


def load_checker(path):
    from ultralytics import YOLO

    path = Path(path)
    if path.stem not in WEIGHTS or digest(path) != WEIGHTS[path.stem]:
        raise ValueError("Expected a verified vehicle checkpoint")
    return path.stem, YOLO(str(path), task="detect")


def local_check(directory, checker, device="cpu", batch_size=4):
    name, model = checker
    views = json.loads((directory / "views.json").read_text(encoding="utf8"))["views"]
    start = perf_counter()
    scores = {}
    for n in range(0, len(views), batch_size):
        batch = views[n : n + batch_size]
        images = [_load(directory, v) for v in batch]
        output = model.predict(
            images,
            device=device,
            imgsz=640,
            rect=False,
            verbose=False,
            classes=[1, 2, 3, 5, 7],
            conf=0.35,
            iou=0.45,
        )
        for v, p in zip(batch, output, strict=True):
            boxes = p.boxes.cpu()
            raw = [
                (p.names[int(k)], float(score), tuple(map(float, bb)))
                for k, score, bb in zip(boxes.cls, boxes.conf, boxes.xyxyn, strict=True)
            ]
            scores[v["name"]] = _associate(v, raw)
    _save(directory, name, WEIGHTS[name], scores, perf_counter() - start)


def _spans(rows, time, number=3, span=130_000, near=450_000):
    return (
        len(rows) >= number
        and rows[-1]["us"] - rows[0]["us"] >= span
        and any(not v["early"] and not v["edge"] for v in rows)
        and any(abs(v["us"] - time) <= near for v in rows)
    )


def _hit(v, model, classes, score=0.60, iou=0.50):
    m = v.get(model)
    return bool(m and m["raw"] in classes and m["confidence"] >= score and m["overlap"] >= iou)


def _shape(v, classes, threshold=0.60):
    return v["body"] in classes and v["score"] >= threshold and v["margin"] >= 0.14


def _consistent_size(rows):
    # Perspective can double both dimensions on a time-lapse. Check shape
    # separately so a wide car appearing on a narrow rider ID vetoes the vote.
    for a, b in zip(rows, rows[1:]):
        if b["us"] - a["us"] > 500_000:
            continue
        wr = b["width"] / a["width"]
        hr = b["height"] / a["height"]
        if not 0.5 <= wr / hr <= 2 or max(wr, hr, 1 / wr, 1 / hr) > 3:
            return False
    return True


def _passenger_conflict(rows):
    return any(
        _hit(v, "uvh", {"LCV", "Van", "Truck", "Tempo-traveller", "Mini-bus", "Minibus",
                        "Bus", "Three-wheeler", "Two-wheeler"}, 0.50, 0.50)
        or _hit(v, "local", {"truck", "bus", "motorcycle", "bicycle"}, 0.55, 0.50)
        or _shape(v, {"pickup", "truck", "bus", "van", "motorcycle", "three_wheeler"}, 0.65)
        for v in rows
    )


def _edge_car(rows, time):
    """A side-on car leaving the frame can shrink abruptly in width only."""
    if not rows or _passenger_conflict(rows):
        return False
    near = min(rows, key=lambda v: abs(v["us"] - time))
    local = [v for v in rows if near["us"] <= v["us"] <= time + 450_000]
    if (near["edge"] or near["early"] or abs(near["us"] - time) > 100_000
            or len(local) < 3 or not local[-1]["edge"] or local[-1]["width"] >= near["width"]
            or min(v["height"] for v in local) < 100
            or max(v["height"] for v in local) > 1.5 * min(v["height"] for v in local)):
        return False
    agreed = [v for v in local if _shape(v, {"car"}, 0.80) and _hit(v, "local", {"car"}, 0.70, 0.70)]
    typed = [v for v in local if _shape(v, {"car"}, 0.80)
             and _hit(v, "uvh", {"SUV", "Hatchback", "Sedan"}, 0.75, 0.70)]
    return (near in typed and len(agreed) >= 3
            and sum(v in agreed for v in typed) >= 2
            and _spans(typed, time, 2, 100_000) and agreed[-1]["us"] - agreed[0]["us"] >= 150_000)


def _passenger_agreement(track, rows, time):
    """Independent detector agreement when a distant body crop is inconclusive."""
    if track["label"] != "car" or len(rows) < 3 or _passenger_conflict(rows):
        return None
    cars = [v for v in rows if _hit(v, "uvh", {"Hatchback", "Sedan", "SUV"}, 0.55, 0.65)]
    together = [v for v in cars if _hit(v, "local", {"car"}, 0.45, 0.60)]
    nearest = min(rows, key=lambda v: abs(v["us"] - time))
    if (track["label_consistent"] and min(nearest["width"], nearest["height"]) <= 64
            and len(cars) * 2 >= len(rows) and _spans(cars, time, 4, 400_000)
            and _spans(together, time, 2, 150_000)):
        return "distant_car_agreement"
    # An oblique view may change the primary class as a vehicle turns.
    # Require the whole visible sequence to agree on both shape and detection.
    if (all(_shape(v, {"car"}, 0.55) and _hit(v, "local", {"car"}, 0.70, 0.65) for v in rows)
            and _spans(together, time, 3, 300_000, 200_000)
            and _spans(rows, time, 5, 700_000)):
        return "passenger_body_sequence"
    return None


def decide(track, views, time, overhead):
    """Score one crossing, never extrapolating identity through another passage."""
    rows = [v for v in views if abs(v["us"] - time) <= WINDOW and v["cover"] <= 0.45]
    if any(b["frame"] <= a["frame"] or b["us"] <= a["us"] for a, b in zip(rows, rows[1:])):
        raise ValueError("Non-unique passage observation")
    if len(rows) < 3 or not any(abs(v["us"] - time) <= 350_000 for v in rows):
        return None, "insufficient_line_views"
    # Never count closely spaced renderings as independent evidence.
    kept = []
    for v in rows:
        if not kept or v["us"] - kept[-1]["us"] >= 30_000:
            kept.append(v)
    rows = kept
    if not _consistent_size(rows):
        if not overhead and track["label"] == "car" and _edge_car(rows, time):
            return "LV", "edge_car_agreement"
        return None, "abrupt_size_change"
    label = track["label"]
    stable = track["label_consistent"]
    moto = [v for v in rows if _hit(v, "uvh", {"Two-wheeler"}, 0.75, 0.45)]
    cars = [v for v in rows if _hit(v, "uvh", {"Hatchback", "Sedan", "SUV"}, 0.68, 0.55)]
    large = [v for v in rows if _hit(v, "uvh", {"Bus", "Truck"}, 0.68, 0.55)]
    rickshaw = [v for v in rows if _hit(v, "uvh", {"Three-wheeler"}, 0.75, 0.55)]
    van = [v for v in rows if _hit(v, "uvh", {"Van", "LCV", "Tempo-traveller", "Minibus"}, 0.70, 0.55)]
    if overhead:
        # The general road-view detector often calls a small roof a rider.
        # Require the native overhead plane and a separate roof-shape vote.
        if label == "car" and stable:
            roof = [v for v in rows if any(_hit(v, size, {"car"}, 0.60, 0.60) for size in ("roof", "wide"))]
            shape = [v for v in rows if _shape(v, {"car"}, 0.45)]
            if any(
                any(
                    _hit(v, size, {"van", "bus", "truck", "motorcycle"}, 0.75, 0.60)
                    for size in ("roof", "wide")
                )
                or _shape(v, {"van", "truck", "bus", "motorcycle"}, 0.8)
                for v in rows
            ):
                return None, "competing_roof_type"
            if (
                _spans(shape, time, 4, 500_000)
                and len(shape) * 2 >= len(rows)
                and any(
                    _spans(group, time, 4, 500_000) and sum(v in shape for v in group) >= 2
                    for group in (roof, cars)
                )
            ):
                return "LV", "overhead_car"
        if (
            stable
            and label == "motorcycle"
            and _spans(moto, time, 5, 600_000)
            and len(moto) * 4 >= len(rows) * 3
            and not (large or cars or rickshaw or van)
            and not any(_shape(v, {"car", "truck", "bus", "van"}, 0.70) for v in rows)
        ):
            return "MC", "overhead_rider"
        return None, "insufficient_overhead_agreement"
    if rickshaw:
        return None, "competing_three_wheeler"
    if _spans(large, time) and label in ("bus", "truck") and not (cars or moto):
        # A pickup or commercial van can fool a general truck detector.
        # Require a heavy UVH class, a large-vehicle box on the same frames
        # and support from the original track. Reject repeated LCV votes.
        together = [v for v in large if _hit(v, "local", {"bus", "truck"}, 0.50, 0.50)]
        if (
            len(van) < 2
            and len(large) >= 2 * len(van)
            and _spans(together, time, 2, 60_000)
            and (stable or len(together) >= 3)
            and not any(_hit(v, "local", {"car", "motorcycle"}, 0.8, 0.6) for v in rows)
        ):
            return "HV", "heavy_vehicle_consensus"
    if label in ("truck", "bus") and not (van or moto or cars):
        # Occlusion can leave reliable matches at only one end of a track.
        # Bridge to the line only if both the body and general detector agree
        # across a continuous sequence including the crossing.
        freight = [
            v
            for v in rows
            if _hit(v, "local", {"bus", "truck"}, 0.65, 0.60) and _shape(v, {"truck", "bus"}, 0.60)
        ]
        strong = [v for v in large if _hit(v, "uvh", {"Truck", "Bus"}, 0.82, 0.70)]
        if (
            _spans(freight, time, 4, 700_000)
            and _spans(strong, time, 2, 200_000, 1_000_000)
            and any(v in strong for v in freight)
            and not any(_hit(v, "local", {"car", "motorcycle"}, 0.65, 0.55) for v in rows)
            and not any(b["us"] - a["us"] > 650_000 for a, b in zip(rows, rows[1:]))
        ):
            return "HV", "partially_visible_heavy"
    if _spans(cars, time) and label == "car" and not (large or moto or van):
        together = [v for v in cars if _hit(v, "local", {"car"}, 0.55, 0.55)]
        if (
            _spans(together, time, 2, 100_000)
            and (stable or sum(_shape(v, {"car"}, 0.65) for v in together) >= 3)
            and not any(_shape(v, {"van", "pickup", "truck", "bus"}, 0.80) for v in rows)
            and sum(_shape(v, {"other"}, 0.75) for v in rows) < len(rows) / 2
        ):
            return "LV", "passenger_car_consensus"
    if stable and label == "car" and not (large or van or moto):
        # Require a sustained independent body vote for a passenger vehicle
        # when the specialist has no mapped subclass for the body style.
        agreed = [v for v in rows if _hit(v, "local", {"car"}, 0.65, 0.60) and _shape(v, {"car"}, 0.65)]
        if (
            _spans(agreed, time, 4, 500_000)
            and len(agreed) * 2 >= len(rows)
            and not any(
                _hit(v, "local", {"truck", "bus", "motorcycle"}, 0.70, 0.50)
                or _shape(v, {"van", "pickup", "truck", "bus"}, 0.70)
                for v in rows
            )
        ):
            return "LV", "car_shape_and_detector"
    if not (large or van or moto) and any(_hit(v, "uvh", {"MUV"}, 0.80, 0.65) for v in rows):
        # MUV is ambiguous. The subclass alone is never an LV vote.
        passenger = [v for v in rows if _hit(v, "local", {"car"}, 0.80, 0.65)]
        bodies = [v for v in passenger if _shape(v, {"car"}, 0.60)]
        if (
            _spans(passenger, time, 5, 700_000)
            and _spans(bodies, time, 3, 400_000)
            and all(v["body"] == "car" for v in rows)
            and all(v["cover"] <= 0.25 for v in rows)
            and not any(_hit(v, "local", {"truck", "bus", "motorcycle"}, 0.70, 0.55) for v in rows)
        ):
            return "LV", "passenger_shape_consensus"
    # Narrow overlapping cars and riders can look alike. Recover the rider
    # only with support from its own body and the traffic-specific detector.
    if _spans(moto, time) and not (large or cars or van):
        together = [v for v in moto if _shape(v, {"motorcycle"}, 0.70)]
        if (
            _spans(together, time, 2, 80_000)
            and len(moto) * 3 >= len(rows) * 2
            and (label == "motorcycle" or len(together) >= 3)
            and not any(_hit(v, "local", {"car", "truck", "bus"}, 0.70, 0.50) for v in rows)
        ):
            return "MC", "rider_and_body"
    agreement = _passenger_agreement(track, rows, time)
    if agreement:
        return "LV", agreement
    return None, "no_passage_consensus"


def evidence(directory, previous, model):
    from study_classification import field_body
    from study_classification.field_wheel_body import observation
    from study_classification.field_three_wheeler import WEIGHTS as UVH
    from vision.field_overhead import DIGEST

    index = directory / "views.json"
    meta = json.loads(index.read_text(encoding="utf8"))
    index_hash = digest(index)
    names = {v["name"] for v in meta["views"]}
    weights = {"body": field_body.FILES["model.safetensors"], "uvh": UVH}
    if meta["overhead"]:
        weights["roof"] = weights["wide"] = DIGEST
    else:
        weights[model] = WEIGHTS[model]
    scores = {}
    if (
        len(names) != len(meta["views"])
        or meta["source"] != previous["source"]
        or meta["session"] != previous["session"]
        or previous["body_sha256"] != weights["body"]
        or meta["policy"] != POLICY
    ):
        raise ValueError("Different passage index or session")
    for key, sha in weights.items():
        data = json.loads((directory / (key + ".json")).read_text(encoding="utf8"))
        if (
            data["index"] != index_hash
            or data["weights"] != sha
            or set(data["scores"]) != names
            or (key != "body" and data["model"] != key)
        ):
            raise ValueError("Invalid scores for " + key)
        if key == "body" and (
            data["session"] != meta["session"]
            or data["source"] != meta["source"]
            or (data.get("mode") == "aerial_oriented_v1") != meta["overhead"]
        ):
            raise ValueError("Different body model view or camera")
        scores[key] = data["scores"]
    by_id = defaultdict(list)
    for v in meta["views"]:
        name = v["name"]
        row = observation(
            {k: value for k, value in v.items() if k != "local"}, scores["body"][name], [], meta["overhead"]
        )
        for key in weights:
            if key == "body":
                continue
            match = scores[key][name]
            if match and any(not 0 <= match[k] <= 1 for k in ("overlap", "confidence")):
                raise ValueError("Invalid match quality")
            row["local" if key == model else key] = match
        by_id[v["track"]].append(row)
    return meta, by_id, weights


def apply_review(result, previous, directory, model):
    """Only change unknowns. A repeated track must agree at every passage."""
    meta, by_id, weights = evidence(Path(directory), previous, model)
    events = _events(result, previous, meta["controls"])
    if (
        not set(by_id).issubset(events)
        or result["frames"] != meta["frames"]
        or result["profile"].get("scene_profile", "").startswith("overhead") != meta["overhead"]
    ):
        raise ValueError("Incompatible passage evidence")
    raw = {t["track_id"]: t for t in result["tracks_detail"]}
    rows = []
    for old in previous["tracks"]:
        k = old["track"]
        row = dict(old, pre_review=old["trial"])
        if k in events:
            views = by_id[k]
            track = raw[k]
            if any(
                v["frame"] < track["first_frame"] - 2
                or v["frame"] > track["last_frame"]
                or v["early"] != (v["frame"] < track["first_frame"])
                or not any(abs(v["us"] - time) <= WINDOW for time in events[k])
                for v in views
            ):
                raise ValueError("Evidence outside the passage")
            checks = [decide(track, views, time, meta["overhead"]) for time in events[k]]
            labels = {label for label, reason in checks}
            proposal = checks[0][0] if len(labels) == 1 else None
            row["passage_check"] = dict(proposal=proposal, checks=checks, views=views)
            if proposal and old["trial"] == "UNKNOWN":
                row.update(trial=proposal, stage="passage_review", reason=checks[0][1])
        rows.append(row)
    lookup = {v["track"]: v["trial"] for v in rows}
    revised = [dict(e, trial=lookup[e["track_id"]]) for e in result.get("events", ())]

    def totals(values):
        tally = Counter(values)
        return {k: tally[k] for k in ("LV", "MV", "HV", "MC", "3W", "UNKNOWN")}

    return dict(
        previous,
        tracks=rows,
        events=revised,
        policy=POLICY,
        previous_policy=PREVIOUS,
        passage_weights=weights,
        passage_model="visdrone" if meta["overhead"] else model,
        trial_counts=totals(lookup.values()),
        trial_crossing_counts=totals(e["trial"] for e in revised),
    )
