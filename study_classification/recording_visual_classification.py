"""Run the local TinyCLIP pilot on verified whole-recording evidence."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import UUID

from . import visual_pilot_crops as crops
from .visual_pilot import MODEL_ID, MODEL_REVISION, MODEL_SHA256, TinyClipScorer, classify_manifest


RECEIPT_NAME = 'automatic-classification-v1.json'
ADAPTIVE_RECEIPT_NAME = 'automatic-classification-v2.json'
UVH26_RECEIPT_NAME = 'automatic-classification-v3.json'
UVH26_QUERY_RECEIPT_NAME = 'automatic-classification-v4.json'
UVH26_REVISED_RECEIPT_NAME = 'automatic-classification-v5.json'
ZERO_SHOT_RECEIPT_NAME = 'automatic-classification-v6.json'
LEGACY_POLICY = 'legacy'
ADAPTIVE_POLICY = 'adaptive'
_PUBLISH_LOCK = '.automatic-classification.lock'
MOTOR_LABELS = frozenset(('car', 'truck', 'bus', 'motorcycle'))
FACTS_MODE = 'observed_v1'
MINUTE_US = 60_000_000
MAX_MOTOR_TRACKS = 2_000
MAX_FRAMES = 250_000  # Same ceiling as saved recording playback.
MAX_ELAPSED_US = 30 * MINUTE_US
MAX_MEDIA_BYTES = 5_000_000_000  # Same ceiling as retained recording imports.
MAX_CROP_PIXELS = 400_000_000
MAX_FACTS_BYTES = 16 * 1024 * 1024
SCORE_BATCH_TRACKS = 32
SCORE_BATCH_IMAGES = 32
SCORE_BATCH_PIXELS = 8 * 1024 * 1024
MAX_ADAPTIVE_SCORED_VIEWS = 48_000
MAX_ADAPTIVE_CROP_PIXELS = 1_000_000_000
_INTEGRITY_ERRORS = {'missing_crop', 'crop_integrity_mismatch', 'undecodable_crop'}
_ADAPTIVE_SOURCE_SHA256 = {
    'selector_sha256': '12b06daea0fdc911fe83bdf32a3c6a747bc29e9988e9d236b237e0b0d79f8314',
    'specialist_sha256': 'ec5baf4fcb04b631b9974faa868a974f9b9123c9ab0a0cba9447afa6f6d87d94',
    'visual_pilot_sha256': '4cb58eb6b4f4611eebe9a401d77d4b233f2613ccea34db23efc699e98e8fa22b',
}


class PilotUnsupported(ValueError):
    """The whole run exceeds this pilot's supported evidence or workload."""


class PilotModelError(RuntimeError):
    """Scoring could not finish and no classification result was published."""


def _check_limits(run, scope, source, motor_count):
    retention = run['retention']
    duration_seconds = retention.get('duration_seconds')
    if (motor_count > MAX_MOTOR_TRACKS or source['frames'] > MAX_FRAMES
            or scope['observed_end_us'] > MAX_ELAPSED_US or retention['bytes'] > MAX_MEDIA_BYTES
            or (duration_seconds is not None and duration_seconds > MAX_ELAPSED_US / 1_000_000)):
        raise PilotUnsupported('The recording exceeds the local visual classification pilot bounds')


def _index_binding(trajectory, source, fingerprint):
    index_path = trajectory.parent.parent / 'observed-facts-v1'
    index_receipt, index_receipt_sha = crops._json(index_path / 'receipt.json')
    binding = {'mode': FACTS_MODE, 'projection_id': trajectory.stem,
               'trajectory_sha256': source['trajectory_sha256'], **fingerprint['run_receipts']}
    if (index_receipt['binding'] != binding
            or hashlib.sha256(crops._read(index_path / 'index.sqlite3', 96 * 1024 * 1024)).hexdigest()
            != index_receipt['index_sha256']):
        raise ValueError('Observed facts index failed its source binding or immutable receipt')
    return index_receipt_sha


def _whole_scope(run, source):
    return {'start_us': 0, 'end_us': source['last_elapsed_us'] + 1,
            'observed_end_us': source['last_elapsed_us'], 'whole': True, 'partial': run['state'] == 'stopped'}


