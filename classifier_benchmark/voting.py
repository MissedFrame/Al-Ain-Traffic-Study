"""Voting policies: combine one track's per-view predictions into one decision.

A decision is a set of candidate capture classes, a statement that the track is
not a counted motor vehicle, or an abstention. Every policy is a pure function
of the views, the class map, the taxonomy and the track's stage-one label,
registered by name in POLICIES.

The `production*` policies replay the product's own steps on the stored views:
the contest between the labels of one decoder query, `match_frame`,
`classify_track` and the review flag, each imported from the product.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from statistics import median
from types import SimpleNamespace
from typing import Any

from study_classification.recording_uvh26 import UVH26_POLICY_ID, track_decisions
from study_classification.recording_visual_classification import MOTOR_LABELS
from study_classification.uvh26_detector import _merge_query_detections
from study_classification.uvh26_matching import TrackMatch, _label_key, classify_track, match_frame, matching_policy
from study_classification.uvh26_revised import compare_queries
from study_classification.uvh26_shadow import QUERY_AWARE_POLICY_ID, REVISED_POLICY_ID, _decision
from study_classification.zero_shot_policy import larger_half
from vision.live_uvh import POLICY_ID as LIVE_POLICY_ID, _Track

from .class_maps import ClassMap, resolve_candidates

Box = tuple[float, float, float, float]
QueryRow = tuple[int, tuple[str, float, Box]]
StampedMatch = tuple[int, TrackMatch | None]

CLASSES = 'classes'
NOT_A_VEHICLE = 'not_a_vehicle'
ABSTAINED = 'abstained'
PRODUCTION_SCHEME = 'alain-lvmvhv-mc-v1-draft'
UNDECIDED_STUDY_CLASS = 'UNKNOWN'
# The floor of the first zero-shot recording policy; stored predictions hold class scores only, so its successor cannot be replayed here.
VEHICLE_SCORE_FLOOR = 0.02

_PRODUCTION = matching_policy()
_TIE_TOLERANCE = 1e-9
_TRACK_KEY = 1
_QUERY = 0
_WHOLE_PICTURE: Box = (0.0, 0.0, 1.0, 1.0)
# classify_track only accepts labels from production's own map, so views from any
# other label space enter it under a production label of the same study class.
_STAND_IN_LABEL = {None: 'unmapped', **{study_class: label for label, study_class in reversed(_PRODUCTION['class_map'].items())}}


@dataclass(frozen=True)
class ViewPrediction:
    """One view's prediction; boxes are normalised to the picture, and the last four fields are optional evidence."""
    view_id: str
    elapsed_us: int
    label: str
    score: float
    scores: Mapping[str, float] | None = None
    track_box: Box | None = None
    detection_box: Box | None = None
    overlap: float | None = None
    rider_containment: bool | None = None


@dataclass(frozen=True)
class Decision:
    outcome: str
    candidates: frozenset[str]
    reason: str


Policy = Callable[..., Decision]


def _abstain(reason: str) -> Decision:
    return Decision(ABSTAINED, frozenset(), reason)


def _leading(support: Mapping[str, float]) -> tuple[frozenset[str], float]:
    highest = max(support.values())
    return frozenset(choice for choice, weight in support.items() if highest - weight <= _TIE_TOLERANCE), highest


def _decide(support: Mapping[str, float], reason: str) -> Decision:
    """Keep every choice tied for the most support, so a tie stays visible as several candidates."""
    if not support:
        return _abstain('no_views')
    if max(support.values()) <= 0:
        return _abstain('no_positive_score')
    leaders, _ = _leading(support)
    if leaders == {NOT_A_VEHICLE}:
        return Decision(NOT_A_VEHICLE, frozenset(), reason)
    if NOT_A_VEHICLE in leaders:
        return _abstain('tie_with_not_a_vehicle')
    return Decision(CLASSES, leaders, reason)


def _support(weighted_labels: Sequence[tuple[str, float]], class_map: ClassMap) -> dict[str, float]:
    """Credit each label's weight to every capture class that label may stand for."""
    support: dict[str, float] = defaultdict(float)
    for label, weight in weighted_labels:
        for choice in class_map.candidates(label) or (NOT_A_VEHICLE,):
            support[choice] += weight
    return support


def production_study_class(label: str, class_map: ClassMap, taxonomy: dict[str, Any]) -> str | None:
    """Return the study class a view votes for: the one its candidates agree on, else production's own entry.

    Production's entry only decides a label the capture map leaves open across study classes, which is how a
    label such as `lcv` still votes MV here exactly as it does in production.
    """
    agreed = resolve_candidates(taxonomy, level=PRODUCTION_SCHEME, candidates=class_map.candidates(label))
    return agreed or _PRODUCTION['class_map'].get(_label_key(label))


