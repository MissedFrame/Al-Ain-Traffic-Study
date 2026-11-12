# P4 — Live per-track classification integration plan

Status updated 2026-11-08: disabled CPU-only integration foundations are
implemented and tested offline. See the [operator guide](../LIVE_CLASSIFICATION_TOOLS.md)
and [implementation report](../LIVE_CLASSIFICATION_IMPLEMENTATION_2026_11_08.md).
No approved classifier has been activated, no camera has been started, and no
assessment data is written to PostgreSQL. P4-05 durable handoff and P4-06 full
acceptance still depend on P3 model approval, P5 storage and P6 validation.

## Scope and non-negotiable behavior

Integrate one validated four-way LV/MV/HV/MC classifier into the existing
YOLOv8m → `motion_v1` pipeline as a **separate asynchronous study assessment**.
Current runtime is OpenVINO CPU, FP32, 640 input, 6 performance-core threads;
the latest saved-image detector profile is about 208 ms median and 305 ms p95.
That is detector-only and is not a live FPS guarantee. The classifier must not
claim 30 FPS or silently reduce capture/tracking work.

The classifier must not modify `observed_label`, detection confidence/box,
tracker association, `session_id`, numeric source track ID, confirmation,
generic class counts, or annotation output. It never emits predicted boxes or
creates/removes tracks. Person/bicycle records remain available but use
`not_applicable` for this study. Generic `motorcycle` is eligible for MC; a
scooter incorrectly detected as bicycle remains a measured whole-pipeline MC
coverage miss. Never map bicycle to MC without a separate validated review
policy and real bicycle negatives.

## Tasks

| ID | Task | Depends on | Owner | Deliverable | Done when |
| --- | --- | --- | --- | --- | --- |
| P4-01 | Freeze classifier result wire contract and atomic runtime-bundle manifest | P1-01, P3-01 | CV/backend lead + data architect | versioned `classifier-result.schema.json`, `classification-bundle.schema.json`, example events | Contract separates generic/study labels, uses source event time, fixed class order, bounded evidence, identity/idempotency fields and revision semantics; the active bundle binds detector, tracker, classifier, taxonomy, preprocessing and calibration hashes as one rollback unit. P5 schema can be built against these fixtures before model training completes. |
| P4-02 | Implement source-frame crop selection and deterministic preprocessing | P3-05, P4-01 | CV engineer | tested crop-selector/preprocessor module and config | Only confirmed `car`, `bus`, `truck`, `motorcycle` tracks are initially eligible; use original BGR frame and current observed box; full vehicle retained with validated padding, clip, explicit RGB, aspect-preserving resize/pad; no crop from JPEG/annotated preview or stale HLS. Repeated adjacent crops are not counted as independent evidence. |
| P4-03 | Add isolated ONNX/OpenVINO CPU FP32 classifier adapter | P3-05, P4-01 | Runtime engineer | separate `study_classifier` adapter + readiness metadata | Loads only local hash-verified bundle assets; compiles explicitly CPU/FP32 using the locked production OpenVINO runtime (`openvino==2026.4.1` unless a separately validated runtime bundle changes it); validates static input, exact `[LV,MV,HV,MC]` order, finite probabilities and model/taxonomy/preprocessing IDs; parity tests pass against P3 export. Any invalid artifact fails readiness and does not start classifier jobs. No runtime downloads or CUDA/GPU auto-selection. |
| P4-04 | Add bounded async job scheduler and track-level evidence aggregation | P4-02, P4-03, P5-01 | CV engineer | scheduler, aggregator, operational counters and fake-worker tests | Detection/tracking never wait for classifier output. Initial proposal: one classifier worker, at most 16 outstanding jobs including in-flight, 32 MiB total owned crop/tensor bytes, one replaceable pending crop per track, and no more than five stored evidence references per assessment. Caps are explicit config and validated under realistic frames. Queue saturation coalesces/drops only classifier work, records drop/backlog counters, and never drops detector observations. Initial evidence target is 3–5 separated high-quality views, tunable only on validation; correlated probabilities are not multiplied. |
| P4-05 | Emit versioned, idempotent study-assessment events through the durable backend handoff | P4-01, P4-04, P5-01, P5-02 | CV/backend engineer | worker event publisher + fake/outbox integration tests | One serialized protocol writer/multiplexer shared with `FramePublisher` emits bounded JSONL `frame`, `assessment`, and `status` envelopes; classifier uses a bounded nonblocking metadata handoff and never writes stdout concurrently. Frame image limits remain intact and assessment payloads contain metadata only. Event identity matches original camera/session/numeric source-track/job; duplicate delivery is idempotent; current and closed confirmed tracks can receive a result without reopening; stale session/model/taxonomy results are rejected or accounted for. No ordering is assumed between track creation and classification: P5 retries/orders an assessment until its prerequisite track event is durable. |
| P4-06 | Complete offline shadow acceptance and prove bundle rollback readiness | P4-05, P5-04, P6-01 | QA/release owner + study owner | offline acceptance report, disabled feature flag, active bundle pointer and rollback record | Offline replay proves generic observations/tracks unchanged, lifecycle tests pass, the frozen P6 criteria are measurable, and a whole-bundle rollback succeeds. It does not activate a camera or claim live acceptance. P6 owns any separately authorized camera-on/live test. |

