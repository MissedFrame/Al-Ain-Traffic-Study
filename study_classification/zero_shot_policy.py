"""Choose a saved track's views and turn their zero-shot scores into one study class."""
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cache
import math
from statistics import fmean, median

from dataset_tools.capture_classes import load_capture_taxonomy

from . import CLASS_ORDER
from .zero_shot_head import DEFAULT_HEAD, NOT_A_VEHICLE, load_head
from .zero_shot_scorer import (
    DEFAULT_CONTESTS, DEFAULT_PROMPTS, SIGLIP2, ZERO_SHOT_SCORE_KIND, class_logits, class_scores, load_contests, load_prompts)

POLICY_ID = 'zero_shot_track_v4'
HEAD_POLICY_ID = 'zero_shot_head_track_v5'
REPORTING_SCHEME = 'alain-lvmvhv-mc-v1-draft'
UNDECIDED = 'UNKNOWN'
# Five views scored the same as every view on both benchmark clips, at a fifth of the work.
MAX_VIEWS_PER_TRACK = 5
TRACK_SPAN_PER_VIEW_US = 200_000
SUFFICIENT_SHORT_SIDE_PX = 48
MIN_EDGE_CLEARANCE_PX = 2
CROP_MARGIN = 0.15
BACKGROUND = 'background'
TRUCK_TYPE = 'truck_type'
TRUCK_CLASSES = ('RIGID_TRUCK_2_AXLE', 'RIGID_TRUCK_3_PLUS_AXLE', 'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'ARTICULATED_TRUCK')
ARTICULATED_CLASS = 'ARTICULATED_TRUCK'
# The contest tells rigid from articulated and never counts axles, so every rigid truck gets the class that says so.
RIGID_CLASS = 'RIGID_TRUCK_AXLES_NOT_VISIBLE'
CAR_CLASS = 'CAR'
# A car scores almost as high on these descriptions as on its own, so a narrow lead for one of them is not evidence.
CAR_LOOKALIKES = ('PICKUP', 'VAN')
# Chosen on the four labelled clips, where leads of 0.02 and 0.03 scored within one track of each other.
CLEAR_LEAD_OVER_CAR = 0.03
THREE_WHEELER_CLASS = 'THREE_WHEELER'
# One view of a three-wheeler passing through the box outscores every view of the tracked vehicle, so the lead is read
# in the typical view. On the four labelled clips every lead from 0.005 to 0.5 scored the same.
CLEAR_LEAD_OF_THREE_WHEELER = 0.03
VOTE_REASON, CONTEST_REASON, UNREADABLE_REASON = 'highest_total_score', 'truck_type_contest', 'no_readable_truck_view'
NEAR_TIE_REASON = 'near_tie_with_car'
REASONS = {**dict.fromkeys(CLASS_ORDER, frozenset({VOTE_REASON})),
           'LV': frozenset({VOTE_REASON, NEAR_TIE_REASON}),
           'MV': frozenset({VOTE_REASON, CONTEST_REASON}),
           'HV': frozenset({VOTE_REASON, CONTEST_REASON, UNREADABLE_REASON}),
           UNDECIDED: frozenset({'no_scored_views', 'background_beats_vehicle', 'tied_study_classes',
                                 'unmapped_vehicle_type'})}
HEAD_REASON = 'trained_head_with_zero_shot_scores'
HEAD_REASONS = {study_class: reasons | {HEAD_REASON} if study_class in CLASS_ORDER else reasons
                for study_class, reasons in REASONS.items()}
_TIE_TOLERANCE = 1e-9


@cache
def _capture_taxonomy():
    return load_capture_taxonomy()


@cache
def _class_map():
    mapping = _capture_taxonomy()['reporting_schemes'][REPORTING_SCHEME]['mapping']
    if not {code for code in mapping.values() if code is not None} <= set(CLASS_ORDER):
        raise ValueError('The reporting scheme maps a capture class outside the study classes')
    if not {CAR_CLASS, THREE_WHEELER_CLASS, *CAR_LOOKALIKES, *TRUCK_CLASSES} <= set(mapping):
        raise ValueError('The capture taxonomy lacks a class the decision names')
    return tuple(mapping.items())


def class_map():
    """Return the study class of every capture class, None where the scheme leaves it open."""
    return dict(_class_map())


@cache
def prompts():
    return load_prompts(DEFAULT_PROMPTS, _capture_taxonomy())


@cache
def contests():
    """The background descriptions and the truck-type answers, checked against what the decision can publish."""
    loaded = load_contests(DEFAULT_CONTESTS, _capture_taxonomy())
    answers = loaded[TRUCK_TYPE]
    if loaded['templates'] != prompts()['templates']:
        raise ValueError('Contests and class prompts must use the same templates')
    if not {ARTICULATED_CLASS, RIGID_CLASS} <= set(answers) or set(answers) & set(TRUCK_CLASSES) != {ARTICULATED_CLASS, RIGID_CLASS}:
        raise ValueError('The truck-type contest must answer articulated, rigid without an axle count, and no other truck class')
    if (any(CONTEST_REASON not in REASONS.get(class_map()[answer], ()) for answer in answers)
            or UNREADABLE_REASON not in REASONS.get(class_map()[RIGID_CLASS], ())):
        raise ValueError('A truck-type answer maps to a study class that cannot carry the contest as its reason')
    if NEAR_TIE_REASON not in REASONS.get(class_map()[CAR_CLASS], ()):
        raise ValueError('The car class maps to a study class that cannot carry a near tie as its reason')
    return loaded


def further_prompts():
    """Texts the scorer reads beside the class prompts, keyed by the contest and the answer they speak for."""
    return {(BACKGROUND, BACKGROUND): contests()[BACKGROUND],
            **{(TRUCK_TYPE, answer): texts for answer, texts in contests()[TRUCK_TYPE].items()}}


def policy():
    """Describe every setting that changes a decision, for the classification receipt."""
    return {'policy_id': POLICY_ID, 'reporting_scheme': REPORTING_SCHEME, 'class_map': class_map(),
            'prompts_version': prompts()['version'], 'prompts_sha256': prompts()['sha256'],
            'contests_version': contests()['version'], 'contests_sha256': contests()['sha256'],
            'view_score': ZERO_SHOT_SCORE_KIND, 'vote': 'sum_of_each_view_top_class_score',
            'max_views_per_track': MAX_VIEWS_PER_TRACK, 'track_span_per_view_us': TRACK_SPAN_PER_VIEW_US,
            'sufficient_short_side_px': SUFFICIENT_SHORT_SIDE_PX, 'min_edge_clearance_px': MIN_EDGE_CLEARANCE_PX,
            'crop_margin': CROP_MARGIN,
            'not_a_vehicle': 'best_class_mean_prompt_logit_below_highest_background_prompt_logit',
            'not_a_vehicle_views': 'every_view',
            'near_tie_with_car_classes': list(CAR_LOOKALIKES), 'near_tie_with_car_lead': CLEAR_LEAD_OVER_CAR,
            'near_tie_with_car_statistic': 'mean_over_views_of_class_score_minus_car_score',
            'three_wheeler_class': THREE_WHEELER_CLASS, 'three_wheeler_lead': CLEAR_LEAD_OF_THREE_WHEELER,
            'three_wheeler_statistic': 'median_over_views_of_class_score_minus_best_other_class_score',
            'three_wheeler_without_lead': 'class_takes_no_part_in_the_background_question_or_the_vote',
            'truck_type_classes': list(TRUCK_CLASSES), 'truck_type_answers': list(contests()[TRUCK_TYPE]),
            'truck_type_answer_score': 'log_of_mean_exponential_of_prompt_logits',
            'truck_type_views': 'mean_over_larger_half_by_box_area_of_readable_views_else_of_all_views',
            'truck_type_readable_short_side_px': SUFFICIENT_SHORT_SIDE_PX,
            'truck_type_rigid_class': RIGID_CLASS, 'truck_type_unreadable_class': RIGID_CLASS}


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


@dataclass(frozen=True)
class View:
    """What one scored crop tells the decision: sizes in source pixels, logits as the model gave them."""
    class_scores: dict
    class_logits: dict
    background_logit: float
    truck_type_logits: dict
    crop_area: float
    box_width: float
    box_height: float
    head_log_probabilities: dict = field(default_factory=dict)


def log_mean_exponential(logits):
    """Pool the prompt logits of one answer so that its best-matching descriptions carry it."""
    highest = max(logits)
    return highest + math.log(fmean(math.exp(logit - highest) for logit in logits))


def read_view(prompt_logits, prompt_classes, further_labels, *, crop_area, box_width, box_height, head_classes=()):
    """Turn one crop's row into a View: class prompt logits, further prompt logits, then the head's log probabilities."""
    prompts_end = len(prompt_classes) + len(further_labels)
    if len(prompt_logits) != prompts_end + len(head_classes):
        raise ValueError('Every prompt needs one logit and every head class one log probability')
    class_part, label_space = prompt_logits[:len(prompt_classes)], list(dict.fromkeys(prompt_classes))
    head_log_probabilities = {capture_class: float(value)
                              for capture_class, value in zip(head_classes, prompt_logits[prompts_end:], strict=True)}
    if not all(math.isfinite(value) for value in head_log_probabilities.values()):
        raise ValueError('The head returned a log probability that is not finite')
    further = defaultdict(list)
    for label, logit in zip(further_labels, prompt_logits[len(prompt_classes):prompts_end], strict=True):
        if not math.isfinite(logit):
            raise ValueError('The model returned a prompt logit that is not finite')
        further[label].append(float(logit))
    truck_type = {answer: log_mean_exponential(values) for (contest, answer), values in further.items() if contest == TRUCK_TYPE}
    if (BACKGROUND, BACKGROUND) not in further or not truck_type:
        raise ValueError('Every view needs background logits and truck-type logits')
    return View(class_scores=class_scores(class_part, prompt_classes, label_space),
                class_logits=class_logits(class_part, prompt_classes, label_space),
                background_logit=max(further[BACKGROUND, BACKGROUND]), truck_type_logits=truck_type,
                crop_area=crop_area, box_width=box_width, box_height=box_height,
                head_log_probabilities=head_log_probabilities)


def is_clearly_a_three_wheeler(views):
    """Whether the three-wheeler description leads every other class in the typical view of the track.

    Three-wheelers are rare and their description scores high, so a single view in which one passes through the box
    of another vehicle would win the vote alone. The median over the views ignores such a view, which a mean does not.
    """
    return median(view.class_scores[THREE_WHEELER_CLASS]
                  - max(score for capture_class, score in view.class_scores.items() if capture_class != THREE_WHEELER_CLASS)
                  for view in views) >= CLEAR_LEAD_OF_THREE_WHEELER


def contending_classes(views):
    """The classes that take part in one track's decision: every class, the three-wheeler only with a clear lead."""
    three_wheeler_contends = is_clearly_a_three_wheeler(views)
    return [capture_class for capture_class in views[0].class_scores
            if capture_class != THREE_WHEELER_CLASS or three_wheeler_contends]


def shows_a_vehicle(views, contenders):
    """Whether the best contending class describes at least one crop as well as the best background description.

    Glare, distance or a camera overhead can make most crops of a real vehicle look like background, while
    scenery the detector followed rarely has a single crop that a class describes better. Both sides are logits
    of the same crop, so the comparison holds at any camera height, which an absolute score did not.
    """
    return any(max(view.class_logits[capture_class] for capture_class in contenders) >= view.background_logit
               for view in views)


def barely_leads_car(capture_class, views):
    """Whether a class a car is easily mistaken for won the vote without clearly outscoring the car description."""
    return (capture_class in CAR_LOOKALIKES
            and fmean(view.class_scores[capture_class] - view.class_scores[CAR_CLASS] for view in views) < CLEAR_LEAD_OVER_CAR)


def truck_type(views):
    """Return the capture class and the reason of a track the class vote placed in a truck class.

    Only views large enough to read take part, when there are any; of those the larger half by tracked box
    are averaged per answer. An answer that is not a truck class takes the vehicle back out of the trucks.
    Without a readable view the truck type is not named and the track gets the rigid class that claims no axle count.
    """
    readable = [view for view in views if min(view.box_width, view.box_height) >= SUFFICIENT_SHORT_SIDE_PX]
    asked = readable or list(views)
    largest = [asked[position] for position in larger_half([view.box_width * view.box_height for view in asked])]
    totals = {answer: fmean(view.truck_type_logits[answer] for view in largest) for answer in asked[0].truck_type_logits}
    answer = max(totals, key=totals.get)
    if answer in TRUCK_CLASSES and not readable:
        return RIGID_CLASS, UNREADABLE_REASON
    return answer, CONTEST_REASON


def decide(views):
    """Return one track's study class, capture class and reason from its scored views.

    The three-wheeler class takes part only in a track whose typical view it clearly leads. A track whose every
    crop a background description fits better than any contending class shows no vehicle and stays undecided.
    Otherwise each view votes for its best contending class with that class's score, which is independent per
    class. A pickup or van that wins without clearly outscoring the car description is a car. A track the vote
    places in a truck class then has its type settled by the truck-type contest.
    """
    if not views:
        return _undecided('no_scored_views')
    contenders = contending_classes(views)
    if not shows_a_vehicle(views, contenders):
        return _undecided('background_beats_vehicle')
    votes = [max(((capture_class, view.class_scores[capture_class]) for capture_class in contenders), key=lambda item: item[1])
             for view in views]
    support = defaultdict(float)
    for capture_class, score in votes:
        support[capture_class] += score
    highest = max(support.values())
    leaders = [capture_class for capture_class, total in support.items() if highest - total <= _TIE_TOLERANCE]
    capture_class = leaders[0] if len(leaders) == 1 else None
    reason = VOTE_REASON
    if barely_leads_car(capture_class, views):
        capture_class, reason, leaders = CAR_CLASS, NEAR_TIE_REASON, [CAR_CLASS]
    if capture_class in TRUCK_CLASSES:
        capture_class, reason = truck_type(views)
        leaders = [capture_class]
    study_classes = {class_map()[leader] for leader in leaders}
    if len(study_classes) > 1:
        return _undecided('tied_study_classes')
    study_class = study_classes.pop()
    if study_class is None:
        return _undecided('unmapped_vehicle_type', capture_class)
    return {'study_class': study_class, 'capture_class': capture_class, 'reason': reason}


@cache
def head():
    """The trained head and the classes it may answer with, checked against what the decision can publish."""
    loaded = load_head(DEFAULT_HEAD, _capture_taxonomy(), SIGLIP2)
    answers = [capture_class for capture_class in loaded['classes'] if capture_class not in (NOT_A_VEHICLE, THREE_WHEELER_CLASS)]
    if len(answers) < 2:
        raise ValueError('The trained head must be able to answer with at least two capture classes')
    return {**loaded, 'answers': answers}


def head_policy():
    """Describe every setting of the rule that lets the trained head name the class, for the classification receipt."""
    loaded = head()
    return {**policy(), 'policy_id': HEAD_POLICY_ID, 'head_version': loaded['version'], 'head_sha256': loaded['sha256'],
            'head_weights_sha256': loaded['weights_sha256'], 'head_classes': loaded['classes'],
            'head_answers': loaded['answers'], 'head_zero_shot_weight': loaded['zero_shot_weight'],
            'head_decides': 'every_track_the_zero_shot_rule_gives_a_capture_class_other_than_the_three_wheeler',
            'head_class_score': 'mean_over_views_of_head_log_probability_plus_weighted_mean_over_views_of_class_log_share',
            'class_log_share': 'log_softmax_of_mean_prompt_logit_per_class_over_every_capture_class'}


def class_log_shares(view):
    """How the zero-shot class logits of one view split between the capture classes, as log shares that sum to one."""
    highest = max(view.class_logits.values())
    total = highest + math.log(sum(math.exp(logit - highest) for logit in view.class_logits.values()))
    return {capture_class: logit - total for capture_class, logit in view.class_logits.items()}


def decide_with_head(views):
    """Return one track's decision with the trained head naming the class of every vehicle the zero-shot rule accepts.

    The zero-shot rule keeps the two decisions the head has too few labelled examples for: whether the track
    shows a vehicle at all, and whether it is a three-wheeler. For every other track the class is the one with
    the highest sum of the head's log probability and the weighted zero-shot log share, each averaged over the
    views. The head alone follows the cameras it was fitted on; the zero-shot share alone confuses classes whose
    descriptions overlap; held out, the two together were right more often than either.
    """
    decision = decide(views)
    if decision['capture_class'] in (None, THREE_WHEELER_CLASS):
        return decision
    loaded = head()
    if any(list(view.head_log_probabilities) != loaded['classes'] for view in views):
        raise ValueError('The views were not scored with the trained head')
    shares = [class_log_shares(view) for view in views]
    totals = {answer: fmean(view.head_log_probabilities[answer] for view in views)
              + loaded['zero_shot_weight'] * fmean(share[answer] for share in shares) for answer in loaded['answers']}
    capture_class = max(totals, key=totals.get)
    study_class = class_map()[capture_class]
    if study_class is None:
        return _undecided('unmapped_vehicle_type', capture_class)
    return {'study_class': study_class, 'capture_class': capture_class, 'reason': HEAD_REASON}


@dataclass(frozen=True)
class Rule:
    """One way of deciding a track, with what a classification receipt records and checks about it."""
    policy_id: str
    decide: Callable
    policy: Callable
    reasons: Mapping
    head: Callable


RULES = {rule.policy_id: rule for rule in (Rule(POLICY_ID, decide, policy, REASONS, lambda: None),
                                           Rule(HEAD_POLICY_ID, decide_with_head, head_policy, HEAD_REASONS, head))}
