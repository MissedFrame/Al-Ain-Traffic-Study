"""Select original vehicle views for an opt-in, downstream field classification pass."""
from collections import defaultdict
import gzip
import hashlib
import json
import math
from pathlib import Path

from vision.field_geometry import iter_geometry

INTERVAL_US = 200_000
MAX_VIEWS = 5


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def observations(result, archive=None, *, recover=False):
    """Embedded field geometry or lossless per-frame tracker trace from the replay runner."""
    if archive is None:
        yield from iter_geometry(result["frame_geometry"])
        return
    if digest(archive) != result["counter_replay"]["observations_sha256"]:
        raise ValueError("Wrong observations for this result")
    starts = {t["track_id"]: t["first_frame"] for t in result["tracks_detail"]} if recover else {}
    previous = -1
    with gzip.open(archive, "rt") as f:
        for frame, line in enumerate(f, 1):
            us, rows = json.loads(line)
            if type(us) is not int or us <= previous:
                raise ValueError("Non-monotonic trace")
            previous = us
            seen = set()
            boxes = []
            for key, confirmed, left, top, right, bottom in rows:
                if type(key) is not int or key < 1 or key in seen or confirmed not in (0, 1):
                    raise ValueError("Invalid trace observation")
                seen.add(key)
                # Retain the two real detections leading into confirmation.
                # Never include tentative-only IDs or fill gaps with predictions.
                if confirmed or 0 < starts.get(key, 0) - frame <= 2:
                    boxes.append((key, left, top, right, bottom))
            yield frame, us, boxes


def choose(views):
    """Keep large clear observations, with temporal separation and a bounded budget."""
    selected = []
    for item in sorted(views, key=lambda v: (-v["quality"], v["frame"])):
        if all(abs(v["us"] - item["us"]) >= INTERVAL_US for v in selected):
            selected.append(item)
            if len(selected) == MAX_VIEWS:
                break
    return sorted(selected, key=lambda v: v["frame"])


def adaptive_views(candidates):
    """Spread crops over a short trajectory while preferring clear observations."""
    if len(candidates) < 2:
        return []
    times = [v["us"] for v in candidates]
    span = max(times) - min(times)
    spacing = max(30_000, min(INTERVAL_US, span // 4))
    selected = [max(candidates, key=lambda v: v["quality"])]
    while len(selected) < 4:
        options = []
        for view in candidates:
            gap = min(abs(view["us"] - item["us"]) for item in selected)
            if gap >= spacing:
                options.append((view["quality"] * min(3, gap/spacing)**.5, view))
        if not options:
            break
        selected.append(max(options, key=lambda item: item[0])[1])
    return sorted(selected, key=lambda v: v["frame"])


def collect(media, result, out, *, archive=None, recovery_ids=None, crossing_window_us=None):
    import av
    import cv2

    expected = result["source_info"]["sha256"]
    if digest(media) != expected:
        raise ValueError("Video hash does not match the run")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    tracks = {t["track_id"]: t for t in result["tracks_detail"]}
    if len(tracks) != len(result["tracks_detail"]):
        raise ValueError("Duplicate track ID")
    windows = defaultdict(list)
    if crossing_window_us is not None:
        if recovery_ids is None or crossing_window_us <= 0:
            raise ValueError("Crossing selection needs recovery IDs and a positive window")
        for e in result.get("events", ()):
            windows[e["track_id"]].append(e["elapsed_us"])
    selected = defaultdict(list)
    with av.open(str(media)) as container:
        st = container.streams.video[0]
        st.thread_count = 4
        w, h = st.width, st.height
        start = None
        count = 0
        recovery = recovery_ids is not None
        for fid, us, boxes in observations(result, archive, recover=recovery):
            if start is None:
                start = fid
            if fid != start + count:
                raise ValueError("Trace frame number mismatch")
            count += 1
            for k, x, y, b, z in boxes:
                if not 0 <= x < b <= 1 or not 0 <= y < z <= 1:
                    raise ValueError("Invalid box")
                if k not in tracks:
                    raise ValueError("Missing track")
                if recovery and k not in recovery_ids:
                    continue
                if crossing_window_us is not None and not any(
                        abs(t-us) <= crossing_window_us for t in windows[k]):
                    continue
                width, height = (b-x)*w, (z-y)*h
                if min(width, height) < 18 or min(x, y, 1-b, 1-z) < (.001 if recovery else .003):
                    continue
                area = (b-x)*(z-y)
                cover = max((max(0., min(b, bx)-max(x, ax))*max(0., min(z, by)-max(y, ay))/area
                             for other, ax, ay, bx, by in boxes if other != k), default=0.)
                if cover > (.35 if recovery else .55):
                    continue
                quality = math.sqrt(width*height)*(1-cover)**2
                selected[k].append(dict(frame=fid, us=us, box=[x,y,b,z], width=round(width),
                                        height=round(height), cover=round(cover,4), quality=round(quality,3)))
        if count != result["frames"]:
            raise ValueError("Incomplete trace")
        passage = defaultdict(list)
        if recovery and result["profile"].get("scene_profile","").startswith("overhead"):
            for event in result.get("events", ()):
                passage[event["track_id"]].append(event["elapsed_us"])
        by_frame = defaultdict(list)
        for key, candidates in selected.items():
            if len(passage[key]) == 1:
                near = [v for v in candidates if abs(v["us"] - passage[key][0]) <= 1_200_000]
                if len(near) >= 3:
                    candidates = near
            for v in (adaptive_views(candidates) if recovery else choose(candidates)):
                if recovery:
                    v["early"] = v["frame"] < tracks[key]["first_frame"]
                by_frame[v["frame"]].append((key,v))
        views = []
        decoded = 0
        for decoded, frame in enumerate(container.decode(st), 1):
            targets = by_frame.pop(start+decoded-1, ())
            if not targets:
                continue
            image = frame.to_ndarray(format="bgr24")
            if image.shape[:2] != (h,w):
                raise ValueError("Frame size changed")
            for key, v in targets:
                x,y,b,z = v["box"]
                pad = .05
                if recovery:
                    # More road context for very small vehicles. Count only
                    # original pixels when measuring support for a wheel.
                    pad = .16 if min(v["width"], v["height"]) < 52 else .08
                    v["pad"] = pad
                px, py = pad*(b-x), pad*(z-y)
                patch = image[max(0,int((y-py)*h)):min(h,math.ceil((z+py)*h)),
                              max(0,int((x-px)*w)):min(w,math.ceil((b+px)*w))]
                if max(patch.shape[:2]) > 512:
                    ratio = 512 / max(patch.shape[:2])
                    patch = cv2.resize(patch, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
                name = f"{key}-{v['frame']}.png"
                ok, data = cv2.imencode(".png", patch, [cv2.IMWRITE_PNG_COMPRESSION, 1])
                if not ok:
                    raise ValueError("Crop encoding failed")
                (out/name).write_bytes(data)
                views.append(dict(**v, track=key, name=name, sha256=hashlib.sha256(data).hexdigest()))
        if decoded != count or by_frame:
            raise ValueError("Decoded frame count does not match trace")
    index = dict(source=expected, session=result["session_id"], frames=count, views=views)
    if recovery:
        index["selection"] = "adaptive_v1"
        if crossing_window_us is not None:
            index["crossing_window_us"] = crossing_window_us
        index["track_ids"] = sorted(recovery_ids)
        index["first_frame"] = start
    (out/"views.json").write_text(json.dumps(index,separators=(",",":")),encoding="utf8")
    return index
