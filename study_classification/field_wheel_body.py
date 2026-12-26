"""Conservative, offline trial for unresolved field tracks. Preserve every existing decision."""
from collections import Counter, defaultdict
from itertools import combinations
import json
from pathlib import Path
from statistics import median

from study_classification import field_body, field_wheels
from study_classification.field_vehicle_views import INTERVAL_US, MAX_VIEWS, digest

POLICY = "field_wheel_body_v1"
CLASSES = {"car": "LV", "van": "MV", "truck": "HV", "bus": "HV", "motorcycle": "MC"}
UNKNOWN = "UNKNOWN"


def usable(view):
    return min(view["width"], view["height"]) >= 32 and view["cover"] <= .30


def sufficient(views):
    return len(views) >= 3 and views[-1]["us"] - views[0]["us"] >= 500_000


def wheel_pattern(view, detection, angle, overhead):
    """Projected separations within a vehicle crop, never a physical wheelbase."""
    if overhead or angle["side"] < .2 or angle["roof"] > .4:
        return None
    if view["width"] < 70 or view["height"] < 45:
        return None
    tires = sorted((x,y,h) for x,y,w,h,score in detection
                   if score >= .55 and .53 <= y <= .96 and .07 <= x <= .93
                   and .08 <= h <= .46 and h*view["height"] >= 9)
    candidates = []
    for count in (3,2):
        for run in combinations(tires, count):
            heights = [a[2] for a in run]
            if max(heights) > min(heights)*1.65:
                continue
            span = run[-1][0] - run[0][0]
            if not .24 <= span <= .88 or abs(run[-1][1] - run[0][1]) > .20:
                continue
            if any((b[0]-a[0])*view["width"] < .7*min(a[2],b[2])*view["height"]
                   for a,b in zip(run,run[1:])):
                continue
            if count == 3:
                center = run[0][1] + (run[1][0]-run[0][0])*(run[-1][1]-run[0][1])/span
                if abs(center-run[1][1]) > .055:
                    continue
            candidates.append((count, round(span,4), round(median(heights),4)))
        if candidates:
            return max(candidates)
    return None


def consistent_pattern(rows):
    """Require the same configuration at separate times on supporting views."""
    for n in (3,2):
        candidates = [a["pattern"] for a in rows if a["pattern"] and a["pattern"][0] == n]
        for a,b in combinations(candidates,2):
            if abs(a[1]-b[1]) <= .13 and abs(a[2]-b[2]) <= .075:
                return n
    return 0


def probabilities(scores, names):
    if set(scores) != set(names) or any(type(v) not in (int,float) or not 0 <= v <= 1 for v in scores.values()):
        raise ValueError("Malformed model scores")
    if abs(sum(scores.values()) - 1.) > .0001:
        raise ValueError("Invalid score total")


def observation(v, score, wheels, overhead):
    body = score["body"]
    probabilities(body, field_body.BODIES)
    probabilities(score["angle"], field_body.ANGLES)
    if len(wheels) > 10 or any(len(b) != 5 or not all(type(x) in (float,int) and 0 <= x <= 1 for x in b)
                               for b in wheels):
        raise ValueError("Invalid tire observations")
    first, second = sorted(body,key=body.get,reverse=True)[:2]
    return dict(**v, body=first, score=body[first], margin=body[first]-body[second],
                side=score["angle"]["side"], wheels=wheels,
                pattern=wheel_pattern(v,wheels,score["angle"],overhead))


