"""Pinned stdio endpoint. Use vision-openvino for CPU detection or vision-gpu for CUDA."""

from contextlib import closing
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vision"), str(ROOT / "backend/src")]


def worker_options(profile):
    """Resolve an explicit wire profile without inheriting new local defaults."""
    required = {"batch_size", "requests", "crossing_review"}
    if not isinstance(profile, dict) or not required <= set(profile) <= required | {"compact_prepare", "detector_backend"}:
        raise ValueError("Unsupported analysis profile")
    # Existing profiles (including three-request controls) used omission to
    # mean disabled. Keep the received profile unmodified for the handshake.
    return {"compact_prepare": False, **profile}


def main():
    from traffic_api.field_transport import header, packet, PROTOCOL, serve_jobs, signature, worker_admission

    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr
    hello = header(reader)
    if (
        not hello
        or set(hello) != {"protocol", "revision", "profile", "pool"}
        or hello["protocol"] != PROTOCOL
        or hello["revision"] != signature(ROOT)
    ):
        raise ValueError("Analysis deployment mismatch")
    profile = worker_options(hello["profile"])
    worker_admission(reader, writer, hello)
    from vision.field_worker import load_engine

    with closing(load_engine(**profile)) as engine:
        writer.write(packet(dict(ready=True, **hello)))
        writer.flush()
        serve_jobs(engine, reader, writer)


if __name__ == "__main__":
    main()
