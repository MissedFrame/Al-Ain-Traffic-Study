# LV/MV/HV/MC training and integration plan

Date: 2026-11-07. Status: proposed implementation plan; no training, recording,
camera activation, application changes or database migrations performed.

The [six execution plans and task backlog](training-plans/README.md) expand
this strategy into dependencies, deliverables, responsible roles and completion
checks for each point.

## Recommendation and agreed scope

Add a small vehicle-image classifier to the existing live detection/tracking
pipeline first. Train it to predict LV/MV/HV/MC from several clear views of a
tracked vehicle. Keep the current six generic labels and track IDs separate.
Evaluate detector fine-tuning later if missed vehicles or inadequate boxes are
the limiting error. A classifier cannot recover an undetected road user.

All three specialist reviewers supported this sequence after comparing direct
detector training, a separate classifier and a custom multitask detector.
The classifier approach needs less initial annotation and integration work and
can run a few times per track instead of once per vehicle on every frame.
Its additional CPU cost still needs measurement.

The user confirmed that slide 7 is the draft taxonomy and unclear cases should
be flagged. The CPU-only constraint applies to training and deployment. Use
local open-source tools and no paid annotation, training or hosting service.
Camera capture and routine recording remain off until explicitly requested.

## 1. What the presentation requires

Source: `Traffic_data_collection_study_al_ain.pptx`, slides 3, 7 and 12, at the
original WhatsApp transfer path supplied in the chat.

| Study class | Examples in slide 7 |
| --- | --- |
| LV | Passenger cars, sedans, SUVs, small pickups |
| MV | Vans, minibuses, small delivery vehicles |
| HV | Trucks, trailers, tankers, large buses |
| MC | Motorbikes, scooters |

The deck specifies no numerical weight, axle, length or seat-count boundaries,
and no numerical classification-accuracy target. Its illustrated counts are
examples, not training data. Its seven-day schedule concerns a survey location,
not development of a trained model.

Create a versioned illustrated annotation guide using authorized real images.
Document boundary cases: large pickups, passenger/cargo vans, minibuses versus
large buses, small delivery/box trucks versus heavy trucks, and articulated
combinations. Do not infer study class from pixel box size, image position,
vehicle color, a generic COCO label or an assumed physical weight.

An attached tractor/trailer should represent one vehicle passage in the draft
counting convention. Resolve detached trailers and unusual vehicles explicitly.
Keep people and bicycles detectable and saved under the existing user scope;
their study class is not applicable. The deck excludes pedestrian/cyclist
analysis from its study outputs. Do not include them in LV/MV/HV/MC totals.

Keep uncertainty as an outcome rather than inventing a fifth vehicle type:

- `pending`: insufficient evidence has arrived yet.
- `classified`: accepted LV/MV/HV/MC prediction.
- `unknown`: visibility, crop quality or model evidence is insufficient.
- `review_required`: taxonomy boundary, unfamiliar vehicle or conflicting views.
- `not_applicable`: person/bicycle under the present study taxonomy.

Ambiguous examples stay in the review dataset and are excluded from hard class
training labels until adjudicated. A four-way softmax does not automatically
recognize unknown vehicles; confidence rejection needs its own validation.

## 2. Architecture choice

| Approach | Benefit | Cost/risk | Decision |
| --- | --- | --- | --- |
| Existing detector + small crop classifier | Preserves current detector and tracking interfaces; can reuse several views; fewer training labels initially | Adds CPU work; inherits missed detections; needs bounded asynchronous results | First prototype |
| Fine-tuned YOLOv8m detector | Can improve vehicle detection/localization and emit custom classes in one pass | Requires complete box labels and six-class regression testing; changed labels affect current class-gated matching and database contracts | Second experiment if detection recall is inadequate |
| Multitask detector with generic and study heads | Can share features and preserve both taxonomies explicitly | Custom architecture/loss/export/runtime and more maintenance | Defer until simpler options are insufficient |

The existing tracker matches by generic class. Feeding a changing LV/MV/HV
prediction into that gate could create new IDs. A study-class change must not
split, merge or rename a track. This feature does not fix existing fragmentation
or establish that one saved segment always equals one physical vehicle.

