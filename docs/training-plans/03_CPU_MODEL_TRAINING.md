# P3 — CPU-only LV/MV/HV/MC classifier training plan

Status updated 2026-11-08: CPU training, data gates, preprocessing, group-level
evaluation and export tooling are implemented in a separate locked environment.
See [CPU training operations](../CPU_TRAINING_TOOLS.md) and
[implementation evidence](../CPU_TRAINING_IMPLEMENTATION_2026_11_08.md).
Only generated synthetic fixtures have exercised training/export. No approved
real training corpus or accepted study classifier exists; no camera or live
model activation is part of P3. This document expands
P3 of [the master plan](../LV_MV_HV_MC_TRAINING_PLAN.md) and uses P1/P2 task IDs
from the dataset and annotation plans.

## Scope and invariant

Train and select a **separate four-class study classifier** for LV, MV, HV and
MC from reviewed vehicle-track crops. Preserve YOLOv8m's six generic observed
labels (`person`, `bicycle`, `car`, `motorcycle`, `bus`, `truck`) and the
session-scoped tracker IDs. The study output is an independent assessment; it
must never be fed into detector class filtering, association gates, track IDs,
or generic-label storage.

The deck supplies descriptive draft examples, not numerical physical
boundaries: LV passenger cars/sedans/SUVs/small pickups; MV vans/minibuses/small
delivery vehicles; HV trucks/trailers/tankers/large buses; MC motorbikes and
scooters. Owner-adjudicated taxonomy boundaries are prerequisites. Unresolved
examples remain review examples and are omitted from hard-label training.
People and bicycles remain detected/stored but are outside the study-class
head. A scooter detected as `bicycle` is a whole-pipeline MC coverage error to
measure, not an automatic bicycle-to-MC conversion.

## Tasks

| ID | Task | Depends on | Owner | Deliverable | Done when |
| --- | --- | --- | --- | --- | --- |
| P3-01 | Check exact candidate code, checkpoint and data rights; prepare a separate locked CPU training environment | P1-01, P1-02 | ML engineer + license reviewer | `vision-training/pyproject.toml`/lock, `models/classifiers/README.md`, per-candidate weight/license provenance | CPython 3.12-compatible environment pins are reviewed; CUDA is unavailable/disabled; no download occurs implicitly; every exact pretrained file has a hash, origin and usage decision. Unresolved weights are excluded and `weights=None` is available as the scratch baseline. |
| P3-02 | Freeze dataset version, groups and evaluation protocol before model selection | P1-03, P1-05, P2-05, P6-01 | Dataset engineer + evaluation owner | immutable train/validation/final-test split manifest and audit report | Every crop maps to reviewed source track/frame and physical-vehicle group; all related fragments stay in one split; ambiguous/unreviewed examples are excluded from supervised hard labels; locked final-test IDs are inaccessible to training/tuning. |
| P3-03 | Build a deterministic whole-vehicle track-crop training loader | P3-01, P3-02 | CV engineer | versioned crop index/loader config and preprocessing tests | Crops come from original source frames and adjudicated track boxes; clipping, padding, RGB conversion, aspect-preserving resize/padding and class order match exported inference; the whole vehicle is retained (no default center crop); repeated neighboring frames do not multiply a vehicle's training weight. |
| P3-04 | Run bounded CPU candidate pilots and learning curves | P3-03, P6-01 | ML engineer | candidate checkpoints, run manifests, per-track learning curves and CPU timing report | Compare MobileNetV3-Small and YOLOv8n-cls only when each exact checkpoint/license is cleared. Train one candidate at a time on CPU FP32 in the isolated environment. Include `weights=None` when pretrained terms are unresolved. Report per-class track metrics, coverage/abstention, class balance, seconds/step, epoch timing, peak RAM, thread policy and learning curves by distinct vehicle count. No accuracy or completion-time claim is inferred from architecture size. |
| P3-05 | Select on validation, calibrate rejection, and export a versioned FP32 artifact | P3-04, P6-01 | ML engineer + independent evaluator | approved ONNX checkpoint, model card, validation/calibration files, SHA-256 manifest | Candidate choice uses only validation. Calibration/rejection thresholds are fitted on validation only; final test remains sealed. ONNX/OpenVINO CPU outputs pass parity checks, exact `[LV,MV,HV,MC]` order, finite bounded probabilities and preprocessing tests. Release bundle records data, code, weights, taxonomy, preprocessing and calibration provenance. |

