"""Private NDJSON worker for sealed main-stream MP4 segments.

One detector and one bounded CUDA child serve all cameras. Requests are
processed serially in dispatch order. Compact preparation overlaps two
image transforms with batch-one UVH. Responses drain before switching
cameras. Frames and UVH samples are segment totals, track and crossing counts
are session totals. Upsert tracks_detail by (session_id, track_id). Events are
new crossings, keyed by (session_id, track_id, crossing_index). Join their
latest class to the track because a later segment can revise an estimate.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import file_digest, sha256
from itertools import count
import json
import math
import os
from pathlib import Path
from queue import Empty
import re
import sys
from threading import Event
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT), str(ROOT / "vision")]

from backend.src.traffic_api.field_movements import survey_settings
from backend.src.traffic_api.field_profile import DEFAULT_BATCH_SIZE, MAX_CAMERAS, OVERHEAD_PROFILES, scene_options, with_profile_defaults
from backend.src.traffic_api.field_transport import MAX_MESSAGE
from vision.field_state import CameraState, ORIGIN, counting_line
from vision.field_inference import DeviceFailure, FieldCuda, OrderedVotes, ordered_detections, overlap_detections
from vision.field_review import CrossingReview
from vision.live_uvh import MAX_FRAME_BYTES, _Frame


def local_segment(value):
    if not isinstance(value, str) or value.startswith(("//", "\\\\")) or "://" in value:
        raise ValueError("Expected a local MP4 segment")
    path = Path(value)
    if (
        not path.is_absolute()
        or path.suffix.lower() != ".mp4"
        or ".." in path.parts
        or ":" in value[len(path.drive) :]
    ):
        raise ValueError("Expected an absolute local MP4 segment")
    if os.name == "nt":
        import ctypes

        if not re.fullmatch("[A-Za-z]:", path.drive) or ctypes.windll.kernel32.GetDriveTypeW(
            path.anchor
        ) not in (2, 3):
            raise ValueError("Expected a local disk")
    for item in [*reversed(path.parents), path]:
        if item.is_symlink() or item.is_junction():
            raise ValueError("Segment links are not allowed")
    if not path.is_file():
        raise ValueError("Sealed segment is missing")
    return path


def _pixels(image):
    if image.nbytes <= MAX_FRAME_BYTES:
        return image.tobytes(), *image.shape[:2]
    # A native 4K BGR frame exceeds the private pipe limit. Apply the same
    # pinned UVH PIL RGB bilinear transform before transport. No detector crop
    # or substream substitution. The child's same-size Resize is a no-op.
    return _resize_pixels(image)


def _resize_pixels(image):
    import numpy as np
    from PIL import Image

    # Pillow resamples the three channels independently. Keep BGR order in
    # the RGB storage layout to avoid converting before and after the resize.
    height, width = image.shape[:2]
    packed = memoryview(np.ascontiguousarray(image)).cast("B")
    bgr = Image.frombytes("RGB", (width, height), packed)
    return bgr.resize((640, 640), Image.Resampling.BILINEAR).tobytes(), 640, 640


def _compact_pixels(image):
    """Move the pinned RGB PIL transform ahead of the local child pipe.

    Avoid sending enlarged payloads for small inputs. Never change the full
    detector input, the source geometry or the normalized matching boxes.
    """
    import numpy as np

    if image.ndim != 3 or image.shape[2] != 3 or image.dtype != np.uint8:
        raise ValueError("Expected a BGR8 field image")
    if image.nbytes <= 640 * 640 * 3:
        return _pixels(image)
    return _resize_pixels(image)


_UNSPECIFIED = object()


def _resolve_profile(batch_size, requests, crossing_review, compact_prepare, detector_backend):
    # The API, pilot, process launcher and standalone engine must agree on
    # defaults for explicit older profiles as well as brand new configurations.
    options = dict(batch_size=batch_size, detector_backend=detector_backend)
    if requests is not _UNSPECIFIED:
        options["requests"] = requests
    if compact_prepare is not _UNSPECIFIED:
        options["compact_prepare"] = compact_prepare
    resolved = with_profile_defaults(options)
    requests, compact_prepare = resolved["requests"], resolved["compact_prepare"]
    if type(batch_size) is not int or batch_size not in (1, 2, 4, 8):
        raise ValueError("Invalid field inference batch size")
    if type(requests) is not int or requests not in (1, 2, 3):
        raise ValueError("Invalid field CPU request count")
    if type(crossing_review) is not bool:
        raise ValueError("Invalid field review setting")
    if type(compact_prepare) is not bool or (compact_prepare and batch_size != 1):
        raise ValueError("Compact preparation requires batch one")
    if detector_backend not in ("openvino", "cuda"):
        raise ValueError("Unknown field detector backend")
    if detector_backend == "cuda" and (batch_size != 1 or requests != 1):
        raise ValueError("CUDA detector requires batch one and one request")
    return requests, compact_prepare


def _decoded(reader, cancelled=None):
    """Strict offline decode. Recheck the queue after EOF to close the final-put race."""
    index = 0
    while cancelled is None or not cancelled.is_set():
        ended = reader.ended.is_set()
        try:
            error = reader.errors.get_nowait()
        except Empty:
            pass
        else:
            raise ValueError("Segment decoder failed") from error
        try:
            frame = reader.frames.get(timeout=0 if ended else 0.1)
        except Empty:
            if ended:
                return
            continue
        index += 1
        if frame.frame_id != index:
            raise ValueError("Segment frame gap")
        yield frame


def _source_start(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Expected an aware segment timestamp")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Expected an aware segment timestamp")
    return stamp.astimezone(timezone.utc)


def _session_break(state, epoch, seq, line, started_at, discontinuity):
    if discontinuity:
        return "discontinuity"
    if state is None:
        return "start" if seq == 0 else "worker_restart"
    if state.epoch != epoch:
        return "epoch"
    if seq != state.sequence + 1:
        return "sequence"
    if line != state.line:
        return "geometry"
    if (started_at is None) != (state.expected_start is None):
        return "clock_missing"
    if started_at is not None:
        # The CSV timeline and MP4 duration can have different rounding.
        delta = (started_at - state.expected_start).total_seconds()
        if abs(delta) > 0.002:
            return "clock_gap" if delta > 0 else "clock_overlap"
    return None


class FieldEngine:
    def __init__(
        self,
        detector,
        cuda,
        worker,
        av,
        *,
        batch_size=DEFAULT_BATCH_SIZE,
        requests=_UNSPECIFIED,
        crossing_review=False,
        compact_prepare=_UNSPECIFIED,
        detector_backend="openvino",
    ):
        requests, compact_prepare = _resolve_profile(
            batch_size, requests, crossing_review, compact_prepare, detector_backend
        )
        self.detector, self.cuda, self.worker, self.av = detector, cuda, worker, av
        self.batch_size, self.requests, self.crossing_review = batch_size, requests, crossing_review
        self.compact_prepare, self.detector_backend = compact_prepare, detector_backend
        self.analyze = getattr(worker, "analyze_metadata", worker.analyze_frame)
        self.provenance = {}
        self.cameras = {}
        self.overhead = None
        self.transactions = count(1)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="field-uvh")
        self.prep = (
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="field-prepare") if compact_prepare else None
        )

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.prep is not None:
            self.prep.shutdown(wait=True, cancel_futures=True)
        if self.cuda is not None:
            self.cuda.close()

    def warmup(self):
        """Exercise both models before readiness without entering a camera session."""
        import numpy as np

        state = CameraState("warmup", "warmup", None)
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        captured = self.worker.CapturedFrame(1, ORIGIN, image)
        self.analyze(captured, self.detector, state.tracker, state.ids, state.session)
        self.submit([(state.session, 1, 0, {}, image)]).result()

    def _prepare(self, images):
        started = perf_counter()
        work = []
        for session, frame_id, elapsed, boxes, image in images:
            pixels, height, width = _compact_pixels(image) if self.compact_prepare else _pixels(image)
            work.append(_Frame(0, session, frame_id, elapsed, perf_counter(), boxes, pixels, height, width))
        return work, perf_counter() - started

    def submit(self, images):
        # Only the single UVH executor obtains pipe IDs and talks to the CUDA child.
        # Enqueue in frame order, even when preparation finishes out of order.
        if self.prep is not None:
            ready = self.prep.submit(self._prepare, images)
            return self.pool.submit(self.infer, None, ready)
        return self.pool.submit(self.infer, images)

    def infer(self, images, ready=None):
        work, preparation = self._prepare(images) if ready is None else ready.result()
        started = perf_counter()
        # Pipe IDs are process-global. Native frame IDs never leave the local
        # ordered vote stream and can overlap across cameras.
        wire = [replace(f, frame_id=next(self.transactions)) for f in work]
        try:
            if len(work) == 1:
                predictions = [self.cuda.predict(wire[0])]
            else:
                predictions = self.cuda.predict_batch(wire)
            replies = list(zip(work, predictions, strict=True))
            if any(not isinstance(dets, list) for _, dets in replies):
                raise ValueError("Invalid field prediction list")
        except Exception as exc:
            raise DeviceFailure(f"Shared UVH inference failed: {exc}") from exc
        return replies, (preparation + perf_counter() - started) * 1000, sum(len(f.pixels) for f in work)

    @staticmethod
    def collect(job, telemetry):
        began = perf_counter()
        replies, elapsed, size = job.result()
        telemetry["uvh_wait_ms"] += (perf_counter() - began) * 1000
        telemetry["uvh_ms"] += elapsed
        telemetry["uvh_bytes"] += size
        telemetry["uvh_batches"] += 1
        return replies

    def process(self, request, *, observation_sink=None):
        began = perf_counter()
        camera = request.get("camera_id")
        if not isinstance(camera, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", camera):
            raise ValueError("Invalid camera ID")
        try:
            epoch, seq = request["epoch"], request["sequence"]
            duration, digest = request["duration_seconds"], request["sha256"]
            # A break between files is safe to fence with a new tracker. A gap
            # inside a file has no trustworthy split point in this protocol.
            if request.get("source_pts_discontinuity"):
                raise ValueError("Segment quarantined for internal media timestamp discontinuity")
            started_at = _source_start(request.get("started_at"))
            review = request.get("crossing_review", self.crossing_review)
            if (
                not isinstance(epoch, str)
                or not 1 <= len(epoch) <= 256
                or type(seq) is not int
                or seq < 0
                or type(duration) not in (float, int)
                or not math.isfinite(duration)
                or not 0 < duration <= 86400
                or not isinstance(digest, str)
                or not re.fullmatch("[0-9a-f]{64}", digest)
                or type(review) is not bool
            ):
                raise ValueError("Invalid segment identity or duration")
            line = counting_line(request.get("line"))
            scene = scene_options(request.get("scene_profile"))
            if scene and (review or self.batch_size != 1 or self.detector_backend != "openvino"):
                raise ValueError("Scene comparisons require OpenVINO, batch one and no crossing review.")
            survey = {**survey_settings(request), **scene}
            provenance = self.provenance
            if scene.get("scene_profile") in OVERHEAD_PROFILES:
                from vision.field_overhead import DIGEST, OverheadDetector

                if self.overhead is None:
                    self.overhead = OverheadDetector(ROOT, self.requests)
                provenance = {**self.provenance, "detector_sha256": DIGEST}
            state = self.cameras.get(camera)
            if state is None and len(self.cameras) >= MAX_CAMERAS:
                raise ValueError("Camera capacity exceeded")
            if request.get("restore_checkpoint") is not None:
                from vision.field_checkpoint import restore_camera

                if request.get("checkpoint_enabled") is not True:
                    raise ValueError("Checkpoint restoration is disabled")
                state = restore_camera(request["restore_checkpoint"], camera, epoch, line, survey, provenance)
                if state.sequence + 1 != seq:
                    raise ValueError("Checkpoint predecessor does not match this segment")
            reason = _session_break(state, epoch, seq, line, started_at, request.get("discontinuity"))
            if not reason and state.survey != survey:
                reason = "geometry"
            if reason:
                state = CameraState(camera, epoch, line, survey)
                state.started_at = started_at
            telemetry = dict(
                decode_wait_ms=0.0,
                preprocess_ms=0.0,
                forward_ms=0.0,
                postprocess_ms=0.0,
                tracking_ms=0.0,
                uvh_ms=0.0,
                uvh_wait_ms=0.0,
                uvh_batches=0,
                uvh_bytes=0,
                review_samples=0,
                review_redecoded=0,
                review_decode_ms=0.0,
                review_eligible=0,
            )
            with local_segment(request["path"]).open("rb") as media:
                if file_digest(media, "sha256").hexdigest() != digest:
                    raise ValueError("Segment digest mismatch")
                media.seek(0)
                kwargs = {} if observation_sink is None else {"observation_sink": observation_sink}
                result, candidates = self._run(state, media, duration, telemetry, review, **kwargs)
                media.seek(0)
                if file_digest(media, "sha256").hexdigest() != digest:
                    raise ValueError("Segment changed during analysis")
            state.sequence = seq
            state.expected_start = started_at + timedelta(seconds=duration) if started_at else None
            self.cameras[camera] = state
            output = result.result()
            if state.precision:
                telemetry["precision_repeats"] = len(output["crossing_review_flags"])
            wall = perf_counter() - began
            telemetry.update(wall_ms=wall * 1000, frames_per_second=result.frames / max(1e-9, wall))
            output.update(
                **provenance,
                telemetry={key: round(v, 4) for key, v in telemetry.items()},
                profile=dict(batch_size=self.batch_size, requests=self.requests, crossing_review=review, **scene),
                review_candidates=candidates,
                session_break=reason,
                session_started_at=state.started_at.isoformat() if state.started_at else None,
            )
            if self.compact_prepare:
                output["profile"]["compact_prepare"] = True
            if self.detector_backend != "openvino":
                output["profile"]["detector_backend"] = self.detector_backend
            if request.get("checkpoint_enabled") is True:
                from vision.field_checkpoint import camera_snapshot

                output["checkpoint"] = camera_snapshot(state, provenance)
            _fit_geometry(output)
            return output
        except BaseException:
            # Never carry partially applied identities into a retried segment.
            self.cameras.pop(camera, None)
            raise

    def _run(self, state, media, duration, telemetry, review_enabled, *, geometry_only=False,
             observation_sink=None):
        result = state.segment()
        start, offset = state.next_us, state.frame_id
        reader = self.worker.LatestFrameReader(
            media,
            offline=True,
            av_module=self.av,
            offline_origin=ORIGIN + timedelta(microseconds=start),
            source_epoch=state.session,
        )
        review = CrossingReview(state) if review_enabled and (state.line or state.movement) else None
        votes = None if geometry_only else OrderedVotes(self, result, telemetry, review)
        previous, interval = None, 1
        try:
            reader.start()
            scene = state.survey.get("scene_profile")
            overlap = scene in ("parallel_precision", "dense_precision", "overhead_precision")
            cancelled = Event() if overlap else None
            source = (replace(f, frame_id=offset + f.frame_id) for f in _decoded(reader, cancelled))
            if scene == "overhead_precision":
                predictions = self.overhead.ordered(source, telemetry, precision=True)
            elif scene in OVERHEAD_PROFILES:
                predictions = self.overhead.ordered(source, telemetry)
            else:
                predictions = ordered_detections(source, self.detector, self.requests, telemetry)
            if overlap and (self.requests > 1 or scene == "overhead_precision"):
                predictions = overlap_detections(predictions, telemetry, cancelled)
            with closing(predictions) as stream:
                for captured, detector in stream:
                    if not captured.source_time or captured.source_time["epoch"] != state.session:
                        raise ValueError("Discontinuous media clock")
                    elapsed = (captured.timestamp - ORIGIN) // timedelta(microseconds=1)
                    if previous is not None:
                        interval = elapsed - previous
                    previous = elapsed
                    metadata = self.analyze(
                        captured, detector, state.tracker, state.ids, state.session
                    ).metadata
                    if observation_sink is not None:
                        observation_sink(elapsed, metadata)
                    if scene in OVERHEAD_PROFILES:
                        from vision.field_overhead import attach_categories
                        attach_categories(metadata, detector, captured.bgr.shape)
                    stages = metadata.get("stages_ms", {})
                    for key in ("preprocess", "forward", "postprocess", "tracking"):
                        telemetry[key + "_ms"] += stages.get(key, 0.0)
                    if votes is None:
                        result.observe(metadata, captured.timestamp, elapsed)
                    else:
                        votes.observe(captured, metadata, elapsed)
            if votes is not None:
                votes.submit()
                votes.drain()
            if not result.frames or reader.metrics()["frames_replaced"]:
                raise ValueError("Segment is empty or incomplete")
            state.next_us = start + round(duration * 1_000_000)
            if state.next_us <= state.last_us:
                state.next_us = state.last_us + interval
            candidates = review.finish(result, self, telemetry, media) if review else []
            return result, candidates
        finally:
            reader.close()
            if votes is not None:
                votes.close()


def _fit_geometry(output):
    """Reserve room for the local or remote envelope, including any checkpoint."""
    geometry = output.get("frame_geometry")
    if geometry is not None:
        # Base64 contains no JSON escapes. Avoid serializing a large blob twice.
        shell = {**output, "frame_geometry": {**geometry, "data": ""}}
        size = len(json.dumps(shell, separators=(",", ":"), allow_nan=False)) + len(geometry["data"])
        if size + 1024 > MAX_MESSAGE:
            del output["frame_geometry"]
            output["frame_geometry_error"] = "size_limit"


def replay_geometry(state, media, duration_seconds, detector, *, requests=3, overhead=None):
    """CPU-only archive replay. Reuse detector and the per-session state in media order.

    The caller verifies source digests, continuity and saved track summaries. Returned
    labels are placeholders. Never replace archived classes with replay decisions.
    """
    import av
    from vision import worker

    if state.survey.get("scene_profile") in OVERHEAD_PROFILES and overhead is None:
        raise ValueError("Historical overhead replay requires its original detector")
    if not math.isfinite(duration_seconds) or not 0 < duration_seconds <= 86400:
        raise ValueError("Invalid replay duration")
    telemetry = dict.fromkeys(("decode_wait_ms", "preprocess_ms", "forward_ms", "postprocess_ms", "tracking_ms"), 0.0)
    with closing(FieldEngine(detector, None, worker, av, requests=requests, compact_prepare=False)) as engine:
        engine.overhead = overhead
        result, _ = engine._run(state, media, duration_seconds, telemetry, False, geometry_only=True)
    return result.result()


def verified_detector(root):
    """Return the approved path and the canonical digest of this specific graph."""
    import onnx
    from vision.onnx_artifact import reviewed_digests, stable_bytes

    profile = json.loads((root / "models/active-model.json").read_bytes())
    weights = root / "models/weights/yolov8n.onnx"
    if weights.is_symlink() or profile["weights"] != weights.relative_to(root).as_posix():
        raise ValueError("Unexpected field detector path")
    accepted = {profile["weights_sha256"]}
    if "manifest" in profile:
        manifest = root / "models/model-manifest.json"
        if manifest.is_symlink() or profile["manifest"] != manifest.relative_to(root).as_posix():
            raise ValueError("Unexpected field detector manifest")
        published = json.loads(manifest.read_bytes())
        reference = published["onnx_export"]
        if (reference["file"] != weights.relative_to(manifest.parent).as_posix()
                or reference["sha256"] != profile["weights_sha256"]
                or reference["source_sha256"] != published["sha256"]):
            raise ValueError("Field detector manifest mismatch")
        accepted = reviewed_digests(reference)
    canonical = sha256(stable_bytes(onnx.load(str(weights), load_external_data=False))).hexdigest()
    if canonical not in accepted:
        raise ValueError("Pinned field detector mismatch")
    return weights, canonical


def detector_weights(root):
    return verified_detector(root)[0]


def _load_detector(worker, weights, requests, detector_backend):
    if detector_backend == "cuda":
        detector, _, runtime = worker._load_otvision(
            weights, cpu_threads=1, device="cuda", engine="onnxruntime", input_size=640,
            inference_requests=1, onnx_use_tf32=0, allow_cpu_fallback=False,
        )
        if (
            runtime.get("execution_provider") != "CUDAExecutionProvider"
            or runtime.get("device") != "cuda:0"
            or runtime.get("use_tf32") != 0
            or runtime.get("fallback_reason")
        ):
            raise RuntimeError("Expected the CUDA FP32 field detector with TF32 disabled")
        return detector
    # Three in-flight requests keep two streams fed. With eight threads
    # OpenVINO can otherwise select four streams and leave one idle.
    wide = requests == 3 and (os.cpu_count() or 0) >= 16
    detector, _, runtime = worker._load_otvision(
        weights, cpu_threads=8 if wide else 6, cpu_streams=2 if wide else None,
        device="cpu", engine="openvino", input_size=640, inference_requests=requests,
    )
    if runtime["execution_provider"] != "OpenVINOCPU" or runtime["runtime_properties"]["precision"] != "FP32":
        raise RuntimeError("Expected the OpenVINO CPU FP32 live detector")
    return detector


def load_engine(
    *, batch_size=DEFAULT_BATCH_SIZE, requests=_UNSPECIFIED, crossing_review=False,
    compact_prepare=_UNSPECIFIED, detector_backend="openvino",
):
    import av
    from vision import worker

    requests, compact_prepare = _resolve_profile(
        batch_size, requests, crossing_review, compact_prepare, detector_backend
    )
    weights, detector_digest = verified_detector(ROOT)
    cuda = FieldCuda(ROOT)
    engine = None
    try:
        # The child owns its own environment before the CPU loader sets its
        # device. Overlap the two imports, keeping CUDA detection serialized
        # behind the same exclusive reservation as before.
        if detector_backend == "openvino":
            cuda.launch()
            detector = _load_detector(worker, weights, requests, detector_backend)
            cuda.wait_ready()
        else:
            cuda.start()
            detector = _load_detector(worker, weights, requests, detector_backend)
        engine = FieldEngine(
            detector,
            cuda,
            worker,
            av,
            batch_size=batch_size,
            requests=requests,
            crossing_review=crossing_review,
            compact_prepare=compact_prepare,
            detector_backend=detector_backend,
        )
        from study_classification.recording_uvh26 import UVH26_MODEL
        from backend.src.traffic_api.field_transport import signature

        engine.provenance = dict(
            model_sha256=UVH26_MODEL["checkpoint_sha256"],
            detector_sha256=detector_digest,
            software_sha256=signature(ROOT),
        )
        engine.warmup()
        return engine
    except BaseException:
        if engine is None:
            cuda.close()
        else:
            engine.close()
        raise


def serve(engine, reader, writer):
    def send(result):
        writer.write(json.dumps(result, allow_nan=False, separators=(",", ":")) + "\n")
        writer.flush()

    send({"ready": True})
    for raw in reader:
        try:
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError("Expected an object")
            if "recording_review" in request:
                from vision.field_recording import analyze_import
                send(analyze_import(engine, request))
            else:
                send(engine.process(request))
        except Exception as error:
            print(f"Field analysis failed: {error!r}", file=sys.stderr, flush=True)
            retryable = isinstance(
                error, (DeviceFailure, RuntimeError, TimeoutError, BrokenPipeError, EOFError)
            )
            send({"error": str(error)[:300] or type(error).__name__, "retryable": retryable})
            if retryable:
                # Do not consume another camera's work with a broken shared model.
                return


def worker_options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, choices=(1, 2, 4, 8), default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--requests", type=int, choices=(1, 2, 3), default=argparse.SUPPRESS)
    parser.add_argument("--crossing-review", action="store_true")
    parser.add_argument(
        "--compact-prepare", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS,
        help="Prepare UVH inputs in parallel. Default for the production OpenVINO batch-one profile.",
    )
    parser.add_argument("--detector-backend", choices=("openvino", "cuda"), default="openvino")
    options = with_profile_defaults(vars(parser.parse_args(argv)))
    options.pop("capacity_profile")
    return options


if __name__ == "__main__":
    options = worker_options()
    protocol = sys.stdout
    sys.stdout = sys.stderr
    with closing(load_engine(**options)) as engine:
        serve(engine, sys.stdin, protocol)
