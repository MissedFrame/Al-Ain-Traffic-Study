"""Second-pass proposals from observed fragments, native-resolution details and tire pairs."""
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median

from study_classification import field_body, field_wheels, field_wheel_body as baseline
from study_classification.field_vehicle_views import digest
from vision import field_overhead

POLICY = "field_short_and_distant_v1"
UNKNOWN = baseline.UNKNOWN
BLOCKED = {"unmapped_vehicle_type", "car_to_heavy_vehicle", "supplemental_conflict"}
WEAK = {"insufficient_independent_views", "insufficient_support_span", "no_matched_views",
        "supplement_only", "unsampled", "insufficient_agreeing_views"}


def spans(views, minimum, us):
    return (len(views) >= minimum and views[-1]["us"] - views[0]["us"] >= us
            and any(not v["early"] for v in views))


def overhead_car(track, views):
    """Confirm the car plane of VisDrone separately from the merged car/van label."""
    if track["label"] != "car" or track["observed_frames"] < 8:
        return False
    hits = [v for v in views if v.get("zoom")]
    if not spans(hits, 3, 320_000) or any(v["zoom"]["category"] != "car" for v in hits):
        return False
    if median(v["zoom"]["confidence"] for v in hits) < .80:
        return False
    if any(v["score"] >= .8 and v["body"] != "car" for v in views):
        return False
    rotated = [v for v in views if v["aerial"] == "car" and v["aerial_score"] >= .6]
    if (len(rotated) >= 3 and median(v["aerial_score"] for v in rotated) >= .72
            and (track["label_consistent"] or len(rotated) == len(views))
            and all(v["aerial"] == "car" or v["aerial_score"] < .6 for v in views)):
        return True
    if any((v["score"] >= .65 and v["body"] != "car")
           or (v["aerial_score"] >= .65 and v["aerial"] != "car") for v in views):
        return False
    if not track["label_consistent"] and not all(v["body"] == "car" for v in views):
        return False
    return (sum(v["body"] == "car" for v in views) >= 3
            and max(v["score"] for v in views if v["body"] == "car") >= .48)


def body_vote(views):
    """At most one body and wheel vote per original frame."""
    if not views:
        return None, []
    top = Counter(v["body"] for v in views).most_common(1)[0][0]
    support = [v for v in views if v["body"] == top and v["score"] >= .65 and v["margin"] >= .3]
    if len(support) < 2 or any(v["body"] != top and v["score"] >= .65 and v["body"] != "other"
                               for v in views):
        return None, []
    return top, support


def decide(track, prior, evidence, *, overhead, linked=None, unstable=False):
    """Preserve the first pass. A review candidate never edits official labels."""
    if prior["trial"] != UNKNOWN:
        return dict(prior, previous=prior["trial"], stage="previous")
    if len(evidence) > 4 or any(b["us"]-a["us"] < 30_000 or b["frame"] <= a["frame"]
                                for a,b in zip(evidence,evidence[1:])):
        raise ValueError("Repeated or unordered evidence")
    views = [v for v in evidence if v["cover"] <= .30 and min(v["width"],v["height"]) >= 18]
    if any(v["early"] != (v["frame"] < track["first_frame"]) or
           not track["first_frame"]-2 <= v["frame"] <= track["last_frame"] for v in views):
        raise ValueError("Observation outside track")
    winner, good = body_vote(views)
    count = baseline.consistent_pattern(good) if not overhead else 0
    out = dict(prior, previous=UNKNOWN, previous_reason=prior["reason"], stage="recovery",
               body=prior["body"], views=views, usable_views=len(views), wheels=count, support=len(good))
    if not views:
        return dict(out, reason="no_clear_views")
    if unstable:
        return dict(out, reason="possible_id_switch")
    if prior["body"] == "three_wheeler":
        return dict(out, reason="unmapped_three_wheeler")
    if winner == "three_wheeler" and spans(good, 3, 120_000) and median(v["score"] for v in good) >= .85:
        return dict(out, body=winner, reason="unmapped_three_wheeler")
    reason = track["reason"]
    if reason in BLOCKED or track.get("uvh_evidence",{}).get("veto") in BLOCKED:
        return dict(out, reason="original_veto")
    if overhead:
        if overhead_car(track, views):
            return dict(out, trial="LV", body="car", reason="overhead_zoom_and_body")
        return dict(out, reason="uncertain_overhead")
    if not winner or winner not in baseline.CLASSES:
        return dict(out, reason="insufficient_evidence")
    if prior["body"] and prior["body"] != winner:
        return dict(out, reason="prior_body_conflict")
    if any(v["score"] >= .8 and v["body"] not in (winner,"other") for v in prior["views"]):
        return dict(out, reason="prior_body_conflict")
    target = baseline.CLASSES[winner]
    strong = median(v["score"] for v in good) >= .84
    same = track["label_consistent"] and track["label"] == winner
    if count >= 3 and target != "HV":
        return dict(out, reason="wheel_conflict")
    wheel_support = [v for v in good if v["pattern"]]
    if (count and strong and spans(good,3,100_000) and spans(wheel_support,2,60_000)
            and reason != "motorcycle_family_conflict" and target != "MC"
            and (len(good) == len(views) or (same and all(v["body"] == winner or v["score"] < .5
                                                         for v in views)))
            and (same or (winner == "van" and track["label"] in ("car","truck")))):
        return dict(out, trial=target, body=winner, reason="multiscale_wheels_and_body")
    if not strong or target == "MV":
        return dict(out, reason="insufficient_confirmation")
    if (linked and linked["label"] == target and spans(good,2,60_000)
            and len(good) == len(views) and min(v["score"] for v in good) >= .80
            and ((reason in WEAK and (same or linked["original"]))
                 or (reason == "motorcycle_family_conflict" and target == "MC"
                     and track["label"] != "motorcycle" and track["supporting_views"] >= 1))):
        return dict(out, trial=target, body=winner, reason="linked_body_agreement", linked=linked)
    if reason == "motorcycle_family_conflict":
        # Agreement with a consistent MC tracker alone cannot settle a UVH veto.
        if (winner == "motorcycle" and track["label"] != winner and track["label_consistent"]
                and track["supporting_views"] >= 2 and len(good) == len(views)
                and spans(good,3,150_000) and min(v["score"] for v in good) >= .80):
            return dict(out, body=winner, trial=target, reason="short_body_and_uvh")
        return dict(out, reason="family_conflict")
    if not same or reason not in WEAK or track.get("uvh_evidence",{}).get("veto"):
        return dict(out, reason="insufficient_confirmation")
    if (spans(good,3,120_000) and (len(good) == len(views)
            or (target == "MC" and all(v["body"] in (winner,"other") for v in views)))):
        return dict(out, trial=target, body=winner, reason="adaptive_body_and_tracker")
    return dict(out, reason="insufficient_duration")


