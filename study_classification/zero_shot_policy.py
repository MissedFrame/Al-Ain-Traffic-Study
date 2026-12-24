"""Choose a saved track's views and turn their zero-shot scores into one study class."""
from collections import defaultdict
from functools import cache
import math
from statistics import median

from dataset_tools.capture_classes import load_capture_taxonomy

from . import CLASS_ORDER
from .zero_shot_scorer import DEFAULT_PROMPTS, ZERO_SHOT_SCORE_KIND, load_prompts

POLICY_ID = 'zero_shot_track_v1'
REPORTING_SCHEME = 'alain-lvmvhv-mc-v1-draft'
UNDECIDED = 'UNKNOWN'
# Five views scored the same as every view on both benchmark clips, at a fifth of the work.
MAX_VIEWS_PER_TRACK = 5
TRACK_SPAN_PER_VIEW_US = 200_000
SUFFICIENT_SHORT_SIDE_PX = 48
MIN_EDGE_CLEARANCE_PX = 2
CROP_MARGIN = 0.15
# Chosen on the first benchmark clip only: non-vehicle tracks had a median SigLIP 2 score of at most 0.04
# (31 of 32 below 0.005) and vehicles of at least 0.05, bar one car seen only as a roof at the picture edge.
VEHICLE_SCORE_FLOOR = 0.02
# A distant vehicle scores as low as road surface, so only the larger half of a track's crops says whether it is one.
VEHICLE_FLOOR_VIEWS = 'larger_half_by_crop_area'
REASONS = {**dict.fromkeys(CLASS_ORDER, frozenset({'highest_total_score'})),
           UNDECIDED: frozenset({'no_scored_views', 'typical_view_below_vehicle_floor', 'tied_study_classes',
                                 'unmapped_vehicle_type'})}
_TIE_TOLERANCE = 1e-9


@cache
def _capture_taxonomy():
    return load_capture_taxonomy()


@cache
def _class_map():
    mapping = _capture_taxonomy()['reporting_schemes'][REPORTING_SCHEME]['mapping']
    if not {code for code in mapping.values() if code is not None} <= set(CLASS_ORDER):
        raise ValueError('The reporting scheme maps a capture class outside the study classes')
    return tuple(mapping.items())


def class_map():
    """Return the study class of every capture class, None where the scheme leaves it open."""
    return dict(_class_map())


@cache
def prompts():
    return load_prompts(DEFAULT_PROMPTS, _capture_taxonomy())


def policy():
    """Describe every setting that changes a decision, for the classification receipt."""
    return {'policy_id': POLICY_ID, 'reporting_scheme': REPORTING_SCHEME, 'class_map': class_map(),
            'prompts_version': prompts()['version'], 'prompts_sha256': prompts()['sha256'],
            'view_score': ZERO_SHOT_SCORE_KIND, 'vote': 'sum_of_each_view_top_class_score',
            'max_views_per_track': MAX_VIEWS_PER_TRACK, 'track_span_per_view_us': TRACK_SPAN_PER_VIEW_US,
            'sufficient_short_side_px': SUFFICIENT_SHORT_SIDE_PX, 'min_edge_clearance_px': MIN_EDGE_CLEARANCE_PX,
            'crop_margin': CROP_MARGIN, 'vehicle_score_floor': VEHICLE_SCORE_FLOOR,
            'vehicle_floor_views': VEHICLE_FLOOR_VIEWS}


class ViewChoice:
    """Keep the best observation of each equal part of one track's life.

    A track has one part for every 200 ms of its life, five at most. A view ranks
    by clearance from the picture edge, then by size up to the point where the
    vehicle is readable, then by being earlier, and never by class.
    """

    def __init__(self, start, end, *, width, height):
        self.start, self.span = start, end - start + 1
        self.width, self.height = width, height
        self.parts = min(MAX_VIEWS_PER_TRACK, 1 + (end - start) // TRACK_SPAN_PER_VIEW_US)
        self.best = {}

    def offer(self, pts, stamp, box):
        left, top, right, bottom = box
        part = self.parts * (stamp - self.start) // self.span
        if not 0 <= part < self.parts:
            raise ValueError('Observation lies outside the life of its track')
        short_side = min((right - left) * self.width, (bottom - top) * self.height)
        clearance = min(left * self.width, top * self.height, (1 - right) * self.width, (1 - bottom) * self.height)
        rank = (clearance >= MIN_EDGE_CLEARANCE_PX, min(short_side, SUFFICIENT_SHORT_SIDE_PX), -stamp)
        if part not in self.best or rank > self.best[part][0]:
            self.best[part] = rank, (pts, stamp, tuple(box))

    def views(self):
        return [self.best[part][1] for part in sorted(self.best)]


def choose_views(observations, *, width, height):
    """Choose the views of one track from its (pts, elapsed microseconds, normalised box) observations in time order."""
    if not observations:
        return []
    choice = ViewChoice(observations[0][1], observations[-1][1], width=width, height=height)
    for pts, stamp, box in observations:
        choice.offer(pts, stamp, box)
    return choice.views()


def crop_bounds(box, width, height):
    """Whole-pixel bounds of a source-pixel box with the context margin, kept inside the picture."""
    left, top, right, bottom = box
    horizontal_margin, vertical_margin = (right - left) * CROP_MARGIN, (bottom - top) * CROP_MARGIN
    return (max(0, math.floor(left - horizontal_margin)), max(0, math.floor(top - vertical_margin)),
            min(width, math.ceil(right + horizontal_margin)), min(height, math.ceil(bottom + vertical_margin)))


def _undecided(reason, capture_class=None):
    return {'study_class': UNDECIDED, 'capture_class': capture_class, 'reason': reason}


def larger_half(areas):
    """Positions of the larger half of the views, the middle one included; equal areas keep the later views."""
    return sorted(range(len(areas)), key=lambda position: (areas[position], position))[len(areas) // 2:]


def decide(view_scores, view_areas):
    """Return one track's study class, capture class and reason from its views' class scores and crop areas.

    Each view votes for its best class with that class's score. The scores are
    independent per class, so a track whose typical view is weak for every class
    shows no vehicle and stays undecided. The typical view is the median of the
    larger half of the crops; every view still votes for the class.
    """
    if len(view_scores) != len(view_areas):
        raise ValueError('Every scored view needs its crop area')
    if not view_scores:
        return _undecided('no_scored_views')
    votes = [max(scores.items(), key=lambda item: item[1]) for scores in view_scores]
    if median(votes[position][1] for position in larger_half(view_areas)) < VEHICLE_SCORE_FLOOR:
        return _undecided('typical_view_below_vehicle_floor')
    support = defaultdict(float)
    for capture_class, score in votes:
        support[capture_class] += score
    highest = max(support.values())
    leaders = [capture_class for capture_class, total in support.items() if highest - total <= _TIE_TOLERANCE]
    capture_class = leaders[0] if len(leaders) == 1 else None
    study_classes = {class_map()[leader] for leader in leaders}
    if len(study_classes) > 1:
        return _undecided('tied_study_classes')
    study_class = study_classes.pop()
    if study_class is None:
        return _undecided('unmapped_vehicle_type', capture_class)
    return {'study_class': study_class, 'capture_class': capture_class, 'reason': 'highest_total_score'}
