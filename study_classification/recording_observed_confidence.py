"""Read exact observed detector confidence from a sealed recording worker trace."""

import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re

from study_classification import visual_pilot_crops as crops


_LABELS = frozenset({'car', 'truck', 'bus', 'motorcycle', 'bicycle', 'person'})
_MAX_OBJECTS = 512
_ADAPTIVE_TRACKER = {'algorithm': 'motion_v2', 'min_confidence': .27, 'min_hits': 3,
                     'max_lost_seconds': 1.5, 'confirmed_relative_center_limit': .75}
_CUDA_EXECUTION = {'runtime_backend': 'onnxruntime', 'requested_device': 'cuda',
                   'execution_provider': 'CUDAExecutionProvider', 'device': 'cuda:0', 'use_tf32': 0}


def _matches_sealed_runtime(run, ready):
    if 'fallback_reason' not in ready or ready['fallback_reason'] is not None:
        return False
    if 'recording_execution_profile' not in run:
        return (ready.get('device') == ready.get('requested_device') == 'cpu'
                and ready.get('runtime_backend') == 'openvino' and ready.get('execution_provider') == 'OpenVINOCPU')
    profile = run['recording_execution_profile']
    if type(profile) is not dict or profile.keys() != _CUDA_EXECUTION.keys() | {'runtime_manifest_sha256'}:
        return False
    manifest = profile['runtime_manifest_sha256']
    return (type(manifest) is str and re.fullmatch('[0-9a-f]{64}', manifest) is not None
            and type(profile['use_tf32']) is int and type(ready.get('use_tf32')) is int
            and all(profile.get(key) == value for key, value in _CUDA_EXECUTION.items())
            and all(ready.get(key) == value for key, value in profile.items()))


def _observations(row, prefix):
    objects = row['objects']
    crops._require(type(objects) is list and len(objects) <= _MAX_OBJECTS,
                   'Observed recording frame exceeds the tracker object limit')
    result = {}
    for item in objects:
        identity = item['track_id']
        crops._require(type(identity) is str and identity.startswith(prefix),
                       'Observed track identity belongs to a different recording session')
        suffix = identity[len(prefix):]
        crops._require(0 < len(suffix) <= 19 and suffix.isascii() and suffix.isdecimal()
                       and not suffix.startswith('0'), 'Invalid observed track identity')
        track = int(suffix)
        tracked_label = item['label']
        # The admitted tracker matches detections only within the same class.
        # A separate detector label is optional in that wire format.
        label = item.get('detector_label', tracked_label)
        box, confidence = item['box'], item['confidence']
        confirmed, observed = item['confirmed'], item['observed']
        crops._require(track < 2**63 and track not in result and label in _LABELS and label == tracked_label
                       and type(confirmed) is bool and type(observed) is bool
                       and type(confidence) in (int, float) and math.isfinite(confidence) and 0 <= confidence <= 1
                       and type(box) is list and len(box) == 4
                       and all(type(point) in (int, float) and 0 <= point <= 1 for point in box)
                       and box[0] <= box[2] and box[1] <= box[3],
                       'Invalid observed detector evidence in sealed worker trace')
        result[track] = {'label': label, 'tracked_label': tracked_label, 'confidence': confidence,
                         'box': box, 'confirmed': confirmed, 'observed': observed}
    return result


def iter_observed_detector_frames(run_directory, run, source, fingerprint, *, cancelled=None):
    """Yield exact-PTS evidence in order. Consumers must exhaust the iterator.

    The legacy compact trajectory retains its format. The caller compares
    every yielded frame and box against that independently sealed projection.
    """
    run_directory = Path(run_directory)
    trace = run_directory / 'worker.ndjson'
    archive = run_directory / 'worker.ndjson.gz'
    if os.path.lexists(archive):
        crops._require(not os.path.lexists(trace), 'Ambiguous worker evidence')
        trace = archive
    crops._require(run.get('recording_pilot_policy') == 'adaptive'
                   and run.get('worker_trace_sha256') == source['raw_log_sha256'],
                   'Observed confidence is not bound to the adaptive terminal run')
    signature = crops._owned(trace)
    crops._require(signature == fingerprint['worker_identity'], 'Saved worker trace identity changed')
    ready, ready_sha = crops._json(run_directory / 'worker-ready.json')
    profile = ready.get('recording_analysis_profile')
    crops._require(ready_sha == source['worker_ready_sha256'] == fingerprint['run_receipts']['worker_ready_sha256']
                   and _matches_sealed_runtime(run, ready)
                   and ready.get('session_id') == run['session_id'] and type(profile) is dict
                   and profile.get('tracker_profile') == 'confirmed-relative-center'
                   and profile.get('input_size') == 1280 and profile.get('model_sha256') == run['model_sha256']
                   and type(profile.get('tracker')) is dict
                   and all(profile['tracker'].get(key) == value for key, value in _ADAPTIVE_TRACKER.items()),
                   'Worker receipt does not bind the repaired recording detector and tracker')
    checksum = hashlib.sha256()
    prefix = run['session_id'] + ':'
    previous = None
    frames = 0
    limit = crops._MAX_TRAJECTORY_LINE
    with (gzip.open(trace, 'rb') if trace == archive else trace.open('rb')) as stream:
        handle = crops._signature(os.fstat(stream.fileno()))
        crops._require(handle == fingerprint['worker_handle_identity'] and handle[:4] == signature[:4],
                       'Saved worker handle differs from the recording projection')
        header = stream.readline(limit + 1)
        crops._require(0 < len(header) <= limit and header.endswith(b'\n') and json.loads(header) == ready,
                       'Saved worker header differs from its receipt')
        checksum.update(header)
        while line := stream.readline(limit + 1):
            crops._check_cancelled(cancelled)
            crops._require(len(line) <= limit and line.endswith(b'\n'), 'Incomplete or oversized worker frame')
            checksum.update(line)
            row = json.loads(line)
            clock = row['source_time']
            pts = clock['pts']
            frames += 1
            crops._require(frames <= source['frames'] and row['type'] == 'frame' and row['session_id'] == run['session_id']
                           and type(row['frame_id']) is int and row['frame_id'] == frames
                           and row['width'] == source['source_width'] and row['height'] == source['source_height']
                           and clock['epoch'] == source['source_epoch'] and clock['time_base_num'] == source['time_base_num']
                           and clock['time_base_den'] == source['time_base_den'] and type(pts) is int
                           and (pts == source['first_pts'] if previous is None else pts > previous),
                           'Observed detector frames do not reconcile to the native recording clock')
            yield pts, _observations(row, prefix)
            previous = pts
        crops._require(handle == crops._signature(os.fstat(stream.fileno())), 'Saved worker trace changed during reading')
    crops._require(signature == crops._owned(trace) and frames == source['frames'] and previous == source['last_pts']
                   and checksum.hexdigest() == source['raw_log_sha256'],
                   'Observed confidence evidence does not match the sealed worker trace')
