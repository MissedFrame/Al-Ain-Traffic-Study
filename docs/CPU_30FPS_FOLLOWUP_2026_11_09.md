# CPU-only 30 FPS follow-up — 2026-11-09

**Outcome: partial. The 30 FPS goal was not achieved under the combined workload.** A bounded parallel CPU path and better browser polling are implemented, but the parallel mode remains **experimental and unselected**. Quality concerns from differing track identities also remain unresolved.

**The active local configuration is serial: YOLOv8n, CPU OpenVINO, FP32, input 640, six performance-core threads and one inference request. Camera capture stays stopped; GPU inference and LV/MV/HV classification stay disabled.** The nominal limit of 30 is not a measured-rate guarantee. There are **201 passing tests**.

## Delivered behavior and activation decision

The optional path owns three inference requests and their input buffers, copies results before reuse, and feeds one chronological postprocessing/tracking/annotation consumer. It preserves original pixels, bounded capacity, EOF/frame-limit draining, bounded pacing recovery, cancellation ownership and existing optional study behavior. It does not interpolate frames or reuse detections to inflate analysis counts.

`analysis_inference_requests` accepts 1 or 3. Code and portable-example default remain 1; three is restricted to CPU/OpenVINO/640/standard/motion. Legacy IoU or unsupported modes require `ANALYSIS_INFERENCE_REQUESTS=1`. Requested count enters model provenance only for 3, preserving the one-request metadata/digest.

The fastest balanced tested candidate used four P-core threads and three requests/two effective streams. It measured 28.30 tracking FPS and 24.87 decoded images/s, but it was **not retained as the active default**. `activation-decision.json` records the final return to six-core/one-request mode after performance and identity-quality gates. Model bytes, 640 input, FP32, confidence 0.25, NMS 0.45, six generic classes and motion-tracker rules remain unchanged. Nano ONNX SHA-256 is `2978db707f219624d58e58e72d9819d6fd205da7807d9959a852beaedbe95009`.

Browser polling now deducts elapsed response processing from the existing 25–500 ms budget, with a minimum 1 ms yield, instead of adding a forced 20 ms wait after each response. Single-flight, abort, hidden-tab, session, cursor and stale-frame guards remain. Faster polling does not count repeated images as new analysis.

## Actual combined measurements

The fixture uses an existing continuous 1280×720, 25 FPS local traffic video without cycling. It exercises actual worker inference/tracking/annotation/JPEG/JSON, `AnalysisSupervisor`, isolated FastAPI, actual `AnalysisPanel`, temporary SQLite and PostgreSQL in a disposable test schema. No physical camera or production application is started.

| Tested profile | Tracking completions/s | Decoded images/s |
| --- | ---: | ---: |
| Six cores, three requests, earlier polling | 27.978 | 20.233 |
| Four cores, three requests, earlier polling | 28.681 | 19.967 |
| Four cores, three requests, corrected polling — experimental candidate | 28.301 | 24.867 |
| Three cores, three requests, corrected polling | 25.092 | 22.733 |
| Six cores, one request, corrected polling — serial control | 19.404 | 19.033 |
| Six cores, three requests, corrected polling | 23.039 | 21.667 |

**All six combined cases missed 30 tracking FPS.** These sequential runs cover slightly different source ranges and substantial load variation; they do not establish a sole causal effect or a causal percentage gain.

Worker rates use N−1 intervals between actual tracker-completion timestamps on the worker's own clock, across the explicit first/last browser-source-ID range. The four-core candidate has 849 completions and 848 intervals over 29.9633483 seconds. Browser decode rates use a separate fixed 30-second window: 746/30 = 24.8667. No clocks are subtracted across processes. Credited identities are unique and map to real worker/supervisor evidence; interpolation and tracker-only updates receive no credit.

Candidate decoded fixed bins are 21–28 and rolling minimum 17. Tool visibility remained false after requesting true, while document visibility reported visible. Controlled foreground and physical presentation were not established; rAF counts are not device FPS.

Per-run browser/storage/cleanup reports carry matching RUN_IDs. Immutable snapshots and independent audits are under `qa/combined-*/`. [Four-core annotated visual](../output/vision/fps30-followup-2026-11-09/browser-running-4p.png) shows the earlier-polling four-core experiment. [Current-frontend annotated visual](../output/vision/fps30-followup-2026-11-09/browser-running-6p-fastpoll.png) shows the six-core corrected-polling experiment. Neither is mislabeled as the final active serial mode.

## Capacity and identity quality are separate

The isolated unpaced experiment measured 36.283 detection/tracking FPS, 36.282 annotation FPS and 36.258 pipe FPS across 900 measured frames after 50 warmups. A paced six-core worker-only run reached 30.043 tracking FPS on average, but rolling minimum was 27. These lighter runs do not prove combined or live throughput.

The final four-core quality probe retained exact published object/tracking parity across **950 frames and 27,286 objects**, after session-prefix normalization under fixed 25 Hz source timestamps, but measured **23.196 tracking FPS**. The 51.452 FPS raw kernel result reused one tensor and is only capability evidence.

