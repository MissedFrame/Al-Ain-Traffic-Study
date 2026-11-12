# P6 — Validation, acceptance, and release plan

Implementation update, 2026-11-09: the first [offline validation and preliminary
readiness tools](../VALIDATION_RELEASE_TOOLS.md) are implemented. Clustered
uncertainty, independent real test evaluation, live acceptance and release
approval remain future work; see the [actual implementation evidence](../VALIDATION_RELEASE_IMPLEMENTATION_2026_11_09.md).

This plan defines the broader gates and evidence; it does not assert
that a trained classifier, movement counter, recording workflow, or 72-hour
survey is complete. No numeric accuracy threshold is specified in the
PowerPoint. Project-owner-approved engineering targets must be recorded before
training/model selection.

## Evaluation protocol to freeze before training

P6-01 is deliberately an early task. Complete it after the taxonomy and split
policy are stable, before P3 model selection/training. This avoids using a
validation/test set or target metric to choose a model and then presenting that
same data as independent evidence.

### Units and denominators

- **Annotation/training unit:** distinct physical vehicle passage, with several
  sampled views allowed for that passage. Frames/crops from the same vehicle
  are not independent observations. Keep all known views of one vehicle in one
  split. A tractor and attached trailer is one passage under the draft counting
  convention; decide treatment of detached trailers before labeling.
- **Classifier-conditional denominator:** all human-confirmed vehicle tracks
  eligible under the agreed input policy. Report eligible tracks, accepted
  classifications, `unknown`, `review_required`, errors, and coverage.
- **End-to-end class denominator:** every ground-truth vehicle passage at the
  camera/count line, including missed detector objects, unconfirmed/fragmented
  tracks, crops rejected as too poor, and bicycle-labeled candidates that could
  be scooters/motorcycles. Do not silently exclude a miss because the classifier
  never received it. Report classifier-conditional and full-pipeline metrics
  separately.
- **Count denominator:** unique ground-truth passage crossings by direction,
  class, and time interval—not saved track rows. Track fragmentation, duplicate
  IDs, false joins, and missed detections must be accounted for in the end-to-end
  count comparison.

### Split, adjudication, and confidence interval policy

Use the P1 split manifest and P2 reviewed annotations. Group by source video,
session, site/camera, track and known repeated physical vehicle. Freeze the
final test manifest before fitting, calibration, threshold tuning, or active
learning. Prefer a whole-site final holdout plus a later-date/session holdout.
With one site, report site-conditional results and do not claim performance at
unseen locations. Keep day/night, distance, viewpoint, occlusion, density and
rare MV/HV forms visible as strata. Do not oversample test results to match
training class prevalence.

Double-label a predeclared boundary-case subset and an independent random QA
sample; adjudicate against the taxonomy guide, not the candidate model. Report
agreement and unresolved ambiguity. Compute confidence intervals by resampling
distinct passages clustered by site/session, not by resampling adjacent frames.
For rare classes or tiny strata, show counts and uncertainty without claiming a
stable estimate. Approximately 300–500 independent held-out vehicles per class
may be a planning target; it is neither a contract requirement nor a guarantee,
and site-level clustering can make intervals wider.

If a release test result is opened to inspect errors and those errors influence
changes, mark that set as a regression set rather than an untouched test for the
next release claim. Register a new site/session-grouped holdout for the next
unseen-generalization claim. Preserve manifests and hashes for both sets.

## Task backlog