Proposed runtime flow:

```text
USB/RTSP frame -> current YOLOv8m -> current motion tracker -> annotated preview
                                      |
                               confirmed vehicle
                                      |
                         bounded quality-selected crop jobs
                                      |
                        small ONNX/OpenVINO CPU classifier
                                      |
                       track evidence + calibrated rejection
                                      |
                      separate LV/MV/HV/MC assessment -> DB/UI
```

Take crops from the original BGR frame, not the JPEG preview or an image with
boxes/text. Retain full vehicle extent and a small validated context margin.
Use an explicit RGB conversion and aspect-preserving resize/padding. Default
center-crop transforms can cut off long buses/trailers, so training and exported
inference must use the same tested preprocessing.

Start with a four-way study-class head and store optional visual subtype
annotations separately: sedan, SUV, pickup, van, minibus, delivery vehicle,
truck, trailer, tanker, bus, motorcycle or scooter. Training fine-grained
subtypes first could make later remapping easier but needs more balanced data
and adds another error path. Revisit it if future authority rules require it.

## 3. Open-source software and model candidates

| Component | Proposed choice | Reason |
| --- | --- | --- |
| Annotation | Self-hosted CVAT Community | Video tracks, boxes and attributes; reviewed native exports preserve identity and attributes |
| Annotation deployment | Docker Engine in Linux/WSL2; test Podman compatibility if preferred | Avoid assuming a Docker Desktop subscription; isolate annotation storage from the traffic application database |
| Training | Separate CPU-only Python environment with PyTorch/Torchvision | Full preprocessing/loss control; small classifier experiments without changing the working inference environment |
| First classifier candidates | MobileNetV3-Small and an official YOLOv8n-cls checkpoint | Compare a compact general classifier with a classifier in the existing Ultralytics ecosystem |
| Evaluation | Python, NumPy/SciPy, scikit-learn, JSON/CSV reports | Per-class metrics, calibration and split audits without a hosted service |
| Export/deployment | FP32 ONNX, OpenVINO explicitly on CPU | Fits the current runtime approach; separate classifier adapter rather than the YOLO detection adapter |
| Metadata/API/UI | Existing PostgreSQL, SQLite outbox, FastAPI and React/Vite | Extend current storage and review screens; no framework replacement |
| Experiment versions | Git configs plus local data/model manifests, hashes and checkpoints | Reproducible runs without adding a mandatory experiment-tracking server |