def decide(track, views):
    """Return a trial label only. An unsupported body type is never a survey class."""
    before = track["study_class"]
    out = dict(track=track["track_id"], before=before, trial=before, body=None,
               wheels=0, views=views, support=0)
    if before != UNKNOWN:
        return dict(out, reason="original")
    if len(views) > MAX_VIEWS or any(b["us"]-a["us"] < INTERVAL_US for a,b in zip(views,views[1:])):
        raise ValueError("Non-independent vehicle views")
    valid = [v for v in views if usable(v)]
    if not sufficient(valid):
        return dict(out, reason="insufficient_quality_or_duration")
    winner, votes = Counter(a["body"] for a in valid).most_common(1)[0]
    supporting = [a for a in valid if a["body"] == winner and a["score"] >= .6 and a["margin"] >= .25]
    out["support"] = len(supporting)
    if (votes < .8*len(valid) or not sufficient(supporting)
            or any(a["score"] >= .6 and a["body"] != winner for a in valid)):
        return dict(out, reason="inconsistent_or_weak_body")
    out["body"] = winner
    count = out["wheels"] = consistent_pattern(supporting)
    if winner not in CLASSES:
        return dict(out, reason="not_a_survey_class")
    target = CLASSES[winner]
    # Extra axle evidence contradicts a passenger car, van or motorcycle.
    if count >= 3 and target != "HV":
        return dict(out, reason="wheel_conflict")
    if track["reason"] in ("unmapped_vehicle_type","car_to_heavy_vehicle","supplemental_conflict"):
        return dict(out, reason="original_veto")
    if track.get("uvh_evidence",{}).get("veto") in ("unmapped_vehicle_type","car_to_heavy_vehicle","supplemental_conflict"):
        return dict(out, reason="original_veto")
    strong = median(a["score"] for a in supporting) >= .8
    same = track["label"] == winner and track.get("label_consistent",False)
    if track["reason"] == "motorcycle_family_conflict":
        # The UVH rule reports this conflict only when exactly one family is MC.
        # A non-MC tracker therefore implies a UVH motorcycle decision here.
        corroborated = (target == "MC" and track["label"] != "motorcycle"
                        and track.get("supporting_views",0) >= 3 and track.get("label_consistent",False))
        if not (corroborated and strong and len(supporting) >= 4):
            return dict(out, reason="family_conflict")
        method = "body_and_uvh_motorcycle"
    elif count and votes == len(valid) and strong and target != "MC":
        # Wheel geometry can support a body decision, never create one.
        if ((target == "HV" and track["label"] not in ("truck","bus"))
                or (target == "LV" and not same)
                or (target == "MV" and track["label"] not in ("car","truck"))):
            return dict(out, reason="body_tracker_disagreement")
        method = "wheel_and_body"
    elif (strong and same and votes == len(valid) and target in ("LV","MC","HV")
          and track["reason"] in ("insufficient_independent_views","insufficient_support_span",
                                  "no_matched_views","supplement_only","unsampled")
          and not track.get("uvh_evidence",{}).get("veto")):
        method = "body_and_tracker"
    else:
        return dict(out, reason="needs_confirmation")
    return dict(out, trial=target, reason=method)


def scoring_views(result, views):
    """Keep all endpoint crops on disk, but score only those consumed by classify."""
    unknown = {t["track_id"] for t in result["tracks_detail"] if t["study_class"] == UNKNOWN}
    groups = defaultdict(list)
    for view in views:
        if view["track"] in unknown and usable(view):
            groups[view["track"]].append(view)
    return {v["name"] for group in groups.values() if sufficient(group) for v in group}


def classify(result, directory, body_path, wheel_path):
    index = Path(directory)/"views.json"
    meta = json.loads(index.read_text(encoding="utf8"))
    if result["session_id"] != meta["session"] or result["source_info"]["sha256"] != meta["source"]:
        raise ValueError("Different session or media")
    body, wheels = (json.loads(Path(p).read_text(encoding="utf8")) for p in (body_path,wheel_path))
    for scores, sha in ((body,field_body.FILES["model.safetensors"]),(wheels,field_wheels.WEIGHTS)):
        if (scores["weights"] != sha or scores["source"] != meta["source"]
                or scores["session"] != meta["session"] or scores["index"] != digest(index)):
            raise ValueError("Different model, session or views")
    by_track = defaultdict(list)
    for v in meta["views"]:
        by_track[v["track"]].append(v)
    overhead = result["profile"].get("scene_profile","").startswith("overhead")
    tracks = []
    for track in result["tracks_detail"]:
        selected = [v for v in by_track[track["track_id"]] if usable(v)]
        evidence = []
        if track["study_class"] == UNKNOWN and sufficient(selected):
            for v in selected:
                key = v["name"]
                evidence.append(observation(v,body["scores"][key],wheels["scores"][key],overhead))
        decision = decide(track,evidence)
        decision["usable_views"] = len(selected)
        tracks.append(decision)
    return dict(policy=POLICY, source=meta["source"], session=meta["session"], tracks=tracks,
                body_sha256=body["weights"], wheel_sha256=wheels["weights"], body_device=body["device"])
