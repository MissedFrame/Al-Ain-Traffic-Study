# CPU performance implementation — 2026-11-07

This batch implements the CPU scheduling, dense tracking, persistence, decoder
and browser improvements from the November 6 audit. YOLOv8m retains the same
ONNX weights, 640 input, FP32, confidence 0.25 and NMS IoU 0.45. Tracking gates,
confirmation and ID allocation are preserved. The USB camera stays off.

## Runtime and frame processing

The active local configuration requests six OpenVINO inference threads with
`ANALYSIS_CPU_CORE_TYPE=performance`, mapped to `PCORE_ONLY`. Windows affinity,
policy and power settings are untouched. The adapter still compiles explicitly
for CPU and checks FP32 and static dimensions. Output ownership copies remain.

The API reports requested/effective threads, compiled core policy, stream count
and precision after worker readiness. When stopped, effective settings remain
unknown. Frame timings cover preprocessing, forward inference, postprocessing,
tracking/normalization, annotation, JPEG/base64 and output queue wait. Queue
wait includes producer backpressure. Output FPS measures encoded completions;
browser display rate is separate.
ModelVersion stores the weights hash and requested runtime policy. Effective
ready-time properties are currently available in the API and validation report;
persisting them as session history would require a later schema extension.

Live decode retains one native PyAV frame and converts only the selected frame
to BGR. Replaced frames avoid that conversion. Offline mode still converts and
processes every frame in order. Native buffer lifetime is tested with real
PyAV after advancing the decoder and closing its container. Source counts,
replacements and age at processing are exposed separately. Replacements are
not failed detections or lost persistence events. Offline conversion occurs on
the decoder thread, so the consumer conversion timer is near zero.

## Tracking

Association cost construction uses NumPy broadcasting instead of a Python loop
for every pair. Kalman prediction/correction, class/motion gates, size/overlap
rules, Hungarian assignment, confirmation and expiration remain the same.

Tests compare the scalar reference at gate boundaries, on seeded motion traces,
crossing/occlusion scenarios, entrants and dense scenes. Timed output records
also match exactly, including IDs, hits, boxes and timestamps.

| Synthetic workload | Scalar median | Vectorized median |
| --- | ---: | ---: |
| 20 same-class objects | 4.44 ms | 2.25 ms |
| 100 same-class objects | 63.01 ms | 10.70 ms |
| 300 same-class objects, repeat | 1,492.67 ms | 50.19 ms |
| 300 mixed-class objects, repeat | 395.35 ms | 114.81 ms |

These tests time tracker work only. The new scalar dense measurements are much
slower than the prior audit's approximately 479–487 ms at 300 same-class objects.
Short runs and host variance limit cross-run comparisons; the paired dense
speedup is not a live FPS gain. Per-track Kalman work remains and this does not
establish 30 FPS at 300 concurrent objects.

## PostgreSQL and retry storage

Confirmed tracks are upserted in one PostgreSQL statement per frame. Separate
frames remain ordered so repeated IDs do not update one target twice in one
statement. First-seen fields, absolute motion hits, legacy counts, watermarks,
closed-track protection and restart replay have real PostgreSQL tests. Images
never enter the persistence interface.

The SQLite outbox reconciles pending rows and UTF-8 payload bytes on startup,
then maintains counters. Its redundant explicit rowid index is removed. WAL
and existing commit/replay durability remain. `TRACK_OUTBOX_MAX_BYTES=268435456`
bounds serialized pending payload bytes, with a reserved share for closure.
It is **not a hard physical disk quota**: pages, WAL, shared memory, ingress
events and filesystem overhead have separate costs. Reaching a limit rejects
events visibly through error/drop counters; buffering during an outage is finite.

Health reports pending payload bytes, database/WAL/SHM disk bytes and the age
of the oldest durable pending event. Registry status sums grouped counts
instead of doing a second full count; null-labelled history remains included.

The full pipeline test exposed an existing handoff race: queue removal could
precede the durable outbox counter update, briefly showing zero pending. A
counter spanning ingress and durable handoff fixes this. A gated regression
test prevents a false zero while a session close is in flight.

Current-motion metadata benchmarks submitted 20 frames, closed the session and
waited for a drained writer in an isolated PostgreSQL schema:

| Objects per frame | Earlier capacity | Updated capacity | Observations verified |
| --- | ---: | ---: | ---: |
| 1 | 234.6 frames/s | 171.0 frames/s | 20 |
| 50 | 22.8 frames/s | 55.3 frames/s | 1,000 |
| 300 | 4.0 frames/s | 12.2 frames/s | 6,000 |