Actual 40-frame PostgreSQL tests saved **7 tracks in one six-core run versus 13 in the four-core candidate**, both with 262 observations. Persistence checks establish that worker metadata was stored correctly, **not that either count equals unique vehicles**. More IDs could mean fragmentation; fewer could mean merging. There is no retained identity truth or matched per-frame history that resolves this discrepancy.

Source provides a plausible timing mechanism: frames receive decode wall-clock timestamps rather than video PTS; offline queue blocking and first-frame warmup affect those intervals; tracking uses elapsed time for prediction, expiry and matching gates. This does not prove the cause. The other long fixture's fixed-clock parity cannot establish real-world identity quality or explain the 7-to-13 difference.

Reviewer and Data Analyst therefore recommend retaining serial mode under Dare's quality-first preference. Parallel activation needs controlled identity validation on matched observations/timestamps with retained histories and reviewed identity truth. No such additional test or live capture is authorised or running. The retained serial baseline is not being declared a ground-truth vehicle counter either.

## Tests and corrected defects

Relevant evidence totals **101 backend + 91 vision + 9 frontend = 201 passing tests**, plus TypeScript/Vite build. The 21 focused async tests are included in 91. Backend 101 passed before and under the temporary candidate selection; source is unchanged after the final return to serial mode, so a third duplicate run is unnecessary. Commands, logs, environments and hashes are in [QA report](../output/vision/fps30-followup-2026-11-09/qa/REPORT.md), `unit/entrypoint-fix-*` and `frontend/`.

Tests cover request/buffer ownership, FIFO despite out-of-order readiness, bounds, failure/cancel/drain, EOF/frame limits, pacing, study-compatible finishing and entrypoint identity. Initial fixture mistakes were corrected with failed logs retained.

Actual direct-CLI QA exposed a product defect hidden by the diagnostic import wrapper: script-mode and imported `CapturedFrame` classes differed. The worker now passes its own materializer into the async path. Permanent regressions and the real candidate four-core/three-request CLI→supervisor→temporary SQLite→PostgreSQL retest pass: **40 ordered frames, 13 tracks, 262 observations**, correct provenance, closure/watermark and zero pending/dropped writes. This remains metadata/persistence evidence, not identity-quality approval.

Reviewer identified false async cap labeling, persistence-startup/failure cleanup, IoU opt-out documentation and replay-provenance issues; root and the assigned owners implemented the fixes. QA discovered the direct-CLI class-identity defect, and Reviewer verified its correction. All supported source findings are resolved; original failures remain preserved.

## Storage and operational closeout

The four-core fast-poll candidate's combined run stores 919 received frames into 331 tracks and 26,208 observations across all six generic labels. Provenance, counts, session closure, watermark and zero pending/dropped writes match after bounded stop/drain. Stop-time frames can make final storage totals exceed the earlier browser snapshot.

This establishes finite-run correctness **by drain completion**, not sustained 30 commits/s, absence of earlier backlog, long-duration no-loss behavior or representative accuracy. Other profiles' storage evidence remains separate.

Final QA confirms all 20 public tables' content/count fingerprints unchanged: 126 tracks, nine sessions, revision `b5c9d021a630`; zero test schemas. Ports 8000/5173/18080 are closed, no project capture/FFmpeg/worker/API/demo process remains, and PostgreSQL stays healthy on loopback 5432. Final safe readback verifies restored serial mode; no raw environment/credentials are serialized.

The three-core test server stalled during Windows socket-reset shutdown. Root verified the exact owned process and session-bound schema, terminated that process and removed only that guarded test schema. This is manual recovery, not graceful success.

**One 20,480-byte temporary SQLite outbox remains. Automatic approval review rejected its recursive cleanup command as “blocked by policy”; deletion was not retried.** Zero test schemas does not mean all temporary files were removed.

## Handoff and evidence limits

All 18 requested roles completed scoped advisory, implementation, testing, coordination or independent review work; `team-status.json` records actual participation and limits. The optional parallel path is implemented and tested but unselected. **The 30 FPS combined-workload goal remains unmet, identity quality remains unresolved, and live USB performance remains unperformed.** No further experiment or standing supervision is running.

Historical results link to preserved executed sources and `executed-harness-source-map.json`. Current replay scripts pin matching runtime/provenance fields; amended replays have not been executed. Reconstructed sources are labeled and independently checked. No initial commit/HEAD exists for full before/after attribution, so hashes identify reviewed snapshots. Prior 20 FPS report/status hashes remain unchanged.

No downloads, installs, GPU inference, paid calls, new accounts, deployment, external messages or public schema migrations occurred. Migration tests used disposable schemas. Nano's previously accepted trade-off against medium remains; no representative new accuracy claim or model/input/precision/training change is made.

Researcher checked official [OpenVINO timing](https://docs.openvino.ai/2026/about-openvino/performance-benchmarks/getting-performance-numbers.html), [InferRequest ownership](https://docs.openvino.ai/2026/api/ie_python_api/_autosummary/openvino.InferRequest.html) and [performance hints](https://docs.openvino.ai/2026/openvino-workflow/running-inference/optimize-inference/high-level-performance-hints.html). These 2026-family docs support the design, not measured speed. Built-in web and the connected local browser were used. Firecrawl was not invoked or connection-tested; no paid retrieval ran.
