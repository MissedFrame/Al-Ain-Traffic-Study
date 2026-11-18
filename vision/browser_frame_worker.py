"""Guarded browser-frame CPU helper; no source reader, API or database imports.

The private entry point must pin and preload ``traffic_api.live_frame_protocol``
before calling main(). The model is loaded once. Only the tracker and external
ID generator are replaced at a segment boundary; browser time is provenance,
never a native presentation clock or a source-UTC anchor.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
from itertools import count
import math
from pathlib import Path
import re
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
_PROTOCOL_NAME = "traffic_api.live_frame_protocol"
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_FRAME_FIELDS = {"v", "type", "identity", "request", "request_sha256",
                 "frame_id", "timestamp", "clock_basis"}
_OPTIONS = {"--weights", "--weights-sha256", "--cpu-threads", "--input-size",
            "--cpu-core-type"}


class _HelperError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _require(condition: bool, code: str = "live_worker_protocol") -> None:
    if not condition:
        raise _HelperError(code)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _arguments(argv: list[str]) -> tuple[Path, str]:
    """Exact options only: no abbreviation, duplicate override or positionals."""
    values: dict[str, str] = {}
    index = 0
    while index < len(argv):
        token = argv[index]
        _require(type(token) is str, "live_worker_arguments")
        name, separator, value = token.partition("=")
        _require(name in _OPTIONS and name not in values, "live_worker_arguments")
        if not separator:
            index += 1
            _require(index < len(argv), "live_worker_arguments")
            value = argv[index]
        _require(type(value) is str and bool(value) and not value.startswith("--")
                 and "\x00" not in value, "live_worker_arguments")
        values[name] = value
        index += 1
    _require(set(values) == _OPTIONS, "live_worker_arguments")
    _require(values["--cpu-threads"] == "6" and values["--input-size"] == "640"
             and values["--cpu-core-type"] == "performance", "live_worker_arguments")
    expected = values["--weights-sha256"]
    _require(_SHA.fullmatch(expected) is not None, "live_worker_arguments")
    weights = Path(values["--weights"]).resolve(strict=True)
    _require(weights.is_file() and weights.suffix.lower() == ".onnx",
             "live_model_hash_conflict")
    _require(_file_sha256(weights) == expected, "live_model_hash_conflict")
    return weights, expected


def _assert_import_scope() -> None:
    _require(not any(name == "av" or name.startswith("av.") for name in sys.modules),
             "live_decoder_import_forbidden")
    _require(not any(name.startswith("traffic_api.") and name != _PROTOCOL_NAME
                     for name in sys.modules), "live_backend_import_forbidden")


def _pinned_protocol():
    """Root verifies the profile hash before preloading this pure module."""
    module = sys.modules.get(_PROTOCOL_NAME)
    _require(module is not None and bool(getattr(module, "__file__", None)),
             "live_protocol_not_preloaded")
    expected = (PROJECT_ROOT / "backend/src/traffic_api/live_frame_protocol.py").resolve(strict=True)
    _require(Path(module.__file__).resolve(strict=True) == expected,
             "live_protocol_origin_conflict")
    _assert_import_scope()
    return module, _file_sha256(expected)


def _local_vision_module(name: str):
    expected = (Path(__file__).resolve().parent / (name + ".py")).resolve(strict=True)
    spec = importlib.util.find_spec(name)
    _require(spec is not None and bool(spec.origin) and
             Path(spec.origin).resolve(strict=True) == expected,
             "live_model_module_origin_conflict")
    module = importlib.import_module(name)
    _require(Path(module.__file__).resolve(strict=True) == expected,
             "live_model_module_origin_conflict")
    return module


class _FrameWorker:
    def __init__(self, protocol, weights: Path, model_sha256: str, protocol_sha256: str):
        self.protocol = protocol
        self.worker = _local_vision_module("worker")
        self.motion = _local_vision_module("motion_tracker")
        self.detector, initial_tracker, runtime = self.worker._load_otvision(
            weights, cpu_threads=6, device="cpu", allow_cpu_fallback=False,
            engine="openvino", tracker_type="motion", detection_profile="standard",
            input_size=640, cpu_core_type="performance", inference_requests=1)
        _assert_import_scope()
        _require(isinstance(initial_tracker, self.motion.MotionTracker),
                 "live_worker_runtime_conflict")
        _require(type(runtime) is dict and runtime.get("runtime_backend") == "openvino"
                 and runtime.get("execution_provider") == "OpenVINOCPU"
                 and runtime.get("device") == "cpu" and runtime.get("requested_device") == "cpu"
                 and runtime.get("fallback_reason") is None, "live_worker_runtime_conflict")
        self._tracker_parameters = {
            "max_lost_seconds": initial_tracker.max_lost_seconds,
            "min_hits": initial_tracker.min_hits,
            "min_confidence": initial_tracker.min_confidence,
        }
        self.tracker = initial_tracker
        self.ids = count(1)
        self.identity = None
        self.sequence = 0
        self.media_time = None
        self.source_aspect = None
        self.frame_id = 0
        self.timestamp = None
        self.ready = {"v": 1, "type": "ready", "model_sha256": model_sha256,
                      "protocol_sha256": protocol_sha256, "runtime": runtime}
        protocol.validate_ready(self.ready, model_sha256=model_sha256,
                                protocol_sha256=protocol_sha256)

    def reset(self, message: dict) -> dict:
        _require(set(message) == {"v", "type", "identity"})
        identity = self.protocol.validate_identity(message["identity"])
        if self.identity is not None:
            identity = self.protocol.validate_reset(self.identity, identity)
        # reset() on the incumbent tracker retains allocation state. A fresh
        # instance and generator are necessary for the new segment/session.
        tracker = self.motion.MotionTracker(**self._tracker_parameters)
        ids = count(1)
        self.identity, self.tracker, self.ids = identity, tracker, ids
        self.frame_id, self.timestamp = 0, None
        # Owner-global sequence, browser-media time and source aspect deliberately
        # survive geometry changes. A source epoch change is not a segment reset.
        return {"v": 1, "type": "reset_ack", "identity": identity}

    def frame(self, message: dict) -> dict:
        _require(set(message) == _FRAME_FIELDS and self.identity is not None)
        identity = self.protocol.validate_identity(message["identity"])
        _require(identity == self.identity, "live_identity_conflict")
        request = self.protocol.validate_request(message["request"])
        for key in ("run_id", "segment_run_id", "session_id", "source_epoch", "segment_revision"):
            _require(request[key] == identity[key], "live_identity_conflict")
        digest = self.protocol.sha256_json(request)
        _require(message["request_sha256"] == digest, "live_input_hash_conflict")
        _require(request["sequence"] == self.sequence + 1, "live_sequence_conflict")
        _require(type(message["frame_id"]) is int and message["frame_id"] == self.frame_id + 1)
        media_time = request["browser_media_time"]
        _require(self.media_time is None or media_time > self.media_time,
                 "live_media_time_nonmonotonic")
        divisor = math.gcd(request["source_width"], request["source_height"])
        aspect = (request["source_width"] // divisor, request["source_height"] // divisor)
        _require(self.source_aspect is None or aspect == self.source_aspect,
                 "live_source_aspect_conflict")
        _require(message["clock_basis"] == "server_receive_utc")
        timestamp = self.protocol.parse_utc(message["timestamp"])
        _require(self.timestamp is None or timestamp > self.timestamp,
                 "live_clock_nonmonotonic")
        stamp = self.protocol.format_utc(timestamp)
        data, width, height = self.protocol.decode_jpeg(
            request["image_jpeg_base64"], width=request["width"], height=request["height"])
        # Header/hash/dimension checks above precede the native decoder. Decode
        # only these bytes, never a client path or a source/device URL.
        image = self.worker.cv2.imdecode(
            self.worker.np.frombuffer(data, dtype=self.worker.np.uint8),
            self.worker.cv2.IMREAD_COLOR | self.worker.cv2.IMREAD_IGNORE_ORIENTATION)
        _require(image is not None and image.dtype == self.worker.np.uint8
                 and image.shape == (height, width, 3)
                 and image.nbytes <= 1638400 * 3, "live_image_invalid")
        captured = self.worker.CapturedFrame(message["frame_id"], timestamp, image,
                                             source_time=None)
        analyzed = self.worker.analyze_frame(captured, self.detector, self.tracker,
                                            self.ids, identity["session_id"],
                                            speed_tracker=None, speed_camera_id=None)
        frame = self.worker.encode_analyzed_frame(analyzed)
        _require(self.protocol.parse_utc(frame.get("timestamp")) == timestamp,
                 "live_worker_protocol")
        # The incumbent tracker uses isoformat()'s optional fractional seconds.
        # Canonicalize only its representation, never alter the received instant.
        frame["timestamp"] = stamp
        response = {"v": 1, "type": "frame", "identity": identity,
                    "sequence": request["sequence"], "request_sha256": digest,
                    "input_sha256": request["input_sha256"], "frame_id": message["frame_id"],
                    "timestamp": stamp, "clock_basis": "server_receive_utc",
                    "browser_media_time": media_time, "frame": frame}
        self.protocol.validate_frame_response(
            response, identity=identity, request=request, request_sha256=digest,
            frame_id=message["frame_id"], timestamp=stamp)
        _assert_import_scope()
        self.sequence, self.media_time, self.source_aspect = request["sequence"], media_time, aspect
        self.frame_id, self.timestamp = message["frame_id"], timestamp
        return response


def _error_code(error: BaseException) -> str:
    code = getattr(error, "code", None)
    return code if type(code) is str and re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code) else "live_worker_failed"


def main(argv: list[str] | None = None) -> int:
    """Run one model instance using the pinned, bounded private-line protocol."""
    output = sys.stdout.buffer
    incoming = sys.stdin.buffer
    protocol = None
    try:
        # Third-party model diagnostics must never share protocol stdout. The
        # retained-process kernel drains/caps stderr, including native writes.
        with contextlib.redirect_stdout(sys.stderr):
            weights, model_hash = _arguments(list(sys.argv[1:] if argv is None else argv))
            protocol, protocol_hash = _pinned_protocol()
            engine = _FrameWorker(protocol, weights, model_hash, protocol_hash)
        output.write(protocol.encode_line(engine.ready))
        output.flush()
        while True:
            message = protocol.read_bounded_line(incoming)
            _require(message is not None, "live_worker_input_eof")
            _require(type(message) is dict and type(message.get("v")) is int
                     and message["v"] == 1 and type(message.get("type")) is str)
            kind = message["type"]
            if kind == "stop":
                _require(set(message) == {"v", "type", "reason"})
                reason = message["reason"]
                _require(type(reason) is str and 1 <= len(reason) <= 240
                         and all(ord(char) >= 32 for char in reason))
                response = {"v": 1, "type": "stopped"}
            else:
                with contextlib.redirect_stdout(sys.stderr):
                    if kind == "reset":
                        response = engine.reset(message)
                    elif kind == "frame":
                        response = engine.frame(message)
                    else:
                        raise _HelperError("live_worker_protocol")
            output.write(protocol.encode_line(response))
            output.flush()
            if kind == "stop":
                return 0
    except Exception as error:
        # Never echo a payload, image, model path, traceback or library message.
        try:
            if protocol is None:
                import json
                line = (json.dumps({"v": 1, "type": "error", "code": _error_code(error)},
                                   separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
            else:
                line = protocol.encode_line({"v": 1, "type": "error", "code": _error_code(error)})
            output.write(line)
            output.flush()
        except (OSError, ValueError):
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