All cases drained with zero drops/errors and correct counts/closure. These
measure metadata write capacity, not inference or live video FPS. The one-object
burst finishes in well under a second and is sensitive to scheduling/polling
overhead. Dense capacity improves substantially, but 300 objects at 15 analyzed
FPS would exceed the measured 12.2 frames/s writer capacity. The archived
before/after reports are `writer-motion-before.json` and `writer-motion-after.json`
under the implementation evidence directory. Timing is a short-run indicator,
not a sustained service-level guarantee.

## Browser

The annotated analysis view is primary. Raw HLS is opt-in; unused or hidden
preview playback/loading stops, and resumption targets the live edge. Analysis
requests remain serial, cursor guarded and session/freshness checked. Polling
follows output rate within an 80–500 ms target interval and backs off unchanged
responses. Hidden tabs stop analysis polling. Detector pixels are unchanged.
The 80 ms floor deliberately caps annotated fetches around 12.5 per second;
it fits the current medium-model output rate but would need adjustment for a
future model producing 20–30 frames per second. Persistence receives every
analyzed result independently of browser polling.

## Selected-model regression

Fresh processes used the same 15 saved JPEGs after three warmups. All **379
detections** matched exactly between four any-core and six performance-core
threads: count, label, confidence and normalized boxes; numeric difference zero.

| Profile in this run | Detector median | Empirical p95 |
| --- | ---: | ---: |
| Four threads, any core | 252.23 ms | 319.71 ms |
| Six threads, performance cores | 207.55 ms | 305.17 ms |

This is a **17.7% median latency reduction** in this bounded run. Both were
slower than the previous day's measurements; timing varies with the host.
These are saved-image detector calls, not live USB or sustained simultaneous
inference-plus-database measurements. The model has not demonstrated 30
analyzed FPS. This regression set cannot prove equivalence on every future image.

Weights SHA-256 remains
`51643c9d4b7b07f42c5c6f30dd1a96c2a16a5efff6eb6e249a79155c25a69f0b`.

## Verification and evidence

Artifacts are under `output/vision/performance-implementation/` and
`output/performance-audit/`: exact prediction comparisons, tracker samples,
test logs and synthetic PostgreSQL writer tests. Public history is checked by
a full-row hash, not only its count.

The backend suite passed **67 tests**, including real isolated PostgreSQL
integration and the gated ingress-handoff regression. The complete active
vision suite passed **69 tests**. The selected-model
integration passed **40 ordered frames**, **15 saved track segments** and
**263 observations**, with correct closure and zero pending bytes/events,
drops or errors. These counts verify storage integrity rather than ground-truth
vehicle counts or recall. The runtime reported six effective performance-core
threads and FP32. All **102 public historical tracks** retain the same full-row
SHA-256. API restart leaves camera/analysis stopped, no latest image and unknown
effective runtime properties until the next explicit Start.
The final backend log is `backend-tests-final.log` in the implementation
evidence directory. Malformed JSON depth/large-integer packets leave the
stdout reader operational, and frame IDs above signed BIGINT are rejected.

The frontend production build passed. Browser fixtures verified raw-preview
off/on, hidden-tab pause/resume, explicit Hide, serial polling and unchanged
response backoff (seven requests over 3.5 seconds in the backoff check). A fresh
read-only real-API browser check showed capture and analysis stopped, no video
element, disabled raw preview and no HLS requests. No camera-control POST was
sent. The screenshot is `output/playwright/dashboard-stopped-state.png`.

`scripts/validate-offline-pipeline.py` explicitly passes selected weights,
threads, core policy and input size to a bounded 40-frame real-model worker,
then exercises validation, metadata-only callbacks, retry storage and PostgreSQL
in a disposable schema. It checks order, counts, provenance and closure. The
older development integration script omitted `--weights`, making its selection
evidence unreliable. That script is corrected and its historical result is
superseded by this explicit selected-model validation.

MediaMTX execution on this PC is currently rejected by Windows Application
Control. No security setting was changed. Real relay/USB acceptance, a real HLS
visibility test and sustained live A/B measurements remain outstanding. Browser
loading/visibility checks use intercepted fixtures; native frame ownership uses
real PyAV and persistence uses real PostgreSQL. The API/dashboard run with
capture stopped and accurately report relay failure.

## Rollback and remaining validation

The six-thread profile is configured for this PC from offline evidence; validate
it under sustained live load after MediaMTX can run. To revert scheduling, set
`ANALYSIS_CPU_THREADS=4` and `ANALYSIS_CPU_CORE_TYPE=any` in the local ignored
`.env`, then restart the API while stopped. Do not overwrite the credential file
with `.env.example`. Historical rows need no changes.

Selected small pedestrians from the accuracy review still remain missed. No
recall improvement, complete road-user coverage, LV/MV/HV classification or
traffic-volume validation is claimed. Rectangular exports, lower precision and
different models remain separate accuracy experiments.
