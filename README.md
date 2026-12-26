# Al Ain Traffic Study

**Version-1.0.4** · [HSR classification, reports and ITC approvals](docs/ITC_1_0_4.md) · [System architecture and operations handbook (PDF, 28 pages)](output/pdf/Al-Ain-Traffic-Study-Handbook.pdf) · [Windows installation](#install-on-windows) · [Troubleshooting](#troubleshooting)

The Al Ain Traffic Study dashboard combines **Live operations** and **Review Studio**. Use it to track vehicles from a camera or an imported recording, count directional crossings and turns, review vehicle classes, and export the evidence behind a report.

A track ID identifies a tracked object within a session. Use crossings of a configured line for traffic volume and ordered gate crossings for turns. Automatic classes are provisional. Field acceptance still requires independent counts and reviewed Al Ain labels.

For previously analyzed footage, open **Review Studio → Recount saved tracks**. The [turning movement guide](docs/TMC.md) covers lane gates, route review, independent checks and Excel drafts. Retained browser analyses have a [separate replay command](docs/TMC_STUDIO.md).

For the HSR project, use [ITC checks and campaign handover](docs/TMC_ITC.md) to verify each TTM location, reconcile the two weaving sites and check the 576 baseline site-quarters across frozen drafts.

For local MP4s, the [seven-class AI review tool](docs/ITC_VIDEO_RECOGNITION.md) adds a second visual pass and a manual review queue. This extension runs from the Windows source checkout, separately from the live workstation.

## Start an existing installation

For Windows field work, see the [Windows workstation guide](docs/WINDOWS_WORKSTATION.md). Run **Build Windows Workstation** once or use **Build Windows Offline Installer** to prepare a separate per-user installation. Open **Accounts and audit** first under the intended workstation administrator's Windows account. Use the toolbar in the same window to switch between **Projects**, **Camera wall**, **Field controls**, **Review Studio** and **Access & audit**. Open a campaign from **Projects** or a [standalone MP4](docs/DESKTOP_IMPORT.md) from **Review Studio**. Switching pages leaves independent recorders running. See [backup and recovery](docs/DESKTOP_RECOVERY.md) and the [24-hour deployment test](docs/DESKTOP_ENDURANCE.md). The browser dashboard and its saved runs remain available.

Before field deployment, use the [dual-stream camera checks](docs/CAMERA_QUALIFICATION.md) to verify recording and preview streams. The [distributed worker guide](docs/DISTRIBUTED_WORKERS.md) covers one GPU per host, failover and worker status. [Dense recovery](docs/DENSE_RECOVERY.md) is an optional per-camera classification trial. Use **Compare Dense Recovery (90s and 180s, GPU)** in VS Code to check it against production with the local fixtures.

1. Open the repository root in VS Code. Run **Tasks: Run Task** from the Command Palette and select **Start Al Ain Dashboard** once.
2. Wait for the relay, frontend build and API startup. Open the [owner dashboard](http://127.0.0.1:8000/). Confirm that **Live operations**, **Recordings**, **Review**, **Results** and **Reports** are available. Camera capture starts only on request.
3. To shut down, finish active recordings, select **Stop all** for live capture and wait for pending writes. Save any provisional report you need before restarting. Use **Tasks: Terminate Task** to stop the dashboard/API and media relay tasks. Allow a few seconds for PostgreSQL to finish shutting down before relaunching. The dashboard stops only the project clusters it started. A live database that you started manually stays running until you stop it with `.\scripts\stop-postgres.ps1` after its clients exit.

For an upgrade, stop the tasks first, back up local data and keep your existing `.env`. Refresh the submodule and locked dependencies, apply pending migrations to the intended live database, and rerun the [Studio setup](#5-set-up-review-studio) for your device. Skip new-cluster initialization.

## Features in Version-1.0.4

For an ITC submission use **Field cameras → HSR traffic survey**. New surveys retain detailed classes, raw observations, independent checks, coverage and report graphics. See the [handover checklist](docs/ITC_1_0_4.md). Earlier four-class recording and live reports remain exploratory.

| Workflow | What you can do |
| --- | --- |
| [Live operations](docs/LIVE_ANALYSIS.md) | Register a site and camera, track vehicles with YOLOv8n and OpenVINO on the CPU, draw counting lines and turning gates, and inspect image quality, frame gaps and processing rate. |
| [Live class estimates](docs/LIVE_UVH.md) | Run UVH-26 RT-DETRv2-S on a CUDA GPU alongside CPU tracking. Inspect the detector label, provisional class and supporting views for each confirmed vehicle. |
| [Tracking and performance experiments](docs/LIVE_PROFILES.md) | Draw a divider along a visible median, enable bus/truck continuity or cap previews at 10 Hz. Compare the default `standard` profile with `review`, `performance` and `rectangular`. The rectangular detector uses 640 × 384 input. |
| [Compare vehicle profiles](docs/VEHICLE_COMPARISON.md) | New CUDA 1280 recordings prepare the next frame on the CPU during GPU inference. In **Recordings**, choose **Coverage & speed · recordings** for optional UVH-26 recovery suggestions. Select **Use previous serial baseline** to compare scheduling. For simulated live feeds, choose **Evidence review · standard tracker** or the experimental tracker and motorcycle checks. Comparisons leave saved labels unchanged. |
| [Recording analysis](docs/SOURCE_CHECKOUT.md#start-a-fresh-review-studio-on-windows) | Track imported video with YOLOv8m at 1280 input. New Studio runs and live UVH-26 estimates use revised matching by default. Recordings retain the 10 Hz sample plan and extra views for unresolved tracks. Earlier runs retain their original results. |
| [Review and evidence](docs/RECORDING_REVIEW_EVIDENCE.md) | Inspect tracking overlays and review classes for light vehicles (LV), medium vehicles (MV), heavy vehicles (HV) and motorcycles (MC). Extract selected frames or a verified log archive. Weak or conflicting evidence can remain `UNKNOWN`. |
| [Reports and exports](docs/LIVE_UVH_EXPORT.md) | Export saved recording results as PDF, Excel and CSV. Download a separate ZIP for a closed live session with event details, a ranked review queue and a checksum manifest. Optional second opinions leave the original counts intact. |

Additional workflows include [browser camera invitations](docs/REMOTE_CAMERA.md), [experimental section speed](docs/LIVE_SPEED.md) using two gates and a measured distance, and [offline review and calibration](docs/LOCAL_CLASSIFIER.md). The [blind review worksheet](docs/LIVE_PROFILES.md#human-review-and-training) hides predictions while reviewers label vehicles. Training and calibration require a separate, approved dataset.

## Install on Windows

Use a Windows x64 host, VS Code, Git with submodule support and PowerShell. After cloning, run the remaining commands from the project root in the same PowerShell session. Stop if a step fails. This is a source checkout. Plan disk space for downloaded models, recordings, databases and retained worker logs. The setup below follows the repository scripts. A full installation on a clean PC has yet to be verified.

### 1. Clone the branch

The following command retrieves the published 1.0.4 baseline. Local ITC additions and later field improvements require the integrated checkout.

```powershell
git -c core.autocrlf=false clone --branch Version-1.0.4 --recurse-submodules https://github.com/MissedFrame/Al-Ain-Traffic-Study.git
Set-Location Al-Ain-Traffic-Study
git submodule status
```

The pinned OTVision source belongs in `third_party/OTVision`. For a checkout missing the submodule, run `git submodule update --init --recursive`.

### 2. Prepare the local tools

The [VS Code tasks](.vscode/tasks.json) and setup scripts expect the following layout. Install complete distributions, including their supporting libraries. Git excludes `.toolchain/`.

| Tool | Required location or configuration |
| --- | --- |
| Python 3.12 x64 | `.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe` |
| uv | `.toolchain/uv/uv.exe`, also available on `PATH` for the vision setup script |
| Node.js and npm | Node 20.19+ within 20.x or 22.12+ on `PATH`. The dashboard task also checks `.toolchain/node/`. |
| PostgreSQL 18 | `.toolchain/postgresql/pgsql/bin/` including `initdb.exe`, `pg_ctl.exe`, `createuser.exe` and `createdb.exe` |
| FFmpeg and FFprobe | `.toolchain/ffmpeg/bin/ffmpeg.exe` and `.toolchain/ffmpeg/bin/ffprobe.exe` |
| MediaMTX | Choose one relay option below. The dashboard starts the relay before the API. |

Once `uv.exe` is in place, you can install Python locally with the following commands. Confirm that the resulting path matches the one used by VS Code.

```powershell
.\.toolchain\uv\uv.exe python install 3.12 --install-dir .\.toolchain\python --no-bin
& '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe' --version
```

Choose the relay for this host.

- **Native Windows relay** — Place a compatible MediaMTX executable at `.toolchain/mediamtx/mediamtx.exe` and a loopback configuration at `.toolchain/mediamtx/local.yml`. Copy [the native configuration](config/mediamtx.local.yml) to that location if you have no existing profile. Keep the `alain-camera-01` path and RTSP, HLS and API ports 8554, 8888 and 9997.
- **WSL relay** — When either native file is absent, the task uses the [WSL relay](docs/MEDIA_RELAY.md). Prepare Docker Engine and Compose in WSL `Ubuntu-24.04` first. The script assumes an existing engine. Keep the relay terminal open.

### 3. Install dependencies and configure live analysis

```powershell
$py = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$backendArgs = @('-I', '-S', 'scripts/run-python.py', '--venv', 'backend/.venv', '--')
$env:Path = "$PWD\.toolchain\uv;$PWD\.toolchain\node;$PWD\.toolchain\ffmpeg\bin;$env:Path"
uv sync --project backend --frozen --python $py
npm.cmd ci --prefix frontend
.\scripts\setup-vision.ps1 -Engine openvino
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

The vision script downloads and verifies the baseline weights, exports YOLOv8n to ONNX and prepares the CPU environments. It leaves the camera off.

The YOLOv8n installer and field worker accept only the primary SHA-256 or an explicitly reviewed build in [the model manifest](models/model-manifest.json). The same checkpoint can produce slightly different fused weights on different processors. Verification removes only the variable export date and preserves existing files byte for byte. The ignored `.toolchain/local-model-manifest.json` records the installed and normalized hashes. It cannot authorize a new build. Field results and overlay replay use the normalized hash of the detector actually loaded. If verification fails, preserve the existing files and check the pinned environment before rebuilding. Studio also omits the variable date on fresh YOLOv8m exports.

Edit the local `.env`. Replace both password placeholders in [the template](.env.example) with the same strong, URL-safe password for `traffic_app`. Set the database host to `127.0.0.1` on port `5432` and the database name to `traffic` in `DATABASE_URL`. Keep credentials private.

Set or update these keys once. Replace the example interpreter path with the absolute path to your checkout. The weight path defaults to `models/weights/yolov8n.onnx`.

```dotenv
ANALYSIS_ENGINE=openvino
ANALYSIS_DEVICE=cpu
ANALYSIS_PYTHON=C:/Projects/Al-Ain-Traffic-Study/vision-openvino/.venv/Scripts/python.exe
ANALYSIS_TRACKER=motion
ANALYSIS_INPUT_SIZE=640
ANALYSIS_INFERENCE_REQUESTS=1
ANALYSIS_LIVE_PROFILE=standard
```

For a different USB camera, set `CAMERA_NAME` to its Windows DirectShow name and check the supported resolution and frame rate against the [camera settings](backend/src/traffic_api/settings.py).

### 4. Prepare the live database

**New installation only.** Confirm port 5432 is free. Use a separate administrator password for `postgres`. When `createuser` asks for the new role's password, enter the `traffic_app` password from `.env`. Connection prompts for `postgres` use the administrator password.

```powershell
$pg = '.\.toolchain\postgresql\pgsql\bin'
if (Test-Path -LiteralPath data/postgres) { throw 'Existing data directory. Check the cluster before continuing.' }
& "$pg\initdb.exe" -D data/postgres -U postgres -W --auth=scram-sha-256 --encoding=UTF8 --locale=C
if ($LASTEXITCODE -ne 0) { throw 'Database initialization failed.' }
.\scripts\start-postgres.ps1
if ($LASTEXITCODE -ne 0) { throw 'Database startup failed.' }
& "$pg\createuser.exe" -h 127.0.0.1 -p 5432 -U postgres --pwprompt traffic_app
if ($LASTEXITCODE -ne 0) { throw 'Role creation failed.' }
& "$pg\createdb.exe" -h 127.0.0.1 -p 5432 -U postgres --owner=traffic_app traffic
```

**Upgrading an existing installation** — Finish active work and stop both databases first. Use **Tasks → Run Task → Back Up Local Study (dashboard stopped)** and follow the [backup and recovery guide](docs/recovery/database-backups.md). The reversible `2c1e94f06d83` migration builds track indexes while writers are stopped. Apply the live migration below and run **Set Up Local Review Studio** for the separate Studio database. See [storage and scaling](docs/DATABASE_SCALING.md) for the migration checks and new recording format.

**New installations and upgrades.** Start an existing cluster with `.\scripts\start-postgres.ps1` if needed. With the live database running, confirm that `DATABASE_URL` targets the right database. An environment variable set in the terminal takes precedence over `.env`. Back up an existing database before running migrations.

```powershell
& $py @backendArgs -m alembic -c backend/alembic.ini upgrade head
& $py @backendArgs -m alembic -c backend/alembic.ini current
```

If you started a new cluster just for migration, stop it with `.\scripts\stop-postgres.ps1` once migration succeeds and all clients exit. The dashboard will then manage that cluster on subsequent starts.

### 5. Set up Review Studio

Choose **one** setup path. Open the repository folder in VS Code for the task, or run the command from the PowerShell session in step 3. The [UVH-26 setup script](scripts/setup-uvh26.py) installs the CUDA 12.8 build of PyTorch by default. Use the CPU option if the host lacks a compatible NVIDIA GPU and driver.

| Hardware and purpose | Setup |
| --- | --- |
| NVIDIA GPU for UVH-26, CPU for recording detection | Run **Tasks: Run Task → Set Up Local Review Studio**. This is the default setup and supports live class estimates. |
| CPU-only recording analysis | Run `& $py @backendArgs scripts/setup-local-studio.py --classification --uvh26-device cpu`. Host tracking remains available. Live UVH-26 estimates require CUDA. |
| NVIDIA GPU for recording detection and classification | Run `& $py @backendArgs scripts/setup-local-studio.py --classification --cuda`. This also provisions the recording detector's CUDA environment. |

Setup prepares the recording models and initializes a separate Studio database on `127.0.0.1:55437`. The setup task releases its own database before provisioning the models and exits after verification. A new catalogue is empty. No previous Studio installation is required. A configured private Studio profile takes precedence if present.

Run [Start Al Ain Dashboard](#start-an-existing-installation). The owner dashboard uses port **8000**, the private Studio service uses **18086**, and visitor invitations use **5180**. Keep the owner and Studio ports local. See [visitor setup](docs/REMOTE_CAMERA.md) before forwarding the visitor port.

## Analyze and export

### Imported recording

1. Open **Recordings**, select an MP4 file (H.264 or AV1, up to 5 GB) and click **Add recording**, then **Process recording**. Processing can take longer than playback.
2. Wait for tracking and pending writes to finish. Open **Review** to check trajectories and ambiguous classes. **Results** shows the classifier, totals and processing time.
3. Choose **Export these results** to use the saved snapshot in **Reports**. Use **Recording analysis report** for an elapsed time range. Choose **Set up video measurements** to draw directional lines or turning gates. Check minute and quarter-hour coverage before interpreting totals.

[Example PDF report](export-samples/report-c51c179b-new-layout.pdf) · [Example Excel workbook](export-samples/study-c51c179b-new-layout.xlsx) · [Recording evidence and coverage](docs/RECORDING_REVIEW_EVIDENCE.md)

### Host camera

1. In **Live operations → Sites and cameras**, register or select the viewpoint. Configure lines and gates while stopped. Draw a divider only where a physical barrier is visible.
2. For provisional classes, enable **Live class estimates (UVH-26)** before choosing **Start capture + analysis**. This option resets when the API restarts. Video recording is a separate action.
3. Check the tracked image, image age, skipped frames and GPU sampling rate. A 10 Hz preview cap reduces JPEG traffic independently of the tracking rate.
4. Select **Stop all** and wait for storage to finish. Check for dropped or rejected updates. Choose **Download provisional report (ZIP)** before starting another session. Keep the manifest with the event tables and inspect `review_queue.csv` for unresolved cases.

## HSR traffic surveys

For a new field project, record coordinates and conditions in **Site register**. Review incomplete intervals and outstanding checks in **Draft delivery**. Four guides cover the HSR workflows.

| Workflow | Where to start |
| --- | --- |
| [HSR precision and repeat crossings](docs/HSR_ACCURACY.md) | Optional per-camera trial. Use **Compare HSR Precision (90s and 180s, Windows GPU)** with the local test fixtures. |
| [Weaving origin and destination](docs/HSR_OD.md) | Configure all visible paths and compare tracked counts with independent observations. |
| [Counter imports](docs/HSR_COUNTERS.md) | Import a device CSV with its JSON profile or run **Rehearse HSR Counter Imports (22 synthetic links)**. |
| [Draft handover](docs/HSR_SUBMISSION.md) | Run **Assess HSR Delivery Package (draft)** to check the ZIP inventory, Excel workbook, classified counts and evidence. ITC acceptance requires independent verification. |

HSR field surveys use **three OpenVINO CPU detector requests and one UVH-26 image per GPU inference** by default. Open **Live operations → Field cameras → HSR traffic survey** on the owner dashboard. The [HSR field guide](docs/HSR_SURVEY.md) covers classified pneumatic counter CSVs, Dubai survey schedules, turning and weaving gates, clock checks, manual review, provisional Excel and CSV reports, and local recovery.

Start with **Rehearse HSR Week (accelerated, synthetic counts)** in VS Code. Use **Test HSR Clips (90s turning and 180s weaving, GPU)** and **Test HSR Cameras (2 simulated HD feeds, GPU)** separately to check local inference and camera recovery. For a new installation, **Create HSR Survey Plan** creates a disarmed template only when `data/field` is absent. Use a [separate campaign directory](docs/HSR_SURVEY.md#prepare-a-private-campaign) if that folder already exists. Replace the example gates and camera addresses, verify dates and clocks, then confirm the schedule before recording.

[HSR production settings and capacity trials](docs/HSR_CAPACITY.md) cover parallel image preparation, worker warm-up, workload-based assignment, recovery checkpoints and per-camera backlog and delay. These features are enabled for new field surveys. The VS Code Full HD tests for 8, 9, 10 and 22 cameras inherit the production defaults. CUDA detection remains optional. Existing camera catalogs retain their recorded settings until explicitly upgraded.

### Compare camera profiles on Windows

Three optional profiles are available in the desktop project and field camera settings. [Parallel inference](docs/CONCURRENT_INFERENCE.md) overlaps CPU detection with ordered tracking and UVH-26. [Dense precision](docs/DENSE_PRECISION.md) adds targeted views around counting lines. [Overhead precision](docs/OVERHEAD_PRECISION.md) adds overlapping VisDrone views for small vehicles. Each uses the installed OpenVINO models and batch-one UVH-26. Leave the scene setting at production for normal surveys.

With the local fixtures and desktop build available, run these VS Code tasks one at a time.

1. **Compare Parallel Inference (90s and 180s, Windows GPU)** checks scheduling alone. **Compare Dense Precision (90s and 180s, Windows GPU)** checks the extra classification views. Each compares both recordings with fresh production inference and checks the exported tracks and classifications.
2. **Test Production (10 distinct Full HD cameras)** and **Test Precision Profiles (10 distinct Full HD cameras)** exercise live capture and queue drain. They create separate projects under `output/field-pilots`. The trial uses dense precision on cameras 05 and 07, overhead precision on 08 and parallel inference on the other seven.
3. **Compare Precision Profiles on Production Camera Archive** takes the production pilot ID and replays its verified footage twice. Read `precision-comparison.json` in the trial directory for matched frame counts, classes, repeat crossings, unknown reasons and processing rates. Capture intervals can vary between live tests.
4. **Prepare Independent Passage Count (closed field shift)** creates an offline copy of one camera's footage for a human observer. Follow the [independent scoring guide](docs/FIELD_SCORING.md) before using changes in coverage to assess accuracy.

## Optional field camera pilot

[Field camera setup and staged tests](docs/FIELD_CAMERAS.md) cover up to 22 wired RTSP cameras, independent recording, delayed shared analysis and per-camera exports in **Live operations → Field cameras**. Each camera keeps recording through temporary catalog stalls. Operators can review unresolved crossings, export shift totals and verify local backups. See the [profile table](docs/HSR_CAPACITY.md#select-a-profile-on-an-analysis-system) to select the previous two-request profile or the older single-request detector. Batch four, extra review views and distributed workers are optional. Use **Compare Field Profiles (90s and 180s, GPU)** in VS Code to compare settings. Test the full camera count and queue drain time on the target workstation before a survey.

## Test without a camera

Run **Test Live Analysis (90s + 180s simulated camera)** in VS Code with the CUDA classifier ready and the GPU free. The paired task compares CPU tracking with and without live UVH-26. It expects the original local test files at these paths.

```text
output/vision/road-traffic-demo/road-traffic-demo-first-90-seconds.mp4
output/vision/road-traffic-demo/road-traffic-demo-first-180-seconds.mp4
```

The videos are excluded from Git. The shorter clip is the start of the longer one, so report the runs separately. Inspect `output/vision/live-replays/` for timing, replaced frames, event counts and unknowns. The task uses a demo divider, continuity checks and a 10 Hz preview cap. Its geometry applies only to these clips.

To test the optional detector, run **Build Rectangular Live Detector** followed by **Compare Production and Rectangular Live Analysis (90s + 180s)**. Read the [hardware and profile requirements](docs/LIVE_PROFILES.md) first. Compare saved results under `output/vision/comparisons/`. A lower unknown count alone cannot establish better accuracy.

### Automated checks

Run **Test Backend (isolated PostgreSQL)** in VS Code or use the first command below. The runner starts a temporary loopback server on a free port. It creates separate databases for the current schema, operator reviews and speed timing, then verifies shutdown and removes its scratch directory. It ignores inherited database URLs. The task requires the project PostgreSQL binaries and backend dependencies. No dashboard or camera is needed.

Reuse `$py` and `$backendArgs` from step 3 in the project root.

```powershell
& $py @backendArgs scripts/run-backend-tests.py
& $py -I -S scripts/run-python.py --venv vision-openvino/.venv -- -m unittest discover -s vision -p "test_*.py" -v
Push-Location frontend
$tests = Get-ChildItem -Path tests -Filter *.test.mjs -File | Select-Object -ExpandProperty FullName
node --test @tests
npm.cmd run build
Pop-Location
```

- Add `--migrated-only` to the backend command to run only the three database-specific suites. Use `--with-live-gpu` for the full suite plus the optional CUDA worker tests after provisioning the 90-second clip, CUDA classifier and rectangular detector.
- The vision suite includes a synthetic regression for tracking after a shape outlier and missed frames. The separate historical USB replay skips explicitly unless the original `output/vision/tracking-fix-2026-11-09/unit/main-continuity-prefix-fixture.json` is present.
- For a 40-frame end-to-end check, start your **local test** database and run `& $py @backendArgs scripts/validate-offline-pipeline.py`. This separate command uses the configured `DATABASE_URL` and a disposable schema in that database. It checks the OTVision clip, frame clock, disabled speed measurements, ordered tracks and database closure. Use a test database where you can create and drop schemas.

See [simulated-camera validation](docs/LIVE_UVH_VALIDATION.md) and [release checks](docs/VALIDATION_RELEASE_TOOLS.md).

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| PostgreSQL is still starting or stopping | Wait for the previous task to release the cluster. Check `data/logs/postgres.supervisor.log` or `data/studio/postgres.supervisor.log` and the corresponding `postgres.log`. Keep any manually managed server under its original owner. |
| Port 8000 or 5180 is busy | Check whether the existing dashboard is already running. Finish active work and terminate its previous VS Code task before restarting. Use `Get-NetTCPConnection -State Listen -LocalPort 8000,5180` to identify the owning process if needed. |
| Only Live operations appears | Check the Studio setup terminal for errors and confirm that `data/studio/database.json` exists. Complete step 5, then restart the dashboard task. |
| Relay fails before the API starts | Check both native relay files. For WSL, verify Docker Engine, Compose and `Get-Command Get-FileHash` in Windows PowerShell. Use `.\scripts\status-mediamtx.ps1` for the WSL relay. |
| Saved runs are unavailable or a selection is locked | Allow the active operation to finish or reconcile. Check the Studio and database logs, then refresh available files and saved runs. Preserve the original run and its evidence. |
| Classes are missing | Check the selected device, model setup and GPU availability. Live estimates require the registered host camera and the opt-in checkbox. For `UNKNOWN`, review supporting frames and conflicting labels. |

## Architecture and further reading

The React dashboard calls the Python API. FFmpeg publishes the host camera through MediaMTX. A separate vision worker tracks vehicles, and PostgreSQL stores the session and crossing events. A local SQLite journal retains live class revisions. Studio stores its own catalogue, imports and runs under `data/studio/`. Keep credentials, study data, recordings, review crops and runtime files private.

- [Architecture and operations handbook (PDF)](output/pdf/Al-Ain-Traffic-Study-Handbook.pdf) · [System overview](docs/SYSTEM_OVERVIEW.md) · [Source checkout](docs/SOURCE_CHECKOUT.md)
- [Camera controls](docs/CAMERA_CONTROLS.md) · [Track persistence](docs/POSTGRES_TRACKING.md) · [Speed reports](docs/LIVE_SPEED_REPORTS.md) · [Offline replay and quality](docs/OFFLINE_REPLAY_AND_QUALITY.md)
- [Dataset and taxonomy](docs/DATASET_TAXONOMY_TOOLS.md) · [Annotation and review](docs/ANNOTATION_QA_TOOLS.md) · [CPU training](docs/CPU_TRAINING_TOOLS.md) · [Assessment storage](docs/DURABLE_ASSESSMENT_STORAGE.md)
- [Historical progress report](docs/reports/2026-11-12/Al_Ain_Project_Progress_Report_2026-11-12.md) · [Implementation and replay evidence](docs/AUDIT_IMPLEMENTATION.md) · [Third-party licenses](THIRD_PARTY_LICENSES.md) · [Notices](NOTICE.md)