### Effort and machine time

Planning estimate for engineering effort, excluding P1/P2 annotation and
dataset collection: P3-01 0.5–1 engineer-day; P3-02 0.5–1; P3-03 2–3;
P3-04 1–2 days to implement/run the pilot harness; P3-05 1–2 for export,
calibration and review. These are scoping estimates, not schedule commitments.
Training wall time is unknown until the locked CPU pilot measures steps/epoch,
seconds/step, validation overhead and checkpoint time on the actual training
set. The detector's 208 ms median does not predict classifier training or
inference time.

## Data contract and preparation

Training input is a private, versioned dataset created by P1/P2, not the
production database or annotated preview JPEG. Each crop-index entry includes
at least `dataset_version`, `taxonomy_version`, source media SHA/permission
reference, `site_id`, `capture_session_id`, clip/frame identifiers,
`physical_vehicle_group_id`, generic `observed_label`, adjudicated
`study_class` (or null), `visual_subtype`, `human_label_status`,
`human_label_reason`, quality status, split and crop box. Use the P1/P2
`human_label_status` values (`draft|annotated|reviewed|adjudicated|unresolved|not_applicable`); only quality-passing, resolved rows with a non-null study class and status `reviewed` or `adjudicated` enter supervised training. Do not run plate/face/VIN extraction or OCR, and do not put identifiers in metadata/grouping. Follow the source-media permission and retention policy for visible pixels; do not infer identity across cameras. A physical
vehicle and any fragments from it must be grouped in one split.

Crop source: original BGR frame plus source box. Expand to a small configurable
margin, clip to frame bounds, convert explicitly to RGB, then resize with
aspect-preserving padding. Retain full vehicle extent, especially long trucks,
trailers and buses. Save deterministic preprocessing parameters with the
model. Train with bounded, label-preserving augmentation; do not transform
away the shape/structure cues needed by the reviewed taxonomy. Quality and
ambiguity reasons remain metadata, not extra LV/MV/HV/MC labels.

Candidate comparisons use the same frozen split, crop dimensions, optimizer
budget, early-stopping rule and evaluation code. Count independent tracks, not
frames, as sample units. Report a majority-class baseline and per-class
learning curves so class imbalance or scarce MV/HV/MC examples are visible.
If no candidate improves the baseline at useful coverage, stop and gather or
adjudicate data; do not promote a weak model to live inference.

## CPU environment and resource controls

Use a new environment separate from `vision-openvino/.venv` and the production
worker. Pin the requested compatible Python stack (Python 3.12,
`torch==2.7.1+cpu`, `torchvision==0.22.1`, and `ultralytics==8.3.159` where the
YOLO classifier candidate is used) in a generated lock before installation.
Use only CPU wheels; assert CPU device and FP32 at startup. Training is an
explicit offline command with local input paths; it may not fetch weights or
datasets at runtime. Do not install or modify the application/runtime
environments as part of P3.

Keep one training process at a time and cap data-loader workers, batch size and
CPU threads in the run manifest. Run a short measured pilot before selecting an
epoch budget. Estimate a run only from measured steps/epoch × measured
seconds/step × planned epochs plus validation/checkpoint time. CPU time is
unknown until the pilot; no fixed hours/days estimate or quality guarantee is
made. Do not train concurrently with live traffic capture or classifier
acceptance measurements.

## Candidate and weight decision

