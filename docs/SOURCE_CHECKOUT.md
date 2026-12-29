# Source checkout and local prerequisites

This is a source release of the existing local Windows application. It does not
bundle the development PC, credentials, database or downloaded software. Source
publication is not evidence of field acceptance or a one-command installer for
a new computer. The camera remains opt-in after API startup. For a Linux host,
see [Develop on a Linux host](LINUX_DEVELOPMENT.md).

For the current Review Studio behavior and architecture, see
[System overview](SYSTEM_OVERVIEW.md). The source includes its frontend and
dependency-injected backend factory and the Studio profile assembler. The
assembler expects a verified local predecessor runtime and locally provisioned
assets. The prepared private lifecycle, input catalogue, guard profiles and
existing database stay on the configured host. The
[Version 1.0.1 release notes](releases/Version-1.0.1.md) describe that workflow
and the required local inputs.

## Retrieve the project and pinned upstream source

```powershell
git -c core.autocrlf=false clone --recurse-submodules https://github.com/MissedFrame/Al-Ain-Traffic-Study.git
Set-Location Al-Ain-Traffic-Study
git submodule update --init --recursive
```

OTVision is pinned as a Git submodule, not an empty source folder. Retained
OTAnalytics source, licence and dependency metadata are under `third_party`.
The application-specific changes live in the project's own backend, vision,
training, data and study modules. Upstream model/runtime downloads are described
by the setup scripts and provenance manifests; binaries are not in Git.

## Prerequisites on a new Windows host

- Python 3.12 and `uv`, Node.js/npm with Node satisfying the locked Vite engine
  constraint `^20.19.0 || >=22.12.0`, PostgreSQL 18, and FFmpeg/ffprobe.
- For the current relay: WSL Ubuntu 24.04 with Docker Engine and Compose. Docker
  Desktop is not required. The wrapper requires the documented existing engine,
  loopback forwarding and restricted configuration; it does not install them.
- Optional annotation: the separately configured CVAT Community deployment.
- Sufficient local disk for the intended recordings, database and model files.

The incumbent PowerShell helpers expect a project-local Python at
`.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe`, PostgreSQL binaries
under `.toolchain/postgresql/pgsql/bin`, a native cluster at `data/postgres`, and
FFmpeg/Node/uv on PATH. Provision those paths or deliberately adapt the local
launchers before using them. No toolchain/cluster installation was performed as
part of the initial GitHub upload, and a new-host installation is not claimed
to have been exercised by a successful source clone.

## Configure and prepare explicitly

1. Copy `.env.example` to `.env` only if a local `.env` does not already exist.
   Replace its placeholder database password and URL with your own local values;
   create the corresponding PostgreSQL role/database and keep `.env` private.
2. Recreate the backend with `uv sync --project backend --frozen` using Python
   3.12, and run `npm ci` from `frontend`. Do not commit these environments.
3. Recreate the CPU model/runtime with `scripts/setup-vision.ps1 -Engine openvino`
   after the required local Python path exists. It downloads hash-checked model
   artifacts and prepares CPU environments; it does not start capture.
4. Set the local analysis options to the intended CPU configuration. The source
   defaults and `.env.example` are templates; they are not a copy of the private
   development `.env`. Choose `ANALYSIS_ENGINE=openvino`, `ANALYSIS_DEVICE=cpu`,
   the intended interpreter/weights paths, and validated thread settings. See
   `models/active-model.json` and the CPU performance documents for the recorded
   development profile. Do not enable a study classifier without acceptance.
5. Against a prepared local database, apply the Alembic migrations from `backend`
   using its configured environment. This initializes application tables, not
   site permissions, a dataset or survey acceptance. Do not migrate another
   environment without explicit authorization and backup/recovery planning.
6. Use the normal PostgreSQL, relay, API and dashboard launchers in the root
   README only after these prerequisites are ready. Starting the API keeps the
   USB camera and inference stopped until the operator selects Start.

