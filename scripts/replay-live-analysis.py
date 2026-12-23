"""Pace local demo files through the actual host tracker. No camera, RTSP or survey database."""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
from hashlib import file_digest
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend/src'))
from traffic_api.analysis import AnalysisSupervisor
from traffic_api.live_profile import PROFILES, resolve_profile, worker_environment
from traffic_api.passage_engine import VEHICLE_LABELS, validate_config, _advance_validated
from traffic_api.live_uvh_preview import LivePreview
from traffic_api.live_uvh_store import LiveUVHStore
from traffic_api.process_job import ProcessJob
from traffic_api.python_runtime import environment_python

LINE = validate_config(dict(algorithm='line_crossing_v1', anchor='bottom_center',
    start=[.03, .66], end=[.97, .66], deadband=.005, stable_observations=2,
    max_gap_seconds=.5, timezone_name='Asia/Dubai', positive_label='Approaching',
    negative_label='Receding', eligible_labels=list(VEHICLE_LABELS), repeat_policy='every_stable_crossing'))


def p95(values):
    return round(sorted(values)[math.ceil(.95*len(values))-1], 2) if values else None


@contextmanager
def isolated_worker(proc, seconds, preview, *, previous=False):
    """On interruption, close only the process tree that this run created."""
    job = None
    watchdog = threading.Timer(seconds+240, proc.kill)
    watchdog.daemon = True
    try:
        job = ProcessJob(proc)
        watchdog.start()
        if preview.store:
            preview.store.open()
            if previous:
                from vision.live_uvh import LEGACY_POLICY_ID
                preview.begin(preview.session, policy_id=LEGACY_POLICY_ID)
            else:
                preview.begin(preview.session)
        yield
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
        if job:
            job.close()
        if preview.store:
            preview.finish()
            preview.store.close()


