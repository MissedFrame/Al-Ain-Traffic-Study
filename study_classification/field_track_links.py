"""Join evidence, never counts, across isolated short gaps in a recording."""
from bisect import bisect_right
from collections import defaultdict
from functools import lru_cache
from math import hypot
import json
from pathlib import Path

from study_classification.field_vehicle_views import digest, observations

GAP_US = 400_000


def endpoint(points, end):
    """Estimate velocity in normalized coordinates using actual detections."""
    if len(points) < 3:
        return None
    seq = list(reversed(points[-6:])) if end else points[:6]
    us,x,y,w,h = seq[0]
    choices = [v for v in seq[1:] if 50_000 <= abs(v[0]-us) <= 220_000]
    if not choices:
        return None
    tm,xx,yy,_,_ = choices[-1]
    return us,x,y,w,h,(xx-x)/(tm-us),(yy-y)/(tm-us)


def motion_match(a,b):
    if a is None or b is None:
        return False
    t,x,y,w,h,u,v = a
    tt,xx,yy,ww,hh,uu,vv = b
    dt = tt-t
    if not 0 < dt <= GAP_US or not (.72 < w/ww < 1.39 and .72 < h/hh < 1.39):
        return False
    dx,dy = xx-x,yy-y
    # Both endpoints must predict the opposite end. Avoid stationary objects
    # that reappear after long occlusions and vehicles moving in opposite lanes.
    if dt > 180_000 and hypot(dx/w,dy/h) < .08:
        return False
    if u*uu/w**2 + v*vv/h**2 < -1e-13:
        return False
    return (hypot((dx-u*dt)/w, (dy-v*dt)/h) < .38
            and hypot((dx-uu*dt)/ww, (dy-vv*dt)/hh) < .38)


def unambiguous(candidates):
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for a,b in candidates:
        outgoing[a].append(b)
        incoming[b].append(a)
    return [(a,b) for a,b in candidates if len(outgoing[a]) == len(incoming[b]) == 1]


def discontinuous(points):
    """Flag abrupt jumps in scale, unexplained motion or a lost observation gap."""
    for a,b in zip(points, points[1:]):
        dt = b[0]-a[0]
        if dt > 300_000:
            return True
        displacement = hypot((a[1]-b[1])/max(a[3],b[3]), (a[2]-b[2])/max(a[4],b[4]))
        if displacement > .45 + 4*dt/1_000_000:
            return True
        if max(a[3]/b[3],b[3]/a[3],a[4]/b[4],b[4]/a[4]) > 1.55:
            return True
    return False


def support_window(points, times):
    """Include every observation between evidence and passages, bracketing each line hit."""
    if not points or not times:
        return []
    clock = [p[0] for p in points]
    start = max(0, bisect_right(clock, min(times))-1)
    end = bisect_right(clock, max(times))
    if end and clock[end-1] < max(times):
        end += 1
    return points[start:end]


def link_tracks(result, archive, original, recovery, target):
    """Give each endpoint at most one match. Never propagate across chains."""
    import cv2
    import numpy as np
    indices = [Path(folder)/"views.json" for folder in (original,recovery)]
    old, new = [json.loads(p.read_text(encoding="utf8")) for p in indices]
    if any(q["source"] != result["source_info"]["sha256"] or q["session"] != result["session_id"]
           for q in (old,new)):
        raise ValueError("Different media in track linker")
    eligible = set(new["track_ids"])
    tracks = {t["track_id"]: t for t in result["tracks_detail"]}
    patches = defaultdict(list)
    for meta, location in ((old,original),(new,recovery)):
        for view in meta["views"]:
            if (view["track"] in eligible) == (meta is new):
                patches[view["track"]].append((view, Path(location)))
    paths = defaultdict(list)
    n = 0
    for _,us,boxes in observations(result, archive, recover=True):
        n += 1
        for k,l,t,r,b in boxes:
            if not (0 <= l < r <= 1 and 0 <= t < b <= 1) or k not in tracks:
                raise ValueError("Invalid trajectory")
            paths[k].append((us,(l+r)/2,(t+b)/2,r-l,b-t))
    if n != result["frames"]:
        raise ValueError("Incomplete observations")
    starts = sorted((pts[0][0],k) for k,pts in paths.items())
    times = [t for t,k in starts]
    candidates = []
    for a,pts in paths.items():
        t = pts[-1][0]
        stop = endpoint(pts,True)
        if not stop:
            continue
        for _,b in starts[bisect_right(times,t):bisect_right(times,t+GAP_US)]:
            if motion_match(stop,endpoint(paths[b],False)):
                candidates.append((a,b))

    @lru_cache(maxsize=256)
    def appearance(key, end):
        if not patches[key]:
            return None
        view,folder = patches[key][-1 if end else 0]
        if (view["cover"] > .2 or min(view["width"],view["height"]) < 28
                or abs(view["us"]-paths[key][-1 if end else 0][0]) > 250_000):
            return None
        name = view["name"]
        if name != f'{key}-{view["frame"]}.png' or digest(folder/name) != view["sha256"]:
            raise ValueError("Invalid endpoint crop")
        img = cv2.imdecode(np.frombuffer((folder/name).read_bytes(),np.uint8),1)
        return cv2.resize(img,(12,12),interpolation=cv2.INTER_AREA)[2:-2,2:-2].astype(np.float32)

    links = []
    for a,b in unambiguous(candidates):
        if not ({a,b} & eligible) or (tracks[a]["crossings"] and tracks[b]["crossings"]):
            continue
        first,last = appearance(a,True),appearance(b,False)
        if first is None or last is None:
            continue
        error = float(np.abs(first-last).mean())
        if error > 26 or min(first.std(),last.std()) < 10:
            continue
        links.append(dict(left=a,right=b,gap_us=paths[b][0][0]-paths[a][-1][0],color_error=round(error,2)))
    unstable = []
    times_by_id = defaultdict(list)
    for event in result.get("events", ()):
        times_by_id[event["track_id"]].append(event["elapsed_us"])
    for key in sorted(eligible):
        times = [v["us"] for v,_ in patches[key]] + times_by_id[key]
        pts = support_window(paths[key], times)
        if not pts or discontinuous(pts):
            unstable.append(key)
            continue
        start,end = appearance(key,False),appearance(key,True)
        if start is not None and end is not None and float(np.abs(start-end).mean()) > 48:
            unstable.append(key)
    report = dict(session=new["session"],source=new["source"], index=digest(indices[1]),
                  original_index=digest(indices[0]), links=links, unstable=unstable)
    with Path(target).open("x",encoding="utf8") as f:
        json.dump(report, f, allow_nan=False)
    return report