The native PostgreSQL cluster and the optional PostgreSQL Compose service are
alternative local layouts. Do not run competing servers on port 5432 or assume
that Compose automatically reproduces the documented native installation.
The retained `compose.yaml` is an older optional example, not the deployment
used for the native database. Its `/var/lib/postgresql/data` bind has not been
accepted for the PostgreSQL 18 image's changed data layout. Do not start that
example unchanged or move an existing cluster as part of checkout; a separate
review of PGDATA, persistence and migration is required before using it.

## Start a fresh Review Studio on Windows

After preparing the native PostgreSQL binaries, frontend dependencies, and
OpenVINO CPU runtime and YOLOv8n model, run **Set Up Local Review Studio** once
in VS Code. Then use **Start Al Ain Dashboard**. Studio starts on loopback
and stores imports, runs, and exports in `data/studio`. Its PostgreSQL cluster
uses loopback port 55437. Live operations continue to use their own database.
An installation configured with a verified private Studio profile uses that
profile instead.

The source-checkout Studio starts with an empty recording catalogue. The setup
task prepares the pinned YOLOv8m-1280 tracker export and the isolated UVH-26
RT-DETRv2-S classifier. Run setup again and restart the dashboard when upgrading
an existing checkout. UVH-26 runs on CUDA by default. To provision the CPU
classifier, run `scripts/setup-local-studio.py --classification --uvh26-device cpu`
in the backend Python environment. The recording tracker uses OpenVINO CPU with
an optional CUDA runtime provisioned by adding `--cuda` to setup.

New recording runs use revised UVH-26 matching (`uvh26_revised_matching_v1`)
and save `automatic-classification-v5.json`. This profile assigns study classes
to saved track IDs after tracking. It scores one observation
per 100 ms window and can score up to 128 more frames for unresolved tracks.
The Results panel shows the classifier, class counts and processing time. Motorcycle
family conflicts and saved car tracks called heavy vehicles stay `UNKNOWN` for
review. Previously completed recordings show the original classifier and
results. Use `--legacy-tinyclip` with setup to restore TinyCLIP assets for pending
historical recordings. The live camera detector uses its YOLOv8n CPU profile.

A second recording classifier can be chosen instead. It scores up to five crops
of each saved track against text descriptions of the vehicle capture classes
with SigLIP 2 and saves `automatic-classification-v6.json`, which also names
the capture class of each track. Provision it once with
`scripts/setup-crop-classifiers.py`, then start Review Studio with
`ALAIN_RECORDING_CLASSIFIER=siglip2_zero_shot` in its environment. Without the
setting new recordings keep UVH-26. A recording keeps the classifier it was
imported with. [Decision 0003](decisions/0003-zero-shot-recording-classifier.md)
gives the measurements and the limits; this classifier has not yet been run
through Review Studio on Windows.

`ALAIN_RECORDING_CLASSIFIER=siglip2_trained_head` chooses the same classifier
with a trained head: the text descriptions still decide whether a track shows a
vehicle and whether it is a three-wheeler, and a small head fitted on labelled
tracks, read together with the description scores, names the class of every
other vehicle. It needs the same runtime and nothing more, since the head is
the 37 KB file `config/classification/zero-shot-head-v1-draft.safetensors`.
[Decision 0006](decisions/0006-trained-head-beside-the-zero-shot-rule.md) gives
what it was fitted on, the measurements and the limits; it has not been run
through Review Studio either.

## Compare UVH-26 with saved TinyCLIP results

Run **Set Up UVH-26 Benchmark** once in VS Code. It downloads and verifies the
UVH-26 Majority Voting RT-DETRv2-S checkpoint and upstream code, then provisions
an isolated PyTorch CUDA environment in `.toolchain/uvh26`. The adapter uses
the checkpoint's actual class-head size and the published annotation IDs.

Run **Compare UVH-26 with Saved TinyCLIP** and enter a completed recording run
UUID with an adaptive TinyCLIP receipt. The comparison verifies the retained
video, native timestamps, saved track geometry and TinyCLIP cohort. UVH-26
scores full frames and associates detections to existing track IDs. A study
class requires three agreeing views separated by at least 200 ms, spanning at
least 500 ms and accounting for at least two thirds of the independent matched
views. Ambiguous matches and unsupported subtypes can remain `UNKNOWN`.

