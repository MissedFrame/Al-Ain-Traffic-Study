# Live traffic analysis for Al Ain

Implementation plan for Version-1.0.2 at `82f46fe`. All new settings, interfaces and performance targets below are proposals. The first release covers one registered host camera on the current i5-13400F and RTX 4060 Ti with 8 GB of VRAM.

## What the operator should see

In **Live operations**, choose a registered viewpoint, confirm the framing and configure counting lines and turning gates while stopped. Choose **Live class estimates** and then **Start capture + analysis**. Recording remains a separate explicit choice. Starting the dashboard alone must never start the camera.

The dashboard shows the analyzed image with boxes and IDs, then adds a provisional vehicle class as evidence arrives. Counts update at crossings even when a label is still pending. For example, if track 42 crosses at 08:14:59 and receives a light vehicle estimate at 08:15:01, the original interval still contains one crossing. Only its class breakdown changes. A later manual correction remains authoritative in reviewed results.

**Stop all** closes the session and shows its coverage, unresolved tracks and persistence status. When recording was enabled and verified media exists, offer a separate replay for review. A skipped or missing image cannot be recovered from track metadata alone.

## What works today

| Source | Existing implementation | Scope of this plan |
| --- | --- | --- |
| Registered host camera | FFmpeg publishes to the local MediaMTX relay. A worker reads RTSP, detects vehicles with YOLOv8n at 640 using OpenVINO on CPU and runs the ordered motion tracker. Configured lines and gates produce passage and turning events. | First integration. Keep the existing serial tracker and camera controls. |
| Imported recording | The GPU profile runs YOLOv8m at 1,280 and saves trajectories. UVH-26 RT-DETRv2-S then scores selected frames and can revisit earlier ones. | Reference for matching and replay. The larger detection profile is restricted to offline use. |
| Visitor invitation | Separate WebM upload and sampled JPEG analysis. A 500 ms sample interval permits at most two analysis uploads per second. Only registered viewpoints save study tracks. | Later. A faster GPU cannot restore frames the browser never sent. |
| Studio browser camera | Separate frame admission, analysis slot and database. Browser frames have different timing and evidence limits. | Later. Add an adapter after accepted frames and validate this path independently. |

The host and visitor share one capture slot. Studio has a separate slot and PostgreSQL cluster. A live preview does not save a survey recording automatically. See [live operation](LIVE_ANALYSIS.md), [visitor capture](REMOTE_CAMERA.md), [Studio setup](SOURCE_CHECKOUT.md) and the [active recording default](../backend/src/traffic_api/local_studio.py).

## Why start with two workers

Use the existing CPU path for immediate detection, tracking and counts. Run one preloaded UVH-26 process on CUDA for selected original frames. The class worker may lag or disappear without interrupting counting. Replacing the detector, tracker and classifier together would make it difficult to identify why counts changed.

```mermaid
flowchart LR
    R[Host camera via MediaMTX] --> C[CPU detection and tracking]
    R -. If recording enabled .-> S[Timestamped segments]
    C --> E[Passages and turns]
    C -->|Sampled original frames and boxes| G[UVH-26 on GPU]
    E --> D[Live dashboard]
    G -->|Provisional track revisions| D
    S --> A[Separate replay and review]
    E --> A
    A --> F[Frozen draft reports]
```

| Evidence | Implication |
| --- | --- |
| A [historical combined replay](CPU_30FPS_FOLLOWUP_2026_11_09.md) measured 19.4 tracking FPS in serial mode and 28.3 FPS in the experimental parallel mode. Track identities differed. | Remeasure on this build. Keep serial as the control. Neither result establishes a live camera rate. |
| On the same 341 saved motor tracks from 90 seconds, the initial 10 Hz pass left 109 unknown. Looking back over another 128 frames reduced that to 107. | Begin with a forward-only pass. Reserve recovery for replay. These were offline tracks without independent labels. |
| In the three-minute import, scoring 1,801 initial frames took 38.53 seconds in batches. Model loading took 7.12 seconds. The entire run took about 441 seconds. | Load once. Measure single-frame service time and queue delay under concurrent load. Offline batch throughput cannot predict live latency. |

