"""Map fine-grained vehicle capture classes to client reporting schemes."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .validation import strict_json_object

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CAPTURE_TAXONOMY = PROJECT_ROOT / 'config/taxonomies/vehicle-capture-classes-v1-draft.json'


def load_capture_taxonomy(path: Path = DEFAULT_CAPTURE_TAXONOMY) -> dict[str, Any]:
    """Read a capture taxonomy whose schemes neither drop a class nor guess a client definition."""
    taxonomy = strict_json_object(path)
    capture_codes = [item['code'] for item in taxonomy['classes']]
    if len(set(capture_codes)) != len(capture_codes):
        raise ValueError('Duplicate capture class code')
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