Open `tracks.csv` for paired labels and reasons, and `summary.json` for class
counts, transitions, model provenance and runtime. The CSV flags motorcycle
family disagreements and saved car tracks that UVH-26 calls heavy vehicles for
visual review. These flags preserve the original classifications and counts.
Both files are written to a new folder under `output/vision/uvh26/<run-id>/`.
The benchmark leaves saved Studio
results untouched. The comparison measures classification coverage and agreement.
Evaluation of accuracy requires hand-labeled tracks.

## Evaluate the UVH-26 shadow profile and YOLO precision

Run **Compare UVH-26 Shadow with Production** in VS Code with the UUID of a
completed recording that has full-frame UVH-26 results. The shadow profile
scores the first observed frame in each 100 ms interval. It merges same-class
alternatives from a single detector query. A recovery pass adds up to 128
native frames by default, with up to three selected views per eligible unresolved
track. It keeps the first-pass assignments and vehicle-family review decisions.
The new `tracks.csv` and `summary.json` under `output/vision/uvh26-shadow/` contain
the production, first-pass and recovery results for the same saved track IDs.

Use `--reference-csv PATH` with `scripts/benchmark-uvh26.py --shadow --run-id UUID`
in the UVH-26 environment to score the same outputs against human review. The
CSV header is `source_track_id,track_id,study_class`. Take the source ID and
track UUID from the saved recording's track export. Use `LV`, `MV`, `HV`, `MC`,
or `UNKNOWN` for unresolved review. Leave unreviewed tracks out of the CSV.
Coverage and per-class metrics for the supplied tracks appear in the summary.
Use held-out camera sessions for accuracy and include missed or duplicate tracks
in a separate full-passage evaluation. Set `--recovery-frames 0` to measure the
first pass alone, or use a budget up to 512 for experiments.

Run **Benchmark YOLO Recording Precision** to compare FP32 and TF32 on up to 300
native frames of a saved YOLOv8m-1280 CUDA run. The benchmark reports stage timing,
confirmed track totals, and per-frame identity, label, and box changes. It saves
JSON under `output/vision/yolo-precision/`. Run `scripts/benchmark-recording-detector.py`
without `--max-frames` in the CUDA recording environment to compare the entire clip.
The benchmark times decoding, detection, and tracking. The shadow classifier and
precision benchmarks are offline tools.

## What is deliberately excluded

`.env` and credential variants; all `data/` study state, permissions, recordings,
snapshots and generated packages; raw `output/` diagnostics and agent records;
virtual environments, node modules and toolchains; downloaded model weights;
executable binaries; private keys, local database/journal files and archives.
Nothing was deleted from the development PC to exclude it from Git.

The supplied YouTube videos were diagnostic input. Their recordings, extracted
frames and base64-image HTML reviews are not redistributed or approved for
training. Reviewed authored reports and summary documentation are included under
`docs/reports` and `docs/evidence`. Older technical documents retain local
`output/...` evidence references for traceability; those references describe
retained developer artifacts and are not promises that raw evidence is in Git.
The workbench's provided-clip selections depend on those local caches and are
not bundled sample videos in a fresh checkout. Supply your own authorized test
media and configure the corresponding source; a selection does not download
footage or establish permission to train on it.

The progress report is a dated pre-publication snapshot. Original frozen
benchmarks/profile snapshots and local evidence remain unchanged. This source
release does not supply an accepted LV/MV/HV/MC classifier, measured field speed
calibration or a completed 72-hour study. Consult LICENSE, NOTICE.md and
THIRD_PARTY_LICENSES.md before redistribution; no paid licence or service was
purchased for publication.

## Checks

Run relevant unit tests/builds only in prepared environments. PostgreSQL tests
use explicitly selected disposable schemas, and the live camera must not be
started by a test runner. Historical test counts in reports are attributed to
their recorded runs. An exact clean recursive source retrieval proves repository
integrity and submodule availability; it does not prove a newly installed host
or representative traffic accuracy.
