# Developer setup

This earlier development guide records the initial camera/vision work. Later
work added durable assessments, passage/turning counts, draft study packages
and experimental live speed tracking. For the current source checkout and
selected CPU profile, use [SOURCE_CHECKOUT.md](SOURCE_CHECKOUT.md), the root
README and the [dated project progress report](reports/2026-11-12/Al_Ain_Project_Progress_Report_2026-11-12.md).
Older future-work statements below are historical, not the current feature list.

**Current update:** [Site/camera registration and PostgreSQL track persistence](POSTGRES_TRACKING.md) are implemented. The CPU-only worker and the new permitted-interpreter launcher are documented there; use its current check commands.

The first camera operations batch is implemented: explicit Start/Stop/Restart, a supervised FFmpeg publisher, recovery from unexpected failure, frame-based playback status, and separate component health. See CAMERA_CONTROLS.md for state and API contracts.

## Run

Use the four service scripts in README.md. The camera stays stopped after API startup and throughout health polling. Select Start in the dashboard only when ready. The camera helper scripts now call the API and no longer bypass process ownership.

Installed environments remain separate: backend/.venv, frontend/node_modules, vision/.venv, third_party/OTVision/.venv, and third_party/OTAnalytics/.venv. PostgreSQL data, local toolchain, secrets, and logs remain ignored by Git.

## Checks

From backend: `.venv\Scripts\python.exe -m unittest discover -s tests -v`.
From frontend: `npm run build`.

The current backend suite covers startup/poll safety, local-origin controls, process crashes, stale/zero frame output, relay availability, Stop/retry races, failed Job Object assignment, and Windows cleanup. Publisher tests use fake processes; Windows cleanup tests use harmless Python child processes. Browser verification uses mocked API actions and generated test video. A real camera test is intentionally deferred until the user explicitly starts capture.

Known development warnings: the HLS.js frontend bundle exceeds Vite's 500 KB advisory size; the installed Starlette TestClient emits an httpx migration deprecation. Neither prevents the current checks from passing.

## Remaining study work

Live detection/tracking is now implemented through vision/worker.py and its supervised process. Recording, camera calibration, the Al Ain class taxonomy, movement-event ingestion, and interval/report generation remain future study work. See LIVE_ANALYSIS.md. OTVision and OTAnalytics are installed separately. The live runtime uses downloaded, hash-checked local weights and a locally exported ONNX model; model binaries are excluded from Git. The optional Compose configuration was not used for this native Windows runtime.

Vision environment: vision/.venv; reproduce with scripts/setup-vision.ps1. Worker tests: vision/.venv/Scripts/python.exe -m unittest discover -s vision -p test_worker.py -v.
