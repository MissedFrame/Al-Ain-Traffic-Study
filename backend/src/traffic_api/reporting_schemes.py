"""Regroup a recording's capture-class estimate into the client's draft class lists."""

from functools import cache

from dataset_tools.capture_classes import DEFAULT_CAPTURE_TAXONOMY, load_capture_taxonomy, scheme_counts
from dataset_tools.validation import file_sha256


CLIENT_SCHEMES = ('itc-7-class-v1-draft', 'itc-6-group-v1-draft')
NO_CAPTURE_CLASS_LABEL = 'No capture class'


@cache
def _taxonomy():
    sha256 = file_sha256(DEFAULT_CAPTURE_TAXONOMY)
    taxonomy = load_capture_taxonomy()
    if file_sha256(DEFAULT_CAPTURE_TAXONOMY) != sha256:
        raise ValueError('Capture taxonomy changed while it was read')
    return taxonomy, sha256


def _scheme(taxonomy, scheme, capture_counts):
    counts = scheme_counts(taxonomy, scheme=scheme, capture_counts=capture_counts)
    definition = taxonomy['reporting_schemes'][scheme]
    columns = [{'kind': 'code', 'code': code, 'label': definition['codes'][code], 'count': count}
               for code, count in counts['codes'].items()]
    columns += [{'kind': 'awaiting_definition', 'code': entry['capture_class'], 'label': entry['name'],
                 'count': entry['count'], 'question_id': entry['question_id'], 'question': entry['question']}
                for entry in counts['awaiting_definition']]
    columns.append({'kind': 'no_capture_class', 'code': None, 'label': NO_CAPTURE_CLASS_LABEL,
                    'count': counts['no_capture_class']})
    return {'scheme': scheme, 'name': definition['name'], 'status': definition['status'], 'columns': columns}


def reporting_schemes(classification):
    """Return the client-list estimates of a summary that carries capture classes, else None."""
    capture_counts = classification.get('capture_counts')
    if capture_counts is None:
        return None
    taxonomy, sha256 = _taxonomy()
    total = sum(classification['counts'].values())
    schemes = [_scheme(taxonomy, scheme, capture_counts) for scheme in CLIENT_SCHEMES]
    if any(sum(column['count'] for column in scheme['columns']) != total for scheme in schemes):
        raise ValueError('Client class columns do not add up to the classified motor-vehicle tracks')
    return {'taxonomy_version': taxonomy['version'], 'taxonomy_sha256': sha256, 'total': total, 'schemes': schemes}
