"""Run paired, isolated recording comparisons from the owner dashboard."""
from __future__ import annotations

from collections import Counter
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'backend/src')]
from study_classification.live_uvh_lock import gpu_reservation
from traffic_api.comparison_jobs import coverage_sources, sources
from traffic_api.python_runtime import environment_python, python_command


def publish(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False), encoding='utf-8', newline='\n')
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(.05)


def read(path):
    return json.loads(path.read_bytes())


def run_stage(folder, item, stage, progress, lookahead):
    venv = 'vision-gpu' if stage == 'tracking' else '.toolchain/uvh26'
    cmd = python_command(environment_python(ROOT/venv/'.venv'), [
        str(ROOT/'scripts/recording-coverage-worker.py'), folder.parents[1].name,
        folder.parent.name, item['run'], folder.name, stage, 'parallel' if lookahead else 'serial'])
    log_path = folder/(stage+'.log')
    with log_path.open('xb') as log, subprocess.Popen(cmd, cwd=ROOT, stdout=log,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL) as proc:
        try:
            deadline = time.monotonic() + max(1800, item['seconds'] * 12)
            with log_path.open('rb') as lines:
                while proc.poll() is None:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f'{stage} exceeded the comparison time limit')
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        for line in lines:
                            if line.startswith(b'processed '):
                                progress(int(line.split()[1]))
            if proc.returncode:
                print(log_path.read_text(encoding='utf-8', errors='replace')[-3000:], flush=True)
                raise RuntimeError(f'{stage} worker failed')
        finally:
            if proc.poll() is None:
                proc.kill()
    return read(folder/(stage+'.json'))


def leg(folder, item, progress, *, lookahead):
    folder.mkdir()
    progress('Loading and checking the recording', 0)
    utc = datetime.now(timezone.utc).isoformat()
    started = time.perf_counter()
    frames = item['frames']
    tracking = run_stage(folder, item, 'tracking', lambda n:
                         progress(f'Tracking · {n:,} of {frames:,} frames', .8*n/frames), lookahead)
    progress('Scoring UVH-26 and checking track decisions', .8)
    scoring = run_stage(folder, item, 'scoring', lambda n: None, lookahead)
    wall = time.perf_counter()-started
    if (tracking['input_sha256'] != item['digest'] or tracking['frames'] != frames or tracking['replaced']
            or tracking['source_run'] != item['run'] or scoring['source_run'] != item['run']
            or tracking['lookahead'] != lookahead):
        raise ValueError('Unexpected source, profile or incomplete recording')
    return dict(tracking, **{k:v for k,v in scoring.items() if k != 'source_run'},
                started_utc=utc, wall_seconds=wall, fps=frames/wall,
                timing_limited=scoring['tracks']-scoring['eligible_tracks'], scoring_seconds=scoring['seconds'])


def verify_rows(rows, report, candidate):
    tracks = {row['source_track_id']:row for row in rows}
    accepted = Counter(row['study_class'] for row in rows)
    proposed = Counter(row['proposed_class'] for row in rows)
    if (len(rows) != len(tracks) or len(tracks) != report['tracks']
            or accepted != Counter(report['counts']) or proposed != Counter(report['proposed_counts'])
            or (set(accepted) | set(proposed)) - {'LV','MV','HV','MC','UNKNOWN'}):
        raise ValueError('Inconsistent recording classification counts')
    suggestions = {}
    for key, row in tracks.items():
        if row['study_class'] != row['proposed_class']:
            if not candidate or row['study_class'] != 'UNKNOWN':
                raise ValueError('Review cannot change a known decision')
            suggestions[key] = row['proposed_class']
    if (len(suggestions) != len(report['suggestions']) or suggestions !=
            {s['source_track_id']:s['study_class'] for s in report['suggestions']}):
        raise ValueError('Review proposals must match their track evidence')
    return tracks


