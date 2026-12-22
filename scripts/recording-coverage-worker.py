"""Fresh FP32 recording and UVH passes for the owner's isolated coverage comparison."""
from __future__ import annotations

from hashlib import sha256
from itertools import count
import json
from pathlib import Path
import re
import runpy
import sys
from time import perf_counter
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def signature(frame):
    """Include every reported object field and track termination, omit volatile timings and JPEGs."""
    stable = (frame['frame_id'], frame['width'], frame['height'], frame['tracking'],
              sorted(frame['objects'], key=lambda row:row['track_id']))
    return sha256(json.dumps(stable, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).digest()


def tracking(run_id, lookahead, progress):
    bench = runpy.run_path(str(ROOT/'scripts/benchmark-recording-detector.py'))
    sealed = bench['sealed']
    studio = ROOT/'data/studio'
    directory = studio/'runs'/run_id
    run, _ = sealed._sealed_run(directory)
    ready, _ = sealed._json(directory/'worker-ready.json')
    model_sha = run['model_sha256']
    profile = ready['recording_analysis_profile']
    if (not re.fullmatch('[a-f0-9]{64}', model_sha) or profile['model_sha256'] != model_sha
            or ready['execution_provider'] != 'CUDAExecutionProvider' or ready['use_tf32'] != 0
            or profile['input_size'] != 1280 or profile['tracker']['algorithm'] != 'motion_v2'):
        raise ValueError('Expected the production CUDA FP32 1280 recording profile')
    media = directory/'retained-input.mp4'
    weights = studio/f'yolov8m-1280-{model_sha}.onnx'

    def verify_inputs():
        if (bench['file_sha256'](media) != run['input_sha256']
                or bench['file_sha256'](weights) != model_sha):
            raise ValueError('The saved recording or detector differs from its receipt')

    verify_inputs()
    total = run['accepted_frames']
    clocks, saved = bench['saved_trace'](directory/'worker.ndjson', run, total, signature=signature)
    # As in the production worker, initialize native decoding before CUDA.
    import av
    import onnxruntime
    from vision import worker
    from vision.recording_lookahead import ordered_frames

    if profile['tracker_profile'] != worker.RECORDING_TRACKER_PROFILE:
        raise ValueError('Unexpected saved recording tracker')
    detector, tracker, runtime = worker._load_otvision(
        weights, cpu_threads=bench['CPU_THREADS'], device='cuda', engine='onnxruntime',
        input_size=1280, tracker_profile=worker.RECORDING_TRACKER_PROFILE, onnx_use_tf32=0)
    options = detector._model.predictor.model.session.get_provider_options()['CUDAExecutionProvider']
    if options.get('use_tf32') != '0' or runtime['fallback_reason'] is not None:
        raise RuntimeError('The comparison requires FP32 GPU inference without fallback')
    reader = worker.LatestFrameReader(
        str(media), offline=True, av_module=av, offline_origin=run['origin'],
        offline_origin_kind=run['origin_kind'], source_epoch=run['source_epoch'])
    ids = count(1)
    confirmed = set()
    digest = sha256()
    started = perf_counter()
    try:
        reader.start()
        with ordered_frames(reader, detector, total, enabled=lookahead) as frames:
            for index, (frame, clock, expected) in enumerate(zip(frames, clocks, saved, strict=True), 1):
                if bench['native_clock'](frame.source_time) != clock:
                    raise ValueError(f'Native time differs at frame {index}')
                data = worker.analyze_frame(frame, detector, tracker, ids, run['session_id']).metadata
                observed = signature(data)
                if observed != expected:
                    raise ValueError(f'Tracking changed at frame {index}. Saved coordinates cannot be reused.')
                digest.update(json.dumps(clock).encode())
                digest.update(observed)
                confirmed.update(row['track_id'] for row in data['objects'] if row['confirmed'])
                if index % 100 == 0:
                    progress(index)
        elapsed = perf_counter() - started
        replaced = reader.metrics()['frames_replaced']
        if replaced or not reader.errors.empty():
            raise ValueError('The recording decoder replaced a frame or reported an error')
    finally:
        reader.close()
    verify_inputs()
    return dict(frames=total, total_tracks=len(confirmed), tracking_sha256=digest.hexdigest(),
                replaced=replaced, tracking_seconds=elapsed, tracking_fps=total/elapsed,
                detector_sha256=model_sha, input_sha256=run['input_sha256'], source_run=run_id,
                tracker=profile['tracker'], ort=onnxruntime.__version__, provider='CUDAExecutionProvider',
                use_tf32=False, lookahead=lookahead)


def diagnostic_preview(rows, limit=12):
    """Bound the owner's on-screen queue. The archive contains every track and observation."""
    ranked = sorted((r for r in rows if r['temporal_rank']), key=lambda r:r['temporal_rank'])
    links = (r for r in rows if r['fragment_to'] is not None)
    return dict(
        temporal_preview=[dict(track=r['source_track_id'], leader=r['temporal_leader'],
                               views=sum(r['temporal']['independent_leaders'].values()))
                          for r in ranked[:limit]],
        fragment_preview=[dict(track=r['source_track_id'], successor=r['fragment_to'],
                               gap_ms=r['fragment']['gap_us']/1000) for r in list(links)[:limit]])


def scoring(run_id, candidate, lookahead, directory):
    from study_classification.coverage_review import score_coverage
    from study_classification.recording_uvh26 import _detector
    load = runpy.run_path(str(ROOT/'scripts/compare-recording-uvh.py'))['load_recording']
    evidence = load(ROOT, run_id)
    tracked = json.loads((directory/'tracking.json').read_bytes())
    if (tracked['source_run'] != run_id or tracked['lookahead'] != lookahead
            or tracked['input_sha256'] != evidence.run['input_sha256']
            or tracked['frames'] != len(evidence.clocks)
            or evidence.baseline_metadata['policy']['policy_id'] != 'uvh26_revised_matching_v1'):
        raise ValueError('Tracking pass does not match the revised classification source')
    detector = _detector(ROOT, 'cuda', None)
    rows, summary = score_coverage(evidence, detector, candidate=candidate)
    if candidate:
        summary.update(diagnostic_preview(rows))
    write(directory/'tracks.json', rows)
    return dict(summary, source_run=run_id, baseline_sha256=evidence.baseline_digest,
                model_sha256=detector.provenance['checkpoint_sha256'],
                trajectory_sha256=evidence.source['trajectory_sha256'])


def write(path, obj):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(obj, stream, allow_nan=False, separators=(',', ':'))


def main(job, key, run_id, mode, stage, scheduling):
    if (str(UUID(run_id)) != run_id or str(UUID(job)) != job or key not in ('90','180',run_id)
            or mode not in ('production','candidate') or stage not in ('tracking','scoring')
            or scheduling not in ('serial','parallel') or (mode == 'candidate' and scheduling != 'parallel')):
        raise ValueError('Unexpected comparison parameters')
    directory = ROOT/'output/vision/profile-comparisons'/job/key/mode
    if directory.resolve() != directory or not directory.is_dir():
        raise ValueError('Expected a local comparison directory')
    candidate = mode == 'candidate'
    lookahead = scheduling == 'parallel'

    def progress(n):
        print(f'processed {n}', flush=True)

    if stage == 'tracking':
        data = tracking(run_id, lookahead, progress)
    else:
        data = scoring(run_id, candidate, lookahead, directory)
    write(directory/(stage+'.json'), data)


if __name__ == '__main__':
    main(*sys.argv[1:])
