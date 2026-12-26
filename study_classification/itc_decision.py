"""Conservative multi-view ITC decisions. No reference labels enter this module."""
from collections import Counter
import math
from statistics import median

from .itc import DETAILED_CLASSES
from .itc_vision import DESCRIPTIONS

CODES = tuple(code for code in DETAILED_CLASSES if code not in ("OTHER", "UNKNOWN"))
BODIES = {"MC", "CAR", "BUS"}
NATIVE = {"sedan": "CAR", "suv": "CAR", "hatchback": "CAR", "bus": "BUS", "twowheeler": "MC",
          "van": "VAN", "truck": "RIGID"}


def axles(view, points):
    """Count widely separated wheel hubs in an unobscured side projection.

    No inference from apparent truck length alone. Reserve front/rear views,
    aligned wheels of multiple vehicles and suspect axle spacing for review.
    """
    w, h = view["width_px"], view["height_px"]
    if (w < 105 or w < 1.32 * h or view["boundary"] or view["overlap_fraction"] > .12):
        return None
    centers = []
    for x, y, dx, dy, score in sorted(points, key=lambda p: -p[-1]):
        if not (0 <= x <= 1 and .48 <= y <= .97 and .02 <= dx <= .27 and .045 <= dy <= .5
                and .38 <= dx*w / (dy*h) <= 1.85 and .4 <= score <= 1):
            continue
        if any(abs(x-px) < .55 * max(dx, pw) and abs(y-py) < .12 for px, py, pw, _ in centers):
            continue
        centers.append((x, y, dx, dy))
    centers.sort()
    if not 2 <= len(centers) <= 9:
        return None
    x0, y0, _, _ = centers[0]
    x1, y1, _, _ = centers[-1]
    if x0 > .38 or x1 < .62 or x1 - x0 < .37 or abs(y0-y1) > .24:
        return None
    heights = [p[3] for p in centers]
    if max(heights) > 1.85 * min(heights):
        return None
    if any(abs(y - (y0 + (y1-y0)*(x-x0)/(x1-x0))) > .085 for x, y, _, _ in centers):
        return None
    if any(b[0]-a[0] < max(.036, .57*(b[2]+a[2])/2) for a, b in zip(centers, centers[1:])):
        return None
    return len(centers)


def _distinct(times, separation=100_000):
    return len(times) >= 2 and max(times) - min(times) >= separation


def _top(scores):
    if set(scores) != set(DESCRIPTIONS) or not all(math.isfinite(v) for v in scores.values()):
        raise ValueError("Missing or invalid visual scores")
    first, second = sorted(scores, key=scores.get, reverse=True)[:2]
    return first, scores[first] - scores[second]


def classify(track, predictions, flags=(), weight=None):
    good = []
    seen = set()
    for view, pred in zip(track["views"], predictions, strict=True):
        if pred["sha256"] != view["sha256"] or pred["frame"] != view["frame"]:
            raise ValueError("View mismatch")
        if view["sha256"] in seen:
            continue
        seen.add(view["sha256"])
        if (view["boundary"] or min(view["width_px"], view["height_px"]) < 22
                or view["overlap_fraction"] > .40):
            continue
        label, gap = _top(pred["scores"])
        good.append((view, pred, label, gap))
    native = Counter()
    for name, count in track["native_votes"].items():
        token = "".join(c for c in name.casefold() if c.isalnum())
        native[NATIVE.get(token, token)] += count
    baseline = track["itc_auto"]
    counts = Counter(g[2] for g in good)
    body = "UNKNOWN"
    gap = 0
    support = []
    evidence = []
    if good:
        pooled = {code: median([pred["scores"][code] for _, pred, _, _ in good]) for code in DESCRIPTIONS}
        body, gap = _top(pooled)
        support = [v["elapsed_us"] for v, _, label, lead in good if label == body and lead >= .25]
        if body in ("RIGID", "ARTIC"):
            for view, pred, winner, lead in good:
                if winner == body and lead >= .25:
                    count = axles(view, pred["wheels"])
                    if count is not None:
                        evidence.append((view["elapsed_us"], count))
    sizes = {k for _, k in evidence}
    axle = next(iter(sizes)) if len(sizes) == 1 and _distinct([t for t, _ in evidence]) else None
    suggestion = body if body in (*BODIES, "VAN") else "UNKNOWN"
    if body == "RIGID" and axle in (2, 3):
        suggestion = "RIGID" + str(axle)
    if body == "ARTIC" and axle and axle >= 3:
        suggestion = "ARTIC3PLUS"

    def decision(code, reason):
        return dict(prediction=code, manual_review=code == "UNKNOWN", reason=reason,
                    candidate=suggestion, body=body, gap=round(gap, 3), usable_views=len(good),
                    support=len(support), axle_count=axle, axle_views=len(evidence))

    if flags or track["crossings"] > 1:
        return decision("UNKNOWN", "track_continuity" if flags else "repeat_crossing")
    # Two confident but incompatible appearances can indicate a tracker identity switch.
    strong = {label for _, _, label, lead in good if lead >= 1.1}
    if len(strong) > 1 or (strong and body not in strong):
        return decision("UNKNOWN", "inconsistent_views")
    reliable = _distinct(support) and counts[body] * 3 >= 2 * len(good)
    if baseline in BODIES:
        if body != baseline and (reliable and gap >= .50 or strong and gap >= .90):
            return decision("UNKNOWN", "model_disagreement")
        if not good and track["views"] and all(v["overlap_fraction"] > .4 for v in track["views"]):
            return decision("UNKNOWN", "occlusion")
        return decision(baseline, "native_consensus")
    if not reliable:
        return decision("UNKNOWN", "insufficient_views")
    if body in BODIES:
        # A single incompatible class is never discarded for an appearance score alone.
        opposing = sum(native[c] for c in BODIES | {"VAN", "RIGID"} if c != body)
        if opposing > native[body] / 3:
            return decision("UNKNOWN", "model_disagreement")
        compatible = native[body] >= 1 or track["label"] == {"MC":"motorcycle","CAR":"car","BUS":"bus"}[body]
        if not compatible or gap < (.60 if native[body] >= 2 else 1.15):
            return decision("UNKNOWN", "ambiguous_body")
        if body == "BUS" and gap < 1.20:
            return decision("UNKNOWN", "passenger_service_check")
        return decision(body, "multiview_consensus")
    if body == "VAN":
        if gap < .85:
            return decision("UNKNOWN", "ambiguous_body")
        if weight is None:
            return decision("UNKNOWN", "gross_weight_required")
        if not 0 < weight <= 3500:
            return decision("UNKNOWN", "outside_van_definition")
        return decision("VAN", "panel_van_with_weight")
    if body in ("RIGID", "ARTIC"):
        if gap < .85 or (body == "ARTIC" and gap < 1.3):
            return decision("UNKNOWN", "configuration_unclear")
        if suggestion == "UNKNOWN":
            return decision("UNKNOWN", "axles_unconfirmed")
        return decision(suggestion, "body_and_axles")
    return decision("UNKNOWN", "outside_or_unclear")