### Effort and machine time

Scoping estimate after P3 has selected and exported a candidate: P4-01 1–2
engineer-days; P4-02 1–2; P4-03 1–2; P4-04 2–4; P4-05 1–2; P4-06 1–2 QA
days. These estimates assume P5 implements the database/API work and P6
supplies the frozen criteria; they exclude dataset creation, migration, review
UI and waiting on owner decisions. Classifier CPU time, combined live rate,
queue pressure and RAM are unknown until measured on representative clips and
the target PC. Do not convert these engineering-day ranges into an FPS or
project completion promise.

## Worker and inference flow

```text
LatestFrameReader (one live frame, current behavior)
  -> YOLOv8m FP32 detector
  -> motion_v1 tracker (six generic class gates, session IDs)
  -> generic observations and preview proceed immediately
  -> confirmed eligible track + original frame/box
  -> copy bounded crop job into classifier queue
  -> CPU FP32 classifier (ONNX/OpenVINO)
  -> per-track evidence aggregator and validated rejection policy
  -> versioned assessment event/outbox
  -> separate study-class API/UI; no effect on tracking
```

The detector's live frame reader keeps only the newest decoded frame. Classifier
jobs must not retain a pointer into a PyAV/OpenCV frame whose buffers can be
reused. At the crop boundary, create an owned crop array and account for its
bytes; account for any queued resized/tensor copy too. Free all owned arrays
after completion, replacement, cancellation or failure. The proposed 16-job /
32-MiB limits are starting config values, not performance claims. Tests must
assert both limits under oversized input, repeated updates to a long-lived
track, exceptions and Stop. Keep one worker initially to avoid CPU oversubscription;
increase only if live combined measurements justify it.

For each confirmed generic eligible track, sample only when a materially better
view is available (sharpness/size/occlusion/truncation tests must be validated,
not assumed accurate). Begin with 3–5 temporally separated views as a tunable
pilot. Combine calibrated evidence with a documented rule that accounts for
view correlation; do not multiply frame probabilities as independent events.
An insufficient-evidence track remains `pending` until a bounded deadline, then
becomes `unknown` or `review_required` with an explicit reason. Low confidence,
ambiguous slide-7 boundaries, conflicting clear views, out-of-distribution
appearance and model errors cannot be silently converted to one of the four
classes.

## Wire and identity contract

Freeze these fields in P4-01 with the P5 schema owner before implementation.
Names below are the logical contract; the schema task chooses final casing and
enforces it consistently.

**Input job**

- `job_id`: unique UUID/idempotency key.
- `camera_id`, `session_id`, `source_track_id`: stable identity from current
  pipeline; source ID remains numeric and is scoped to session.
- `source_frame_id`, `source_occurred_at`: exact analyzed frame that supplied
  the crop; event time is UTC. Convert for display/report using the registered
  site's `Asia/Dubai` time zone. Do not replace it with inference completion time.
- `observed_label`: one of the existing generic detector classes, kept as
  context and never overwritten.
- `classifier_model_version`, `taxonomy_version`, `bundle_id`, and preprocessing
  version/hash; all must match the ready worker's active bundle.
- Owned crop bytes and bounded quality metadata; image bytes are not included
  in the event or PostgreSQL payload.

**Assessment result/event**

- Same identity and `job_id`, plus monotonic `assessment_revision` for later
  evidence updates; a replay of the same event ID is a no-op.
- `study_class`: nullable `LV|MV|HV|MC`.
- `assessment_status`: `pending|classified|unknown|review_required|not_applicable|error`.
  Person/bicycle use `not_applicable`. Only `classified` carries a non-null
  study class; all other statuses carry null. `error` means classifier
  runtime/processing failure, not a vehicle class; classifier health and a
  bounded reason are exposed separately. This is distinct from P1/P2's
  `human_label_status` used on annotation records.
- `class_order`: exactly `[LV,MV,HV,MC]`; `probabilities`: four finite values
  in `[0,1]`, normalized within the agreed numeric tolerance, or null when no
  valid inference exists. `confidence` is the reported top-class score only;
  it is not itself an accuracy claim.
- `reason`: bounded enum/text for insufficient views, crop quality, taxonomy
  ambiguity, conflicting evidence, OOD/rejection, queue deadline or inference
  error. Technical worker health is also exposed separately.
- `evidence_count` and at most five metadata-only evidence refs (frame ID,
  source occurred-at time, quality reason); no image path/blob or unbounded
  per-frame history.
- `occurred_at`: source observation time in UTC; `completed_at` and
  `inference_ms` are separate processing telemetry. Reports convert occurred
  times to the registered site time zone.
- Composite provenance: detector weights SHA, tracker algorithm/config,
  classifier weights SHA, taxonomy version/hash, crop preprocessing, calibration
  config and runtime/provider/precision. Activate or roll back this bundle
  atomically; never mix new weights with old class order or thresholds.

