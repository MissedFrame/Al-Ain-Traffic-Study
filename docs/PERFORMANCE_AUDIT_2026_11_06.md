# Performance audit — 2026-11-06

The strongest immediate opportunity is CPU scheduling for the existing YOLOv8m FP32 model. Dense scenes expose two additional limits: Python tracking cost construction and per-object PostgreSQL writes. The present database read workload is small.

This audit created diagnostic scripts, measurements and this report. Application code, model weights, runtime settings and public data were unchanged. The camera and analysis remained stopped. All inference experiments ran in fresh offline processes on saved images; database write tests used isolated disposable schemas and separate temporary SQLite outboxes. The active installation still requests four OpenVINO threads.

## Scope and hardware

- Intel Core i5-13400F: 10 physical cores, 16 logical processors; approximately 32 GB RAM.
- Active model: YOLOv8m, 640 square input, FP32, confidence 0.25, NMS IoU 0.45, OpenVINO CPU, one full-frame pass.
- Motion tracker with three-hit confirmation; local FastAPI, React/Vite, FFmpeg/MediaMTX, SQLite outbox and PostgreSQL.
- 102 historical track rows; no current persistence backlog.
- Accuracy remains the priority. The recommended first changes preserve the selected model, image resolution, confidence thresholds and precision.

## 1. CPU scheduling is the clearest measured improvement

Each model profile used the same 15 saved JPEG keyframes, three warm-up predictions and a fresh process. Four- and six-thread profiles were repeated. Core-selection overrides existed only inside the diagnostic process.

| Effective configuration | Timed samples | Median detector time | Empirical p95 |
| --- | ---: | ---: | ---: |
| Current: four threads, any core | 45 | 203 ms | 208 ms |
| Six threads, any core | 45 | 156 ms | 223 ms |
| **Six threads, P-cores only** | **30** | **153 ms** | **181 ms** |
| Eight threads, any core | 15 | 698 ms | 813 ms |
| Sixteen requested, ten effective, any core | 15 | 719 ms | 965 ms |

The P-core-only six-thread group reduced median detector latency by about **25%** versus the current group. This suggests about 6.5 detector calls/second from the median, compared with about 4.9, before the rest of the pipeline. These are not live camera FPS measurements. Repeated runs show variance; short sample sets cannot establish long-duration tail latency.

All tested profiles produced identical road-user detection counts, labels, confidence values and normalized box coordinates on these images: maximum recorded numeric difference was zero. This is strong evidence for this bounded comparison, not proof of unchanged behavior on every future image.

The configuration is exposed in [the OpenVINO adapter](</C:/Al Ain Traffic Data Collection/vision/openvino_runtime.py:34>). OpenVINO supports thread limits and hybrid-core scheduling; its [CPU scheduling documentation](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/cpu-device/performance-hint-and-thread-scheduling.html) also distinguishes core selection from CPU pinning. This audit used `SCHEDULING_CORE_TYPE=PCORE_ONLY`, not OS process affinity or Windows power-plan changes. More threads performed substantially worse in the tested default configuration; that result should not be generalized to other CPUs or models.

**Recommended implementation:** expose explicit core selection alongside the existing thread setting; report requested/effective threads and compiled core policy; test six P-cores under sustained live capture before selecting it. Retain four threads as the rollback. Include FFmpeg, decoding, tracking, JPEG publishing and database work in that validation.

![CPU scheduling comparison](</C:/Al Ain Traffic Data Collection/output/vision/performance-audit/cpu-thread-latency.png>)

## 2. Model execution dominates ordinary detector latency

At the current four-thread setting:

| Detector component | Median time |
| --- | ---: |
| Preprocessing | 3.19 ms |
| OpenVINO forward call, including output ownership copy | 198.02 ms |
| Postprocessing/NMS | 1.22 ms |
| Whole detector call | 203.12 ms |

The forward call accounts for about 97% of measured detector time. Removing a small Python wrapper or replacing the API framework would not eliminate this model workload. Current FP32 scheduling is the first practical target.

