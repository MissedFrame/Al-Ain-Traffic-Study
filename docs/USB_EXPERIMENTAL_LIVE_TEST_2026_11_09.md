# Experimental live USB CPU test — 2026-11-09

**The bounded experiment is complete. Consistent-FPS and identity-continuity acceptance both failed.** The measured tracking rate averaged **25.4 FPS**, with complete rolling-second counts **18–29**. One continuously visible person was split across IDs **1, 6 and 7**.

**PostgreSQL saving was correct for the emitted metadata.** The camera is stopped, the experimental override is disabled, and the normal idle stack is restored to **six P-core threads / one serial request**.

## Test and measurement scope

Root alone started and controlled the authorised live USB experiment. The actual experimental runtime was YOLOv8n, OpenVINO CPU, FP32, input 640, **four P-core threads, two streams and three inference requests**. Model SHA-256 remained `2978db707f219624d58e58e72d9819d6fd205da7807d9959a852beaedbe95009`.

The database session lasted **197.176099 seconds**. The central throughput observation was **60.0082669 seconds**, with its source-aligned worker completion interval spanning **60.0322934 seconds**. The later identity failure occurred about **11.756 seconds after** that measured window, within the same session.

| Measured result | Value |
| --- | ---: |
| API-accepted outputs | 1,525 / 60.0082669 s = **25.413165/s** |
| Detection + ordered-tracker completions | 1,526 events; 1,525 intervals / 60.0322934 s = **25.402994 FPS** |
| Complete fixed one-second tracker bins | **19–29** |
| Complete rolling one-second tracker windows | **18–29** |
| Consecutive completion gap p95 / maximum | **63.671 / 344.504 ms** |
| Decoded / replaced counter deltas | **1,788 / 264** |

The camera was configured for 30 FPS; the measured tracker average was about 25.4 FPS. The rolling minimum also falls below a consistent 20 FPS.

Rolling counts use half-open windows `[s,s+1)`, with starts restricted to complete windows from the first tracker completion through the last minus one second. The audit evaluates event boundaries `t` and `t−1` plus an interior point between adjacent boundaries, so **there is no fixed sampling step**. Fixed bins are anchored at the first completion; the final 0.0322934-second partial bin is excluded from fixed bins and retained in interval-rate elapsed time.

Rates count actual events, not source-ID differences. API and worker clocks are not subtracted. The one-event source-counter reconciliation residual reflects asynchronous boundaries; replacements are application counters, not sensor/network-loss proof.

This was a bounded **single-person USB trial with metadata instrumentation**. Instrumentation overhead was not separately measured. No matched live serial baseline or vehicle/field accuracy validation was performed, so neither the FPS shortfall nor ID failure is attributed specifically to the async pipeline.

Full inference latency cannot be reconstructed from the trace's prepared-result start boundary, which occurs after inference. The 59 sampled API `inference_ms` values average 141.026 ms, sampled p95 223.023 ms; these are reported samples, not a complete per-event or sensor-to-screen latency distribution.

## Identity continuity: failed

The user confirmed being alone and continuously visible at **19:38:31 local**. Metadata shows:

- IDs 1 and 6 coexist on source frame 3224.
- IDs 6 and 7 coexist on 21 frames; both are confirmed on 19.
- The three saved rows are segments of that one person, **not three unique people**.

ID 7 has 24 observations in total; not all 24 overlap ID 6. The failure is supported for this observed scenario, not every road user or every condition. The underlying detector/association/timing cause remains unproven.

## Committed PostgreSQL correspondence: passed

Session `bcc755ce-22ca-455e-b40b-e2749552d8b0` uses camera `b8d4d5fd-f693-492a-8874-8e2127e04819` and model `d04a6d9c-50f0-48d1-88fa-d91c992b430e`.

Independent DBA verification at **18:44:21.851 UTC**, after normal API restoration at 18:42:56 UTC, used a confirmed read-only, repeatable-read transaction on PostgreSQL 18.6 at loopback `traffic`.

| Source track ID | Saved observations | End reason |
| --- | ---: | --- |
| 1 | 1,864 | tracker_lost |
| 6 | 2,265 | stopped |
| 7 | 24 | tracker_lost |
| **Total** | **4,153** | **3 closed segments** |

Each row matches trace counts, source-frame bounds, timestamps, final box and confidence. The session is closed as `stopped`, with committed watermark **5867**, persistence pending 0 / dropped 0 and zero scoped orphan/provenance/duplicate-key mismatches.

Intended public-data changes are tracks 126 → 129, sessions 9 → 10 and models 4 → 5. These authorised records were retained. Watermark 5867 is a source-ID watermark, not a processed-frame count. Correct metadata saving does not make incorrect identities correct or establish sustained commit-rate capacity.

## Safe end state and evidence

Root stopped capture and analysis, ended the experimental worker/watchdog, and restored the normal API using `vision/worker.py`, CPU OpenVINO, six threads and one request. API/dashboard/relay/PostgreSQL are healthy and idle. The resolved relay path has `record:false`. Saved test evidence is metadata only; no image/video recording or private-camera screenshots were added by agents.

Reproducible evidence under `output/vision/live-experimental-2026-11-09/`:

- `live-window.json`, `worker-trace.jsonl`, `user-ground-truth.json`: measurement and observed identity scope.
- [Analysis report](../output/vision/live-experimental-2026-11-09/analysis/report.md) and `analysis/metrics.json`: event reconciliation, complete windows/gaps and input hashes.
- [DBA report](../output/vision/live-experimental-2026-11-09/dba/report.md) and `dba/query-evidence.json`: actual post-restart scoped SQL/readback.
- `restored-settings.json`, `status-restored.json`, `cleanup-status.json`, `relay-recording-status.json`: restoration and recording state.
- `qa/`, `review/`, `team-status.json`: independent acceptance checks, ownership and limits.

All 18 requested roles contributed within their scope. Root performed the live operations and intended writes; agents performed advisory work, scoped read-only SQL or saved-metadata checks. No product code or test-suite changes were made in this operational test. The earlier 201 tests were **not rerun** and are not evidence that live identity/FPS acceptance passed.

Recommended next work, **not performed**: replay the retained transition metadata and investigate detector/association/overlap behavior with regression tests before promotion. Preserve the original rows; do not automatically merge or delete them. Any matched serial/live follow-up requires a new authorised test. No further experiment or standing monitor remains active.