def _step_one(run, trajectory, track_job, tracks, source, fingerprint, report_sha):
    manifest, manifest_sha = crops._json(track_job / 'files' / 'manifest.json')
    job, _ = crops._json(track_job / 'job.json')
    scope, provenance = manifest['scope'], manifest['provenance']
    observed_sha = provenance.get('observed_facts_sha256')
    if (manifest_sha != report_sha or crops._artifact(job, 'manifest.json')['sha256'] != manifest_sha
            or job.get('facts_mode') != FACTS_MODE or provenance.get('facts_mode') != FACTS_MODE
            or not isinstance(observed_sha, str) or not observed_sha
            or job.get('observed_facts_sha256') != observed_sha
            or scope != _whole_scope(run, source)
            or (job.get('start_us'), job.get('end_us')) != (scope['start_us'], scope['end_us'])
            or job.get('summary') != manifest['summary']):
        raise PilotUnsupported('A completed, sealed whole-run observed facts report is required')
    motor_count = sum(track['observed_label'] in MOTOR_LABELS for track in tracks.values())
    _check_limits(run, scope, source, motor_count)
    if (manifest['summary']['motor_vehicle_tracks'] != motor_count
            or manifest['summary']['observed_frames'] != source['frames']):
        raise ValueError('Step 1 summary does not reconcile to its track and frame population')
    if trajectory.parent != track_job.parent / 'trajectory-cache':
        raise ValueError('Trajectory does not belong to the Step 1 report run')
    return scope, observed_sha, _index_binding(trajectory, source, fingerprint)


def _tracks_from_facts(rows):
    tracks, ids = {}, set()
    for row in rows:
        source_id, track_id = row['source_track_id'], row['track_id']
        if (type(source_id) is not int or source_id <= 0 or source_id in tracks
                or type(track_id) is not str or str(UUID(track_id)) != track_id or track_id in ids):
            raise ValueError('Saved observed track identity is repeated or not canonical')
        ids.add(track_id)
        tracks[source_id] = {'track_id': track_id, **{name: row[name] for name in crops._PROOF}}
    return tracks


def _observed_inputs(run_directory, trajectory, facts):
    run, receipts = crops._sealed_run(run_directory)
    observed_sha = facts.get('observed_facts_sha256')
    if (trajectory.parent.name != 'trajectory-cache' or trajectory.parent.parent.name != run['run_id']
            or facts.get('facts_mode') != FACTS_MODE or facts.get('run_id') != run['run_id']
            or not isinstance(observed_sha, str) or not observed_sha):
        raise ValueError('Observed facts differ from the sealed recording')
    tracks = _tracks_from_facts(facts['tracks'])
    references = _tracks_from_facts(facts['reference_tracks']) if 'reference_tracks' in facts else tracks
    if len(references) != run['persisted_tracks'] or any(references.get(key) != row for key, row in tracks.items()):
        raise ValueError('Observed facts do not reconcile to the persisted track population')
    source, fingerprint = crops._sealed_projection(trajectory, run, receipts, references)
    scope = facts['scope']
    if scope != _whole_scope(run, source):
        raise PilotUnsupported('Whole-recording observed facts are required for classification')
    motor_count = sum(row['observed_label'] in MOTOR_LABELS for row in tracks.values())
    _check_limits(run, scope, source, motor_count)
    if (facts['summary']['motor_vehicle_tracks'] != motor_count
            or facts['summary']['observed_frames'] != source['frames']
            or facts['summary']['selected_tracks'] != len(tracks)):
        raise ValueError('Observed facts summary does not reconcile to the track and frame population')
    return run, source, fingerprint, tracks, references, scope, observed_sha