One separate experiment worth evaluating later is an aspect-matched static export for the landscape USB feed. Resizing 1280×720 to a 640-pixel image width produces 640×360 content; a 384×640 tensor would use 40% fewer input pixels than 640×640, mainly by removing padding. That is a pixel-count calculation, **not a measured speedup**. It requires new shape support, provenance, coordinate tests and accuracy evaluation because changed padding can change predictions. Portrait input needs its own suitable shape. The current adapter intentionally checks square shapes. [Ultralytics documents rectangular predict/export dimensions](https://docs.ultralytics.com/modes/predict/#fixed-shape-vs-minimum-rectangle-rect); compatibility with our pinned version must be checked before implementing this experiment.

Quantization or smaller models are separate model-quality experiments. The present small regression set is insufficient to establish accuracy-preserving INT8 calibration, particularly given the known small-pedestrian misses. No gain from changing precision or reducing image content resolution is included in the safe performance estimates.

## 3. Tracking becomes expensive at high object density

The current tracker creates pairwise association costs in nested Python loops in [motion_tracker.py](</C:/Al Ain Traffic Data Collection/vision/motion_tracker.py:280>). The 300-object cap bounds resource use but does not make dense tracking inexpensive.

Static-grid stress tests used three warm-up updates and ten measured updates, with stable, unique IDs verified:

| Observed objects | Class mix | Median tracker update |
| --- | --- | ---: |
| 20 | One class | 4.2 ms |
| 100 | One class | 63.6 ms |
| 300 | One class | 486.5 ms |
| 300 | Six classes | 108.8 ms |

These are synthetic static grids, not measured road-scene FPS. The nearest-rank p95 of ten samples equals the maximum. Actual motion, lost tracks and class distribution can change costs.

A separate non-concurrent, instrumented 300-object test confirmed the hotspot: about **479 ms per update**, of which about **461 ms** was association cost construction/match handling. The SciPy assignment solver itself took only about **0.37 ms**. The optimization target is therefore the pairwise Python work, rather than the compiled solver.

**Recommended implementation:** vectorize class, position, area and overlap calculations; precompute per-track/per-detection values; consider independent class partitions while preserving current association rules and ID allocation. Keep the Kalman/lifecycle logic and confirmation behavior. Compare assignments against the scalar reference on recorded traces and synthetic crossing, occlusion, new-entrant and boundary cases. No speedup percentage is claimed until that implementation is measured.

For contrast in workload size, the cached real Dhaka review image had 41 tracked objects and took about 6.36 ms in the tracker. Dense-scene scaling is a separate problem from the current ordinary model bottleneck.

## 4. Persistence has a measurable dense-scene capacity limit

The original finite writer benchmark exercised the legacy metadata shape. A follow-up exercised the **current motion lifecycle**, including confirmation and absolute hit counts, with no competing audit benchmark. Each case submitted a 20-frame burst, closed the session and waited for the writer to drain. Setup and verification were excluded from timings.

| Concurrent objects per frame | Saved observations | Burst drain capacity, frames/s | Observation-count throughput |
| --- | ---: | ---: | ---: |
| 1 | 20 | 235 | 235/s |
| 50 | 1,000 | 22.8 | 1,138/s |
| 300 | 6,000 | 4.0 | 1,213/s |

All motion-mode cases ended with zero pending events, zero drops and zero errors. The one-object case is particularly sensitive to scheduling and polling overhead. These short synthetic bursts are capacity indicators, not sustained service-level guarantees or inference FPS. Initial tentative sightings are included in the eventual absolute observation count.

At 300 concurrent objects and six analyzed frames/second, the writer would need to account for about 1,800 observations/second, above this measured burst rate. Actual dense tracking is currently slower than that, but improving the tracker can expose the writer as the next bottleneck.

[The writer](</C:/Al Ain Traffic Data Collection/backend/src/traffic_api/persistence.py:429>) currently performs an upsert for each observed track. **First evaluate a multi-row upsert per frame**, preserving first-seen fields, absolute hit counts, closed-track protection, frame watermarks and replay behavior. Then consider modest transaction batching of ordered frame events, with an explicit flush/latency bound. Flattening repeated identities from several frames into one upsert is unsafe without deliberate coalescing: PostgreSQL rejects a single `ON CONFLICT DO UPDATE` statement that would update one target row twice. See [SQLAlchemy upserts](https://docs.sqlalchemy.org/en/20/dialects/postgresql.html#insert-on-conflict-upsert) and [PostgreSQL INSERT semantics](https://www.postgresql.org/docs/current/sql-insert.html).

Outage resilience also deserves improvement:

- [Every outbox insert currently counts pending SQLite rows](</C:/Al Ain Traffic Data Collection/backend/src/traffic_api/persistence.py:317>). Use/reconcile the existing pending count instead of repeatedly scanning a growing outage backlog.
- Add a disk-byte bound and oldest-event age; 250,000 events is not a disk-size limit.
- The explicit SQLite `id` index is redundant because `INTEGER PRIMARY KEY` already provides rowid lookup. Review that index and whether `AUTOINCREMENT` non-reuse is needed before changing storage semantics. [SQLite primary-key behavior](https://www.sqlite.org/lang_createtable.html), [AUTOINCREMENT overhead](https://www.sqlite.org/autoinc.html).

Do not trade away journaling or idempotent replay for a benchmark improvement. Preserve Stop/failure closure ordering and verify outage/restart replay after any write-path change.

## 5. Encoding and transport are secondary costs at current model speed

Cached real predictions were reused to isolate support work without running the network. Twenty-five steady updates followed five warm-ups:

| Component | Short image, 3 tracked objects | Dhaka image, 41 tracked objects |
| --- | ---: | ---: |
| Tracking + coordinate handling + drawing | 1.28 ms | 7.95 ms |
| Of that: tracker | 0.57 ms | 6.36 ms |
| JPEG encoding + base64 | 11.66 ms | 10.45 ms |
| Worker JSON serialization | 0.35 ms | 0.31 ms |
| JSON parsing | 0.18 ms | 0.18 ms |
| API frame validation | 0.30 ms | 0.36 ms |
| JPEG bytes | 184,064 | 118,121 |
| JSON packet bytes | 246,301 | 166,105 |

These timings exclude inference, actual IPC/network transport and database writes. They are not additive live-system latency measurements. [The existing publisher](</C:/Al Ain Traffic Data Collection/vision/frame_publisher.py:12>) already overlaps ordered encoding with detection, with bounded backpressure. JPEG time therefore is not necessarily fully exposed on the throughput path.

Useful follow-up changes are a binary JPEG response with frame identity/metadata and adaptive polling or frame notifications. Existing cursor requests already suppress duplicate JPEG bodies; **30 polls/second does not mean 30 new image payloads/second**. At the current model rate, many replies are small unchanged/status JSON responses. Binary transport would remove base64 expansion but should not be presented as a large neural-inference speedup.

Keep output tensor ownership and frame/session validation intact. The current data copies include deliberate protections against reusing a model output buffer while earlier results still reference it.

## 6. Capture and frontend work need a live A/B measurement

The source review found three useful areas, but their current live CPU costs were not measured because the camera stayed stopped:

- [The decoder](</C:/Al Ain Traffic Data Collection/vision/worker.py:120>) converts every decoded frame to BGR before placing it in a one-slot latest-frame queue. Moving conversion to the consumer could avoid converting frames that are discarded under model load. Preserve native-frame lifetime, timestamps, offline ordering and freshness.
- FFmpeg performs MJPEG-to-H.264 software encoding for the relay, while the browser can show raw HLS and annotated JPEG simultaneously. Make the raw comparison view opt-in or pause it when unused; measure whether this frees CPU for inference. MediaMTX remuxing itself is not a second x264 encode.
- [The raw player's hidden-tab handler](</C:/Al Ain Traffic Data Collection/frontend/src/LiveCameraPlayer.tsx:159>) does not explicitly pause video or stop HLS loading. Add visibility-aware loading/playback only after verifying resumption at the live edge. The analysis panel already stops its own polling when hidden.

The 859 KB uncompressed dashboard bundle is an initial-load issue. Lazy-loading HLS code can improve startup, but there is no evidence that bundle size is limiting current analyzed FPS. Health/status polling is already slow cadence. Native-H.264 capture is an option only if the actual camera supports a suitable mode; that has not been established here.

## 7. Database reads are currently inexpensive

Read-only PostgreSQL execution measurements at 102 track rows were approximately 0.115 ms for the track-list query shape, 0.050 ms for grouped label counts and 0.024 ms for a separate total count. Sequential scanning at this size is reasonable. Separate local HTTP tests with the camera stopped showed typical route medians around 1–3 ms; those include request/response work and are not live image-serving measurements.

[Registry status](</C:/Al Ain Traffic Data Collection/backend/src/traffic_api/registry.py:286>) performs grouping and a second total-count query. Summing every grouped count, including null/future labels, can remove the redundant scan. The current gain is tiny; it becomes more relevant with retained history.

If a much larger history later makes pagination expensive, consider `(camera_id, started_at DESC, id DESC)` to match the cursor/order. Existing query plans do not justify forcing an index now. Historical rows and concurrent per-frame objects are different scaling dimensions.

## Recommended order

1. Add per-stage timing, actual CPU/core-policy telemetry, decoded/analyzed frame-gap counters and persistence event age. Validate six P-cores against the current four-thread baseline in a sustained live run before activation.
2. Vectorize tracker cost construction and validate ID behavior, especially for 100–300 objects and dominant single-class traffic.
3. Bulk-upsert track rows per frame, then evaluate bounded transaction batching; retain durability/replay and add outbox byte/age controls.
4. Pause unused/hidden previews, defer discarded-frame BGR conversion if measured worthwhile, and adapt analysis polling. These should preserve detector pixels and decision thresholds.
5. Evaluate static aspect-matched model input and accuracy-controlled compression only as separate, labeled quality experiments.

The present CPU/model combination has not demonstrated 30 analyzed FPS. Six-P-core timing implies roughly 6.5 detector calls/second before support stages; generic frontend/SQL cleanups cannot by themselves make the unchanged model execute in a 33 ms frame budget.

## Evidence and preservation

Diagnostics are in `output/vision/performance-audit/`: thread profiles and exact prediction comparisons, grouped timings, PNG/SVG chart, cached support-stage tests, tracker density/hotspot tests, local HTTP probes, frontend/capture review and final state checks. Synthetic writer scripts/results are in `output/performance-audit/`; use `persistence-benchmark-motion.json` for the current lifecycle rather than the initial legacy-shaped benchmark.

Both isolated writer runs verified the 102 public track rows by full-row SHA-256 before and after. The final check again found the same hash. Camera and analysis remain stopped, the active model remains YOLOv8m/640/FP32/OpenVINO CPU, and the production thread setting remains four. The audit has not applied the recommended changes.
