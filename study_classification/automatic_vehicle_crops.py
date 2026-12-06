"""Select and assess bounded native views of one observed vehicle track."""

from math import isfinite
from statistics import median

from study_classification import specialist_visual_pilot as specialist
from study_classification.visual_pilot import MIN_CROP_SIDE, _balanced_study_scores, _view


POLICY_ID = "quality_and_temporal_vehicle_crops_v1"
MAX_CANDIDATE_VIEWS = 96
MAX_VIEW_GAP_US = 650_000
MIN_EVIDENCE_SPAN_US = 500_000
MAX_BODY_OVERLAP = 0.25
MAX_MOTORCYCLE_OVERLAP = 0.50
MIN_BODY_WINDOW_US = 1_000_000
MAX_BODY_WINDOW_US = 1_500_000
MIN_BODY_VOTES = 5
MIN_BODY_CLASS_FRACTION = 2 / 3
MIN_MV_COSINE_MARGIN = 0.003
MIN_MV_WINDOW_ASPECT = 0.70
MIN_MC_VOTES = 4


def _usable_views(views, max_overlap):
    if len(views) > MAX_CANDIDATE_VIEWS:
        raise ValueError("Too many sampled views for one track")
    ordered = sorted(views, key=lambda view: view["elapsed_us"])
    times, timestamps, images, usable = set(), set(), set(), []
    previous_pts = None
    for view in ordered:
        elapsed = view["elapsed_us"]
        pts = view["pts"]
        size = (view["width_px"], view["height_px"])
        overlap = view["overlap_fraction"]
        box = view["box"]
        if (type(pts) is not int or pts in timestamps or (previous_pts is not None and pts <= previous_pts)
                or type(elapsed) is not int or elapsed < 0 or elapsed in times
                or any(type(side) is not int or side <= 0 for side in size)
                or type(view["boundary"]) is not bool or type(overlap) not in (int, float)
                or not isfinite(overlap) or not 0 <= overlap <= 1 or len(box) != 4
                or any(type(edge) not in (int, float) or not isfinite(edge) or not 0 <= edge <= 1 for edge in box)
                or box[0] >= box[2] or box[1] >= box[3]):
            raise ValueError("Invalid or duplicate observed crop metadata")
        times.add(elapsed)
        timestamps.add(pts)
        previous_pts = pts
        if (view["boundary"] or min(size) < MIN_CROP_SIDE or overlap > max_overlap
                or view.get("scores") is None or view["crop_pixels_sha256"] in images):
            continue
        images.add(view["crop_pixels_sha256"])
        usable.append(view)
    return usable


def _segments(views, *, check_shape=True):
    """Never pool evidence across a gap or an abrupt box change."""
    blocks = []
    for view in views:
        if not blocks or not _continuous(blocks[-1][-1], view, check_shape):
            blocks.append([])
        blocks[-1].append(view)
    return blocks


def _continuous(left, right, check_shape):
    if right["elapsed_us"] - left["elapsed_us"] > MAX_VIEW_GAP_US:
        return False
    if not check_shape:
        return True
    a, b = left["box"], right["box"]
    for axis in (0, 1):
        last_size, next_size = a[axis + 2] - a[axis], b[axis + 2] - b[axis]
        scale = max(last_size, next_size)
        shift = abs(a[axis] + a[axis + 2] - b[axis] - b[axis + 2]) / 2
        if min(last_size, next_size) < scale / 2 or shift > scale:
            return False
    return True


def _triplet(views):
    if len(views) < 3:
        return ()
    first, last = views[0], views[-1]
    start, stop = first["elapsed_us"], last["elapsed_us"]
    if stop - start < MIN_EVIDENCE_SPAN_US:
        return ()
    middle = [view for view in views[1:-1] if start + 125_000 <= view["elapsed_us"] <= stop - 125_000]
    if not middle:
        return ()
    best = min(middle, key=lambda view: (abs(2 * view["elapsed_us"] - start - stop), view["pts"]))
    return first, best, last