def _capture_decision(winner: str, reason: str, voted_labels: Sequence[str], class_map: ClassMap, taxonomy: dict[str, Any]) -> Decision:
    """Report a study class as the capture classes inside it that the supporting labels allow."""
    scheme = taxonomy['reporting_schemes'][PRODUCTION_SCHEME]
    if winner not in scheme['codes']:
        return _abstain(reason)
    members = frozenset(capture_class for capture_class, code in scheme['mapping'].items() if code == winner)
    voted = frozenset(candidate for label in voted_labels for candidate in class_map.candidates(label))
    return Decision(CLASSES, members & voted or members, reason)


def leader_with_production_thresholds(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
                                      observed_label: str | None = None) -> Decision:
    """Vote the strongest label of every view through classify_track; no query contest and no review flag."""
    eligible = [view for view in views if view.score >= _PRODUCTION['min_detection_score']]
    study_classes = [production_study_class(view.label, class_map, taxonomy) for view in eligible]
    verdict = classify_track(
        (view.elapsed_us, TrackMatch(_STAND_IN_LABEL[study_class], study_class, view.score, 1.0))
        for view, study_class in zip(eligible, study_classes, strict=True))
    voted_labels = [view.label for view, study_class in zip(eligible, study_classes, strict=True) if study_class == verdict['study_class']]
    return _capture_decision(verdict['study_class'], verdict['reason'], voted_labels, class_map, taxonomy)


def plain_detections(rows: Sequence[QueryRow]) -> list[tuple[str, float, Box]]:
    """What `detector.predict` hands to match_frame: every label of the query as its own detection."""
    return [detection for _, detection in rows]


def query_aware_detections(rows: Sequence[QueryRow]) -> list[tuple[str, float, Box]]:
    """What `detector.predict_query_aware` hands to match_frame: one detection when all labels share a study class."""
    return _merge_query_detections([query for query, _ in rows], [detection for _, detection in rows],
                                   _PRODUCTION['min_detection_score'], _PRODUCTION['class_map'])


def revised_detections(rows: Sequence[QueryRow]) -> list[tuple[str, float, Box]]:
    """What revised matching hands to match_frame: also one detection when the leader is strong and well separated."""
    return compare_queries(rows)[1]


def product_match(view: ViewPrediction, detections_of: Callable[[Sequence[QueryRow]], list]) -> TrackMatch | None:
    """Replay the product's contest between the labels of the view's decoder query for the track box.

    Labels left as separate detections share one box, so they tie and the view goes unmatched, as in the
    product. The stored boxes matter only to rider containment, which treats a two-wheeler label differently.
    """
    with_geometry = view.track_box is not None and view.detection_box is not None
    track_box, detection_box = (view.track_box, view.detection_box) if with_geometry else (_WHOLE_PICTURE, _WHOLE_PICTURE)
    hypotheses = {view.label: view.score, **(view.scores or {})}
    rows = [(_QUERY, (label, score, detection_box)) for label, score in hypotheses.items()]
    match = match_frame({_TRACK_KEY: track_box}, detections_of(rows)).get(_TRACK_KEY)
    if match is not None and view.overlap is not None and _label_key(match.raw_label) == _label_key(view.label):
        return replace(match, overlap=view.overlap, rider_containment=bool(view.rider_containment))
    return match


def recording_verdict(observed_label: str, stamped_matches: Sequence[StampedMatch]) -> dict[str, Any]:
    track = {'track_id': _TRACK_KEY, 'observed_label': observed_label}
    return _decision(_TRACK_KEY, track, [(stamp, match) for stamp, match in stamped_matches if match is not None])


def plain_recording_verdict(observed_label: str, stamped_matches: Sequence[StampedMatch]) -> dict[str, Any]:
    track = {'track_id': _TRACK_KEY, 'observed_label': observed_label}
    observations = [(stamp, match) for stamp, match in stamped_matches if match is not None]
    return track_decisions({_TRACK_KEY: track}, {_TRACK_KEY: observations})[0]


def live_verdict(observed_label: str, stamped_matches: Sequence[StampedMatch]) -> dict[str, Any]:
    """Feed the views in time order to the live vote, then expire the track as the end of a session does."""
    live_track = None
    for frame_id, (stamp, match) in enumerate(sorted(stamped_matches, key=lambda stamped: stamped[0])):
        live_track = live_track or _Track(stamp, stamp, frame_id)
        live_track.advance(SimpleNamespace(elapsed_us=stamp, frame_id=frame_id), observed_label, match)
    if live_track is None:
        return classify_track(())
    study_class, reason = live_track.decision
    return {'study_class': UNDECIDED_STUDY_CLASS if study_class == 'PENDING' else study_class, 'reason': reason}


