"""One owner per SSH channel. No network listener and no shared archive paths."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from .field_checkpoint import MAX_BYTES as MAX_CHECKPOINT

PROTOCOL = 2
MAX_SEGMENT = 2 * 1024**3
MAX_MESSAGE = 16 * 1024**2


def signature(root):
    digest = hashlib.sha256()
    for name in (
        "vision/field_worker.py",
        "vision/field_state.py",
        "vision/field_geometry.py",
        "vision/field_checkpoint.py",
        "backend/src/traffic_api/field_checkpoint.py",
        "vision/worker.py",
        "vision/async_inference.py",
        "vision/openvino_runtime.py",
        "vision/onnx_runtime.py",
        "vision/onnx_artifact.py",
        "study_classification/recording_uvh26.py",
        "study_classification/itc.py",
        "vision/field_review.py",
        "vision/field_inference.py",
        "vision/field_coverage.py",
        "vision/field_dense.py",
        "vision/field_overhead.py",
        "study_classification/uvh26_revised.py",
        "study_classification/uvh26_detector.py",
        "study_classification/uvh26_matching.py",
        "vision/live_uvh.py",
        "vision/live_uvh_child.py",
        "vision/motion_tracker.py",
        "backend/src/traffic_api/passage_engine.py",
        "backend/src/traffic_api/field_movements.py",
        "backend/src/traffic_api/field_profile.py",
        "vision/field_movements.py",
        "backend/src/traffic_api/field_transport.py",
        "scripts/field-node.py",
        "models/active-model.json",
        "models/model-manifest.json",
    ):
        digest.update(name.encode())
        digest.update((root / name).read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def device_identity(salt):
    """Compare physical GPUs within one controller lifetime without exposing their UUIDs.

    UVH's child selects CUDA device zero. A multi-GPU host cannot safely be
    identified by the order of the nvidia-smi listing, so decline admission.
    """
    if not isinstance(salt, str) or not re.fullmatch("[a-f0-9]{32}", salt):
        raise ValueError("Invalid worker pool challenge")
    result = subprocess.run(
        ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=8, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    device = result.stdout.strip().lower()
    if not re.fullmatch(rb"gpu-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", device):
        raise RuntimeError("A distributed worker requires one identifiable NVIDIA GPU")
    return hashlib.sha256(salt.encode("ascii") + device).hexdigest()


def worker_admission(reader, writer, hello):
    """Do not import CUDA libraries or accept media until the controller grants a slot."""
    gpu = device_identity(hello["pool"])
    writer.write(packet(dict(gpu=gpu, **hello)))
    writer.flush()
    if header(reader) != {"admit": gpu}:
        raise ValueError("Analysis device not admitted")


def packet(data):
    return json.dumps(data, separators=(",", ":"), allow_nan=False).encode() + b"\n"


def header(stream, limit=16384):
    raw = stream.readline(limit + 1)
    if not raw:
        return None
    if len(raw) > limit or not raw.endswith(b"\n"):
        raise ValueError("Invalid job header")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Expected job metadata")
    return value


def send_segment(writer, request, nonce):
    request = dict(request)
    path = Path(request.pop("path"))
    with path.open("rb") as source:
        size = path.stat().st_size
        if not 0 < size <= MAX_SEGMENT:
            raise ValueError("Unsupported sealed segment size")
        writer.write(packet(dict(id=nonce, size=size, request=request)))
        remaining = size
        while remaining:
            chunk = source.read(min(1024 * 1024, remaining))
            if not chunk:
                raise OSError("Incomplete archived segment")
            writer.write(chunk)
            remaining -= len(chunk)
        writer.flush()


def serve_jobs(engine, reader, writer):
    """Transport only sealed media and job metadata. Never accept a caller-selected path."""
    # A replacement worker may receive a validated continuity checkpoint in
    # addition to the ordinary route map and segment metadata.
    while (job := header(reader, limit=131072 + MAX_CHECKPOINT)) is not None:
        request = job["request"]
        size = job["size"]
        if (
            type(size) is not int
            or not 0 < size <= MAX_SEGMENT
            or not isinstance(request, dict)
            or "path" in request
        ):
            raise ValueError("Invalid media job")
        with TemporaryDirectory(prefix="traffic-node-") as directory:
            path = Path(directory).resolve() / (uuid4().hex + ".mp4")
            digest = hashlib.sha256()
            with path.open("xb") as media:
                while size:
                    chunk = reader.read(min(1024 * 1024, size))
                    if not chunk:
                        raise EOFError("Truncated recording")
                    digest.update(chunk)
                    media.write(chunk)
                    size -= len(chunk)
            if request["sha256"] != digest.hexdigest():
                raise ValueError("Transfer checksum mismatch")
            try:
                result = engine.process(dict(request, path=str(path)))
            except ValueError:
                result = {"error": "Invalid sealed media", "retryable": False}
            except Exception:
                result = {"error": "Worker unavailable", "retryable": True}
        writer.write(packet(dict(id=job["id"], sha256=request["sha256"], result=result)))
        writer.flush()
        if result.get("retryable"):
            return