def digest(path):
    with path.open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def replay(seconds, mode, hz, limit=None, *, divider=None, continuity=False, size=640, preview_hz=None,
           profile='standard', comparison=False, source_file=None, source_frames=None, progress=None,
           previous=False, evidence_review=False):
    if evidence_review and (previous or comparison or profile != 'review' or mode != 'gpu'
                            or not continuity or size != 640 or hz != 10):
        raise ValueError('Evidence review requires its own 10 Hz GPU replay with standard tracking')
    if previous and (profile != 'standard' or comparison or mode != 'gpu'):
        raise ValueError('Previous matching is only available for standard GPU replays')
    if comparison and (profile != 'review' or mode != 'gpu' or not continuity or size != 640 or hz != 10):
        raise ValueError('Comparison requires the square 10 Hz review profile with continuity')
    if profile != 'standard' and (size != 640 or mode != 'gpu'):
        raise ValueError('Candidate profiles require --mode gpu --size 640')
    sid = str(uuid4())
    clip = source_file or ROOT / f'output/vision/road-traffic-demo/road-traffic-demo-first-{seconds}-seconds.mp4'
    expected_frames = source_frames if source_file else {90:2251,180:4501}.get(seconds)
    if not clip.is_file():
        raise FileNotFoundError(f'Missing local demo clip: {clip}')
    with clip.open('rb') as media:
        clip_hash = file_digest(media, 'sha256').hexdigest()
    dest = ROOT / 'output/vision/live-replays' / sid
    dest.mkdir(parents=True)
    weights = ROOT / ('models/weights/yolov8n.onnx' if size == 640 else 'models/weights/candidates/yolov8m-1280.onnx')
    config = resolve_profile(profile, weights, 6, 'any')
    weights = config.weights
    evidence = dest / 'uvh-review.ndjson' if config.review else None
    validator = AnalysisSupervisor(environment_python(ROOT/'vision-openvino/.venv'), ROOT/'vision/worker.py',
        weights, str(clip), dest, lambda: False, input_size=size,
        max_fps=30, cpu_threads=config.threads, cpu_core_type=config.core_type,
        input_height=config.input_height, requested_engine='openvino')
    cmd = validator._worker_args(sid)
    cmd[cmd.index('--source')] = '--simulate-live'
    preview = LivePreview()
    preview.divider, preview.continuity, preview.input_size = divider, continuity, size
    preview.input_height = config.input_height
    if divider:
        cmd.extend(['--live-divider', *map(str,divider)])
    if continuity:
        cmd.append('--live-continuity')
    if preview_hz:
        cmd.extend(['--live-preview-hz', str(preview_hz)])
        validator.preview_hz = preview.preview_hz = preview_hz
    if mode=='gpu':
        preview.enabled, preview.hz = True, hz
        preview.camera_id = str(uuid4())
        # No survey database access. Store experimental revisions only.
        preview.store = LiveUVHStore(dest/'test-only.sqlite3', None)
        preview.store.bind_camera(preview.camera_id)
        preview.session = sid

    if mode != 'control':
        cmd.extend(['--live-uvh-hz', str(hz)])
    if mode == 'overload':
        cmd.extend(['--simulate-uvh-delay-ms', '230'])
    if limit:
        cmd.extend(['--max-frames', str(limit)])
    states, confirmed, labels, first_class = {}, {}, {}, {}
    points = {}
    max_gap = 0
    coverage_gaps = []
    image_count = 0
    last_pts = None
    latencies, times, scoring, events = [], [], [], []
    review_samples = []
    stages = defaultdict(list)
    metrics, runtime, final, last = {}, {}, None, {}
    print(f'Start {seconds}s {mode} {dest}', flush=True)
    env = worker_environment(evidence)
    env.pop('TRAFFIC_EVIDENCE_REVIEW', None)
    if evidence_review:
        env['TRAFFIC_EVIDENCE_REVIEW'] = '1'
    env.pop('TRAFFIC_UVH_LEGACY_MATCHING', None)
    if previous:
        env['TRAFFIC_UVH_LEGACY_MATCHING'] = '1'
    for flag in ('TRAFFIC_COMPARE_UVH', 'TRAFFIC_COMPARE_MOTION'):
        env.pop(flag, None)
        if comparison:
            env[flag] = '1'
    next_update = 0
    with (dest/'worker.log').open('wb') as err, (dest/'observations.ndjson').open('w', encoding='utf8') as trace, \
            subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                             stderr=err, stdin=subprocess.DEVNULL) as proc:
        with isolated_worker(proc, seconds, preview, previous=previous):
            for line in proc.stdout:
                raw = json.loads(line)
                if raw['session_id'] != sid:
                    raise ValueError('Cross-session output')
                if raw['type'] == 'ready':
                    runtime = raw
                    if preview.enabled and preview.bind_profile(raw.get('live_tracking_profile')) is False:
                        raise RuntimeError('Live tracker provenance mismatch')
                    if not raw.get('simulated_live') or validator._validate_runtime(raw,sid) is None:
                        raise RuntimeError('Incorrect test profile')
                elif raw['type'] == 'frame':
                    f = validator._validate_frame(raw, sid)
                    if not f:
                        raise ValueError(f"Rejected frame {raw['frame_id']}")
                    if preview.enabled:
                        preview.frame(f)
                    pts = raw['source_time']['relative_seconds']
                    if progress and pts >= next_update:
                        progress(pts, len(times)+1)
                        next_update = pts + 2
                    if last_pts is not None:
                        max_gap = max(max_gap, pts-last_pts)
                        if pts-last_pts > LINE['max_gap_seconds'] + .000001:
                            coverage_gaps.append(dict(start=last_pts, end=pts, frame=raw['frame_id']))
                    last_pts = pts
                    image_count += bool(raw.get('image_jpeg_base64'))
                    received = time.perf_counter()
                    decoded = raw.pop('simulated_decode_clock')
                    if type(decoded) not in (float, int) or not 0 <= received - decoded < 600:
                        raise ValueError('Invalid simulated decode clock')
                    times.append(received)
                    latencies.append((received - decoded)*1000)
                    for stage, value in raw['stages_ms'].items():
                        stages[stage].append(value)
                    for obj in raw['objects']:
                        if obj['label'] not in VEHICLE_LABELS or not obj.get('observed', True):
                            continue
                        key = obj['track_id']
                        if obj['confirmed']:
                            confirmed.setdefault(key, times[-1])
                        states[key], new = _advance_validated(LINE, states.get(key), box=obj['box'],
                            frame_id=raw['frame_id'], timestamp=raw['timestamp'], confirmed=obj['confirmed'], copy_state=False)
                        x1, _, x2, y = obj['box']
                        points[key,raw['frame_id']] = (pts,(x1+x2)/2,y)
                        for e in new:
                            ta,xa,ya = points[key,e['frame_before']]
                            tb,xb,yb = points[key,e['frame_after']]
                            alpha = (.66-ya)/(yb-ya) if ya!=yb else 0
                            events.append(dict(e, track_id=key, detector=obj['label'],
                                detector_label_at_confirmation=obj.get('detector_label'),
                                epoch=raw['source_time']['epoch'],
                                source_seconds=round(ta+(tb-ta)*alpha,6), x=round(xa+(xb-xa)*alpha,6),
                                confirmed_frame=raw['frame_id'], class_at_confirmation=labels.get(key,'PENDING')))
                    raw.pop('image_jpeg_base64', None)
                    last = raw
                elif raw['type'] == 'live_uvh':
                    sample = raw.pop('review_sample', None)
                    if sample is not None:
                        if (not evidence_review or len(sample) != 2 or type(sample[0]) is not int
                                or sample[0] <= (review_samples[-1][0] if review_samples else 0)
                                or (sample[1] is not None and
                                    (type(sample[1]) is not int or not 0 < sample[1] <= sample[0]))):
                            raise ValueError('Invalid scored frame record')
                        review_samples.append(sample)
                    if preview.enabled:
                        preview.packet(raw)
                    final = raw['state']
                    if raw['metrics'].get('scored',0) > metrics.get('scored',0):
                        scoring.append(raw['metrics']['latency_ms'])
                    metrics.update(raw['metrics'])
                    for row in raw['updates']:
                        key = row['track_id']
                        labels[key] = row['study_class']
                        if labels[key] in ('LV','MV','HV','MC'):
                            first_class.setdefault(key, time.perf_counter())
                trace.write(json.dumps(raw, separators=(',',':'))+'\n')
            if proc.wait(timeout=15):
                raise RuntimeError(f'Worker failed, see {dest}/worker.log')
    if len(times)<2 or (not limit and last['frame_id'] != expected_frames):
        raise RuntimeError('Incomplete simulated feed')
    if (not runtime or last['source_frames_decoded'] != len(times) + last['frames_replaced']) and not limit:
        raise RuntimeError('Frame ledger did not reconcile')
    elapsed = times[-1]-times[0]
    if not limit and abs(elapsed-seconds)>max(seconds*.05, 2):
        raise RuntimeError(f'Invalid pacing: {elapsed}')
    # A drained benchmark may have no confirmed vehicles to submit. Preserve
    # that coverage failure separately from an unavailable or failed model.
    empty_benchmark = (source_file is not None and not confirmed and not events
                       and metrics.get('sampled') == 0 and metrics.get('untimed') == 0)
    if mode!='control' and ((not metrics.get('scored') and not empty_benchmark)
                            or metrics.get('errors') or final!='stopped'):
        raise RuntimeError(f'Incomplete classification: {dest}')
    journal = preview.store.snapshot()['storage'] if preview.store else None
    if journal and (any(journal[k] for k in ('pending','dropped','conflicts','error'))
                    or preview.rejected or preview.waiting or journal['journaled'] != preview._last_vote):
        raise RuntimeError(f'Incomplete revision handoff: {journal}, rejected={preview.rejected}, deferred={len(preview.waiting)}')
    if mode=='overload' and not metrics.get('dropped'):
        raise RuntimeError('Overload injection did not exercise the drop policy')
    if len(set((e['track_id'],e['crossing_index']) for e in events)) != len(events):
        raise RuntimeError('Duplicate event')
    for e in events:
        e['last_estimate'] = labels.get(e['track_id'],'UNSAMPLED')
    (dest/'events.json').write_text(json.dumps(events,indent=2))
    # Flag pairs for review. Proximity never deletes a counted event.
    suspects = [[a['track_id'], b['track_id'], a['source_seconds']] for i,a in enumerate(events)
                for b in events[i+1:] if a['direction']==b['direction'] and a['track_id']!=b['track_id']
                and abs(a['source_seconds']-b['source_seconds'])<=.2 and abs(a['x']-b['x'])<=.03]
    directions = defaultdict(set)
    for event in events:
        directions[event['track_id']].add(event['direction'])
    record = dict(session=sid, mode=mode, clip_seconds=seconds, test_only=True, limited=bool(limit),
        tracking=preview.tracking(), policy_id=preview.policy_id, policy_sha256=preview.policy,
        preview_hz=preview_hz, images=image_count, max_gap_ms=round(max_gap*1000),
        coverage_gaps=coverage_gaps,
        events_sha256=digest(dest/'events.json'), observations_sha256=digest(dest/'observations.ndjson'),
        detector_sha256=digest(weights), nearby_pairs=suspects,
        opposite_direction_ids=[k for k,v in directions.items() if len(v)>1],
        runtime=runtime, source_sha256=clip_hash, line=LINE, source_frames=last['source_frames_decoded'], replaced=last['frames_replaced'],
        processed=len(times), elapsed=round(elapsed,3), fps=round((len(times)-1)/elapsed,3),
        p95_decode_to_host_ms=p95(latencies), latency_clock='perf_counter',
        stage_p95_ms={k:p95(v) for k,v in stages.items()},
        tracks=len(confirmed), class_counts=Counter(labels.get(k,'UNSAMPLED') for k in confirmed),
        passages=Counter(e['direction'] for e in events),
        final_event_classes=Counter(e['last_estimate'] for e in events) if mode == 'gpu' else {},
        labeled_at_confirmation=sum(e['class_at_confirmation'] in ('LV','MV','HV','MC') for e in events),
        class_latency_p95_ms=p95(scoring), first_class_p95_ms=p95([(v-confirmed[k])*1000 for k,v in first_class.items() if k in confirmed]),
        test_camera=preview.camera_id, storage=journal, final_state=final, metrics=metrics,
        picture_quality=preview.picture.snapshot())
    record['live_profile'] = ('evidence_review' if evidence_review else 'comparison' if comparison
                              else 'previous' if previous else profile)
    if evidence_review:
        if len(review_samples) != metrics['scored'] or runtime.get('review_queue_frames') != 2:
            raise RuntimeError('Incomplete review sampling ledger')
        record['evidence_sample_ids'] = [sid for sid, _ in review_samples]
        record['review_selection'] = dict(
            queue_frames=runtime['review_queue_frames'],
            deferred=sum(original is not None for _, original in review_samples),
            replacements=[dict(original=original, selected=selected)
                          for selected, original in review_samples if original is not None and selected != original])
    if evidence is not None:
        if not evidence.is_file() or (metrics['scored'] and events and not evidence.stat().st_size):
            raise RuntimeError(f'Missing review evidence in {dest}')
        record['evidence_sha256'] = digest(evidence)
    (dest/'summary.json').write_text(json.dumps(record,indent=2))
    print(f"  {len(times):,} analyzed at {record['fps']:.2f} FPS, {record['replaced']:,} replaced, "
          f"{record['p95_decode_to_host_ms']} ms p95 to host, {len(events)} crossings", flush=True)
    if mode != 'control':
        print(f"  {metrics['scored']}/{metrics['sampled']} samples scored, {metrics['dropped']} dropped, "
              f"{record['class_latency_p95_ms']} ms p95 to class decision", flush=True)
    if mode == 'gpu':
        print(f"  {record['tracks']} confirmed tracks {dict(record['class_counts'])}\n"
              f"  {record['labeled_at_confirmation']} labeled at confirmation, final buckets {dict(record['final_event_classes'])}\n"
              f"  {journal['journaled']} class updates journaled", flush=True)
    return record


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',choices=['control','gpu','paired','overload'],default='paired')
    parser.add_argument('--profile',choices=PROFILES,default='standard')
    parser.add_argument('--seconds',type=int,choices=[90,180],nargs='+',default=[90,180])
    parser.add_argument('--hz',type=int,choices=[5,10],default=10)
    parser.add_argument('--limit',type=int)
    parser.add_argument('--repeat',type=int,choices=range(1,6),default=1)
    parser.add_argument('--divider', nargs=4, type=float, metavar=('X1','Y1','X2','Y2'))
    parser.add_argument('--continuity', action='store_true')
    parser.add_argument('--size', type=int, choices=[640,1280], default=640)
    parser.add_argument('--preview-hz', type=int, choices=range(1,31))
    args = parser.parse_args()
    if args.profile != 'standard' and (args.mode != 'gpu' or args.size != 640):
        parser.error('Candidate profiles require --mode gpu --size 640')
    if args.limit is not None and args.limit < 2:
        parser.error('--limit must be at least 2 frames')
    for seconds in args.seconds:
        rates = defaultdict(list)
        source_hashes = set()
        for n in range(args.repeat):
            modes = ['control','gpu'] if args.mode == 'paired' else [args.mode]
            for mode in (modes if n%2==0 else modes[::-1]):
                run = replay(seconds,mode,args.hz,args.limit, divider=args.divider, continuity=args.continuity,
                             size=args.size, preview_hz=args.preview_hz, profile=args.profile)
                source_hashes.add(run['source_sha256'])
                rates[mode].append(run['fps'])
        if len(source_hashes) != 1:
            raise RuntimeError('Source media changed during comparison')
        if args.mode=='paired':
            cpu, gpu = (statistics.median(rates[m]) for m in ('control','gpu'))
            print(f'{seconds}s median FPS, CPU {cpu:.2f}, CPU + UVH {gpu:.2f}, retained {gpu/cpu:.1%}',flush=True)
