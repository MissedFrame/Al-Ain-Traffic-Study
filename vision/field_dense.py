"""Supplemental high-resolution UVH views of small vehicles in crowded scenes."""

from dataclasses import dataclass
from hashlib import sha256
import json
from math import ceil, hypot

from study_classification.uvh26_matching import match_frame
from vision import field_coverage as coverage
from vision.live_uvh import MOTOR_LABELS


POLICY = "uvh26_dense_recovery_v1"
PRECISION_POLICY = "uvh26_hsr_precision_v1"
DENSE_PRECISION_POLICY = "uvh26_dense_precision_v2"
RECOVERY_FLOOR = 0.25
DENSE_PRECISION_FRACTION = 0.50
MAX_EXTENT = 0.20
CROP_FRACTION = 0.625
EDGE_MARGIN = 0.01
LINE_BAND = coverage.GATE_BAND


def digest(hz, *, mixed_middle=False):
    spec = dict(
        policy=POLICY, base=coverage.digest(hz), max_extent=MAX_EXTENT,
        crop_fraction=CROP_FRACTION, edge_margin=EDGE_MARGIN, line_band=LINE_BAND,
        selection="confirmed_small_vehicles_3x3_line_priority",
    )
    if mixed_middle:
        spec["support_selection"] = "retain_earliest_opposite_source_middle_view_v1"
    return sha256(json.dumps(spec, sort_keys=True).encode("ascii")).hexdigest()


def precision_digest(hz):
    spec = dict(
        policy=PRECISION_POLICY, base=digest(hz),
        selection="unresolved_nonvetoed_crossed_or_near_gate_then_primary_then_population",
        timing="ordered_before_crop_once_per_extra_bucket", reserve_primary=True,
        repeat_review="same_track_line_crossing_index_gt_one",
    )
    return sha256(json.dumps(spec, sort_keys=True).encode("ascii")).hexdigest()


def dense_precision_digest(hz):
    spec = dict(
        policy=DENSE_PRECISION_POLICY, base=precision_digest(hz),
        tracking="recent_motor_priority_v1", confirmed_recovery_floor=RECOVERY_FLOOR,
        crop_fraction=DENSE_PRECISION_FRACTION, gates="finite_band_if_configured",
        selection="separated_support_slots_primary_first_then_passage_then_population",
        support="replace_second_crop_by_strong_primary_only_if_too_early_for_third",
        timing="retry_unused_bucket_until_first_independent_crop",
    )
    return sha256(json.dumps(spec, sort_keys=True).encode("ascii")).hexdigest()


def _lines(state):
    lines = [state.line] if state.line else []
    if state.movement:
        lines.extend(line for _, line in state.movement.gates)
    return lines


def near_gate(state, box):
    return any(_near_line(box, line) for line in _lines(state))


def precision_candidates(boxes, state, *, elapsed_us=None):
    """Use only earlier, ordered votes. A missing support entry is a new identity."""
    eligible = {
        k for k, (label, box) in boxes.items()
        if label in MOTOR_LABELS and _small(box)
        and state.active.get(k, {}).get("study_class", "UNKNOWN") == "UNKNOWN"
        and state.votes.support.get(k, ()) is not None
    }
    if not state.dense_precision:
        return eligible
    # Gate proximity is a property of this exact frame. A prior crossing
    # increases selection priority but never changes the sampling schedule.
    lines = _lines(state)
    return {
        k for k in eligible
        if (elapsed_us is None or state.votes.can_supplement(k, elapsed_us))
        and (not lines or any(_near_line(boxes[k][1], line) for line in lines))
    }


def precision_slot(boxes, state, elapsed, previous):
    """A dense crop can become independent later in a still-unused 250 ms slot."""
    candidates = precision_candidates(boxes, state, elapsed_us=elapsed)
    bucket = elapsed * coverage.EXTRA_HZ // 1_000_000
    return candidates, previous if state.dense_precision and not candidates else bucket


def _small(box):
    left, top, right, bottom = box
    return (0 < right - left <= MAX_EXTENT and 0 < bottom - top <= MAX_EXTENT
            and min(left, top, 1 - right, 1 - bottom) >= EDGE_MARGIN)


