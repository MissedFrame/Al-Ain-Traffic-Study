"""Dependency-free metrics whose independent unit is a physical vehicle group."""
from __future__ import annotations

from collections import Counter
import math
from numbers import Integral, Real

CLASS_ORDER = ('LV', 'MV', 'HV', 'MC')


def _number(value, *, low=0.0, high=1.0):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError('Expected a finite numeric value')
    result = float(value)
    if not math.isfinite(result) or not low <= result <= high:
        raise ValueError('Numeric value is outside its finite bounds')
    return result


def checked_probabilities(probability):
    if len(probability) != 4:
        raise ValueError('Each probability row must have exactly four values')
    values = [_number(value) for value in probability]
    if not math.isclose(sum(values), 1.0, rel_tol=0.0, abs_tol=1e-5):
        raise ValueError('Probabilities must sum to one')
    return values


def aggregate_groups(probabilities, labels, groups):
    """Average views within each group, rejecting conflicting hard labels."""
    if not (len(probabilities) == len(labels) == len(groups)) or not groups:
        raise ValueError('Nonempty probability/label/group arrays must have equal lengths')
    if len(groups) > 100_000:
        raise ValueError('Metric row count exceeds 100,000')
    accumulators = {}
    for probability, label, group in zip(probabilities, labels, groups, strict=True):
        if isinstance(label, bool) or not isinstance(label, Integral) or not 0 <= int(label) < 4:
            raise ValueError('Class index must be an integer in the fixed four-way order')
        if not isinstance(group, str) or not group.strip() or len(group) > 128:
            raise ValueError('Group must be a bounded nonempty identifier')
        values = checked_probabilities(probability)
        if group not in accumulators:
            accumulators[group] = [int(label), [0.0] * 4, 0]
        entry = accumulators[group]
        if entry[0] != int(label):
            raise ValueError('One physical group cannot carry contradictory hard classes')
        for index, value in enumerate(values):
            entry[1][index] += value
        entry[2] += 1
    return [{'group_id': group, 'label_index': entry[0],
             'probabilities': [value / entry[2] for value in entry[1]],
             'views': entry[2]} for group, entry in sorted(accumulators.items())]


def _wilson(successes, total):
    if not total:
        return None
    z = 1.959963984540054
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    delta = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return [max(0.0, centre - delta), min(1.0, centre + delta)]