Compare a compact MobileNetV3-Small four-way head with YOLOv8n-cls only after
resolving each exact model/code/weight/data license. An open-source model
implementation does not itself clear its checkpoint's training data rights.
MobileNetV3-Small is an architecture candidate only; the official
[TorchVision model page](https://docs.pytorch.org/vision/0.22/models/generated/torchvision.models.mobilenet_v3_small.html)
does not by itself clear a specific weight file for this project's use.
TorchVision specifically warns that pretrained weights may have separate terms
derived from training datasets; ImageNet access terms are restricted to
non-commercial research/education. This does **not** establish that every
MobileNetV3 checkpoint is restricted: verify its exact provenance and grant.
Do not automatically download an unresolved checkpoint. If rights are unclear,
run the `weights=None` scratch baseline on authorized data and record the
additional data/training need; scratch training may be slower and may not reach
acceptable quality.

Useful primary references: [TorchVision pretrained-weight guidance](https://docs.pytorch.org/vision/stable/models.html),
[ImageNet access terms](https://www.image-net.org/download-images.php),
[YOLOv8 tasks](https://docs.ultralytics.com/models/yolov8),
[Ultralytics training mode](https://docs.ultralytics.com/modes/train), and
[OpenVINO integration](https://docs.ultralytics.com/integrations/openvino).
The master plan records the project's AGPL strategy; preserve the existing
notices and have the reviewer clear the actual candidate artifact rather than
assuming all weights share one license.

## Export artifacts and acceptance checks

Private training artifacts stay under ignored `data/training/<dataset_version>/`.
Reviewed source exports remain separate from production DB. Release candidates
are stored under `models/classifiers/<model_version>/`, containing at least:

- `model.onnx` and SHA-256;
- `model-card.json`: architecture, class order, input dimensions, training
  dataset/split hashes, code/environment lock, exact weight provenance/license;
- `preprocessing.json`: crop margin, clipping, color order, resize/pad and
  normalization;
- `calibration.json`: method, validation IDs/hash, thresholds and abstention
  policy;
- `metrics.json`: per-track confusion matrix, per-class precision/recall/F1,
  coverage-versus-error and confidence intervals by site/session/quality.

P2's `exports/track_crops.jsonl` remains a metadata index. P3's loader reads
authorized frames inside the private dataset root and applies the same crop
recipe on demand. Any optional decoded-crop cache is private, size-bounded,
excluded from Git, named by dataset/preprocessing hash and governed by the
dataset retention policy; the default is not to create a second untracked copy
of the images.

Required checks before P3-05 is complete:

1. Split audit proves no physical-vehicle/group leakage and no final-test tuning.
2. Deterministic crop tests cover border clipping, narrow/tall/wide vehicles,
   padding, RGB channel order, degenerate boxes, and no crop outside its source.
3. Train/eval and export smoke tests run CPU-only, use fixed seeds, write
   versioned outputs, and fail rather than silently fetch missing files.
4. PyTorch/ONNX/OpenVINO parity tests run the locked regression crops and check
   shape, class order, finite normalized probabilities and top-class agreement;
   any numeric tolerance is frozen in the test before model promotion.
5. Evaluation uses distinct tracks as independent units and reports abstained
   tracks; no frame-level accuracy is presented as track-level quality.
6. The final test is opened once for release evaluation after the candidate,
   thresholds and metrics are frozen. If its results drive a model or threshold
   change, those inspected examples become regression/development data; a new,
   untouched holdout is required for the next unseen-test claim. Do not retune
   against and relabel the same test as independent evidence.

The deck sets no numerical accuracy target. The owner must freeze per-class
precision/recall, minimum useful coverage, rejection quality and applicable
site/lighting populations in P6-01 before selecting a candidate. A model with
high accuracy only on easy accepted crops is not sufficient if its abstention
rate hides most traffic.

## Rollback and operational boundary

P3 produces artifacts only; it does not replace the active detector, create a
database migration, start a camera, record video, or modify `.env`. Keep the
active YOLOv8m FP32 ONNX detector and motion tracker as the baseline. Reject or
quarantine a candidate if provenance, export parity, calibration, final test or
generic six-class regression fails. Preserve and mark a failed candidate
quarantined/unselected for audit; do not delete source artifacts or overwrite a
known-good model. A
classifier model alone cannot fix detector misses or justify traffic-volume
counts.
