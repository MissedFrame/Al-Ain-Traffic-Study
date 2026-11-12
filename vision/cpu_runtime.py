"""Compatibility entry point for the separately preserved CPU runtime."""
from pathlib import Path

from onnx_runtime import configure_onnx


def configure_cpu_onnx(detector, weights: Path, threads: int) -> None:
    configure_onnx(detector, weights, threads, 'cpu')
