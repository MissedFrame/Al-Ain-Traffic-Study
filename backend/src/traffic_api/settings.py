from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    database_url: str
    camera_name: str = "USB Video Device"
    camera_width: int = Field(default=1280, ge=320, le=3840)
    camera_height: int = Field(default=720, ge=240, le=2160)
    camera_fps: int = Field(default=30, ge=1, le=60)
    camera_stream_path: str = "alain-camera-01"
    ffmpeg_executable: str = "ffmpeg"
    analysis_python: Path = PROJECT_ROOT / "vision/.venv/Scripts/python.exe"
    analysis_worker: Path = PROJECT_ROOT / "vision/worker.py"
    analysis_weights: Path = PROJECT_ROOT / "models/weights/yolov8n.onnx"
    analysis_max_fps: float = Field(default=30.0, gt=0, le=30)
    analysis_cpu_threads: int = Field(default=4, ge=1, le=16)
    analysis_cpu_core_type: Literal['any','performance'] = 'any'
    analysis_opencv_threads: int = Field(default=1, ge=1, le=8)
    analysis_pipelined_output: bool = False
    analysis_engine: Literal["onnxruntime", "openvino"] = "onnxruntime"
    analysis_device: Literal["cpu", "cuda"] = "cpu"
    analysis_allow_cpu_fallback: bool = False
    analysis_tracker: Literal['motion', 'iou'] = 'motion'
    analysis_detection_profile: Literal['standard'] = 'standard'
    analysis_input_size: Literal[640,1280] = 640
    analysis_live_profile: Literal['standard', 'review', 'performance', 'rectangular'] = 'standard'
    analysis_inference_requests: Literal[1,3] = 1
    study_classification_enabled: bool = False
    study_classification_bundle: Path | None = None
    analysis_speed_calibration: Path | None = None
    track_outbox_path: Path = PROJECT_ROOT / 'data/persistence/tracks.sqlite3'
    track_outbox_max_bytes: int = Field(default=256*1024*1024,ge=4096,le=4*1024*1024*1024)
    mediamtx_api_url: str = "http://127.0.0.1:9997"
    camera_publish_url: str = "rtsp://127.0.0.1:8554/alain-camera-01"
    camera_hls_url: str = "http://127.0.0.1:8888/alain-camera-01/index.m3u8"
    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", extra="ignore")

    @field_validator('analysis_input_size',mode='before')
    @classmethod
    def parse_input_size(cls,value):
        return int(value) if isinstance(value,str) and value in {'640','1280'} else value

    @field_validator('analysis_inference_requests', mode='before')
    @classmethod
    def parse_inference_requests(cls, value):
        if isinstance(value, str) and value in {'1', '3'}:
            return int(value)
        if type(value) is not int or value not in {1, 3}:
            raise ValueError('analysis_inference_requests must be 1 or 3')
        return value

    @field_validator("mediamtx_api_url", "camera_publish_url", "camera_hls_url")
    @classmethod
    def local_media_url(cls, value: str, info):
        url = urlsplit(value)
        scheme = "rtsp" if info.field_name == "camera_publish_url" else "http"
        if url.scheme != scheme or url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Media endpoints must use loopback addresses on this PC")
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("Local media endpoints must not contain credentials or query parameters")
        return value

    @model_validator(mode="after")
    def matching_paths(self):
        if self.analysis_live_profile != 'standard' and (
                self.analysis_engine != 'openvino' or self.analysis_device != 'cpu'
                or self.analysis_tracker != 'motion' or self.analysis_input_size != 640
                or self.analysis_inference_requests != 1 or self.analysis_pipelined_output
                or self.study_classification_enabled or self.analysis_speed_calibration is not None):
            raise ValueError('Live candidate profiles require serial OpenVINO CPU motion tracking at 640 without study or speed calibration')
        if self.analysis_inference_requests == 3 and (
                self.analysis_engine != 'openvino' or self.analysis_device != 'cpu'
                or self.analysis_input_size != 640 or self.analysis_detection_profile != 'standard'
                or self.analysis_tracker != 'motion'):
            raise ValueError('Three inference requests require OpenVINO CPU, 640 input, standard profile, and motion tracker')
        if self.analysis_cpu_core_type == 'performance' and (self.analysis_engine != 'openvino' or self.analysis_device != 'cpu'):
            raise ValueError('Performance-core selection requires OpenVINO CPU')
        if self.analysis_input_size == 1280 and (self.analysis_engine != 'openvino' or self.analysis_device != 'cpu'):
            raise ValueError('1280 input requires the OpenVINO CPU runtime')
        if self.analysis_engine == "openvino" and self.analysis_device != "cpu":
            raise ValueError("OpenVINO engine currently requires analysis_device='cpu'")
        if urlsplit(self.camera_publish_url).path.strip("/") != self.camera_stream_path:
            raise ValueError("Publisher path must match camera_stream_path")
        if urlsplit(self.camera_hls_url).path.strip("/") != self.camera_stream_path + "/index.m3u8":
            raise ValueError("Preview path must match camera_stream_path")
        return self


settings = Settings()
RUNTIME_DATA = PROJECT_ROOT / "data"


