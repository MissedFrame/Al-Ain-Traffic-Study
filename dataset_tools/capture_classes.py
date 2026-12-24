"""Map fine-grained vehicle capture classes to client reporting schemes."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .validation import strict_json_object

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CAPTURE_TAXONOMY = PROJECT_ROOT / 'config/taxonomies/vehicle-capture-classes-v1-draft.json'
NO_CAPTURE_CLASS = 'NO_CAPTURE_CLASS'


def load_capture_taxonomy(path: Path = DEFAULT_CAPTURE_TAXONOMY) -> dict[str, Any]:
    """Read a capture taxonomy whose schemes neither drop a class nor guess a client definition."""
    taxonomy = strict_json_object(path)
    capture_codes = [item['code'] for item in taxonomy['classes']]
    if len(set(capture_codes)) != len(capture_codes):
        raise ValueError('Duplicate capture class code')
    if NO_CAPTURE_CLASS in capture_codes:
        raise ValueError(f'{NO_CAPTURE_CLASS} is reserved for tracks without a capture class')
    question_ids = {item['id'] for item in taxonomy['open_questions']}
    for scheme_id, scheme in taxonomy['reporting_schemes'].items():
        mapping, pending = scheme['mapping'], scheme['pending']
        if set(mapping) != set(capture_codes):
            raise ValueError(f'{scheme_id}: mapping must account for every capture class')
        unmapped = {code for code, target in mapping.items() if target is None}
        if any(target not in scheme['codes'] for code, target in mapping.items() if code not in unmapped):
            raise ValueError(f'{scheme_id}: mapping target is outside the scheme')
        if set(pending) != unmapped or not set(pending.values()) <= question_ids:
            raise ValueError(f'{scheme_id}: every unmapped class needs exactly one listed open question')
    return taxonomy


def reporting_code(taxonomy: dict[str, Any], *, scheme: str, capture_class: str) -> str | None:
    """Return the scheme's code, or None while the client definition is still open."""
    return taxonomy['reporting_schemes'][scheme]['mapping'][capture_class]


def scheme_counts(taxonomy: dict[str, Any], *, scheme: str, capture_counts: dict[str, int]) -> dict[str, Any]:
    """Regroup counts per capture class into one scheme, keeping every open class and every track."""
    if scheme not in taxonomy['reporting_schemes']:
        raise ValueError(f'Unknown reporting scheme: {scheme}')
    definition = taxonomy['reporting_schemes'][scheme]
    names = {item['code']: item['name'] for item in taxonomy['classes']}
    questions = {item['id']: item['question'] for item in taxonomy['open_questions']}
    unknown = sorted(set(capture_counts) - {*names, NO_CAPTURE_CLASS})
    if unknown:
        raise ValueError(f'Unknown capture class: {", ".join(unknown)}')
    if any(type(count) is not int or count < 0 for count in capture_counts.values()):
        raise ValueError('Every capture class count must be a whole number of tracks')
    codes = dict.fromkeys(definition['codes'], 0)
    awaiting_definition = []
    for capture_class, name in names.items():
        count = capture_counts.get(capture_class, 0)
        code = definition['mapping'][capture_class]
        if code is None:
            question_id = definition['pending'][capture_class]
            awaiting_definition.append({'capture_class': capture_class, 'name': name, 'count': count,
                                        'question_id': question_id, 'question': questions[question_id]})
        else:
            codes[code] += count
    no_capture_class = capture_counts.get(NO_CAPTURE_CLASS, 0)
    total = sum(capture_counts.values())
    if sum(codes.values()) + sum(entry['count'] for entry in awaiting_definition) + no_capture_class != total:
        raise ValueError(f'{scheme}: regrouped counts do not add up to the tracks counted')
    return {'codes': codes, 'awaiting_definition': awaiting_definition, 'no_capture_class': no_capture_class,
            'total': total}