### How often should UVH-26 run?

I replayed timestamps and bounding boxes from the three-minute demo without running a model. For each rate I took the first eligible frame in each source-time bin. A track qualifies for this **timing-only upper bound** if any three confirmed, observed boxes have successive separations of at least 200 ms and span at least 500 ms. The test assumes perfect matches and agreement. The live CPU tracker can produce different tracks.

| Sampling rate | Frames selected | Tracks meeting timing alone, out of 603 | Tracks with no selected view |
| ---: | ---: | ---: | ---: |
| 5 Hz | 901 | 487 | 50 |
| 10 Hz | 1,801 | 494 | 28 |
| 15 Hz | 2,700 | 498 | 11 |
| 25 Hz | 4,499 | 505 | 0 |

Start at 10 Hz, then test 5 Hz under load. At full source rate, 98 tracks still lacked the necessary timing. Inspect short tracks for partial views, fragmented identities and false detections before relaxing any rules. The actual full offline run assigned 411 classes and left 192 unknown. These are track outcomes, not counts of physical vehicles or measures of accuracy.

Reproduction inputs stay local. The 90-second comparison uses `output/vision/uvh26-dashboard/c51c179b-81d0-4e96-96db-f40229992ead/tracks.csv`, columns `first_pass_class` and `shadow_class`. The three-minute run is `73a6011c-a14c-4d1c-b181-50fb2a88ca77`. Read its `status.json`, `recording-pilot.log` and the recording report's `automatic-classification-v4.json`. Join the receipt's motor IDs to the matching trajectory NDJSON. For each increasing source timestamp, use the first frame with an eligible motor ID in bin `floor(elapsed_us * Hz / 1_000_000)`. For each ID, check that its last minus first selected time is at least 500 ms and that a middle time lies at least 200 ms from both. The 10 Hz frame count matches the saved receipt.

## Implementation in dependency order

### 1. Establish a live baseline with repeatable input

- Add a VS Code task for a **paced replay** using the existing 90-second and 180-second clips. Use an isolated relay path, temporary data store and explicit test camera identity. Preserve original timestamps and speed. Never auto-open the physical camera or write test counts into a real survey.
- Run the actual host worker and dashboard with classification off. Save per-stage timings, decoded and replaced frames, confirmed tracks, passage and turn IDs, and pending writes. Configure an explicit line on the demo for a counting test. Use a separate junction fixture for turns. The unconfigured three-minute import has no counting lines.
- Run fixed observations through a deterministic test separately from the paced stream. Exact event equality is required on identical input. On a live reader, timing changes which frames survive. Record those differences and check missed and duplicated passages against a human reference.

**Exit check** — the same test can be repeated with classification off, simulated and on. Each metric identifies its source and time window.

### 2. Add a nonblocking GPU process