def reconcile(folder, production, candidate):
    keys = ('source_run','input_sha256','tracking_sha256','frames','detector_sha256','tracker',
            'total_tracks','baseline_sha256','trajectory_sha256','model_sha256','first_frames')
    if any(production[k] != candidate[k] for k in keys):
        raise ValueError('Recording profiles did not use identical trajectories or models')
    if candidate['recovery_frames'] > min(128, production['recovery_frames']):
        raise ValueError('Review exceeded the production recovery budget')
    official = verify_rows(read(folder/'production/tracks.json'), production, False)
    trial = verify_rows(read(folder/'candidate/tracks.json'), candidate, True)
    if official.keys() != trial.keys():
        raise ValueError('Recording comparison requires the same motor tracks')
    fields = ('source_track_id','track_id','study_class','reason','proposed_class','method','timing_group',
              'observed_frames','observed_span_us','temporal_rank','temporal_leader','fragment_to',
              'tentative_would_qualify','selected_stamps_us','baseline_stamps_us')
    with (folder/'paired-tracks.csv').open('x', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        writer.writerow(['production_class','production_reason','production_stamps_us',*fields])
        for key, row in sorted(trial.items()):
            before = official[key]
            if any(before[k] != row[k] for k in ('track_id','study_class','reason')):
                raise ValueError('Coverage review changed the official identity, decision or reason')
            writer.writerow([before['study_class'], before['reason'], before['baseline_stamps_us'],
                             *[row[k] for k in fields]])
    return dict(production=production, candidate=candidate, matching_frames=production['frames'],
                changed_labels=0, changed_reasons=0, withdrawals=0, switches=0)

def compare(directory, source, *, serial_reference=False):
    available = sources(ROOT)
    eligible = coverage_sources(available)
    keys = ['90','180'] if source == 'both' else [source]
    if not set(keys).issubset(eligible):
        raise ValueError('Select a source with a matching revised recording')
    results = dict(source=source, test_only=True, human_reference=False, coverage_review=True,
                   profile_id='recording_coverage_v2', serial_reference=serial_reference, clips=[])
    total = 2*sum(eligible[k]['frames'] for k in keys)
    completed = 0
    with gpu_reservation(ROOT):
        for index, key in enumerate(keys):
            folder = directory/key
            folder.mkdir()
            item = eligible[key]
            label = available[key]['label']
            legs = {}
            # Alternate the first measured profile to reduce order bias across the demos.
            order = ['production','candidate'] if index % 2 == 0 else ['candidate','production']
            for mode in order:
                lookahead = mode == 'candidate' or not serial_reference
                baseline = 'Production · parallel' if lookahead else 'Serial reference'
                stage = label + ' · ' + (baseline if mode == 'production' else 'Coverage review · parallel')

                def progress(detail, fraction):
                    publish(directory/'progress.json', dict(results, stage=stage, detail=detail,
                        progress=round(99*(completed+fraction*item['frames'])/total, 1)))

                legs[mode] = leg(folder/mode, item, progress, lookahead=lookahead)
                completed += item['frames']
            review = reconcile(folder, **legs)
            results['clips'].append(dict(label=label, coverage_review=review))
    results.update(complete=True, progress=100)
    with ZipFile(directory/'evidence.zip', 'x', compression=ZIP_DEFLATED) as archive:
        archive.writestr('result.json', json.dumps(results, indent=2, allow_nan=False))
        for key in keys:
            paths = ['paired-tracks.csv'] + [f'{mode}/{file}.json'
                for mode in ('production','candidate') for file in ('tracking','scoring','tracks')]
            for name in paths:
                path = directory/key/name
                if path.resolve() != path:
                    raise ValueError('Unexpected comparison output path')
                archive.write(path, f'{key}/{name}')
    publish(directory/'result.json', results)


if __name__ == '__main__':
    job = ROOT/'output/vision/profile-comparisons'/str(UUID(sys.argv[1]))
    if job.resolve() != job or not job.is_dir() or (job/'result.json').exists():
        raise ValueError('Expected a new dashboard job')
    try:
        if sys.argv[3:] not in ([], ['--serial-reference']):
            raise ValueError('Unexpected recording comparison options')
        compare(job, sys.argv[2], serial_reference='--serial-reference' in sys.argv[3:])
    except Exception as exc:
        message = ('The GPU is busy with another analysis.' if isinstance(exc, BlockingIOError) else
                   'Recording comparison incomplete. Check the source, GPU and local job log.')
        publish(job/'progress.json', dict(message=message, coverage_review=True, source=sys.argv[2]))
        raise
