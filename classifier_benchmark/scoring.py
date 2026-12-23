"""Score stored prediction runs against one human label sheet, one decision per track.

The track is the independent unit: views only ever reach the score through a
voting policy. Every rate is reported with its counts and a Wilson 95% interval,
and a rate over fewer than MINIMUM_COUNT_TO_JUDGE tracks is marked too few to judge.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
from math import comb, sqrt
import os
from pathlib import Path
from statistics import NormalDist
from typing import Any

from dataset_tools.capture_classes import load_capture_taxonomy, reporting_code
from dataset_tools.validation import file_sha256

from . import contract
from .class_maps import CAPTURE_LEVEL, ClassMap, class_map_from_argument, level_codes, resolve_candidates
from .voting import ABSTAINED, CLASSES, NOT_A_VEHICLE, POLICIES, PRODUCT_POLICY_IDS, Box, Decision, ViewPrediction

SCHEMA_VERSION = 1
SCORES_DIRECTORY = 'scores'
UNDECIDED = 'undecided'
# Below ten tracks even a perfect result has a 95% interval about 30 percentage points wide.
MINIMUM_COUNT_TO_JUDGE = 10
MOST_FREQUENT_LIMIT = 10
# A file name may hold 255 bytes; many long run names are replaced by a digest of them.
MAXIMUM_REPORT_STEM_LENGTH = 200
_WILSON_Z = NormalDist().inv_cdf(0.975)
_OUTCOME_NAMES = {NOT_A_VEHICLE: 'not a vehicle', UNDECIDED: 'undecided'}


@dataclass(frozen=True)
class RunSpecification:
    predictions: dict[str, Any]
    class_map: ClassMap
    policy: str

    @property
    def name(self) -> str:
        return f"{self.predictions['run_id']}.{self.policy}"


def wilson_interval(successes: int, trials: int) -> tuple[float, float] | None:
    if trials == 0:
        return None
    share = successes / trials
    spread = _WILSON_Z * _WILSON_Z / trials
    centre = (share + spread / 2) / (1 + spread)
    half_width = _WILSON_Z * sqrt(share * (1 - share) / trials + spread / (4 * trials)) / (1 + spread)
    # The bounds are exact at the ends, where rounding would otherwise leave 1e-17 instead of zero.
    return (0.0 if successes == 0 else centre - half_width), (1.0 if successes == trials else centre + half_width)


def rate(count: int, of: int) -> dict[str, Any]:
    interval = wilson_interval(count, of)
    return {'count': count, 'of': of, 'rate': count / of if of else None,
            'interval_95': list(interval) if interval else None, 'too_few_to_judge': of < MINIMUM_COUNT_TO_JUDGE}


def mcnemar_exact(first_only: int, second_only: int) -> float:
    """Two-sided exact probability that discordant tracks split this unevenly by chance."""
    discordant = first_only + second_only
    if discordant == 0:
        return 1.0
    tail = sum(comb(discordant, count) for count in range(min(first_only, second_only) + 1)) / 2 ** discordant
    return min(1.0, 2 * tail)


def _picture_box(box: Any, source: dict[str, Any]) -> Box | None:
    """Scale a [left, top, right, bottom] pixel box to the 0..1 picture coordinates the product matches in."""
    if not isinstance(box, list) or len(box) != 4:
        return None
    left, top, right, bottom = box
    return (min(1.0, max(0.0, left / source['width'])), min(1.0, max(0.0, top / source['height'])),
            min(1.0, max(0.0, right / source['width'])), min(1.0, max(0.0, bottom / source['height'])))


def view_predictions(manifest: dict[str, Any], track: dict[str, Any], entries: Sequence[dict[str, Any]]) -> list[ViewPrediction]:
    """Join one track's stored predictions to their views; a run without boxes or overlap leaves those fields empty."""
    source = manifest['source']
    views = {view['view_id']: view for view in track['views']}
    return [
        ViewPrediction(
            view_id=entry['view_id'], elapsed_us=round(views[entry['view_id']]['frame_index'] * 1_000_000 / source['frame_rate']),
            label=entry['label'], score=entry['score'], scores=entry.get('scores'),
            track_box=_picture_box(views[entry['view_id']]['box'], source), detection_box=_picture_box(entry.get('box'), source),
            overlap=entry.get('overlap'), rider_containment=entry.get('rider_containment'))
        for entry in entries]