def _verify_facts(tracks, first_hits, scope, observed_sha, index_receipt_sha, frames):
    if first_hits.keys() != tracks.keys() or any(not 0 <= stamp < scope['end_us'] for stamp in first_hits.values()):
        raise ValueError('Step 1 tracks do not match the exact admitted trajectory observations')
    starts = Counter(stamp // MINUTE_US for stamp in first_hits.values())
    motor_starts = Counter(stamp // MINUTE_US for source, stamp in first_hits.items()
                           if tracks[source]['observed_label'] in MOTOR_LABELS)
    intervals = [{'start_us': index * MINUTE_US, 'end_us': min(scope['end_us'], (index + 1) * MINUTE_US),
                  'track_starts': starts[index], 'motor_vehicle_track_starts': motor_starts[index]}
                 for index in range((scope['end_us'] - 1) // MINUTE_US + 1)]
    rows = [[track['track_id'], source, track['observed_label'], track['first_seen_us'], track['last_seen_us'],
             track['first_frame_id'], track['last_frame_id'], track['observation_count'], False, first_hits[source]]
            for source, track in sorted(tracks.items())]
    evidence = {'mode': FACTS_MODE, 'index_receipt_sha256': index_receipt_sha, 'scope': scope,
                'observed_frames': frames, 'intervals': intervals, 'tracks': rows}
    if hashlib.sha256(crops._canonical(evidence)).hexdigest() != observed_sha:
        raise ValueError('Reconstructed observed facts differ from the completed Step 1 report')


def _crop_rows(tracks, observations, source):
    width, height = source['source_width'], source['source_height']
    pixels = 0
    rows = []
    for source_id, track in sorted(tracks.items()):
        if track['observed_label'] not in MOTOR_LABELS:
            continue
        views = []
        for view in crops._three_views(observations.get(source_id, ())):
            bounds = crops._bounds(view.box, width, height)
            pixels += (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])
            views.append({'path': f'{source_id}/view-{len(views) + 1}.png', 'pts': view.pts, 'bounds_px': bounds})
        rows.append({'track_id': track['track_id'], 'source_track_id': source_id, 'crops': views})
    if pixels > MAX_CROP_PIXELS:
        raise PilotUnsupported('Eligible visual evidence exceeds the offline crop workload bound')
    return rows


def _score(rows, stage, model_dir, threads, scorer_factory, cancelled):
    try:
        crops._check_cancelled(cancelled)
        scorer = scorer_factory(model_dir, threads=threads)
        suggestions = []
        for offset in range(0, len(rows), SCORE_BATCH_TRACKS):
            crops._check_cancelled(cancelled)
            batch = classify_manifest(rows[offset:offset + SCORE_BATCH_TRACKS], crops_root=stage, scorer=scorer)
            suggestions.extend(batch['tracks'])
    except InterruptedError:
        raise
    except Exception as error:
        raise PilotModelError('TinyCLIP runtime did not complete this run') from error
    classifications = []
    for track in suggestions:
        if any(view.get('reason') in _INTEGRITY_ERRORS for view in track['views']):
            raise ValueError('Locally generated crop failed its integrity checks')
        classifications.append({'track_id': track['track_id'], 'source_track_id': track['source_track_id'],
                                'study_class': track['suggested_class'] or 'UNKNOWN', 'reason': track['reason']})
    return classifications


def _adaptive_policy():
    from . import automatic_vehicle_crops as adaptive, specialist_visual_pilot as specialist, visual_pilot as visual

    modules = dict(zip(_ADAPTIVE_SOURCE_SHA256, (adaptive, specialist, visual), strict=True))
    digests = {key: hashlib.sha256(crops._read(Path(module.__file__), 128 * 1024)).hexdigest()
               for key, module in modules.items()}
    if digests != _ADAPTIVE_SOURCE_SHA256:
        raise PilotUnsupported('The local adaptive classifier sources differ from its pinned policy version')
    return {'policy_id': adaptive.POLICY_ID, 'specialist_policy_id': specialist.POLICY_ID, **digests,
            'band_us': crops.ADAPTIVE_BAND_US, 'max_crops_per_track': adaptive.MAX_CANDIDATE_VIEWS}


def _scorable_adaptive_views(motor, sampled):
    from .automatic_vehicle_crops import MAX_BODY_OVERLAP, MAX_MOTORCYCLE_OVERLAP

    rows, count, pixels = {}, 0, 0
    for source_id, track in motor.items():
        # Same-class observed evidence is already verified. These bounds match the
        # selector, so scoring a rejected view cannot change its decision.
        threshold = MAX_MOTORCYCLE_OVERLAP if track['observed_label'] == 'motorcycle' else MAX_BODY_OVERLAP
        views = [view for view in sampled.get(source_id, ())
                 if not view['boundary'] and view['overlap_fraction'] <= threshold]
        count += len(views)
        pixels += sum(view['width_px'] * view['height_px'] for view in views)
        if count > MAX_ADAPTIVE_SCORED_VIEWS or pixels > MAX_ADAPTIVE_CROP_PIXELS:
            raise PilotUnsupported('Eligible adaptive crops exceed the local CPU classification workload bound')
        rows[source_id] = views
    return rows


def _score_adaptive(media, rows, observations, clocks, run, source, fingerprint, model_dir, threads,
                    scorer_factory, cancelled):
    from .automatic_vehicle_crops import select_and_classify

    crops._check_cancelled(cancelled)
    try:
        scorer = scorer_factory(model_dir, threads=threads)
        expected_model = {'id': MODEL_ID, 'revision': MODEL_REVISION, 'weights_sha256': MODEL_SHA256}
        if any(scorer.runtime.get(key) != value for key, value in expected_model.items()):
            raise ValueError('Loaded specialist model differs from the pinned model')
    except (InterruptedError, PilotUnsupported):
        raise
    except Exception as error:
        raise PilotModelError('TinyCLIP specialist could not start') from error

    wanted, scored, remaining, decisions = defaultdict(list), defaultdict(list), {}, {}
    for source_id, views in rows.items():
        remaining[source_id] = len(views)
        for spec in views:
            wanted[spec['pts']].append((source_id, spec))

    pending, pending_pixels = [], 0

    def flush():
        nonlocal pending_pixels
        if not pending:
            return
        crops._check_cancelled(cancelled)
        try:
            scores = scorer.score([image for _, _, image in pending])
            if type(scores) is not list or len(scores) != len(pending):
                raise ValueError('Classifier batch did not return one result per crop')
            for (source_id, spec, _), score in zip(pending, scores, strict=True):
                if type(score) is not dict or not score:
                    raise ValueError('Classifier crop scores are invalid')
                # The selector validates finite candidate scores and admitted crop metadata.
                scored[source_id].append({**spec, 'scores': score})
                remaining[source_id] -= 1
                if remaining[source_id] == 0:
                    decisions[source_id] = select_and_classify(scored.pop(source_id), observations.get(source_id, ()))
        except InterruptedError:
            raise
        except Exception as error:
            raise PilotModelError('TinyCLIP specialist did not complete this run') from error
        finally:
            for _, _, image in pending:
                image.close()
            pending.clear()
            pending_pixels = 0

    def visit(item, native_image):
        nonlocal pending_pixels
        source_id, spec = item
        dimensions = (spec['width_px'], spec['height_px'])
        pixel_count = dimensions[0] * dimensions[1]
        if pending_pixels + pixel_count > SCORE_BATCH_PIXELS:
            flush()
        image = native_image.crop(spec['bounds_px'])
        try:
            crops._require(image.size == dimensions, 'Native crop differs from the admitted crop dimensions')
            spec['crop_pixels_sha256'] = hashlib.sha256(image.tobytes()).hexdigest()
            pending.append((source_id, spec, image))
        except BaseException:
            image.close()
            raise
        pending_pixels += pixel_count
        if len(pending) == SCORE_BATCH_IMAGES or pending_pixels >= SCORE_BATCH_PIXELS:
            flush()

    try:
        crops._visit_native_crops(media, wanted, clocks, run, source, fingerprint, visit, cancelled=cancelled)
        flush()
    finally:
        for _, _, image in pending:
            image.close()
    crops._require(not any(remaining.values()), 'Native scoring ended before all selected crops completed')
    return decisions


@contextmanager
def _publication_guard(directory):
    # A persistent, empty lock path permits an OS lock to recover on process exit.
    path = directory / _PUBLISH_LOCK
    if os.path.lexists(path):
        crops._owned(path)
    with path.open('a+b') as handle:
        signature = crops._signature(os.fstat(handle.fileno()))
        crops._require(signature[:4] == crops._owned(path)[:4], 'Publication lock is not an owned artifact')
        if os.name == 'nt':
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _publish(path, payload):
    receipt = {'payload': payload, 'payload_sha256': hashlib.sha256(crops._canonical(payload)).hexdigest()}
    _available_output(path.parent, path.name)
    with _publication_guard(path.parent):
        _available_output(path.parent, path.name)
        with NamedTemporaryFile(dir=path.parent, prefix='.automatic-classification-', delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(crops._canonical(receipt) + b'\n')
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                os.link(temporary, path)
            finally:
                handle.close()
                temporary.unlink()
    return receipt


def _available_output(directory, name=RECEIPT_NAME):
    crops._owned(directory, directory=True)
    if any(os.path.lexists(directory / filename) for filename in
           (RECEIPT_NAME, ADAPTIVE_RECEIPT_NAME, UVH26_RECEIPT_NAME, UVH26_QUERY_RECEIPT_NAME,
            UVH26_REVISED_RECEIPT_NAME, ZERO_SHOT_RECEIPT_NAME)):
        raise FileExistsError('A saved automatic classification receipt already exists')
    return directory / name


def _payload(run, fingerprint, scope, observed_sha, rows, version):
    return {'schema_version': version, 'run_id': run['run_id'], 'session_id': run['session_id'],
            'input_sha256': run['input_sha256'], 'run_manifest_sha256': fingerprint['run_receipts']['run_manifest_sha256'],
            'final_status_sha256': fingerprint['run_receipts']['final_status_sha256'],
            'observed_facts_sha256': observed_sha, 'scope': {key: scope[key] for key in ('start_us', 'end_us')},
            'model': {'model_id': MODEL_ID, 'weights_sha256': MODEL_SHA256}, 'rows': rows}


def _classify_recording(run_directory, trajectory, output, model_dir, *, run, tracks, references, source,
                        fingerprint, scope, observed_sha, index_receipt_sha, threads, scorer_factory, cancelled):
    first_hits = {}
    clocks, observations = crops._candidate_views(trajectory, source, references, labels=MOTOR_LABELS,
                                                 first_hits=first_hits, cancelled=cancelled)
    _verify_facts(tracks, first_hits, scope, observed_sha, index_receipt_sha, len(clocks))
    rows = _crop_rows(tracks, observations, source)
    with TemporaryDirectory() as work:
        stage = Path(work)
        crops._decode_crops(run_directory / 'retained-input.mp4', stage, rows, clocks, run, source, fingerprint,
                            cancelled=cancelled, png_level=1)
        classifications = _score(rows, stage, model_dir, threads, scorer_factory, cancelled)
    crops._check_cancelled(cancelled)
    return _publish(output, _payload(run, fingerprint, scope, observed_sha, classifications, 1))


def _classify_adaptive_recording(run_directory, trajectory, output, model_dir, *, run, tracks, references, source,
                                 fingerprint, scope, observed_sha, index_receipt_sha, threads, scorer_factory, cancelled):
    from .recording_observed_confidence import iter_observed_detector_frames
    from .specialist_visual_pilot import create_scorer

    crops._check_cancelled(cancelled)
    policy = _adaptive_policy()
    first_hits = {}
    with closing(iter_observed_detector_frames(run_directory, run, source, fingerprint, cancelled=cancelled)) as detector:
        clocks, views, observations = crops._adaptive_candidate_views(
            trajectory, source, references, detector, labels=MOTOR_LABELS, first_hits=first_hits, cancelled=cancelled)
    _verify_facts(tracks, first_hits, scope, observed_sha, index_receipt_sha, len(clocks))
    motor = {key: row for key, row in sorted(tracks.items()) if row['observed_label'] in MOTOR_LABELS}
    rows = _scorable_adaptive_views(motor, views)
    decisions = _score_adaptive(run_directory / 'retained-input.mp4', rows, observations, clocks, run,
                                source, fingerprint, model_dir, threads,
                                scorer_factory or create_scorer, cancelled)
    classifications = []
    for source_id, track in motor.items():
        decision = decisions.get(source_id)
        classifications.append({'source_track_id': source_id, 'track_id': track['track_id'],
                                'study_class': decision['class'] if decision else 'UNKNOWN',
                                'reason': decision['reason'] if decision else 'insufficient_coherent_evidence'})
    if _adaptive_policy() != policy:
        raise ValueError('The adaptive classifier policy changed during scoring')
    payload = _payload(run, fingerprint, scope, observed_sha, classifications, 2)
    payload['model']['revision'] = MODEL_REVISION
    payload['policy'] = policy
    payload['evidence'] = {'projection_id': trajectory.stem, 'trajectory_sha256': source['trajectory_sha256'],
                           'raw_log_sha256': source['raw_log_sha256']}
    crops._check_cancelled(cancelled)
    return _publish(output, payload)


def run_pilot(run_directory, trajectory, track_job, model_dir, *, threads=4, scorer_factory=TinyClipScorer):
    """Verify an existing export and publish its exploratory pilot receipt once."""
    run_directory, trajectory, track_job = (Path(os.path.abspath(path))
                                            for path in (run_directory, trajectory, track_job))
    output = _available_output(track_job.parent)
    run, tracks, source, fingerprint, report_sha = crops._sealed_inputs(run_directory, trajectory, track_job)
    if run.get('recording_pilot_policy') in crops.UVH26_RECORDING_POLICIES:
        raise PilotUnsupported('This recording requires UVH-26 classification')
    if run.get('recording_pilot_policy') in crops.ZERO_SHOT_RECORDING_POLICIES:
        raise PilotUnsupported('This recording requires zero-shot classification')
    scope, observed_sha, index_receipt_sha = _step_one(run, trajectory, track_job, tracks, source, fingerprint, report_sha)
    return _classify_recording(run_directory, trajectory, output, model_dir, run=run, tracks=tracks,
                               references=tracks, source=source, fingerprint=fingerprint, scope=scope,
                               observed_sha=observed_sha, index_receipt_sha=index_receipt_sha,
                               threads=threads, scorer_factory=scorer_factory, cancelled=None)


def run_observed_pilot(run_directory, trajectory, facts, model_dir, *, threads=4, cancelled=None,
                       scorer_factory=None, policy=LEGACY_POLICY):
    """Publish exploratory results from a sealed snapshot without creating a report job."""
    if policy not in (LEGACY_POLICY, ADAPTIVE_POLICY):
        raise ValueError('Unknown observed recording classification policy')
    run_directory, trajectory = (Path(os.path.abspath(path)) for path in (run_directory, trajectory))
    adaptive = policy == ADAPTIVE_POLICY
    output = _available_output(trajectory.parent.parent, ADAPTIVE_RECEIPT_NAME if adaptive else RECEIPT_NAME)
    run, source, fingerprint, tracks, references, scope, observed_sha = _observed_inputs(run_directory, trajectory, facts)
    if run.get('recording_pilot_policy') in crops.UVH26_RECORDING_POLICIES:
        raise PilotUnsupported('This recording requires UVH-26 classification')
    if run.get('recording_pilot_policy') in crops.ZERO_SHOT_RECORDING_POLICIES:
        raise PilotUnsupported('This recording requires zero-shot classification')
    index_receipt_sha = _index_binding(trajectory, source, fingerprint)
    classify = _classify_adaptive_recording if adaptive else _classify_recording
    return classify(run_directory, trajectory, output, model_dir, run=run, tracks=tracks,
                    references=references, source=source, fingerprint=fingerprint, scope=scope,
                    observed_sha=observed_sha, index_receipt_sha=index_receipt_sha, threads=threads,
                    scorer_factory=scorer_factory if adaptive else scorer_factory or TinyClipScorer, cancelled=cancelled)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('run-directory', 'trajectory', 'model-dir'):
        parser.add_argument(f'--{name}', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--track-job', type=Path)
    mode.add_argument('--facts-file', type=Path)
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--policy', choices=(LEGACY_POLICY, ADAPTIVE_POLICY), default=LEGACY_POLICY)
    args = parser.parse_args(argv)
    if args.policy == ADAPTIVE_POLICY and args.facts_file is None:
        parser.error('--policy adaptive requires --facts-file')
    try:
        if args.facts_file is not None:
            facts = json.loads(crops._read(Path(os.path.abspath(args.facts_file)), MAX_FACTS_BYTES))
            receipt = run_observed_pilot(args.run_directory, args.trajectory, facts, args.model_dir,
                                         threads=args.threads, policy=args.policy)
        else:
            receipt = run_pilot(args.run_directory, args.trajectory, args.track_job, args.model_dir, threads=args.threads)
    except PilotUnsupported as error:
        parser.exit(2, f'unsupported: {error}\n')
    except PilotModelError as error:
        parser.exit(3, f'model_failed: {error} ({error.__cause__})\n')
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f'evidence_or_publication_failed: {error}\n')
    counts = Counter(row['study_class'] for row in receipt['payload']['rows'])
    print(f'Published {len(receipt["payload"]["rows"])} exploratory motor-track results: {dict(sorted(counts.items()))}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
