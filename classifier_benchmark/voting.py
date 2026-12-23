"""Voting policies: combine one track's per-view predictions into one decision.

A decision is a set of candidate capture classes, a statement that the track is
not a counted motor vehicle, or an abstention. Every policy is a pure function
of the views, the class map and the taxonomy, registered by name in POLICIES.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from study_classification.uvh26_matching import TrackMatch, _label_key, classify_track, matching_policy

from .class_maps import ClassMap, resolve_candidates

CLASSES = 'classes'
NOT_A_VEHICLE = 'not_a_vehicle'
ABSTAINED = 'abstained'
PRODUCTION_SCHEME = 'alain-lvmvhv-mc-v1-draft'

_PRODUCTION = matching_policy()
_TIE_TOLERANCE = 1e-9
# classify_track only accepts labels from production's own map, so views from any
# other label space enter it under a production label of the same study class.
_STAND_IN_LABEL = {None: 'unmapped', **{study_class: label for label, study_class in reversed(_PRODUCTION['class_map'].items())}}


@dataclass(frozen=True)
class ViewPrediction:
    view_id: str
    elapsed_us: int
    label: str
    score: float
    scores: Mapping[str, float] | None = None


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


def production(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any]) -> Decision:
    """Apply production's classify_track to the views and report its study class as capture candidates."""
    eligible = [view for view in views if view.score >= _PRODUCTION['min_detection_score']]
    study_classes = [production_study_class(view.label, class_map, taxonomy) for view in eligible]
    verdict = classify_track(
        (view.elapsed_us, TrackMatch(_STAND_IN_LABEL[study_class], study_class, view.score, 1.0))
        for view, study_class in zip(eligible, study_classes, strict=True))
    winner = verdict['study_class']
    if winner not in taxonomy['reporting_schemes'][PRODUCTION_SCHEME]['codes']:
        return _abstain(verdict['reason'])
    members = frozenset(capture_class for capture_class, code in taxonomy['reporting_schemes'][PRODUCTION_SCHEME]['mapping'].items()
                        if code == winner)
    voted = frozenset(candidate for view, study_class in zip(eligible, study_classes, strict=True) if study_class == winner
                      for candidate in class_map.candidates(view.label))
    return Decision(CLASSES, members & voted or members, verdict['reason'])


def plurality(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any]) -> Decision:
    """One vote per view for every capture class its label may stand for; the most-supported classes win."""
    return _decide(_support([(view.label, 1.0) for view in views], class_map), 'most_views')


def supported_plurality(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any]) -> Decision:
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


def score_weighted(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any]) -> Decision:
    """Plurality in which each view's vote weighs as much as its top score."""
    return _decide(_support([(view.label, view.score) for view in views], class_map), 'highest_total_score')


def score_distribution(*, views: Sequence[ViewPrediction], class_map: ClassMap, taxonomy: dict[str, Any]) -> Decision:
    """Add up every per-label score a view carries, falling back to its top label when it carries none."""
    weighted_labels = [(label, score) for view in views for label, score in {view.label: view.score, **(view.scores or {})}.items()]
    return _decide(_support(weighted_labels, class_map), 'highest_total_score_over_all_labels')


POLICIES: dict[str, Policy] = {policy.__name__: policy
                               for policy in (production, plurality, supported_plurality, score_weighted, score_distribution)}
