# Al Ain Traffic Data Collection

Local camera capture, CPU OpenTrafficCam detection/tracking, site/camera registration and PostgreSQL track storage for the Al Ain traffic study.

Run **Start Al Ain Dashboard** in VS Code and open `http://127.0.0.1:8000/`. The full dashboard combines the redesigned Recordings, Review, Results, and Reports pages with Live operations for the host camera, site setup, passage and turning counts, and the capture study workbench. [Visitor camera recording](docs/REMOTE_CAMERA.md) uses a dedicated forwardable port.

For [live vehicle class estimates](docs/LIVE_UVH.md), open **Live operations** and enable **Live class estimates (UVH-26)** while stopped. The host tracks on the CPU and estimates classes on the GPU. For a camera-free comparison run **Test Live Analysis (90s + 180s simulated camera)** in VS Code. Both clips must already be available locally. The simulation uses the demo divider, bus/truck continuity and 10 Hz previews. Live cameras start with these options off. See the [audit implementation and verification](docs/AUDIT_IMPLEMENTATION.md) and [closed-session exports](docs/LIVE_UVH_EXPORT.md).

The **Review Studio** features in the full dashboard include recorded-video tracking overlays, explicitly started browser-camera CPU analysis, operator-drawn counting and turning geometry, review-assisted LV/MV/HV/MC assignments, and reports from saved recordings or eligible stopped live segments. A provisioned recording profile can run YOLO detection on an NVIDIA GPU and publish exploratory automatic classes and exports from the same saved Results snapshot. These features use the configured private Studio service on port `18086`. See the [Version 1.0.1 release notes](docs/releases/Version-1.0.1.md) and [system overview](docs/SYSTEM_OVERVIEW.md).

Experimental [CPU section-speed tracking](docs/LIVE_SPEED.md) now connects source video timestamps, two explicit measurement gates, immutable PostgreSQL evidence, and live per-track speed plus saved N/mean/P85. It is disabled until a calibration is configured. The reviewed [implementation summary](docs/evidence/SPEED_TRACKER_IMPLEMENTATION_2026_11_12.md) documents the supplied Short test. Its synthetic distance cannot establish actual road speeds or field acceptance. Raw videos, annotated frames and the embedded-video review remain local and are not redistributed here.

[Study speed reporting](docs/LIVE_SPEED_REPORTS.md) connects saved experimental measurements to frozen study snapshots and draft PDF, Excel and CSV outputs. New schema4 selections use mapped completion observation time; measurements without retained timing enter a separate ingestion-scoped diagnostic population. Historical schema3 snapshots retain ingestion-time selection. Camera/session/calculation/direction populations stay separate. This experimental subsystem remains outside the current prototype's speed-excluded workflow.

## Project report and repository contents

The detailed progress report covers the presentation requirements, architecture and reasons for the stack, current capabilities, evidence and remaining acceptance work: [editable Word report](docs/reports/2026-11-12/Al_Ain_Project_Progress_Report_2026-11-12.docx) and [Markdown report](docs/reports/2026-11-12/Al_Ain_Project_Progress_Report_2026-11-12.md). It is a dated snapshot prepared before the initial repository publication; its Git/runtime observations describe that inspection, not a continuing service monitor.

This repository contains application source, tests, dependency locks, configuration examples, documentation and pinned upstream source. Machine-local secrets, databases, study records, footage, generated diagnostics, downloaded runtimes, model weights and executable binaries are excluded and preserved on the development PC. Start with [fresh-checkout prerequisites and publication boundaries](docs/SOURCE_CHECKOUT.md). Clone with `--recurse-submodules` to retrieve the pinned OTVision source.

The local live camera profile uses **OpenVINO CPU inference** with **YOLOv8n FP32 at 640 input**. The experimental three-request CPU pipeline supports ordered tracking with owned buffers. The [November 9 CPU follow-up](docs/CPU_30FPS_FOLLOWUP_2026_11_09.md) and [earlier 20 FPS implementation](docs/CPU_20FPS_IMPLEMENTATION_2026_11_09.md) document that live performance work. Imported recording analysis has a separate 1280-pixel YOLOv8m profile with CPU or CUDA detection. Live study-class prediction still requires an approved classifier bundle and representative validation.

