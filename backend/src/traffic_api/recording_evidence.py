"""Offline, byte-preserving extracts from a previously reconciled Studio recording."""
from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
import gzip
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from traffic_api.recording_storage import read_worker, worker_path
from traffic_api.recording_measurements import (
    _MAX_LINE, _digest, _file_identity, _handle_signature, _hash_file, _owned_directory,
    _linked_binding, _read_json, _receipt, _require, _same_linked_fingerprint,
)


_RECEIPTS = {
    'status.json': 'final_status_sha256', 'manifest.json': 'run_manifest_sha256',
    'retention-manifest.json': 'retention_manifest_sha256', 'worker-ready.json': 'worker_ready_sha256',
    'close-receipt.json': 'close_receipt_sha256', 'drain-receipt.json': 'drain_receipt_sha256',
}


def _binding(studio, run_id):
    run = studio / 'runs' / run_id
    cache = studio / 'data/recording-reports' / run_id / 'trajectory-cache'
    _owned_directory(run)
    _owned_directory(cache)
    receipts = {key: _receipt(run / name) for name, key in _RECEIPTS.items()}
    hashes = {key: digest for key, (_, digest) in receipts.items()}
    status = receipts['final_status_sha256'][0]
    _require(status['run_id'] == run_id and status['input_id'].startswith('import-')
             and status['state'] in ('completed', 'stopped') and status['drain_state'] == 'drained'
             and status['journal_pending'] == status['rejected_frames'] == 0
             and status['accepted_frames'] == status['processed_frames'] > 0
             and status['run_manifest_sha256'] == hashes['run_manifest_sha256'],
             'Select a closed and drained imported recording')
    trace, media = worker_path(run), run / 'retained-input.mp4'
    raw, video = _file_identity(trace), _file_identity(media)
    matches = []
    for path in cache.glob('*.json'):
        receipt, digest = _receipt(path)
        fingerprint, source = receipt['fingerprint'], receipt['source']
        if (fingerprint['worker_identity'] == raw and fingerprint['video_identity'] == video
                and fingerprint['run_receipts'] == hashes):
            _require(path.stem == _digest(fingerprint)
                     and source['run_id'] == fingerprint['run_id'] == run_id
                     and source['input_sha256'] == status['input_sha256'] == fingerprint['source_sha256']
                     and source['frames'] == status['accepted_frames']
                     and all(source[k] == v for k, v in hashes.items()), 'Inconsistent projection receipt')
            matches.append((path, digest, source, fingerprint))
    if len(matches) > 1:
        # Earlier builds could create an extra projection when the same MP4 was linked again.
        binding = _linked_binding(cache, media, status, hashes)
        if binding:
            sealed = [item for item in matches if item[0].stem == binding['projection_id']]
            _require(len(sealed) == 1 and sealed[0][2]['trajectory_sha256'] == binding['trajectory_sha256']
                     and all(source == sealed[0][2] and _same_linked_fingerprint(fp, sealed[0][3])
                             for _, _, source, fp in matches), 'Conflicting Studio trajectories')
            matches = sealed
    _require(len(matches) == 1, 'Expected one matching Studio trajectory receipt. Preview the recording in Studio first.')
    path, digest, source, _ = matches[0]
    compact = path.with_suffix('.ndjson')
    _require(_hash_file(compact, _file_identity(compact), None) == source['trajectory_sha256']
             and _hash_file(media, video, None) == source['input_sha256'], 'Recording or projection hash changed')
    return run, status, raw, dict(projection_sha256=digest, projection_id=path.stem, **source)


