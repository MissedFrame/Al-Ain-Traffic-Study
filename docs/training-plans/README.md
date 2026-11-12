# Vehicle study classification execution plans

Date: 2026-11-07. These six work packages turn the
[training strategy](../LV_MV_HV_MC_TRAINING_PLAN.md) into an implementation
backlog. They cover taxonomy/data, annotation, CPU training, live classification,
database/API/dashboard changes and validation. Start with a reviewed pilot,
then integrate the winning classifier beside the existing detector/tracker.

## Six work packages

| Point | Plan | Main deliverables | Responsible role |
| --- | --- | --- | --- |
| 1 | [Dataset and taxonomy](01_DATASET_AND_TAXONOMY.md) | Slide-7 label guide, source records, grouped manifests, representative pilot media | Study lead and data engineer |
| 2 | [Annotation and QA](02_ANNOTATION_AND_QA.md) | Local CVAT template, reviewed vehicle tracks, adjudication and validated crop export | Annotation lead and independent reviewer |
| 3 | [CPU model training](03_CPU_MODEL_TRAINING.md) | Controlled candidate comparison, timed CPU pilot, calibrated classifier and export bundle | ML engineer |
| 4 | [Live classification integration](04_LIVE_CLASSIFICATION_INTEGRATION.md) | Bounded scheduler, CPU classifier adapter, stable track assessments and failure handling | Vision engineer |
| 5 | [Database API and dashboard](05_DATABASE_API_AND_DASHBOARD.md) | Separate study schema, replay-safe assessment events, review API and UI | Backend and frontend engineers |
| 6 | [Validation and release](06_VALIDATION_AND_RELEASE.md) | Predefined metrics, independent test reports, shadow run and reversible activation | QA lead and study lead |

[Task backlog](TASK_BACKLOG.csv) contains the stable task IDs, dependencies,
deliverables and completion checks for 37 implementation tasks and five named
external prerequisites. All implementation tasks start as planned;
writing a plan does not mark a software capability complete.

## Agreed requirements and limits

The user chose slide 7 as the draft taxonomy and asked that unclear cases be
flagged. LV covers passenger cars/sedans/SUVs/small pickups; MV covers
vans/minibuses/small delivery vehicles; HV covers trucks/trailers/tankers/large
buses; MC covers motorbikes/scooters. The presentation provides examples rather
than weight, axle, length or seat-count thresholds. Do not invent such thresholds.

Training and inference stay CPU-only. Keep FP32 for the first deployment.
Use open-source local tools without a required paid subscription or one-time
license. Record code, checkpoint and dataset provenance separately. Current
working environments and weights remain the baseline until a candidate passes
the release gate.

Keep people, bicycles, cars, motorcycles, buses and trucks as generic detector
labels. Store study classification separately; it must not change tracker
matching gates, create new identities, overwrite historical classes or imply
that saved track segments are traffic volumes. MC belongs to the new study
taxonomy; the legacy MOTORCYCLE code remains intact.

This planning step does not activate the camera, enable recording, install
packages, run training, migrate databases or change the application. Training
media collection is a separate deliberate action. The prior 102 people-track
rows have metadata but no usable vehicle training imagery.

## Project requirement traceability

Source: the original `Traffic_data_collection_study_al_ain.pptx` supplied in
the chat. The requirements below distinguish classification work from broader
study dependencies. References to slide numbers describe the presentation;
they do not establish independent regulatory approval.

| Requirement | Source | How this program addresses it | Remaining study dependency |
| --- | --- | --- | --- |
| LV/MV/HV/MC summaries | Slides 3, 7, 12 | Four study classes, versioned labels, per-class evaluation and reviewed assessments | Representative vehicle footage and a qualifying model |
| Clear treatment of borderline vehicles | User decision on slide 7 | Unknown/review outcomes, illustrated examples and adjudication | Add clarified rules as a new taxonomy version when needed |
| Retain six generic road-user classes | Existing user requirement | Preserve detector labels, track fields and regression coverage | Detector misses and class mistakes remain measurable errors |
| Live video analysis | Existing user requirement; slide 13 mentions real-time monitoring | Bounded asynchronous CPU classification alongside the live tracker | Media relay startup and sustained camera acceptance |
| 15-minute hourly and daily vehicle volumes | Slides 3, 6, 12 | Study labels can qualify future passage events; evaluate count errors against humans | Counting-line/passages, duplicate handling and interval aggregation |
| Left through right turning movements | Slides 3, 8, 12 | Preserve identity and event-time classification for later movement counts | Movement zones, passage/event ingestion and movement validation |
| Average and 85th percentile speed | Slides 3, 10, 12 | Keep classification metadata compatible with later movement records | Camera calibration and validated speed estimation |
| At least 72 hours continuous recording per location | Slides 2, 4, 5 | Plan long-run inference/persistence acceptance and separate evidence storage | Recording, retention, disk capacity and recovery; recording is currently disabled |
| Representative weekday/weekend coverage | Slides 2, 4, 11 | Dataset/test strata and later survey validation cover intended demand periods | Actual survey dates, site access and local operating conditions |
| Auditable quality checks | Slides 2, 5, 12 | Human ground truth, immutable versions, error breakdowns and prediction/review provenance | Full study evidence and final-report QA |
| Editable Excel/CSV and final PDF report | Slide 12 | Define versioned class outputs usable by exporters | Report/export generation and authority submission review |
| Scope exclusions | Slide 12 | No number-plate/personal identification, parking or passenger/ridership analysis | People/bicycle detections remain separate from study vehicle totals |