def recover(result, prior, original, directory, body_path, wheel_path, links_path, zoom_path=None,
            aerial_path=None):
    index = Path(directory)/"views.json"
    meta = json.loads(index.read_text(encoding="utf8"))
    source, session = result["source_info"]["sha256"], result["session_id"]
    if (meta.get("selection") != "adaptive_v1" or meta["frames"] != result["frames"]
            or prior["policy"] != baseline.POLICY or prior["body_sha256"] != field_body.FILES["model.safetensors"]
            or prior["wheel_sha256"] != field_wheels.WEIGHTS):
        raise ValueError("Unexpected first pass or recovery index")
    overhead = result["profile"].get("scene_profile","").startswith("overhead")
    prior_rows = {v["track"]:v for v in prior["tracks"]}
    by_id = {v["track_id"]:v for v in result["tracks_detail"]}
    if (len(by_id) != len(prior["tracks"]) or set(prior_rows) != set(by_id)
            or sorted(k for k,v in prior_rows.items() if v["trial"] == UNKNOWN) != meta["track_ids"]
            or any(v["before"] != by_id[k]["study_class"] or
                   (v["before"] != UNKNOWN and v["before"] != v["trial"]) for k,v in prior_rows.items())):
        raise ValueError("Track set changed between passes")
    def read(p):
        return json.loads(Path(p).read_text(encoding="utf8"))
    body,wheels,links = map(read, (body_path,wheel_path,links_path))
    if (body["weights"] != prior["body_sha256"] or wheels["weights"] != prior["wheel_sha256"]
            or wheels.get("mode") != ("overhead_disabled" if overhead else "full_and_lower")
            or links["original_index"] != digest(Path(original)/"views.json")):
        raise ValueError("Wrong model, scale or original views")
    sources = [body,wheels,links]
    if overhead:
        zoom = read(zoom_path)
        if zoom["weights"] != field_overhead.DIGEST:
            raise ValueError("Unexpected overhead detector")
        aerial = read(aerial_path)
        if aerial["weights"] != prior["body_sha256"] or aerial.get("mode") != "aerial_oriented_v1":
            raise ValueError("Wrong aerial body model")
        sources.extend((zoom,aerial))
    sha = digest(index)
    if (any(p["source"] != source or p["session"] != session for p in [meta,prior,*sources])
            or any(p["index"] != sha for p in sources)):
        raise ValueError("Mixed source, session or index")
    by_track = defaultdict(list)
    for v in meta["views"]:
        key = v["name"]
        if v["track"] not in prior_rows or prior_rows[v["track"]]["trial"] != UNKNOWN:
            raise ValueError("Unexpected recovery track")
        row = baseline.observation(v,body["scores"][key],wheels["scores"][key],overhead)
        if overhead:
            row["zoom"] = zoom["scores"][key]
            scores = aerial["scores"][key]["body"]
            baseline.probabilities(scores,field_body.BODIES)
            row["aerial"] = max(scores,key=scores.get)
            row["aerial_score"] = scores[row["aerial"]]
        by_track[v["track"]].append(row)
    neighbors = defaultdict(list)
    unstable = set(links["unstable"])
    for link in links["links"]:
        a,b = link["left"],link["right"]
        if a in unstable or b in unstable:
            continue
        for key,other in ((a,b),(b,a)):
            # One direct neighbor only. Never pass a proposed recovery on to the next ID.
            label = prior_rows[other]["trial"]
            if label == UNKNOWN:
                winner, votes = body_vote(by_track[other])
                if (winner in baseline.CLASSES and by_id[other]["label"] == winner
                        and by_id[other]["label_consistent"] and by_id[other]["reason"] in WEAK
                        and spans(votes, 2, 60_000) and len(votes) == len(by_track[other])
                        and min(v["score"] for v in votes) >= .84):
                    label = baseline.CLASSES[winner]
            if label != UNKNOWN:
                neighbors[key].append(dict(other=other, label=label, gap_us=link["gap_us"],
                                           original=prior_rows[other]["before"] != UNKNOWN))
    rows = []
    for key,track in by_id.items():
        same_class = len({n["label"] for n in neighbors[key]}) == 1
        link = neighbors[key][0] if same_class else None
        rows.append(decide(track,prior_rows[key],by_track[key],overhead=overhead,linked=link,
                           unstable=key in unstable))
    return dict(policy=POLICY, source=source, session=session, tracks=rows,
                body_sha256=body["weights"], wheel_sha256=wheels["weights"], body_device=body["device"],
                zoom_sha256=zoom["weights"] if overhead else None, index=sha)