def _consensus(records, threshold=.60):
    """Independent views must agree. Token scores are never field accuracy estimates."""
    votes = Counter(r["choice"] for r in records if r["token_score"] >= threshold)
    if not votes:
        return ""
    label, count = votes.most_common(1)[0]
    if count < 2 or count * 3 < 2 * len(records):
        return ""
    return label


def recognize(row, primary, commercial, chassis, flags, weight=None):
    """Keep the visual prediction, evidence checks and final review queue distinct."""
    frames = {v["frame"]:v for v in row["views"]}
    for items in [commercial, *chassis.values()]:
        seen = set()
        times = []
        for item in items:
            v = frames[item["frame"]]
            if (v["sha256"] != item["sha256"] or v["sha256"] in seen
                    or not 0 <= item["token_score"] <= 1 or not 0 <= item["mass"] <= 1.001):
                raise ValueError("Invalid or repeated commercial evidence")
            times.append(v["elapsed_us"])
            seen.add(v["sha256"])
        if any(b-a < 100_000 for a,b in zip(sorted(times), sorted(times)[1:])):
            raise ValueError("Insufficient separation of evidence")
    out = classify(row, primary, weight=weight)
    flags = list(flags)
    if row["crossings"] > 1:
        flags.append("repeat_crossing")
    opinion = _consensus(commercial)
    construction = _consensus(chassis.get("construction", []), .60)
    hint = _consensus(chassis.get("positions", []), .25)
    body = out["body"]
    proposed = out["prediction"]
    reason = out["reason"]
    hold = False
    if reason not in ("repeat_crossing", "occlusion"):
        if body in ("RIGID","ARTIC") and construction in ("ARTIC", "RIGID"):
            # In an oblique view a credible class hypothesis can survive while
            # the separate wheel detector cannot verify the axle configuration.
            suggestion = ""
            if construction == "ARTIC" and hint in ("THREE","MORE"):
                suggestion = "ARTIC3PLUS"
            elif construction == "RIGID" and opinion in ("RIGID2","RIGID3"):
                suggestion = opinion
            if suggestion:
                out["candidate"] = suggestion
                expected = {"RIGID2":"TWO","RIGID3":"THREE"}.get(suggestion)
                if proposed in CODES and proposed != suggestion:
                    proposed, reason = "UNKNOWN", "axle_disagreement"
                elif proposed == "UNKNOWN" and (expected is None or hint == expected):
                    proposed, reason, hold = suggestion, "verify_visible_axles", True
            elif proposed in CODES and construction != body:
                proposed, reason = "UNKNOWN", "construction_disagreement"
        elif opinion == "VAN" and body in ("VAN","MINIBUS","PICKUP"):
            out["candidate"] = "VAN"
            if body == "VAN" and out["support"] >= 2 and reason != "inconsistent_views":
                if weight is None:
                    proposed, reason, hold = "VAN", "gross_weight_required", True
                elif 0 < weight <= 3500:
                    proposed, reason = "VAN", "panel_van_with_weight"
                else:
                    proposed, reason = "UNKNOWN", "outside_van_definition"
            else:
                proposed, reason = "UNKNOWN", "van_body_unclear"
        elif opinion in BODIES and opinion == body and out["support"] >= 2:
            if reason not in ("inconsistent_views","model_disagreement") and out["gap"] >= .35:
                proposed, reason = body, "two_image_models"
        elif opinion and proposed in CODES and opinion != proposed:
            proposed, reason = "UNKNOWN", "model_disagreement"
    if proposed in ("RIGID2", "RIGID3", "ARTIC3PLUS") and (out["axle_count"] is None or hold):
        hold = True
    class_review = proposed == "UNKNOWN" or hold
    review = class_review or bool(flags)
    out.update(prediction=proposed, reason=reason, flags=flags, commercial_choice=opinion,
               construction=construction, axle_hint=hint, tracking_review=bool(flags),
               class_review=class_review, manual_review=review, reviewed_output="UNKNOWN" if review else proposed)
    return out
