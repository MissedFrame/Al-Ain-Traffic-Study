# Develop on a Linux host

The application was built on Windows. This page records what has been run on Linux and what has not. It was exercised on Ubuntu with an x86-64 CPU and an NVIDIA GPU; nothing here has been tried on another distribution or on ARM.

## What runs

| Part | State on Linux |
| --- | --- |
| Backend API and database migrations | Run through the shell launchers below |
| Dashboard development server | Runs |
| CPU detector export (`vision/export_model.py`) | Verifies against the build listed under `additional_builds` in `models/model-manifest.json` |
| UVH-26 runtime setup (`scripts/setup-uvh26.py`) | Runs with `uv` from `PATH`; CUDA inference verified |
| Offline file analysis (`vision/worker.py --input-file`) | Runs on the OpenVINO CPU environment |
| Simulated camera with UVH-26 class estimates (`replay()` in `scripts/replay-live-analysis.py`) | Runs on a local file with CUDA; see below |
| Classifier benchmark ([CLASSIFIER_BENCHMARK.md](CLASSIFIER_BENCHMARK.md)) | Runs: dataset build on the OpenVINO CPU environment, detectors and crop classifiers with CUDA |
| Zero-shot recording classifier ([decision 0003](decisions/0003-zero-shot-recording-classifier.md)) | Runtime setup, model and decision run with CUDA; the sealed recording run is covered by unit tests only, because Review Studio does not start |
| Trained head of the zero-shot classifier ([decision 0006](decisions/0006-trained-head-beside-the-zero-shot-rule.md)) | Fitting (`scripts/train-zero-shot-head.py`), the model with the head and the decision run with CUDA; the sealed recording run is covered by unit tests only |
| Automatic recording review batch ([FIELD_WHEEL_BODY.md](FIELD_WHEEL_BODY.md), `scripts/field-analyze.py`) | Runs with CUDA on a 4 GB GPU; see below. The Review Studio import that calls the same review does not start |
| Backend, vision and tool unit tests | The suites touched so far pass; a full run has not been done |

## Prerequisites

Install `uv`, Node.js that satisfies the Vite engine range locked in `frontend/package-lock.json` (`^20.19.0 || >=22.12.0`), FFmpeg with `ffprobe`, and Docker. Python 3.12 is fetched by `uv`. The PowerShell launchers, the `.toolchain` Python and the native PostgreSQL cluster described in [SOURCE_CHECKOUT.md](SOURCE_CHECKOUT.md) are not used.

## Set up and start

Copy `.env.example` to `.env`, replace the placeholder password in both places, and add the interpreter and engine for this host:

```
ANALYSIS_PYTHON=<repository>/vision-openvino/.venv/bin/python
ANALYSIS_ENGINE=openvino
ANALYSIS_DEVICE=cpu
```

Then, from the repository root:

```bash
uv sync --project backend --frozen
uv sync --project vision --frozen --no-dev
uv sync --project vision-openvino --frozen --no-dev
(cd frontend && npm ci)
scripts/start-postgres.sh
scripts/migrate-database.sh
scripts/start-api.sh            # add --reload while editing
scripts/start-dashboard.sh
```

`scripts/start-postgres.sh` runs PostgreSQL 18 in a container named `alain-traffic-postgres`, bound to `127.0.0.1:5432`, with its data in the `alain-traffic-pgdata` volume mounted at `/var/lib/postgresql`. It does not use `compose.yaml`, whose data path predates the PostgreSQL 18 image layout. `scripts/stop-postgres.sh` stops the container and keeps the volume.

`scripts/load-env.sh` is sourced by the other launchers. It strips carriage returns, because `.env.example` is stored with Windows line endings and a copied value such as the database name would otherwise end in one. It also puts the repository root on `PYTHONPATH`, which the Windows launcher `scripts/run-python.py` does for the API's imports of top-level packages.

## Models

Download `models/weights/yolov8n.pt` from the source recorded in `models/model-manifest.json` and check its SHA-256, then run:

```bash
vision/.venv/bin/python vision/export_model.py
python3 scripts/setup-uvh26.py --device cuda    # or --device cpu
```

The detector export is deterministic on a given host but not bit-identical between hosts. The exporter accepts the original reference digest and each digest listed under `additional_builds`. Add an entry only after checking that the export reproduces on the host and that its outputs match the checkpoint; the exporter never adds one itself.

## Interpreter paths

`environment_python` in `backend/src/traffic_api/python_runtime.py` returns `<environment>/Scripts/python.exe` on Windows and `<environment>/bin/python` elsewhere. Code that launches a locked environment asks it for the interpreter and passes the answer to `python_command`, which keeps the Windows launcher for a `Scripts` path and starts any other interpreter directly. `ANALYSIS_PYTHON` still has to be set in `.env`, because its default in `settings.py` is the Windows path.

## Classify vehicles in a recorded file

The simulated camera paces a local file through the host tracker and scores confirmed vehicles with UVH-26 on the GPU, as described in [LIVE_UVH.md](LIVE_UVH.md). It needs the UVH-26 CUDA runtime and the receipt that says it is provisioned. On Windows `scripts/setup-local-studio.py --classification` writes that receipt; on Linux write it after the runtime setup has passed:

```bash
python3 scripts/setup-uvh26.py --device cuda
printf '{"schema_version": 1, "device": "cuda"}' > .toolchain/studio-uvh26-runtime.json
```

The command line of `scripts/replay-live-analysis.py` accepts only the two demo clips under `output/vision/road-traffic-demo/`, which are not part of the checkout. `scripts/compare-vehicle-profiles.py` passes other files to its `replay()` function, and the same call works from the repository root. Give the clip's length in seconds and its exact frame count:

```bash
PYTHONPATH=. backend/.venv/bin/python - <<'PYTHON'
from pathlib import Path
import runpy
replay = runpy.run_path('scripts/replay-live-analysis.py')['replay']
replay(45, 'gpu', 10, source_file=Path('/absolute/path/to/clip.mp4'), source_frames=1350)
PYTHON
```

Each run writes `summary.json`, `events.json`, `observations.ndjson` and the class journal to a new directory under `output/vision/live-replays/`. The file is played at its own rate with the live one-frame queue, so a host that analyses slower than the source replaces frames instead of falling behind; the summary reports how many.

The offline worker analyses every frame of a file at whatever rate the host manages, without class estimates:

```bash
vision-openvino/.venv/bin/python -B vision/worker.py --input-file /absolute/path/to/clip.mp4 \
    --offline-origin 2026-01-01T00:00:00+00:00 --offline-origin-kind test \
    --session-id "$(python3 -c 'import uuid; print(uuid.uuid4())')" \
    --weights models/weights/yolov8n.onnx --engine openvino --device cpu --cpu-threads 6 \
    --cpu-core-type performance --opencv-threads 1 --input-size 640 --inference-requests 1 \
    --tracker motion --pipelined-output > worker.ndjson
```

## Review recordings automatically in a batch

The automatic recording review in [FIELD_WHEEL_BODY.md](FIELD_WHEEL_BODY.md) runs from `scripts/field-analyze.py`. Its Windows setup uses the `.toolchain` Python and a PowerShell script; on Linux the same pinned files are installed with the environments above. Every download is checked against the SHA-256 pinned in the code or in the model manifest, and an existing file that does not match is refused.

```bash
python3 scripts/setup-uvh26.py --device cuda
printf '{"schema_version": 1, "device": "cuda"}' > .toolchain/studio-uvh26-runtime.json
vision-openvino/.venv/bin/python scripts/setup-field-wheel-body.py --models output/wheel-models
vision-openvino/.venv/bin/python scripts/setup-accuracy-model.py --model yolov8s
vision-openvino/.venv/bin/python scripts/setup-field-overhead.py
uv pip install --python .toolchain/uvh26/.venv/bin/python --target .toolchain/field-review/deps \
    --no-deps -r scripts/field-review-requirements.txt
```

`scripts/setup-accuracy-model.py` is the counterpart of `scripts/setup-accuracy-model.ps1`. It installs only the checkpoint the review loads. Add `--export` to also build the CPU ONNX model; the export is not bit-identical between hosts, so its digest goes to `models/weights/candidates/<model>-local.json` and the tracked manifest stays as it is. The overhead installer is needed only for the `aerial` and `overhead` profiles.

Write the plan as described in [FIELD_WHEEL_BODY.md](FIELD_WHEEL_BODY.md#repeatable-local-batch) with absolute video paths: a path that contains `..` is refused, which rules out a plan-relative path that climbs out of the plan's folder. Then check the plan and run it:

```bash
vision-openvino/.venv/bin/python scripts/field-analyze.py --plan plan.json --output output/recording-run --dry-run
vision-openvino/.venv/bin/python scripts/field-analyze.py --plan plan.json --output output/recording-run
```

The first pass runs the detector on the CPU and UVH-26 in a CUDA child; the review then runs in `.toolchain/uvh26/.venv` with `.toolchain/field-review/deps` and the OpenVINO environment's packages appended to its import path. `review_batch` in `backend/src/traffic_api/field_recording.py` and `scripts/field-recording-review.py` resolve the interpreter and the `site-packages` folder by host layout. On a GTX 1650 Ti with 4 GiB the review peaked between 2.1 and 2.4 GiB of CUDA memory on twelve clips of up to five minutes, in every profile except `overhead`, which has not been run here.

Both stages take the checkout's own non-blocking GPU reservation (`.toolchain/.traffic-gpu.lock`) and fail at once when another analysis of this checkout holds it. Where other jobs share the GPU through a different lock, wrap the command in that lock and give each recording its own one-item plan and output folder, so the lock is released between recordings. A batch of one-item plans reloads the models for every recording; `primary_seconds` and `review_seconds` in `summary.json` exclude that startup.

## Not ported

- Camera capture uses FFmpeg's DirectShow input (`backend/src/traffic_api/camera.py`). Recorded files can be analysed; a local camera cannot be opened.
- The PowerShell launchers, the VS Code tasks and `scripts/run-python.py` assume the Windows toolchain layout.
- Review Studio does not start, so a recording cannot be imported, sealed and classified by `study_classification/recording_uvh26.py`, and `scripts/compare-recording-uvh.py` has no saved run to read. `scripts/setup-local-studio.py` and `backend/src/traffic_api/local_postgres.py` create and manage a native PostgreSQL cluster with `initdb.exe` and `pg_ctl.exe` from `.toolchain/postgresql`, `scripts/setup-local-studio.py` installs with `.toolchain/uv/uv.exe` and the `.toolchain` Python, and `local_studio.py` requires `.toolchain/ffmpeg/bin/ffprobe.exe`. Its interpreter paths already follow the host.
- The installed Studio package starts from a bundled Windows Python (`scripts/studio_dashboard_start.py`, the trusted worker prefix in `prototype_run_controller.py`, `scripts/assemble-studio-imports.py`, `scripts/package-workstation.py`).
- Field cameras and the desktop project call `ffmpeg.exe`, `ffprobe.exe` and `mediamtx.exe` under `.toolchain`, and several of their scripts pass `subprocess.CREATE_NO_WINDOW` without a fallback (`scripts/desktop_validation.py`, `scripts/simulation_endurance.py`). `scripts/workstation-tools.py`, `scripts/desktop_validation.py`, `scripts/simulation_endurance.py` and `scripts/field-pilot.py` still build `Scripts/python.exe` paths.
