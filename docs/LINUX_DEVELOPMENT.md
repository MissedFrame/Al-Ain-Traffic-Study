# Develop on a Linux host

The application was built on Windows. This page records what has been run on Linux and what has not. It was exercised on Ubuntu with an x86-64 CPU and an NVIDIA GPU; nothing here has been tried on another distribution or on ARM.

## What runs

| Part | State on Linux |
| --- | --- |
| Backend API and database migrations | Run through the shell launchers below |
| Dashboard development server | Runs |
| CPU detector export (`vision/export_model.py`) | Verifies against the build listed under `additional_builds` in `models/model-manifest.json` |
| UVH-26 runtime setup (`scripts/setup-uvh26.py`) | Runs with `uv` from `PATH`; CUDA inference verified |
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

## Not ported

- Camera capture uses FFmpeg's DirectShow input (`backend/src/traffic_api/camera.py`). Recorded files can be analysed; a local camera cannot be opened.
- The PowerShell launchers, the VS Code tasks and `scripts/run-python.py` assume the Windows toolchain layout.
- Review Studio, the desktop project, field cameras and several comparison scripts build interpreter paths as `<environment>/.venv/Scripts/python.exe`. Among them are `local_studio.py`, `field_service.py`, `field_scheduler.py`, `comparison_jobs.py` and `desktop_qualification.py` under `backend/src/traffic_api`, `vision/live_uvh.py`, and `scripts/setup-local-studio.py`. These paths fail on Linux until each is given the host's layout.
