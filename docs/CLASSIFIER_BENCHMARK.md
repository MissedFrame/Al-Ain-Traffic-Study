# Classifier benchmark

The benchmark scores vehicle classifiers against human labels on a fixed set of tracks. [Decision 0002](decisions/0002-classifier-benchmark-on-fixed-tracks.md) explains the design; this page lists the commands. All of them run from the repository root on a source checkout set up as in [LINUX_DEVELOPMENT.md](LINUX_DEVELOPMENT.md).

A dataset is a directory under `data/benchmark/`, which Git ignores:

| Path | Written by | Holds |
| --- | --- | --- |
| `manifest.json`, `crops/` | `benchmark-build-dataset.py` | The tracks, the views chosen for each, and one crop per view |
| `stage-one/` | `benchmark-build-dataset.py` | The saved detector and tracker observations |
| `predictions/<run>.json` | a run command | One classifier's raw label and scores for each view |
| `labelling-<labeller>.html` | `benchmark-build-labelling-page.py` | The blind labelling page |
| `labels/<labeller>.csv` | the person labelling | One label per track in capture classes |
| `embeddings/` | `benchmark-embed-crops.py` | Cached image embeddings |
| `scores/` | `benchmark-score.py` | Reports as JSON and text |

On a machine with one small graphics card, run one model command at a time.

## Build a dataset

```bash
vision-openvino/.venv/bin/python scripts/benchmark-build-dataset.py \
    --video data/media/youtube/MNn9qKG2UFI.mp4 --dataset data/benchmark/youtube-MNn9qKG2UFI \
    --license CC-BY --attribution "Karol Majek"
```

The build runs the product's stage one over the whole video and is deterministic. `--reuse-observations` rebuilds the manifest and crops from the saved observations without running the detector again. A rebuild that changes the tracks invalidates labels already made: the labelling page keeps its progress under a fingerprint of the tracks and starts empty when that changes.

### Choose the stage one

The product tracks a camera and an imported recording with different models and tracker settings, and a classifier should be measured on the tracks it will be handed. `--stage-one` chooses which of the two cuts the tracks. The observations and the manifest record the name and every argument under `stage_one` and `tracker`.

| `--stage-one` | Detector | Tracker profile | CPU threads | The product runs it for |
| --- | --- | --- | --- | --- |
| `live` (default) | YOLOv8n at 640 | `standard` | 4, any core | A camera |
| `recording` | YOLOv8m at 1280 | `confirmed-relative-center` | 6, performance cores | A recording imported into Review Studio once `scripts/setup-local-studio.py` has prepared the YOLOv8m model (`create_local_studio` in `backend/src/traffic_api/local_studio.py`) |

Both run on OpenVINO on the CPU. A Review Studio with the CUDA tracking runtime runs the same model and tracker on ONNX Runtime, which the benchmark does not reproduce.

The `recording` profile needs the YOLOv8m export. Download the checkpoint named in `models/model-manifest-yolov8m-1280.json` to the path given there, check its size and SHA-256 against that manifest, then export it with the command `scripts/setup-local-studio.py` uses and build with the digest the export reports:

```bash
vision-openvino/.venv/bin/python vision/export_accuracy_model.py --model yolov8m-1280 \
    --local-manifest models/weights/candidates/yolov8m-1280-local.json
vision-openvino/.venv/bin/python scripts/benchmark-build-dataset.py \
    --video data/media/youtube/MNn9qKG2UFI.mp4 --dataset data/benchmark/youtube-MNn9qKG2UFI-recording \
    --license CC-BY --attribution "Karol Majek" --stage-one recording \
    --recording-model-sha256 <onnx_export.sha256 in the local manifest>
```

The worker refuses recording weights that do not have the digest it expects, which is the published one unless `--recording-model-sha256` names another. A local export does not have the published digest, because the exporter removes the timestamp from it and the export is not bit-identical between hosts. Review Studio passes the digest from its own local manifest in the same way. Writing the local manifest to `.toolchain/yolov8m-1280-local.json` instead is what makes Review Studio use the model.

The `recording` profile is slow on a CPU: a five-minute 1080p clip took about two hours on an eight-core laptop processor, 1.2 frames per second. `--reuse-observations` needs the `--stage-one` the observations were made with.