Torchvision 0.22 documents MobileNetV3-Small at about 2.54 million parameters.
This is a candidate size, not a measured vehicle accuracy or latency result.
[MobileNetV3-Small documentation](https://docs.pytorch.org/vision/0.22/models/generated/torchvision.models.mobilenet_v3_small.html)

CVAT Community supports local annotation and its native format includes tracks
and attributes. Use its supported free/manual review workflow; verify any
edition-dependent QA features before depending on them.
[CVAT overview](https://docs.cvat.ai/docs/getting_started/overview/),
[CVAT video format](https://docs.cvat.ai/docs/dataset_management/formats/format-cvat/)

Code, weights and training-image permissions require separate provenance.
Verify the exact candidate checkpoint's terms before using pretrained weights.
Torchvision cautions that pretrained weights can have training-data-derived
terms; this does not establish that every ImageNet-trained checkpoint is
noncommercial. Ultralytics describes its official models under an AGPL route,
which requires satisfying the corresponding open-source obligations. Keep the
project's existing AGPL strategy; no paid enterprise license is in this plan.
If a new checkpoint cannot be cleared, a MobileNet `weights=None` experiment on
authorized data is available, but may require substantially more data and CPU
training and is not guaranteed to meet the quality target.
[Torchvision model guidance](https://docs.pytorch.org/vision/stable/models.html),
[Ultralytics licensing](https://www.ultralytics.com/license)

## 4. Data we need

The 102 historical rows from current tests are people tracks with metadata.
The application does not currently save training images/video. A classifier
cannot be trained from those rows alone. Establish a separate authorized media
collection, retention and annotation workflow before generating training crops.
Do not silently turn on routine recording or the USB camera.

Prioritize Al Ain footage from the intended camera heights, lenses, angles,
resolutions and vehicle mix, with permission for model training and evaluation.
Cover daylight/night, glare/headlights, queues, free flow, occlusion, distance,
turning views and relevant weather. Deliberately collect rare MV/HV forms.
The existing ceiling/person USB examples and the two public test clips cannot
establish local study-class performance. Keep the public clips as regressions;
do not infer training permission from a YouTube link or mix them into a claimed
independent test set.

Annotate complete sampled scenes, including vehicles the current detector
misses. Detector-generated proposals accelerate labeling but are not ground
truth. For every annotated vehicle passage retain:

- Source/permission ID, site/camera/session, clip time and physical passage ID.
- Human-reviewed boxes and track identity; class, optional visual subtype.
- Visibility/occlusion, truncation, view, lighting and ambiguity/review reason.
- Annotator/reviewer, taxonomy version, annotation version and source hashes.

Train on a few diverse nonadjacent crops per vehicle. Also include realistic
detector crop errors in training/evaluation. Hundreds of adjacent frames of
one vehicle are correlated samples, not hundreds of independent vehicles.
Use double labeling/adjudication for boundary cases and a stratified QA sample.
If humans cannot consistently distinguish a boundary from the available views,
revise the rule or retain review rather than asking the model to guess it.

Planning quantities, subject to learning curves and available class diversity:

| Stage | Distinct vehicle passages | Purpose |
| --- | --- | --- |
| Taxonomy/feasibility pilot | 100–200 per class, roughly 400–800 total | Discover ambiguous rules and pipeline problems; not production qualification |
| Initial training target | About 1,000 per class | Start a meaningful learning curve; expand especially hard/rare subtypes |
| Separate validation target | About 150–250 per class | Model selection, rejection/calibration and evidence-policy tuning |
| Locked final test target | About 300–500 per class where feasible | Track-level estimates with uncertainty and scene breakdowns |

These are budget ranges, not established minimums or accuracy guarantees.
Scratch training or extensive domain variation may require considerably more.
Even 500 examples/class do not guarantee adequate samples in every night/site
subgroup. Avoid claiming reliability for unobserved or tiny subgroups.

Split entire tracks and known repeated physical vehicles together. Prefer whole
held-out sites/cameras, plus later-date/session tests. With enough sites, a
3-training/1-validation/1-test-site design is a useful starting example, not a
rule. With one site, separate sessions/dates and report site-specific results.
Audit duplicate images and nearby clips, freeze the final holdout before model
selection, and never use final-test errors to tune a release and still call it
an untouched test. Cross-camera repeat vehicles need manual grouping where
known; current track IDs do not identify the same physical vehicle across cameras.

## 5. CPU training procedure

1. Create an isolated `training-cpu` environment. Begin from the known runtime
   compatibility set (PyTorch 2.7.1+cpu, Torchvision 0.22.1, Ultralytics 8.3.159
   where used), then lock any additional dependencies. Current live environments
   remain unchanged. Enforce CPU, FP32 and no CUDA/GPU auto-selection.
2. Verify the data/weight manifests and create a dummy/majority baseline to
   expose imbalance. Benchmark small classifier candidates on the same split.
3. For a verified pretrained classifier, freeze the feature extractor and train
   the new four-way head first. Cached frozen features can accelerate this CPU
   baseline; use fixed or explicitly cached training transforms, with no split
   leakage. Then compare partial fine-tuning at a smaller learning rate.
4. For a detector experiment, use the trainable source `yolov8m.pt`, which is
   already retained locally, rather than the deployed ONNX export. Complete
   boxes for all retained target classes are necessary. Define subtype-to-generic
   translation and test all six current labels before runtime integration.
5. Start classifier experiments around 224-pixel input with whole-crop padding;
   compare larger input only if held-out detail errors justify the CPU cost.
   Apply plausible brightness, blur, scale and occlusion augmentation. Avoid
   aggressive transformations that erase the cues separating van/minibus/truck.
6. Use class balancing/weighted loss deliberately, early stopping on validation
   macro-F1/rare-class quality, saved best/last checkpoints and fixed seeds.
   Tune rejection thresholds and track aggregation on validation data only.
7. Run a short timed training pilot before estimating duration. Estimate full
   cost from steps/epoch, measured seconds/step, epochs and validation overhead.
   Full YOLOv8m fine-tuning on CPU may be expensive; no hours/days promise is
   supported by current measurements. Schedule training separately from live
   inference and heavy annotation workloads on this PC.

PyTorch documents both frozen-feature training and fine-tuning. Ultralytics
supports explicit CPU training, while the installed source requires a trainable
PyTorch model for training rather than an exported inference artifact. Current
web examples use newer YOLO families, so implementation must use the pinned
YOLOv8-compatible version rather than copy a newer model upgrade.
[PyTorch transfer learning](https://docs.pytorch.org/tutorials/beginner/transfer_learning_tutorial.html),
[Ultralytics training](https://docs.ultralytics.com/modes/train/)

## 6. Live integration and persistence

Proposed modules include a separate classifier runtime/preprocessor, crop
quality selector, bounded classifier scheduler and track evidence aggregator.
The current OpenVINO adapter is a YOLO detection adapter with 640/1280 shape
checks, not a generic image-classifier loader. A classifier needs its own
validated input/output contract, class ordering and metadata.

The initial eligibility policy is confirmed generic `car`, `bus`, `truck` and
`motorcycle` tracks. People/bicycles normally bypass the study classifier.
This inherits detector label errors: a scooter labelled `bicycle` can be missed
by that policy. Count such cases as MC coverage/recall errors in whole-pipeline
evaluation, not as harmless not-applicable exclusions. If this is material,
add a validated bicycle-candidate triage/review path with genuine bicycle
negatives and rejection testing; never automatically map bicycles to MC.

Start classifying at confirmed tracks. Aim for roughly 3–5 separated good views
per track as a validation-tuned initial policy. Permit earlier acceptance only
if validation supports it. Refresh when a materially better view arrives rather
than on every frame. Long-dwell tracks must not monopolize the classifier.

Bound both the job count and crop bytes in RAM; coalesce jobs for a track to
retain useful newer evidence. Key each result by session, track, source-frame,
classifier and taxonomy version. Reject results for mismatched identities or
model versions. Classification can remain pending/unknown under load; detection,
tracking and their durable observations must continue. Set a visible timeout
and backlog metric rather than allow unbounded delayed classification.

Benchmark a low-thread classifier CPU budget separately from the detector's
six performance-core threads. An efficiency-core scheduling experiment is an
option if supported, but it is not a measured solution to contention. Measure
combined throughput and capture sampling, not just isolated crop latency.
The existing detector is about 208 ms median on the last saved-image comparison;
this plan does not establish 30 analyzed FPS.

Aggregate calibrated evidence over clear views, accounting for their correlation.
Do not treat softmax confidence as measured accuracy or multiply adjacent-frame
probabilities as independent evidence. Require class margin/consistency and
adequate crop quality. Keep unfamiliar/ambiguous cases reviewable. A single
generic label such as `truck` must not force HV, and `bus` must not force HV
when minibuses belong to MV.

Extend the validated worker/API metadata contract, durable outbox and migrations
to support a separate study assessment. Suggested structures:

- Versioned taxonomy definition and classifier ModelVersion, with weights hash,
  dataset/split manifest, preprocessing and calibration configuration.
- TrackStudyAssessment keyed to the existing track identity, storing nullable
  LV/MV/HV/MC class, status/reason, probability vector, evidence count, version,
  timing and source frame references. Bound optional evidence metadata.
- Separate human annotation/review records and immutable assessment revisions.
  Preserve model predictions when a reviewer corrects a class.

Keep `observed_label` and current generic `vehicle_class_code` intact; use a
separate study-class field/relation. The initial schema has LV/MV/HV codes and
a generic MOTORCYCLE code, but not a validated study-class workflow. No MC code
exists today. Define MC in the new versioned study taxonomy; preserve the legacy
`vehicle_classes` codes and foreign keys rather than rename/reuse MOTORCYCLE as
the new study code.
Older tracks remain unclassified unless a separately authorized reprocessing
run can supply valid evidence. Do not relabel historical person tracks.

Classification may finish after a track closes. Define an idempotent assessment
event that can attach to that same closed track without reopening it. Reject
stale cross-session jobs, and finalize/cancel outstanding jobs predictably on
Stop/failure. Test replay, crash recovery, delayed results and duplicate delivery.
If an assessment changes a count, retain revisions and regenerate the draft
report explicitly rather than silently modifying a submitted report.

The dashboard should show generic label, study class and status separately,
including pending/unknown/review totals and classifier health. No image/video
blobs belong in PostgreSQL; evidence files in a deliberately enabled training
dataset have their own local storage and retention policy.

## 7. Evaluation and release gates

The PowerPoint supplies no numerical accuracy threshold. Before model selection,
record agreed targets and test populations. Suggested development starting
points are macro-F1 at least 0.90, precision at least 0.95 for automatically
accepted predictions and explicit per-class recall targets, accompanied by a
minimum automation coverage target established from the pilot. These numbers
are proposals, not authority requirements or predicted model performance.

Measure all of the following:

1. **Human labels:** ambiguity rate, reviewer disagreement and resolved rules.
2. **Classifier:** track-level confusion matrix, per-class precision/recall/F1,
   calibration and coverage versus error, by site, lighting, distance and subtype.
   Report unknown/review cases in the denominator and confidence intervals.
   Do not claim success by classifying only a small easy subset.
3. **Whole pipeline:** missed vehicles, boxes, false tracks, ID switches,
   fragmentation, false joins, classification latency and classifications
   available before a vehicle leaves or crosses its counting line.
4. **Preservation:** regression on all six generic labels and representative
   scenes, including people/bicycles. Unchanged detector weights do not prove
   unchanged live recall if classifier CPU load reduces analyzed frame sampling.
5. **Counting:** human versus system passages by direction and LV/MV/HV/MC at
   15-minute, hourly and daily scales. Report absolute error, signed bias,
   rare-class undercounts and unresolved share; handle zero-volume intervals
   without dividing by zero. Counting-line/movement logic still needs its own
   implementation and validation; classifying track rows is not traffic volume.
6. **Deployment:** PyTorch-to-ONNX/OpenVINO prediction parity, RGB/padding/box
   coordinate correctness, class order, CPU FP32, p50/p95 latency, RAM and
   backlog at realistic densities; failures must preserve current capture/Stop
   and metadata durability. Validate sustained operation through the intended
   72-hour survey workflow before claiming project readiness.

Compute uncertainty over independent tracks/sessions/sites, rather than treating
adjacent video frames as independent observations. Reserve a locked final
site/date test and a regression set for rare and ambiguous classes.

## 8. Sequence and deliverables

| Milestone | Concrete deliverable | Exit gate |
| --- | --- | --- |
| A. Taxonomy/tooling | Draft-v1 guide, uncertainty rules, CVAT template, dataset manifest and split auditor | User's slide-7 policy represented consistently; no invented thresholds |
| B. Pilot dataset | Reviewed 400–800 distinct vehicle examples, independent validation subset | Useful views and sufficient class agreement; rights/provenance recorded |
| C. CPU classifier proof | Candidate checkpoints, learning curves, timing, rejection/evidence policy and model card | Quality/coverage and added CPU cost justify integration |
| D. Broader training/test | Site/session-separated dataset, locked test report | Agreed per-class, coverage, scene and uncertainty goals |
| E. Integration | Separate assessment schema, idempotent outbox events, API/UI and feature flag | Replay/Stop/failure and generic-class regressions pass |
| F. Shadow validation | Live predictions beside existing pipeline, manual reference counts | Sustained CPU/data integrity and study-count accuracy demonstrated |

The first implementation batch should be milestone A plus offline dataset
preparation tools, not replacing the live detector. Resolve the current
MediaMTX Windows Application Control startup block before live USB collection
or acceptance; offline project-authorized footage can support earlier stages.

Do not present this feature alone as full project completion. Turning movements,
calibrated speed, recording/evidence, report generation and study-wide acceptance
remain separate requirements.