Assessment rows/events attach to the exact confirmed track identity. A result
may arrive after the track has closed; it may update that closed track's
versioned assessment but must not reopen it, alter its first/last-seen values,
or merge with another track. Unknown identifiers, wrong session, mismatched
model/taxonomy, malformed probability vectors, non-finite numbers and oversized
payloads fail closed for classification while preserving detector/tracker
operation.

## Scheduler and failure behavior

1. A confirmed eligible track may enqueue one owned crop job. Keep at most one
   pending crop for a track; replace it only when a newer crop passes the
   configured quality-selection policy. An already in-flight job is not
   replaced.
2. Enforce both the outstanding-job cap and aggregate owned-byte cap across
   queue plus in-flight work. If either cap would be exceeded, skip that
   classifier sample, increment a reasoned drop metric, and continue detector,
   tracking and generic persistence. Never block the frame loop for queue space.
3. Use an initial configurable 5-second result deadline for pilot testing; tune
   from live timing and the study's passage duration. An expired job cannot
   publish a stale class; mark the assessment `unknown` with a timeout/budget
   reason and expose queue age/deadline counters. This is a proposed operational
   bound, not a deck requirement.
4. Classifier initialization/inference errors set classifier health to error
   and produce no class. Preserve last valid versioned assessment or report
   `unknown`/`review_required` by the agreed state transition; never substitute
   a guessed class. Detection and tracking remain active unless their own
   existing lifecycle fails.
5. Stop cancels queued crops and prevents new submissions. Give the single
   in-flight worker a bounded drain interval; emit any valid completed result
   idempotently. If it does not finish within that interval, cancel/discard it,
   release memory and leave a visible pending/unknown outcome. A delayed valid
   event can attach to its original closed track if it arrives within the
   agreed event policy; it never reopens the track. Test process crash/replay
   through P5's durable outbox, not by keeping an unbounded in-memory queue.
6. Start/restart loads one complete bundle and verifies hashes/schema before
   marking classifier ready. Missing or invalid classifier artifacts must not
   disable the existing detector/tracker. Rollback changes the complete bundle
   pointer to the previous known-good version and clears queued jobs from the
   prior version.
7. All subprocess protocol messages pass through one serializer/writer shared
   with `FramePublisher`; classifier callbacks enqueue metadata only and never
   write JSON lines directly to stdout. The protocol accepts only validated
   `frame`, `assessment` and `status` message kinds, with an assessment message
   cap of 32 KiB and the existing 2-MiB frame/API message-size bound. Its pending
   handoff is bounded by message count and total bytes. If the assessment
   handoff is full, retain/retry the latest assessment in a bounded slot until
   its deadline, then report a visible dropped/error counter; never block the
   detector loop or silently lose the event. Writer tests interleave a maximum
   size frame with assessment/status messages and Stop, and assert valid
   non-interleaved JSONL, correct session/bundle IDs, bounded messages, and no
   accidental ordering dependency between track creation and assessment.

## Verification and release gates

Run unit, fake-worker and offline clip tests only until P4-06 has all upstream
gates. No test requires an activated camera. P4-06 is an offline readiness
gate; P6 owns separate live acceptance. Minimum cases:

- Crop ownership remains valid after the decoder advances; clipping/padding
  does not lose the full vehicle; same BGR input yields tested RGB tensor.
- Person/bicycle are stored by the existing path and never counted as a study
  vehicle; generic label and track IDs are byte-for-byte unchanged by a
  classifier success, unknown, error, or a late result.
- Three-to-five separated views can update one assessment; adjacent correlated
  frames do not inflate evidence count; contradictory quality-good views trigger
  review/unknown rather than a forced label.
- Saturating job-count and byte caps never blocks frame processing or exceeds
  configured ownership; replacement, cancel and exceptions release buffers.
- Reject old session, closed/nonexistent identity mismatch, wrong bundle,
  wrong class order, NaN/Inf/out-of-range probabilities, duplicate deliveries
  and stale deadline results. A valid late event attaches to the closed
  original track without reopening or changing generic track timestamps.
- Stop while queued/in-flight, worker exception, outbox outage/replay and restart
  preserve detector control, show classifier health/degraded status, and produce
  no stale or mixed-version class.
- Offline shadow run compares generic detections/tracks and measures detector
  throughput, classifier time, queue wait, output backlog, RAM and accepted
  classification coverage. Report p50/p95 and missed/deferred/rejected counts;
  do not call inference completion rate camera FPS.
- P6 opens the locked final test only after bundle and rejection policy freeze.
  This P4 plan makes no camera-on/live-acceptance authorization claim.

## Rollback

The release unit is the entire composite bundle, not an isolated classifier
file. Keep the previous detector/tracker/taxonomy/calibration/preprocessing
tuple and its hashes immutable. On parity, quality, queue, latency, persistence,
or generic-regression failure, disable classification and return the active
bundle pointer to the previous validated configuration. The detector/tracker
continues under its existing settings. Retain failed candidate logs and report
for diagnosis; never edit old model files in place or reinterpret historical
assessments under a new taxonomy without an explicit versioned reprocessing
operation.
