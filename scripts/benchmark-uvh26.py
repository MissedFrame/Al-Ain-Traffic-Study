"""Compare UVH-26 with a verified recording classification receipt."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from datetime import UTC, datetime
import io
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import UUID


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from study_classification import CLASS_ORDER, visual_pilot_crops as crops
from study_classification import recording_visual_classification as pilot
from study_classification.recording_uvh26 import UVH26_MODEL, UVH26_REASONS, uvh26_policy, uvh26_review_flag


CLASSES = (*CLASS_ORDER, 'UNKNOWN')
_HEX = re.compile(r'[0-9a-f]{64}')
_RUN_KEYS = ('run_id', 'session_id', 'input_sha256')


@dataclass
class SavedEvidence:
    run: dict
    source: dict
    fingerprint: dict
    media: Path
    clocks: list[int]
    wanted: dict
    baseline: list[dict]
    baseline_digest: str
    baseline_metadata: dict
    index_receipt_digest: str
    trajectory: Path


def _indexed_rows(rows):
    indexed, identities = {}, set()
    for row in rows:
        source_id, track_id = row['source_track_id'], row['track_id']
        if (type(source_id) is not int or source_id <= 0 or source_id in indexed
                or not isinstance(track_id, str) or str(UUID(track_id)) != track_id or track_id in identities
                or row['study_class'] not in CLASSES):
            raise ValueError('Invalid or repeated classification track identity or class')
        indexed[source_id] = row
        identities.add(track_id)
    return indexed


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Repeated key in classification receipt')
        result[key] = value
    return result


def load_evidence(run_directory: Path, report_directory: Path, *, shadow=False, query_aware=False,
                  revised=False) -> SavedEvidence:
    run, receipts = crops._sealed_run(run_directory)
    baseline_name = 'Production UVH-26' if shadow else 'TinyCLIP'
    filename = pilot.UVH26_RECEIPT_NAME if shadow else pilot.ADAPTIVE_RECEIPT_NAME
    version = 3 if shadow else 2
    if revised and not query_aware:
        raise ValueError('Revised matching requires query-aware recording evidence')
    if query_aware:
        if not shadow:
            raise ValueError('Query-aware evidence requires a saved UVH-26 run')
        version, filename = 4, pilot.UVH26_QUERY_RECEIPT_NAME
        if revised:
            version, filename = 5, pilot.UVH26_REVISED_RECEIPT_NAME
    if shadow and any(os.path.lexists(report_directory / other)
                      for other in (pilot.RECEIPT_NAME, pilot.ADAPTIVE_RECEIPT_NAME,
                                    pilot.UVH26_RECEIPT_NAME, pilot.UVH26_QUERY_RECEIPT_NAME,
                                    pilot.UVH26_REVISED_RECEIPT_NAME)
                      if other != filename):
        raise ValueError('Conflicting saved classification receipts')
    receipt = json.loads(crops._read(report_directory / filename, 1024 * 1024),
                         object_pairs_hook=_unique_keys)
    fields = {'schema_version', *_RUN_KEYS, 'run_manifest_sha256', 'final_status_sha256', 'observed_facts_sha256',
              'model', 'policy', 'scope', 'evidence', 'rows'}
    if query_aware:
        fields.add('processing')
    if (type(receipt) is not dict or set(receipt) != {'payload', 'payload_sha256'}
            or type(receipt['payload']) is not dict or set(receipt['payload']) != fields):
        raise ValueError(f'Invalid {baseline_name} receipt envelope')
    payload = receipt['payload']
    digest = crops._digest(crops._canonical(payload))
    model = payload['model']
    if shadow:
        device = model.get('device') if isinstance(model, dict) else None
        expected_policy, name = uvh26_policy(), 'uvh26'
        if query_aware:
            from study_classification.uvh26_shadow import query_aware_policy

            expected_policy = query_aware_policy(production=True, revised=revised)
            name = 'uvh26_revised_matching' if revised else 'uvh26_query_aware'
            data = payload['processing']
            if (type(data) is not dict or set(data) != {'first_frames', 'recovery_frames', 'recovery_tracks',
                                                       'model_load_ms', 'first_ms', 'recovery_ms'}
                    or any(type(n) is not int or not 0 <= n <= 2**31-1 for n in data.values())
                    or data['first_frames'] + data['recovery_frames'] > run['accepted_frames']
                    or data['recovery_frames'] > expected_policy['recovery_frame_limit']
                    or data['recovery_tracks'] > len(payload['rows'])
                    or data['recovery_frames'] > expected_policy['recovery_views_per_track'] * data['recovery_tracks']
                    or bool(data['recovery_frames']) != bool(data['recovery_tracks'])):
                raise ValueError('Invalid UVH-26 processing evidence')
        valid_profile = (run.get('recording_pilot_policy') == name and device in ('cpu', 'cuda')
                         and model == {**UVH26_MODEL, 'device': device}
                         and crops._canonical(payload['policy']) == crops._canonical(expected_policy))
    else:
        valid_profile = (model == {'model_id': pilot.MODEL_ID, 'revision': pilot.MODEL_REVISION,
                                   'weights_sha256': pilot.MODEL_SHA256}
                         and payload['policy'] == pilot._adaptive_policy())
    if (digest != receipt['payload_sha256']
            or type(payload['schema_version']) is not int or payload['schema_version'] != version
            or any(payload[key] != run[key] for key in _RUN_KEYS)
            or any(payload[key] != receipts[key] for key in ('run_manifest_sha256', 'final_status_sha256'))
            or not valid_profile or not _HEX.fullmatch(payload['observed_facts_sha256'])):
        raise ValueError(f'{baseline_name} receipt does not match its sealed recording and model')
    projection_id = payload['evidence']['projection_id']
    if not _HEX.fullmatch(projection_id):
        raise ValueError('Invalid saved trajectory identity')
    trajectory = report_directory / 'trajectory-cache' / f'{projection_id}.ndjson'
    projection, _ = crops._json(trajectory.with_suffix('.json'))
    source, fingerprint = projection['source'], projection['fingerprint']
    scope = pilot._whole_scope(run, source)
    if (crops._digest(crops._canonical(fingerprint)) != projection_id
            or fingerprint['run_id'] != source['run_id'] or source['run_id'] != run['run_id']
            or fingerprint['source_sha256'] != source['input_sha256'] or source['input_sha256'] != run['input_sha256']
            or fingerprint['run_receipts'] != receipts or any(source[key] != value for key, value in receipts.items())
            or any(source[key] != run[key] for key in ('first_pts', 'source_epoch', 'time_base_num', 'time_base_den'))
            or source['frames'] != run['accepted_frames'] or source['tracks'] != run['persisted_tracks']
            or payload['scope'] != {key: scope[key] for key in ('start_us', 'end_us')}
            or run.get('worker_trace_sha256', source['raw_log_sha256']) != source['raw_log_sha256']
            or payload['evidence'] != {'projection_id': projection_id, 'trajectory_sha256': source['trajectory_sha256'],
                                       'raw_log_sha256': source['raw_log_sha256']}):
        raise ValueError(f'Trajectory receipt does not match the saved {baseline_name} evidence')

    baseline = _indexed_rows(payload['rows'])
    pilot._check_limits(run, scope, source, len(baseline))
    index_digest = pilot._index_binding(trajectory, source, fingerprint)
    labels, observed, clocks, frames = {}, set(), [], []
    for pts, elapsed, _, objects in crops._projection_frames(trajectory, source, None):
        boxes = {}
        for source_id, label, box, confirmed, detected in objects:
            if confirmed:
                labels[source_id] = label
                if detected:
                    boxes[source_id] = box
        clocks.append(pts)
        observed.update(boxes)
        if not shadow and boxes.keys() & baseline.keys():
            frames.append((pts, elapsed, boxes))
    motor_ids = {source_id for source_id in observed if labels[source_id] in pilot.MOTOR_LABELS}
    if (len(labels) != source['tracks'] or not baseline or baseline.keys() != motor_ids
            or elapsed != source['last_elapsed_us']):
        raise ValueError(f'{baseline_name} receipt does not cover the exact saved motor tracks')

    if shadow and any(
            set(row) != {'source_track_id', 'track_id', 'study_class', 'reason'}
            or row['reason'] not in UVH26_REASONS[row['study_class']]
            or uvh26_review_flag(labels[source_id], row['study_class'])
            or (row['reason'] == 'car_to_heavy_vehicle' and labels[source_id] != 'car')
            for source_id, row in baseline.items()):
        raise ValueError('Invalid production UVH-26 classification decision')

    rows = [{**row, 'observed_label': labels[source_id]} for source_id, row in sorted(baseline.items())]
    wanted = {pts: ((elapsed, boxes),) for pts, elapsed, boxes in frames}
    metadata = {key: payload[key] for key in ('evidence', 'model', 'policy', 'observed_facts_sha256')}
    return SavedEvidence(run, source, fingerprint, run_directory / 'retained-input.mp4', clocks, wanted,
                         rows, digest, metadata, index_digest, trajectory)


def compare_results(baseline_rows, uvh_rows, *, baseline_name='tinyclip', candidate_name='uvh26'):
    baseline, uvh26 = _indexed_rows(baseline_rows), _indexed_rows(uvh_rows)
    if baseline.keys() != uvh26.keys() or any(
            row['track_id'] != uvh26[source_id]['track_id'] for source_id, row in baseline.items()):
        raise ValueError('Comparison requires exactly the same saved track IDs and UUIDs')
    transitions = {name: dict.fromkeys(CLASSES, 0) for name in CLASSES}
    for source_id, row in baseline.items():
        transitions[row['study_class']][uvh26[source_id]['study_class']] += 1
    counts = {baseline_name: {name: sum(transitions[name].values()) for name in CLASSES},
              candidate_name: {name: sum(row[name] for row in transitions.values()) for name in CLASSES}}
    both_unknown = transitions['UNKNOWN']['UNKNOWN']
    gained = counts[baseline_name]['UNKNOWN'] - both_unknown
    lost = counts[candidate_name]['UNKNOWN'] - both_unknown
    both_classified = len(baseline) - both_unknown - gained - lost
    same = sum(transitions[name][name] for name in CLASS_ORDER)
    candidate_key = 'uvh' if candidate_name == 'uvh26' else candidate_name
    return {'track_count': len(baseline), 'counts': counts, 'transitions': transitions,
            'both_unknown': both_unknown, f'{baseline_name}_unknown_{candidate_key}_classified': gained,
            f'{baseline_name}_classified_{candidate_key}_unknown': lost,
            'both_classified': both_classified,
            'same_class_when_both': same, 'changed_class_when_both': both_classified - same}


def review_flag(observed_label, study_class):
    """Flag specific disagreements with the saved detector for human review."""
    return uvh26_review_flag(observed_label, study_class) or ''


def run_inference(evidence, detector, *, batch_size=8):
    import numpy as np

    from study_classification.uvh26_matching import classify_track, match_frame

    if type(batch_size) is not int or not 1 <= batch_size <= 16:
        raise ValueError('Batch size must be between 1 and 16')
    cohort = {row['source_track_id'] for row in evidence.baseline}
    observations, images, frames = defaultdict(list), [], []
    sampled = 0

    def flush():
        nonlocal sampled
        predictions = detector.predict(images)
        for (elapsed, boxes), detections in zip(frames, predictions, strict=True):
            for source_id, match in match_frame(boxes, detections).items():
                if source_id in cohort:
                    observations[source_id].append((elapsed, match))
        sampled += len(images)
        images.clear()
        frames.clear()

    def visit(view, image):
        images.append(np.asarray(image))
        frames.append(view)
        if len(images) == batch_size:
            flush()

    crops._visit_native_crops(evidence.media, evidence.wanted.copy(), evidence.clocks, evidence.run,
                              evidence.source, evidence.fingerprint, visit)
    if images:
        flush()
    rows = []
    for row in evidence.baseline:
        source_id = row['source_track_id']
        result = classify_track(observations[source_id])
        rows.append({'source_track_id': source_id, 'track_id': row['track_id'], **result})
    return rows, sampled


def _publish_results(destination, fields, rows, summary):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f'Benchmark output already exists: {destination}')
    with TemporaryDirectory(prefix='.uvh26-', dir=destination.parent) as temporary:
        stage = Path(temporary) / 'results'
        stage.mkdir()
        with (stage / 'tracks.csv').open('w', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        (stage / 'summary.json').write_text(json.dumps(summary, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        stage.rename(destination)


def write_results(destination, evidence, uvh_rows, summary):
    uvh = _indexed_rows(uvh_rows)
    evidence_fields = ('matched_views', 'independent_views', 'mapped_views', 'supporting_views', 'support_span_us')
    fields = ('source_track_id', 'track_id', 'observed_label', 'tinyclip_class', 'tinyclip_reason', 'uvh26_class',
              'uvh26_reason', 'uvh26_review_flag', *evidence_fields, 'votes', 'raw_labels')

    def rows():
        for row in evidence.baseline:
            result = uvh[row['source_track_id']]
            details = {key: result[key] for key in evidence_fields}
            details.update({key: json.dumps(result[key], sort_keys=True) for key in fields[-2:]})
            yield {**{key: row[key] for key in fields[:3]},
                   'tinyclip_class': row['study_class'], 'tinyclip_reason': row['reason'],
                   'uvh26_class': result['study_class'], 'uvh26_reason': result['reason'],
                   'uvh26_review_flag': review_flag(row['observed_label'], result['study_class']), **details}

    _publish_results(destination, fields, rows(), summary)


def load_reference(path, baseline):
    """Read explicitly reviewed labels tied to the exact saved track UUIDs."""
    data = crops._read(path, 1024 * 1024)
    reader = csv.DictReader(io.StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
    fields = ('source_track_id', 'track_id', 'study_class')
    if tuple(reader.fieldnames or ()) != fields:
        raise ValueError(f'Reference CSV columns must be: {", ".join(fields)}')
    indexed = _indexed_rows(baseline)
    reference = {}
    for row in reader:
        source_id = int(row['source_track_id'])
        if (set(row) != set(fields) or str(source_id) != row['source_track_id'] or source_id in reference
                or source_id not in indexed or row['track_id'] != indexed[source_id]['track_id']
                or row['study_class'] not in CLASSES):
            raise ValueError('Reference labels must match unique saved source IDs and UUIDs')
        reference[source_id] = row['study_class']
    if not any(label in CLASS_ORDER for label in reference.values()):
        raise ValueError('Reference CSV needs at least one resolved study class')
    return reference, crops._digest(data)


def reference_metrics(reference, rows):
    from validation_tools.evaluation import _metrics

    indexed = _indexed_rows(rows)
    pairs = [(truth, indexed[source_id]['study_class']) for source_id, truth in reference.items()]
    return _metrics([('UNRESOLVED' if truth == 'UNKNOWN' else truth, 'unknown' if label == 'UNKNOWN' else label)
                     for truth, label in pairs])


def measure_production(evidence, detector, tracks):
    import numpy as np

    from study_classification.recording_uvh26 import _has_area, _score, track_decisions

    batch = max(1, min(8, pilot.SCORE_BATCH_PIXELS // (evidence.source['source_width'] * evidence.source['source_height'])))
    detector.predict([np.zeros((640, 640, 3), dtype=np.uint8)] * batch)
    started = perf_counter()
    points = {pts: (pts,) for pts, _, _, objects in crops._projection_frames(evidence.trajectory, evidence.source, None)
              if any(key in tracks and confirmed and observed and _has_area(box)
                     for key, _, box, confirmed, observed in objects)}
    frames = len(points)
    print(f'Timing production UVH-26 on {frames} native frames.', flush=True)
    observations = _score(evidence.media, evidence.trajectory, detector, points, evidence.clocks, tracks, evidence.run,
                          evidence.source, evidence.fingerprint, None)
    replay = track_decisions(tracks, observations)
    elapsed = perf_counter() - started
    saved = _indexed_rows(evidence.baseline)
    changed = sum((row['study_class'], row['reason']) != (saved[row['source_track_id']]['study_class'],
                  saved[row['source_track_id']]['reason']) for row in replay)
    return {'frames': frames, 'seconds': round(elapsed, 2), 'changed_saved_decisions': changed}


def evaluate_shadow(evidence, detector, destination, *, recovery_frames, reference, model_load_seconds,
                    time_production=False):
    from study_classification.uvh26_shadow import score_shadow

    tracks = _indexed_rows(evidence.baseline)
    production_replay = measure_production(evidence, detector, tracks) if time_production else None
    started = perf_counter()

    def progress(phase, scored, total):
        if scored == total or scored % 200 == 0:
            print(f'{phase}: {scored}/{total} frames', flush=True)

    result = score_shadow(media=evidence.media, trajectory=evidence.trajectory, source=evidence.source,
                          run=evidence.run, fingerprint=evidence.fingerprint, tracks=tracks, detector=detector,
                          recovery_frame_limit=recovery_frames, progress=progress)
    elapsed = perf_counter() - started
    first_comparison = compare_results(evidence.baseline, result.first_rows,
                                       baseline_name='production', candidate_name='first_pass')
    summary = compare_results(evidence.baseline, result.rows, baseline_name='production', candidate_name='shadow')
    summary.update(schema_version=1, run_id=evidence.run['run_id'], source_sha256=evidence.run['input_sha256'],
                   source_frames=evidence.source['frames'], eligible_frames=result.eligible_frames,
                   first_frames=result.first_frames, recovery_frames=result.recovery_frames,
                   recovery_tracks=result.recovery_tracks, first_seconds=round(result.first_seconds, 2),
                   recovery_seconds=round(result.recovery_seconds, 2), decode_and_inference_seconds=round(elapsed, 2),
                   model_load_seconds=round(model_load_seconds, 2),
                   production_receipt_sha256=evidence.baseline_digest, production=evidence.baseline_metadata,
                   observed_index_receipt_sha256=evidence.index_receipt_digest, shadow_detector=detector.provenance,
                   shadow_policy=result.policy, first_pass=first_comparison,
                   shadow_reasons=dict(Counter(row['reason'] for row in result.rows)))
    if production_replay is not None:
        summary['production_replay'] = production_replay
    if reference is not None:
        labels, digest = reference
        summary['reference'] = {'scope': 'matched_reviewed_saved_tracks', 'csv_sha256': digest,
                                'production': reference_metrics(labels, evidence.baseline),
                                'first_pass': reference_metrics(labels, result.first_rows),
                                'shadow': reference_metrics(labels, result.rows)}

    first, final = _indexed_rows(result.first_rows), _indexed_rows(result.rows)
    fields = ('source_track_id', 'track_id', 'observed_label', 'production_class', 'production_reason',
              'first_pass_class', 'first_pass_reason', 'shadow_class', 'shadow_reason')
    if reference is not None:
        fields += ('reviewed_study_class',)

    def rows():
        for source_id, baseline in tracks.items():
            row = {key: baseline[key] for key in fields[:3]}
            for prefix, compared in (('production', baseline), ('first_pass', first[source_id]),
                                     ('shadow', final[source_id])):
                row[f'{prefix}_class'] = compared['study_class']
                row[f'{prefix}_reason'] = compared['reason']
            if reference is not None:
                row['reviewed_study_class'] = reference[0].get(source_id, '')
            yield row

    _publish_results(destination, fields, rows(), summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--studio-root', type=Path, default=ROOT / 'data/studio')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--device', choices=('cuda', 'cpu'), default='cuda')
    parser.add_argument('--batch-size', type=int, choices=range(1, 17), metavar='1-16',
                        help='Set batch size for the TinyCLIP comparison (default: 8)')
    parser.add_argument('--shadow', action='store_true', help='Compare the new profile with saved production UVH-26')
    parser.add_argument('--recovery-frames', type=int, metavar='0-512', help='Shadow recovery frame budget (default: 128)')
    parser.add_argument('--measure-production', action='store_true', help='Replay production on the same device for timing')
    parser.add_argument('--reference-csv', type=Path, help='Optional reviewed labels for the shadow comparison')
    args = parser.parse_args(argv)
    if args.shadow and args.batch_size is not None:
        parser.error('The shadow profile selects its own bounded batch size')
    if not args.shadow and (args.recovery_frames is not None or args.reference_csv is not None or args.measure_production):
        parser.error('--recovery-frames, --reference-csv, and --measure-production require --shadow')
    recovery_frames = 128 if args.recovery_frames is None else args.recovery_frames
    if not 0 <= recovery_frames <= 512:
        parser.error('--recovery-frames must be between 0 and 512')
    from contextlib import nullcontext
    from study_classification.live_uvh_lock import gpu_reservation
    try:
        with gpu_reservation(ROOT) if args.device == 'cuda' else nullcontext():
            return _run(args, parser, recovery_frames)
    except BlockingIOError as error:
        parser.exit(1, f'{error}\n')


def _run(args, parser, recovery_frames):
    try:
        if str(UUID(args.run_id)) != args.run_id:
            raise ValueError('Expected the canonical saved run UUID')
        studio = args.studio_root.resolve(strict=True)
        timestamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')
        output_folder = 'uvh26-shadow' if args.shadow else 'uvh26'
        destination = (args.output_dir or ROOT / 'output/vision' / output_folder / args.run_id / timestamp).resolve()
        if destination.is_relative_to(studio):
            raise ValueError('Benchmark output must be outside the Studio data directory')
        if destination.exists():
            raise FileExistsError(f'Benchmark output already exists: {destination}')
        evidence = load_evidence(studio / 'runs' / args.run_id, studio / 'data/recording-reports' / args.run_id,
                                 shadow=args.shadow)
        reference = (load_reference(args.reference_csv.resolve(strict=True), evidence.baseline)
                     if args.reference_csv else None)

        # Initialize PyAV before importing the Windows CUDA runtime.
        import av

        from study_classification.uvh26_detector import create_detector
        from study_classification.uvh26_matching import matching_policy

        print(f'Loaded {len(evidence.baseline)} saved motor tracks from {len(evidence.clocks)} native frames.', flush=True)
        started = perf_counter()
        detector = create_detector(ROOT, args.device)
        ready = perf_counter()
        if args.shadow:
            summary = evaluate_shadow(evidence, detector, destination, recovery_frames=recovery_frames,
                                      reference=reference, model_load_seconds=ready - started,
                                      time_production=args.measure_production)
            print(json.dumps(summary['counts'], indent=2), flush=True)
            print(f'Wrote shadow comparison to {destination}', flush=True)
            return 0
        batch_size = args.batch_size or 8
        rows, sampled = run_inference(evidence, detector, batch_size=batch_size)
        seconds = perf_counter() - ready
        summary = compare_results(evidence.baseline, rows)
        flags = (review_flag(saved['observed_label'], result['study_class'])
                 for saved, result in zip(evidence.baseline, rows, strict=True))
        summary.update(run_id=args.run_id, source_sha256=evidence.run['input_sha256'],
                       source_frames=len(evidence.clocks), source_elapsed_us=evidence.source['last_elapsed_us'],
                       source_dimensions=[evidence.source['source_width'], evidence.source['source_height']],
                       scored_frames=sampled, pyav_version=av.__version__, batch_size=batch_size,
                       model_load_seconds=round(ready - started, 2), decode_and_inference_seconds=round(seconds, 2),
                       tinyclip_receipt_sha256=evidence.baseline_digest, tinyclip=evidence.baseline_metadata,
                       observed_index_receipt_sha256=evidence.index_receipt_digest,
                       uvh26=detector.provenance, matching_policy=matching_policy(),
                       uvh26_review_flags=dict(Counter(flag for flag in flags if flag)),
                       uvh26_reasons=dict(Counter(row['reason'] for row in rows)))
        write_results(destination, evidence, rows, summary)
        print(json.dumps(summary['counts'], indent=2), flush=True)
        print(f'Completed {sampled} exact source frames in {seconds:.1f}s. Results: {destination}', flush=True)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, ImportError, csv.Error) as error:
        parser.exit(1, f'UVH-26 benchmark failed: {error}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