- Introduce an opt-in host preview setting, off by default. Use [analysis.py](../backend/src/traffic_api/analysis.py) for lifecycle and [worker.py](../vision/worker.py) immediately after ordered analysis for the frame handoff. Reuse the unannotated `item.bgr` and boxes from that exact frame. The annotated JPEG and HLS preview must never feed the classifier.
- Start a separate process in the verified local UVH-26 environment. Reuse the checkpoint and source integrity checks in [recording_uvh26.py](../study_classification/recording_uvh26.py). Initialize CUDA inside that process, warm up with a test frame and expose readiness. Use a cross-process GPU reservation shared with Studio imports and benchmarks. If busy, leave capture running and report that estimates are unavailable. Do not preempt another job.
- Send one full image per eligible time bin, with all confirmed observed boxes for one-to-one matching. Begin with batch size one. Convert BGR to RGB once. Keep the session, source epoch, frame ID, native presentation timestamp (PTS), rational time base, dimensions and track IDs together.
- Bound the handoff to one frame in use and one replaceable waiting frame. A proposed 32 MiB cap covers the two raw slots only. Check dimensions before copying. Never overwrite a slot while it is in use. Use a nonblocking reservation, generation counter, completion acknowledgement and deadline. If busy, replace only waiting work or skip the new sample and increment a counter. Release buffers on stop and worker death. See [Python shared memory ownership](https://docs.python.org/3.12/library/multiprocessing.shared_memory.html).
- Keep pixels off the supervisor's JSON channel. Use a separate bounded metadata channel for class updates. No GPU waits, disk writes or database calls in the tracker callback. Test the handoff first with a delayed fake worker.

**Exit check** — a blocked GPU, missing weights, full queue or worker crash leaves the original live camera, tracking and counting usable.

### 3. Convert recording logic into provisional live evidence

- Introduce a separately versioned live policy. Reuse the initial sampling intent from [uvh26_shadow.py](../study_classification/uvh26_shadow.py), `predict_query_aware`, [match_frame and classify_track](../study_classification/uvh26_matching.py), and `uvh26_review_flag`. Only eligible motor tracks receive estimates. Match all competing boxes together and keep ambiguous matches unresolved.
- Use increasing PTS in the same [source epoch](../vision/source_time.py) for sampling. Keep host observation UTC and API receipt time separate. Missing or regressing timestamps invalidate pending evidence. On a new epoch or session, clear old votes and reject late results. Never derive elapsed video time from browser refreshes.
- Start a confirmed motor track as **Pending**. Require three supporting views separated by at least 200 ms, spanning at least 500 ms, with at least two-thirds agreement and the existing conflict checks. Recompute as evidence arrives. Emit a provisional LV, MV, HV or MC, revise it when evidence changes, or leave the track **Unknown** with a reason. Distinguish an unavailable worker from an uncertain class. Use bounded per-track accumulators, expire closed IDs after a short drain and test long stationary tracks.
- Keep the approved CPU crop classifier disabled. Its [probability contract](../study_classification/contracts.py) cannot represent UVH-26 full-frame matches and votes. Do not fabricate probabilities or promote preview output into approved study data.

**Exit check** — fixed saved predictions reproduce the recording first pass, including unknown reasons. Future frames never influence a prior live revision. Full recovery still belongs to offline replay.

### 4. Deliver live estimates and counts without double counting

- Add a host-only preview endpoint with a revision cursor independent of `/api/analysis/latest`. A bounded response includes camera, session, epoch, source track, evidence frame/time, model and policy hashes, revision, state, class, reason and supporting-view count. Support a fresh snapshot after a cursor gap. Ignore out-of-order revisions and labels for unseen or retired sessions.
- Extend [App.tsx](../frontend/src/App.tsx), [AnalysisPanel.tsx](../frontend/src/AnalysisPanel.tsx) and [api.ts](../frontend/src/api.ts) in the visible `surveyOnly` layout. Show the generic detection and provisional class separately. Anchor image overlays only to matching frames and IDs. Late revisions can update the track list without repainting a stale box. Never draw detections over the separately delayed HLS video.
- Show capture rate, actual tracking FPS, UVH samples/s, preview age, dropped samples, queue age and storage backlog as distinct readings. Expose warming, running, degraded and unavailable states. Clear stale labels on camera loss or restart.
- Preserve existing [passage](../backend/src/traffic_api/passage_api.py) and [turn](../backend/src/traffic_api/turning_api.py) events. Join each event once to the latest eligible revision for its exact track. Preserve original crossing or turn time, direction and 15-minute interval. Pending, unknown and unavailable buckets must remain visible. Revisions may move an event between buckets, never increase the total. Keep passage and turn denominators separate.

**Exit check** — late, duplicated and reordered messages cannot change total volumes, move an event across an interval boundary or overwrite operator decisions.

### 5. Make the results recoverable and reviewable

- Store preview revisions separately in the host capture database. Follow the [SQLite journal and immutable PostgreSQL history](DURABLE_ASSESSMENT_STORAGE.md) pattern with a new vote schema. Make retries idempotent by camera, session, epoch, track, policy and revision. Reject conflicting duplicates. Preserve the distinction between displayed, journaled and committed.
- On stop, close admission, drain with a time limit, record unfinished work, flush the journal and release the GPU. Fence off late responses. Restart with a new session. A database outage must show incomplete persistence and bounded backlog.
- When recording is explicitly enabled, retain timestamped segments and verify coverage. Use a closed-session import or read adapter for Studio keyed by source, session, geometry and evidence hashes. Reprocessing can generate different IDs. Match to physical events by source time, direction and geometry, and send ambiguous links to review. Do not join across runs by track number.
- Reuse the [segmented recorder](../backend/src/traffic_api/study_recorder.py) on the relay stream. Its defaults are 300-second segments, 2 GiB per segment and 64 GiB total. Over 72 hours, that total allows only 2.12 Mbit/s on average before reserves. At an illustrative 4 Mbit/s, video alone takes about 121 GiB. Measure a busy interval, budget for peaks, logs and free space, and warn before recording. Check closed segments incrementally, including gaps within and between files. The 72-hour run ceiling leaves no recovery margin. Add coordinated rollover before a full survey and count each boundary event once.
- Keep live estimates, replay estimates and reviewed decisions as separate layers. Freeze report inputs at a known revision and verify that PDF, XLSX and CSV agree. Unvalidated live results stay exploratory. The [release protocol](../config/validation/evaluation-protocol.draft.json) still needs approved accuracy thresholds and field evidence.

**Exit check** — stop, restart and journal replay give the same committed counts. A frozen export remains reproducible after new model or human decisions.

## Pilot targets and test sequence

These are starting engineering targets for a single camera. They are independent of contractual survey acceptance.

| Measure | Proposed check |
| --- | --- |
| Tracker impact | Three paired runs per clip at source speed. Median completed tracking FPS with UVH on is at least 95% of the same-build, same-source control. Also compare frame replacements, missed events and ID switches. |
| Preview freshness | 95th percentile from host decode to API availability below 500 ms. Measure browser presentation delay separately. Do not subtract unsynchronized clocks. |
| Class latency | Target 95th percentile below 300 ms from admission of a sampled frame to its revision reaching the host. Also report first-confirmation to first usable label, unknown share and fraction labeled by crossing. Count tracks that never qualify. |
| Backpressure | At 10 Hz the average service budget is 100 ms per selected frame. Test 5 Hz if sustained processing misses that budget. Record any rate change and drops. Keep the queue bounded even at 5 Hz. |
| Counting integrity | Zero duplicate event inserts or session leaks. On fixed inputs require identical event IDs and totals with and without classification. Reconcile class buckets against eligible events for each interval. |
| Recovery | Simulate GPU contention and failure, source loss, clock reset, database outage, repeated stop/start and restart during journal replay. Verify no stale labels, resource leaks or silent data loss. |

Start with deterministic tests, then paced replay, then an explicitly started 30-minute host camera trial. Extend to a two-hour soak before a 72-hour weekday/weekend site trial. Verify camera clock, segment gaps, disk growth, restart behavior and the three-day processing/reporting window. Hand-label independent day, dusk, night and congested sessions. Score crossings, turns, per-class precision and recall including unknowns, and 15-minute errors. Independently check any [calibrated speed](LIVE_SPEED.md) measurements. Keep speed disabled for sources without a valid clock and surveyed distance.

Later, test a network camera through a separate [MediaMTX RTSP source](https://mediamtx.org/docs/publish/rtsp-cameras-and-servers), then Studio browser and visitor adapters. Keep camera credentials local and preserve explicit start, admission and stop behavior. Benchmark each source separately before adding concurrent cameras.

## First pull request and rollback

Deliver the paced replay harness, baseline measurements, a disabled preview switch and a simulated slow classifier with bounded handoff. Include tests for normal operation, overload and restart. Leave live GPU activation, production datasets and saved recording profiles unchanged. After the control passes, replace the simulation with real UVH-26 in an opt-in trial.

Extend the existing worker and clock tests in `vision/`, matching tests in `study_classification/tests/`, and persistence, interval and restart tests in `backend/tests/`. Check the live view in `frontend/tests/analysisPolling.test.mjs` and a browser run of the full dashboard. Include the same-frame late revision and the 08:14:59 crossing example above.

At every step, disabling live class estimates must restore the existing CPU-only capture and counting path. Preserve prior runs and any saved review decisions.
