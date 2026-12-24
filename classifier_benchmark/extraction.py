"""Turn one video into a benchmark dataset with the product's stage-1 detector and motion tracker.

Stage one runs ``vision/worker.py`` in-process and keeps every frame's tracked
boxes in ``stage-one/observations.ndjson.gz``. Tracks, views and crops are then
derived from that file alone, so the same video always gives the same manifest.

Views follow what the production recording classifier would see: its first
pass scores the first frame of every 100 ms in which a motor track is present,
and its vote counts views at least 200 ms apart. Among those sampled frames
the product's ``select_views`` keeps the largest such set for each track.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Callable, Iterable, Iterator
from uuid import NAMESPACE_URL, uuid5

from classifier_benchmark import contract
from study_classification.automatic_vehicle_crops import MAX_CANDIDATE_VIEWS
from study_classification.zero_shot_policy import CROP_MARGIN, crop_bounds
from study_classification.recording_visual_classification import MOTOR_LABELS
from study_classification.uvh26_matching import TrackMatch, matching_policy
from study_classification.uvh26_shadow import query_aware_policy
from vision import uvh_view_selection

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
OBSERVATIONS_NAME = 'stage-one/observations.ndjson.gz'
OBSERVATIONS_SCHEMA_VERSION = 1
CROPS_DIRECTORY = 'crops'
JPEG_QUALITY = 95
VIEW_SELECTION_RULE = 'vision.uvh_view_selection.select_views'
PASSAGE_RULE = 'confirmed_motor_track_with_minimum_classifier_evidence'
LIVE_PROFILE = 'live'
# live: the product defaults (settings.py for the runtime, docs/LINUX_DEVELOPMENT.md for the engine on this host).
# recording: what create_local_studio passes for an imported recording with YOLOv8m provisioned and no CUDA runtime.
STAGE_ONE_PROFILES = {
    LIVE_PROFILE: {
        'weights': 'models/weights/yolov8n.onnx',
        'arguments': {
            'engine': 'openvino', 'device': 'cpu', 'cpu_threads': 4, 'cpu_core_type': 'any', 'input_size': 640,
            'tracker_type': 'motion', 'tracker_profile': 'standard', 'detection_profile': 'standard',
            'inference_requests': 1,
        },
    },
    'recording': {
        'weights': 'models/weights/candidates/yolov8m-1280.onnx',
        'arguments': {
            'engine': 'openvino', 'device': 'cpu', 'cpu_threads': 6, 'cpu_core_type': 'performance', 'input_size': 1280,
            'tracker_type': 'motion', 'tracker_profile': 'confirmed-relative-center', 'detection_profile': 'standard',
            'inference_requests': 1,
        },
    },
}
OPENCV_THREADS = 1
# A declared test clock: the worker refuses to guess a recording date, and only time differences reach the tracker.
OFFLINE_ORIGIN = '2000-01-01T00:00:00+00:00'
_DECODE_OPTIONS = {'protocol_whitelist': 'file', 'enable_drefs': '0'}


@dataclass(frozen=True)
class TrackedObject:
    source_track_id: int
    label: str
    confidence: float
    box: tuple[float, float, float, float]
    confirmed: bool


@dataclass(frozen=True)
class TrackedFrame:
    frame_index: int
    pts: int
    objects: tuple[TrackedObject, ...]


@dataclass(frozen=True)
class StageOneRun:
    header: dict[str, Any]
    frames: tuple[TrackedFrame, ...]


def file_sha256(path: Path) -> str:
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def repository_relative(path: Path) -> str:
    resolved = Path(path).resolve()
    return resolved.relative_to(REPOSITORY_ROOT).as_posix() if resolved.is_relative_to(REPOSITORY_ROOT) else resolved.as_posix()


def tracked_frame(message: dict[str, Any], session_id: str) -> TrackedFrame:
    """Reduce one worker frame message to the tracked boxes the benchmark keeps."""
    prefix = f'{session_id}:'
    objects = []
    for item in message['objects']:
        identity = item['track_id']
        if not identity.startswith(prefix) or item.get('observed') is not True:
            raise ValueError('Stage one emitted a track that is not an observation of this session')
        objects.append(TrackedObject(int(identity[len(prefix):]), item['label'], item['confidence'],
                                     tuple(item['box']), item['confirmed']))
    return TrackedFrame(message['frame_id'] - 1, message['source_time']['pts'], tuple(objects))


def run_stage_one(video: Path, weights: Path, *, profile: str = LIVE_PROFILE, recording_model_sha256: str | None = None,
                  progress: Callable[[int], None] | None = None) -> StageOneRun:
    """Run the product's detector and tracker over every frame of the video, in this process.

    ``recording_model_sha256`` is the digest of a locally exported recording model, which the worker checks the
    weights against in place of the published one, as Review Studio's ``--recording-model-sha256`` does.
    """
    if profile not in STAGE_ONE_PROFILES:
        raise ValueError(f'Unknown stage-one profile: {profile}')
    arguments = STAGE_ONE_PROFILES[profile]['arguments']
    # The worker imports its sibling modules by bare name, as it does when the product starts it as a script.
    vision_directory = str(REPOSITORY_ROOT / 'vision')
    if vision_directory not in sys.path:
        sys.path.insert(0, vision_directory)
    # PyAV has to load before the model runtime starts its native threads (see vision/worker.py).
    import av
    import worker

    video, weights = Path(video), Path(weights)
    source_sha256 = file_sha256(video)
    session_id = str(uuid5(NAMESPACE_URL, f'classifier-benchmark:{source_sha256}'))
    with av.open(str(video), mode='r', options=_DECODE_OPTIONS) as container:
        stream = container.streams.video[0]
        frame_rate = float(stream.average_rate)
    detector, trackers, runtime = worker._load_otvision(weights, **arguments)
    detector_settings = detector.config.yolo_config
    frames: list[TrackedFrame] = []
    dimensions: set[tuple[int, int]] = set()
    time_bases: set[tuple[int, int]] = set()

    def collect(message: dict[str, Any]) -> None:
        if message['type'] != 'frame':
            return
        frame = tracked_frame(message, session_id)
        if frame.frame_index != len(frames):
            raise ValueError('Stage one skipped or repeated a frame')
        frames.append(frame)
        dimensions.add((message['width'], message['height']))
        time_bases.add((message['source_time']['time_base_num'], message['source_time']['time_base_den']))
        if progress is not None:
            progress(len(frames))

    status = worker.run_worker(
        str(video), offline=True, offline_origin=OFFLINE_ORIGIN, offline_origin_kind='test', weights=weights,
        session_id=session_id, max_fps=1000, max_frames=None, opencv_threads=OPENCV_THREADS,
        detector=detector, trackers=trackers, emit=collect, recording_model_sha256=recording_model_sha256, **arguments)
    if status != 0 or not frames or len(dimensions) != 1 or len(time_bases) != 1:
        raise RuntimeError('Stage one did not finish with one consistent picture size and time base')
    (width, height), (time_base_numerator, time_base_denominator) = dimensions.pop(), time_bases.pop()
    header = {
        'schema_version': OBSERVATIONS_SCHEMA_VERSION,
        'source': {'file': repository_relative(video), 'sha256': source_sha256, 'frame_rate': frame_rate,
                   'width': width, 'height': height, 'frames': len(frames),
                   'time_base_numerator': time_base_numerator, 'time_base_denominator': time_base_denominator},
        'stage_one': {
            'profile': profile,
            'composition': 'vision.worker._load_otvision and vision.worker.run_worker, in-process, offline, every frame',
            'arguments': {**arguments, 'opencv_threads': OPENCV_THREADS},
            'detector': {'model': runtime['model'], 'weights': repository_relative(weights),
                         'weights_sha256': file_sha256(weights), 'confidence': detector_settings.conf,
                         'nms_iou': detector_settings.iou, 'input_size': detector_settings.img_size,
                         'classes': list(worker.CLASSES)},
            'runtime': {key: value for key, value in runtime.items() if key not in ('model', 'tracker')},
            'tracker': {'name': runtime['tracker'], **trackers.config},
        },
    }
    return StageOneRun(header, tuple(frames))


def write_observations(dataset_directory: Path, run: StageOneRun) -> Path:
    path = Path(dataset_directory) / OBSERVATIONS_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + '.partial')
    lines = [json.dumps(run.header, separators=(',', ':'), allow_nan=False)]
    for frame in run.frames:
        objects = [[item.source_track_id, item.label, item.confidence, list(item.box), item.confirmed]
                   for item in frame.objects]
        lines.append(json.dumps([frame.frame_index, frame.pts, objects], separators=(',', ':'), allow_nan=False))
    with partial.open('wb') as raw:
        # A fixed modification time and no file name keep the archive bytes reproducible.
        with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as stream:
            stream.write(('\n'.join(lines) + '\n').encode('utf-8'))
    os.replace(partial, path)
    return path


def read_observations(dataset_directory: Path) -> StageOneRun:
    path = Path(dataset_directory) / OBSERVATIONS_NAME
    with gzip.open(path, 'rb') as raw, io.TextIOWrapper(raw, encoding='utf-8') as stream:
        header = json.loads(stream.readline())
        if header.get('schema_version') != OBSERVATIONS_SCHEMA_VERSION:
            raise ValueError('Unsupported stage-one observations schema_version')
        frames = []
        for line in stream:
            frame_index, pts, objects = json.loads(line)
            frames.append(TrackedFrame(frame_index, pts, tuple(
                TrackedObject(source_track_id, label, confidence, tuple(box), confirmed)
                for source_track_id, label, confidence, box, confirmed in objects)))
    if [frame.frame_index for frame in frames] != list(range(header['source']['frames'])):
        raise ValueError('Stage-one observations do not cover every source frame exactly once')
    return StageOneRun(header, tuple(frames))


def elapsed_microseconds(run: StageOneRun) -> dict[int, int]:
    """Map each frame index to its presentation time since the first frame."""
    source, first_pts = run.header['source'], run.frames[0].pts
    time_base = Fraction(source['time_base_numerator'], source['time_base_denominator'])
    return {frame.frame_index: round((frame.pts - first_pts) * time_base * 1_000_000) for frame in run.frames}


def confirmed_tracks(run: StageOneRun) -> dict[int, dict[str, Any]]:
    """Summarise each track from its confirmed observations, the only ones the product saves."""
    elapsed = elapsed_microseconds(run)
    tracks: dict[int, dict[str, Any]] = {}
    for frame in run.frames:
        for item in frame.objects:
            if not item.confirmed:
                continue
            track = tracks.setdefault(item.source_track_id, {'first_frame_index': frame.frame_index, 'stamps': []})
            # The saved label follows the latest confirmed observation, as the product's track upsert does.
            track.update(observed_label=item.label, last_frame_index=frame.frame_index)
            track['stamps'].append(elapsed[frame.frame_index])
    return tracks


def has_minimum_classifier_evidence(stamps: list[int], policy: dict[str, Any]) -> bool:
    """Whether the production voting rule could ever classify a track seen at these times.

    The same condition as the first-pass windows in ``uvh26_shadow._first_plan``:
    enough observations one view separation apart, spanning the support span.
    """
    independent: list[int] = []
    for stamp in stamps:
        if not independent or stamp - independent[-1] >= policy['min_view_separation_us']:
            independent.append(stamp)
    return (len(independent) >= policy['min_supporting_views']
            and stamps[-1] - independent[0] >= policy['min_support_span_us'])


def sampled_frames(run: StageOneRun, tracks: dict[int, dict[str, Any]]) -> set[int]:
    """The frames production's first pass scores: the first of each interval in which a confirmed motor track is seen."""
    interval = query_aware_policy()['first_interval_us']
    elapsed = elapsed_microseconds(run)
    motor = {source_track_id for source_track_id, track in tracks.items() if track['observed_label'] in MOTOR_LABELS}
    first_in_interval: dict[int, int] = {}
    for frame in run.frames:
        if any(item.confirmed and item.source_track_id in motor for item in frame.objects):
            first_in_interval.setdefault(elapsed[frame.frame_index] // interval, frame.frame_index)
    return set(first_in_interval.values())


def _evenly_spread(views: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if len(views) <= limit:
        return views
    return [views[round(position * (len(views) - 1) / (limit - 1))] for position in range(limit)]


def choose_views(run: StageOneRun, tracks: dict[int, dict[str, Any]],
                 kept: Iterable[int]) -> tuple[dict[int, list[dict[str, Any]]], dict[str, int]]:
    """Choose each kept track's views with the product's independent-view selection.

    Returns the views per track and how many tracks needed the fallback or the cap.
    """
    width, height = run.header['source']['width'], run.header['source']['height']
    minimum_views = matching_policy()['min_supporting_views']
    elapsed = elapsed_microseconds(run)
    sampled = sampled_frames(run, tracks)
    candidates: dict[int, list[dict[str, Any]]] = {source_track_id: [] for source_track_id in kept}
    for frame in run.frames:
        for item in frame.objects:
            if item.confirmed and item.source_track_id in candidates and item.box[0] < item.box[2] and item.box[1] < item.box[3]:
                # The track's own stage-one box stands in for a classifier match: full overlap, detector confidence.
                stand_in = TrackMatch(item.label, None, item.confidence, 1.0)
                candidates[item.source_track_id].append({
                    'frame_index': frame.frame_index, 'box': item.box,
                    'sample': uvh_view_selection.view(elapsed[frame.frame_index], stand_in, item.box, width, height)})

    def independent(pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        selected = {sample.stamp for sample in uvh_view_selection.select_views([view['sample'] for view in pool])}
        return [view for view in pool if view['sample'].stamp in selected]

    chosen: dict[int, list[dict[str, Any]]] = {}
    counts = {'fallback_tracks': 0, 'capped_tracks': 0}
    for source_track_id, pool in candidates.items():
        views = independent([view for view in pool if view['frame_index'] in sampled])
        if len(views) < minimum_views:
            views = independent(pool)
            counts['fallback_tracks'] += 1
        counts['capped_tracks'] += len(views) > MAX_CANDIDATE_VIEWS
        chosen[source_track_id] = _evenly_spread(views, MAX_CANDIDATE_VIEWS)
    return chosen, counts


def track_identifier(source_track_id: int) -> str:
    return f't{source_track_id:06d}'


def build_manifest(run: StageOneRun, *, dataset_id: str, source_license: str, source_attribution: str) -> dict[str, Any]:
    """Derive the manifest from stage-one observations alone."""
    source = run.header['source']
    width, height = source['width'], source['height']
    policy = matching_policy()
    tracks = confirmed_tracks(run)
    dropped: Counter[str] = Counter()
    kept = []
    for source_track_id, track in sorted(tracks.items()):
        if track['observed_label'] not in MOTOR_LABELS:
            dropped['not_a_motor_vehicle_label'] += 1
        elif not has_minimum_classifier_evidence(track['stamps'], policy):
            dropped['shorter_than_minimum_classifier_evidence'] += 1
        else:
            kept.append(source_track_id)
    views, selection_counts = choose_views(run, tracks, kept)
    manifest_tracks = []
    for source_track_id in kept:
        track, track_id = tracks[source_track_id], track_identifier(source_track_id)
        manifest_views = []
        for index, view in enumerate(views[source_track_id]):
            view_id = f'v{index:02d}'
            left, top, right, bottom = view['box']
            manifest_views.append({
                'view_id': view_id, 'frame_index': view['frame_index'],
                'box': [round(left * width, 3), round(top * height, 3), round(right * width, 3), round(bottom * height, 3)],
                'crop': f'{CROPS_DIRECTORY}/{track_id}/{view_id}.jpg'})
        manifest_tracks.append({
            'track_id': track_id, 'source_track_id': source_track_id, 'observed_label': track['observed_label'],
            'first_frame_index': track['first_frame_index'], 'last_frame_index': track['last_frame_index'],
            'confirmed_observations': len(track['stamps']),
            'duration_us': track['stamps'][-1] - track['stamps'][0], 'views': manifest_views})
    unconfirmed = {item.source_track_id for frame in run.frames for item in frame.objects} - tracks.keys()
    return {
        'schema_version': contract.SCHEMA_VERSION,
        'dataset_id': dataset_id,
        'source': {'file': source['file'], 'sha256': source['sha256'], 'license': source_license, 'attribution': source_attribution,
                   'frame_rate': source['frame_rate'], 'width': width, 'height': height, 'frames': source['frames'],
                   'time_base_numerator': source['time_base_numerator'],
                   'time_base_denominator': source['time_base_denominator']},
        'tracker': {
            **run.header['stage_one'],
            'observations': OBSERVATIONS_NAME,
            'frame_index': 'zero-based position in decode order of the first video stream',
            'view_selection': {
                'rule': VIEW_SELECTION_RULE,
                'policy': uvh_view_selection.SELECTION_POLICY,
                'candidates': 'confirmed observations on the frames the production recording classifier scores first: '
                              'the first frame of each first_interval_us in which a confirmed motor track is seen',
                'selection': 'the largest set of views at least min_view_separation_us apart, then the highest total '
                             'quality from vision.uvh_view_selection.view (native size, distance from the picture edge, '
                             'stage-one confidence)',
                'fallback': 'a track with fewer than min_supporting_views such views draws on all its confirmed frames',
                'cap': 'a track with more than max_views_per_track views keeps that many, evenly spread',
                'first_interval_us': query_aware_policy()['first_interval_us'],
                'min_view_separation_us': policy['min_view_separation_us'],
                'min_supporting_views': policy['min_supporting_views'],
                'max_views_per_track': MAX_CANDIDATE_VIEWS,
                **selection_counts},
            'passage_rule': {
                'rule': PASSAGE_RULE,
                'description': 'kept when the tracker confirmed the track, its saved label is a motor vehicle, and its '
                               'confirmed observations could satisfy the production voting rule',
                'motor_labels': sorted(MOTOR_LABELS),
                'min_supporting_views': policy['min_supporting_views'],
                'min_view_separation_us': policy['min_view_separation_us'],
                'min_support_span_us': policy['min_support_span_us'],
                'tracks_seen': len(tracks) + len(unconfirmed),
                'tracks_dropped': {'never_confirmed': len(unconfirmed), **dict(sorted(dropped.items()))},
                'tracks_kept': len(manifest_tracks)},
            'crops': {'margin_fraction': CROP_MARGIN, 'jpeg_quality': JPEG_QUALITY},
        },
        'tracks': manifest_tracks,
    }


def wanted_crops(manifest: dict[str, Any]) -> dict[int, list[tuple[str, tuple[int, int, int, int]]]]:
    """Group the manifest's crops by the frame they are cut from."""
    width, height = manifest['source']['width'], manifest['source']['height']
    wanted: dict[int, list[tuple[str, tuple[int, int, int, int]]]] = {}
    for track in manifest['tracks']:
        for view in track['views']:
            wanted.setdefault(view['frame_index'], []).append((view['crop'], crop_bounds(view['box'], width, height)))
    return wanted


def decoded_frames(video: Path, pixel_format: str, wanted_frame_indices: Iterable[int]) -> Iterator[tuple[int, int, Any]]:
    """Decode the video once in order and yield (frame_index, pts, pixels) for the wanted frames."""
    import av

    remaining = set(wanted_frame_indices)
    with av.open(str(video), mode='r', options=_DECODE_OPTIONS) as container:
        stream = container.streams.video[0]
        stream.thread_type = 'AUTO'
        for frame_index, frame in enumerate(container.decode(stream)):
            if not remaining:
                break
            if frame_index in remaining:
                remaining.discard(frame_index)
                yield frame_index, frame.pts, frame.to_ndarray(format=pixel_format)
    if remaining:
        raise ValueError(f'The video ended before {len(remaining)} wanted frames were decoded')


def write_crops(video: Path, dataset_directory: Path, manifest: dict[str, Any], frame_pts: dict[int, int]) -> int:
    """Cut every manifest crop from the original pixels; returns the number written."""
    import cv2

    dataset_directory = Path(dataset_directory)
    wanted = wanted_crops(manifest)
    written = 0
    for frame_index, pts, pixels in decoded_frames(video, 'bgr24', wanted):
        if pts != frame_pts[frame_index]:
            raise ValueError(f'Frame {frame_index} decoded with a different timestamp than stage one saw')
        for crop, (left, top, right, bottom) in wanted[frame_index]:
            path = dataset_directory / crop
            path.parent.mkdir(parents=True, exist_ok=True)
            if not cv2.imwrite(str(path), pixels[top:bottom, left:right], [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]):
                raise OSError(f'Could not write {path}')
            written += 1
    return written


def build_dataset(video: Path, dataset_directory: Path, *, weights: Path, dataset_id: str, source_license: str,
                  source_attribution: str, reuse_observations: bool = False, profile: str = LIVE_PROFILE,
                  recording_model_sha256: str | None = None,
                  progress: Callable[[int], None] | None = None) -> dict[str, Any]:
    """Run stage one (or reuse its saved observations), then write the crops and the manifest."""
    video, dataset_directory = Path(video), Path(dataset_directory)
    if reuse_observations:
        run = read_observations(dataset_directory)
        if run.header['source']['sha256'] != file_sha256(video):
            raise ValueError('Saved stage-one observations belong to a different video')
        # Observations saved before profiles existed carry no name; all of them came from the live profile.
        saved_profile = run.header['stage_one'].get('profile', LIVE_PROFILE)
        if saved_profile != profile:
            raise ValueError(f'Saved stage-one observations were made with the {saved_profile} profile')
    else:
        run = run_stage_one(video, weights, profile=profile, recording_model_sha256=recording_model_sha256,
                            progress=progress)
        write_observations(dataset_directory, run)
    manifest = contract.validate_manifest(build_manifest(
        run, dataset_id=dataset_id, source_license=source_license, source_attribution=source_attribution))
    # Crops of an earlier build may belong to views that no longer exist.
    shutil.rmtree(dataset_directory / CROPS_DIRECTORY, ignore_errors=True)
    write_crops(video, dataset_directory, manifest, {frame.frame_index: frame.pts for frame in run.frames})
    contract.write_manifest(dataset_directory, manifest)
    return manifest
