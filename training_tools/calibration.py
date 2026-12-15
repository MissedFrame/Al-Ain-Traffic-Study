"""Session-held-out temperature scaling for pooled local vehicle opinions."""
from __future__ import annotations

import math

from .metrics import (CLASS_ORDER, _number, aggregate_groups, checked_probabilities,
                      fit_validation_threshold, group_metrics)


METHOD = 'pooled_log_probability_temperature_v1'


def partition_calibration(train, validation, sessions, max_error):
    """Reserve entire validation sessions before fitting or choosing a checkpoint."""
    if not sessions and max_error is None:
        return validation, []
    if not sessions or max_error is None:
        raise ValueError('Specify both calibration sessions and maximum accepted error')
    _number(max_error)
    selected = set(sessions)
    if (len(selected) != len(sessions) or '' in selected
            or not selected <= {r['capture_session_id'] for r in validation}):
        raise ValueError('Calibration requires distinct existing validation session IDs')
    tuning, held = [], []
    for row in validation:
        (held if row['capture_session_id'] in selected else tuning).append(row)
    used = {k: set() for k in ('capture_session_id', 'physical_vehicle_group_id', 'media_asset_id')}
    for part in (train, tuning, held):
        if {r['study_class'] for r in part} != set(CLASS_ORDER):
            raise ValueError('Training, checkpoint selection and calibration each need all four classes')
        for key in used:
            values = {r[key] for r in part}
            if used[key] & values:
                raise ValueError(f'Splits overlap on {key}')
            used[key].update(values)
    return tuning, held


def _scaled(log_probs, inverse_temperature):
    offset = max(log_probs)
    weights = [math.exp((x - offset) * inverse_temperature) for x in log_probs]
    total = sum(weights)
    return [w / total for w in weights]


def _logs(probabilities):
    return [math.log(max(p, 1e-12)) for p in probabilities]


def fit_calibration(probabilities, labels, groups, max_error):
    """Minimize NLL on physical groups, then fit an explicit empirical error budget."""
    rows = aggregate_groups(probabilities, labels, groups)
    truth = [row['label_index'] for row in rows]
    if set(truth) != set(range(4)):
        raise ValueError('All four study classes are required to calibrate')
    ids = [row['group_id'] for row in rows]
    logs = [_logs(row['probabilities']) for row in rows]
    # Convex in inverse temperature. Bound extreme fits on sparse samples.
    low, high = .05, 20.
    for _ in range(36):
        mid = (low + high) / 2
        gradient = math.fsum(
            math.fsum(p * v for p, v in zip(_scaled(x, mid), x)) - x[label]
            for x, label in zip(logs, truth))
        if gradient == 0:
            low = high = mid
            break
        if gradient < 0:
            low = mid
        else:
            high = mid
    temperature = 1.0 / ((low + high) / 2)
    calibrated = [_scaled(x, 1.0 / temperature) for x in logs]
    eligible = [i for i, scores in enumerate(calibrated) if scores.count(max(scores)) == 1]
    if not eligible:
        raise ValueError('Every calibration prediction is tied, no usable discrimination')
    policy = fit_validation_threshold([calibrated[i] for i in eligible],
        [truth[i] for i in eligible], [ids[i] for i in eligible], max_accepted_error=max_error)
    metrics = group_metrics(calibrated, truth, ids, policy['threshold'],
                            accept_none=policy['accept_none'], abstain_ties=True)
    return dict(method=METHOD, temperature=temperature, fit_split='validation_held_out_sessions',
                class_order=list(CLASS_ORDER), threshold=policy['threshold'], accept_none=policy['accept_none'],
                empirical_policy=policy, fit_metrics=metrics,
                tied_groups=len(rows) - len(eligible), selected_for_release=False,
                unknown_class_recognition_validated=False, project_acceptance_evaluated=False)


def local_opinion(views, calibration):
    """A provisional second opinion only. Never change the primary estimate."""
    if (calibration['method'] != METHOD or calibration['class_order'] != list(CLASS_ORDER)
            or type(calibration['accept_none']) is not bool):
        raise ValueError('Expected a calibrated four-class review model')
    temperature = _number(calibration['temperature'], low=.05, high=20.)
    threshold = _number(calibration['threshold'])
    if not 1 <= len(views) <= 3:
        raise ValueError('Expected one to three independent views')
    # Match the validation aggregation exactly, including its numeric checks.
    sums = [0.] * 4
    for view in views:
        for index, p in enumerate(checked_probabilities(view)):
            sums[index] += p
    pooled = [p / len(views) for p in sums]
    scores = _scaled(_logs(pooled), 1.0 / temperature)
    best = max(scores)
    accept = not calibration['accept_none'] and best >= threshold and scores.count(best) == 1
    return {'opinion': CLASS_ORDER[scores.index(best)] if accept else 'UNKNOWN',
            'confidence': best, 'views': len(views), 'review_only': True}
