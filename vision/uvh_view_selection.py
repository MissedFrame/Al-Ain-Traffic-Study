"""Choose real, temporally independent UVH matches for an offline second opinion."""

from bisect import bisect_right
from dataclasses import dataclass

from study_classification.recording_uvh26 import uvh26_review_flag
from study_classification.uvh26_matching import TrackMatch, classify_track, matching_policy


SELECTION_POLICY = 'independent_quality_v1'
SEPARATION = matching_policy()['min_view_separation_us']
LINE_Y = .66  # Normalized bottom-centre crossing in the simulated-camera test.


@dataclass(frozen=True)
class View:
    stamp: int
    match: TrackMatch
    quality: float
    near_line: bool
    disagreement: bool


def view(stamp, match, box, width, height, disagreement=False, *, line_y=None):
    """Rank by native size, clipping, association, and detector stability, never by class."""
    left, top, right, bottom = box
    short = min((right-left)*width, (bottom-top)*height)
    margin = min(left*width, top*height, (1-right)*width, (1-bottom)*height)
    near_line = line_y is not None and abs(bottom-line_y) <= .08
    quality = (min(short/48, 1.) + min(margin/3, 1.) + match.overlap
               + match.confidence + .5*near_line - .5*disagreement)
    return View(stamp, match, quality, near_line, disagreement)


def select_views(samples):
    """Maximize view count first, then quality. Ties keep the earlier view.

    A second, later frame in a band may block the next independent observation.
    Use weighted interval scheduling rather than picking each local maximum.
    Preserve the outer time span for three-view decisions, where the 500 ms
    span guard can still bind after enforcing 200 ms between observations.
    """
    times = [v.stamp for v in samples]
    best = [(0, 0.)]
    previous = []
    for i, sample in enumerate(samples):
        if i and sample.stamp <= times[i-1]:
            raise ValueError('Expected strictly increasing matched timestamps')
        j = bisect_right(times, sample.stamp - SEPARATION, hi=i)
        count, quality = best[j]
        take = count+1, quality+sample.quality
        if take > best[-1]:
            best.append(take)
            previous.append(j)
        else:
            best.append(best[-1])
            previous.append(None)
    selected = []
    i = len(samples)
    while i:
        j = previous[i-1]
        if j is None:
            i -= 1
        else:
            selected.append(samples[i-1])
            i = j
    selected.reverse()
    if len(selected) == 3:
        selected[0], selected[-1] = samples[0], samples[-1]
    return selected


def summarize(views, observed_label):
    """Use the existing vote thresholds and vehicle family vetoes, including unmapped votes."""
    result = classify_track(views)
    veto = uvh26_review_flag(observed_label, result['study_class'])
    if veto:
        result.update(study_class='UNKNOWN', reason=veto)
    scores = [v.confidence for _, v in views if v.study_class == result['study_class']]
    return {key: result[key] for key in ('study_class', 'reason', 'supporting_views',
            'independent_views', 'votes', 'raw_labels', 'support_span_us')} | {
        'score': sum(scores)/len(scores) if scores else None}
