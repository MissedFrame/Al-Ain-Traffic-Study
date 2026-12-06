"""Launch the guest inference worker, independent of host camera configuration."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import os
from pathlib import Path
import subprocess

from traffic_api.live_frame_kernel import LiveFrameKernel
from traffic_api.live_frame_protocol import LiveProtocolError
from traffic_api.process_job import ProcessJob
from traffic_api.prototype_run_controller import WorkerCommand
from traffic_api.python_runtime import python_command
from traffic_api.settings import PROJECT_ROOT


_MODEL_PROFILE = {
    'input_size': 640,
    'precision': 'FP32',
    'confidence': 0.25,
    'nms_iou': 0.45,
    'classes': ['person', 'bicycle', 'car', 'motorcycle', 'bus', 'truck'],
    'classification': 'generic COCO labels; LV/MV/HV not inferred',
    'detector': 'OTVision YoloDetector',
    'detection_profile': 'standard',
    'detection_settings': {'profile': 'standard', 'max_output_objects': 300, 'passes': 1},
    'max_output_objects': 300,
    'tracker': 'motion_v2',
    'tracker_settings': {'algorithm': 'motion_v2', 'max_lost_seconds': 3.0,
                         'tentative_lost_seconds': 2.0,
                         'min_hits': 3, 'min_confidence': 0.27},
    'engine': 'openvino',
    'runtime_requested': {'cpu_threads': 6, 'cpu_core_type': 'performance',
                          'opencv_threads': 1, 'inference_requests': 1},
    'device': 'cpu',
    'capture_origin': 'browser_video',
}


def _sha256(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _worker_environment() -> dict[str, str]:
    names = ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR')
    environment = {name: os.environ[name] for name in names if name in os.environ}
    if os.name == 'nt' and 'SystemRoot' in environment:
        root = Path(environment['SystemRoot'])
        environment['PATH'] = os.pathsep.join((str(root / 'System32'), str(root)))
    else:
        environment['PATH'] = os.defpath
    environment['CUDA_VISIBLE_DEVICES'] = ''
    return environment


class _Executor:
    """One retained Popen child and its Windows kill-on-close job."""

    def __init__(self) -> None:
        self._job: ProcessJob | None = None

    def spawn(self, command: WorkerCommand) -> subprocess.Popen[bytes]:
        child = subprocess.Popen(command.argv, cwd=command.cwd, env=command.env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, shell=False,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        try:
            self._job = ProcessJob(child)
        except Exception:
            # Keep the child visible to kernel cleanup. An absent pipe prevents
            # readiness and reset when job assignment could not be established.
            try:
                child.stdin.close()
            except OSError:
                pass
            finally:
                child.stdin = None
        return child

    def request_stop(self, child: subprocess.Popen[bytes]) -> None:
        child.terminate()

    def wait(self, child: subprocess.Popen[bytes], timeout_seconds: float) -> int | None:
        try:
            returncode = child.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            return None
        if self._job is not None:
            self._job.close()
            self._job = None
        return returncode

    def kill(self, child: subprocess.Popen[bytes]) -> None:
        child.kill()


class RemoteWorker(LiveFrameKernel):
    def __init__(self, weights_path: Path):
        try:
            weights = weights_path.resolve(strict=True)
            if weights.suffix.lower() != '.onnx' or not weights.is_file():
                raise LiveProtocolError('live_model_unavailable')
            model_hash = _sha256(weights)
            protocol_hash = _sha256(Path(__file__).with_name('live_frame_protocol.py'))
            vision = PROJECT_ROOT / 'vision'
            bootstrap = vision / 'remote_browser_frame_bootstrap.py'
            helper_hash = _sha256(vision / 'browser_frame_worker.py')
            environment = PROJECT_ROOT / 'vision-openvino' / '.venv'
            python = environment / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
            if not python.is_file() or not bootstrap.is_file():
                raise LiveProtocolError('live_worker_unavailable')
            tracker_settings = _MODEL_PROFILE['tracker_settings']
            argv = python_command(python, [
                str(bootstrap), protocol_hash, helper_hash,
                str(tracker_settings['tentative_lost_seconds']),
                str(tracker_settings['max_lost_seconds']),
                '--weights', str(weights), '--weights-sha256', model_hash,
                '--cpu-threads', '6', '--input-size', '640', '--cpu-core-type', 'performance',
            ])
            if argv[0] == str(python):
                argv[1:1] = ['-I', '-B']
        except LiveProtocolError:
            raise
        except (OSError, RuntimeError, KeyError):
            raise LiveProtocolError('live_worker_unavailable') from None
        # The live kernel uses the shared command shape without a file-run receipt.
        command = WorkerCommand(tuple(argv), vision, _worker_environment(), environment)
        super().__init__(command=command, executor=_Executor(),
                         model_sha256=model_hash, protocol_sha256=protocol_hash)
        self.weights_path = weights
        self.model_sha256 = model_hash
        self.model_profile = deepcopy(_MODEL_PROFILE)


def make_remote_worker_factory(settings):
    """Return a lazy factory; constructing the app never starts or loads a model."""
    weights_path = Path(settings.analysis_weights)

    def create() -> RemoteWorker:
        return RemoteWorker(weights_path)

    return create