A dataset holds the tracks of one profile. Build the other profile into a second directory; labels, predictions and scores do not carry over, because the tracks differ.

## Run classifiers

Detection models run on full frames and need the UVH-26 runtime (`scripts/setup-uvh26.py`); the two larger checkpoints also need `scripts/setup-benchmark-detectors.py`.

```bash
.toolchain/uvh26/.venv/bin/python scripts/benchmark-run-detector.py --dataset data/benchmark/youtube-MNn9qKG2UFI \
    --factory study_classification.uvh26_detector:create_detector --run-id uvh26-s --device cuda
```

| Run | Factory |
| --- | --- |
| `uvh26-s` (production) | `study_classification.uvh26_detector:create_detector` |
| `uvh26-x` | `classifier_benchmark.detector_adapters:create_uvh26_x` |
| `bmd45-x` | `classifier_benchmark.detector_adapters:create_bmd45_x` |

Crop classifiers read the saved crops and answer in capture classes. They need `scripts/setup-crop-classifiers.py`. The SigLIP 2 scorer and its prompt file are the product's own (`study_classification/zero_shot_scorer.py`), so a prompt change measured here is the change the `siglip2_zero_shot` recording policy would make.

```bash
.toolchain/crop-classifiers/.venv/bin/python scripts/benchmark-run-crop-classifier.py \
    --dataset data/benchmark/youtube-MNn9qKG2UFI --run-id siglip2-zero-shot --device cuda
.toolchain/crop-classifiers/.venv/bin/python scripts/benchmark-embed-crops.py \
    --dataset data/benchmark/youtube-MNn9qKG2UFI --device cuda
```

## Label

```bash
python3 scripts/benchmark-build-labelling-page.py --dataset data/benchmark/youtube-MNn9qKG2UFI --labeller owner
```

Open the page it prints in Chrome or Firefox. One key labels a track and moves on; the legend on the page lists every key. The page shows no model output. Progress is kept in the browser, so export the sheet when finished and save it as `labels/<labeller>.csv` in the dataset directory.

Label a track that shows no motor vehicle as "not a vehicle", and a truck whose axles cannot be counted as "axle count not visible". Do not guess.

## Score

```bash
PYTHONPATH=. backend/.venv/bin/python scripts/benchmark-score.py --dataset data/benchmark/youtube-MNn9qKG2UFI \
    --labels data/benchmark/youtube-MNn9qKG2UFI/labels/owner.csv \
    --run uvh26-s --class-map config/taxonomies/detector-class-maps/uvh26.json \
    --policy production --scheme alain-lvmvhv-mc-v1-draft
```

`--scheme` is `capture` or any reporting scheme in `config/taxonomies/vehicle-capture-classes-v1-draft.json`. Repeat `--run` to compare runs; `--class-map` and `--policy` are given once for all runs or once per run. Use `--class-map identity` for a run that already answers in capture classes. Without `--labels` the command reports only how each policy decides.

The `production` policy replays the product's default recording policy and needs a detector run with the product's label set. For any other run use `leader_with_production_thresholds` or one of the plurality policies.

## Train the linear probe

```bash
.toolchain/crop-classifiers/.venv/bin/python scripts/benchmark-train-linear-probe.py \
    --dataset data/benchmark/youtube-MNn9qKG2UFI --labels data/benchmark/youtube-MNn9qKG2UFI/labels/owner.csv
```

This cross-validates a logistic-regression head on the cached DINOv2 embeddings with the track as the group, and writes the out-of-fold answers as a predictions run that the scorer reads with `--class-map identity`. With a second dataset, `--leave-one-dataset-out` tests on a site the head never saw.

## Tests

```bash
cd backend && PYTHONPATH=.. uv run --frozen python -m unittest discover -s ../classifier_benchmark/tests -t ..
node --test classifier_benchmark/tests/labelling_page.test.js
PYTHONPATH=. .toolchain/crop-classifiers/.venv/bin/python -m unittest classifier_benchmark.tests.test_linear_probe
```

The linear-probe tests need scikit-learn and skip in the backend environment.