def _extract(trace, signature, status, source, frames, archive, destination):
    raw_hash = hashlib.sha256()
    compressed = destination / 'worker.ndjson.gz'
    records = []
    original_bytes = 0
    with read_worker(trace) as stream, (gzip.open(compressed, 'xb', compresslevel=1)
                                      if archive else nullcontext()) as output:
        original = _handle_signature(stream, signature)
        for number in range(status['accepted_frames'] + 1):
            data = stream.readline(_MAX_LINE + 1)
            _require(len(data) <= _MAX_LINE and data.endswith(b'\n'), 'Truncated or oversized worker frame')
            original_bytes += len(data)
            raw_hash.update(data)
            if output:
                output.write(data)
            if number not in frames:
                continue
            frame = _read_json(data)
            _require(frame['type'] == 'frame' and frame['frame_id'] == number
                     and frame['session_id'] == status['session_id']
                     and frame['source_time']['epoch'] == source['source_epoch'], 'Frame identity mismatch')
            jpeg = base64.b64decode(frame.pop('image_jpeg_base64'), validate=True)
            _require(jpeg.startswith(b'\xff\xd8') and jpeg.endswith(b'\xff\xd9'), 'Invalid worker JPEG')
            name = f'frame-{number:08d}.jpg'
            (destination / name).write_bytes(jpeg)
            records.append(dict(name=name, bytes=len(jpeg), sha256=hashlib.sha256(jpeg).hexdigest(),
                                frame=frame))
        _require(not stream.read(1) and original == _handle_signature(stream, signature)
                 and _file_identity(trace) == signature and raw_hash.hexdigest() == source['raw_log_sha256'],
                 'Worker log no longer matches its saved projection')
    archived = None
    if archive:
        restored = hashlib.sha256()
        with gzip.open(compressed, 'rb') as handle:
            while block := handle.read(1024 * 1024):
                restored.update(block)
        _require(restored.digest() == raw_hash.digest(), 'Archive round trip failed')
        info = _file_identity(compressed)
        archived = dict(name=compressed.name, bytes=info[2], original_bytes=original_bytes,
                        sha256=_hash_file(compressed, info, None), restored_sha256=restored.hexdigest())
    return records, archived


def extract(root, run_id, *, frames=(), archive=False):
    root = Path(os.path.abspath(root))
    run_id = str(UUID(str(run_id)))
    _require(type(archive) is bool and (frames or archive) and len(frames) <= 100
             and all(type(n) is int and n >= 1 for n in frames)
             and len(set(frames)) == len(frames), 'Choose 1–100 distinct accepted frames or request an archive')
    run, status, signature, source = _binding(root / 'data/studio', run_id)
    _require(all(n <= status['accepted_frames'] for n in frames), 'Selected frame was not accepted in this recording')
    parent = root
    for part in ('output', 'vision', 'review-evidence'):
        parent = parent / part
        parent.mkdir(exist_ok=True)
        _owned_directory(parent)
    target = parent / str(uuid4())
    with TemporaryDirectory(dir=parent) as tmp:
        staging = Path(tmp) / 'package'
        staging.mkdir()
        records, archived = _extract(worker_path(run), signature, status, source, set(frames), archive, staging)
        for filename, key in _RECEIPTS.items():
            _require(_receipt(run / filename)[1] == source[key], 'Recording receipt changed during export')
        cache = root / 'data/studio/data/recording-reports' / run_id / 'trajectory-cache'
        projection, digest = _receipt(cache / (source['projection_id'] + '.json'))
        _require(digest == source['projection_sha256']
                 and _file_identity(run / 'retained-input.mp4') == projection['fingerprint']['video_identity'],
                 'Recording or projection changed during export')
        manifest = dict(schema_version=1, run_id=run_id, session_id=status['session_id'],
                        camera_id=status['camera_id'], source=source, extracted_frames=records,
                        archive=archived, field_accepted=False, standalone_copy=True)
        (staging / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True, allow_nan=False), encoding='utf-8')
        staging.rename(target)
    return target


def main(root):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', type=UUID, required=True)
    parser.add_argument('--frame-id', nargs='+', type=int, default=[])
    parser.add_argument('--archive', action='store_true', help='Also retain a verified gzip copy of the full worker log')
    args = parser.parse_args()
    try:
        target = extract(root, args.run_id, frames=args.frame_id, archive=args.archive)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        parser.error(f'Cannot export verified recording evidence. {error}')
    print(target)
