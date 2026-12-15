"""Optional host profiles. The recording worker has independent, pinned settings."""
from dataclasses import dataclass
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parents[3]
RECTANGULAR = ROOT / 'models/weights/candidates/yolov8n-384x640.onnx'
PROFILES = ('standard', 'review', 'performance', 'rectangular')


@dataclass(frozen=True)
class LiveProfile:
    weights: Path
    threads: int
    core_type: str
    input_height: int | None
    review: bool


def resolve_profile(name, weights, threads, core_type):
    if name not in PROFILES:
        raise ValueError('Unknown live analysis profile')
    if name in ('performance', 'rectangular'):
        threads, core_type = 5, 'performance'
    rect = name == 'rectangular'
    return LiveProfile(RECTANGULAR if rect else weights, threads, core_type,
                       384 if rect else None, name != 'standard')


def host_profile(settings):
    return resolve_profile(getattr(settings, 'analysis_live_profile', 'standard'),
                           settings.analysis_weights, settings.analysis_cpu_threads,
                           settings.analysis_cpu_core_type)


def worker_environment(review_path=None):
    # Do not accidentally reuse a previous session's evidence destination.
    env = os.environ.copy()
    env.pop('TRAFFIC_UVH_REVIEW_PATH', None)
    if review_path is not None:
        env['TRAFFIC_UVH_REVIEW_PATH'] = str(review_path)
    return env
