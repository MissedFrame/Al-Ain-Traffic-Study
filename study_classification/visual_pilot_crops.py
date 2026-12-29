"""Export a small private visual pilot from an admitted CPU recording."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
import csv
from dataclasses import dataclass
from datetime import timedelta
from fractions import Fraction
import hashlib
import io
from itertools import zip_longest
import json
import math
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from uuid import UUID


UVH26_QUERY_RECORDING_POLICY = 'uvh26_query_aware'
UVH26_REVISED_RECORDING_POLICY = 'uvh26_revised_matching'
UVH26_RECORDING_POLICIES = ('uvh26', UVH26_QUERY_RECORDING_POLICY, UVH26_REVISED_RECORDING_POLICY)
ZERO_SHOT_RECORDING_POLICY = 'siglip2_zero_shot'
TRAINED_HEAD_RECORDING_POLICY = 'siglip2_trained_head'
ZERO_SHOT_RECORDING_POLICIES = (ZERO_SHOT_RECORDING_POLICY, TRAINED_HEAD_RECORDING_POLICY)
MODEL_RECORDING_POLICIES = (*UVH26_RECORDING_POLICIES, *ZERO_SHOT_RECORDING_POLICIES)
_LABELS = ('car', 'truck', 'bus')
_PROOF = ('first_frame_id', 'first_seen_us', 'last_frame_id', 'last_seen_us',
          'observation_count', 'observed_label')
_RECEIPTS = ('manifest', 'status', 'retention-manifest', 'worker-ready', 'close-receipt', 'drain-receipt')
_RECEIPT_KEYS = ('run_manifest', 'final_status', 'retention_manifest', 'worker_ready', 'close_receipt', 'drain_receipt')
_MAX_TRAJECTORY_BYTES = 128 * 1024 * 1024
_MAX_TRAJECTORY_LINE = 2 * 1024 * 1024 + 2
ADAPTIVE_BAND_US = 200_000


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled():
        raise InterruptedError('Recording classification was interrupted')


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _signature(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _owned(path, *, directory=False):
    for parent in reversed(path.parents):
        _safe_entry(parent, True)
    return _safe_entry(path, directory)


def _safe_entry(path, directory):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    _require(kind(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400,
             'Expected an owned local artifact without links or reparse points')
    return _signature(info)


def _read(path, limit):
    before = _owned(path)
    _require(0 < before[2] <= limit, 'Saved receipt or table exceeds its reading limit')
    with path.open('rb') as stream:
        handle = _signature(os.fstat(stream.fileno()))
        data = stream.read(limit + 1)
        _require(handle == _signature(os.fstat(stream.fileno())), 'Saved artifact changed during reading')
    _require(before == _owned(path) and before[:4] == handle[:4] and len(data) == before[2],
             'Saved artifact changed during reading')
    return data


def _json(path):
    data = _read(path, 1024 * 1024)
    return json.loads(data), _digest(data)


def _artifact(receipt, name):
    entries = [entry for entry in receipt['files'] if entry['name'] == name]
    _require(len(entries) == 1, 'Missing or repeated report artifact receipt')
    return entries[0]


def _tracks(job_directory, run, receipts):
    job, _ = _json(job_directory / 'job.json')
    manifest_path = job_directory / 'files' / 'manifest.json'
    manifest, manifest_sha = _json(manifest_path)
    _require(job['state'] == 'completed' and job['run_id'] == run['run_id']
             and job['job_id'] == job_directory.name
             and job['run_status_sha256'] == receipts['final_status_sha256']
             and _artifact(job, 'manifest.json')['sha256'] == manifest_sha
             and manifest['schema_version'] == 1 and manifest['scope']['whole'] is True
             and manifest['summary']['selected_tracks'] == run['persisted_tracks'],
             'Track report is not a sealed whole-recording job for this run')
    for key in ('run_id', 'session_id', 'input_sha256', 'run_manifest_sha256', 'final_status_sha256'):
        _require(manifest['provenance'][key] == (receipts[key] if key in receipts else run[key]),
                 'Track report provenance differs from the saved run')
    data = _read(job_directory / 'files' / 'tracks.csv', 3 * 1024 * 1024)
    sealed = _artifact(manifest, 'tracks.csv')
    _require(sealed == _artifact(job, 'tracks.csv') and len(data) == sealed['bytes']
             and _digest(data) == sealed['sha256'], 'Track table differs from its saved receipts')
    tracks, ids = {}, set()
    for row in csv.DictReader(io.StringIO(data.decode('utf-8-sig'), newline='')):
        source, track_id = int(row['source_track_id']), row['track_id']
        _require(source > 0 and source not in tracks and str(UUID(track_id)) == track_id and track_id not in ids,
                 'Saved track identity is repeated or not canonical')
        ids.add(track_id)
        tracks[source] = {'track_id': track_id, **{key: int(row[key]) for key in _PROOF[:-1]},
                          'observed_label': row['observed_label']}
    _require(len(tracks) == run['persisted_tracks'], 'Saved track population does not match the run')
    return tracks, manifest_sha


def _sealed_run(run_directory):
    files, receipts = {}, {}
    for name, key in zip(_RECEIPTS, _RECEIPT_KEYS, strict=True):
        files[name], receipts[f'{key}_sha256'] = _json(run_directory / f'{name}.json')
    run, manifest, retention = (files[key] for key in ('status', 'manifest', 'retention-manifest'))
    ready = files['worker-ready']
    execution_key = 'recording_execution_profile'
    policy = run.get('recording_pilot_policy')
    _require(policy == manifest.get('recording_pilot_policy') and policy in (None, 'adaptive', *MODEL_RECORDING_POLICIES),
             'Recording classifier policy differs from the saved run')
    if execution_key in run or execution_key in manifest:
        from .recording_observed_confidence import _matches_sealed_runtime

        runtime_matches = (run.get(execution_key) is not None and run.get(execution_key) == manifest.get(execution_key)
                           and policy in ('adaptive', *MODEL_RECORDING_POLICIES)
                           and _matches_sealed_runtime(run, ready))
    else:
        runtime_matches = ready.get('device') == ready.get('requested_device') == 'cpu'
    _require(run['run_id'] == run_directory.name == manifest['run_id'] == retention['run_id']
             and run['state'] in ('completed', 'stopped') and run['drain_state'] == 'drained'
             and run['journal_pending'] == run['rejected_frames'] == 0
             and run['accepted_frames'] == run['processed_frames'] > 0
             and run['run_manifest_sha256'] == receipts['run_manifest_sha256']
             and run['retention']['manifest_sha256'] == receipts['retention_manifest_sha256']
             and run['input_sha256'] == manifest['input_sha256'] == retention['input_sha256'] == run['retention']['sha256']
             and run['input_id'] == manifest['input_id'] == retention['input_id']
             and run['retention']['mode'] == retention['mode'] == 'retained_input_copy'
             and retention['retained_file'] == 'retained-input.mp4'
             and run['retention']['bytes'] == retention['bytes']
             and runtime_matches and ready['time_provenance']['mode'] == 'source_pts'
             and ready['session_id'] == run['session_id']
             and files['close-receipt']['completed'] is True and files['drain-receipt']['state'] == 'drained',
             'Saved recording does not have matching worker, run, retention and drain receipts')
    return run, receipts


def _sealed_projection(trajectory, run, receipts, tracks):
    receipt, _ = _json(trajectory.with_suffix('.json'))
    source, fingerprint = receipt['source'], receipt['fingerprint']
    tracks_sha = _digest(_canonical([[key, *(tracks[key][name] for name in _PROOF)] for key in sorted(tracks)]))
    _require(trajectory.stem == _digest(_canonical(fingerprint))
             and fingerprint['run_id'] == source['run_id'] == run['run_id']
             and fingerprint['source_sha256'] == source['input_sha256'] == run['input_sha256']
             and fingerprint['run_receipts'] == receipts and all(source[key] == value for key, value in receipts.items())
             and fingerprint['track_proof_sha256'] == tracks_sha
             and (source['time_base_num'], source['time_base_den'], source['first_pts'], source['source_epoch'])
             == (run['time_base_num'], run['time_base_den'], run['first_pts'], run['source_epoch'])
             and source['frames'] == run['accepted_frames'] and source['tracks'] == len(tracks),
             'Compact trajectory provenance or track population differs from the saved run')
    return source, fingerprint


def _sealed_inputs(run_directory, trajectory, job_directory):
    run, receipts = _sealed_run(run_directory)
    tracks, report_sha = _tracks(job_directory, run, receipts)
    source, fingerprint = _sealed_projection(trajectory, run, receipts, tracks)
    return run, tracks, source, fingerprint, report_sha


@dataclass(frozen=True)
class View:
    pts: int
    elapsed_us: int
    box: tuple
    size: float
    boundary: bool


def _verified_lines(trajectory, source, cancelled):
    signature = _owned(trajectory)
    _require(0 < signature[2] == source['trajectory_bytes'] <= _MAX_TRAJECTORY_BYTES,
             'Compact trajectory failed its verified digest')
    with trajectory.open('rb') as stream:
        handle = _signature(os.fstat(stream.fileno()))
        digest = hashlib.sha256()
        while chunk := stream.read(4 * 1024 * 1024):
            _check_cancelled(cancelled)
            digest.update(chunk)
        _require(digest.hexdigest() == source['trajectory_sha256'], 'Compact trajectory failed its verified digest')
        stream.seek(0)
        parsed_digest = hashlib.sha256()
        while line := stream.readline(_MAX_TRAJECTORY_LINE + 1):
            _check_cancelled(cancelled)
            _require(len(line) <= _MAX_TRAJECTORY_LINE and line.endswith(b'\n'),
                     'Compact trajectory has oversized or incomplete framing')
            parsed_digest.update(line)
            yield line
        _require(parsed_digest.digest() == digest.digest() and signature == _owned(trajectory)
                 and handle == _signature(os.fstat(stream.fileno())) and signature[:4] == handle[:4],
                 'Compact trajectory changed during classification')


def _projection_frames(trajectory, source, cancelled):
    count, previous = 0, None
    base = Fraction(source['time_base_num'], source['time_base_den'])
    with closing(_verified_lines(trajectory, source, cancelled)) as lines:
        for line in lines:
            pts, elapsed, _, objects = json.loads(line)
            offset = (pts - source['first_pts']) * base
            # The saved projection uses the worker's datetime-precision offset. At
            # a half-microsecond tie, float conversion can differ from Fraction rounding.
            saved_delta = timedelta(seconds=float(offset))
            saved_us = (saved_delta.days * 86_400 + saved_delta.seconds) * 1_000_000 + saved_delta.microseconds
            _require(count < source['frames'] and (pts == source['first_pts'] if previous is None else pts > previous)
                     and elapsed >= 0
                     and elapsed == saved_us,
                     'Compact trajectory has inconsistent native presentation timestamps')
            count += 1
            previous = pts
            yield pts, elapsed, offset, objects
    _require(count == source['frames'] and previous == source['last_pts'],
             'Compact trajectory frame bounds do not match the receipt')


def _candidate_views(trajectory, source, tracks, *, labels=_LABELS, first_hits=None, cancelled=None):
    clocks, observations = [], defaultdict(list)
    width, height = source['source_width'], source['source_height']
    eligible = {key: track for key, track in tracks.items() if track['observed_label'] in labels
                and track['last_seen_us'] - track['first_seen_us'] >= 500_000}
    for pts, elapsed, offset, objects in _projection_frames(trajectory, source, cancelled):
        clocks.append(pts)
        for key, _, box, confirmed, observed in objects:
            if confirmed is not True or observed is not True:
                continue
            if first_hits is not None and key in tracks and key not in first_hits:
                # Observed Facts selection uses the exact rational clock's floor.
                first_hits[key] = math.floor(offset * 1_000_000)
            if key not in eligible:
                continue
            x1, y1, x2, y2 = box
            size = min((x2 - x1) * width, (y2 - y1) * height)
            if size >= 10:
                observations[key].append(View(pts, elapsed, tuple(box), size,
                                              x1 <= 0 or y1 <= 0 or x2 >= 1 or y2 >= 1))
    return clocks, observations


def _maximum_overlap(box, others):
    x1, y1, x2, y2 = box
    area = (x2 - x1) * (y2 - y1)
    return max((max(0, min(x2, right) - max(x1, left)) * max(0, min(y2, bottom) - max(y1, top)) / area
                for left, top, right, bottom in others), default=0.)


def _adaptive_candidate_views(trajectory, source, tracks, detector_frames, *, labels, first_hits, cancelled=None):
    with closing(_projection_frames(trajectory, source, cancelled)) as frames:
        return _select_adaptive_views(frames, detector_frames, source, tracks, labels, first_hits)


def _select_adaptive_views(frames, detector_frames, source, tracks, labels, first_hits):
    from .automatic_vehicle_crops import MAX_BODY_OVERLAP, MAX_CANDIDATE_VIEWS, MAX_MOTORCYCLE_OVERLAP
    from .visual_pilot import MIN_CROP_SIDE

    clocks, bands_by_track, motorcycle_observations = [], defaultdict(dict), defaultdict(list)
    first_confirmed = {}
    width, height = source['source_width'], source['source_height']
    motor = {source_id: row['observed_label'] for source_id, row in tracks.items()
             if row['observed_label'] in labels}
    for compact_frame, detector_frame in zip_longest(frames, detector_frames):
        _require(compact_frame is not None and detector_frame is not None,
                 'Raw worker and compact trajectory lengths disagree')
        pts, _, offset, objects = compact_frame
        raw_pts, detections = detector_frame
        ids = {row[0] for row in objects}
        _require(pts == raw_pts and len(ids) == len(objects) and ids == detections.keys(),
                 'Raw worker and compact trajectory timestamps or track identities disagree')
        clocks.append(pts)
        # Use rational elapsed time for sampling and exact floor for the facts index.
        elapsed_us = round(offset * 1_000_000)
        observed_boxes = {key: box for key, _, box, _, observed in objects if observed}
        for key, tracked_label, box, confirmed, observed in objects:
            raw = detections[key]
            _require(tuple(raw['box']) == tuple(box) and raw['confirmed'] is confirmed
                     and raw['observed'] is observed and raw['tracked_label'] == tracked_label,
                     'Raw worker and compact trajectory track evidence disagree')
            if not (confirmed and observed):
                continue
            if key in tracks and key not in first_hits:
                first_hits[key] = math.floor(offset * 1_000_000)
            if key not in motor or not (box[0] < box[2] and box[1] < box[3]):
                continue
            label, confidence = raw['label'], raw['confidence']
            if motor[key] == 'motorcycle':
                motorcycle_observations[key].append({'elapsed_us': elapsed_us, 'label': label,
                                                      'confidence': confidence})
            band = (elapsed_us - first_confirmed.setdefault(key, elapsed_us)) // ADAPTIVE_BAND_US
            bands = bands_by_track[key]
            if band not in bands and len(bands) >= MAX_CANDIDATE_VIEWS:
                continue
            left, top, right, bottom = bounds = _bounds(box, width, height)
            crop_width, crop_height = right - left, bottom - top
            size = min(crop_width, crop_height)
            if size < MIN_CROP_SIDE:
                continue
            boundary = left == 0 or top == 0 or right == width or bottom == height
            overlap = _maximum_overlap(box, (other for other_id, other in observed_boxes.items() if other_id != key))
            threshold = MAX_MOTORCYCLE_OVERLAP if label == 'motorcycle' else MAX_BODY_OVERLAP
            rank = (not boundary and overlap <= threshold, size, confidence, -pts)
            if band not in bands or rank > bands[band][0]:
                bands[band] = (rank, {'pts': pts, 'elapsed_us': elapsed_us, 'box': box, 'bounds_px': bounds,
                                      'width_px': crop_width, 'height_px': crop_height, 'boundary': boundary,
                                      'overlap_fraction': overlap})
    views = {key: [item[1] for item in bands.values()] for key, bands in bands_by_track.items()}
    return clocks, views, motorcycle_observations


def _three_views(observed):
    if len(observed) < 3:
        return ()
    first = observed[0].elapsed_us
    duration = observed[-1].elapsed_us - first
    if duration < 450_000:
        return ()
    selected = []
    for low, high in ((0., .3), (.35, .65), (.7, 1.)):
        boundary = first + low * duration
        if selected:
            boundary = max(boundary, selected[-1].elapsed_us + 125_000)
        center = first + (low + high) * duration / 2
        candidates = [view for view in observed if boundary <= view.elapsed_us <= first + high * duration]
        if not candidates:
            return ()
        selected.append(max(candidates, key=lambda view: (not view.boundary, view.size,
                                                           -abs(view.elapsed_us - center), -view.pts)))
    return tuple(selected)


def _sample(tracks, observations, per_label):
    strata = {label: [] for label in _LABELS}
    for source, observed in observations.items():
        selected = _three_views(observed)
        if selected:
            strata[tracks[source]['observed_label']].append((source, selected))

    chosen = []
    for label, candidates in strata.items():
        _require(len(candidates) >= per_label, f'Not enough saved {label} tracks with separated observed crops')
        candidates.sort(key=lambda item: (sum(not view.boundary for view in item[1]),
                                          sorted(view.size for view in item[1])[1], item[0]))
        difficult = per_label // 2
        chosen.extend((source, views, 'difficult') for source, views in candidates[:difficult])
        chosen.extend((source, views, 'higher_pixel_detail') for source, views in candidates[-(per_label-difficult):])
    return sorted(chosen, key=lambda item: _digest(tracks[item[0]]['track_id'].encode('ascii')))


def _bounds(box, width, height):
    x1, y1, x2, y2 = box
    mx, my = (x2 - x1) * .05, (y2 - y1) * .05
    return (max(0, math.floor((x1 - mx) * width)), max(0, math.floor((y1 - my) * height)),
            min(width, math.ceil((x2 + mx) * width)), min(height, math.ceil((y2 + my) * height)))


def _visit_native_crops(media, wanted, clocks, run, source, fingerprint, visit, *, cancelled=None):
    import av

    expected_base = Fraction(source['time_base_num'], source['time_base_den'])
    dimensions = (source['source_width'], source['source_height'])
    before = _owned(media)
    with media.open('rb') as stream:
        handle = _signature(os.fstat(stream.fileno()))
        digest = hashlib.sha256()
        while data := stream.read(4 * 1024 * 1024):
            _check_cancelled(cancelled)
            digest.update(data)
        saved = fingerprint['video_handle_identity']
        # Adding another retained link can change only the historic NTFS handle
        # timestamp. Still hash the full input and pin the live handle through decode.
        same_video = handle == saved
        if (not same_video and type(saved) is list and len(saved) == 5 and type(saved[-1]) is int
                and handle[:4] == saved[:4] and os.fstat(stream.fileno()).st_nlink > 1
                and digest.hexdigest() == run['input_sha256'] and media.parent.parent.name == 'runs'):
            master = media.parents[2] / 'media' / 'sha256' / (digest.hexdigest() + '.mp4')
            same_video = _owned(master) == before
        _require(before == fingerprint['video_identity'] and same_video
                 and before[:4] == handle[:4] and before[2] == run['retention']['bytes']
                 and digest.hexdigest() == run['input_sha256'],
                 'Retained source changed or failed its saved SHA-256')
        stream.seek(0)
        count = 0
        with av.open(stream, mode='r', format='mov', options={
            'enable_drefs': '0', 'use_absolute_path': '0', 'protocol_whitelist': 'file,pipe',
        }) as container:
            _require(len(container.streams.video) == 1, 'Recording must have one admitted video stream')
            video = container.streams.video[0]
            video.thread_type = 'AUTO'
            video.codec_context.thread_count = 4
            for frame in container.decode(video):
                _check_cancelled(cancelled)
                if count == len(clocks) and run['state'] == 'stopped':
                    break
                _require(count < len(clocks) and frame.pts == clocks[count] and frame.time_base == expected_base
                         and (frame.width, frame.height) == dimensions,
                         'Decoded frame disagrees with the exact saved source PTS or dimensions')
                count += 1
                crops = wanted.pop(frame.pts, ())
                if crops:
                    with frame.to_image() as image:
                        for spec in crops:
                            visit(spec, image)
        _require(count == len(clocks) and not wanted, 'Recording ended before all exact source views were decoded')
        _require(handle == _signature(os.fstat(stream.fileno())), 'Retained source changed during CPU decoding')
    _require(before == _owned(media), 'Retained source changed during CPU decoding')


def _decode_crops(media, stage, rows, clocks, run, source, fingerprint, *, cancelled=None, png_level=6):
    wanted = defaultdict(list)
    for row in rows:
        for crop in row['crops']:
            wanted[crop['pts']].append(crop)

    def write(spec, image):
        path = stage / spec['path']
        path.parent.mkdir(parents=True, exist_ok=True)
        with image.crop(tuple(spec['bounds_px'])) as pixels:
            pixels.save(path, 'PNG', compress_level=png_level)
        spec['sha256'] = _digest(path.read_bytes())

    _visit_native_crops(media, wanted, clocks, run, source, fingerprint, write, cancelled=cancelled)


def _contact_sheets(stage, rows):
    from PIL import Image, ImageDraw

    for offset in range(0, len(rows), 6):
        batch = rows[offset:offset + 6]
        sheet = Image.new('RGB', (676, 32 + 114 * len(batch)), '#edeff1')
        draw = ImageDraw.Draw(sheet)
        draw.text((12, 10), 'Saved vehicle views | chronological | enlarged as needed', fill='#162229')
        for index, row in enumerate(batch):
            top = 32 + index * 114
            draw.text((12, top + 4), row['sample_id'], fill='#162229')
            for column, crop in enumerate(row['crops']):
                left = 116 + column * 182
                with Image.open(stage / crop['path']) as image:
                    scale = min(4, 176 / image.width, 90 / image.height)
                    preview = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                                           Image.Resampling.LANCZOS)
                    sheet.paste(preview, (left + (176 - preview.width) // 2, top + (90 - preview.height) // 2))
                draw.text((left, top + 94), f'View {column + 1}', fill='#162229')
        sheet.save(stage / f'contact-{offset//6 + 1:02}.png')


def export_pilot(run_directory, trajectory, track_job, output, *, per_label=12):
    """Write up to 108 crops from a verified compact trajectory and retained source."""
    _require(type(per_label) is int and 1 <= per_label <= 12, 'Select one to twelve tracks per detector label')
    run_directory, trajectory, track_job, output = (Path(os.path.abspath(path))
                                                    for path in (run_directory, trajectory, track_job, output))
    private_output = Path(__file__).resolve().parents[1] / 'output'
    _require(output.is_relative_to(private_output) and not output.exists(),
             'Choose an unused location under the project’s ignored output directory')
    _owned(output.parent, directory=True)
    run, tracks, source, fingerprint, report_sha = _sealed_inputs(run_directory, trajectory, track_job)
    clocks, observations = _candidate_views(trajectory, source, tracks)
    chosen = _sample(tracks, observations, per_label)
    width, height = source['source_width'], source['source_height']
    rows = []
    for index, (key, views, stratum) in enumerate(chosen, start=1):
        sample_id = f'S{index:02}'
        rows.append({'sample_id': sample_id, 'track_id': tracks[key]['track_id'], 'source_track_id': key,
                     'observed_label': tracks[key]['observed_label'], 'selection_stratum': stratum,
                     'crops': [{'path': f'{sample_id}/view-{number}.png', 'pts': view.pts, 'elapsed_us': view.elapsed_us,
                                'box': view.box, 'bounds_px': _bounds(view.box, width, height),
                                'boundary_touching': view.boundary}
                               for number, view in enumerate(views, start=1)]})
    print(f'Verified saved trajectory and selected {len(rows)} tracks; checking and decoding the retained source.',
          flush=True)
    with TemporaryDirectory(dir=output.parent) as work:
        stage = Path(work) / 'pilot'
        stage.mkdir()
        _decode_crops(run_directory / 'retained-input.mp4', stage, rows, clocks, run, source, fingerprint)
        _contact_sheets(stage, rows)
        receipt = {'schema_version': 1, 'run_id': run['run_id'], 'source_sha256': run['input_sha256'],
                   'trajectory_sha256': source['trajectory_sha256'], 'track_report_manifest_sha256': report_sha,
                   'source_width': width, 'source_height': height,
                   'time_base_num': source['time_base_num'], 'time_base_den': source['time_base_den'],
                   'purpose': 'local_pilot_only', 'field_accepted': False, 'tracks': rows}
        (stage / 'manifest.json').write_bytes(_canonical(receipt) + b'\n')
        _require(not output.exists(), 'Output was created during extraction')
        stage.rename(output)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_directory', type=Path)
    parser.add_argument('trajectory', type=Path)
    parser.add_argument('track_job', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--per-label', type=int, default=12)
    args = parser.parse_args()
    receipt = export_pilot(args.run_directory, args.trajectory, args.track_job, args.output, per_label=args.per_label)
    print(f"Wrote {len(receipt['tracks'])} tracks to {args.output}", flush=True)


if __name__ == '__main__':
    main()