def group_metrics(probabilities, labels, groups, threshold=0.0, *,
                  majority_class_index=None, accept_none=False, group_metadata=None, abstain_ties=False):
    """Report closed-set and rejection metrics without multiplying view counts.

    Abstained groups remain in recall/F1 denominators. Confidence is a closed-
    set score, not evidence of unknown-class detection or project acceptance.
    """
    threshold = _number(threshold)
    if not isinstance(accept_none, bool):
        raise ValueError('accept_none must be boolean')
    if majority_class_index is not None and (isinstance(majority_class_index, bool)
            or not isinstance(majority_class_index, Integral) or not 0 <= majority_class_index < 4):
        raise ValueError('Majority class index must be in fixed class order')
    rows = aggregate_groups(probabilities, labels, groups)
    all_confusion = [[0] * 4 for _ in range(4)]
    accepted_confusion = [[0] * 4 for _ in range(4)]
    supports = Counter()
    abstained = Counter()
    accepted = correct = closed_correct = 0
    nll = 0.0
    strata = {}
    for row in rows:
        truth = row['label_index']; scores = row['probabilities']
        predicted = max(range(4), key=lambda index: scores[index])
        confidence = scores[predicted]
        supports[truth] += 1
        all_confusion[truth][predicted] += 1
        closed_correct += int(truth == predicted)
        nll -= math.log(max(scores[truth], 1e-12))
        is_accepted = (not accept_none and confidence >= threshold
                       and not (abstain_ties and scores.count(confidence) > 1))
        if is_accepted:
            accepted += 1
            correct += int(truth == predicted)
            accepted_confusion[truth][predicted] += 1
        else:
            abstained[truth] += 1
        if group_metadata is not None:
            metadata = group_metadata.get(row['group_id'], {})
            for field in ('site_id', 'capture_session_id', 'visibility', 'truncation'):
                value = metadata.get(field)
                if isinstance(value, str) and value:
                    bucket = strata.setdefault(field, {}).setdefault(value, {'groups': 0, 'accepted': 0, 'correct_accepted': 0})
                    bucket['groups'] += 1
                    bucket['accepted'] += int(is_accepted)
                    bucket['correct_accepted'] += int(is_accepted and truth == predicted)
    per_class = {}
    for index, label in enumerate(CLASS_ORDER):
        tp = accepted_confusion[index][index]
        predicted_count = sum(row[index] for row in accepted_confusion)
        support = supports[index]
        precision = tp / predicted_count if predicted_count else 0.0
        recall = tp / support if support else 0.0
        per_class[label] = {'support_groups': support, 'accepted_predictions': predicted_count,
            'abstained_groups': abstained[index], 'precision': precision, 'recall': recall,
            'f1': 2 * precision * recall / (precision + recall) if precision + recall else 0.0,
            'precision_wilson_95': _wilson(tp, predicted_count), 'recall_wilson_95': _wilson(tp, support)}
    baseline = None if majority_class_index is None else {
        'class': CLASS_ORDER[majority_class_index], 'source': 'training_group_prior',
        'accuracy': supports[int(majority_class_index)] / len(rows)}
    return {'unit': 'distinct_physical_vehicle_group', 'class_order': list(CLASS_ORDER),
        'input_views': len(groups), 'groups': len(rows), 'accepted_groups': accepted,
        'abstained_groups': len(rows) - accepted, 'confidence_threshold': threshold,
        'accept_none': accept_none, 'comparison': 'confidence_greater_than_or_equal_threshold',
        'coverage': accepted / len(rows), 'coverage_wilson_95': _wilson(accepted, len(rows)),
        'accuracy_on_accepted': correct / accepted if accepted else None,
        'accepted_accuracy_wilson_95': _wilson(correct, accepted),
        'closed_set_accuracy': closed_correct / len(rows), 'group_negative_log_likelihood': nll / len(rows),
        'macro_f1': sum(row['f1'] for row in per_class.values()) / 4,
        'per_class': per_class, 'confusion_matrix': accepted_confusion,
        'closed_set_confusion_matrix': all_confusion,
        'majority_class_baseline': baseline, 'strata': strata,
        'uncertainty_method': 'Wilson_95_binomial_by_group_not_cluster_bootstrap',
        'project_acceptance_evaluated': False, 'unknown_class_recognition_validated': False}


def fit_validation_threshold(probabilities, labels, groups, *, max_accepted_error, min_coverage=0.0):
    """Fit an explicitly requested exploratory rejection rule on validation only.

    No project thresholds are invented. Observed validation error is used, not a
    guarantee of held-out performance or an unknown-object detection measure.
    """
    error_limit = _number(max_accepted_error)
    coverage_limit = _number(min_coverage)
    rows = aggregate_groups(probabilities, labels, groups)
    # Evaluate tied-confidence boundaries once rather than rebuild all metrics
    # for every candidate threshold (which grows quadratically).
    ordered = sorted(((max(row['probabilities']),
        int(max(range(4), key=lambda index: row['probabilities'][index]) == row['label_index']))
        for row in rows), reverse=True)
    accepted = correct = 0
    feasible = []
    cursor = 0
    while cursor < len(ordered):
        threshold = ordered[cursor][0]
        while cursor < len(ordered) and ordered[cursor][0] == threshold:
            accepted += 1
            correct += ordered[cursor][1]
            cursor += 1
        coverage = accepted / len(rows)
        accuracy = correct / accepted
        if coverage >= coverage_limit and 1 - accuracy <= error_limit + 1e-12:
            # Zero accepts the complete set and wins the old tie-break.
            selected_threshold = 0.0 if accepted == len(rows) else threshold
            feasible.append((coverage, accuracy, -selected_threshold))
    if not feasible:
        return {'method': 'validation_observed_error_grid_exploratory', 'threshold': 1.0,
            'accept_none': True, 'criteria_met': False, 'max_accepted_error': error_limit,
            'min_coverage': coverage_limit, 'fit_split': 'validation',
            'project_acceptance_evaluated': False}
    best = max(feasible)
    return {'method': 'validation_observed_error_grid_exploratory',
        'threshold': -best[2] if best[2] else 0.0, 'accept_none': False, 'criteria_met': True,
        'max_accepted_error': error_limit, 'min_coverage': coverage_limit,
        'validation_coverage': best[0], 'validation_accuracy_on_accepted': best[1],
        'fit_split': 'validation', 'project_acceptance_evaluated': False}