The [LV/MV/HV/MC execution plans](docs/training-plans/README.md) cover the next
classification work: dataset and taxonomy, annotation, CPU training, live
integration, database/API/dashboard changes, and validation. Dataset,
annotation and offline training tools are available; live study classification
and representative model acceptance remain pending.

[Durable assessment storage](docs/DURABLE_ASSESSMENT_STORAGE.md) adds a local
SQLite journal, immutable PostgreSQL model history, safe track attachment and
read APIs. Generic labels remain separate; an approved real classifier is still
required before enabling study predictions. Camera capture remains explicit.

The [validation and release tools](docs/VALIDATION_RELEASE_TOOLS.md) score explicit
passage inventories and inspect preliminary readiness without starting capture
or activating a model. Synthetic demonstrations validate software mechanics;
real study release remains blocked on approved evidence.

The [dataset and taxonomy tools](docs/DATASET_TAXONOMY_TOOLS.md) now provide an
empty private draft, source-rights/hash checks, split auditing and immutable
reviewed-dataset freeze. [P1 implementation and test evidence](docs/DATASET_TAXONOMY_IMPLEMENTATION_2026_11_08.md)
distinguishes the tested tooling from the real footage and reviewed labels
still required. No model training or recording is enabled by these tools.

The [annotation and quality review tools](docs/ANNOTATION_QA_TOOLS.md) add a
self-hosted CVAT Community label template, native video XML checks, independent
review/adjudication validation, deterministic crop metadata and a hash-bound
handoff to dataset freeze. The live detector remains generic; these tools do
not train or activate LV/MV/HV/MC classification. Approved footage is still
required before creating the real training corpus.

The [CPU training tools](docs/CPU_TRAINING_TOOLS.md) now provide a separate
locked CPU environment, frozen-dataset gates, whole-vehicle crop loading,
scratch MobileNetV3-Small/YOLOv8n-cls experiments, group-level validation and
FP32 ONNX/OpenVINO export checks. [P3 implementation evidence](docs/CPU_TRAINING_IMPLEMENTATION_2026_11_08.md)
distinguishes synthetic software tests from real classifier quality. Training
an Al Ain-specific release candidate requires reviewed study footage. Training
outputs remain private and exploratory.

## Run locally

