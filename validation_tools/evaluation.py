"""Full-snapshot passage accounting over adjudicated matches and actual P4 events.

Input assertions (including eligibility, adjudication and ``data_kind``) are
validated structurally, not independently certified. No matching, inference,
threshold selection, confidence intervals or acceptance decisions occur here.
"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path

from dataset_tools.lifecycle import strict_json_object
from dataset_tools.paths import safe_file
from dataset_tools.validation import file_sha256
from study_classification import CLASS_ORDER
from study_classification.contracts import (
    bounded_slug, canonical_uuid, integer, validate_assessment,
)

MAX_INPUT_BYTES = 2 * 1024 * 1024
MAX_ROWS = 10_000
MAX_STRATUM_VALUES = 64
STRATA = ('lighting', 'visibility', 'distance', 'viewpoint', 'occlusion', 'density')
ABSTENTIONS = ('unknown', 'review_required', 'pending', 'error', 'not_applicable',
               'missed_track', 'missing_assessment')
TOP_KEYS = {'schema_version', 'evaluation_id', 'data_kind', 'dataset_version',
            'taxonomy_version', 'split', 'ground_truth', 'matches', 'assessments'}
OPTIONAL_TOP_KEYS = {'adjudicated_empty_sessions'}
TRUTH_KEYS = {'passage_id', 'study_class', 'site_id', 'capture_session_id',
              'camera_id', 'session_id', 'classifier_input_eligible', 'strata'}
MATCH_KEYS = {'passage_id', 'camera_id', 'session_id', 'source_track_id', 'adjudicated'}
EMPTY_SESSION_KEYS = {'site_id', 'capture_session_id', 'camera_id', 'session_id', 'adjudicated'}


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'),
                          ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
        raise ValueError('Expected finite, bounded JSON-compatible metadata') from exc


def _fields(value, expected, name):
    if type(value) is not dict or set(value) != expected:
        raise ValueError(f'{name} fields do not match the version 1 contract')


def _track(value):
    return (canonical_uuid(value['camera_id']), canonical_uuid(value['session_id']),
            integer(value['source_track_id'], minimum=1))


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _metrics(rows, extra_classes=()):
    """Rows are (truth, outcome); an outcome is a class or explicit abstention."""
    matrix = [[0] * 4 for _ in range(4)]
    support = Counter()
    predicted = Counter(extra_classes)
    abstained = Counter()
    unscorable_predictions = Counter()
    truth_accepted = Counter()
    class_abstentions = {label: Counter() for label in (*CLASS_ORDER, 'UNRESOLVED')}
    outcome_order = (*CLASS_ORDER, *ABSTENTIONS)
    expanded = [[0] * len(outcome_order) for _ in range(5)]
    accepted = accepted_scorable = correct = unresolved = 0
    for truth, outcome in rows:
        is_class = outcome in CLASS_ORDER
        expanded[(*CLASS_ORDER, 'UNRESOLVED').index(truth)][outcome_order.index(outcome)] += 1
        accepted += int(is_class)
        if not is_class:
            abstained[outcome] += 1
            class_abstentions[truth][outcome] += 1
        if truth == 'UNRESOLVED':
            unresolved += 1
            if is_class:
                unscorable_predictions[outcome] += 1
            continue
        support[truth] += 1
        if is_class:
            accepted_scorable += 1
            truth_accepted[truth] += 1
            predicted[outcome] += 1
            matrix[CLASS_ORDER.index(truth)][CLASS_ORDER.index(outcome)] += 1
            correct += int(truth == outcome)
    per_class = {}
    f1s = []
    for index, label in enumerate(CLASS_ORDER):
        tp = matrix[index][index]
        denominator = support[label] + predicted[label]
        f1 = _ratio(2 * tp, denominator)
        if f1 is not None:
            f1s.append(f1)
        per_class[label] = {
            'support': support[label], 'accepted_predictions': predicted[label],
            'true_positives': tp, 'false_positives': predicted[label] - tp,
            'false_negatives': support[label] - tp,
            'precision': _ratio(tp, predicted[label]), 'recall': _ratio(tp, support[label]),
            'f1': f1,
            'accepted_truth_passages': truth_accepted[label],
            'coverage': _ratio(truth_accepted[label], support[label]),
            'abstention_counts': {name: class_abstentions[label][name] for name in ABSTENTIONS},
            'unscorable_predictions': unscorable_predictions[label],
        }
    return {
        'denominator_passages': len(rows), 'scorable_passages': sum(support.values()),
        'unscorable_passages': unresolved, 'accepted_passages': accepted,
        'accepted_scorable_passages': accepted_scorable, 'correct_accepted': correct,
        'coverage': _ratio(accepted, len(rows)),
        'accuracy_on_accepted': _ratio(correct, accepted_scorable),
        'per_class': per_class, 'macro_f1': sum(f1s) / 4 if len(f1s) == 4 else None,
        'observed_classes_macro_f1': _ratio(sum(f1s), len(f1s)),
        'macro_f1_classes': [label for label in CLASS_ORDER if per_class[label]['f1'] is not None],
        'confusion_matrix': matrix,
        'confusion_with_abstentions': expanded,
        'confusion_true_order': [*CLASS_ORDER, 'UNRESOLVED'],
        'confusion_outcome_order': list(outcome_order),
        'abstention_counts': {name: abstained[name] for name in ABSTENTIONS},
        'unmatched_classified_predictions': len(extra_classes),
        'scoring_scope': 'resolved_truth_only_plus_scoped_unmatched_classified_predictions',
    }


def evaluate_document(document: dict) -> dict:
    """Validate an entire bounded snapshot, then return deterministic metrics.

    Invalid/conflicting records fail the whole evaluation; none are silently
    dropped. Exact event duplicates are accounted for before selecting the
    maximum assessment_revision per exact P4 track key.
    """
    if (type(document) is not dict or not TOP_KEYS.issubset(document)
            or set(document) - TOP_KEYS - OPTIONAL_TOP_KEYS):
        raise ValueError('Evaluation fields do not match the version 1 contract')
    if len(_canonical(document)) > MAX_INPUT_BYTES:
        raise ValueError('Evaluation exceeds the 2 MiB bound')
    if type(document['schema_version']) is not int or document['schema_version'] != 1:
        raise ValueError('Unsupported evaluation schema_version')
    for name in ('evaluation_id', 'dataset_version', 'taxonomy_version'):
        bounded_slug(document[name])
    if document['data_kind'] not in ('synthetic', 'real') or document['split'] not in ('validation', 'test'):
        raise ValueError('Invalid data_kind or split')
    empty_sessions = document.get('adjudicated_empty_sessions', [])
    for name, records in [(name, document[name]) for name in ('ground_truth', 'matches', 'assessments')] + [
            ('adjudicated_empty_sessions', empty_sessions)]:
        if type(records) is not list or len(records) > MAX_ROWS:
            raise ValueError(f'{name} must be an array of at most {MAX_ROWS} records')
    if not document['ground_truth'] and not empty_sessions:
        raise ValueError('Zero-passage evaluation requires explicit adjudicated_empty_sessions inventory')

    truth_by_id, session_metadata = {}, {}
    stratum_values = {field: set() for field in ('site_id', 'capture_session_id', *STRATA)}
    for truth in document['ground_truth']:
        _fields(truth, TRUTH_KEYS, 'Ground truth')
        for name in ('passage_id', 'site_id', 'capture_session_id'):
            bounded_slug(truth[name])
        if truth['study_class'] not in (*CLASS_ORDER, 'UNRESOLVED'):
            raise ValueError('Ground truth study_class must be known or UNRESOLVED')
        if type(truth['classifier_input_eligible']) is not bool:
            raise ValueError('Eligibility must be an explicit boolean input-policy assertion')
        if type(truth['strata']) is not dict or set(truth['strata']) - set(STRATA):
            raise ValueError('Unknown or malformed ground-truth strata')
        for value in truth['strata'].values():
            bounded_slug(value, maximum=64)
        for field, values in stratum_values.items():
            values.add(truth[field] if field in ('site_id', 'capture_session_id')
                       else truth['strata'].get(field, 'unspecified'))
            if len(values) > MAX_STRATUM_VALUES:
                raise ValueError(f'{field} exceeds the {MAX_STRATUM_VALUES}-value stratum bound')
        session = (canonical_uuid(truth['camera_id']), canonical_uuid(truth['session_id']))
        metadata = (truth['site_id'], truth['capture_session_id'])
        if session in session_metadata and session_metadata[session] != metadata:
            raise ValueError('One camera/session cannot carry conflicting site/capture metadata')
        session_metadata[session] = metadata
        if truth['passage_id'] in truth_by_id:
            raise ValueError('Duplicate physical passage_id')
        truth_by_id[truth['passage_id']] = truth

    empty_session_keys = set()
    for declared in empty_sessions:
        _fields(declared, EMPTY_SESSION_KEYS, 'Adjudicated empty session')
        if declared['adjudicated'] is not True:
            raise ValueError('Every empty session must explicitly assert adjudicated:true')
        for name in ('site_id', 'capture_session_id'):
            bounded_slug(declared[name])
            stratum_values[name].add(declared[name])
            if len(stratum_values[name]) > MAX_STRATUM_VALUES:
                raise ValueError(f'{name} exceeds the {MAX_STRATUM_VALUES}-value stratum bound')
        session = (canonical_uuid(declared['camera_id']), canonical_uuid(declared['session_id']))
        if session in session_metadata:
            raise ValueError('Empty session scope duplicates or overlaps another declared inventory session')
        session_metadata[session] = (declared['site_id'], declared['capture_session_id'])
        empty_session_keys.add(session)

    matches, matched_tracks = {}, set()
    for match in document['matches']:
        _fields(match, MATCH_KEYS, 'Match')
        bounded_slug(match['passage_id'])
        key = _track(match)
        if match['adjudicated'] is not True:
            raise ValueError('Every match must explicitly assert adjudicated:true')
        truth = truth_by_id.get(match['passage_id'])
        if truth is None or key[:2] != (truth['camera_id'], truth['session_id']):
            raise ValueError('Match references missing truth or another camera/session')
        if match['passage_id'] in matches or key in matched_tracks:
            raise ValueError('Matches must be one-to-one; duplicate or ambiguous map')
        matches[match['passage_id']] = key
        matched_tracks.add(key)

    event_payloads, producer_revisions, contexts, latest = {}, {}, {}, {}
    duplicates = 0
    taxonomy_hash = None
    for raw in document['assessments']:
        try:
            event = validate_assessment(raw)
        except (TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise ValueError('Malformed P4 assessment') from exc
        if event['taxonomy_version'] != document['taxonomy_version']:
            raise ValueError('Assessment taxonomy differs from evaluation taxonomy')
        key = _track(event)
        session = key[:2]
        if session not in session_metadata:
            raise ValueError('Assessment camera/session is outside the truth inventory scope')
        context = {name: event[name] for name in (
            'bundle_id', 'classifier_model_version', 'taxonomy_version', 'preprocessing_sha256', 'provenance')}
        if session in contexts and contexts[session] != context:
            raise ValueError('Mixed immutable bundle/model/taxonomy/provenance in one session')
        contexts[session] = context
        observed_hash = event['provenance']['taxonomy_sha256']
        if taxonomy_hash is not None and taxonomy_hash != observed_hash:
            raise ValueError('One taxonomy_version cannot carry conflicting taxonomy hashes')
        taxonomy_hash = observed_hash
        payload = _canonical(event)
        event_id = event['event_id']
        if event_id in event_payloads:
            if event_payloads[event_id] != payload:
                raise ValueError('Assessment event_id has changed payload')
            duplicates += 1
            continue
        revision = event['assessment_revision']
        revision_key = (*session, revision)
        if revision_key in producer_revisions:
            raise ValueError('Session-wide assessment producer revision conflict')
        producer_revisions[revision_key] = event_id
        event_payloads[event_id] = payload
        if key not in latest or revision > latest[key]['assessment_revision']:
            latest[key] = event

    rows, conditional_rows, results = [], [], {}
    for passage_id, truth in truth_by_id.items():
        key = matches.get(passage_id)
        event = latest.get(key)
        outcome = ('missed_track' if key is None else 'missing_assessment' if event is None
                   else event['study_class'] if event['assessment_status'] == 'classified'
                   else event['assessment_status'])
        row = (truth['study_class'], outcome)
        rows.append(row)
        results[passage_id] = row
        if truth['classifier_input_eligible'] and key is not None:
            conditional_rows.append(row)
    extra_events = [latest[key] for key in sorted(set(latest) - matched_tracks)]
    extra_classes = [event['study_class'] for event in extra_events if event['assessment_status'] == 'classified']

    strata = {}
    for field in ('site_id', 'capture_session_id', *STRATA):
        buckets = {}
        if field in ('site_id', 'capture_session_id'):
            for metadata in session_metadata.values():
                buckets.setdefault(metadata[0 if field == 'site_id' else 1], [[], []])
        for passage_id, truth in truth_by_id.items():
            value = truth[field] if field in ('site_id', 'capture_session_id') else truth['strata'].get(field, 'unspecified')
            bucket = buckets.setdefault(value, [[], []])
            bucket[0].append(results[passage_id])
            if truth['classifier_input_eligible'] and passage_id in matches:
                bucket[1].append(results[passage_id])
        # Extra tracks can be attributed to their asserted site/session, never
        # to appearance strata that have no reviewed truth annotation.
        scoped_extras = {}
        if field in ('site_id', 'capture_session_id'):
            for event in extra_events:
                if event['assessment_status'] == 'classified':
                    value = session_metadata[(event['camera_id'], event['session_id'])][0 if field == 'site_id' else 1]
                    scoped_extras.setdefault(value, []).append(event['study_class'])
        strata[field] = {value: {'end_to_end': _metrics(bucket[0], scoped_extras.get(value, [])),
                                'classifier_conditional': _metrics(bucket[1])}
                         for value, bucket in sorted(buckets.items())}
    unresolved = [truth for truth in truth_by_id.values() if truth['study_class'] == 'UNRESOLVED']
    return {
        'schema_version': 1, 'report_type': 'offline_passage_evaluation',
        **{name: document[name] for name in ('evaluation_id', 'data_kind', 'dataset_version', 'taxonomy_version', 'split')},
        'data_kind_verified': False, 'mode': 'full_snapshot', 'class_order': list(CLASS_ORDER),
        'input_accounting': {
            'ground_truth_passages': len(rows), 'matched_passages': len(matches),
            'adjudicated_empty_sessions': len(empty_session_keys),
            'missed_passages': len(rows) - len(matches),
            'eligible_matched_passages': len(conditional_rows),
            'eligible_unmatched_passages': sum(truth['classifier_input_eligible'] and passage_id not in matches
                                              for passage_id, truth in truth_by_id.items()),
            'matched_tracks_without_assessment': len(matched_tracks - set(latest)),
            'unmatched_assessment_tracks': len(extra_events),
            'unmatched_classified_tracks': len(extra_classes),
            'unmatched_assessment_status_counts': dict(sorted(Counter(event['assessment_status'] for event in extra_events).items())),
        },
        'revision_accounting': {
            'input_assessments': len(document['assessments']), 'exact_duplicate_events': duplicates,
            'unique_events': len(event_payloads), 'latest_track_assessments': len(latest),
            'superseded_events': len(event_payloads) - len(latest),
            'selection': 'maximum_session_wide_assessment_revision_per_exact_track_key_gaps_allowed',
        },
        'end_to_end': _metrics(rows, extra_classes),
        'classifier_conditional': _metrics(conditional_rows), 'strata': strata,
        'evaluation_scope': [dict(camera_id=key[0], session_id=key[1],
                                  site_id=session_metadata[key][0], capture_session_id=session_metadata[key][1],
                                  inventory_kind='adjudicated_empty_session' if key in empty_session_keys else 'passage_inventory')
                             for key in sorted(session_metadata)],
        'denominator_definitions': {
            'end_to_end': 'all asserted ground-truth physical passages, including unmatched, ineligible and unresolved truth',
            'classifier_conditional': 'asserted classifier_input_eligible=true AND an adjudicated matched exact track, including missing assessments',
            'precision': 'resolved matched accepted predictions plus unmatched classified tracks; unresolved matched predictions are explicitly unscored',
            'accuracy_on_accepted': 'correct resolved accepted passages divided by resolved accepted passages; extra tracks affect precision separately',
            'adjudicated_empty_sessions': 'explicitly asserted zero-passage camera/session scopes add no ground-truth or eligible passage denominator',
        },
        'unresolved_truth': {'passages': len(unresolved),
                             'handling': 'unscored_class_metrics_preserved_in_coverage_and_strata',
                             'release_blocked': bool(unresolved)},
        'provenance_contexts': [dict(camera_id=key[0], session_id=key[1], **contexts[key]) for key in sorted(contexts)],
        'uncertainty_method': 'uncertainty_not_computed',
        'limitations': [
            'Input adjudication, data_kind, eligibility and inventory completeness are local assertions, not certified evidence.',
            'Empty-session declarations assert zero ground-truth passages in the supplied scope; this tool does not authenticate that adjudication or infer it from predictions.',
            'Class metrics exclude unresolved truth and its matched predictions; inspect unscorable counts before interpretation.',
            'Undefined ratios are null; four-class macro-F1 is null if any class has neither support nor scorable predictions. Observed-classes macro-F1 is not comparable with four-class macro-F1.',
            'Conditional cohort is explicitly eligible matched passages, including those without assessments; unmatched predictions have no eligible assertion.',
            'Appearance strata exclude extra predictions lacking reviewed appearance metadata; site/session metrics include scoped extras.',
            'No cluster confidence intervals, calibration, tracking/counting validation, split-lock verification or full P6 release gates are computed.',
        ],
        'project_acceptance_evaluated': False, 'release_approved': False, 'activated': False,
    }


def evaluate_file(path: Path) -> dict:
    """Read one safe, bounded strict JSON file and hash-check ordinary mutation."""
    path = Path(path)
    checked = safe_file(path.parent, path.name)
    if checked.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError('Evaluation exceeds the 2 MiB bound')
    before = file_sha256(checked)
    try:
        document = strict_json_object(checked)
    except RecursionError as exc:
        raise ValueError('Evaluation JSON nesting exceeds the parser bound') from exc
    report = evaluate_document(document)
    if safe_file(path.parent, path.name) != checked or file_sha256(checked) != before:
        raise ValueError('Evaluation input changed while being evaluated')
    return {**report, 'input_sha256': before}
