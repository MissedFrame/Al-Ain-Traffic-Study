"""Compare FP32 and TF32 on the same saved YOLOv8m-1280 recording frames."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime
from hashlib import file_digest, sha256
from itertools import count
import json
from pathlib import Path
from queue import Empty
import re
from statistics import fmean, median, quantiles
import sys
from time import perf_counter
from uuid import UUID


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'vision'))

from study_classification import visual_pilot_crops as sealed


INPUT_SIZE = 1280
CPU_THREADS = 6
PROFILES = {'fp32': 0, 'tf32': 1}


def file_sha256(path):
    before = sealed._owned(path)
    with path.open('rb') as handle:
        digest = file_digest(handle, 'sha256').hexdigest()
    if sealed._owned(path) != before:
        raise ValueError(f'Input changed while reading {path.name}')
    return digest


def frame_signature(objects):
    rows = sorted(objects, key=lambda item: item['track_id'])
    identities = [row['track_id'] for row in rows]
    assignments = [(row['label'], row['confirmed'], row['observed']) for row in rows]
    boxes = [row['box'] for row in rows]
    return tuple(sealed._digest(sealed._canonical(values)) for values in (identities, assignments, boxes))


def native_clock(source_time):
    return tuple(source_time[key] for key in ('pts', 'time_base_num', 'time_base_den'))


def saved_trace(path, run, frame_count, *, signature=None):
    """Verify the original worker trace and read an exact chronological prefix."""
    digest = sha256()
    clocks, signatures = [], []
    import gzip
    archive = path.with_suffix('.ndjson.gz')
    if archive.exists():
        if path.exists():
            raise ValueError('Ambiguous worker evidence')
        path = archive
    before = sealed._owned(path)
    with (gzip.open(path, 'rb') if path == archive else path.open('rb')) as stream:
        header = stream.readline()
        digest.update(header)
        ready = json.loads(header)
        if ready.get('type') != 'ready' or ready.get('session_id') != run['session_id']:
            raise ValueError('Worker trace ready event does not match the run')
        for frame_id, line in enumerate(stream, 1):
            digest.update(line)
            if frame_id > frame_count:
                continue
            frame = json.loads(line)
            if (frame.get('type') != 'frame' or frame.get('frame_id') != frame_id or
                    frame.get('session_id') != run['session_id']):
                raise ValueError('Saved worker trace is not a chronological frame sequence')
            clock = native_clock(frame['source_time'])
            if clock[1:] != (run['time_base_num'], run['time_base_den']) or (
                    clock[0] <= clocks[-1][0] if clocks else clock[0] != run['first_pts']):
                raise ValueError('Saved worker trace does not match the native recording timeline')
            clocks.append(clock)
            signatures.append(signature(frame) if signature else frame_signature(frame['objects']))
    if (len(clocks) != frame_count or sealed._owned(path) != before or
            digest.hexdigest() != run['worker_trace_sha256']):
        raise ValueError('Worker trace differs from the sealed completed run')
    return clocks, signatures


def stage_summary(values):
    return {'mean': round(fmean(values), 3), 'p50': round(median(values), 3),
            'p95': round(quantiles(values, n=100, method='inclusive')[94] if len(values) > 1 else values[0], 3)}


def compare_frames(baseline, candidate):
    counts = Counter()
    for expected, actual in zip(baseline, candidate, strict=True):
        if expected[0] != actual[0]:
            counts['track_ids'] += 1
        if expected[:2] != actual[:2]:
            counts['identity_label_or_state'] += 1
        if expected != actual:
            counts['identity_label_state_or_box'] += 1
    return {name: counts[name] for name in ('track_ids', 'identity_label_or_state', 'identity_label_state_or_box')}


def read_frame(reader):
    while True:
        if not reader.errors.empty():
            raise RuntimeError('Native video decoder reported an error') from reader.errors.get_nowait()
        try:
            return reader.frames.get(timeout=.25)
        except Empty:
            if reader.ended.is_set() and reader.errors.empty():
                raise ValueError('The retained recording ended before its saved frame sequence')


def benchmark_profile(profile, media, weights, run, clocks, av):
    from vision import worker

    load_started = perf_counter()
    detector, tracker, runtime = worker._load_otvision(
        weights, cpu_threads=CPU_THREADS, device='cuda', engine='onnxruntime', input_size=INPUT_SIZE,
        tracker_profile=worker.RECORDING_TRACKER_PROFILE, onnx_use_tf32=PROFILES[profile],
    )
    predictor = detector._model.predictor
    options = predictor.model.session.get_provider_options()['CUDAExecutionProvider']
    if options.get('use_tf32') != str(PROFILES[profile]) or runtime['fallback_reason'] is not None:
        raise RuntimeError(f'The requested {profile.upper()} CUDA session was not activated')
    measured = {}

    def collect_timing(active_predictor):
        measured.update(active_predictor.results[0].speed)

    predictor.add_callback('on_predict_batch_end', collect_timing)
    model_load_seconds = perf_counter() - load_started
    reader = worker.LatestFrameReader(
        str(media), offline=True, av_module=av, offline_origin=run['origin'],
        offline_origin_kind=run['origin_kind'], source_epoch=run['source_epoch'],
    )
    phases = defaultdict(list)
    observations = []
    track_labels = {}
    tracker_ids = count(1)
    started = perf_counter()
    try:
        reader.start()
        for frame_id, expected in enumerate(clocks, 1):
            read_started = perf_counter()
            frame = read_frame(reader)
            ready = perf_counter()
            if frame.frame_id != frame_id or native_clock(frame.source_time) != expected:
                raise ValueError(f'{profile} replay differs from the saved timeline at frame {frame_id}')
            measured.clear()
            analyzed = worker.analyze_frame(frame, detector, tracker, tracker_ids, run['session_id'])
            phases['ready_queue_wait'].append((ready - read_started) * 1000)
            phases['analyze_frame'].append((perf_counter() - ready) * 1000)
            phases['yolo_preprocess'].append(measured['preprocess'])
            phases['ort_inference_including_transfers'].append(measured['inference'])
            phases['yolo_postprocess'].append(measured['postprocess'])
            phases['tracking'].append(analyzed.metadata['stages_ms']['tracking'])
            phases['annotate'].append(analyzed.metadata['stages_ms']['annotate'])
            objects = analyzed.metadata['objects']
            observations.append(frame_signature(objects))
            track_labels.update({obj['track_id']: obj['label'] for obj in objects if obj['confirmed']})
            if frame_id % 100 == 0:
                print(f'{profile} {frame_id}/{len(clocks)} frames', file=sys.stderr, flush=True)
        wall_seconds = perf_counter() - started
        if reader.metrics()['frames_replaced']:
            raise ValueError('Offline benchmark replaced an input frame')
    finally:
        reader.close()
    summary = {'runtime': runtime, 'cuda_provider_use_tf32': options['use_tf32'],
               'model_setup_and_warmup_seconds': round(model_load_seconds, 3),
               'wall_seconds': round(wall_seconds, 3), 'analyzed_fps': round(len(clocks) / wall_seconds, 3),
               'frames': len(clocks), 'frames_rejected_or_replaced': 0,
               'confirmed_ids': len(track_labels), 'confirmed_ids_by_last_label': dict(Counter(track_labels.values())),
               'stage_ms': {key: stage_summary(values) for key, values in phases.items()}}
    return summary, observations


def tensorrt_availability(ort):
    import ctypes
    import os

    if os.name != 'nt' or 'TensorrtExecutionProvider' not in ort.get_available_providers():
        return {'state': 'provider_unavailable'}
    missing = []
    for name in ('nvinfer_10.dll', 'nvonnxparser_10.dll', 'nvinfer_plugin_10.dll'):
        try:
            ctypes.WinDLL(name)
        except OSError:
            missing.append(name)
    if missing:
        return {'state': 'required_dlls_not_loadable', 'dlls': missing}
    return {'state': 'provider_listed_and_required_dlls_loadable', 'fp16_inference_tested': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--studio-root', type=Path, default=ROOT / 'data/studio')
    parser.add_argument('--output', type=Path, help='New JSON file outside Studio data')
    parser.add_argument('--max-frames', type=int, help='Benchmark a chronological prefix instead of the whole run')
    args = parser.parse_args(argv)
    from study_classification.live_uvh_lock import gpu_reservation
    try:
        with gpu_reservation(ROOT):
            return _run(args, parser)
    except BlockingIOError as error:
        parser.exit(1, f'{error}\n')


def _run(args, parser):
    try:
        if str(UUID(args.run_id)) != args.run_id:
            raise ValueError('Expected a canonical saved run UUID')
        studio = args.studio_root.resolve(strict=True)
        run_directory = studio / 'runs' / args.run_id
        run, _ = sealed._sealed_run(run_directory)
        profile, _ = sealed._json(run_directory / 'worker-ready.json')
        if (profile.get('execution_provider') != 'CUDAExecutionProvider' or profile.get('use_tf32') != 0 or
                profile.get('recording_analysis_profile', {}).get('input_size') != INPUT_SIZE):
            raise ValueError('Select a saved YOLOv8m-1280 CUDA recording with the production FP32 profile')
        if args.max_frames is not None and args.max_frames < 1:
            raise ValueError('Benchmark frame limit must be positive')
        frame_count = (run['accepted_frames'] if args.max_frames is None
                       else min(args.max_frames, run['accepted_frames']))
        timestamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')
        output = (args.output or ROOT / 'output/vision/yolo-precision' / args.run_id / f'{timestamp}.json').resolve()
        if output.suffix.lower() != '.json' or output.is_relative_to(studio) or output.exists():
            raise ValueError('Benchmark output must be a new .json file outside the Studio data directory')

        model_sha = run['model_sha256']
        if not re.fullmatch(r'[0-9a-f]{64}', model_sha) or model_sha != profile['recording_analysis_profile']['model_sha256']:
            raise ValueError('The saved worker profile does not identify the same pinned model as the run')
        media = run_directory / 'retained-input.mp4'
        weights = studio / f'yolov8m-1280-{model_sha}.onnx'
        if file_sha256(media) != run['input_sha256'] or file_sha256(weights) != model_sha:
            raise ValueError('Retained recording or pinned weights differ from the completed run')
        clocks, recorded = saved_trace(run_directory / 'worker.ndjson', run, frame_count)

        # Initialize native decoding before the Windows CUDA runtime, as the production worker does.
        import av
        import onnxruntime as ort

        reports, outputs = {}, {}
        for name in PROFILES:
            report, observations = benchmark_profile(name, media, weights, run, clocks, av)
            reports[name] = report
            outputs[name] = observations
        if file_sha256(media) != run['input_sha256'] or file_sha256(weights) != model_sha:
            raise ValueError('Retained recording or pinned weights changed while benchmarking')

        result = {'run_id': args.run_id, 'input_sha256': run['input_sha256'], 'weights_sha256': model_sha,
                  'native_pts_sha256': sealed._digest(sealed._canonical(clocks)), 'source_frames': run['accepted_frames'],
                  'benchmarked_frames': frame_count, 'input_size': INPUT_SIZE, 'cpu_threads': CPU_THREADS,
                  'ort_version': ort.__version__, 'pinned_cuda_runtime_sha256': profile['runtime_manifest_sha256'],
                  'scope': 'Unpaced chronological decode, YOLO and tracker. JPEG publishing and database drain are outside this timing.',
                  'profiles': reports, 'tensorrt': tensorrt_availability(ort), 'changed_frames': {
                      'fp32_vs_saved': compare_frames(recorded, outputs['fp32']),
                      'tf32_vs_fp32': compare_frames(outputs['fp32'], outputs['tf32'])}}
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('x', encoding='utf-8', newline='\n') as handle:
            json.dump(result, handle, indent=2, allow_nan=False)
            handle.write('\n')
        print(output)
    except (ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        parser.exit(1, f'YOLO detector benchmark failed: {error}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