| ID | Task | Depends on | Owner role | Deliverable | Done when |
| --- | --- | --- | --- | --- | --- |
| P6-01 | Freeze metrics, denominators, and acceptance protocol | P1-01, P1-03, P2-01 | Project lead/taxonomy owner with evaluation lead | `validation_protocol.md` versioned with class definitions, inclusion/exclusion, metrics, site/session split, uncertainty policy and provisional targets | Taxonomy and count unit are approved; classifier-conditional vs end-to-end denominators are explicit; unknown/review/coverage and misses are included; proposed numerical targets are explicitly approved or marked exploratory before P3 selection; split rules and a pre-model freeze procedure are recorded; P1-05 will hash-lock the actual final manifest |
| P6-02 | Audit the reviewed dataset and split | P1-03, P1-05, P2-03, P2-05, P6-01 | Dataset/QA owner | Dataset/split audit report and reproducible manifest checks | No same-track/known-vehicle leakage; duplicate or adjacent-frame leakage is quantified; class/view/site/time/visibility distributions are reported; every split's rights and label status validate; ambiguous and unknown examples are preserved and handled per protocol |
| P6-03 | Evaluate study classifier and rejection policy offline | P3-05, P6-01, P6-02 | ML evaluation owner | Locked-test report: confusion matrix, per-class precision/recall/F1, macro-F1, calibration, coverage-risk and subgroup intervals | Uses the locked test only once per candidate family; reports LV/MV/HV/MC plus UNKNOWN/REVIEW; includes hard negatives and boundary cases; shows both conditional and full-passage results; confidence/rejection thresholds were set on validation only; report includes model/data/taxonomy hashes and exact preprocessing/runtime |
| P6-04 | Evaluate generic detection and tracking regression | P3-05, P4-03, P4-04, P6-01 | Vision QA owner | Before/after report against unchanged six-label baseline | Generic recall/precision is reported for person, bicycle, car, motorcycle, bus, truck; measure missed detections, false tracks, fragmentation, ID switches and event identity; test scooter/bicycle label-confusion pathway; no study-class result is allowed to alter generic track IDs; predefined non-inferiority target is approved before training and measured on matched site/session scenes |
| P6-05 | Validate interval/movement counts | EXT-COUNTING, P5-01, P5-03, P6-01, P6-02 | Traffic analytics/QA owner | Human-versus-system passage count report by movement, direction, LV/MV/HV/MC and interval | Ground truth is independently double-counted/adjudicated; count unit and line crossing are frozen; report 15-minute, hourly, daily totals and MAE, signed bias, precision, recall and error by class/direction; use crossing `occurred_at` in site `Asia/Dubai` local intervals with UTC storage; late assessments revise/recompute the original event-time bucket with an audit revision; zero-volume intervals do not divide by zero; track-row counts are never used as volumes |
| P6-06 | Measure CPU and integrated-pipeline impact | P3-05, P4-03, P4-04, P6-01 | Runtime/performance owner | Matched-scene baseline/candidate performance and resource report | CPU-only FP32 parity is checked from training to ONNX/OpenVINO; record detector FPS, analyzed/output FPS, per-stage p50/p95 latency, capture frame age/drop rate, memory, crop-job backlog, unknown coverage and persistence drops/errors under representative densities; compare classifier disabled/enabled; non-inferiority bounds derive from measured baseline and receive owner approval before release; no classifier backlog can block detector/tracker or create unbounded memory |
| P6-07 | Run shadow and recovery validation | P4-06, P5-02, P5-06, P6-03, P6-04, P6-06, EXT-LIVE-USB | QA/release owner with operator | Offline/mock-ready and later live-shadow report with bounded failure/recovery evidence | Offline replay/restart/outage/stop/late-result/stale-session/cap tests preserve track identity and expose losses; classifier runs shadow-only without changing report labels; this live-feed project requires an operational relay, deliberately started capture and a completed representative live shadow run before live-use release; offline/mock checks alone establish readiness only; this task does not certify 72-hour recording or whole-study readiness |
| P6-08 | Approve classifier-only release and rollback | P5-07, P6-03, P6-04, P6-06, P6-07 | Project owner/release owner | Classifier model card and signed classifier-release/rollback checklist | Every classifier acceptance metric has observed results and owner sign-off; unresolved cases remain unknown/review; feature flag rollback disables classifier compute/writes while existing capture/tracking/persistence remain usable; assessment history is retained; licenses and provenance are documented; the approval explicitly covers classifier capability only, not full PowerPoint compliance |
| P6-09 | Verify full study-system readiness | P6-08, P6-05, EXT-SPEED, EXT-RECORDING, EXT-REPORTING, EXT-LIVE-USB | Project lead with traffic analytics and operations owners | Broader project acceptance matrix and signed survey-readiness report | Movement/counting, calibrated speed, 72-hour recording/retention/recovery, interval exports, editable CSV/Excel and final PDF reporting, and live camera acceptance each have separate evidence; passing P6-08 alone never marks these requirements complete |