def decide_tracks(manifest: dict[str, Any], run: RunSpecification, taxonomy: dict[str, Any]) -> dict[str, Decision]:
    """Return one decision for every track in the manifest; a track without predictions reaches the policy empty."""
    if run.policy not in POLICIES:
        raise ValueError(f'Unknown policy {run.policy!r}; choose from {", ".join(POLICIES)}')
    run.class_map.require_label_space(run.predictions['label_space'])
    decisions = {}
    for track in manifest['tracks']:
        track_id = track['track_id']
        views = view_predictions(manifest, track, run.predictions['tracks'].get(track_id, []))
        try:
            decisions[track_id] = POLICIES[run.policy](views=views, class_map=run.class_map, taxonomy=taxonomy,
                                                       observed_label=track.get('observed_label'))
        except ValueError as error:
            raise ValueError(f'{track_id}: {error}') from error
    return decisions


def outcome_at_level(decision: Decision, taxonomy: dict[str, Any], level: str) -> str:
    """Return the code the decision settles on at this level, NOT_A_VEHICLE, or UNDECIDED."""
    if decision.outcome == NOT_A_VEHICLE:
        return NOT_A_VEHICLE
    if decision.outcome == ABSTAINED:
        return UNDECIDED
    return resolve_candidates(taxonomy, level=level, candidates=decision.candidates) or UNDECIDED


def scoring_levels(taxonomy: dict[str, Any]) -> list[str]:
    return [CAPTURE_LEVEL, *taxonomy['reporting_schemes']]


def decision_summary(decisions: Mapping[str, Decision], run: RunSpecification, taxonomy: dict[str, Any]) -> dict[str, Any]:
    """Describe what the policy decided over every track, without reference to any human label."""
    total = len(decisions)
    outcomes = Counter(decision.outcome for decision in decisions.values())
    levels = {}
    for level in scoring_levels(taxonomy):
        at_level = Counter(outcome_at_level(decision, taxonomy, level) for decision in decisions.values())
        levels[level] = {
            'answered_with_a_class': rate(total - at_level[UNDECIDED] - at_level[NOT_A_VEHICLE], total),
            'not_a_vehicle': rate(at_level[NOT_A_VEHICLE], total),
            'undecided': rate(at_level[UNDECIDED], total),
            'undecided_only_for_an_open_question': sum(
                1 for decision in decisions.values() if decision.outcome == CLASSES and level != CAPTURE_LEVEL
                and all(reporting_code(taxonomy, scheme=level, capture_class=candidate) is None for candidate in decision.candidates)),
            'codes': {code: at_level[code] for code in level_codes(taxonomy, level) if at_level[code]},
        }
    return {
        'tracks': total,
        'tracks_without_predictions': sum(1 for track_id in decisions if not run.predictions['tracks'].get(track_id)),
        'outcomes': {outcome: outcomes[outcome] for outcome in (CLASSES, NOT_A_VEHICLE, ABSTAINED)},
        'reasons': dict(Counter(f'{decision.outcome}: {decision.reason}' for decision in decisions.values()).most_common()),
        'candidate_sets': dict(Counter(' | '.join(sorted(decision.candidates)) for decision in decisions.values()
                                       if decision.outcome == CLASSES).most_common()),
        'levels': levels,
    }


