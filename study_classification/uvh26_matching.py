"""Associate UVH-26 detections with saved tracks without changing track identities."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import isfinite

from study_classification.automatic_vehicle_crops import MIN_EVIDENCE_SPAN_US
from study_classification.visual_pilot_crops import ADAPTIVE_BAND_US


Box = tuple[float, float, float, float]
Detection = tuple[str, float, Box]

_MIN_DETECTION_SCORE = 0.35
_MIN_IOU = 0.35
_ASSOCIATION_MARGIN = 0.10
_MIN_RIDER_CONTAINMENT = 0.80
_MAX_RIDER_BOX_AREA_RATIO = 4.0
_MAX_RIDER_BOX_WIDTH_RATIO = 1.75
_RIDER_CONTAINMENT_WEIGHT = 0.50
_MIN_SUPPORTING_VIEWS = 3
_MIN_AGREEMENT = (2, 3)
_CLASS_MAP = {
    "hatchback": "LV",
    "sedan": "LV",
    "suv": "LV",
    "van": "MV",
    "lcv": "MV",
    "minibus": "MV",
    "tempotraveller": "MV",
    "bus": "HV",
    "truck": "HV",
    "twowheeler": "MC",
}


@dataclass(frozen=True)
class TrackMatch:
    raw_label: str
    study_class: str | None
    confidence: float
    overlap: float
    rider_containment: bool = False


def matching_policy() -> dict:
    return {
        "min_detection_score": _MIN_DETECTION_SCORE,
        "min_iou": _MIN_IOU,
        "association_margin": _ASSOCIATION_MARGIN,
        "min_rider_containment": _MIN_RIDER_CONTAINMENT,
        "max_rider_box_area_ratio": _MAX_RIDER_BOX_AREA_RATIO,
        "max_rider_box_width_ratio": _MAX_RIDER_BOX_WIDTH_RATIO,
        "rider_containment_weight": _RIDER_CONTAINMENT_WEIGHT,
        "min_view_separation_us": ADAPTIVE_BAND_US,
        "min_support_span_us": MIN_EVIDENCE_SPAN_US,
        "min_supporting_views": _MIN_SUPPORTING_VIEWS,
        "min_agreement_fraction": list(_MIN_AGREEMENT),
        "class_map": dict(_CLASS_MAP),
    }


def _label_key(label: str) -> str:
    if not isinstance(label, str) or not label.strip():
        raise ValueError("Expected a nonempty UVH label")
    return "".join(character for character in label.casefold() if character.isalnum())


def _unit(value: float) -> bool:
    return type(value) in (int, float) and isfinite(value) and 0 <= value <= 1


def _validate_box(box: Box) -> None:
    if (len(box) != 4 or not all(_unit(point) for point in box)
            or box[0] >= box[2] or box[1] >= box[3]):
        raise ValueError("Expected a nonempty normalized xyxy box")


def _association(track: Box, detection: Box, *, two_wheeler: bool) -> tuple[float, float, bool]:
    width = max(0.0, min(track[2], detection[2]) - max(track[0], detection[0]))
    height = max(0.0, min(track[3], detection[3]) - max(track[1], detection[1]))
    intersection = width * height
    track_width = track[2] - track[0]
    detection_width = detection[2] - detection[0]
    track_area = track_width * (track[3] - track[1])
    detection_area = detection_width * (detection[3] - detection[1])
    iou = intersection / (track_area + detection_area - intersection)
    # UVH encloses both bike and rider. Allow narrow, taller boxes that
    # tightly contain the saved bike, but give containment limited preference.
    if (two_wheeler and iou < _MIN_IOU
            and track_area < detection_area <= _MAX_RIDER_BOX_AREA_RATIO * track_area
            and detection_width <= _MAX_RIDER_BOX_WIDTH_RATIO * track_width
            and intersection >= _MIN_RIDER_CONTAINMENT * track_area):
        return _RIDER_CONTAINMENT_WEIGHT * intersection / track_area, iou, True
    return iou, iou, False


def _decisive(candidates: list[tuple[float, int]]) -> int | None:
    if not candidates:
        return None
    ordered = sorted(candidates, reverse=True)
    score, identity = ordered[0]
    if score < _MIN_IOU or (len(ordered) > 1 and score - ordered[1][0] < _ASSOCIATION_MARGIN):
        return None
    return identity


def match_frame(tracks: Mapping[int, Box], detections: Iterable[Detection], *,
                matched_indices: dict[int, int] | None = None) -> dict[int, TrackMatch]:
    """Accept only mutually decisive one-to-one associations on this frame.

    Unmapped detections may make a competing association ambiguous, but never
    contribute a study-class vote.
    """
    for identity, box in tracks.items():
        if type(identity) is not int or identity <= 0:
            raise ValueError("Expected a positive saved track ID")
        _validate_box(box)

    by_track: dict[int, list[tuple[float, int]]] = defaultdict(list)
    by_detection: dict[int, list[tuple[float, int]]] = defaultdict(list)
    matches: dict[tuple[int, int], TrackMatch] = {}
    for detection_id, (label, confidence, box) in enumerate(detections):
        key = _label_key(label)
        if not _unit(confidence):
            raise ValueError("Expected a UVH detection score between zero and one")
        _validate_box(box)
        if confidence < _MIN_DETECTION_SCORE:
            continue
        for track_id, track_box in tracks.items():
            # Both IoU and rider containment need positive intersection area.
            # Reject disjoint or just-touching boxes before computing either.
            if (track_box[2] <= box[0] or box[2] <= track_box[0]
                    or track_box[3] <= box[1] or box[3] <= track_box[1]):
                continue
            score, iou, rider_containment = _association(track_box, box, two_wheeler=key == "twowheeler")
            if score > 0:
                by_track[track_id].append((score, detection_id))
                by_detection[detection_id].append((score, track_id))
                matches[track_id, detection_id] = TrackMatch(label, _CLASS_MAP.get(key), confidence, iou, rider_containment)

    result = {}
    for track_id in sorted(by_track):
        detection_id = _decisive(by_track[track_id])
        if detection_id is not None and _decisive(by_detection[detection_id]) == track_id:
            result[track_id] = matches[track_id, detection_id]
            if matched_indices is not None:
                matched_indices[track_id] = detection_id
    return result


def classify_track(observations: Iterable[tuple[int, TrackMatch]]) -> dict:
    """Combine independent views while keeping an explicit unresolved outcome."""
    supplied = list(observations)
    timestamps = set()
    for elapsed_us, view in supplied:
        if type(elapsed_us) is not int or elapsed_us < 0 or elapsed_us in timestamps:
            raise ValueError("Expected unique nonnegative integer observation timestamps")
        if (not isinstance(view, TrackMatch) or view.study_class != _CLASS_MAP.get(_label_key(view.raw_label))
                or not _unit(view.confidence) or view.confidence < _MIN_DETECTION_SCORE
                or not _unit(view.overlap) or type(view.rider_containment) is not bool):
            raise ValueError("Expected a valid track association")
        if view.rider_containment and (view.study_class != "MC" or not 0 < view.overlap < _MIN_IOU):
            raise ValueError("Expected a valid rider containment association")
        if not view.rider_containment and view.overlap < _MIN_IOU:
            raise ValueError("Expected a valid track association")
        timestamps.add(elapsed_us)

    independent = []
    for elapsed_us, view in sorted(supplied):
        if not independent or elapsed_us - independent[-1][0] >= ADAPTIVE_BAND_US:
            independent.append((elapsed_us, view))

    votes = Counter(view.study_class for _, view in independent if view.study_class is not None)
    winner, support = votes.most_common(1)[0] if votes else (None, 0)
    supporting_times = [elapsed_us for elapsed_us, view in independent if winner and view.study_class == winner]
    span = supporting_times[-1] - supporting_times[0] if supporting_times else 0
    numerator, denominator = _MIN_AGREEMENT
    enough_agreement = denominator * support >= numerator * len(independent)

    study_class = "UNKNOWN"
    if not supplied:
        reason = "no_matched_views"
    elif not votes:
        reason = "unmapped_vehicle_type"
    elif len(independent) < _MIN_SUPPORTING_VIEWS:
        reason = "insufficient_independent_views"
    elif len(votes) > 1 and not enough_agreement:
        reason = "conflicting_study_classes"
    elif support < _MIN_SUPPORTING_VIEWS or not enough_agreement:
        reason = "insufficient_agreeing_views"
    elif span < MIN_EVIDENCE_SPAN_US:
        reason = "insufficient_support_span"
    else:
        study_class, reason = winner, "consistent_track_votes"

    return {
        "study_class": study_class,
        "reason": reason,
        "matched_views": len(supplied),
        "independent_views": len(independent),
        "mapped_views": sum(votes.values()),
        "supporting_views": support,
        "support_span_us": span,
        "votes": dict(sorted(votes.items())),
        "raw_labels": dict(sorted(Counter(view.raw_label for _, view in independent).items())),
    }
