"""Classify the saved motor tracks of a sealed recording with UVH-26."""
from collections import defaultdict
from contextlib import closing
from importlib import import_module
import math
import os
from pathlib import Path
from time import perf_counter

from . import CLASS_ORDER, recording_visual_classification as pilot, visual_pilot_crops as crops
from .uvh26_detector import ANNOTATION_REVISION, ASSETS, CHECKPOINT, MODEL_ID, MODEL_REVISION, UPSTREAM_REVISION
from .uvh26_matching import classify_track, match_frame, matching_policy
from .visual_pilot_crops import UVH26_QUERY_RECORDING_POLICY, UVH26_RECORDING_POLICIES, UVH26_REVISED_RECORDING_POLICY


UVH26_RECEIPT_NAME = pilot.UVH26_RECEIPT_NAME
UVH26_POLICY_ID = 'uvh26_saved_track_v1'
UVH26_MODEL = {'model_id': MODEL_ID, 'checkpoint': CHECKPOINT, 'model_revision': MODEL_REVISION,
               'checkpoint_sha256': ASSETS[CHECKPOINT][1], 'upstream_revision': UPSTREAM_REVISION,
               'annotation_revision': ANNOTATION_REVISION}
UVH26_REASONS = {**dict.fromkeys(CLASS_ORDER, frozenset({'consistent_track_votes'})),
                 'UNKNOWN': frozenset({'no_matched_views', 'unmapped_vehicle_type', 'insufficient_independent_views',
                                       'conflicting_study_classes', 'insufficient_agreeing_views',
                                       'insufficient_support_span', 'motorcycle_family_conflict',
                                       'car_to_heavy_vehicle'})}


def uvh26_policy():
    return {'policy_id': UVH26_POLICY_ID, 'matching': matching_policy()}


def uvh26_review_flag(observed_label, study_class):
    if study_class == 'UNKNOWN':
        return None
    if (study_class == 'MC') != (observed_label == 'motorcycle'):
        return 'motorcycle_family_conflict'
    if observed_label == 'car' and study_class == 'HV':
        return 'car_to_heavy_vehicle'
    return None


def _is_observed(confirmed, detected):
    return confirmed is True and detected is True


def _has_area(box):
    return box[0] < box[2] and box[1] < box[3]


def _frame_plan(trajectory, source, references, motor, cancelled):
    first_hits, clocks, wanted = {}, [], {}
    for pts, _, offset, objects in crops._projection_frames(trajectory, source, cancelled):
        clocks.append(pts)
        seen = set()
        for key, _, box, confirmed, detected in objects:
            if not _is_observed(confirmed, detected):
                continue
            if key in seen or key not in references:
                raise ValueError('Observed trajectory has repeated or unbound saved tracks')
            seen.add(key)
            first_hits.setdefault(key, math.floor(offset * 1_000_000))
            if key in motor and _has_area(box):
                wanted[pts] = (pts,)
    return clocks, wanted, first_hits


def _detector(repo_root, device, factory):
    try:
        # Load PyAV ahead of Torch so both runtimes can initialize on Windows.
        import_module('av')
        if factory is None:
            from .uvh26_detector import create_detector

            factory = create_detector
        detector = factory(repo_root, device)
        expected = {'model': f'{MODEL_ID}/{CHECKPOINT}', 'device': device, 'model_revision': MODEL_REVISION,
                    'checkpoint_sha256': ASSETS[CHECKPOINT][1], 'rtdetr_revision': UPSTREAM_REVISION,
                    'annotation_revision': ANNOTATION_REVISION}
        if any(detector.provenance.get(key) != value for key, value in expected.items()):
            raise ValueError('Loaded detector differs from the pinned UVH-26 model or requested device')
    except InterruptedError:
        raise
    except Exception as error:
        raise pilot.PilotModelError('UVH-26 detector could not start') from error
    return detector


