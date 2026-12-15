"""Selected CPU model -> validated IPC -> durable outbox -> isolated PostgreSQL.

Does not open the camera/RTSP or write images. Uses a bundled finite fixture and
a disposable PostgreSQL schema. Run through backend/.venv with run-python.py.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import UUID, uuid4

from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend/tests'))
from postgres_test_helper import isolated_postgres_schema
from traffic_api.analysis import AnalysisSupervisor
from traffic_api.models import AnalysisSession, Camera, ModelVersion, Site, VehicleClass, VehicleTrack
from traffic_api.persistence import LABEL_CODES, TrackWriter
from traffic_api.python_runtime import python_command
from traffic_api.settings import settings
from traffic_api.tracking import TrackPersistence

if not __debug__:
    raise SystemExit('Run the offline checks without Python optimization to enable assertions')

output = ROOT / 'output/vision/offline-pipeline-checks' / uuid4().hex
output.mkdir(parents=True, exist_ok=True)
os.environ['TEST_DATABASE_URL'] = settings.database_url
directory=output/('offline-outbox-'+uuid4().hex[:12])
directory.mkdir()
resource={}
def safe_cleanup():
    writer=resource.get('writer')
    return writer is None or ((writer._thread is None or not writer._thread.is_alive()) and writer.snapshot()['pending']==0)
with isolated_postgres_schema(before_cleanup=safe_cleanup) as (_, engine, sessions):
    with sessions() as db:
        site = Site(name='Isolated CPU fixture test', timezone_name='Asia/Dubai')
        db.add(site)
        db.flush()
        camera = Camera(site_id=site.id, name='Fixture only', media_path=settings.camera_stream_path,
                        is_active=True, is_enabled=True)
        db.add(camera)
        db.add_all([VehicleClass(code=code, label=code.title()) for code in LABEL_CODES.values()])
        db.commit()
        camera_id = camera.id
    writer = TrackWriter(settings.database_url, Path(directory) / 'outbox.sqlite3',
                         session_factory=sessions, outbox_max_bytes=settings.track_outbox_max_bytes)
    resource['writer']=writer
    persistence = TrackPersistence(settings, sessions, writer)
    persistence.open()
    persistence.prepare_capture()
    session_id = str(uuid4())
    events = []
    listener_errors = []

    def consume(frame):
        # AnalysisSupervisor validates both envelopes before calling us. This
        # fixture uses the offline test clock and no speed calibration. Keep
        # the metadata-only boundary strict (no image or preview bytes).
        try:
            assert set(frame) == {'session_id', 'frame_id', 'timestamp', 'objects',
                                  'tracking', 'source_time', 'speed'}, sorted(frame)
            assert frame['session_id'] == session_id
            assert frame['frame_id'] == len(events) + 1
            clock = frame['source_time']
            assert clock['observation_anchor']['origin_kind'] == 'test'
            if events:
                first = events[0]['source_time']
                assert clock['observation_anchor'] == first['observation_anchor']
                assert clock['pts'] > events[-1]['source_time']['pts']
            else:
                assert clock['pts'] == clock['observation_anchor']['anchor_pts']
            speed = frame['speed']
            assert speed['status'] == 'disabled' and not speed['measurements']
            if not persistence.submit_frame(frame):
                raise RuntimeError('Offline frame was not accepted by persistence')
            events.append(frame)
        except Exception as error:
            # The supervisor deliberately isolates listener failures. Surface
            # the original problem before checking the final database watermark.
            listener_errors.append(error)
            return False
        return True

    supervisor = AnalysisSupervisor(settings.analysis_python, settings.analysis_worker, settings.analysis_weights,
        settings.camera_publish_url, ROOT / 'data/logs', lambda: True,
        cpu_threads=settings.analysis_cpu_threads, cpu_core_type=settings.analysis_cpu_core_type,
        requested_device='cpu', requested_engine='openvino',
        frame_consumer=consume, session_consumer=persistence.end_session,session_close_status=persistence.snapshot)
    fixture = ROOT / 'third_party/OTVision/tests/data/detect/Testvideo_Cars-Truck_FR20_2020-01-01_00-00-00.mp4'
    command = python_command(settings.analysis_python, [str(settings.analysis_worker),
        '--input-file', str(fixture), '--offline-origin', '2026-01-01T00:00:00+00:00',
        '--offline-origin-kind', 'test', '--weights', str(settings.analysis_weights),
        '--session-id', session_id, '--engine', 'openvino', '--device', 'cpu',
        '--cpu-threads', str(settings.analysis_cpu_threads), '--cpu-core-type', settings.analysis_cpu_core_type,
        '--input-size', str(settings.analysis_input_size), '--detection-profile', settings.analysis_detection_profile,
        '--max-fps', '1000', '--max-frames', '40', '--tracker', 'motion', '--pipelined-output'])
    process = None
    deadline = None
    try:
        with (output / 'offline-worker.stderr.log').open('w', encoding='utf-8') as stderr:
            process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=stderr, bufsize=65536)
            deadline = threading.Timer(90, process.kill)
            deadline.start()
            supervisor._process = process
            supervisor._session_id = session_id
            supervisor._desired_running = True
            supervisor._read_messages(process, session_id)
            assert process.wait(timeout=10) == 0
        if listener_errors:
            raise RuntimeError(f'Offline frame {len(events) + 1} failed validation or persistence') from listener_errors[0]
        runtime = supervisor.snapshot()
        assert runtime['execution_provider'] == 'OpenVINOCPU', runtime
        assert runtime['runtime_properties']['precision'] == 'FP32', runtime
        assert runtime['runtime_properties']['effective_threads'] == settings.analysis_cpu_threads, runtime
        assert runtime['stages_ms']['forward'] > 0, runtime
        assert runtime['source_frames_decoded'] >= 40 and runtime['frames_replaced'] == 0, runtime
        supervisor.stop()
        drain_deadline = time.perf_counter() + 20
        while writer.snapshot()['pending'] and time.perf_counter() < drain_deadline:
            time.sleep(.05)
        state = writer.snapshot()
        assert state['pending'] == state['dropped_count'] == state['outbox_pending_bytes'] == 0, state
        assert state['status'] == 'ok', state
        with sessions() as db:
            analysis_session = db.get(AnalysisSession, UUID(session_id))
            assert analysis_session.ended_at is not None and analysis_session.end_reason == 'stopped'
            assert analysis_session.last_frame_id == 40
            tracks = db.scalars(select(VehicleTrack)).all()
            expected = {}
            for frame in events:
                for obj in frame['objects']:
                    identity = int(obj['track_id'].split(':')[-1])
                    if obj.get('confirmed', True):
                        expected[identity] = max(expected.get(identity, 0), obj['track_hits'])
            assert [frame['frame_id'] for frame in events] == list(range(1, 41))
            assert tracks and len(tracks) == len(expected)
            version = db.get(ModelVersion, tracks[0].model_version_id)
            assert version.settings['runtime_requested']['cpu_core_type'] == settings.analysis_cpu_core_type
            assert version.weights_ref == str(settings.analysis_weights)
            for track in tracks:
                assert track.observation_count == expected[track.source_track_id]
                assert track.camera_id == camera_id and str(track.session_id) == session_id
                assert track.ended_at == track.last_seen_at and track.end_reason in {'stopped', 'tracker_lost'}, {
                    'source_track_id':track.source_track_id, 'ended_at':str(track.ended_at),
                    'last_seen_at':str(track.last_seen_at), 'end_reason':track.end_reason,
                    'persistence':writer.snapshot()}
                assert track.vehicle_class_code == LABEL_CODES[track.observed_label]
            report = {'source': 'bundled offline fixture; no USB camera', 'selected_weights_passed_explicitly': True,
                      'model': settings.analysis_weights.stem, 'weights_sha256': version.weights_sha256,
                      'runtime': runtime, 'frames_received': len(events), 'saved_tracks': len(tracks),
                      'saved_observations': sum(track.observation_count for track in tracks),
                      'labels': sorted({track.observed_label for track in tracks}),
                      'offline_clock_and_disabled_speed_verified': True,
                      'ordered_frames_correct_counts_and_closure': True, 'persistence': state,
                      'analysis_session_closed_and_watermark_verified': True,
                      'test_schema_removed_on_exit': True}
        (output / 'offline-pipeline.json').write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2))
    finally:
        if deadline is not None:
            deadline.cancel()
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        supervisor.stop()
        persistence.close()
