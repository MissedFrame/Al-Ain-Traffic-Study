"""Link optional, provisional second opinions to an already sealed live export."""
from hashlib import sha256
import json
import math
from uuid import UUID

KNOWN = frozenset(('LV', 'MV', 'HV', 'MC'))
CONFLICTS = frozenset(('motorcycle_family_conflict', 'car_to_heavy_vehicle'))
EXTRA_COLUMNS = ('review_priority', 'recovery_class', 'candidate_class', 'candidate_reason',
                 'recovered_matches', 'candidate_supporting_views', 'uncalibrated_mean_score',
                 'raw_labels', 'candidate_raw_labels', 'sampled_detector_disagreements')


def read_evidence(path, session, policy, *, expected_hash=None):
    """Reject mixed sessions, ambiguous track identities and unsafe recovery claims."""
    from vision.live_uvh_review import MIN_MARGIN, MIN_WINNER, POLICY

    digest = sha256()
    tracks = {}
    with path.open('rb') as stream:
        for line in stream:
            digest.update(line)
            r = json.loads(line)
            if not isinstance(r, dict):
                raise ValueError('Invalid review evidence')
            prefix, _, key = str(r.get('track_id')).rpartition(':')
            identity = (r.get('epoch'), key)
            if (r.get('review_only') is not True or r.get('schema_version') != 1
                    or r.get('session_id') != session or prefix != session
                    or not key.isascii() or not key.isdecimal() or str(int(key)) != key or int(key) <= 0
                    or not isinstance(identity[0], str) or not identity[0] or identity in tracks
                    or r.get('policy_sha256') != policy or r.get('review_policy') != POLICY
                    or r.get('min_confidence') != MIN_WINNER or r.get('min_margin') != MIN_MARGIN):
                raise ValueError('Review evidence identity or policy mismatch')
            for field in ('score', 'candidate_score'):
                value = r.get(field)
                if value is not None and (type(value) not in (float, int)
                                          or not math.isfinite(value) or not 0 <= value <= 1):
                    raise ValueError('Invalid uncalibrated score')
            r.setdefault('sampled_detector_disagreements', 0)
            for field in ('frame_id', 'recovered_matches', 'candidate_supporting_views',
                          'candidate_independent_views', 'candidate_support_span_us',
                          'sampled_detector_disagreements'):
                if type(r.get(field)) is not int or r[field] < 0:
                    raise ValueError('Invalid evidence count')
            if any(r.get(key) not in KNOWN | {'UNKNOWN'} for key in ('study_class', 'candidate_class')):
                raise ValueError('Invalid class in review evidence')
            proposed = r.get('recovery_class')
            if proposed is not None and (
                    proposed not in KNOWN or r['study_class'] != 'UNKNOWN'
                    or proposed != r['candidate_class'] or r['reason'] in CONFLICTS
                    or r['candidate_reason'] != 'consistent_track_votes'
                    or r['candidate_supporting_views'] < 3 or not r['recovered_matches']
                    or r['candidate_supporting_views'] > r['candidate_independent_views']
                    or r['candidate_supporting_views'] * 3 < r['candidate_independent_views'] * 2
                    or r['candidate_support_span_us'] < 500_000):
                raise ValueError('Unsafe recovery suggestion')
            tracks[identity] = r
    if expected_hash is not None and digest.hexdigest() != expected_hash:
        raise ValueError('Review evidence checksum mismatch')
    return tracks, digest.hexdigest()


def attach_review(snapshot, path, *, expected_hash=None):
    if not snapshot['complete']:
        raise ValueError('Optional opinions require a complete live journal')
    tracks, digest = read_evidence(path, snapshot['session_id'], snapshot['context']['policy_sha256'],
                                   expected_hash=expected_hash)
    opinions = {}
    for vote in snapshot['votes']:
        key = str(vote['source_track_id'])
        r = tracks.get((vote['epoch'], key))
        if (not r or r['study_class'] != vote['study_class'] or r['reason'] != vote['reason']
                or r['frame_id'] < vote['frame_id']):
            raise ValueError('Sidecar differs from the sealed journal')
        opinions[key] = {field: r[field] for field in EXTRA_COLUMNS[1:] if field in r}
        opinions[key]['uncalibrated_mean_score'] = r.get('candidate_score')
    snapshot['review_evidence'] = dict(sha256=digest, review_only=True, opinions=opinions)


def include_host_review(snapshot, root):
    """Keep sealed counts exportable even if an optional stream was interrupted."""
    if not snapshot.get('complete') or not snapshot.get('session_id'):
        return
    folder = root / 'output/vision/live-review'
    path = folder / str(UUID(snapshot['session_id'])) / 'uvh-review.ndjson'
    try:
        if path.is_file():
            if path.resolve() != path:
                raise ValueError('Unexpected redirection')
            attach_review(snapshot, path)
    except (ValueError, OSError, KeyError, TypeError):
        snapshot['review_warning'] = 'Optional opinions could not be reconciled. Only original estimates are included.'


def prioritize(row, flags):
    """Flag disagreement even when UVH accepted a label. Never change that label."""
    if row.get('reason') in CONFLICTS:
        flags.append('vehicle_family_conflict')
    if (row.get('observed_label') and row.get('detector_label_at_confirmation')
            and row['observed_label'] != row['detector_label_at_confirmation']):
        flags.append('detector_disagreement')
    elif not row.get('detector_label_at_confirmation') and row.get('sampled_detector_disagreements'):
        flags.append('sampled_detector_disagreement')
    if row.get('recovery_class'):
        flags.append('possible_recovery')
    elif row.get('candidate_class') and row['study_class'] != row['candidate_class']:
        flags.append('candidate_disagreement')
    if any(f in flags for f in ('vehicle_family_conflict', 'candidate_disagreement',
                                'opposite_directions', 'detector_disagreement', 'sampled_detector_disagreement')):
        return 1
    if 'possible_recovery' in flags:
        return 2
    return 3 if flags else None