A classification release can pass its own gate before the complete study
system is ready. Do not mark the volume, movement, speed, recording or reporting
requirements complete merely because LV/MV/HV/MC labels appear in the UI.

## Efficient execution order

1. Freeze the draft taxonomy, data contracts and evaluation protocol first.
   Create boundary examples with unresolved cases flagged. Define physical
   vehicle passage groups, split policy and uncertainty outcomes before labeling
   large volumes or selecting a model.
2. Prepare the local annotation workflow and a small pilot. Measure actual label
   and review time on a representative batch before budgeting the full dataset.
3. In parallel, develop the classifier result contract, persistence/UI skeleton
   and failure tests using explicit synthetic metadata. This work needs the
   contracts, not a trained classifier or a running camera.
4. Train a bounded CPU pilot after reviewed data and selection metrics exist.
   Compare compact classifier candidates on identical splits. Expand data in
   response to measured errors rather than launch an unrestricted model search.
5. Integrate the chosen versioned classifier package, then run offline parity,
   replay and resource tests. Preserve the known detector-only behavior behind
   a feature flag throughout integration.
6. Run live shadow validation once the media relay can run and capture is
   deliberately started. Activate study labels for accepted use only after the
   applicable quality, coverage, durability and CPU gates pass.

```mermaid
flowchart TD
  A[Taxonomy source records and split contracts] --> B[Reviewed pilot annotations]
  A --> C[Result schema persistence and UI mocks]
  A --> D[Evaluation protocol before model selection]
  B --> E[Timed CPU training and candidate comparison]
  D --> E
  E --> F[Classifier bundle and integrated offline validation]
  C --> F
  F --> G[Live shadow evaluation]
  H[Media relay available and capture explicitly started] --> G
  G --> I[Accept classifier release or keep baseline]
```

Role names describe responsibility; they do not imply that additional staff
have been assigned. If one person fills several roles, preserve independent
annotation review where possible and avoid overlapping CPU-heavy work.

Reuse one canonical manifest/split validator across data preparation, training
and QA. Share the preprocessing specification and golden crop fixtures across
training, export and live inference rather than maintain independent transforms
that can drift. Record source-file/tree hashes when a Git commit is unavailable;
the current repository has no initial commit, so do not invent a commit ID.

## Pilot gates and data budgets

Pilot size is approximately 100–200 distinct vehicle passages per class
(400–800 total), with a separate group-held-out validation subset. It tests
rules, data quality and feasibility; it is not a production qualification set.
Count physical vehicles, not adjacent frames or fragmented predicted IDs.

The initial broader budget is about 1,000 training passages per class, another
150–250 validation passages per class and 300–500 final-test passages per class
where feasible. These planning ranges need adjustment after learning curves,
rare-subtype coverage and annotation timing. A frame count alone does not show
independent sample size. Preserve a locked final site/date test for release.

Freeze numerical acceptance targets in P6-01 before selecting a model. The
presentation does not state them. The strategy's macro-F1 0.90 and accepted-
prediction precision 0.95 are proposed development goals; coverage, per-class
recall, uncertainty and scene performance must be reported alongside them.
A model that declines almost all difficult vehicles cannot pass by presenting
high precision on a tiny accepted subset.

Use measured costs to schedule the work:

- Annotation hours = vehicle passages × measured labeling minutes / 60, plus
  review and adjudication measured separately on the pilot.
- Training time = measured steps per epoch × seconds per step × epochs, plus
  feature preparation, validation and checkpoint/export work.
- Live classifier demand depends on new/uncertain tracks and selected evidence
  views. It should not scale as every visible object on every decoded frame.

The presentation's seven-day survey-location schedule is not a development
estimate. Data availability and labeling capacity determine the critical path.

## Shared contracts

Before separate components are implemented, agree on the contracts referenced
in the six work packages:

| Contract | Required content | Why it matters |
| --- | --- | --- |
| Taxonomy | Version, LV/MV/HV/MC definitions, uncertainty outcomes and boundary examples | Prevent inconsistent training/review labels |
| Dataset | Source/permission, asset hash, camera/session, physical passage group, annotation version and frozen split | Prevent leakage and untraceable examples |
| Classifier package | Weight hash, class ordering, input shape, RGB/normalization/padding, calibration and taxonomy versions | Prevent wrong labels or preprocessing at deployment |
| Runtime result | Session/track/source-frame identity, worker generation, observation time, package version, evidence and bounded probabilities/status | Reject stale/mismatched asynchronous results |
| Persistence | Durable event identity, prerequisite track linkage, immutable prediction/review revisions and delayed close behavior | Prevent duplicate/lost or misattached assessments |
| Reporting | Passage event time, movement and study/taxonomy versions, unresolved share and aggregation revision | Keep late classification attached to the correct original time bucket |

Store event timestamps in UTC and apply the registered site's time zone for
study intervals, ordinarily Asia/Dubai for this project. Classification
completion time must not replace a vehicle's crossing time. Generic-label
preservation and true MC passages misdetected as bicycles belong in whole-
pipeline evaluation, even when classifier eligibility excludes bicycle labels.

The proposed runtime `study_class` is nullable and limited to LV/MV/HV/MC.
`assessment_status` is separately one of pending, classified, unknown,
review_required, not_applicable or error. Classifier technical failures expose
error/reason and health rather than inventing a vehicle class. Human ground
truth uses `human_label_status` (draft, annotated, reviewed, adjudicated,
unresolved or not_applicable), with ambiguity reasons recorded separately.
Only resolved, quality-eligible reviewed/adjudicated class labels enter the
supervised four-class loss.

Future training tooling lives in `vision-training/`; new classifier bundles
live in `models/classifiers/<model_version>/`. Pin dependencies separately and
add appropriate ignore rules for private data, caches and large model binaries
before creating them. Commands in the point plans describe future interfaces;
they are not installed commands or checks executed during this planning step.
Use the project's pinned Python launcher when implementing those tools, and
respect the existing Windows application-control constraints.

## Inputs and blockers

| Item | Effect | Work that can proceed |
| --- | --- | --- |
| Authorized representative vehicle video and reviewer availability | Required for real labeling and model quality evidence | Taxonomy templates, manifests, mock contracts and test-harness design |
| Exact checkpoint provenance and terms | Required before using that pretrained artifact | Candidate architecture and training pipeline; compare an explicitly untrained alternative if needed |
| Current MediaMTX Windows Application Control startup rejection | Blocks live USB collection and real HLS/CPU acceptance | Offline authorized video, synthetic integration and isolated persistence tests |
| Missing movement counting/calibration/recording/reporting features | Blocks complete study acceptance | Classifier-specific implementation and evaluation |

Resolve the relay through an allowed installation/execution route; do not make
changing Windows security policy part of this classification program. No paid
cloud or proprietary GPU runtime is required by these plans.

Training assets need explicit local retention and Git-ignore rules before
ingestion. The current repository does not already ignore a proposed
`data/training/` directory. Keep media private, store file references and bounded
metadata in PostgreSQL, and avoid persisting crop/image blobs in track rows.

The backlog names broader prerequisites explicitly:

| External gate | Required evidence |
| --- | --- |
| EXT-COUNTING | Implemented and validated passage/turning-movement events and original event-time interval aggregation |
| EXT-SPEED | Calibrated speed estimates and verified average/85th-percentile outputs |
| EXT-RECORDING | Validated 72-hour recording, capacity, retention, synchronization and recovery workflow |
| EXT-REPORTING | Verified editable Excel/CSV datasets, turning diagrams and final PDF reporting |
| EXT-LIVE-USB | Media relay operational, capture deliberately started and the representative baseline USB feed verified; classifier live-shadow acceptance then runs in P6-07 |

These are prerequisites for relevant study gates, not hidden implementations
inside the classifier backlog. P6 separates classifier-only release from full
study acceptance so the missing broader features do not prevent an independently
validated classification capability from being released for its stated scope.
The classifier-only gate still requires the live-shadow test for this project's
live-use release; it does not permit offline evidence to stand in for live
camera acceptance.

Plan consistency checks are recorded in [PLAN_VALIDATION.json](PLAN_VALIDATION.json):
task IDs are unique, dependencies resolve, the graph has no cycles and local
document links resolve. These checks validate the planning package, not a
trained model or an implemented software release.

## First implementation batch

Begin with the taxonomy/manifest contracts, local CVAT template, export/split
auditor design, fixed evaluation protocol and runtime/persistence mock contracts.
The concrete reviewable outputs are a slide-7 label guide, example manifest,
annotation template, task checklist and interface fixtures. They allow data
work and software work to advance independently before any live-model change.

After that batch, accept the pilot dataset, time a CPU experiment, select a
candidate, integrate it behind a flag and validate progressively. Retain the
existing detector/tracker baseline and complete rollback evidence until the
classifier release passes its own gate.