def _score(media, trajectory, detector, wanted, clocks, motor, run, source, fingerprint, cancelled):
    import numpy as np

    observations, images, pending = defaultdict(list), [], []
    native_pixels = source['source_width'] * source['source_height']
    batch_size = max(1, min(8, pilot.SCORE_BATCH_PIXELS // native_pixels))
    view_separation_us = matching_policy()['min_view_separation_us']

    def flush():
        if not images:
            return
        crops._check_cancelled(cancelled)
        try:
            predictions = detector.predict(images)
            for (elapsed, boxes), detections in zip(pending, predictions, strict=True):
                for source_id, match in match_frame(boxes, detections).items():
                    if source_id in motor:
                        views = observations[source_id]
                        # Keep the same first independent views as classify_track, without retaining adjacent frames.
                        if not views or elapsed - views[-1][0] >= view_separation_us:
                            views.append((elapsed, match))
        except InterruptedError:
            raise
        except Exception as error:
            raise pilot.PilotModelError('UVH-26 scoring did not complete') from error
        images.clear()
        pending.clear()

    # Stream the verified trajectory a second time alongside the native frames.
    # A long recording requires only its PTS index and the current RGB batch in memory.
    with closing(crops._projection_frames(trajectory, source, cancelled)) as frames:
        def visit(pts, image):
            for frame_pts, elapsed, _, objects in frames:
                if frame_pts >= pts:
                    if frame_pts != pts:
                        break
                    boxes = {key: box for key, _, box, confirmed, detected in objects
                             if _is_observed(confirmed, detected) and _has_area(box)}
                    pending.append((elapsed, boxes))
                    images.append(np.asarray(image))
                    if len(images) == batch_size:
                        flush()
                    return
            raise ValueError('Native inference frame has no matching saved trajectory PTS')

        crops._visit_native_crops(media, wanted, clocks, run, source, fingerprint, visit, cancelled=cancelled)
        for _ in frames:
            pass  # Exhaust the verifier even when the last frame had no observed motor tracks.
    flush()
    return observations


def track_decisions(motor, observations):
    rows = []
    for source_id, track in motor.items():
        decision = classify_track(observations.get(source_id, ()))
        study_class, reason = decision['study_class'], decision['reason']
        review = uvh26_review_flag(track['observed_label'], study_class)
        if review:
            study_class, reason = 'UNKNOWN', review
        rows.append({'source_track_id': source_id, 'track_id': track['track_id'],
                     'study_class': study_class, 'reason': reason})
    return rows


def run_observed_uvh26(run_directory, trajectory, facts, repo_root, *, device='cuda', cancelled=None,
                       detector_factory=None):
    """Publish one result for every admitted saved motor track after verified inference."""
    if device not in ('cuda', 'cpu'):
        raise ValueError('Unsupported UVH-26 device')
    crops._check_cancelled(cancelled)
    run_directory, trajectory = (Path(os.path.abspath(path)) for path in (run_directory, trajectory))
    run, source, fingerprint, tracks, references, scope, observed_sha = pilot._observed_inputs(
        run_directory, trajectory, facts)
    evidence = {'projection_id': trajectory.stem, 'trajectory_sha256': source['trajectory_sha256'],
                'raw_log_sha256': source['raw_log_sha256']}
    recording_policy = run.get('recording_pilot_policy')
    if (recording_policy not in UVH26_RECORDING_POLICIES or facts.get('classification_evidence') != evidence
            or run.get('worker_trace_sha256', evidence['raw_log_sha256']) != evidence['raw_log_sha256']):
        raise ValueError('UVH-26 observation evidence or policy differs from the sealed recording')
    revised = recording_policy == UVH26_REVISED_RECORDING_POLICY
    version, filename = {'uvh26': (3, UVH26_RECEIPT_NAME),
                         UVH26_QUERY_RECORDING_POLICY: (4, pilot.UVH26_QUERY_RECEIPT_NAME),
                         UVH26_REVISED_RECORDING_POLICY: (5, pilot.UVH26_REVISED_RECEIPT_NAME)}[recording_policy]
    output = pilot._available_output(trajectory.parent.parent, filename)
    index_digest = pilot._index_binding(trajectory, source, fingerprint)
    motor = {key: row for key, row in sorted(tracks.items()) if row['observed_label'] in pilot.MOTOR_LABELS}
    clocks, wanted, first_hits = _frame_plan(trajectory, source, references, motor, cancelled)
    pilot._verify_facts(tracks, first_hits, scope, observed_sha, index_digest, len(clocks))

    crops._check_cancelled(cancelled)
    started = perf_counter()
    detector = _detector(Path(repo_root), device, detector_factory)
    media = run_directory / 'retained-input.mp4'
    if version >= 4:
        from .uvh26_shadow import query_aware_policy, score_shadow

        model_load_ms = round((perf_counter() - started) * 1000)
        result = score_shadow(media=media, trajectory=trajectory, source=source, run=run,
                              fingerprint=fingerprint, tracks=motor, detector=detector, cancelled=cancelled,
                              revised=revised)
        policy = query_aware_policy(production=True, revised=revised)
        if result.policy != query_aware_policy(revised=revised) or result.eligible_frames != len(wanted):
            raise ValueError('Query-aware classification differs from the sealed observations or policy')
        payload = pilot._payload(run, fingerprint, scope, observed_sha, result.rows, version)
        payload['processing'] = {'first_frames': result.first_frames, 'recovery_frames': result.recovery_frames,
                                 'recovery_tracks': result.recovery_tracks, 'model_load_ms': model_load_ms,
                                 'first_ms': round(result.first_seconds * 1000),
                                 'recovery_ms': round(result.recovery_seconds * 1000)}
    else:
        policy = uvh26_policy()
        observations = _score(media, trajectory, detector, wanted, clocks, motor, run, source, fingerprint, cancelled)
        rows = track_decisions(motor, observations)
        if uvh26_policy() != policy:
            raise ValueError('UVH-26 matching policy changed during scoring')
        payload = pilot._payload(run, fingerprint, scope, observed_sha, rows, 3)
    payload.update(model={**UVH26_MODEL, 'device': device}, policy=policy, evidence=evidence)
    crops._check_cancelled(cancelled)
    return pilot._publish(output, payload)
