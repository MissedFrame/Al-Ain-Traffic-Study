"""Two calibrated gates and source-time interpolation; no pixel-speed claim."""
from __future__ import annotations

import math
from pathlib import Path
from dataset_tools.paths import safe_file
from traffic_api.study_recording import aware, finite, digest_file


def _fingerprint(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _source_digest(path):
    before = _fingerprint(path)
    digest = digest_file(path)
    if _fingerprint(path) != before:
        raise ValueError('Retained source changed during hash inspection')
    return digest, before


def _point(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError('Gate coordinate must contain x,y')
    point = tuple(finite(item) for item in value)
    if any(item > 1 for item in point):
        raise ValueError('Gate coordinates must be normalized 0..1')
    return point


def _gate(value):
    if set(value) != {'start', 'end'}:
        raise ValueError('Gate fields are invalid')
    a, b = _point(value['start']), _point(value['end'])
    if a == b:
        raise ValueError('Gate must have nonzero length')
    return a, b


def _crossings(observations, gate):
    a, b = gate
    ux, uy = b[0]-a[0], b[1]-a[1]
    result = []
    for before, after in zip(observations, observations[1:]):
        t0, p0 = before
        t1, p1 = after
        d0 = ux*(p0[1]-a[1])-uy*(p0[0]-a[0])
        d1 = ux*(p1[1]-a[1])-uy*(p1[0]-a[0])
        # Half-open crossing avoids counting an exact gate observation twice.
        if not ((d0 < 0 <= d1) or (d0 > 0 >= d1)):
            continue
        weight = d0/(d0-d1)
        x = p0[0]+weight*(p1[0]-p0[0]); y = p0[1]+weight*(p1[1]-p0[1])
        along = ((x-a[0])*ux+(y-a[1])*uy)/(ux*ux+uy*uy)
        if 0 <= along <= 1:
            result.append(t0+(t1-t0)*weight)
    return result


def compute_speed(document, project_root=None):
    calibrations = {}
    source_files = {}
    for row in document['calibrations']:
        if set(row) != {'id','version','distance_m','gate_a','gate_b','approved_by','approved_at','reference_ref'}:
            raise ValueError('Calibration fields do not match schema')
        if type(row['version']) is not int or row['version'] < 1:
            raise ValueError('Calibration version must be positive')
        distance = finite(row['distance_m'], strict_minimum=True)
        first, second = _gate(row['gate_a']), _gate(row['gate_b'])
        if first == second or first == tuple(reversed(second)):
            raise ValueError('Measurement gates must differ')
        if row['approved_at']:
            aware(row['approved_at'])
        if bool(row['approved_at']) != bool(row['approved_by']):
            raise ValueError('Calibration approval identity and time must be supplied together')
        reference = {'reference_ref':row['reference_ref'], 'sha256':None,
            'state':'not_supplied', 'independently_verified':False}
        if row['reference_ref'] is not None:
            reference['state'] = 'unavailable'
            if project_root is not None:
                try:
                    reference_path = safe_file(Path(project_root),row['reference_ref'])
                    reference_hash, reference_fingerprint = _source_digest(reference_path)
                    source_files[reference_path] = (reference_hash,reference_fingerprint)
                    reference.update(state='file_hashed',sha256=reference_hash)
                except (OSError,ValueError,TypeError):
                    # References may be external/manual descriptions. Missing
                    # local bytes are visible, never interpreted as approval.
                    pass
        calibrations[row['id']] = (row, distance, first, second, reference)
    valid = []; excluded = []
    for sample in document['speed_samples']:
        try:
            required = {'id','calibration_id','session_id','source_track_id','source_ref','observations'}
            if not required <= set(sample) or set(sample)-required-{'source_sha256'}:
                raise ValueError('Speed sample fields do not match schema')
            if type(sample['source_track_id']) is not int or sample['source_track_id'] < 1:
                raise ValueError('Positive source track ID required')
            row, distance, first, second, reference = calibrations[sample['calibration_id']]
            if not isinstance(sample['observations'], list) or not 2 <= len(sample['observations']) <= 10000:
                raise ValueError('Speed observations require 2..10000 source-timed points')
            if project_root is None:
                raise ValueError('Retained source evidence unavailable')
            source_path = safe_file(Path(project_root), sample['source_ref'])
            if source_path not in source_files:
                source_files[source_path] = _source_digest(source_path)
            source_sha256, _ = source_files[source_path]
            if 'source_sha256' in sample:
                expected = sample['source_sha256']
                if (type(expected) is not str or len(expected)!=64
                        or any(character not in '0123456789abcdef' for character in expected)):
                    raise ValueError('Expected source SHA256 must be lowercase hexadecimal')
                if expected != source_sha256:
                    raise ValueError('Retained source SHA256 differs from the declared evidence binding')
            points = []
            for item in sample['observations']:
                if set(item) != {'at','x','y'}:
                    raise ValueError('Observation fields invalid')
                point = _point([item['x'], item['y']])
                timestamp = aware(item['at'])
                if points and timestamp <= points[-1][0]:
                    raise ValueError('Source timestamps must increase strictly')
                points.append((timestamp, point))
            one, two = _crossings(points, first), _crossings(points, second)
            if len(one) != 1 or len(two) != 1:
                raise ValueError('Exactly one unambiguous crossing of each gate is required')
            elapsed = abs((two[0]-one[0]).total_seconds())
            if elapsed == 0:
                raise ValueError('Gate duration is zero')
            value = 3.6*distance/elapsed
            if not math.isfinite(value):
                raise ValueError('Speed is not finite')
            valid.append({'id':sample['id'], 'calibration_id':row['id'],
                'calibration_version':row['version'], 'session_id':sample['session_id'],
                'source_track_id':sample['source_track_id'], 'elapsed_seconds':elapsed,
                'direction':'a_to_b' if two[0]>one[0] else 'b_to_a',
                'measurement_identity':{'session_id':sample['session_id'],
                    'source_track_id':sample['source_track_id'],'calibration_id':row['id'],
                    'calibration_version':row['version'],'source_sha256':source_sha256,
                    'gate_a_at':one[0].isoformat(),'gate_b_at':two[0].isoformat()},
                'speed_kmh':value, 'gate_a_at':one[0].isoformat(), 'gate_b_at':two[0].isoformat(),
                'source_ref':sample['source_ref'], 'source_sha256':source_sha256,
                'source_binding':'expected_hash_matched' if 'source_sha256' in sample else 'current_bytes_hashed_only',
                'source_points_extracted_from_evidence_verified':False,
                'calibration_reference':reference,
                'status':'exploratory_unverified_calibration_and_source_mapping'})
        except (KeyError, TypeError, ValueError, OSError) as error:
            excluded.append({'id':sample.get('id'), 'reason':str(error)})
    from collections import Counter
    import json
    identities = Counter(json.dumps(row['measurement_identity'],sort_keys=True) for row in valid)
    unique = []
    for row in valid:
        if identities[json.dumps(row['measurement_identity'],sort_keys=True)] > 1:
            excluded.append({'id':row['id'],'reason':'duplicate_or_conflicting_measurement_identity'})
        else:
            unique.append(row)
    valid = unique
    for path,(_,fingerprint) in source_files.items():
        if _fingerprint(path) != fingerprint:
            raise ValueError('Retained source changed during speed evaluation')
    values = sorted(row['speed_kmh'] for row in valid)
    percentile = None
    if values:
        index = (len(values)-1)*0.85
        left = int(index); right = min(left+1, len(values)-1)
        percentile = values[left]+(index-left)*(values[right]-values[left])
    return {'state':'exploratory' if values else 'blocked', 'field_accepted':False,
        'n':len(values), 'mean_kmh':sum(values)/len(values) if values else None,
        'p85_kmh':percentile, 'percentile_convention':'linear_interpolation_(n-1)*0.85',
        'samples':valid, 'excluded':excluded,
        'population':'unique_session_track_calibration_version_source_hash_interpolated_gate_times',
        'sample_window_policy':'Exactly one crossing per gate per supplied window; separate later traversals into disjoint windows.',
        'source_hash_scope':'Retained bytes only; hash does not verify that submitted points were extracted from those bytes.',
        'blockers':['independent_distance_calibration_and_source_time_validation_required']
            + ([] if calibrations else ['calibration_missing'])
            + ([] if values else ['valid_speed_samples_missing'])}