## Metric definitions and proposed decision rules

Use the meanings in P6-01 and record the exact implementation in the report.

- **Per-class precision/recall/F1:** compute at the track/passage level after
  matching the system's stable track to adjudicated ground truth. Treat an
  incorrect class as a false positive for its predicted class and a false
  negative for the true class. Include unknown/review as abstentions in coverage
  and end-to-end recall; do not omit them from denominators.
- **Coverage:** accepted LV/MV/HV/MC assignments divided by all eligible
  ground-truth vehicle passages. Report coverage overall and for each class,
  site, lighting condition, distance and occlusion stratum. Accuracy on only
  easy accepted samples is not sufficient; precision must be shown as coverage
  changes with the threshold.
- **Count precision/recall:** compare distinct crossing events, after matching
  event time/direction/class within pre-agreed tolerances. Include extra/double
  passage events from tracker fragmentation and false joins. Report total and
  class-specific error; average error must not conceal systematic MV/HV
  under-counting.
- **CPU non-inferiority:** compare the classifier-disabled baseline and
  classifier-enabled pipeline on matched clips/hardware/settings. Track whether
  extra CPU work reduces analyzed frame rate or worsens detector misses and
  count accuracy; don't infer safety from isolated classifier latency.

Possible development targets—examples only, not PowerPoint requirements—are
macro-F1 ≥0.90, each class recall ≥0.85, and ≥0.95 precision for auto-accepted
classifications, **with a separately owner-approved minimum coverage**. For
counting, a pilot might test ≥0.95 event precision/recall and median absolute
relative error ≤5% on sufficiently populated 15-minute cells, but the project
must choose the count-error tolerance and minimum volume. Numeric goals must
not be used as claims until the protocol, sample size, site distribution and
confidence interval support them.

## Dependencies, parallelism, and rollback

P6-01 can run before P3 training and should be a dependency of P3 model
selection. P6-02 follows P1/P2 dataset exports and can run while P5 implements
against the P4-01 wire contract. P6-03/04 require P3-05 model outputs and the
P4-03/P4-04 runtime; P6-05 requires `EXT-COUNTING` passage events, which are
not implemented merely by classifying tracks. P6-06 can benchmark an offline
model early, but final non-inferiority requires the integrated P4/P5 pipeline.
P6-07 is the integrated shadow/recovery gate and P6-08 releases classifier
capability only. P6-09 separately gates full PowerPoint/system readiness on
classifier plus the broader external work.

Until the classifier passes P6-03/04/06/07 and receives P6-08 approval, keep
the feature flag off or in shadow mode and do not use its classifications in
study reports. Rollback disables
classifier scheduling and writes, keeps existing detection/tracking and generic
track persistence running, and retains prior versioned assessment history.
Database schema additions are additive; rollback should not drop tables or
rewrite existing track rows. No live USB acceptance claim is available while
the local Windows Application Control issue prevents the relay/runtime path
from being started. Offline authorized video can test earlier stages, but it
does not replace live validation.

## Limits outside P6

Passing classifier validation alone does not satisfy the traffic-survey
presentation. Calibrated speed, turn/movement geometry, count-line definition,
72-hour recording and retention, interval reports, operational backup/recovery,
and study-wide accuracy acceptance each need their own implementation and
validation evidence. In particular, the deck's 15-minute/hour/day summaries
must be built from validated passage events, not from the number of saved track
segments or classifier assessment rows.