def extra_due(metadata, elapsed, previous):
    """Keep selection independent of CPU/GPU timing, including after a restart."""
    return elapsed * coverage.EXTRA_HZ // 1_000_000 > previous and any(
        obj["observed"] and obj["confirmed"] and obj["label"] in MOTOR_LABELS
        and _small(obj["box"]) for obj in metadata["objects"]
    )


def _near_line(box, line):
    x, y = line["start"]
    dx, dy = line["end"][0] - x, line["end"][1] - y
    ax, ay = (box[0] + box[2]) / 2 - x, box[3] - y
    position = (ax * dx + ay * dy) / (dx * dx + dy * dy)
    return 0 <= position <= 1 and abs(ax * dy - ay * dx) <= LINE_BAND * hypot(dx, dy)


@dataclass(frozen=True)
class Crop:
    bounds: tuple
    targets: frozenset
    gate_targets: int = 0
    priority_targets: int = 0

    def matches(self, boxes, detections):
        """Compete in original coordinates, including clipped and non-target neighbours."""
        x, y, right, bottom = self.bounds
        projected, clipped = [], set()
        for index, (label, confidence, box) in enumerate(detections):
            left, top, r, b = box
            if (any(type(v) not in (float, int) for v in box)
                    or not (0 <= left < r <= 1 and 0 <= top < b <= 1)):
                raise ValueError("Invalid UVH crop detection")
            if min(left, top, 1 - r, 1 - b) < EDGE_MARGIN:
                clipped.add(index)
            mapped = (x + left * (right - x), y + top * (bottom - y),
                      x + r * (right - x), y + b * (bottom - y))
            projected.append((label, confidence, mapped))
        indices = {}
        matches = match_frame(boxes, projected, matched_indices=indices)
        return {k: v for k, v in matches.items() if k in self.targets and indices[k] not in clipped}


def select(image, boxes, state, *, candidates=None):
    """Pick one native source crop. No extra detector, tracker or retained frames."""
    height, width = image.shape[:2]
    fraction = DENSE_PRECISION_FRACTION if state.dense_precision else CROP_FRACTION
    pixels = ceil if state.dense_precision else round
    w, h = max(1, pixels(width * fraction)), max(1, pixels(height * fraction))
    lines = _lines(state)
    if candidates is None:
        candidates = (precision_candidates(boxes, state) if state.precision else
                      {k for k, (label, box) in boxes.items() if label in MOTOR_LABELS and _small(box)})
    near = {k for k in candidates if any(_near_line(boxes[k][1], line) for line in lines)}
    priority, primary = set(), set()
    if state.precision:
        # A confirmed passage still needs a class even after leaving the gate band.
        passed = {k for k in candidates if state.active.get(k, {}).get("crossings")
                  or state.active.get(k, {}).get("gate_events")}
        priority = near | passed
        primary = {k for k in candidates if any(not extra for _, _, extra in state.votes.support.get(k, ()))}
    best = None
    score = (0, 0, 0)
    # Center first for a deterministic tie. Use integer pixel boundaries for
    # both the source slice and the inverse mapping, even at odd resolutions.
    for y in ((height - h) // 2, 0, height - h):
        for x in ((width - w) // 2, 0, width - w):
            left, top, right, bottom = x / width, y / height, (x + w) / width, (y + h) / height
            targets = frozenset(
                k for k in candidates
                if min(boxes[k][1][0] - left, boxes[k][1][1] - top,
                       right - boxes[k][1][2], bottom - boxes[k][1][3]) >= EDGE_MARGIN
            )
            gates, preferred = len(targets & near), len(targets & priority)
            value = ((preferred, len(targets & primary), len(targets)) if state.precision
                     else (0, 0, len(targets) + 2 * gates))
            if state.dense_precision:
                value = (len(targets & primary), len(targets & passed), len(targets))
            if value > score:
                score = value
                best = image[y:y + h, x:x + w], Crop((left, top, right, bottom), targets, gates, preferred)
    if best is None:
        raise ValueError("Missing dense recovery target")
    return best