def partition_labels(manifest: dict[str, Any], labels: Mapping[str, Mapping[str, str]], taxonomy: dict[str, Any],
                     level: str) -> dict[str, Any]:
    """Sort every manifest track into scored, tracker error, or one of the excluded groups."""
    human_codes: dict[str, str] = {}
    tracker_errors: list[str] = []
    unlabelled = 0
    unresolved: Counter[str] = Counter()
    blocked: dict[str, Counter[str]] = {}
    for track_id in contract.track_views(manifest):
        row = labels.get(track_id)
        if row is None:
            unlabelled += 1
        elif row['status'] == 'not_applicable':
            tracker_errors.append(track_id)
        elif row['status'] == 'unresolved':
            unresolved[row['ambiguity_reason']] += 1
        else:
            code = resolve_candidates(taxonomy, level=level, candidates=[row['capture_class']])
            if code is None:
                question = taxonomy['reporting_schemes'][level]['pending'][row['capture_class']]
                blocked.setdefault(question, Counter())[row['capture_class']] += 1
            else:
                human_codes[track_id] = code
    questions = {item['id']: item['question'] for item in taxonomy['open_questions']}
    return {
        'human_codes': human_codes,
        'tracker_errors': tracker_errors,
        'accounting': {
            'manifest_tracks': len(manifest['tracks']),
            'unlabelled': unlabelled,
            'unresolved': {'tracks': sum(unresolved.values()), 'by_ambiguity_reason': dict(unresolved.most_common())},
            'not_applicable': len(tracker_errors),
            'blocked_by_open_question': {
                question: {'question': questions[question], 'tracks': sum(classes.values()),
                           'capture_classes': dict(classes.most_common())}
                for question, classes in sorted(blocked.items())},
            'scored': len(human_codes),
        },
    }


def _outcome_columns(codes: Mapping[str, str]) -> list[str]:
    return [*codes, NOT_A_VEHICLE, UNDECIDED]


def _describe(code: str, codes: Mapping[str, str]) -> str:
    return f'{code} ({codes[code]})' if code in codes else _OUTCOME_NAMES[code]


def score_run(decisions: Mapping[str, Decision], partition: dict[str, Any], taxonomy: dict[str, Any], level: str) -> dict[str, Any]:
    codes = level_codes(taxonomy, level)
    human_codes = partition['human_codes']
    outcomes = {track_id: outcome_at_level(decisions[track_id], taxonomy, level) for track_id in human_codes}
    confusion = {code: dict.fromkeys(_outcome_columns(codes), 0) for code in codes}
    for track_id, human_code in human_codes.items():
        confusion[human_code][outcomes[track_id]] += 1
    scored = len(human_codes)
    answered = sum(1 for outcome in outcomes.values() if outcome != UNDECIDED)
    correct = sum(1 for track_id, human_code in human_codes.items() if outcomes[track_id] == human_code)

    per_class = {}
    for code, name in codes.items():
        human_tracks = sum(confusion[code].values())
        called = sum(confusion[human_code][code] for human_code in codes)
        agreed = confusion[code][code]
        per_class[code] = {
            'name': name, 'human_tracks': human_tracks, 'called': called, 'correct': agreed,
            'precision': rate(agreed, called), 'recall': rate(agreed, human_tracks),
            'f1': 2 * agreed / (called + human_tracks) if called + human_tracks else None,
            'f1_too_few_to_judge': min(called, human_tracks) < MINIMUM_COUNT_TO_JUDGE,
        }

    mistakes = sorted(((count, human_code, outcome) for human_code, row in confusion.items() for outcome, count in row.items()
                       if count and outcome not in (human_code, UNDECIDED)), key=lambda mistake: -mistake[0])
    undecided = sorted(((row[UNDECIDED], human_code) for human_code, row in confusion.items() if row[UNDECIDED]),
                       key=lambda entry: -entry[0])
    tracker_error_outcomes = Counter(outcome_at_level(decisions[track_id], taxonomy, level) for track_id in partition['tracker_errors'])
    return {
        'tracks_scored': scored,
        'coverage': rate(answered, scored),
        'accuracy_over_answered': rate(correct, answered),
        'accuracy_over_all_scored': rate(correct, scored),
        'per_class': per_class,
        'confusion_matrix': {'columns': _outcome_columns(codes), 'rows': confusion},
        'most_frequent_confusions': [
            {'human': human_code, 'classifier': outcome, 'tracks': count, 'of_human_tracks': per_class[human_code]['human_tracks'],
             'in_words': f'{count} of {per_class[human_code]["human_tracks"]} tracks a human labelled {_describe(human_code, codes)} '
                         f'were called {_describe(outcome, codes)}.'}
            for count, human_code, outcome in mistakes[:MOST_FREQUENT_LIMIT]],
        'most_frequent_undecided': [
            {'human': human_code, 'tracks': count, 'of_human_tracks': per_class[human_code]['human_tracks'],
             'in_words': f'{count} of {per_class[human_code]["human_tracks"]} tracks a human labelled {_describe(human_code, codes)} '
                         'were left undecided.'}
            for count, human_code in undecided[:MOST_FREQUENT_LIMIT]],
        'tracker_errors': {
            'tracks': len(partition['tracker_errors']),
            'called_a_vehicle_class': {code: tracker_error_outcomes[code] for code in codes if tracker_error_outcomes[code]},
            'not_a_vehicle': tracker_error_outcomes[NOT_A_VEHICLE],
            'undecided': tracker_error_outcomes[UNDECIDED],
        },
        'track_outcomes': {track_id: {'human': human_code, 'classifier': outcomes[track_id]} for track_id, human_code in human_codes.items()},
    }


