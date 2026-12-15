"""Verify saved GPU replay metadata with an isolated, throwaway host database."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import json
from hashlib import file_digest
import os
from pathlib import Path
import runpy
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import gettempdir, mkdtemp
import time
from uuid import UUID, uuid4

import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'backend/src'), str(ROOT / 'backend/tests')]


@contextmanager
def temporary_database(*, port=0):
    """Own one scratch directory. Never delete a cluster of uncertain status."""
    pg = ROOT / '.toolchain/postgresql/pgsql/bin'
    if any(not (pg / exe).is_file() for exe in ('initdb.exe', 'pg_ctl.exe', 'postgres.exe')):
        raise RuntimeError('Install the bundled PostgreSQL tools before running this test.')
    parent = Path(gettempdir()).resolve()
    folder = Path(mkdtemp(dir=parent, prefix='alain-replay-check-'))
    if folder.resolve() != folder or folder.parent != parent or any(folder.iterdir()):
        raise RuntimeError('Expected a fresh temporary test directory')
    # Isolate libpq even when the caller has PGHOSTADDR or PGSERVICE set.
    saved = {k: v for k, v in os.environ.items()
             if k.startswith('PG') or k in ('TEST_DATABASE_URL', 'DATABASE_URL')}
    for key in saved:
        del os.environ[key]
    ctl = [str(pg / 'pg_ctl.exe'), '-D', str(folder / 'db')]
    try:
        try:
            _start(folder, pg, ctl, port)
            yield folder
        finally:
            if (folder / 'db/PG_VERSION').is_file():
                _shutdown(ctl, folder)
            if folder.resolve() == folder and folder.parent == parent and folder.name.startswith('alain-replay-check-'):
                shutil.rmtree(folder)
    finally:
        os.environ.pop('TEST_DATABASE_URL', None)
        os.environ.pop('DATABASE_URL', None)
        os.environ.update(saved)


def _shutdown(ctl, folder):
    if subprocess.run([*ctl, 'status'], capture_output=True).returncode == 0:
        subprocess.run([*ctl, '-w', 'stop', '-m', 'fast'], check=True)
    if (subprocess.run([*ctl, 'status'], capture_output=True).returncode != 3
            or (folder / 'db/postmaster.pid').exists()):
        raise RuntimeError(f'Cannot confirm test database shutdown. Retained {folder}')
    print('Temporary PostgreSQL shutdown verified.', flush=True)


def _start(folder, pg, ctl, port):
    data, password_file = folder / 'db', folder / 'password'
    password = secrets.token_hex(32)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', port))
        port = sock.getsockname()[1]
    password_file.write_text(password + '\n', encoding='ascii')
    try:
        subprocess.run([str(pg / 'initdb.exe'), '-D', str(data), '-U', 'test_admin',
                        f'--pwfile={password_file}', '--auth=scram-sha-256', '--encoding=UTF8', '--locale=C'],
                       check=True, stdout=subprocess.DEVNULL)
    finally:
        password_file.unlink(missing_ok=True)
    subprocess.run([*ctl, '-l', str(folder / 'pg.log'), '-w', '-o', f'-h 127.0.0.1 -p {port}', 'start'],
                   check=True)
    with psycopg.connect(host='127.0.0.1', port=port, user='test_admin', password=password,
                         dbname='postgres', connect_timeout=4) as db:
        actual = db.execute("SELECT current_setting('data_directory')").fetchone()[0]
        if Path(actual).resolve() != data.resolve():
            raise RuntimeError('Unexpected database cluster')
    url = f'postgresql+psycopg://test_admin:{password}@127.0.0.1:{port}/postgres'
    os.environ.update(TEST_DATABASE_URL=url, DATABASE_URL=url)
    print(f'Isolated test database verified on loopback port {port}', flush=True)


def _register(sessions, line, detector_sha256=None):
    from traffic_api.models import Camera, Site, CountingLine, VehicleClass, ModelVersion
    from traffic_api.passage_engine import config_sha256
    from traffic_api.passage_store import capture_context
    from traffic_api.persistence import LABEL_CODES

    with sessions() as db:
        site = Site(name='TEST ONLY', timezone_name='Asia/Dubai')
        model = ModelVersion(version='test', weights_ref='saved host replay', license_id='test', settings={},
                             weights_sha256=detector_sha256)
        db.add_all([site, model])
        db.flush()
        camera = Camera(site_id=site.id, name='TEST ONLY', media_path='test')
        db.add(camera)
        db.flush()
        db.add(CountingLine(camera_id=camera.id, name='Replay line', version=1, enabled=True,
                            config=line, config_sha256=config_sha256(line)))
        db.add_all([VehicleClass(code=code, label=code) for code in LABEL_CODES.values()])
        db.commit()
        return camera.id, model.id, capture_context(db, camera.id)


def _drain(writer, store, limit):
    deadline = time.monotonic() + 300
    while True:
        status = writer.snapshot()
        storage = store.snapshot()['storage']
        if any((status['error'], status['dropped_count'], storage['error'], storage['dropped'],
                storage['conflicts'], time.monotonic() > deadline)):
            raise RuntimeError(f'Writer failed to drain. {status} {storage}')
        if status['pending'] <= limit and storage['pending'] <= min(limit, 12):
            return storage
        time.sleep(.01)


def _load(source, summary, sessions, folder):
    from traffic_api.live_uvh_export import freeze
    from traffic_api.live_uvh_preview import LivePreview
    from traffic_api.live_uvh_store import LiveUVHStore
    from traffic_api.persistence import TrackWriter

    camera, model, context = _register(sessions, summary['line'], summary.get('detector_sha256'))
    sid = summary['session']
    store = LiveUVHStore(folder / 'classes.sqlite3', sessions)
    preview = LivePreview()
    preview.camera_id = str(camera)
    preview.enabled, preview.store, preview.hz = True, store, summary['metrics']['hz']
    settings = summary.get('tracking', {})
    preview.preview_hz = summary.get('preview_hz')
    preview.divider = settings.get('divider')
    preview.continuity = settings.get('continuity', False)
    preview.input_size = settings.get('input_size', 640)
    preview.input_height = settings.get('input_height')
    store.bind_camera(str(camera))
    writer = TrackWriter('test-only', folder / 'tracks.sqlite3', session_factory=sessions)
    frames = updates = 0
    writer.open()
    store.open()
    try:
        preview.begin(sid, archived_v1=summary.get('policy_id', 'uvh26_live_query_aware_v1')
                      == 'uvh26_live_query_aware_v1')
        if preview.bind_profile(summary['runtime'].get('live_tracking_profile')) is False:
            raise ValueError('Tracker policy mismatch')
        if summary.get('policy_sha256', preview.policy) != preview.policy:
            raise ValueError('Policy mismatch')
        writer.prepare_capture(camera, model, counting_context=context)
        detector_labels = {}
        confirmation_keys = {(e.get('confirmed_frame'), e['track_id']) for e in
                             json.loads((source / 'events.json').read_bytes())}
        with (source / 'observations.ndjson').open(encoding='utf-8') as trace:
            for raw in trace:
                packet = json.loads(raw)
                if packet['session_id'] != sid:
                    raise ValueError('Unexpected replay session')
                if packet['type'] == 'frame':
                    frames += 1
                    for obj in packet['objects']:
                        key = packet['frame_id'], obj['track_id']
                        if key in confirmation_keys:
                            detector_labels[key] = obj.get('detector_label', obj['label'])
                    preview.frame(packet)
                    if not writer.submit_frame(camera, sid, packet['frame_id'], packet['timestamp'],
                                               packet['objects'], packet['tracking'], packet['source_time']):
                        raise RuntimeError('Frame rejected by production track writer')
                elif packet['type'] == 'live_uvh':
                    updates += len(packet['updates'])
                    preview.packet(packet)
                _drain(writer, store, 256)
        if frames != summary['processed'] or preview.rejected or preview.waiting:
            raise RuntimeError(f'Frame/estimate mismatch, {frames} frames, {preview.rejected} rejected, '
                               f'{len(preview.waiting)} pending')
        if not writer.end_session(sid, 'test_replay'):
            raise RuntimeError('Session close failed')
        preview.finish()
        status = _drain(writer, store, 0)
        if status['journaled'] != updates:
            raise RuntimeError('Incomplete UVH history')
    finally:
        store.close()
        writer.close(timeout=10)
    snapshot = freeze(store.path, sessions, str(camera), sid)
    if sum(x['frames'] for x in snapshot['coverage']) != frames:
        raise RuntimeError('Coverage mismatch')
    if snapshot['context'].get('integrity') != 'verified':
        raise RuntimeError('Replay class history did not verify')
    # Older traces have no picture samples. On new traces, require the host
    # to reconstruct the identical advisory history from admitted frames.
    if 'picture_quality' in summary:
        actual = snapshot['context']['metrics'].get('picture_quality')
        if actual != summary['picture_quality'] or not actual or actual.get('samples') != frames:
            raise RuntimeError('Picture quality history differs from the replay')
    confirmation = {(e['track_id'], e['direction'], datetime.fromisoformat(e['crossed_at'])):
                    detector_labels.get((e.get('confirmed_frame'), e['track_id']))
                    for e in json.loads((source / 'events.json').read_bytes())}
    for event in snapshot['events']:
        key = (f"{sid}:{event['source_track_id']}", event['direction'], datetime.fromisoformat(event['observed_at']))
        event['detector_label_at_confirmation'] = confirmation.get(key)
    snapshot['replay'] = {key: summary.get(key) for key in (
        'source_sha256', 'observations_sha256', 'events_sha256', 'policy_sha256', 'tracking',
        'processed', 'source_frames', 'replaced', 'labeled_at_confirmation', 'preview_hz', 'images',
        'nearby_pairs', 'opposite_direction_ids', 'max_gap_ms')}
    snapshot['replay']['verified_inputs'] = 'observations_sha256' in summary
    snapshot.update(test_only=True, clip_seconds=summary['clip_seconds'], journaled_updates=updates,
                    note='TEST ONLY. Simulated camera, no field acceptance or reviewed reference labels.')
    return snapshot


def check(source, summary, folder):
    from postgres_test_helper import isolated_postgres_schema
    from traffic_api.live_uvh_export import export

    print(f"Replaying {summary['processed']} persisted observations from {source.name}", flush=True)
    with isolated_postgres_schema() as (_, _, sessions):
        snapshot = _load(source, summary, sessions, folder)
    raw_events = json.loads((source / 'events.json').read_bytes())
    by_key = {(e['track_id'], e['direction'], datetime.fromisoformat(e['crossed_at'])): e for e in raw_events}
    for row in snapshot['events']:
        key = (f"{source.name}:{row['source_track_id']}", row['direction'], datetime.fromisoformat(row['observed_at']))
        match = by_key.get(key, {})
        row['class_at_confirmation'] = match.get('class_at_confirmation', match.get('class_at_event'))
        row['confirmed_frame'] = match.get('confirmed_frame')
        row['source_seconds'] = match.get('source_seconds')
    expected = Counter((e['track_id'], e['direction'], datetime.fromisoformat(e['crossed_at']),
                        'UNAVAILABLE' if e['last_estimate'] == 'UNSAMPLED' else e['last_estimate'])
                       for e in raw_events)
    actual = Counter((f"{source.name}:{e['source_track_id']}", e['direction'],
                      datetime.fromisoformat(e['observed_at']), e['study_class']) for e in snapshot['events'])
    if actual != expected:
        raise RuntimeError(f'Event projection differs by {sum((actual-expected).values())} extra, '
                           f'{sum((expected-actual).values())} missing')
    if summary.get('evidence_sha256'):
        from traffic_api.live_review_priority import attach_review
        attach_review(snapshot, source/'uvh-review.ndjson', expected_hash=summary['evidence_sha256'])
    dest = source / 'review-export'
    if dest.exists():
        dest = source / ('review-export-' + uuid4().hex[:8])
    export(snapshot, dest)
    print(f"TEST ONLY {snapshot['journaled_updates']} revisions, counts {snapshot['passages']}, {dest}",
          flush=True)


def _prepare(sid, line):
    source = ROOT / 'output/vision/live-replays' / str(UUID(str(sid)))
    if source.resolve() != source or not source.is_dir():
        raise ValueError('Expected a local replay directory in this checkout')
    for name in ('summary.json', 'events.json', 'observations.ndjson'):
        item = source / name
        if item.resolve() != item or not item.is_file():
            raise ValueError(f'Missing or redirected replay file {name}')
    summary = json.loads((source / 'summary.json').read_bytes())
    if (summary.get('session') != str(sid) or summary.get('test_only') is not True
            or summary.get('mode') != 'gpu' or summary.get('limited') is not False
            or summary.get('runtime', {}).get('simulated_live') is not True or summary.get('line') != line):
        raise ValueError('Expected a completed full-length GPU replay on the same counting line')
    if 'policy_id' in summary or 'observations_sha256' in summary:
        seconds = summary.get('clip_seconds')
        if seconds not in (90, 180):
            raise ValueError('Unknown replay duration')
        size = summary.get('tracking', {}).get('input_size')
        if size not in (640, 1280):
            raise ValueError('Unknown replay detector')
        weights = 'yolov8n.onnx' if size == 640 else 'candidates/yolov8m-1280.onnx'
        height = summary['tracking'].get('input_height')
        if height is not None:
            if (height, size) != (384, 640):
                raise ValueError('Unknown replay detector shape')
            weights = 'candidates/yolov8n-384x640.onnx'
        for key, path in (
            ('source', ROOT / f'output/vision/road-traffic-demo/road-traffic-demo-first-{seconds}-seconds.mp4'),
            ('observations', source / 'observations.ndjson'), ('events', source / 'events.json'),
            ('detector', ROOT / 'models/weights' / weights),
        ):
            with path.open('rb') as stream:
                if summary.get(key + '_sha256') != file_digest(stream, 'sha256').hexdigest():
                    raise ValueError(f'Replay input digest mismatch for {key}')
    return source, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sessions', type=UUID, nargs='+', help='Completed GPU replay UUIDs')
    args = parser.parse_args()
    line = runpy.run_path(str(ROOT / 'scripts/replay-live-analysis.py'))['LINE']
    try:
        prepared = [_prepare(sid, line) for sid in args.sessions]
    except (ValueError, OSError, AttributeError) as error:
        parser.error(str(error))
    with temporary_database() as tmp:
        for n, (source, summary) in enumerate(prepared):
            folder = Path(tmp) / str(n)
            folder.mkdir()
            check(source, summary, folder)


if __name__ == '__main__':
    main()
