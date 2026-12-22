"""Review-only opinions from existing UVH matches. No frame scoring or track edits."""

from collections import Counter

from .recording_uvh26 import uvh26_review_flag
from .recording_visual_classification import MOTOR_LABELS
from .uvh26_matching import _label_key, classify_track, matching_policy


_SEPARATION = matching_policy()['min_view_separation_us']
MIN_TRUCK_SCORE = .90
MIN_TRUCK_IOU = .75


def independent_views(rows):
    """Keep the first view in each evidence interval, in source time order."""
    selected = []
    previous = -1
    for stamp, match in rows:
        if type(stamp) is not int or stamp <= previous:
            raise ValueError('Expected strictly increasing nonnegative microsecond timestamps')
        previous = stamp
        if not selected or stamp - selected[-1][0] >= _SEPARATION:
            selected.append((stamp, match))
    return selected


def _extend(rows, selected):
    # Replace the last independent vote with a later observation of the
    # same class. Never add a vote, move an earlier one or skip a dissenting
    # independent observation. The production span and agreement checks rerun.
    stamp, match = selected[-1]
    if match.study_class:
        for later, candidate in reversed(rows):
            if later <= stamp:
                break
            if candidate.study_class == match.study_class:
                return [*selected[:-1], (later, candidate)]
    return selected


def _summary(rows, observed_label, extend):
    if observed_label not in MOTOR_LABELS:
        raise ValueError('Expected a stable motor vehicle label')
    selected = independent_views(rows)
    # Validate *all* associations, including ones too close to vote. An
    # adjacent high-confidence competing observation can still veto a truck.
    result = classify_track(rows)
    if extend and result['reason'] == 'insufficient_support_span':
        selected = _extend(rows, selected)
        result = classify_track(selected)
    flag = uvh26_review_flag(observed_label, result['study_class'])
    if flag:
        result.update(study_class='UNKNOWN', reason=flag)
    scores = [m.confidence for _, m in selected if m.study_class == result['study_class']]
    result['score'] = sum(scores) / len(scores) if scores else None
    result['matched_views'] = len(rows)
    return result, selected


def summarize(rows, observed_label, *, extend=False):
    """Apply production voting and family guards. Scores are uncalibrated."""
    return _summary(list(rows), observed_label, extend)[0]


def evaluate(rows, observed_label, baseline, *, consistent_heavy=True, include_stamps=False,
             unanimous_endpoint=False):
    """Review a chronological list of (elapsed_us, TrackMatch) for one track.

    The caller supplies the official decision and confirms heavy-family
    consistency across observations. Each result retains the original votes
    and counts of excluded labels. Optional selected_stamps are source times
    of the views used for this review. The supplied history is never modified.
    """
    rows = list(rows)
    original, selected = _summary(rows, observed_label, False)
    category, reason = baseline['study_class'], baseline['reason']
    method = 'baseline'
    result = original
    audit = dict(baseline_class=category, baseline_reason=reason,
                 original_votes=original['votes'], original_raw_labels=original['raw_labels'],
                 observed_matches=len(rows))
    if (category == 'UNKNOWN' and reason == original['reason'] == 'insufficient_support_span'
            and (not unanimous_endpoint or original['supporting_views'] == original['independent_views'])):
        candidate, extended = _summary(rows, observed_label, True)
        if candidate['study_class'] != 'UNKNOWN':
            audit.update(replaced_us=selected[-1][0], endpoint_us=extended[-1][0])
            result, selected, method = candidate, extended, 'span_extension'
    elif (category == 'UNKNOWN' and reason == original['reason'] == 'conflicting_study_classes'
          and observed_label in ('truck', 'bus') and consistent_heavy is True
          and set(original['votes']) == {'MV', 'HV'}):
        # Check the complete history before filtering, including adjacent
        # detections and observations with weak geometric overlap.
        veto = any(m.study_class not in ('HV', 'MV', None) or
                   (m.study_class != 'HV' and m.confidence >= MIN_TRUCK_SCORE) for _, m in rows)
        audit['competitor_veto'] = veto
        if not veto:
            strong = [(t, m) for t, m in rows if _label_key(m.raw_label) == 'truck'
                      and m.confidence >= MIN_TRUCK_SCORE and m.overlap >= MIN_TRUCK_IOU]
            candidate, trucks = _summary(strong, observed_label, True)
            audit['independent_trucks'] = len(trucks)
            if candidate['study_class'] == 'HV':
                result, selected, method = candidate, trucks, 'truck_consensus'
                audit.update(min_truck_score=min(m.confidence for _, m in trucks),
                             min_truck_iou=min(m.overlap for _, m in trucks))
    if method == 'baseline':
        # Live production already extends eligible endpoints. Preserve the
        # supplied support and score when its evidence window differs.
        if category != 'UNKNOWN' and original['reason'] == 'insufficient_support_span':
            result, selected = _summary(rows, observed_label, True)
        if category != result['study_class'] and category in ('LV', 'MV', 'HV', 'MC'):
            support = [(t, m.confidence) for t, m in selected if m.study_class == category]
            result.update(supporting_views=len(support),
                          support_span_us=support[-1][0] - support[0][0] if support else 0,
                          score=sum(s for _, s in support) / len(support) if support else None)
        result = {**result, **{k: baseline[k] for k in result if k in baseline}}
        if category in ('UNKNOWN', 'PENDING'):
            result['score'] = None
    else:
        # Three witnesses suffice to verify spacing and span. Keep audit
        # size independent of how long the vehicle remained in view.
        support = [(t, m) for t, m in selected if m.study_class == result['study_class']]
        audit['witnesses'] = [
            dict(elapsed_us=t, raw_label=m.raw_label, score=m.confidence, overlap=m.overlap)
            for t, m in (support[0], support[1], support[-1])]
    excluded = Counter(m.raw_label for _, m in rows)
    excluded.subtract(m.raw_label for _, m in selected)
    audit['excluded_raw_labels'] = dict(+excluded)
    output = dict(result, method=method, audit=audit)
    if include_stamps:
        output['selected_stamps'] = [stamp for stamp, _ in selected]
    return output