Use **Tasks: Run Task → Start Al Ain Dashboard** in VS Code and open [the full dashboard](http://127.0.0.1:8000/). It starts the local API, PostgreSQL, and the MediaMTX relay. On a fresh Windows checkout, run **Set Up Local Review Studio** once to enable Recordings, Review, Results, and Reports alongside Live operations. The launcher also supports an existing pinned Studio profile. Old `/prototype` bookmarks on port 8000 open the full dashboard. [Studio setup](docs/SOURCE_CHECKOUT.md#start-a-fresh-review-studio-on-windows)

In **Recordings**, choose a local **MP4** (H.264 or AV1, up to 5 GB), click **Add recording**, then click **Process recording**. **Review** becomes available after tracking and drainage. Local Studio classifies new recordings with UVH-26 RT-DETRv2-S. **Results → Export these results** passes the saved whole-recording snapshot to Reports for PDF, Excel, and CSV. **Reports → Recording analysis report** also supports an explicit elapsed trim for observed tracking results.

Use **Set up video measurements** in the same report to draw directional counting lines and mapped turning gates on the recording. A speed section also needs a measured lane distance and its reference. The CPU worker verifies and replays the retained trajectory evidence, then saves a separate exploratory report package. Field-study exports remain available under **Existing study reports**. Start the private Studio using the versioned `StartStudioImports.cmd` launcher for the current installation.

Imported recordings can take longer to process than their playback duration. The recording worker times out after 30 minutes without an accepted frame. Each accepted frame resets that timer.

The [phase-4 live classifier foundation](docs/LIVE_CLASSIFICATION_TOOLS.md) is
implemented behind a disabled feature flag: bounded CPU inference, separate
study assessments and offline-tested worker/backend seams. It preserves the
existing generic labels and tracking. Durable assessment storage is implemented;
approved compatible classifier artifacts and representative live validation are still pending.

The current MediaMTX launcher uses the existing free Docker Engine inside WSL
`Ubuntu-24.04`, with a pinned official Linux image and localhost-only RTSP/HLS/API
ports. It does not use Docker Desktop or execute the unsigned Windows binary,
which Smart App Control blocked again on November 11. Windows security stays
enabled. See [relay operation and verification](docs/MEDIA_RELAY.md).

API startup keeps capture and inference **stopped**. Under **Live operations**, register or select the camera in **Sites and cameras**, then use **Start capture + analysis** in **Live camera** when ready. **Stop all** cancels retries, clears analysis images, and releases both owned processes. **Restart pipeline** creates a fresh tracking session. See [PostgreSQL track storage](docs/POSTGRES_TRACKING.md).

The Razer Kiyo X uses the DirectShow name `USB Video Device`, 1280×720 MJPEG at 30 fps, and H.264 publishing through loopback MediaMTX. Audio and recording are disabled. The API owns FFmpeg and the separate vision worker; Windows Job Objects release each child if the parent exits.

The analysis panel shows boxes, generic labels, confidence, and session-qualified track IDs drawn on the exact analyzed frame. The raw HLS preview is available below it as an opt-in comparison and stops loading when unused or hidden. Current-frame totals are not movement counts or traffic volumes. The baseline does not distinguish the study's LV/MV/HV classes.

## Vision runtime

`vision-openvino/.venv` is the active, separately locked CPU environment importing the pinned OpenTrafficCam source. OpenVINO 2026.4.1 compiles the selected local YOLOv8n ONNX model explicitly for CPU, requesting six performance-core inference threads and an f32 precision hint. The [November 7 CPU improvements](docs/CPU_PERFORMANCE_IMPROVEMENTS_2026_11_07.md) document scheduling, vectorized tracking, batched writes and validation. The experimental `ANALYSIS_INFERENCE_REQUESTS=3` mode overlaps CPU model computation using three owned requests and one ordered postprocessing/tracking owner. The local default stays at `1` pending live validation. A separate bounded output thread handles JPEG encoding; output order and buffer ownership are preserved. The adapter retains OTVision detection and Ultralytics preprocessing/NMS. The default application motion tracker uses Kalman prediction and global assignment. To use the original OTVision IoU tracker, first set `ANALYSIS_INFERENCE_REQUESTS=1`, then `ANALYSIS_TRACKER=iou`; three-request mode requires motion tracking. The independently locked `vision/.venv` and the stronger medium weights remain available. The local processing ceiling is 30 fps; the dashboard reports the achieved rate.

The dashboard reports encoded output rate, loaded annotated images/sec, and browser-presented video FPS separately. Adaptive serial polling oversamples the worker output rate, with bounded backoff during stalls; conditional requests avoid re-sending an unchanged JPEG, and hidden tabs stop analysis polling. Image loads update refs; a stable 500 ms sampler updates the display-rate metric without another React update for every image. See [current configuration and measured limits](docs/CPU_30FPS_FOLLOWUP_2026_11_09.md), [historical USB CPU results](docs/CPU_LIVE_OPTIMIZATION.md), and [earlier performance work](docs/PERFORMANCE.md). Representative road-view accuracy and sustained throughput remain to be validated.

To recreate the model/runtime without opening the camera:

```powershell
.\scripts\setup-vision.ps1 -Engine openvino
.\scripts\setup-accuracy-model.ps1 -Model yolov8m
```

These commands prepare the original nano baseline and locked CPU environments, then optionally verify/restore the retained medium checkpoint/export. They do not change runtime selection or open the camera. [Accuracy settings and rollback](docs/MODEL_ACCURACY_IMPROVEMENTS.md) describe the stronger model and its historical selection. No model or package downloads occur in the live worker. Source/export hashes and licensing are in the model manifests, LICENSE, NOTICE.md, and THIRD_PARTY_LICENSES.md.

See [live analysis](docs/LIVE_ANALYSIS.md) and [camera controls](docs/CAMERA_CONTROLS.md) for architecture, API routes, recovery and limitations. [Validation evidence](docs/LIVE_ANALYSIS_VALIDATION.md) records the checks completed without opening the USB camera.

Restore the optional medium checkpoint/export with `.\scripts\setup-accuracy-model.ps1 -Model yolov8m` after preparing the locked OpenVINO environment. This verifies the pinned source and does not open the camera or select a different profile. See [accuracy results, limits and rollback](docs/MODEL_ACCURACY_IMPROVEMENTS.md).

## Operations and data

Database credentials remain in ignored `.env`; do not overwrite an existing file with `.env.example`. On the development PC, Python 3.12.13/PostgreSQL 18.6 are under `.toolchain`, API packages are in `backend/.venv`, and dashboard packages are in `frontend/node_modules`. These local installations are not bundled in Git. OTVision and OTAnalytics use separate environments. The current relay uses the pinned Linux container; `third_party/MediaMTX` retains documentation and its licence only in the repository.

In the original RTSP pipeline, logs rotate in ignored `data/logs` and latest annotated images remain in memory; that path does not record video/images. Validated track metadata flows through a bounded background queue and local SQLite retry outbox into PostgreSQL. Saved counts and recent tracks are visible in its dashboard. Review Studio separately retains recording copies and bounded review evidence as described in the system overview. Outbox/backup data is ignored by Git. Camera settings and URLs for the RTSP path are in `backend/src/traffic_api/settings.py`.

The optional PowerShell helpers send the same explicit control requests as the dashboard:

```powershell
.\scripts\start-usb-camera.ps1
.\scripts\stop-usb-camera.ps1
```

Keep the relay terminal open so WSL stays alive. Stop PostgreSQL with
`.\scripts\stop-postgres.ps1` and the relay with Ctrl+C or
`.\scripts\stop-mediamtx.ps1`; use Ctrl+C in the API/dashboard terminals.
`.\scripts\status-mediamtx.ps1` checks the relay. Relay start/stop does not operate
the camera. `start-api.ps1 -Reload` is available for development and releases
capture on each reload.

## Checks

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& $python -I -S scripts/run-python.py --venv backend/.venv -- -m unittest discover -s backend/tests -v
& $python -I -S scripts/run-python.py --venv vision/.venv -- -m unittest discover -s vision -p "test_*.py" -v
& $python -I -S scripts/run-python.py --venv vision-openvino/.venv -- -m unittest discover -s vision -p "test_*.py" -v
```

Frontend compilation: `npm run build` from `frontend`. Unit tests use fake processes and generated images/video. Offline benchmarks use a bundled OpenTrafficCam traffic fixture. Separate live USB/browser acceptance results are recorded in the CPU optimization notes; camera operation always requires an explicit Start after API startup.

[Registration and track persistence](docs/POSTGRES_TRACKING.md), [provisional vehicle passages](docs/VEHICLE_PASSAGE_COUNTING_2026_11_09.md) and [ordered turning movements](docs/TURNING_MOVEMENTS_2026_11_10.md) are implemented. They do not establish complete field-study accuracy. Review Studio now provides draft PDF, Excel and CSV packages. Camera calibration, an accepted trained Al Ain classifier, long-duration survey coverage and field acceptance remain gaps; calibrated speed belongs to the separate experimental subsystem. [Offline event time and bounded quality diagnostics](docs/OFFLINE_REPLAY_AND_QUALITY.md) explain explicit file origins, receipt-time preview freshness and uncertainty limits. The [actual USB/PostgreSQL acceptance test](docs/USB_POSTGRES_LIVE_TEST.md) measured 27.7 analyzed fps with an earlier nano configuration over 59.5 seconds; that historical result does not establish current live performance. Camera state depends on the operator's current session, not this document. See the [November 9 CPU follow-up](docs/CPU_30FPS_FOLLOWUP_2026_11_09.md) for the selected serial CPU configuration and measured limits.
