from __future__ import annotations

import base64
import json
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from traffic_api.analysis import AnalysisSupervisor


_END = object()
_JPEG = b"\xff\xd8fake-jpeg-data\xff\xd9"


class FakeByteStream:
    def __init__(self) -> None:
        self._lines: queue.Queue[object] = queue.Queue()
        self._pending = b""

    def readline(self, size: int = -1) -> bytes:
        if self._pending:
            if size < 0 or len(self._pending) <= size:
                line, self._pending = self._pending, b""
                return line
            line, self._pending = self._pending[:size], self._pending[size:]
            return line
        item = self._lines.get()
        if item is _END:
            return b""
        line = bytes(item)
        if size >= 0 and len(line) > size:
            self._pending = line[size:]
            line = line[:size]
        return line

    def put(self, line: bytes) -> None:
        self._lines.put(line)

    def finish(self) -> None:
        self._lines.put(_END)


class FakeProcess:
    _next_pid = 4000

    def __init__(self) -> None:
        self.pid = FakeProcess._next_pid
        FakeProcess._next_pid += 1
        self.stdout = FakeByteStream()
        self.stderr = FakeByteStream()
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            raise TimeoutError("fake worker did not exit")
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0
        self.stdout.finish()
        self.stderr.finish()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.finish()
        self.stderr.finish()

    def emit(self, message: dict[str, Any]) -> None:
        self.stdout.put(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")

    def crash(self, returncode: int = 1) -> None:
        self.returncode = returncode
        self.stdout.finish()
        self.stderr.finish()


class FakeProcessFactory:
    def __init__(self) -> None:
        self.processes: list[FakeProcess] = []
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self._lock = threading.Lock()

    def __call__(self, args: list[str], **kwargs: Any) -> FakeProcess:
        process = FakeProcess()
        with self._lock:
            self.calls.append((args, kwargs))
            self.processes.append(process)
        return process


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.value

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.value += seconds


class FakeJob:
    def __init__(self, process: FakeProcess) -> None:
        self.process = process
        self.closed = False

    def close(self) -> None:
        self.closed = True


class AnalysisSupervisorTests(unittest.TestCase):
    def test_inference_requests_are_opt_in_and_restricted_to_supported_pipeline(self):
        default = self.make_supervisor()
        self.assertEqual(default.inference_requests, 1)
        self.assertNotIn('--inference-requests', default._worker_args('serial'))
        explicit_serial = self.make_supervisor(inference_requests=1)
        self.assertEqual(default._worker_args('serial'), explicit_serial._worker_args('serial'))
        supervisor = self.make_supervisor(inference_requests=3, requested_engine='openvino', study_enabled=True)
        args = supervisor._worker_args('async')
        self.assertEqual(args[args.index('--inference-requests') + 1], '3')
        self.assertTrue(supervisor._study_requested)
        for changes in (
                {'inference_requests':0}, {'inference_requests':2}, {'inference_requests':4},
                {'inference_requests':True}, {'inference_requests':3.0}, {'inference_requests':'3'},
                {'requested_engine':'onnxruntime'}, {'requested_device':'cuda'},
                {'input_size':1280}, {'detection_profile':'accuracy'}, {'tracker':'iou'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.make_supervisor(**{'inference_requests':3, 'requested_engine':'openvino', **changes})

    def test_inference_request_runtime_property_is_optional_bounded_and_matches_configuration(self):
        properties = {'requested_threads':4, 'effective_threads':4, 'core_type':'ANY_CORE',
                      'num_streams':2, 'precision':'FP32'}
        supervisor = self.make_supervisor(inference_requests=3, requested_engine='openvino')
        ready = self.ready_message('async', runtime_backend='openvino', execution_provider='OpenVINOCPU')
        self.assertIsNotNone(supervisor._validate_runtime(ready, 'async'))
        self.assertIsNotNone(supervisor._validate_runtime({**ready, 'runtime_properties':properties}, 'async'))
        accepted = supervisor._validate_runtime(
            {**ready, 'runtime_properties':{**properties, 'inference_requests':3}}, 'async')
        self.assertEqual(accepted['runtime_properties']['inference_requests'], 3)
        for requests in (None, True, '3', 3.0, 0, 1, 2, 4, 2**63):
            with self.subTest(requests=requests):
                self.assertIsNone(supervisor._validate_runtime(
                    {**ready, 'runtime_properties':{**properties, 'inference_requests':requests}}, 'async'))
        self.assertIsNone(supervisor._validate_runtime(
            {**ready, 'runtime_properties':{**properties, 'inference_requests':3, 'unknown':1}}, 'async'))
        serial = self.make_supervisor(requested_engine='openvino')
        self.assertIsNotNone(serial._validate_runtime(
            {**ready, 'runtime_properties':{**properties, 'inference_requests':1}}, 'async'))
        self.assertIsNone(serial._validate_runtime(
            {**ready, 'runtime_properties':{**properties, 'inference_requests':3}}, 'async'))

    def test_cpu_core_policy_is_forwarded_and_requires_openvino_cpu(self):
        from traffic_api.settings import Settings
        cfg = Settings(_env_file=None, database_url='postgresql+psycopg://localhost/test',
                       analysis_engine='openvino', analysis_cpu_core_type='performance')
        self.assertEqual(cfg.analysis_cpu_core_type, 'performance')
        supervisor = self.make_supervisor(cpu_threads=6, cpu_core_type='performance', requested_engine='openvino')
        args = supervisor._worker_args('cores')
        self.assertEqual(args[args.index('--cpu-core-type') + 1], 'performance')
        self.assertEqual(supervisor.snapshot()['runtime_properties'], {
            'requested_threads':6, 'effective_threads':None, 'core_type':None, 'num_streams':None, 'precision':None})
        for invalid in ('performance', 'invalid'):
            with self.assertRaises(ValueError):
                self.make_supervisor(cpu_core_type=invalid)
        with self.assertRaises(ValueError):
            Settings(_env_file=None, database_url='postgresql+psycopg://localhost/test',
                     analysis_engine='onnxruntime', analysis_cpu_core_type='performance')

    def test_telemetry_is_bounded_session_scoped_and_excluded_from_persistence(self):
        events = []
        supervisor = self.make_supervisor(frame_consumer=events.append, cpu_threads=6, requested_engine='openvino',
                                          stale_timeout_seconds=10, frame_ttl_seconds=10)
        properties = {'requested_threads':6, 'effective_threads':6, 'core_type':'PCORE_ONLY',
                      'num_streams':1, 'precision':'FP32'}
        try:
            process, sid = self.start_worker(supervisor)
            ready = self.ready_message(sid, runtime_backend='openvino', execution_provider='OpenVINOCPU')
            ready['runtime_properties'] = properties
            process.emit(ready)
            process.emit(self.frame_message(sid, stages_ms={'forward':150.1, 'tracking':2.3},
                         source_frames_decoded=12, frames_replaced=10, decode_age_ms=3.1))
            self.assertTrue(self.wait_for(lambda:len(events)==1))
            state = supervisor.snapshot()
            self.assertEqual(state['runtime_properties'],properties)
            self.assertEqual(state['stages_ms']['forward'],150.1)
            self.assertEqual(state['frames_replaced'],10)
            self.assertEqual(set(events[0]), {'session_id','frame_id','timestamp','objects'})
            state['runtime_properties']['effective_threads'] = 99
            state['stages_ms']['forward'] = 99
            self.assertEqual(supervisor.snapshot()['runtime_properties']['effective_threads'],6)
            self.assertEqual(supervisor.snapshot()['stages_ms']['forward'],150.1)
            supervisor.stop()
            cleared = supervisor.snapshot()
            self.assertEqual(cleared['stages_ms'],{})
            self.assertEqual(cleared['source_frames_decoded'],0)
            self.assertEqual(cleared['frames_replaced'],0)
            self.assertIsNone(cleared['decode_age_ms'])
            self.assertIsNone(cleared['runtime_properties']['effective_threads'])
        finally:
            supervisor.close()

    def test_malformed_diagnostics_are_rejected_without_killing_reader(self):
        supervisor = self.make_supervisor(cpu_threads=6, requested_engine='openvino')
        sid = 'bounded'
        for changes in (
            {'stages_ms':{'forward':float('nan')}}, {'stages_ms':{'forward':True}},
            {'stages_ms':{'forward':60001}}, {'stages_ms':{'unknown':1}}, {'stages_ms':[]},
            {'stages_ms':{'forward':10**1000}},
            {'source_frames_decoded':True}, {'source_frames_decoded':0}, {'frames_replaced':1},
            {'source_frames_decoded':1, 'frames_replaced':2}, {'decode_age_ms':-1},
            {'decode_age_ms':float('inf')}, {'source_frames_decoded':2**63},
            {'frame_id':2**63},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(supervisor._validate_frame(self.frame_message(sid, **changes),sid))
        ready = self.ready_message(sid, runtime_backend='openvino', execution_provider='OpenVINOCPU')
        valid = {'requested_threads':6,'effective_threads':6,'core_type':'PCORE_ONLY','num_streams':1,'precision':'FP32'}
        for changes in ({'requested_threads':True}, {'effective_threads':0}, {'core_type':[]},
                        {'num_streams':2000}, {'precision':'FP16'}):
            self.assertIsNone(supervisor._validate_runtime({**ready,'runtime_properties':{**valid,**changes}},sid))
        self.assertIsNotNone(supervisor._validate_runtime(ready,sid))

    def test_oversized_json_integer_and_nesting_do_not_end_stdout_reader(self):
        supervisor = self.make_supervisor(stale_timeout_seconds=10, frame_ttl_seconds=10)
        try:
            process, sid = self.start_worker(supervisor)
            process.emit(self.ready_message(sid))
            # Both lines fit the message byte limit but exceed CPython JSON
            # conversion/depth bounds. The next valid packet must still arrive.
            process.stdout.put(b'{"frame_id":' + b'1' * 5000 + b'}\n')
            process.stdout.put(b'[' * 2000 + b'0' + b']' * 2000 + b'\n')
            process.emit(self.frame_message(sid, frame_id=2))
            self.assertTrue(self.wait_for(lambda:supervisor.snapshot()['frames_processed']==1))
            self.assertEqual(supervisor.latest()['frame']['frame_id'],2)
        finally:
            supervisor.close()

    def test_high_resolution_is_explicit_and_cpu_openvino_only(self):
        from traffic_api.settings import Settings
        cfg = Settings(_env_file=None,database_url='postgresql+psycopg://localhost/test',
                       analysis_engine='openvino',analysis_device='cpu',analysis_input_size='1280')
        self.assertEqual(cfg.analysis_input_size,1280)
        supervisor = self.make_supervisor(input_size=1280,requested_engine='openvino')
        args = supervisor._worker_args('high-resolution')
        self.assertEqual(args[args.index('--input-size')+1],'1280')
        self.assertEqual(supervisor.snapshot()['input_size'],1280)
        with self.assertRaises(ValueError):
            self.make_supervisor(input_size=1280,requested_engine='onnxruntime')

    def test_live_profile_is_forwarded_and_crowded_frames_support_300_objects(self):
        import copy
        supervisor = self.make_supervisor(detection_profile='standard')
        self.assertEqual(supervisor.snapshot()['detection_profile'], 'standard')
        args = supervisor._worker_args('crowded')
        self.assertEqual(args[args.index('--detection-profile') + 1], 'standard')
        message = self.frame_message('crowded', frame_id=1)
        template = message['objects'][0]
        message['objects'] = [{**copy.deepcopy(template), 'track_id':f'crowded:{i+1}'} for i in range(300)]
        self.assertEqual(len(supervisor._validate_frame(message,'crowded')['objects']),300)
        message['objects'].append({**copy.deepcopy(template), 'track_id':'crowded:301'})
        self.assertIsNone(supervisor._validate_frame(message,'crowded'))
        with self.assertRaises(ValueError):
            self.make_supervisor(detection_profile='accuracy')

    def test_motion_confirmation_and_end_metadata_are_checked_before_storage(self):
        import copy
        supervisor = self.make_supervisor()
        sid = 'motion-test-session'
        message = self.frame_message(sid, frame_id=5)
        message['objects'][0].update(track_id=f'{sid}:1', confirmed=True, track_hits=3,
            first_frame_id=3, first_seen_at='2026-11-04T10:29:59Z')
        message['tracking'] = {'algorithm':'motion_v1','min_hits':3,'max_lost_seconds':1.5,'ended_ids':[f'{sid}:2']}
        result = supervisor._validate_frame(message, sid)
        self.assertIsNotNone(result)
        self.assertEqual(result['tracking'], message['tracking'])
        self.assertEqual(result['objects'][0]['track_hits'], 3)
        invalid = []
        for key,value in [('confirmed','true'),('track_hits',True),('track_hits',4),('first_frame_id',6),('first_seen_at','2026-11-04T10:30:01Z')]:
            case = copy.deepcopy(message);case['objects'][0][key]=value;invalid.append(case)
        for ended in [[f'{sid}:1'], ['other-session:2'], [f'{sid}:2',f'{sid}:2']]:
            case = copy.deepcopy(message);case['tracking']['ended_ids']=ended;invalid.append(case)
        for case in invalid:
            self.assertIsNone(supervisor._validate_frame(case, sid))

    def test_motion_revisions_preserve_identity_and_confirmation_validation(self):
        import copy
        supervisor = self.make_supervisor()
        sid = 'revision-session'
        message = self.frame_message(sid, frame_id=5)
        message['objects'][0].update(track_id=f'{sid}:1', confirmed=True, track_hits=3,
                                    first_frame_id=3, first_seen_at='2026-11-04T10:29:59Z')
        for algorithm in ('motion_v1', 'motion_v2'):
            with self.subTest(algorithm=algorithm):
                message['tracking'] = {'algorithm':algorithm, 'min_hits':3,
                                       'max_lost_seconds':1.5, 'ended_ids':[f'{sid}:2']}
                result = supervisor._validate_frame(message, sid)
                self.assertIsNotNone(result)
                self.assertEqual(result['tracking'], message['tracking'])
                self.assertEqual(result['objects'][0]['track_hits'], 3)
                for changes in ({'confirmed':False}, {'track_hits':True}, {'track_hits':4},
                                {'first_frame_id':6}, {'first_seen_at':'2026-11-04T10:30:01Z'}):
                    invalid = copy.deepcopy(message)
                    invalid['objects'][0].update(changes)
                    self.assertIsNone(supervisor._validate_frame(invalid, sid))
                for changes in ({'ended_ids':[f'{sid}:1']}, {'ended_ids':['other:2']},
                                {'ended_ids':[f'{sid}:2', f'{sid}:2']}, {'min_hits':True},
                                {'min_hits':1}, {'max_lost_seconds':float('nan')}):
                    invalid = copy.deepcopy(message)
                    invalid['tracking'].update(changes)
                    self.assertIsNone(supervisor._validate_frame(invalid, sid))
        for algorithm in ('motion_v3', 'motion', None, [], {}):
            with self.subTest(unsupported_algorithm=algorithm):
                invalid = copy.deepcopy(message)
                invalid['tracking']['algorithm'] = algorithm
                self.assertIsNone(supervisor._validate_frame(invalid, sid))

    def test_persistence_receives_validated_metadata_once_and_closes_session_on_stop(self):
        events = []
        supervisor = self.make_supervisor(
            frame_consumer=lambda frame:events.append(('frame', frame)),
            session_consumer=lambda session,reason:events.append(('end', session, reason)),
        )
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda:len(self.factory.processes)==1))
            process = self.factory.processes[0]
            session = supervisor.snapshot()['session_id']
            process.emit(self.ready_message(session))
            self.assertTrue(self.wait_for(lambda:supervisor.snapshot()['runtime_backend'] is not None))
            frame = self.frame_message(session, frame_id=7)
            process.emit(frame)
            process.emit(frame)  # Duplicate must not inflate persistent observations.
            self.assertTrue(self.wait_for(lambda:len(events)==1))
            supervisor.latest()
            supervisor.latest()
            self.assertEqual(len(events), 1)
            metadata = events[0][1]
            self.assertEqual(set(metadata), {'session_id','frame_id','timestamp','objects'})
            self.assertNotIn('image_jpeg_base64', metadata)
            supervisor.stop()
            self.assertEqual(events[-1], ('end', session, 'stopped'))
        finally:
            supervisor.close()

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.python_path = root / "python.exe"
        self.worker_path = root / "vision" / "worker.py"
        self.weights_path = root / "models" / "yolov8n.pt"
        for path in (self.python_path, self.worker_path, self.weights_path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake asset")
        self.factory = FakeProcessFactory()
        self.jobs: list[FakeJob] = []
        self.clock = FakeClock()
        self.source_ready = threading.Event()
        self.source_ready.set()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_supervisor(self, **overrides: Any) -> AnalysisSupervisor:
        options: dict[str, Any] = {
            "python_path": self.python_path,
            "worker_path": self.worker_path,
            "weights_path": self.weights_path,
            "source_url": "rtsp://127.0.0.1:8554/alain-camera-01",
            "log_dir": Path(self.temp_dir.name) / "logs",
            "source_available": self.source_ready.is_set,
            "max_fps": 5,
            "process_factory": self.factory,
            "job_factory": self.make_job,
            "retry_initial_seconds": 0.04,
            "retry_max_seconds": 0.08,
            "startup_timeout_seconds": 0.5,
            "stale_timeout_seconds": 0.12,
            "frame_ttl_seconds": 0.08,
            "healthy_reset_seconds": 0.1,
            "poll_interval_seconds": 0.01,
            "terminate_timeout_seconds": 0.02,
        }
        options.update(overrides)
        return AnalysisSupervisor(**options)

    def make_job(self, process: FakeProcess) -> FakeJob:
        job = FakeJob(process)
        self.jobs.append(job)
        return job

    @staticmethod
    def wait_for(predicate: Any, timeout: float = 1.5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return bool(predicate())

    @staticmethod
    def ready_message(
        session_id: str,
        *,
        runtime_backend: str = "onnxruntime",
        requested_device: str = "cpu",
        execution_provider: str = "CPUExecutionProvider",
        device: str = "cpu",
        fallback_reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "type": "ready", "session_id": session_id,
            "runtime_backend": runtime_backend, "execution_provider": execution_provider,
            "device": device, "requested_device": requested_device,
            "fallback_reason": fallback_reason,
        }

    @staticmethod
    def frame_message(session_id: str, frame_id: int = 1, **overrides: Any) -> dict[str, Any]:
        message: dict[str, Any] = {
            "type": "frame",
            "session_id": session_id,
            "frame_id": frame_id,
            "timestamp": "2026-11-04T10:30:00Z",
            "width": 1280,
            "height": 720,
            "inference_ms": 12.5,
            "inference_fps": 5.0,
            "objects": [
                {"track_id": 11, "label": "car", "confidence": 0.94, "box": [0.1, 0.2, 0.5, 0.7]}
            ],
            "image_jpeg_base64": base64.b64encode(_JPEG).decode("ascii"),
        }
        message.update(overrides)
        return message

    def start_worker(self, supervisor: AnalysisSupervisor) -> tuple[FakeProcess, str]:
        existing_count = len(self.factory.processes)
        supervisor.start()
        self.assertTrue(self.wait_for(lambda: len(self.factory.processes) > existing_count))
        process = self.factory.processes[-1]
        session_id = supervisor.snapshot()["session_id"]
        self.assertIsNotNone(session_id)
        return process, session_id

    def test_open_and_polling_are_idle_until_explicit_start(self) -> None:
        supervisor = self.make_supervisor()
        try:
            snapshot = supervisor.open()
            self.assertEqual(snapshot["state"], "stopped")
            self.assertFalse(snapshot["desired_running"])
            self.assertEqual(self.factory.processes, [])
            self.assertIsNone(supervisor.latest()["frame"])
        finally:
            supervisor.close()

    def test_worker_waits_for_camera_source_before_spawn(self) -> None:
        self.source_ready.clear()
        supervisor = self.make_supervisor()
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "waiting"))
            self.assertIsNone(supervisor.snapshot()["next_retry_at"])
            self.assertIsNone(supervisor.snapshot()["last_error"])
            self.assertEqual(self.factory.processes, [])
            resumed_at = time.monotonic()
            self.source_ready.set()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1, timeout=0.2))
            self.assertLess(time.monotonic() - resumed_at, 0.2)
            args, kwargs = self.factory.calls[0]
            self.assertFalse(kwargs["shell"])
            self.assertEqual(kwargs["bufsize"], 64 * 1024)
            self.assertEqual(args[0], str(self.python_path))
            self.assertEqual(args[1], str(self.worker_path))
            self.assertEqual(args[args.index("--max-fps") + 1], "5")
            self.assertEqual(args[args.index("--cpu-threads") + 1], "4")
            self.assertEqual(args[args.index("--opencv-threads") + 1], "1")
            self.assertEqual(args[args.index("--engine") + 1], "onnxruntime")
            self.assertEqual(args[args.index("--device") + 1], "cpu")
            self.assertNotIn("--allow-cpu-fallback", args)
            self.assertNotIn("--pipelined-output", args)
        finally:
            supervisor.close()

    def test_ready_transitions_to_waiting_then_valid_frame_to_running(self) -> None:
        supervisor = self.make_supervisor()
        try:
            process, session_id = self.start_worker(supervisor)
            self.assertEqual(supervisor.snapshot()["device"], "unknown")
            self.assertIsNone(supervisor.snapshot()["execution_provider"])
            process.emit(self.ready_message(session_id))
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "waiting"))
            self.assertEqual(supervisor.snapshot()["device"], "cpu")
            self.assertEqual(supervisor.snapshot()["execution_provider"], "CPUExecutionProvider")
            self.assertEqual(supervisor.snapshot()["runtime_backend"], "onnxruntime")
            self.assertIsNone(supervisor.latest()["frame"])
            process.emit(self.frame_message(session_id))
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "running"))
            latest = supervisor.latest()
            self.assertEqual(latest["frame"]["frame_id"], 1)
            self.assertEqual(latest["status"]["frames_processed"], 1)
            self.assertEqual(latest["status"]["inference_ms"], 12.5)
            latest["frame"]["objects"][0]["label"] = "mutated by caller"
            self.assertEqual(supervisor.latest()["frame"]["objects"][0]["label"], "car")
        finally:
            supervisor.close()

    def test_ordinary_preview_does_not_import_speed_dependencies(self) -> None:
        supervisor = self.make_supervisor()
        sid = "preview"
        # This reproduces a cold reader without relying on machine or import speed.
        with patch.dict(sys.modules, {"traffic_api.live_speed": None}):
            for extra in ({}, {"source_time": None}):
                frame = supervisor._validate_frame(self.frame_message(sid, **extra), sid)
                self.assertIsNotNone(frame)
                self.assertNotIn("source_time", frame)
                self.assertNotIn("speed", frame)
        for malformed in ({"source_time": {}}, {"speed": {}}):
            self.assertIsNone(supervisor._validate_frame(self.frame_message(sid, **malformed), sid))

    def test_conditional_latest_skips_only_the_exact_fresh_session_frame(self) -> None:
        supervisor = self.make_supervisor(clock=self.clock)
        try:
            process, session_id = self.start_worker(supervisor)
            process.emit(self.ready_message(session_id))
            process.emit(self.frame_message(session_id, frame_id=7))
            self.assertTrue(self.wait_for(lambda: supervisor.latest()["frame"] is not None))

            unchanged = supervisor.latest(after_session=session_id, after_frame_id=7)
            self.assertTrue(unchanged["unchanged"])
            self.assertIsNone(unchanged["frame"])
            self.assertEqual(unchanged["status"]["session_id"], session_id)

            different_frame = supervisor.latest(after_session=session_id, after_frame_id=6)
            self.assertFalse(different_frame["unchanged"])
            self.assertEqual(different_frame["frame"]["frame_id"], 7)

            different_session = supervisor.latest(after_session="old-session", after_frame_id=7)
            self.assertFalse(different_session["unchanged"])
            self.assertEqual(different_session["frame"]["session_id"], session_id)

            self.clock.advance(9)
            expired = supervisor.latest(after_session=session_id, after_frame_id=7)
            self.assertFalse(expired["unchanged"])
            self.assertIsNone(expired["frame"])
        finally:
            supervisor.close()

    def test_cuda_ready_and_explicit_cpu_fallback_are_truthful(self) -> None:
        cuda = self.make_supervisor(requested_device="cuda")
        try:
            process, session_id = self.start_worker(cuda)
            args, _ = self.factory.calls[-1]
            self.assertEqual(args[args.index("--device") + 1], "cuda")
            self.assertNotIn("--allow-cpu-fallback", args)
            process.emit(self.ready_message(
                session_id, requested_device="cuda", execution_provider="CUDAExecutionProvider", device="cuda:0"
            ))
            self.assertTrue(self.wait_for(lambda: cuda.snapshot()["device"] == "cuda:0"))
            process.crash(0)
            self.assertTrue(self.wait_for(lambda: cuda.snapshot()["device"] == "unknown"))
        finally:
            cuda.close()

        fallback = self.make_supervisor(requested_device="cuda", allow_cpu_fallback=True)
        try:
            process, session_id = self.start_worker(fallback)
            args, _ = self.factory.calls[-1]
            self.assertIn("--allow-cpu-fallback", args)
            process.emit(self.ready_message(
                session_id, requested_device="cuda", fallback_reason="CUDA provider unavailable"
            ))
            self.assertTrue(self.wait_for(lambda: fallback.snapshot()["device"] == "cpu"))
            snapshot = fallback.snapshot()
            self.assertEqual(snapshot["requested_device"], "cuda")
            self.assertEqual(snapshot["execution_provider"], "CPUExecutionProvider")
            self.assertEqual(snapshot["fallback_reason"], "CUDA provider unavailable")
            fallback.stop()
            snapshot = fallback.snapshot()
            self.assertEqual(snapshot["device"], "unknown")
            self.assertIsNone(snapshot["execution_provider"])
            self.assertIsNone(snapshot["fallback_reason"])
        finally:
            fallback.close()

    def test_untruthful_provider_metadata_is_ignored(self) -> None:
        supervisor = self.make_supervisor(requested_device="cuda", allow_cpu_fallback=False)
        try:
            process, session_id = self.start_worker(supervisor)
            process.emit(self.ready_message(session_id, requested_device="cpu"))
            process.emit(self.ready_message(session_id, requested_device="cuda"))
            process.emit(self.ready_message(
                session_id, requested_device="cuda", fallback_reason="CUDA provider unavailable"
            ))
            process.emit(self.ready_message(
                session_id, requested_device="cuda", execution_provider="UnknownExecutionProvider", device="cuda:0"
            ))
            time.sleep(0.03)
            snapshot = supervisor.snapshot()
            self.assertEqual(snapshot["state"], "starting")
            self.assertEqual(snapshot["device"], "unknown")
            self.assertIsNone(snapshot["execution_provider"])
        finally:
            supervisor.close()

    def test_cpu_request_cannot_claim_cuda_provider(self) -> None:
        supervisor = self.make_supervisor(requested_device="cpu")
        try:
            process, session_id = self.start_worker(supervisor)
            process.emit(self.ready_message(
                session_id, requested_device="cpu", execution_provider="CUDAExecutionProvider", device="cuda:0"
            ))
            time.sleep(0.03)
            snapshot = supervisor.snapshot()
            self.assertEqual(snapshot["state"], "starting")
            self.assertEqual(snapshot["requested_device"], "cpu")
            self.assertEqual(snapshot["device"], "unknown")
            self.assertIsNone(snapshot["execution_provider"])
        finally:
            supervisor.close()

    def test_openvino_cpu_ready_metadata_matches_requested_engine(self) -> None:
        supervisor = self.make_supervisor(requested_engine="openvino", requested_device="cpu")
        try:
            process, session_id = self.start_worker(supervisor)
            args, _ = self.factory.calls[-1]
            self.assertEqual(args[args.index("--engine") + 1], "openvino")
            process.emit(self.ready_message(
                session_id, runtime_backend="openvino", execution_provider="OpenVINOCPU",
                requested_device="cpu", device="cpu",
            ))
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["runtime_backend"] == "openvino"))
            self.assertEqual(supervisor.snapshot()["requested_engine"], "openvino")
            self.assertEqual(supervisor.snapshot()["execution_provider"], "OpenVINOCPU")
            self.assertEqual(supervisor.snapshot()["device"], "cpu")
        finally:
            supervisor.close()

    def test_openvino_rejects_non_cpu_device(self) -> None:
        with self.assertRaises(ValueError):
            self.make_supervisor(requested_engine="openvino", requested_device="cuda")

    def test_pipelined_output_and_opencv_threads_are_forwarded_only_when_requested(self) -> None:
        supervisor = self.make_supervisor(opencv_threads=4, pipelined_output=True)
        try:
            self.start_worker(supervisor)
            args, _ = self.factory.calls[-1]
            self.assertEqual(args[args.index("--opencv-threads") + 1], "4")
            self.assertIn("--pipelined-output", args)
        finally:
            supervisor.close()

    def test_opencv_thread_count_is_bounded(self) -> None:
        with self.assertRaises(ValueError):
            self.make_supervisor(opencv_threads=0)
        with self.assertRaises(ValueError):
            self.make_supervisor(opencv_threads=9)

    def test_invalid_and_wrong_session_messages_are_ignored(self) -> None:
        supervisor = self.make_supervisor()
        try:
            process, session_id = self.start_worker(supervisor)
            process.emit(self.ready_message("another-session"))
            process.emit(self.frame_message(session_id))
            time.sleep(0.02)
            self.assertEqual(supervisor.snapshot()["state"], "starting")
            process.emit(self.ready_message(session_id))
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "waiting"))

            wrong_session = self.frame_message("another-session")
            bad_box = self.frame_message(session_id, frame_id=2, objects=[
                {"track_id": 12, "label": "car", "confidence": 0.9, "box": [0.9, 0.1, 0.2, 0.3]}
            ])
            bad_jpeg = self.frame_message(session_id, frame_id=3, image_jpeg_base64="not base64")
            too_many = self.frame_message(session_id, frame_id=4, objects=[{}] * 301)
            for message in (wrong_session, bad_box, bad_jpeg, too_many):
                process.emit(message)
            time.sleep(0.03)
            self.assertEqual(supervisor.snapshot()["frames_processed"], 0)
            self.assertIsNone(supervisor.latest()["frame"])

            process.emit(self.frame_message(session_id, frame_id=5))
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["frames_processed"] == 1))
        finally:
            supervisor.close()

    def test_stop_clears_latest_frame_and_cancels_retry(self) -> None:
        supervisor = self.make_supervisor()
        try:
            process, session_id = self.start_worker(supervisor)
            process.emit(self.ready_message(session_id))
            process.emit(self.frame_message(session_id))
            self.assertTrue(self.wait_for(lambda: supervisor.latest()["frame"] is not None))
            supervisor.stop()
            self.assertTrue(process.terminated)
            self.assertFalse(supervisor.snapshot()["desired_running"])
            self.assertIsNone(supervisor.snapshot()["last_error"])
            self.assertIsNone(supervisor.latest()["frame"])

            retry_supervisor = self.make_supervisor()
            try:
                self.source_ready.clear()
                retry_supervisor.start()
                self.assertTrue(self.wait_for(lambda: retry_supervisor.snapshot()["state"] == "waiting"))
                retry_supervisor.stop()
                self.source_ready.set()
                count = len(self.factory.processes)
                time.sleep(0.1)
                self.assertEqual(len(self.factory.processes), count)
            finally:
                retry_supervisor.close()
        finally:
            supervisor.close()

    def test_worker_crash_clears_old_session_and_restarts(self) -> None:
        supervisor = self.make_supervisor()
        try:
            first, first_session = self.start_worker(supervisor)
            first.emit(self.ready_message(first_session))
            first.emit(self.frame_message(first_session))
            self.assertTrue(self.wait_for(lambda: supervisor.latest()["frame"] is not None))
            first.crash(9)
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 2))
            second_session = supervisor.snapshot()["session_id"]
            self.assertNotEqual(first_session, second_session)
            self.assertIsNone(supervisor.latest()["frame"])
            self.assertEqual(supervisor.snapshot()["frames_processed"], 1)
            self.assertGreaterEqual(supervisor.snapshot()["restart_count"], 1)
        finally:
            supervisor.close()

    def test_stale_process_restarts_and_image_ttl_hides_frame_early(self) -> None:
        supervisor = self.make_supervisor(clock=self.clock, stale_timeout_seconds=30, frame_ttl_seconds=8)
        try:
            process, session_id = self.start_worker(supervisor)
            process.emit(self.ready_message(session_id))
            process.emit(self.frame_message(session_id))
            self.assertTrue(self.wait_for(lambda: supervisor.latest()["frame"] is not None))
            self.clock.advance(9)
            self.assertIsNone(supervisor.latest()["frame"])
            self.assertEqual(supervisor.snapshot()["frame_age_ms"], 9000)

            self.clock.advance(22)
            supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "recovering"))
            self.clock.advance(1.1)
            supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 2))
            self.assertGreaterEqual(supervisor.snapshot()["restart_count"], 1)
        finally:
            supervisor.close()

    def test_startup_deadline_restarts_worker_that_never_becomes_ready(self) -> None:
        supervisor = self.make_supervisor(clock=self.clock, startup_timeout_seconds=90)
        try:
            self.start_worker(supervisor)
            self.clock.advance(91)
            supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "recovering"))
            self.clock.advance(1.1)
            supervisor._wake.set()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) >= 2))
        finally:
            supervisor.close()

    def test_source_loss_terminates_worker_and_hides_frame(self) -> None:
        supervisor = self.make_supervisor()
        try:
            process, session_id = self.start_worker(supervisor)
            process.emit(self.ready_message(session_id))
            process.emit(self.frame_message(session_id))
            self.assertTrue(self.wait_for(lambda: supervisor.latest()["frame"] is not None))
            self.source_ready.clear()
            self.assertTrue(self.wait_for(lambda: process.terminated))
            self.assertIsNone(supervisor.latest()["frame"])
            source_off = supervisor.latest(after_session=session_id, after_frame_id=1)
            self.assertFalse(source_off["unchanged"])
            self.assertIsNone(source_off["frame"])
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "waiting"))
        finally:
            supervisor.close()

    def test_silent_worker_does_not_open_an_empty_stderr_log(self) -> None:
        supervisor = self.make_supervisor()
        supervisor.log_dir.mkdir()
        process = FakeProcess()
        process.stderr.finish()
        with patch("traffic_api.analysis.RotatingFileHandler._open", side_effect=AssertionError("Unexpected log open")):
            supervisor._write_stderr_log(process)
        self.assertFalse((supervisor.log_dir / "analysis.log").exists())

    def test_worker_stderr_is_logged_and_released_at_eof(self) -> None:
        supervisor = self.make_supervisor()
        supervisor.log_dir.mkdir()
        process = FakeProcess()
        process.stderr.put(b"First diagnostic\n")
        process.stderr.put(b"Second diagnostic\n")
        process.stderr.finish()
        supervisor._write_stderr_log(process)
        path = supervisor.log_dir / "analysis.log"
        self.assertEqual(path.read_text(encoding="utf-8").splitlines(), ["First diagnostic", "Second diagnostic"])
        path.unlink()  # Windows rejects this if the reader still holds the log.

    def test_missing_assets_set_error_and_explicit_start_rechecks(self) -> None:
        self.weights_path.unlink()
        supervisor = self.make_supervisor()
        try:
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: supervisor.snapshot()["state"] == "error"))
            self.assertIn("weights", supervisor.snapshot()["last_error"].lower())
            self.assertEqual(self.factory.processes, [])
            supervisor.stop()
            self.assertEqual(supervisor.snapshot()["state"], "stopped")
            self.assertIsNone(supervisor.snapshot()["last_error"])
            self.weights_path.write_bytes(b"restored weights")
            supervisor.start()
            self.assertTrue(self.wait_for(lambda: len(self.factory.processes) == 1))
        finally:
            supervisor.close()


if __name__ == "__main__":
    unittest.main()