def _product_decision(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any], observed_label: str | None,
                      detections_of: Callable[[Sequence[QueryRow]], list],
                      verdict_of: Callable[[str, Sequence[StampedMatch]], dict[str, Any]]) -> Decision:
    if observed_label is None:
        raise ValueError('A production policy needs the stage-one label of the track (observed_label in the manifest)')
    differing = sorted(label for label in class_map.candidates_by_label_key
                       if production_study_class(label, class_map, taxonomy) != _PRODUCTION['class_map'].get(label))
    if differing:
        raise ValueError(f'A production policy reads labels with the product\'s own map, which differs from the {class_map.detector} '
                         f'class map on: {", ".join(differing)}. Use leader_with_production_thresholds for this run')
    if observed_label not in MOTOR_LABELS:
        return _abstain('not_a_stage_one_motor_track')
    stamped_matches = [(view.elapsed_us, product_match(view, detections_of)) for view in views]
    verdict = verdict_of(observed_label, stamped_matches)
    voted_labels = [match.raw_label for _, match in stamped_matches if match is not None and match.study_class == verdict['study_class']]
    return _capture_decision(verdict['study_class'], verdict['reason'], voted_labels, class_map, taxonomy)


def production(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
               observed_label: str | None = None) -> Decision:
    """The product's default for a recording, revised matching, on the stored views and without its recovery pass."""
    return _product_decision(views=views, class_map=class_map, taxonomy=taxonomy, observed_label=observed_label,
                             detections_of=revised_detections, verdict_of=recording_verdict)


def production_query_aware(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
                           observed_label: str | None = None) -> Decision:
    """The recording policy before revised matching: a query votes only when all its labels share a study class."""
    return _product_decision(views=views, class_map=class_map, taxonomy=taxonomy, observed_label=observed_label,
                             detections_of=query_aware_detections, verdict_of=recording_verdict)


def production_plain(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
                     observed_label: str | None = None) -> Decision:
    """The first recording policy: a query votes only when a single label clears the score floor."""
    return _product_decision(views=views, class_map=class_map, taxonomy=taxonomy, observed_label=observed_label,
                             detections_of=plain_detections, verdict_of=plain_recording_verdict)


def production_live(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
                    observed_label: str | None = None) -> Decision:
    """The live camera estimate: revised matching, the endpoint extension, and no recovery pass by design."""
    return _product_decision(views=views, class_map=class_map, taxonomy=taxonomy, observed_label=observed_label,
                             detections_of=revised_detections, verdict_of=live_verdict)


def plurality(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
              observed_label: str | None = None) -> Decision:
    """One vote per view for every capture class its label may stand for; the most-supported classes win."""
    return _decide(_support([(view.label, 1.0) for view in views], class_map), 'most_views')


def supported_plurality(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
                        observed_label: str | None = None) -> Decision:
    """Plurality that abstains below production's minimum supporting views and agreement fraction."""
    support = _support([(view.label, 1.0) for view in views], class_map)
    if not support:
        return _abstain('no_views')
    _, highest = _leading(support)
    numerator, denominator = _PRODUCTION['min_agreement_fraction']
    if highest < _PRODUCTION['min_supporting_views']:
        return _abstain('insufficient_agreeing_views')
    if denominator * highest < numerator * len(views):
        return _abstain('insufficient_agreement')
    return _decide(support, 'most_views_with_agreement')


def score_weighted(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
                   observed_label: str | None = None) -> Decision:
    """Plurality in which each view's vote weighs as much as its top score."""
    return _decide(_support([(view.label, view.score) for view in views], class_map), 'highest_total_score')


def score_distribution(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
                       observed_label: str | None = None) -> Decision:
    """Add up every per-label score a view carries, falling back to its top label when it carries none."""
    weighted_labels = [(label, score) for view in views for label, score in {view.label: view.score, **(view.scores or {})}.items()]
    return _decide(_support(weighted_labels, class_map), 'highest_total_score_over_all_labels')


def _box_area(box: Box | None) -> float:
    return 0.0 if box is None else (box[2] - box[0]) * (box[3] - box[1])


def score_weighted_with_vehicle_floor(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any],
                                      observed_label: str | None = None) -> Decision:
    """score_weighted, after rejecting a track whose typical view matches no class at all.

    This is the rule of the first zero-shot recording policy, kept as a replay on stored class scores. The product
    now asks whether a background description fits the crop better than any class, which needs logits that stored
    predictions do not hold. The median of the larger half of the views decides, by the area of the tracked box:
    one vehicle passing through a track of road surface does not rescue it, and a vehicle seen mostly from afar
    is not lost. Views without a tracked box count as equally small.
    """
    if not views:
        return _abstain('no_views')
    areas = [_box_area(view.track_box) for view in views]
    if median(views[position].score for position in larger_half(areas)) < VEHICLE_SCORE_FLOOR:
        return Decision(NOT_A_VEHICLE, frozenset(), 'typical_view_below_vehicle_floor')
    return score_weighted(views=views, class_map=class_map, taxonomy=taxonomy, observed_label=observed_label)


POLICIES: dict[str, Policy] = {policy.__name__: policy for policy in (
    production, production_query_aware, production_plain, production_live, leader_with_production_thresholds,
    plurality, supported_plurality, score_weighted, score_distribution, score_weighted_with_vehicle_floor)}
PRODUCT_POLICY_IDS = {production.__name__: REVISED_POLICY_ID, production_query_aware.__name__: QUERY_AWARE_POLICY_ID,
                      production_plain.__name__: UVH26_POLICY_ID, production_live.__name__: LIVE_POLICY_ID}