def _vote(view):
    raw = _view(view["pts"], view["scores"]["original_prompt_scores"])
    balanced = _balanced_study_scores(raw)
    order = sorted(balanced, key=lambda label: (-balanced[label], label))
    winner, runner_up = order[:2]
    if balanced[winner] == balanced[runner_up]:
        return "UNKNOWN"
    if winner == "MV":
        body = view["scores"]["body_cosines"]
        if any(type(value) not in (int, float) or not isfinite(value) or not -1 <= value <= 1
               for value in (body["MV"], body["LV"])):
            raise ValueError("Invalid body cosine similarity")
        if (balanced["MV"] < specialist.MIN_VAN_CLASS_SCORE
                or body["MV"] - body["LV"] < MIN_MV_COSINE_MARGIN):
            return "UNKNOWN"
    return winner


def _body_windows(segment, evidence):
    # Evaluate every eligible view in each bounded interval. Isolated view
    # wins and low-profile views count against acceptance.
    votes = {view["pts"]: _vote(view) for view in segment}
    for index, first in enumerate(segment):
        start = first["elapsed_us"]
        window = []
        for view in segment[index:]:
            if view["elapsed_us"] - start > MAX_BODY_WINDOW_US:
                break
            window.append(view)
        if window[-1]["elapsed_us"] - start < MIN_BODY_WINDOW_US:
            break
        for label in ("LV", "MV", "HV"):
            supporters = [view for view in window if votes[view["pts"]] == label]
            if label == "MV":
                if median(view["height_px"] / view["width_px"] for view in window) < MIN_MV_WINDOW_ASPECT:
                    continue
                supporters = [view for view in supporters
                              if view["height_px"] >= specialist.MIN_VAN_HEIGHT_TO_WIDTH * view["width_px"]]
            if len(supporters) < max(MIN_BODY_VOTES, MIN_BODY_CLASS_FRACTION * len(window)):
                continue
            selected = _triplet(supporters)
            if selected:
                assigned, reason = specialist.decide_track(selected, evidence)
                if assigned == label:
                    yield len(supporters), len(window), (label, reason, selected)


def select_and_classify(views, observations):
    """Use repeated visual evidence within coherent, usable native track views."""
    evidence = {"observations": observations}
    usable = _usable_views(views, MAX_BODY_OVERLAP)
    proposals = []
    body_votes = []
    motorcycle_count = 0
    for segment in _segments(usable):
        triplet = _triplet(segment)
        if triplet:
            label, reason = specialist.decide_track(triplet, evidence)
            if label in ("LV", "HV"):
                support = sum(_vote(view) == label for view in segment)
                if support >= MIN_BODY_CLASS_FRACTION * len(segment):
                    proposals.append((label, reason, triplet, support, len(segment)))

        body_votes.extend(_body_windows(segment, evidence))
    # Preserve the whole-segment guard for LV/HV. A strongly contrary
    # local window can still disqualify an otherwise plausible MV episode.
    mv = [item for item in body_votes if item[2][0] == "MV"]
    if mv:
        support, total, proposal = max(mv, key=lambda item: (item[0], item[0] / item[1]))
        proposals.append((*proposal, support, total))
        proposals.extend((*proposal, support, total) for support, total, proposal in body_votes if proposal[0] != "MV")

    if specialist._motorcycle_agrees(observations):
        # A rider and scooter can overlap, and the narrow detection can move
        # by more than its width between samples. Require sustained raw
        # motorcycle observations and keep the time-gap guard.
        motorcycle_views = _usable_views(views, MAX_MOTORCYCLE_OVERLAP)
        motorcycle_count = len(motorcycle_views)
        for segment in _segments(motorcycle_views, check_shape=False):
            supporting = [view for view in segment if _vote(view) == "MC"]
            if len(supporting) < MIN_MC_VOTES or 2 * len(supporting) < len(segment):
                continue
            triplet = _triplet(supporting)
            if triplet:
                first, last = segment[0]["elapsed_us"], segment[-1]["elapsed_us"]
                local = [row for row in observations if first <= row["elapsed_us"] <= last]
                label, reason = specialist.decide_track(triplet, {"observations": local})
                if label == "MC":
                    proposals.append((label, reason, triplet, len(supporting), len(segment)))

    classes = {proposal[0] for proposal in proposals}
    if len(classes) != 1:
        return {"class": "UNKNOWN", "reason": "conflicting_coherent_views" if classes else "insufficient_coherent_evidence",
                "selected_pts": [], "usable_views": len(usable)}
    label, reason, selected, support, total = proposals[0]
    return {"class": label, "reason": reason, "selected_pts": [view["pts"] for view in selected],
            "usable_views": motorcycle_count if label == "MC" else len(usable),
            "supporting_views": support, "evaluated_views": total}