def _right_tracks(score: dict[str, Any]) -> set[str]:
    return {track_id for track_id, outcome in score['track_outcomes'].items() if outcome['classifier'] == outcome['human']}


def paired_comparison(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """Compare two runs on the same scored tracks; an undecided track counts as not right."""
    first_right, second_right = _right_tracks(first), _right_tracks(second)
    first_only, second_only = len(first_right - second_right), len(second_right - first_right)
    both_right = len(first_right & second_right)
    return {
        'both_right': both_right, 'first_right_second_not': first_only, 'second_right_first_not': second_only,
        'neither_right': first['tracks_scored'] - both_right - first_only - second_only,
        'mcnemar_exact_p_value': mcnemar_exact(first_only, second_only),
        'too_few_to_judge': first_only + second_only < MINIMUM_COUNT_TO_JUDGE,
    }


def build_report(*, manifest: dict[str, Any], runs: Sequence[RunSpecification], level: str, taxonomy: dict[str, Any],
                 labels_path: Path | None = None) -> dict[str, Any]:
    codes = level_codes(taxonomy, level)
    report: dict[str, Any] = {
        'schema_version': SCHEMA_VERSION, 'dataset_id': manifest['dataset_id'], 'capture_taxonomy': taxonomy['version'],
        'level': level, 'level_codes': codes, 'minimum_count_to_judge': MINIMUM_COUNT_TO_JUDGE,
        'labels': None, 'track_accounting': None, 'runs': [], 'paired_comparison': None,
    }
    partition = None
    if labels_path is not None:
        partition = partition_labels(manifest, contract.load_labels(labels_path, manifest, taxonomy), taxonomy, level)
        report['labels'] = {'file': Path(labels_path).name, 'sha256': file_sha256(labels_path)}
        report['track_accounting'] = partition['accounting']
    for run in runs:
        decisions = decide_tracks(manifest, run, taxonomy)
        entry = {'name': run.name, 'run_id': run.predictions['run_id'], 'policy': run.policy,
                 'product_policy_id': PRODUCT_POLICY_IDS.get(run.policy),
                 'class_map': run.class_map.detector, 'model': run.predictions['model'],
                 'decisions': decision_summary(decisions, run, taxonomy), 'score': None}
        if partition is not None:
            entry['score'] = score_run(decisions, partition, taxonomy, level)
        report['runs'].append(entry)
    if partition is not None and len(runs) == 2:
        report['paired_comparison'] = {
            'first': runs[0].name, 'second': runs[1].name,
            **paired_comparison(report['runs'][0]['score'], report['runs'][1]['score'])}
    return report


def _percentage(value: float) -> str:
    return f'{100 * value:.1f}%'


def _rate_text(entry: dict[str, Any]) -> str:
    """Never show a rate without its counts, and withhold the rate when the count is too small to carry one."""
    counts = f'{entry["count"]} of {entry["of"]}'
    if entry['of'] == 0:
        return f'{counts} (none to judge)'
    if entry['too_few_to_judge']:
        return f'{counts} (too few to judge)'
    low, high = entry['interval_95']
    return f'{counts} ({_percentage(entry["rate"])}, 95% interval {_percentage(low)} to {_percentage(high)})'


def _table(rows: Sequence[Sequence[Any]]) -> list[str]:
    cells = [[str(cell) for cell in row] for row in rows]
    widths = [max(len(row[column]) for row in cells) for column in range(len(cells[0]))]
    return ['  ' + '  '.join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in cells]


def _accounting_lines(report: dict[str, Any]) -> list[str]:
    accounting = report['track_accounting']
    unresolved = accounting['unresolved']
    reasons = ', '.join(f'{reason} {count}' for reason, count in unresolved['by_ambiguity_reason'].items())
    blocked = accounting['blocked_by_open_question']
    lines = ['Which tracks were scored', *_table([
        ['Tracks in the dataset', accounting['manifest_tracks']],
        ['Not yet labelled by a human (excluded)', accounting['unlabelled']],
        ['Human could not decide the class (excluded)', f'{unresolved["tracks"]}' + (f'  ({reasons})' if reasons else '')],
        ['Tracker errors, human "not applicable" (reported separately)', accounting['not_applicable']],
        ['Blocked by an open question with the authority (excluded)', sum(entry['tracks'] for entry in blocked.values())],
        ['Scored', accounting['scored']],
    ])]
    for question, entry in blocked.items():
        classes = ', '.join(f'{capture_class} {count}' for capture_class, count in entry['capture_classes'].items())
        lines.append(f'  Open question "{question}" blocks {entry["tracks"]} track(s) ({classes}): {entry["question"]}')
    return lines


def _decision_lines(decisions: dict[str, Any]) -> list[str]:
    lines = [f'Decisions over all {decisions["tracks"]} tracks in the dataset (no human label involved)',
             f'  Tracks with no prediction at all: {decisions["tracks_without_predictions"]}',
             '  Share of tracks that get an answer at each level:']
    lines += ['  ' + line for line in _table(
        [['Level', 'Answered with a class', 'Called not a vehicle', 'Undecided', 'Undecided only for an open question'],
         *[[level, _rate_text(entry['answered_with_a_class']), entry['not_a_vehicle']['count'], _rate_text(entry['undecided']),
            entry['undecided_only_for_an_open_question']] for level, entry in decisions['levels'].items()]])]
    lines.append('  Tracks per answer at each level:')
    lines += [f'    {level}: ' + (', '.join(f'{code} {count}' for code, count in entry['codes'].items()) or 'none')
              for level, entry in decisions['levels'].items()]
    lines.append('  Why each track was decided or not:')
    lines += ['  ' + line for line in _table([[count, reason] for reason, count in decisions['reasons'].items()])]
    if decisions['candidate_sets']:
        lines.append('  Capture classes the decided tracks were narrowed to:')
        lines += ['  ' + line for line in _table([[count, candidates] for candidates, count in decisions['candidate_sets'].items()])]
    return lines


def _score_lines(score: dict[str, Any]) -> list[str]:
    lines = [
        f'  Answered:                 {_rate_text(score["coverage"])}',
        f'  Correct, of answered:     {_rate_text(score["accuracy_over_answered"])}',
        f'  Correct, of all scored:   {_rate_text(score["accuracy_over_all_scored"])}',
        '',
        '  Per class. Precision: of the tracks the classifier called this class, how many a human agreed with.',
        '  Recall: of the tracks a human labelled this class, how many the classifier called correctly.',
    ]
    rows = [['Class', 'Human', 'Called', 'Correct', 'Precision', 'Recall', 'F1']]
    for code, entry in score['per_class'].items():
        if entry['f1'] is None:
            f1 = 'none to judge'
        elif entry['f1_too_few_to_judge']:
            f1 = 'too few to judge'
        else:
            f1 = f'{entry["f1"]:.2f}'
        rows.append([f'{code} ({entry["name"]})', entry['human_tracks'], entry['called'], entry['correct'],
                     _rate_text(entry['precision']), _rate_text(entry['recall']), f1])
    lines += _table(rows)
    columns = score['confusion_matrix']['columns']
    lines += ['', '  Confusion matrix. Each row is the human label; each column is what the classifier said (track counts).']
    lines += _table([['human \\ classifier', *[_OUTCOME_NAMES.get(column, column) for column in columns]],
                     *[[code, *[row[column] for column in columns]] for code, row in score['confusion_matrix']['rows'].items()]])
    lines += ['', '  Most frequent confusions']
    lines += [f'  - {entry["in_words"]}' for entry in score['most_frequent_confusions']] or ['  - None: no scored track was called a wrong class.']
    lines += [f'  - {entry["in_words"]}' for entry in score['most_frequent_undecided']]
    errors = score['tracker_errors']
    called = ', '.join(f'{code} {count}' for code, count in errors['called_a_vehicle_class'].items())
    lines += ['', f'  Tracker errors (a human marked the track "not applicable"): {errors["tracks"]} tracks. The classifier called '
                  f'{sum(errors["called_a_vehicle_class"].values())} a vehicle class{f" ({called})" if called else ""}, '
                  f'{errors["not_a_vehicle"]} not a vehicle, and left {errors["undecided"]} undecided.']
    return lines


def _comparison_lines(report: dict[str, Any]) -> list[str]:
    scores = [(entry['name'], entry['score']) for entry in report['runs']]
    rows = [['', *[name for name, _ in scores]],
            ['Answered', *[_rate_text(score['coverage']) for _, score in scores]],
            ['Correct, of answered', *[_rate_text(score['accuracy_over_answered']) for _, score in scores]],
            ['Correct, of all scored', *[_rate_text(score['accuracy_over_all_scored']) for _, score in scores]]]
    for code in report['level_codes']:
        rows.append([f'{code} recall', *[_rate_text(score['per_class'][code]['recall']) for _, score in scores]])
        rows.append([f'{code} precision', *[_rate_text(score['per_class'][code]['precision']) for _, score in scores]])
    lines = ['Side by side', *_table(rows)]
    paired = report['paired_comparison']
    if paired is not None:
        first_only, second_only = paired['first_right_second_not'], paired['second_right_first_not']
        if paired['too_few_to_judge']:
            verdict = f'Only {first_only + second_only} tracks separate the two, too few to judge which is better.'
        elif paired['mcnemar_exact_p_value'] < 0.05:
            verdict = 'A split this uneven is unlikely to be chance.'
        else:
            verdict = 'A split like this could easily be chance, so neither is shown to be better.'
        lines += ['', f'Paired comparison on the same {report["track_accounting"]["scored"]} scored tracks '
                      '(a track left undecided counts as not right)',
                  *_table([['Both right', paired['both_right']],
                           [f'Only {paired["first"]} right', first_only],
                           [f'Only {paired["second"]} right', second_only],
                           ['Neither right', paired['neither_right']]]),
                  f'  McNemar exact test, two-sided: p = {paired["mcnemar_exact_p_value"]:.3f}. {verdict}']
    return lines


def render_text(report: dict[str, Any]) -> str:
    level = report['level']
    lines = ['Classifier benchmark score', f'Dataset: {report["dataset_id"]}',
             f'Scored at: {level}' + ('' if level == CAPTURE_LEVEL else f' (reporting scheme of {report["capture_taxonomy"]})'),
             f'A rate over fewer than {report["minimum_count_to_judge"]} tracks is shown as "too few to judge".', '']
    if report['labels'] is None:
        lines += ['No human labels were given, so nothing below is an accuracy figure.', '']
    else:
        lines += [f'Human labels: {report["labels"]["file"]}', '', *_accounting_lines(report), '']
    for entry in report['runs']:
        product_policy = f' (product policy {entry["product_policy_id"]})' if entry['product_policy_id'] else ''
        lines += [f'Run {entry["run_id"]}, policy {entry["policy"]}{product_policy}, class map {entry["class_map"]}']
        if entry['score'] is not None:
            lines += _score_lines(entry['score']) + ['']
        lines += ['  ' + line for line in _decision_lines(entry['decisions'])] + ['']
    if report['labels'] is not None and len(report['runs']) > 1:
        lines += _comparison_lines(report)
    return '\n'.join(lines).rstrip() + '\n'


def write_report(dataset_directory: Path, report: dict[str, Any]) -> tuple[Path, Path]:
    labels = Path(report['labels']['file']).stem if report['labels'] else 'no-labels'
    names = [entry['name'] for entry in report['runs']]
    stem = '--'.join([labels, report['level'], *names])
    if len(stem) > MAXIMUM_REPORT_STEM_LENGTH:
        stem = '--'.join([labels, report['level'], f'{len(names)}-runs-{sha256("--".join(names).encode()).hexdigest()[:12]}'])
    directory = Path(dataset_directory) / SCORES_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for suffix, text in (('.json', json.dumps(report, indent=1, allow_nan=False) + '\n'), ('.txt', render_text(report))):
        path = directory / (stem + suffix)
        partial = path.with_name(path.name + '.partial')
        partial.write_text(text, encoding='utf-8')
        os.replace(partial, path)
        written.append(path)
    return written[0], written[1]


def _per_run(values: Sequence[str], run_count: int, option: str) -> list[str]:
    if len(values) not in (1, run_count):
        raise ValueError(f'Give {option} once for every run, or once for each --run in order')
    return list(values) * run_count if len(values) == 1 else list(values)


def main(arguments: Sequence[str] | None = None) -> int:
    taxonomy = load_capture_taxonomy()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dataset', type=Path, required=True, help='benchmark dataset directory holding manifest.json')
    parser.add_argument('--labels', type=Path, help='human label sheet; without it only the decisions are summarised')
    parser.add_argument('--run', action='append', required=True, help='run_id under predictions/; repeat to compare runs')
    parser.add_argument('--class-map', action='append', required=True,
                        help='class map file or "identity"; once for all runs or once per --run')
    parser.add_argument('--policy', action='append', required=True, choices=sorted(POLICIES),
                        help='voting policy; once for all runs or once per --run')
    parser.add_argument('--scheme', required=True, choices=scoring_levels(taxonomy), help='level at which decisions are scored')
    options = parser.parse_args(arguments)
    manifest = contract.load_manifest(options.dataset)
    runs = [
        RunSpecification(
            contract.load_predictions(options.dataset / contract.PREDICTIONS_DIRECTORY / f'{run_id}.json', manifest),
            class_map_from_argument(class_map, taxonomy), policy)
        for run_id, class_map, policy in zip(options.run, _per_run(options.class_map, len(options.run), '--class-map'),
                                             _per_run(options.policy, len(options.run), '--policy'), strict=True)]
    if len({run.name for run in runs}) != len(runs):
        raise ValueError('Each --run and --policy pair may be given only once')
    report = build_report(manifest=manifest, runs=runs, level=options.scheme, taxonomy=taxonomy, labels_path=options.labels)
    json_path, text_path = write_report(options.dataset, report)
    print(render_text(report))
    print(f'Written: {json_path}')
    print(f'Written: {text_path}')
    return 0
