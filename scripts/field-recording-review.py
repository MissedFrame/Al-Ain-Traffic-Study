"""Private GPU stage. Input is supplied by the local recording runner, never by HTTP."""
import json
import os
from pathlib import Path
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]


def main():
    started = perf_counter()
    # The UVH environment owns CUDA Torch. Only append optional packages, so
    # OpenVINO's CPU Torch can never take precedence over the CUDA build.
    sys.path.extend([str(ROOT / ".toolchain/field-review/deps"),
                     str(ROOT / "vision-openvino/.venv/Lib/site-packages")])
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", YOLO_OFFLINE="true")
    import torch
    from study_classification.field_automatic import Models, run

    if not torch.cuda.is_available():
        raise RuntimeError("The recording review needs the UVH CUDA runtime")
    torch.set_num_threads(4)
    models = Models(ROOT / "output/wheel-models")
    print("Automatic recording review on", torch.cuda.get_device_name(), flush=True)
    jobs = json.load(sys.stdin.buffer)
    for job in jobs:
        folder = Path(job["folder"])
        video = Path(job["video"])
        print("Recording", folder.name, job["mode"], flush=True)
        result = run(models, video, folder, job["mode"], progress=lambda msg: print(msg, flush=True))
        print("Completed", folder.name, len(result["events"]), result["counts"],
              "peak CUDA MiB", round(torch.cuda.max_memory_allocated() / 2**20), flush=True)
    print("Review batch seconds", round(perf_counter() - started, 3), flush=True)


if __name__ == "__main__":
    main()
